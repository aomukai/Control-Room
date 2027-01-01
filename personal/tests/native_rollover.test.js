const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const src = require('node:fs').readFileSync(`${__dirname}/../public/native.js`, 'utf8');
const part = (a, b) => src.slice(src.indexOf(a), src.indexOf(b, src.indexOf(a)));
const flush = () => new Promise(resolve => setImmediate(resolve));
// Requests are recorded inside the vm context: compare host-realm copies.
const polls = f => f.checks.filter(c => c[0].endsWith('/rollover')).map(c => ({ ...c[1] }));

async function fixture() {
  const nodes = {}, timers = new Map(), prefs = new Map(), starts = [], checks = [];
  const element = id => nodes[id] ??= { addEventListener(type, fn) { this[type] = fn; } };
  const view = { key: 'card', base: '/native', available: true, workspaceId: 'w', supportsRollover: true };
  const state = { queued: [], turns: [], draft: '', approvals: new Map() };
  const ctx = vm.createContext({
    AbortController, element, nativeView: view, mode: 'files-view', workspaceView: { id: 'w' },
    document: element('doc'), window: Object.assign(element('win'), {
      showMemoryNotice() {},
    }),
    localStorage: { getItem: k => prefs.get(k) ?? null, setItem: (k,v) => prefs.set(k,v) },
    terminalStatuses: new Set(['completed','failed']), currentConversation: () => state,
    show(id, text) { element(id).text = text; }, refreshNativeControls() {},
    setTimeout(fn, ms) { timers.set(fn, ms); return fn; }, clearTimeout(fn) { timers.delete(fn); },
    nativeMemoryRoute() {}, bindingBody: () => ({}),
    storeNativeState() {}, nativeDraftKey() {}, savedNativeDrafts: new Map(), displayAttachmentNote: () => '',
    renderNativeScope() {}, loadNativeHistory() {}, reconcileNativeTranscript() {},
    request: async (url, { body }) => {
      if (url === '/native/start') {
        starts.push(body);
        if (ctx.failStart) throw Object.assign(new Error('Resume rejected'), { status: 404 });
        return { conversationId: 'chat', sessionId: `t${starts.length}` };
      }
      checks.push([url, body]);
      if (ctx.fail) throw new Error('Offline');
      return { ready: ctx.ready ?? false, continuation: ctx.continuation ?? null };
    }, pollNative() {},
  });
  vm.runInContext(part('function renderRolloverPreference', 'function changeNativeScope') +
    part('function turnRunning', 'async function steerNativeTurn') +
    part('function applyNativeEvent', 'function showLatestAnswer') +
    part('async function startNativeTurn', 'element("native-stop").addEventListener'), ctx);
  ctx.renderRolloverPreference(view);
  await ctx.startNativeTurn(view, state, 'hello');
  state.draft = 'unsent';
  state.turns[0].answer = 'done';
  const event = (stage, turnId = 't1') => ctx.applyNativeEvent(view, state, { type: 'rollover', stage, turnId, used: 20, size: 80 });
  async function finish(status = 'completed') {
    event('checkpoint');
    state.status = status;
    ctx.finishRollover(view, state);
    ctx.dispatchQueuedTurn(view, state);
    await flush();
  }
  async function tick(n) {
    const fired = [];
    for (let i = 0; i < n && timers.size; i++) {
      const [[fn, delay]] = timers;
      timers.delete(fn); fired.push(delay); fn(); await flush();
    }
    return fired;
  }
  return { ctx, element, view, state, starts, checks, event, finish, tick };
}

async function ripcordFixture() {
  const f = await fixture();
  f.state.status = 'running';
  f.button = f.element('native-ripcord');
  f.render = () => f.ctx.renderRipcord(f.view, f.state);
  f.render();
  return f;
}

test('ripcord only appears for an eligible live IDE turn', async () => {
  for (const change of [
    f => { f.view.rollover = false; }, f => { f.view.supportsRollover = false; },
    f => { f.ctx.mode = 'workbench'; }, f => { f.state.status = 'queued'; },
    f => { f.state.stopping = true; }, f => { f.state.queued.push({ question: 'next' }); },
    f => { f.state.sessionId = 'other'; }, f => { delete f.view.rolloverJob; },
  ]) {
    const f = await ripcordFixture();
    assert.equal(f.button.hidden, false);
    change(f); f.render();
    assert.equal(f.button.hidden, true);
    await f.button.click();
    assert.equal(f.checks.length, 0);
  }
});

