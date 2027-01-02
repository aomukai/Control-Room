const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const src = require('node:fs').readFileSync(`${__dirname}/../public/native.js`, 'utf8');
const part = (a, b) => src.slice(src.indexOf(a), src.indexOf(b, src.indexOf(a)));

// A DOM-less node: children, attributes and dispatched events are recorded so the
// rendered feed and the navigation it triggers can be asserted directly.
function node(id) {
  return {
    id, value: '', text: '', title: '', className: '', dataset: {}, hidden: false, open: false,
    options: [], selectedOptions: [], children: [], events: [], attrs: {},
    addEventListener(type, fn) { this[type] = fn; },
    dispatchEvent(event) { this.events.push(event.type); return true; },
    append(...kids) { this.children.push(...kids); },
    replaceChildren(...kids) { this.children = kids; this.options = kids; },
    setAttribute(name, value) { this.attrs[name] = value; },
    showModal() { this.open = true; },
    close() { this.open = false; },
    classList: { toggle() {} },
  };
}

function fixture() {
  const nodes = new Map();
  const element = (id) => {
    if (!nodes.has(id)) nodes.set(id, node(id));
    return nodes.get(id);
  };
  const ctx = {
    Event: class { constructor(type) { this.type = type; } },
    document: { hidden: false, createElement: (tag) => node(tag), addEventListener() {} },
    element,
    setTimeout, clearTimeout,
    window: { activeCorePreset: () => ({ id: 'other' }) },
    activeView: { id: 'mind', base: '/api/mycelia/mind' },
    nativeView: null,
    nativeMode: 'chat-workbench',
    mode: 'files-view',
    feed: { count: 0, tasks: [] },
    state: { conversationId: null, turns: [] },
    calls: [],
    nativeStates: new Map(),
    savedNativeDrafts: new Map(),
    newConversationState: () => ({ turns: [], approvals: new Map() }),
    currentConversation: () => ctx.state,
    storeNativeState() {},
    nativeDraftKey: (view, conversationId) => `${view.key}:${conversationId}`,
    changeNativeScope() { ctx.calls.push('scope'); },
    selectManualNativeRoute(runtimeId) { ctx.calls.push(`runtime:${runtimeId}`); },
    setMode(next) { ctx.calls.push(`mode:${next}`); ctx.mode = next; },
    show: (id, text) => { element(id).text = text; },
    nativeOption: (value, label) => ({ value, textContent: label, title: '' }),
    request: async (url) => { ctx.calls.push(`request:${url}`); return ctx.feed; },
  };
  vm.createContext(ctx);
  vm.runInContext(part('const HISTORY_STATUS_LABELS', 'async function loadNativeHistory'), ctx);
  return ctx;
}

test('the toolbar count and its badges render from the host feed alone', async () => {
  const ctx = fixture();
  ctx.feed = {
    count: 2,
    tasks: [
      { id: 'a', conversationId: 'c1', turnId: 't1', title: 'Fix the parser', workspaceId: 'w1',
        workspaceName: 'Control-Room', origin: 'ide', states: ['running', 'approval'] },
      { id: 'b', conversationId: 'c2', title: 'Rollover checkpoint', workspaceId: null,
        origin: 'mercury', states: ['checkpoint', 'checkpoint'] },
    ],
  };
  await ctx.loadActiveTasks();
  assert.equal(ctx.element('active-tasks-count').text, '2');
  assert.equal(ctx.element('active-tasks-open').attrs['aria-label'], 'Active tasks: 2 tasks');
  const rows = ctx.element('active-tasks-list').children;
  assert.equal(rows.length, 2);
  const badges = (row) => row.children[0].children[2].children.map((badge) => badge.textContent);
  assert.deepEqual(badges(rows[0]), ['Running', 'Needs approval']);
  assert.deepEqual(badges(rows[1]), ['Checkpoint']);
  assert.equal(rows[0].children[0].children[0].textContent, 'Fix the parser');
  assert.match(rows[1].children[0].children[1].textContent, /^No workspace · Mercury$/);
  assert.equal(ctx.element('active-tasks-status').text, '');
});

