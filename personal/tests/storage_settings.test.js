const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const src = require('node:fs').readFileSync(`${__dirname}/../public/storage.js`, 'utf8');

const PENDING_KEY = 'control-room.storage-operation.v1';

// The storage module binds the Settings markup to the host routes, so the
// fixture records every element it touches and every request it makes.
function node(id = '') {
  const listeners = new Map();
  const kids = [];
  const attributes = {};
  const classes = new Set();
  return {
    id, value: '', textContent: '', className: '', type: '', checked: false,
    hidden: false, disabled: false, open: false, dataset: {}, attrs: attributes, children: kids,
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
    insertBefore(...items) { kids.push(...items); },
    querySelector(selector) {
      const match = /^\[data-([\w-]+)="(.*)"\]$/.exec(selector);
      const walk = (item) => {
        for (const child of item.children || []) {
          if (match && child.dataset[match[1]] === match[2]) return child;
          const found = walk(child);
          if (found) return found;
        }
        return null;
      };
      return walk(this);
    },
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
    showModal() { this.open = true; },
    close() { this.open = false; },
    click() { this.emit('click'); },
    focus() {},
  };
}

class CustomEvent {
  constructor(type, options = {}) { this.type = type; this.detail = options.detail; }
}

function fixture(setup = {}) {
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
  const store = new Map(Object.entries(setup.stored || {}));
  if (setup.pending) store.set(PENDING_KEY, JSON.stringify(setup.pending));
  const ctx = {
    console, CustomEvent,
    document: {
      body: node('body'),
      activeElement: null,
      getElementById: get,
      createElement: (tag) => node(tag),
      createTextNode: (text) => ({ text }),
      addEventListener() {},
      dispatchEvent(event) { ctx.events.push(event); },
      querySelectorAll: (selector) => (selector === '[data-storage-tab]' ? tabs : []),
    },
    events: [],
    responses: setup.responses || {},
    requests: [],
    reloads: [],
    store,
    timers: [],
    windowListeners: {},
    localStorage: {
      getItem: (key) => (store.has(key) ? store.get(key) : null),
      setItem: (key, value) => store.set(key, String(value)),
      removeItem: (key) => store.delete(key),
    },
    // The polling loop reschedules itself; the test decides when time passes.
    setTimeout: (handler) => ctx.timers.push(handler),
    tick() { for (const handler of ctx.timers.splice(0)) handler(); },
    navigator: { clipboard: { writeText: async () => {} } },
    window: {
      confirm: () => true,
      location: { hash: '', reload: () => ctx.reloads.push(Date.now()) },
      addEventListener: (type, handler) => {
        if (!ctx.windowListeners[type]) ctx.windowListeners[type] = [];
        ctx.windowListeners[type].push(handler);
      },
    },
  };
  ctx.request = async (url, options = {}) => {
    ctx.requests.push({ url, options });
    const spec = ctx.responses[`${options.method || 'GET'} ${url}`] ?? ctx.responses[url];
    if (!spec) return {};
    if (typeof spec === 'function') return spec({ url, options });
    if (spec.error) throw Object.assign(new Error(spec.error), { serverMessage: spec.serverMessage });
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
  service: 'control-room.service',
  readOnly: false,
};

const body = (overrides = {}) => ({ ...STORAGE, ...overrides });

// The destination the module is about to be told to move to.
const PLAN = {
  myceliumRoot: '/new/mycelium', previous: '/mycelium', exists: false, legacy: false,
  freeBytes: 2 ** 40, filesystem: 'ext4', mindsToRelocate: ['a'], mindsToMigrate: [],
};
const TARGET = PLAN.myceliumRoot;
const STARTED = new Date(Date.now() - 60_000).toISOString();

const operation = (steps, extra = {}) => ({
  operation: 'cutover', scope: null, target: TARGET, state: 'running',
  started: STARTED, updated: new Date().toISOString(), error: null, restart: null, steps, ...extra,
});
const FINISHED = [{ name: 'stop', state: 'done' }, { name: 'relocate', state: 'done' },
                  { name: 'migrate', state: 'done' }, { name: 'start', state: 'done' }];

const handlers = (overrides = {}) => ({
  '/api/storage': { body: body() },
  '/api/storage/root': { body: PLAN },
  '/api/storage/adopt': { body: { candidates: [] } },
  ...overrides,
});

// Check the destination, then ask for the move, the way an operator would.
async function moveOnce(ctx) {
  await ctx.window.selectStoragePanel('minds');
  await flush();
  ctx.element('storage-root-path').value = TARGET;
  ctx.element('storage-root-check').emit('click');
  await flush();
  ctx.element('storage-migrate').emit('click');
  ctx.element('storage-migrate-move').emit('click');
  await flush();
}

const phases = (ctx) => ctx.element('storage-progress-steps').children
  .map((item) => [item.dataset.phase, item.className]);

// A request body built inside the module's own realm, read back in this one.
const sent = (call) => JSON.parse(JSON.stringify(call.options.body));

const resumed = { kind: 'cutover', target: TARGET, migrate: true, priorStarted: null, started: null,
                  launched: new Date(Date.now() - 30_000).toISOString() };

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
  const probes = () => ctx.requests.map((request) => request.url);
  assert.deepEqual(probes(), ['/api/storage/operation', '/api/storage']);
});