test('ripcord requests once; accepted without checkpoint never resumes', async () => {
  const f = await ripcordFixture();
  const calls = [];
  f.ctx.request = async (url, options) => { calls.push([url, JSON.stringify(options.body)]); return { ready: true }; };
  await Promise.all([f.button.click(), f.button.click()]);
  assert.equal(f.button.disabled, true);
  f.event('requested'); f.event('accepted'); f.event('offered');
  assert.match(f.element('native-rollover-status').text, /runtime to stop/);
  f.state.status = 'completed'; f.ctx.finishRollover(f.view, f.state);
  await f.tick(8);
  assert.deepEqual(calls, [['/native/t1/ripcord', '{}']]);
});

test('ripcord retries failures and waits for normal checkpoint verification', async () => {
  const f = await ripcordFixture();
  f.ctx.fail = true; await f.button.click();
  assert.equal(f.button.disabled, false);
  f.ctx.fail = false; await f.button.click();
  f.event('failed'); f.render();
  assert.equal(f.button.disabled, false);
  await f.button.click(); f.event('accepted'); f.ctx.ready = true;
  await f.finish(); await f.tick(4);
  // The browser only reports; the host owns the continuation of the checkpoint.
  assert.equal(f.starts.length, 1);
  assert.deepEqual(polls(f)[0], { workspaceId: 'w', resume: false });
});

test('cancel ignores late ripcord failures and checkpoint; queued work wins', async () => {
  const f = await ripcordFixture();
  const request = f.ctx.request;
  let reject;
  f.ctx.request = () => new Promise((_, fail) => { reject = fail; });
  const pending = f.button.click();
  f.element('native-rollover-cancel').click();
  reject(new Error('late')); await pending;
  assert.equal(f.element('native-rollover-banner').hidden, true);
  assert.equal(f.button.hidden, true);
  f.ctx.request = request; f.state.queued.push({ question: 'next' });
  await f.finish(); assert.equal(f.starts[1].question, 'next');
  assert.equal(f.checks.length, 0);
});

test('waiting for a decision holds the queue and never starts the timer', async () => {
  const f = await fixture(); f.ctx.ready = true;
  f.state.queued.push({question:'later'});
  f.event('awaiting_user'); await f.finish(); await f.tick(10);
  assert.equal(f.starts.length, 1); assert.equal(f.checks.length, 0);
  assert.equal(f.state.queued.length, 1); assert.equal(f.state.draft, 'unsent');
});

test('a verified checkpoint is resumed by the host and adopted once', async () => {
  const f = await fixture();
  assert.equal(f.starts[0].rollover, true);
  f.event('offered');
  assert.match(f.element('native-rollover-status').text, /20 \/ 80/);
  assert.equal(f.checks.length, 0);
  await f.finish();
  assert.deepEqual(polls(f), [{ workspaceId: 'w', resume: false }]);
  assert.equal(f.starts.length, 1);
  f.ctx.ready = true; await f.tick(1);
  assert.match(f.element('native-rollover-status').text, /resuming this task/);
  f.ctx.continuation = { state: 'started', sessionId: 't2' };
  assert.deepEqual(await f.tick(1), [0]);
  assert.equal(f.starts.length, 1);
  assert.equal(f.state.sessionId, 't2');
  assert.equal(f.state.status, 'queued');
  assert.equal(f.state.turns.at(-1).question, 'Resume from your verified checkpoint.');
  assert.equal(f.state.turns[0].answer, 'done');
  assert.equal(f.state.draft, 'unsent');
  assert.equal(f.view.rolloverJob.turnId, 't2');
});

test('verified rollover checks immediately and backs off if the host is still starting', async () => {
  const f = await fixture();
  f.ctx.ready = true;
  await f.finish();
  assert.deepEqual(await f.tick(6), [0, 250, 500, 750, 1000, 1000]);
  f.ctx.continuation = { state: 'started', sessionId: 't2' };
  assert.deepEqual(await f.tick(2), [1000]);
  assert.equal(f.state.sessionId, 't2');
  assert.equal(f.starts.length, 1);
});

test('slow sealing after 75 seconds still continues exactly once', async () => {
  const f = await fixture();
  let clock = 1000;
  f.ctx.Date = class extends Date { static now() { return clock; } };
  await f.finish(); clock += 75000; await f.tick(1);
  assert.equal(f.starts.length, 1);
  assert.match(f.element('native-rollover-status').text, /75s/);
  f.ctx.ready = true; f.ctx.continuation = { state: 'started', sessionId: 't2' };
  await f.tick(1);
  assert.equal(f.starts.length, 1);
  assert.equal(f.state.sessionId, 't2');
  assert.deepEqual(polls(f).map(c => c.resume), [false, false, false]);
});