test('a feed of nothing says so, and a failed refresh surfaces the host error', async () => {
  const ctx = fixture();
  await ctx.loadActiveTasks();
  assert.equal(ctx.element('active-tasks-count').text, '0');
  assert.equal(ctx.element('active-tasks-open').attrs['aria-label'], 'Active tasks: 0 tasks');
  assert.equal(ctx.element('active-tasks-status').text, 'Nothing is running or waiting.');
  ctx.request = async () => { throw new Error('Mind unreachable'); };
  await ctx.loadActiveTasks({ announce: true });
  assert.equal(ctx.element('active-tasks-error').text, 'Mind unreachable');
});

test('an unanswered decision offers Dismiss, which cancels it and re-reads the feed', async () => {
  const ctx = fixture();
  ctx.feed = {
    count: 2,
    tasks: [
      { id: 'a', conversationId: 'c1', turnId: 't1', title: 'Paused', workspaceId: null,
        origin: 'ide', states: ['decision'], decisionId: 'd1', live: false },
      { id: 'b', conversationId: 'c2', turnId: 't2', title: 'Running', workspaceId: null,
        origin: 'ide', states: ['running'], decisionId: null, live: true },
    ],
  };
  await ctx.loadActiveTasks();
  const rows = ctx.element('active-tasks-list').children;
  const dismiss = rows[0].children[1];
  assert.equal(dismiss.textContent, 'Dismiss');
  assert.equal(rows[1].children[1].textContent, 'Stop');
  ctx.request = async (url) => {
    ctx.calls.push(`request:${url}`);
    return url.endsWith('/cancel') ? {} : { count: 0, tasks: [] };
  };
  await dismiss.click();
  assert.ok(ctx.calls.includes('request:/api/mycelia/mind/native/t1/cancel'));
  assert.ok(ctx.calls.includes('request:/api/mycelia/mind/active-tasks'));
  assert.equal(ctx.element('active-tasks-list').children.length, 0);
  assert.equal(ctx.element('active-tasks-count').text, '0');
});

test('a failed Dismiss surfaces the host error and keeps the row', async () => {
  const ctx = fixture();
  ctx.feed = {
    count: 1,
    tasks: [{ id: 'a', conversationId: 'c1', turnId: 't1', title: 'Paused', workspaceId: null,
              origin: 'ide', states: ['decision'], decisionId: 'd1', live: false }],
  };
  await ctx.loadActiveTasks();
  const dismiss = ctx.element('active-tasks-list').children[0].children[1];
  ctx.request = async () => { throw new Error('Mind unreachable'); };
  await dismiss.click();
  assert.equal(ctx.element('active-tasks-error').text, 'Mind unreachable');
  assert.equal(ctx.element('active-tasks-list').children.length, 1);
});

test('history rows read as title, age and status, with no provider prefix stripped', () => {
  const ctx = fixture();
  const iso = (minutesAgo) => new Date(Date.now() - minutesAgo * 60000).toISOString();
  assert.equal(
    ctx.historyEntryLabel({ id: 'c1', title: 'Codex · Fix the parser bug', updated: iso(2), status: 'running' }),
    'Codex · Fix the parser bug · 2m ago · Running',
  );
  assert.equal(ctx.historyEntryLabel({ id: 'c2', title: '   ' }), 'Untitled conversation');
  assert.equal(
    ctx.historyEntryLabel({ id: 'c3', title: 'Wedged run', created: iso(180), status: 'checkpoint' }),
    'Wedged run · 3h ago · Checkpoint',
  );
});

test('an unchanged discovery list is not rebuilt', () => {
  const ctx = fixture();
  const view = { key: 'card', history: [{ id: 'c1', title: 'One', updated: '2026-12-19T07:00:00Z' }] };
  const state = { conversationId: 'c1', turns: [] };
  ctx.showSavedNativeHistory(view, state);
  const selector = ctx.element('native-conversations');
  assert.match(selector.children[1].textContent, /^One · /);
  selector.replaceChildren('sentinel');
  ctx.showSavedNativeHistory(view, state);
  assert.equal(selector.children[0], 'sentinel');
  view.history = [{ id: 'c1', title: 'One', updated: '2026-12-19T07:05:00Z' }];
  ctx.showSavedNativeHistory(view, state);
  assert.notEqual(selector.children[0], 'sentinel');
});