test('the minds panel summarises the location, the minds and the backup policy', async () => {
  const ctx = fixture();
  ctx.responses['/api/storage'] = { body: STORAGE };
  await ctx.window.selectStoragePanel('minds');
  await flush();
  assert.match(ctx.document.getElementById('storage-roots').textContent, /Mycelium: \/mycelium/);
  assert.match(ctx.document.getElementById('storage-roots').textContent, /available, volume identity checked/);
  assert.match(ctx.document.getElementById('storage-location-status').textContent, /lives in its own folder/);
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

const RUNTIME = { items: [
  { id: 'recall-cache-1', state: 'inactive', bytes: 512, used: '2026-12-01T00:00:00+00:00', deletable: true, mind: 'a' },
  { id: 'remember-2', state: 'active', bytes: 4096, used: '2026-12-21T00:00:00+00:00', deletable: false },
] };

// Reach the runtime panel, loading the inventory the host reports.
async function runtimePanel(ctx, items = RUNTIME.items) {
  ctx.responses['/api/storage/runtime'] = { body: { items } };
  await ctx.window.selectStoragePanel('runtime');
  await flush();
}

test('only provably-inactive runtime items are offered for cleanup', async () => {
  const ctx = fixture();
  await runtimePanel(ctx);
  assert.match(ctx.document.getElementById('runtime-summary').textContent,
    /1 active · 0 resumable · 0 retained · 1 inactive/);
  const box = ctx.document.getElementById('runtime-items').children[0].children[0].children[0];
  const blocked = ctx.document.getElementById('runtime-items').children[1].children[0].children[0];
  assert.equal(box.type, 'checkbox');
  assert.equal(box.disabled, false, 'a deletable item must be selectable');
  assert.equal(blocked.disabled, true, 'an item the server keeps must not be selectable');
  const button = ctx.document.getElementById('runtime-delete');
  assert.equal(button.disabled, true, 'nothing is selected yet');
  box.checked = true;
  box.emit('change');
  assert.equal(button.disabled, false);
  assert.equal(button.textContent, 'Clean up 1 item');
  box.checked = false;
  box.emit('change');
  assert.equal(button.disabled, true);
});

test('cleanup deletes the checked items and reports the count', async () => {
  const ctx = fixture();
  await runtimePanel(ctx);
  ctx.responses['DELETE /api/storage/runtime'] = { body: { removed: [{ id: 'recall-cache-1', kind: 'recall', bytes: 512 }] } };
  const box = ctx.document.getElementById('runtime-items').children[0].children[0].children[0];
  box.checked = true;
  box.emit('change');
  const button = ctx.document.getElementById('runtime-delete');
  button.emit('click', { currentTarget: button });
  await flush();
  const removal = ctx.requests.find((request) => request.options.method === 'DELETE');
  assert.ok(removal, 'a DELETE must be issued');
  assert.deepEqual(sent(removal), { ids: ['recall-cache-1'], confirm: true });
  assert.match(ctx.document.getElementById('runtime-summary').textContent, /Removed 1 inactive item/);
});

test('the move dialog names the legacy minds it converts, and the panel has one entry point', async () => {
  const ctx = fixture({ responses: handlers({
    '/api/storage': { body: body({ minds: [{ ...STORAGE.minds[0], layout: 'legacy' }] }) },
    // A plain root switch would strand this mind, so the host names it; a move
    // relocates it and converts the legacy mind the registered list knows.
    '/api/storage/root': { body: { ...PLAN, mindsToRelocate: [], mindsToMigrate: ['Alpha'] } },
  }) });
  await ctx.window.selectStoragePanel('minds');
  await flush();
  const actions = ctx.element('storage-minds').children[0].children[3];
  assert.equal(actions.children.some((child) => child.textContent === 'Preview migration'), false);
  ctx.element('storage-root-path').value = TARGET;
  ctx.element('storage-root-check').emit('click');
  await flush();
  const shown = ctx.element('storage-root-status').textContent;
  assert.match(shown, /\/new\/mycelium will be created/);
  assert.doesNotMatch(shown, /legacy/i);
  assert.deepEqual(ctx.requests.map((request) => request.url),
    ['/api/storage/operation', '/api/storage', '/api/storage/root', '/api/storage/adopt']);
  ctx.element('storage-migrate').emit('click');
  assert.match(ctx.element('storage-migrate-notes').textContent,
    /Legacy mind converted on the way: Alpha\./);
  assert.equal(ctx.requests.filter((request) => request.url === '/api/storage/cutover').length, 0);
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

test('checking a destination offers the move, the backup and the connection', async () => {
  const ctx = fixture({ responses: handlers({
    '/api/storage/adopt': { body: { candidates: [{ path: '/new/mycelium/a', id: 'a', valid: true }] } },
  }) });
  await ctx.window.selectStoragePanel('minds');
  await flush();
  assert.equal(ctx.element('storage-migrate').disabled, true);
  ctx.element('storage-root-path').value = TARGET;
  ctx.element('storage-root-check').emit('click');
  await flush();
  assert.equal(ctx.element('storage-migrate').disabled, false);
  const shown = ctx.element('storage-root-status').textContent;
  assert.match(shown, /Free space: 1.0 TiB/);
  assert.match(shown, /1 independent mind move with the folder/);
  assert.match(shown, /1 existing Mycelium mind found here/);
  const check = ctx.requests.find((request) => request.url === '/api/storage/root');
  assert.deepEqual(sent(check), { path: TARGET, dryRun: true });
  ctx.element('storage-migrate').emit('click');
  assert.equal(ctx.element('storage-migrate-dialog').open, true);
  assert.equal(ctx.element('storage-migrate-move').hidden, false);
  assert.equal(ctx.element('storage-migrate-connect').hidden, false);
  assert.equal(ctx.element('storage-migrate-backup').disabled, false);
  assert.match(ctx.element('storage-migrate-notes').textContent,
    /Moving stops and restarts Control Room \(control-room\.service\)/);
  assert.equal(ctx.requests.filter((request) => request.url === '/api/storage/cutover').length, 0);
  ctx.element('storage-migrate-connect').emit('click');
  await flush();
  const adopted = ctx.requests.filter((request) => request.url === '/api/storage/adopt').at(-1);
  assert.deepEqual(sent(adopted), { path: TARGET, confirm: true });
  assert.equal(ctx.element('storage-root-status').textContent, `Connected the existing Mycelium at ${TARGET}.`);
  assert.equal(ctx.store.has(PENDING_KEY), false);
});

test('a move follows the backend through all seven phases and reloads only on its word', async () => {
  let root = '/mycelium';
  let current = null;
  let submissions = 0;
  const ctx = fixture({ responses: handlers({
    '/api/storage': () => body({ roots: { ...STORAGE.roots, mycelium: root } }),
    '/api/storage/operation': () => current || { state: 'idle' },
    '/api/storage/cutover': () => { submissions += 1; current = operation([{ name: 'stop', state: 'done' }]); return { started: true }; },
  }) });
  await moveOnce(ctx);
  assert.equal(submissions, 1);
  assert.equal(ctx.element('storage-migrate-dialog').open, false);
  assert.equal(ctx.element('storage-progress').open, true);
  assert.deepEqual(phases(ctx), [['validate', 'is-done'], ['stop', 'is-done'], ['transfer', 'is-active'],
                                 ['verify', ''], ['activate', ''], ['restart', ''], ['reconnect', '']]);
  assert.equal(ctx.element('storage-progress-summary').textContent, 'Transferring Mycelium… (3 of 7)');
  // The operation identity is written down before the host is stopped, and the
  // backend's own start stamp replaces the guess as soon as it answers.
  const stored = JSON.parse(ctx.store.get(PENDING_KEY));
  assert.equal(stored.target, TARGET);
  assert.equal(stored.started, STARTED);
  // While the move runs every submission is refused, in the dialog and behind it.
  assert.equal(ctx.element('storage-migrate-move').disabled, true);
  ctx.element('storage-migrate-move').emit('click');
  ctx.element('storage-migrate').emit('click');
  await flush();
  assert.equal(submissions, 1);
  // Success is the backend's word: the phases close only with its finished record.
  root = TARGET;
  current = operation(FINISHED, { state: 'done' });
  ctx.tick();
  await flush();
  assert.equal(ctx.element('storage-progress-steps').querySelector('[data-phase="reconnect"]').className, 'is-done');
  assert.deepEqual(phases(ctx).slice(0, 2), [['validate', 'is-done'], ['stop', 'is-done']]);
  assert.equal(ctx.element('storage-progress-summary').textContent, 'Reloading…');
  assert.equal(ctx.reloads.length, 1);
  assert.equal(ctx.store.has(PENDING_KEY), false);
});

test('a finished operation still waits for the host to report the new location', async () => {
  let root = '/mycelium';
  let current = null;
  const ctx = fixture({ responses: handlers({
    '/api/storage': () => body({ roots: { ...STORAGE.roots, mycelium: root } }),
    '/api/storage/operation': () => current || { state: 'idle' },
    '/api/storage/cutover': () => { current = operation([{ name: 'stop', state: 'done' }]); return { started: true }; },
  }) });
  await moveOnce(ctx);
  current = operation(FINISHED, { state: 'done' });
  ctx.tick();
  await flush();
  assert.equal(ctx.reloads.length, 0);
  assert.equal(ctx.element('storage-progress-summary').textContent, 'Waiting for the backend to confirm the new location…');
  assert.equal(ctx.element('storage-progress-error').textContent, '');
  root = TARGET;
  ctx.tick();
  await flush();
  assert.equal(ctx.reloads.length, 1);
  assert.equal(ctx.element('storage-progress-summary').textContent, 'Reloading…');
});

test('a reload resumes the recorded cutover without submitting a second one', async () => {
  let current = operation([{ name: 'stop', state: 'done' }]);
  let submissions = 0;
  const ctx = fixture({ pending: resumed, responses: handlers({
    '/api/storage/operation': () => current,
    '/api/storage/cutover': () => { submissions += 1; return { started: true }; },
  }) });
  await flush();
  assert.equal(submissions, 0);
  assert.equal(ctx.element('storage-progress').open, true);
  assert.equal(ctx.element('storage-migrate-move').disabled, true);
  assert.equal(ctx.element('storage-progress-summary').textContent, 'Transferring Mycelium… (3 of 7)');
  assert.equal(JSON.parse(ctx.store.get(PENDING_KEY)).started, STARTED);
  current = operation(FINISHED, { state: 'done' });
  ctx.responses['/api/storage'] = { body: body({ roots: { ...STORAGE.roots, mycelium: TARGET } }) };
  ctx.tick();
  await flush();
  assert.equal(ctx.reloads.length, 1);
  assert.equal(ctx.store.has(PENDING_KEY), false);
});

test('a host already running a cutover is adopted instead of restarted', async () => {
  let submissions = 0;
  const ctx = fixture({ responses: handlers({
    '/api/storage/operation': () => operation([{ name: 'stop', state: 'done' }]),
    '/api/storage/cutover': () => { submissions += 1; return { started: true }; },
  }) });
  await flush();
  assert.equal(submissions, 0);
  assert.equal(ctx.element('storage-progress').open, true);
  const stored = JSON.parse(ctx.store.get(PENDING_KEY));
  assert.equal(stored.target, TARGET);
  assert.equal(stored.started, STARTED);
});

test('a temporary disconnection keeps observing the recorded operation', async () => {
  let current = operation([{ name: 'stop', state: 'done' }]);
  let submissions = 0;
  let reachable = true;
  const ctx = fixture({ pending: resumed, responses: handlers({
    '/api/storage/operation': () => {
      if (!reachable) throw new Error('Failed to fetch');
      return current;
    },
    '/api/storage/cutover': () => { submissions += 1; return { started: true }; },
  }) });
  await flush();
  reachable = false;
  ctx.tick();
  await flush();
  assert.equal(submissions, 0);
  assert.equal(ctx.reloads.length, 0);
  assert.equal(ctx.element('storage-progress').open, true);
  assert.equal(ctx.element('storage-progress-error').textContent, '');
  reachable = true;
  current = operation(FINISHED, { state: 'done' });
  ctx.responses['/api/storage'] = { body: body({ roots: { ...STORAGE.roots, mycelium: TARGET } }) };
  ctx.tick();
  await flush();
  assert.equal(ctx.reloads.length, 1);
});

test('an expired record never resumes and reports the failure that ended it', async () => {
  let submissions = 0;
  const ctx = fixture({
    pending: { kind: 'cutover', target: TARGET, migrate: true, priorStarted: null, started: null,
               launched: new Date(Date.now() - 40 * 60 * 1000).toISOString() },
    responses: handlers({
      '/api/storage/operation': () => ({ operation: 'cutover', target: TARGET, state: 'failed', steps: [],
        error: 'The destination is not writable.',
        restart: { reason: 'The destination is not writable.', unit: 'control-room',
                   argv: ['systemctl', '--user', 'start', 'control-room'] } }),
      '/api/storage/cutover': () => { submissions += 1; return { started: true }; },
    }),
  });
  await flush();
  assert.equal(ctx.element('storage-progress').open, false);
  assert.equal(submissions, 0);
  assert.equal(ctx.element('storage-error').textContent,
    'The destination is not writable. Restart with: systemctl --user start control-room');
});

const loadMemoryAccess = (ctx) => {
  vm.runInContext(require('node:fs').readFileSync(`${__dirname}/../public/memory-access.js`, 'utf8'), ctx);
};

test('a non-local destination shows the informational notice with its details', async () => {
  const ctx = fixture();
  ctx.responses['/api/memory-access/check'] = {
    body: { local: false, muted: false, label: 'OpenAI', endpoint: 'https://api.openai.com/v1', model: 'gpt-4o', destination: 'cloud' },
  };
  loadMemoryAccess(ctx);
  const route = { presetId: 'sample-card' };
  assert.equal(ctx.window.memoryNoticeFor(route), null);
  ctx.window.showMemoryNotice(route);
  await flush();
  assert.equal(ctx.element('memory-access-notice').hidden, false);
  assert.equal(ctx.element('memory-access-provider').textContent, 'OpenAI');
  assert.equal(ctx.element('memory-access-model').textContent, 'gpt-4o');
  assert.equal(ctx.element('memory-access-endpoint').textContent, 'https://api.openai.com/v1');
  assert.match(ctx.element('memory-access-leaves').textContent, /leave this computer/i);
  // Read back in this realm: the getter builds its object inside the vm context.
  assert.deepEqual({ ...ctx.window.memoryNoticeFor(route) }, {
    applies: true, local: false, muted: false, label: 'OpenAI',
    endpoint: 'https://api.openai.com/v1', model: 'gpt-4o', destination: 'cloud', showing: true,
  });
});

test('local lookups keep the notice hidden and are reported by the getter', async () => {
  const ctx = fixture();
  ctx.responses['/api/memory-access/check'] = { body: { local: true, muted: false } };
  loadMemoryAccess(ctx);
  const route = { presetId: 'card' };
  ctx.window.showMemoryNotice(route);
  await flush();
  assert.equal(ctx.element('memory-access-notice').hidden, true);
  assert.equal(ctx.window.memoryNoticeFor(route).applies, false);
  assert.equal(ctx.window.memoryNoticeFor(route).local, true);
});

test('dismiss hides the notice without blocking the caller', async () => {
  const ctx = fixture();
  ctx.responses['/api/memory-access/check'] = { body: { local: false, muted: false, label: 'OpenAI' } };
  loadMemoryAccess(ctx);
  const route = { presetId: 'sample-card' };
  ctx.window.showMemoryNotice(route);
  await flush();
  assert.equal(ctx.element('memory-access-notice').hidden, false);
  ctx.element('memory-access-dismiss').emit('click');
  assert.equal(ctx.element('memory-access-notice').hidden, true);
  assert.equal(ctx.window.memoryNoticeFor(route).applies, true);
});

test('the mute checkbox posts the card preference and keeps the notice hidden', async () => {
  const ctx = fixture();
  ctx.responses['/api/memory-access/check'] = { body: { local: false, muted: false, label: 'OpenAI' } };
  ctx.responses['/api/memory-access/mute'] = { body: {} };
  loadMemoryAccess(ctx);
  const route = { presetId: 'sample-card' };
  ctx.window.showMemoryNotice(route);
  await flush();
  assert.equal(ctx.element('memory-access-mute-row').hidden, false);
  ctx.element('memory-access-mute').emit('change', { target: { checked: true } });
  await flush();
  assert.equal(ctx.element('memory-access-notice').hidden, true);
  assert.equal(ctx.window.memoryNoticeFor(route).muted, true);
  const mute = ctx.requests.find((call) => call.url === '/api/memory-access/mute');
  assert.equal(mute.options.body.presetId, 'sample-card');
});
