const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const src = require('node:fs').readFileSync(`${__dirname}/../public/memory-settings.js`, 'utf8');

// A destination that still needs approval is informational: it never disables
// Save and never blocks setup memory from being created.

function node(id = '') {
  const listeners = new Map();
  const kids = [];
  const attributes = {};
  const classes = new Set();
  return {
    id, value: '', textContent: '', className: '', type: '', checked: false,
    required: false, hidden: false, disabled: false, open: false, returnValue: '',
    dataset: {}, attrs: attributes, children: kids, style: {},
    classList: {
      toggle(name, force) { const on = force === undefined ? !classes.has(name) : Boolean(force); if (on) classes.add(name); else classes.delete(name); return on; },
      add(name) { classes.add(name); },
      contains(name) { return classes.has(name); },
    },
    setAttribute(name, value) { attributes[name] = value; },
    addEventListener(type, handler) { if (!listeners.has(type)) listeners.set(type, []); listeners.get(type).push(handler); },
    emit(type, event = {}) { for (const handler of listeners.get(type) || []) handler({ type, preventDefault() {}, ...event }); },
    append(...items) { kids.push(...items); },
    replaceChildren(...items) { kids.length = 0; kids.push(...items); this.options = items; },
    showModal() { this.open = true; },
    close(code) { this.open = false; if (code !== undefined) this.returnValue = code; this.emit('close'); },
    focus() {},
  };
}

const SETTINGS = {
  enabled: true, writerPresetId: 'p1', reviewEnabled: false, reviewerPresetId: null,
  processingHost: null, revision: 'r1',
  roles: { writer: { label: 'Remote core', requiresConsent: true, approved: false, binding: 'b1' } },
  counts: {},
};

function fixture(setup = {}) {
  const nodes = new Map();
  const get = (id) => { if (!nodes.has(id)) nodes.set(id, node(id)); return nodes.get(id); };
  const ctx = {
    console,
    document: { hidden: false, getElementById: get, createElement: (tag) => node(tag), addEventListener() {} },
    element: get,
    runtimeOptions: [],
    show: (id, text) => { get(id).textContent = text || ''; },
    mode: 'settings-view',
    activeView: { base: '/api/mycelia/m1', controller: new AbortController() },
    responses: setup.responses || {},
    requests: [],
    window: {
      coreSettingsCatalog: () => ({ presets: [{ id: 'p1', name: 'Writer' }], assignments: { conversation: 'p1' } }),
      addEventListener: () => {},
      setInterval: () => 0,
      confirm: () => true,
    },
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
  return ctx;
}

const flush = async () => {
  for (let turn = 0; turn < 6; turn += 1) await new Promise((resolve) => setImmediate(resolve));
};

const saved = () => ({ ...SETTINGS });

test('Save is enabled by an edit even while a destination still needs approval', async () => {
  const ctx = fixture({ responses: { 'GET /api/mycelia/m1/memory-settings': saved() } });
  await flush();
  const save = ctx.element('memory-processing-save');
  assert.equal(save.disabled, true, 'no edits yet');
  ctx.element('memory-processing-form').emit('input');
  assert.equal(save.disabled, false, 'an edit enables Save regardless of pending approval');
  assert.match(ctx.element('memory-processing-status').textContent, /needs permission/);
});

test('setup memory is created even when a destination needs approval', async () => {
  const ctx = fixture({
    responses: {
      'GET /api/mycelia/m1/memory-settings': saved(),
      'POST /api/mycelia/m1/memory-settings/preview': {
        roles: { writer: { label: 'Remote core', requiresConsent: true, approved: false, binding: 'b1' } },
      },
      'PUT /api/mycelia/m1/memory-settings': saved(),
    },
  });
  await flush();
  const ok = await ctx.window.configureSetupMemory(ctx.activeView);
  assert.equal(ok, true, 'setup memory does not fail on pending approval');
  const put = ctx.requests.find(({ options }) => options.method === 'PUT');
  assert.equal(JSON.stringify(put.options.body.approvals), '{}', 'no approval is forced');
  assert.equal(ctx.element('memory-processing-dialog').open, false, 'setup does not gate on the approval dialog');
});