test('a task opens its own workspace, core and conversation without cancelling anything', async () => {
  const ctx = fixture();
  ctx.mode = 'chat-workbench';
  const workspace = ctx.element('workspace-select');
  workspace.options = [{ value: 'w1' }, { value: 'w2' }];
  workspace.value = 'w2';
  const cards = ctx.element('core-preset-select');
  cards.options = [{ value: 'p1' }, { value: 'p2' }];
  cards.value = 'p2';
  ctx.nativeView = { key: 'card', workspaceId: 'w1', runtimeId: 'codex', presetId: 'p1' };
  ctx.window.activeCorePreset = () => ({ id: 'p2' });
  await ctx.openActiveTask({
    id: 'a', conversationId: 'c9', workspaceId: 'w1', presetId: 'p1', runtimeId: 'codex',
    title: 'Fix the parser', states: ['running'],
  });
  assert.deepEqual(ctx.calls, ['mode:files-view', 'scope']);
  assert.equal(workspace.value, 'w1');
  assert.deepEqual(workspace.events, ['change']);
  assert.equal(cards.value, 'p1');
  assert.deepEqual(cards.events, ['change']);
  const opened = ctx.nativeStates.get('card');
  assert.equal(opened.conversationId, 'c9');
  assert.equal(opened.needsTranscript, true);
  assert.equal(ctx.element('active-tasks-panel').open, false);
});

test('a live task names its own core in the read-only IDE readout', async () => {
  const ctx = fixture();
  ctx.nativeMode = 'files-view';
  const seen = [];
  ctx.window.corePresetById = (id) => (id === 'p1' ? { id: 'p1', name: 'Local agent' } : null);
  ctx.window.personalDashboard = { isPersonal: () => true, setRunningCore: (name) => seen.push(name) };
  ctx.state.conversationId = 'c1';
  ctx.feed = { count: 1, tasks: [{ id: 'a', conversationId: 'c1', workspaceId: 'w1', presetId: 'p1', runtimeId: 'omp', states: ['running'] }] };
  await ctx.loadActiveTasks();
  assert.equal(seen.at(-1), 'Local agent');
  // A task bound to a core the catalog no longer names still reads as its runtime.
  ctx.feed = { count: 1, tasks: [{ id: 'a', conversationId: 'c1', workspaceId: 'w1', presetId: 'gone', runtimeId: 'omp-x', states: ['running'] }] };
  await ctx.loadActiveTasks();
  assert.equal(seen.at(-1), 'omp-x');
  // With no task and no live turn there is no running core to name.
  ctx.feed = { count: 0, tasks: [] };
  await ctx.loadActiveTasks();
  assert.equal(seen.at(-1), null);
});

test('the readout is inert outside the personal IDE surface', async () => {
  const ctx = fixture();
  const seen = [];
  ctx.state.conversationId = 'c1';
  ctx.feed = { count: 1, tasks: [{ id: 'a', conversationId: 'c1', workspaceId: 'w1', presetId: 'p1', states: ['running'] }] };
  ctx.window.personalDashboard = { isPersonal: () => true, setRunningCore: (name) => seen.push(name) };
  await ctx.loadActiveTasks();
  assert.deepEqual(seen, [null], 'chat-workbench has no IDE core readout');
  ctx.nativeMode = 'files-view';
  ctx.window.personalDashboard.isPersonal = () => false;
  await ctx.loadActiveTasks();
  assert.deepEqual(seen, [null, null], 'standard mode keeps its own selector');
});

