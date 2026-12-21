const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const src = require('node:fs').readFileSync(`${__dirname}/../public/storage.js`, 'utf8');

// The storage module binds the Settings markup to the host routes, so the
// fixture records every element it touches and every request it makes.
function node(id = '') {
  const listeners = new Map();
  const kids = [];
  const attributes = {};
  const classes = new Set();
  return {
    id, value: '', textContent: '', className: '', type: '', checked: false,
    hidden: false, disabled: false, dataset: {}, attrs: attributes, children: kids,
    classList: {
      toggle(name, force) {
        const on = force === undefined ? !classes.has(name) : Boolean(force);
        if (on) classes.add(name); else classes.delete(name);
        return on;
      },
      add(name) { classes.add(name); },
      contains(name) { return classes.has(name); },
    },
    setAttribute(name, value) { attributes[name] = value; },
    getAttribute(name) { return attributes[name]; },
    addEventListener(type, handler) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(handler);
    },
    emit(type, event = {}) {
      for (const handler of listeners.get(type) || []) handler({ type, ...event });
    },
    append(...items) { kids.push(...items); },
    replaceChildren(...items) { kids.length = 0; kids.push(...items); },
    querySelectorAll(selector) {
      const found = [];
      const walk = (item) => {
        for (const child of item.children || []) {
          if (selector === 'input[type=checkbox]' && child.type === 'checkbox') found.push(child);
          walk(child);
        }
      };
      walk(this);
      return found;
    },
    focus() {},
  };
}

class CustomEvent {
  constructor(type, options = {}) { this.type = type; this.detail = options.detail; }
}

function fixture() {
  const nodes = new Map();
  const get = (id) => {
    if (!nodes.has(id)) nodes.set(id, node(id));
    return nodes.get(id);
  };
  ['backups', 'runtime', 'memories'].forEach((name) => { get(`storage-panel-${name}`).hidden = true; });
  const tabs = ['minds', 'backups', 'runtime', 'memories'].map((name) => {
    const tab = get(`storage-tab-${name}`);
    tab.dataset.storageTab = name;
    return tab;
  });
  const ctx = {
    console, CustomEvent,
    document: {
      body: node('body'),
      getElementById: get,
      createElement: (tag) => node(tag),
      createTextNode: (text) => ({ text }),
      addEventListener() {},
      dispatchEvent(event) { ctx.events.push(event); },
      querySelectorAll: (selector) => (selector === '[data-storage-tab]' ? tabs : []),
    },
    events: [],
    responses: {},
    requests: [],
    navigator: { clipboard: { writeText: async () => {} } },
    window: { confirm: () => true, addEventListener() {} },
  };
  ctx.request = async (url, options = {}) => {
    ctx.requests.push({ url, options });
    const spec = ctx.responses[`${options.method || 'GET'} ${url}`] ?? ctx.responses[url];
    if (!spec) return {};
    if (spec.error) throw new Error(spec.error);
    return spec.body;
  };
  ctx.element = get;
  vm.createContext(ctx);
  vm.runInContext(src, ctx);
  return ctx;
}

const flush = async () => {
  for (let turn = 0; turn < 5; turn += 1) await new Promise((resolve) => setImmediate(resolve));
};

const STORAGE = {
  roots: { data: '/data', mycelium: '/mycelium', legacy: false },
  volume: { ok: true, error: null },
  settings: { myceliumRoot: '/mycelium', backupRoot: '/backups', backupIntervalHours: 24, backupRetention: 3 },
  minds: [{ id: 'a', name: 'Alpha', path: '/mycelium/a/store.sqlite3', bytes: 2048, active: true, layout: 'manifest', available: true }],
  backups: {
    policy: { root: '/backups', intervalHours: 24, retention: 3, external: true },
    minds: [{ id: 'a', name: 'Alpha', destination: '/backups/a', lastBackup: '2026-12-20T10:00:00+00:00', verified: 2, archives: [] }],
  },
};

test('the tab list swaps the visible panel and announces the change', async () => {
  const ctx = fixture();
  ctx.responses['/api/storage'] = { body: STORAGE };
  assert.equal(ctx.document.getElementById('storage-panel-backups').hidden, true);
  await ctx.window.selectStoragePanel('backups');
  await flush();
  assert.equal(ctx.document.getElementById('storage-panel-backups').hidden, false);
  assert.equal(ctx.document.getElementById('storage-panel-minds').hidden, true);
  const tab = ctx.document.getElementById('storage-tab-backups');
  assert.equal(tab.getAttribute('aria-selected'), 'true');
  assert.equal(tab.classList.contains('is-active'), true);
  assert.equal(ctx.document.getElementById('storage-tab-minds').getAttribute('aria-selected'), 'false');
  assert.deepEqual(ctx.events.map((event) => [event.type, event.detail.name]), [['storage-panel-change', 'backups']]);
  assert.deepEqual(ctx.requests.map((request) => request.url), ['/api/storage']);
});

