const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const src = require('node:fs').readFileSync(`${__dirname}/../public/dashboard.js`, 'utf8');

// The dashboard module renders into the real DOM, so the fixture records every
// element it touches: attributes, options, children and the requests it makes.
function classList() {
  const set = new Set();
  return {
    set,
    toggle(name, force) {
      const on = force === undefined ? !set.has(name) : Boolean(force);
      if (on) set.add(name); else set.delete(name);
      return on;
    },
    add(name) { set.add(name); },
    remove(name) { set.delete(name); },
    contains(name) { return set.has(name); },
  };
}

function node(id) {
  return {
    id, value: '', textContent: '', title: '', className: '', type: '',
    hidden: false, disabled: false, options: [], children: [], attrs: {},
    dataset: {}, style: {}, classList: classList(),
    append(...kids) { this.children.push(...kids); },
    replaceChildren(...kids) { this.children = kids; this.options = kids; },
    setAttribute(name, value) { this.attrs[name] = value; },
    addEventListener() {},
    remove() { this.removed = true; },
    contains(target) { return this.children.includes(target); },
    focus() {},
  };
}

function fixture() {
  const nodes = new Map();
  const get = (id) => {
    if (!nodes.has(id)) nodes.set(id, node(id));
    return nodes.get(id);
  };
  const ctx = {
    console,
    document: {
      readyState: 'loading',
      body: node('body'),
      getElementById: get,
      createElement: (tag) => node(tag),
      addEventListener() {},
    },
    responses: {},
    requests: [],
    window: {},
  };
  ctx.fetch = async (url, options = {}) => {
    ctx.requests.push({ url, options });
    let spec = ctx.responses[url];
    if (typeof spec === 'function') spec = spec(options);
    if (!spec) return { ok: false, status: 404, json: async () => null };
    const status = spec.status ?? 200;
    return { ok: spec.ok ?? (status >= 200 && status < 300), status, json: async () => spec.body ?? null };
  };
  vm.createContext(ctx);
  vm.runInContext(src, ctx);
  ctx.pd = ctx.window.personalDashboard;
  return ctx;
}

const CORES = {
  scopes: {
    conversation: {
      selected_id: 'c1',
      cards: [
        { id: 'c1', name: 'Fast chat', model: 'm1', provider: 'OpenAI' },
        { id: 'c2', name: 'Deep chat', model: 'm2' },
      ],
    },
    local: {
      selected_id: 'l1',
      cards: [{ id: 'l1', name: 'Local agent', model: 'm3' }],
    },
  },
};

const freshCores = () => JSON.parse(JSON.stringify(CORES));

// The one core the host would run for an IDE turn in personal mode.
const AGENTIC = { state: 'ready', reason: null, core: { id: 'l1', name: 'Local agent', cli: 'oh-my-pi' } };

async function startPersonal(ctx, agentic = AGENTIC) {
  ctx.responses['/api/host-mode'] = { body: { mode: 'personal' } };
  ctx.responses['/api/mercury-settings/cores'] = { body: freshCores() };
  ctx.responses['/api/agentic-core'] = { body: agentic };
  await ctx.pd.start();
}

const readout = (ctx) => ctx.document.getElementById('ide-core-readout');

test('personal mode hides the lifecycle controls and marks the body', async () => {
  const ctx = fixture();
  await startPersonal(ctx);
  assert.equal(ctx.pd.isPersonal(), true);
  assert.equal(ctx.document.body.classList.contains('personal-dashboard'), true);
  for (const id of [
    'btn-new-core', 'btn-new-mind', 'core-preset-settings', 'core-preset-form',
    'mind-add-dialog', 'mind-anomalies-dialog', 'mind-restore-dialog',
    'openai-provider-form', 'provider-template-form',
  ]) {
    assert.equal(ctx.document.getElementById(id).hidden, true, `${id} should be hidden`);
  }
  // The dashboard controls appear; kept settings/direct-chat reads stay visible.
  assert.equal(ctx.document.getElementById('core-selects').hidden, false);
  assert.equal(ctx.document.getElementById('dreaming-form').hidden, false);
  assert.equal(ctx.document.getElementById('simple-chat-form').hidden, false);
});