test('the personal dashboard refuses the IDE agent with no agentic core', () => {
  const ctx = fixture();
  ctx.nativeMode = 'files-view';
  ctx.window.personalDashboard = {
    isPersonal: () => true,
    agenticState: () => ({ state: 'unset', reason: 'No agentic core is selected.' }),
  };
  assert.equal(ctx.agenticMissing(), 'No agentic core is selected.');
  ctx.window.personalDashboard.agenticState = () => ({ state: 'unavailable', reason: 'Mercury settings are unavailable: refused' });
  assert.equal(ctx.agenticMissing(), 'Mercury settings are unavailable: refused');
  ctx.window.personalDashboard.agenticState = () => ({ state: 'ready', reason: null, core: { id: 'l1' } });
  assert.equal(ctx.agenticMissing(), '');
  ctx.window.personalDashboard.agenticState = () => ({ state: 'unknown', reason: null });
  assert.equal(ctx.agenticMissing(), '');
  ctx.nativeMode = 'chat-workbench';
  ctx.window.personalDashboard.agenticState = () => ({ state: 'unset', reason: 'No agentic core is selected.' });
  assert.equal(ctx.agenticMissing(), '');
  ctx.nativeMode = 'files-view';
  delete ctx.window.personalDashboard;
  assert.equal(ctx.agenticMissing(), '');
});

test('personal mode opens a task without touching the core-card select', async () => {
  const ctx = fixture();
  ctx.nativeMode = 'files-view';
  ctx.window.personalDashboard = { isPersonal: () => true, setRunningCore: () => {} };
  ctx.window.activeCorePreset = () => { throw new Error('personal mode must not adopt a core'); };
  const workspace = ctx.element('workspace-select');
  workspace.options = [{ value: 'w1' }];
  workspace.value = 'w1';
  const cards = ctx.element('core-preset-select');
  cards.options = [{ value: 'p1' }];
  cards.value = 'p2';
  ctx.nativeView = { key: 'card', workspaceId: 'w1', runtimeId: 'mercury', presetId: 'p1' };
  await ctx.openActiveTask({
    id: 'a', conversationId: 'c9', workspaceId: 'w1', presetId: 'p9', runtimeId: 'codex',
    title: 'Fix the parser', states: ['running'],
  });
  assert.deepEqual(ctx.calls, ['scope']);
  assert.equal(cards.value, 'p2');
  assert.deepEqual(cards.events, []);
  assert.equal(ctx.nativeStates.get('card').conversationId, 'c9');
  assert.equal(ctx.nativeStates.get('card').needsTranscript, true);
});

test('an open task refreshes its live binding without changing workspace, core or drafts', async () => {
  const ctx = fixture();
  const workspace = ctx.element('workspace-select');
  workspace.options = [{ value: 'w1' }];
  workspace.value = 'w1';
  const cards = ctx.element('core-preset-select');
  cards.options = [{ value: 'p1' }];
  cards.value = 'p1';
  ctx.nativeView = { key: 'card', workspaceId: 'w1', runtimeId: 'codex', presetId: 'p1' };
  ctx.window.activeCorePreset = () => ({ id: 'p1' });
  ctx.state = { conversationId: 'c9', turns: [], sessionId: 'old', status: 'completed',
    draft: 'unsent', queued: [{ question: 'later' }] };
  await ctx.openActiveTask({ id: 'a', conversationId: 'c9', workspaceId: 'w1', presetId: 'p1', states: ['running'] });
  assert.deepEqual(ctx.calls, ['scope']);
  const selected = ctx.nativeStates.get('card');
  assert.equal(selected.conversationId, 'c9');
  assert.equal(selected.needsTranscript, true);
  assert.equal(selected.draft, 'unsent');
  assert.equal(selected.queued, ctx.state.queued);
  assert.deepEqual(workspace.events, []);
  assert.deepEqual(cards.events, []);
});

test('stopping a live Mercury task targets its turn and keeps a second task visible', async () => {
  const ctx = fixture();
  const tasks = ['one', 'two'].map(id => ({
    id, conversationId: 'chat-' + id, turnId: 'turn-' + id, title: id,
    workspaceId: 'w1', origin: 'mercury', states: ['running'], live: true,
  }));
  ctx.feed = { count: 2, tasks };
  await ctx.loadActiveTasks();
  ctx.request = async url => {
    ctx.calls.push(url);
    return url.endsWith('/cancel') ? {} : { count: 1, tasks: tasks.slice(1) };
  };
  await ctx.element('active-tasks-list').children[0].children[1].click();
  assert.ok(ctx.calls.includes('/api/mycelia/mind/native/turn-one/cancel'));
  assert.equal(ctx.element('active-tasks-count').text, '1');
  assert.equal(ctx.element('active-tasks-list').children[0].children[0].dataset.taskId, 'two');
});