test('explicit recovery after reload asks the host once; double click ignored', async () => {
  const f = await fixture();
  f.view.rolloverJob = null; f.state.sessionId = null; f.state.status = '';
  f.state.turns[0].checkpointId = 't1'; f.ctx.ready = true;
  const button = f.element('native-resume-checkpoint');
  button.click(); button.click(); await flush(); await flush();
  assert.equal(f.checks.length, 1);
  assert.deepEqual(polls(f), [{ workspaceId: 'w', resume: true }]);
  assert.equal(f.starts.length, 1);
  f.ctx.continuation = { state: 'started', sessionId: 't2' };
  await f.tick(1);
  assert.equal(f.starts.length, 1);
  assert.equal(f.state.sessionId, 't2');
});

test('real queue wins in FIFO order without resume', async () => {
  const f = await fixture();
  f.state.queued.push({ question: 'one' }, { question: 'two' });
  await f.finish(); await f.finish();
  assert.deepEqual(f.starts.map(b => b.question), ['hello', 'one', 'two']);
  assert.equal(f.checks.length, 0); assert.equal(f.state.draft, 'unsent');
});

test('an adopted turn arms its own checkpoint and is followed the same way', async () => {
  const f = await fixture();
  await f.finish();
  f.ctx.ready = true; f.ctx.continuation = { state: 'started', sessionId: 't2' };
  await f.tick(1);
  assert.equal(f.state.sessionId, 't2');
  assert.equal(f.view.rolloverJob.turnId, 't2');
  f.ctx.continuation = null;
  f.event('checkpoint', 't2');
  f.state.status = 'completed';
  f.ctx.finishRollover(f.view, f.state);
  await flush();
  assert.deepEqual(f.checks.map(c => c[0]), ['/native/t1/rollover', '/native/t1/rollover', '/native/t2/rollover']);
  f.ctx.ready = true; f.ctx.continuation = { state: 'started', sessionId: 't3' };
  await f.tick(1);
  assert.equal(f.state.sessionId, 't3');
  assert.equal(f.starts.length, 1);
  assert.equal(f.state.turns.length, 3);
});

for (const [scenario, errors] of [['cancel', false], ['pagehide', false], ['changed', false],
    ['replay', false], ['failed', false], ['offline', true], ['mismatch', true],
    ['mode', false], ['denied', true]]) {
  test(`the browser never starts a continuation by itself: ${scenario}`, async () => {
    const f = await fixture(); f.ctx.ready = true;
    if (scenario === 'replay') delete f.view.rolloverJob;
    if (scenario === 'offline') f.ctx.fail = true;
    if (scenario === 'mismatch') f.event('checkpoint', 'wrong');
    if (scenario === 'denied') {
      f.ctx.continuation = { state: 'failed', message: 'Checkpoint binding or memory access changed.' };
    }
    await f.finish(scenario === 'failed' ? 'failed' : 'completed');
    if (scenario === 'cancel') f.element('native-rollover-cancel').click();
    if (scenario === 'pagehide') f.ctx.window.pagehide();
    if (scenario === 'changed') f.ctx.nativeView = { ...f.view };
    if (scenario === 'mode') f.ctx.mode = 'workbench';
    await f.tick(8);
    assert.equal(f.starts.length, 1);
    assert.equal(f.state.turns.length, 1);
    assert.equal(Boolean(f.state.error), errors);
    // An explicit cancel is the one browser action that stops the host's continuation.
    if (scenario === 'cancel') {
      assert.deepEqual(f.checks.map(c => c[0]), ['/native/t1/rollover', '/native/t1/cancel']);
    }
  });
}

test('a failed continuation leaves the completed transcript, error and draft', async () => {
  const f = await fixture();
  f.ctx.ready = true;
  f.ctx.continuation = { state: 'failed', message: 'A turn is still active in this workspace.' };
  await f.finish(); await f.tick(1);
  assert.equal(f.starts.length, 1);
  assert.equal(f.state.error, 'Continuation stopped: A turn is still active in this workspace.');
  assert.equal(f.state.turns.length, 1);
  assert.equal(f.state.draft, 'unsent');
});