test('standard mode leaves the existing controls alone and loads no cores', async () => {
  const ctx = fixture();
  ctx.responses['/api/host-mode'] = { body: { mode: 'standard' } };
  await ctx.pd.start();
  assert.equal(ctx.pd.isPersonal(), false);
  assert.equal(ctx.document.body.classList.contains('personal-dashboard'), false);
  assert.equal(ctx.document.getElementById('btn-new-core').hidden, false);
  assert.equal(ctx.document.getElementById('core-preset-form').hidden, false);
  assert.equal(ctx.document.getElementById('core-selects').hidden, true);
  assert.equal(ctx.requests.some(({ url }) => url === '/api/mercury-settings/cores'), false);
  assert.equal(ctx.requests.some(({ url }) => url === '/api/agentic-core'), false);
});

test('the Agentic core the host would run is published as read-only text', async () => {
  const ctx = fixture();
  await startPersonal(ctx);
  const state = ctx.pd.agenticState();
  assert.equal(state.state, 'ready');
  assert.equal(state.reason, null);
  assert.equal(state.core.id, 'l1');
  assert.equal(state.core.name, 'Local agent');
  assert.equal(ctx.pd.agenticCoreId(), 'l1');
  assert.equal(readout(ctx).textContent, 'Local agent');
  assert.equal(readout(ctx).classList.contains('is-error'), false);
});

test('an unset Agentic core reads as a clear error with no fallback', async () => {
  const ctx = fixture();
  const reason = 'No agentic core is selected. Choose one in Control Room settings.';
  await startPersonal(ctx, { state: 'unset', reason, core: null });
  assert.equal(ctx.pd.agenticCoreId(), '');
  assert.equal(readout(ctx).textContent, reason);
  assert.equal(readout(ctx).classList.contains('is-error'), true);
});

test('an unavailable Agentic core surfaces the host refusal', async () => {
  const ctx = fixture();
  ctx.responses['/api/host-mode'] = { body: { mode: 'personal' } };
  ctx.responses['/api/mercury-settings/cores'] = { body: freshCores() };
  ctx.responses['/api/agentic-core'] = { status: 502, body: { error: 'Mercury settings are unavailable: refused' } };
  await ctx.pd.start();
  assert.equal(ctx.pd.agenticState().state, 'unavailable');
  assert.equal(readout(ctx).textContent, 'Mercury settings are unavailable: refused');
  assert.equal(readout(ctx).classList.contains('is-error'), true);
});

test('a live task names its own core, and clearing it restores the Agentic core', async () => {
  const ctx = fixture();
  await startPersonal(ctx);
  ctx.pd.setRunningCore('Local agent on task');
  assert.equal(readout(ctx).textContent, 'Local agent on task');
  assert.equal(readout(ctx).classList.contains('is-error'), false);
  ctx.pd.setRunningCore(null);
  assert.equal(readout(ctx).textContent, 'Local agent');
});

test('a refused core selection is re-read rather than kept', async () => {
  const ctx = fixture();
  await startPersonal(ctx);
  ctx.responses['/api/mercury-settings/select'] = { body: { scope: 'local', selected: { id: 'c1' } } };
  ctx.responses['/api/agentic-core'] = { body: { state: 'unset', reason: 'Choose an agentic core.', core: null } };
  const local = ctx.document.getElementById('core-select-local');
  local.value = 'c1';
  await ctx.pd.changeCoreSelection('local');
  assert.equal(ctx.pd.agenticCoreId(), '');
  assert.equal(readout(ctx).textContent, 'Choose an agentic core.');
});

test('an unreachable host-mode endpoint falls back to standard', async () => {
  const ctx = fixture();
  ctx.responses['/api/host-mode'] = { status: 500, body: { error: 'nope' } };
  await ctx.pd.loadHostMode();
  assert.equal(ctx.pd.isPersonal(), false);
});

test('the header selects populate from the cores payload and preselect', async () => {
  const ctx = fixture();
  await startPersonal(ctx);
  const chat = ctx.document.getElementById('core-select-conversation');
  assert.deepEqual([...chat.options.map((o) => o.value)], ['c1', 'c2']);
  assert.deepEqual([...chat.options.map((o) => o.textContent)], ['Fast chat', 'Deep chat']);
  assert.equal(chat.options[0].title, 'm1 · OpenAI');
  assert.equal(chat.options[1].title, 'm2');
  assert.equal(chat.value, 'c1');
  const local = ctx.document.getElementById('core-select-local');
  assert.deepEqual([...local.options.map((o) => o.value)], ['l1']);
  assert.equal(local.value, 'l1');
});

