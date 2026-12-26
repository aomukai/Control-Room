const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const { randomUUID } = require('node:crypto');
const src = require('node:fs').readFileSync(`${__dirname}/../public/conversations.js`, 'utf8');

// Non-direct (agent/imported) and local-CLI transcripts are no longer read-only:
// the composer is shown and sending continues them in a fresh Control Room
// conversation with fresh context.

function node(id = '') {
  const listeners = new Map();
  const kids = [];
  const attributes = {};
  const classes = new Set();
  return {
    id, value: '', textContent: '', className: '', type: '', checked: false,
    hidden: false, disabled: false, readOnly: false, placeholder: '', options: [],
    dataset: {}, style: {}, attrs: attributes, children: kids,
    classList: {
      toggle(name, force) { const on = force === undefined ? !classes.has(name) : Boolean(force); if (on) classes.add(name); else classes.delete(name); return on; },
      add(name) { classes.add(name); },
      contains(name) { return classes.has(name); },
    },
    setAttribute(name, value) { attributes[name] = value; },
    addEventListener(type, handler) { if (!listeners.has(type)) listeners.set(type, []); listeners.get(type).push(handler); },
    emit(type, event = {}) { for (const handler of listeners.get(type) || []) handler({ type, preventDefault() {}, target: this, ...event }); },
    append(...items) { kids.push(...items); },
    replaceChildren(...items) { kids.length = 0; kids.push(...items); this.options = items; },
    querySelector() { return null; },
    requestSubmit() { this.emit('submit'); },
    focus() {},
  };
}

class CustomEvent {
  constructor(type, options = {}) { this.type = type; this.detail = options.detail; }
}

const PLAN_CORE = 'chatgpt-plan:gpt-5';

function fixture(chat) {
  const nodes = new Map();
  const get = (id) => { if (!nodes.has(id)) nodes.set(id, node(id)); return nodes.get(id); };
  const ctx = {
    console, CustomEvent,
    AbortController,
    crypto: { randomUUID },
    document: {
      body: node('body'), activeElement: null, hidden: false,
      getElementById: get,
      createElement: (tag) => node(tag),
      addEventListener() {},
      dispatchEvent() {},
    },
    events: [],
    responses: {},
    requests: [],
    timers: [],
    store: new Map(),
    element: get,
    mode: 'chat-workbench',
    workbenchAgent: 'direct',
    activeView: { id: 'm1', base: '/api/mycelia/m1/conversations', appliedQuery: '', controller: new AbortController() },
    sessionStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
    setTimeout: (handler) => { ctx.timers.push(handler); return ctx.timers.length; },
    clearTimeout: () => {},
    window: {
      Attachments: { create: () => ({ items: [], clear() {}, resolve: async () => ({ note: '', error: '' }) }) },
      Markdown: null,
      activeCorePreset: null,
      showMemoryNotice: () => {},
      clearCorePreset: () => {},
      addEventListener: () => {},
    },
    // app.js globals the transcript renderer reaches for.
    recordedSpeaker: () => '',
    provenanceDetails: () => null,
    memoryInspector: () => node('span'),
    show: (id, text) => { get(id).textContent = text || ''; },
    recall: () => {},
  };
  ctx.request = async (url, options = {}) => {
    ctx.requests.push({ url, options });
    const method = options.method || (options.body !== undefined ? 'POST' : 'GET');
    const spec = ctx.responses[`${method} ${url}`] ?? ctx.responses[url];
    if (!spec) return {};
    return typeof spec === 'function' ? spec({ url, options }) : spec;
  };
  vm.createContext(ctx);
  vm.runInContext(src, ctx);
  ctx.chat = chat;
  return ctx;
}

const flush = async () => {
  for (let turn = 0; turn < 6; turn += 1) await new Promise((resolve) => setImmediate(resolve));
};

async function load(ctx) {
  ctx.responses['/api/mycelia/m1/conversations'] = {
    conversations: ctx.chat.rows, cores: [{ id: PLAN_CORE, name: 'Plan', provider: 'chatgpt-plan' }],
  };
  ctx.responses[`/api/mycelia/m1/conversations/${ctx.chat.id}`] = ctx.chat.body;
  ctx.window.setConversationMycelium({ id: 'm1', name: 'Mind', readOnly: false, identity: { id: 'i1', name: 'Me' } });
  await flush();
  ctx.element('personal-chat-select').value = ctx.chat.id;
  ctx.element('personal-chat-select').emit('change');
  await flush();
}

const turn = (core) => ({
  id: `t-${core}`, chat: 'x', question: 'hi', answer: 'yo', core, state: 'complete',
  capture: false, receipts: [], evidence: [],
});

test('a native transcript keeps its composer and offers a fresh-context notice', async () => {
  const ctx = fixture({
    id: 'native1',
    rows: [{ id: 'native1', title: 'Agent run', kind: 'native' }],
    body: { id: 'native1', kind: 'native', turns: [turn(PLAN_CORE)] },
  });
  await load(ctx);
  assert.equal(ctx.element('personal-chat-form').hidden, false, 'composer stays available');
  assert.equal(ctx.element('personal-chat-send').disabled, false, 'send is not gated by the transcript kind');
  assert.match(ctx.element('personal-chat-transcript').textContent, /fresh context/);
});

test('an imported transcript keeps its composer and offers a fresh-context notice', async () => {
  const ctx = fixture({
    id: 'import1',
    rows: [{ id: 'import1', title: 'ChatGPT', kind: 'chatgpt-import' }],
    body: { id: 'import1', kind: 'chatgpt-import', turns: [turn(PLAN_CORE)] },
  });
  await load(ctx);
  assert.equal(ctx.element('personal-chat-form').hidden, false);
  assert.equal(ctx.element('personal-chat-send').disabled, false);
  assert.match(ctx.element('personal-chat-transcript').textContent, /fresh context/);
});

test('sending from a non-direct transcript starts a new conversation', async () => {
  const ctx = fixture({
    id: 'native1',
    rows: [{ id: 'native1', title: 'Agent run', kind: 'native' }],
    body: { id: 'native1', kind: 'native', turns: [turn(PLAN_CORE)] },
  });
  await load(ctx);
  ctx.responses['POST /api/mycelia/m1/conversations'] = { id: 'fresh1' };
  ctx.responses['POST /api/mycelia/m1/conversations/fresh1/turns'] = { id: 'fresh1', kind: 'direct', turns: [turn(PLAN_CORE)] };
  ctx.element('personal-chat-message').value = 'hello';
  ctx.element('personal-chat-form').emit('submit');
  await flush();
  const posted = ctx.requests.find(({ url }) => /\/turns$/.test(url));
  assert.equal(posted?.url, '/api/mycelia/m1/conversations/fresh1/turns', 'the fresh conversation receives the turn');
  assert.equal(ctx.requests.some(({ url }) => url === '/api/mycelia/m1/conversations/native1/turns'), false);
});

test('a direct transcript continues in place with no fresh-context notice', async () => {
  const ctx = fixture({
    id: 'direct1',
    rows: [{ id: 'direct1', title: 'Chat', kind: 'direct' }],
    body: { id: 'direct1', kind: 'direct', turns: [turn(PLAN_CORE)] },
  });
  await load(ctx);
  assert.equal(ctx.element('personal-chat-form').hidden, false);
  assert.equal(ctx.element('personal-chat-send').disabled, false);
  assert.doesNotMatch(ctx.element('personal-chat-transcript').textContent, /fresh context/);
});