test('the minds panel summarises the roots, the minds and the backup policy', async () => {
  const ctx = fixture();
  ctx.responses['/api/storage'] = { body: STORAGE };
  await ctx.window.selectStoragePanel('minds');
  await flush();
  assert.match(ctx.document.getElementById('storage-roots').textContent, /Mycelium: \/mycelium/);
  assert.match(ctx.document.getElementById('storage-summary').textContent, /1 registered mind · 1 active/);
  const minds = ctx.document.getElementById('storage-minds');
  assert.equal(minds.children.length, 1);
  assert.equal(minds.children[0].className, 'storage-row');
  assert.match(minds.children[0].children[2].textContent, /2\.0 KiB/);
  assert.equal(ctx.document.getElementById('backup-root').value, '/backups');
  assert.equal(ctx.document.getElementById('backup-interval').value, '24');
  assert.equal(ctx.document.getElementById('backup-retention').value, '3');
  assert.equal(ctx.document.getElementById('backup-minds').children.length, 1);
  assert.equal(ctx.events[0].detail.name, 'minds');
});

test('a failed load lands in the panel error line', async () => {
  const ctx = fixture();
  ctx.responses['/api/storage'] = { error: 'The Mycelium folder is unavailable.' };
  await ctx.window.selectStoragePanel('minds');
  await flush();
  assert.equal(ctx.document.getElementById('storage-error').textContent, 'The Mycelium folder is unavailable.');
  assert.equal(ctx.document.getElementById('storage-error').classList.contains('error'), true);
});

test('runtime deletion stays disabled even for obsolete server eligibility', async () => {
  const ctx = fixture();
  ctx.responses['/api/storage/runtime'] = { body: { items: [
    { id: 'recall-cache-1', state: 'inactive', bytes: 512, used: '2026-12-01T00:00:00+00:00', deletable: true, mind: 'a' },
    { id: 'remember-2', state: 'active', bytes: 4096, used: '2026-12-21T00:00:00+00:00', deletable: false },
  ] } };
  await ctx.window.selectStoragePanel('runtime');
  await flush();
  assert.match(ctx.document.getElementById('runtime-summary').textContent, /1 active · 0 resumable · 0 retained · 1 inactive/);
  const box = ctx.document.getElementById('runtime-items').children[0].children[0].children[0];
  const blocked = ctx.document.getElementById('runtime-items').children[1].children[0].children[0];
  assert.equal(box.type, 'checkbox');
  assert.equal(box.disabled, true);
  assert.equal(blocked.disabled, true);
  assert.equal(ctx.document.getElementById('runtime-delete').disabled, true);
  box.checked = true;
  box.emit('change');
  assert.equal(ctx.document.getElementById('runtime-delete').disabled, true);
  assert.equal(ctx.requests.length, 1);
});

test('migration is a dry run only and renders the backend target', async () => {
  const ctx = fixture();
  ctx.responses['/api/storage'] = {body: {...STORAGE, minds:[{...STORAGE.minds[0], layout:'legacy'}]}};
  ctx.responses['/api/storage/migrate'] = {body:{source:'/old',target:'/new',requiredBytes:10,freeBytes:99,sufficient:true}};
  ctx.window.selectStoragePanel('minds');
  await flush();
  const row = ctx.element('storage-minds').children[0];
  row.children[3].children.find(child => child.textContent === 'Preview migration').emit('click');
  await flush();
  assert.match(ctx.element('migration-plan').textContent, /Execution disabled.*old.*new/);
  assert.equal(ctx.requests.at(-1).options.body.dryRun, true);
  assert.equal(ctx.requests.length, 2);
});

test('a failed refresh removes stale healthy status and controls', async () => {
  const ctx = fixture();
  ctx.responses['/api/storage'] = {body: STORAGE};
  await ctx.window.refreshStorage();
  ctx.responses['/api/storage'] = {error: 'Disconnected'};
  await ctx.window.refreshStorage();
  assert.equal(ctx.element('storage-minds').children.length, 0);
  assert.equal(ctx.element('backup-policy-form').hidden, true);
  assert.equal(ctx.element('backup-error').textContent, 'Disconnected');
});

test('selecting Memories directly releases the preceding temporary card grant', async () => {
  const ctx = fixture();
  const listeners = new Map();
  ctx.document.addEventListener = (name, fn) => listeners.set(name, fn);
  ctx.document.dispatchEvent = event => listeners.get(event.type)?.(event);
  ctx.queueMicrotask = queueMicrotask;
  ctx.show = (id, text) => { ctx.element(id).textContent = text; };
  ctx.mode = 'settings-view';
  const route = {presetId: 'sample-card'};
  ctx.window.nativeMemoryDestination = () => route;
  ctx.window.memorySurfaceActive = () => ctx.window.storagePanelActive('memories');
  const dialog = ctx.element('memory-access-dialog');
  dialog.showModal = () => queueMicrotask(() => {
    dialog.returnValue = 'allow';
    dialog.emit('close');
  });
  ctx.responses['/api/storage'] = {body: STORAGE};
  ctx.responses['/api/memory-access/check'] = {body: {destination:'cloud'}};
  ctx.responses['/api/memory-access/choose'] = {body: {grant:'disposable'}};
  vm.runInContext(require('node:fs').readFileSync(`${__dirname}/../public/memory-access.js`, 'utf8'), ctx);
  ctx.window.selectStoragePanel('backups');
  await flush();
  await ctx.window.authorizeMemoryDestination(route);
  assert.equal(ctx.window.memoryGrantFor(route), 'disposable');
  ctx.window.selectStoragePanel('memories');
  await flush();
  assert.equal(ctx.window.memoryGrantFor(route), undefined);
  assert.equal(ctx.requests.filter(call => call.url === '/api/memory-access/release').length, 1);
});