test('a header select change POSTs {scope, coreId} and moves the selection', async () => {
  const ctx = fixture();
  await startPersonal(ctx);
  ctx.responses['/api/mercury-settings/select'] = { body: { scope: 'conversation', selected: { id: 'c2' } } };
  const chat = ctx.document.getElementById('core-select-conversation');
  chat.value = 'c2';
  await ctx.pd.changeCoreSelection('conversation');
  const post = ctx.requests.find(({ url }) => url === '/api/mercury-settings/select');
  assert.equal(post.options.method, 'POST');
  assert.deepEqual(JSON.parse(post.options.body), { scope: 'conversation', coreId: 'c2' });
  assert.equal(chat.value, 'c2');
  assert.equal(ctx.document.getElementById('core-select-error').textContent, '');
});

test('a failed change restores the previous core and surfaces the error', async () => {
  const ctx = fixture();
  await startPersonal(ctx);
  ctx.responses['/api/mercury-settings/select'] = { body: { scope: 'conversation', selected: { id: 'c2' } } };
  const chat = ctx.document.getElementById('core-select-conversation');
  chat.value = 'c2';
  await ctx.pd.changeCoreSelection('conversation');
  ctx.responses['/api/mercury-settings/select'] = { status: 500, body: { error: 'Mercury unreachable' } };
  chat.value = 'c1';
  await ctx.pd.changeCoreSelection('conversation');
  assert.equal(chat.value, 'c2');
  assert.equal(ctx.document.getElementById('core-select-error').textContent, 'Mercury unreachable');
});

test('context-menu items read eligibility and current state from the payload', async () => {
  const ctx = fixture();
  await startPersonal(ctx);
  const items = ctx.pd.coreCardMenuItems('c1');
  assert.deepEqual([...items.map((i) => i.scope)], ['conversation', 'local']);
  assert.deepEqual([...items.map((i) => i.label)], ['Set as chat core', 'Set as agentic core']);
  assert.equal(items[0].eligible, true);
  assert.equal(items[0].current, true);
  assert.match(items[0].text, /Set as chat core · current/);
  assert.equal(items[1].eligible, false);
  assert.equal(items[1].current, false);
  assert.equal(items[1].text, 'Set as agentic core');
});

test('the rendered menu disables ineligible items and marks the current core', async () => {
  const ctx = fixture();
  await startPersonal(ctx);
  assert.equal(ctx.pd.coreCardMenu({ clientX: 40, clientY: 60 }, 'l1'), true);
  const menu = ctx.document.body.children.at(-1);
  assert.equal(menu.className, 'core-card-menu');
  assert.equal(menu.style.left, '40px');
  assert.equal(menu.style.top, '60px');
  const [chat, agentic] = menu.children;
  assert.equal(menu.children.length, 2);
  // l1 is not a chat card: the item is disabled.
  assert.equal(chat.attrs['aria-disabled'], 'true');
  assert.equal(chat.disabled, true);
  assert.equal(chat.classList.contains('is-disabled'), true);
  assert.equal(chat.textContent, 'Set as chat core');
  // l1 is the current agentic core: the item is marked.
  assert.equal(agentic.attrs['aria-checked'], 'true');
  assert.match(agentic.textContent, /✓ Set as agentic core · current/);
});

test('standard mode leaves the context menu to the existing modal', async () => {
  const ctx = fixture();
  ctx.responses['/api/host-mode'] = { body: { mode: 'standard' } };
  await ctx.pd.start();
  assert.equal(ctx.pd.coreCardMenu({ clientX: 1, clientY: 2 }, 'c1'), false);
  assert.equal(ctx.document.body.children.length, 0);
});