test('automatic rollover cannot be switched off by a stale preference', async () => {
  const f = await fixture(); const box = f.element('native-rollover');
  assert.equal(box.disabled, true);
  f.ctx.localStorage.setItem('control-room.rollover.card', '0');
  f.ctx.renderRolloverPreference({ ...f.view, key: 'manual' }); assert.equal(box.checked, true);
  f.ctx.renderRolloverPreference(f.view); assert.equal(box.checked, true);
  f.ctx.renderRolloverPreference({ ...f.view, supportsRollover: false }); assert.equal(box.disabled, true);
  f.ctx.renderRolloverPreference({ key: 'workbench', supportsRollover: false });
  assert.equal(f.element('native-rollover-label').hidden, true);
});

test('runtime warning is shown in the rollover banner', async () => {
  const f = await fixture();
  f.ctx.applyNativeEvent(f.view, f.state, { type: 'warning', message: 'The agent turn timed out. Continue.' });
  assert.equal(f.element('native-rollover-banner').hidden, false);
  assert.equal(f.element('native-rollover-status').text, 'The agent turn timed out. Continue.');
});

test('a restored IDE follows delayed and same-batch handoffs with independent cursors', async () => {
  const { ctx, state, view, element } = await fixture();
  view.controller = new AbortController();
  delete view.rolloverJob;
  state.status = 'recovering';
  element('native-approvals').replaceChildren = () => {};
  ctx.showLatestAnswer = ctx.renderActivityStrip = () => {};
  Object.assign(ctx, { nativeAttachments: { items: [] }, refreshRunningCore() {},
    setNativeStatus() {}, syncNativeElapsedTimer() {}, renderQueuedFollowUps() {} });
  vm.runInContext(part('async function pollNative', 'element("native-conversations").addEventListener') +
    part('function refreshNativeControls', 'function renderNativeScope'), ctx);
  const calls = [];
  const replies = [
    { status: 'completed', cursor: 87, truncated: true, rolloverEnabled: true, continuation: { state: 'waiting' },
      events: [{ type: 'rollover', stage: 'checkpoint', turnId: 't1' }] },
    { ready: true, continuation: { state: 'started', sessionId: 't2' } },
    { status: 'completed', cursor: 91, rolloverEnabled: true, events: [
      { type: 'usage', context_used: 90000, context_size: 100000 },
      { type: 'message', text: 'second' },
      { type: 'rollover', stage: 'continued', turnId: 't2', sessionId: 't3' },
    ] },
    { status: 'running', cursor: 2, rolloverEnabled: true, events: [
      { type: 'message', text: 'third' }, { type: 'usage', context_used: 10, context_size: 20000 },
    ] },
  ];
  const counters = [];
  ctx.request = async url => {
    calls.push(url);
    counters.push(state.contextUsed);
    return replies.shift();
  };
  ctx.syncVersionControls = () => {};
  await ctx.pollNative(view);
  await flush();
  assert.deepEqual(calls, ['/native/t1/events?after=0', '/native/t1/rollover',
    '/native/t2/events?after=0', '/native/t3/events?after=0']);
  assert.equal(counters.at(-1), 0);
  assert.equal(state.cursor, 2);
  assert.equal(state.status, 'running');
  assert.equal(state.contextUsed, 10);
  assert.equal(state.contextSize, 20000);
  assert.deepEqual(state.turns.map(t => t.answer), ['done', 'second', 'third']);
  assert.equal(ctx.ripcordEligible(view, state, view.rolloverJob), true);
  assert.equal(ctx.retryCheckpointId(view, state), null);
  assert.equal(ctx.turnRunning(state), true);
  assert.equal(Boolean(element('native-stop').disabled), false);
  assert.equal(element('native-send').textContent, 'Steer');
  assert.equal(element('native-ripcord').hidden, false);
  assert.equal(element('native-resume-checkpoint').hidden, true);
});

test('restart shares the checkpoint guard and sends only one request', async () => {
  const f = await ripcordFixture();
  const restart = f.element('native-restart');
  assert.equal(restart.hidden, true);
  f.state.restartEnabled = true;
  f.ctx.renderRipcord(f.view, f.state);
  assert.equal(restart.hidden, false);
  await Promise.all([restart.click(), f.button.click()]);
  assert.equal(restart.disabled, true);
  assert.deepEqual(f.checks.map(([url]) => url), ['/native/t1/restart']);
});

test('a restart disconnect retries observation and adopts exactly one successor', async () => {
  const f = await fixture();
  const request = f.ctx.request;
  f.ctx.request = async () => { throw new TypeError('NetworkError'); };
  await f.finish();
  assert.deepEqual(await f.tick(2), [1500, 1500]);
  f.ctx.request = request;
  f.ctx.continuation = { state: 'started', sessionId: 't2' };
  await f.tick(1);
  assert.equal(f.state.sessionId, 't2');
  assert.equal(f.starts.length, 1);
});