test('a structured Mercury refusal renders its message, not "[object Object]"', async () => {
  const ctx = fixture();
  ctx.responses['/api/host-mode'] = { body: { mode: 'personal' } };
  ctx.responses['/api/mercury-settings/cores'] = {
    status: 401,
    body: { error: { type: 'mercury_proxy_error', message: 'The Control Room operator session is not authorized.' } },
  };
  await ctx.pd.start();
  const note = ctx.document.getElementById('core-select-error');
  assert.equal(note.textContent, 'The Control Room operator session is not authorized.');
  assert.equal(note.hidden, false);
});

test('a structured Mercury refusal on select surfaces its message too', async () => {
  const ctx = fixture();
  await startPersonal(ctx);
  ctx.responses['/api/mercury-settings/select'] = {
    status: 403, body: { error: { type: 'mercury_proxy_error', message: 'That core is not offered here.' } },
  };
  const chat = ctx.document.getElementById('core-select-conversation');
  chat.value = 'c2';
  await ctx.pd.changeCoreSelection('conversation');
  assert.equal(chat.value, 'c1');
  assert.equal(ctx.document.getElementById('core-select-error').textContent, 'That core is not offered here.');
});

test('a context-menu item names why a scope excludes a registry card', async () => {
  const ctx = fixture();
  const cores = freshCores();
  const reason = 'provider chatgpt-plan is not available for the local core';
  cores.scopes.local.excluded = [{ id: 'c1', name: 'Fast chat', reason }];
  ctx.responses['/api/host-mode'] = { body: { mode: 'personal' } };
  ctx.responses['/api/mercury-settings/cores'] = { body: cores };
  await ctx.pd.start();
  const items = ctx.pd.coreCardMenuItems('c1');
  assert.equal(items[0].eligible, true);
  assert.equal(items[0].reason, '');
  assert.equal(items[1].eligible, false);
  assert.equal(items[1].reason, reason);
  assert.match(items[1].text, /Set as agentic core — provider chatgpt-plan/);
  assert.equal(ctx.pd.coreCardMenu({ clientX: 5, clientY: 6 }, 'c1'), true);
  const menu = ctx.document.body.children.at(-1);
  const [, agentic] = menu.children;
  assert.equal(agentic.disabled, true);
  assert.equal(agentic.title, reason);
});

test('personal workbench mounts the existing chat and opens the selected conversation core', async () => {
  const ctx = fixture();
  const get = ctx.document.getElementById;
  const opened = [];
  ctx.window.openSimpleChat = (card) => opened.push(card?.id);
  get('agent-list').append(node('card'));
  await startPersonal(ctx);
  assert.equal(get('workbench-view').hidden, true);
  assert.equal(get('agent-list').children.length, 0);
  assert.deepEqual(get('chat-workbench').children, [get('simple-chat-view')]);
  assert.equal(get('simple-chat-conversations').hidden, true);
  assert.equal(get('simple-chat-saved').hidden, false);
  assert.equal(get('ide-agentic-controls').hidden, false);
  assert.deepEqual(opened, ['c1']);

  ctx.responses['/api/mercury-settings/select'] = { body: { ok: true } };
  get('core-select-conversation').value = 'c2';
  await ctx.pd.changeCoreSelection('conversation');
  assert.deepEqual(opened, ['c1', 'c2']);
  await ctx.pd.changeCoreSelection('local');
  assert.deepEqual(opened, ['c1', 'c2']);
  ctx.responses['/api/mercury-settings/select'] = { status: 409, body: { error: 'Unavailable' } };
  get('core-select-conversation').value = 'c1';
  await ctx.pd.changeCoreSelection('conversation');
  assert.equal(get('core-select-conversation').value, 'c2');
  assert.deepEqual(opened, ['c1', 'c2']);
});

test('an unset chat core does not silently open the first model', async () => {
  const ctx = fixture();
  const cores = freshCores();
  cores.scopes.conversation.selected_id = '';
  ctx.responses['/api/host-mode'] = { body: { mode: 'personal' } };
  ctx.responses['/api/mercury-settings/cores'] = { body: cores };
  ctx.responses['/api/agentic-core'] = { body: AGENTIC };
  const opened = [];
  ctx.window.openSimpleChat = (card) => opened.push(card);
  await ctx.pd.start();
  assert.deepEqual(opened, [null]);
  assert.equal(ctx.document.getElementById('core-select-conversation').value, '');
  assert.match(ctx.document.getElementById('core-select-error').textContent, /Choose/);
});
