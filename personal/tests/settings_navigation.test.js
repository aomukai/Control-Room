const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');

const SRC = fs.readFileSync(`${__dirname}/../public/settings.js`, 'utf8');
const HTML = fs.readFileSync(`${__dirname}/../public/index.html`, 'utf8');
const KEY = 'control-room.settings-category.v1';
const CATEGORIES = ['general', 'cores', 'providers', 'mycelium', 'storage', 'runtimes', 'widgets'];

class CustomEvent {
  constructor(type, options = {}) { this.type = type; this.detail = options.detail; }
}

// The settings module only needs the nav buttons, the category sections, the
// scroll container and storage. Everything else is recorded, not emulated.
function navButton(name) {
  const listeners = new Map();
  const attributes = {};
  const classes = new Set();
  return {
    dataset: { settingsCategory: name }, attributes, focused: false,
    classList: {
      toggle(className, force) { if (force) classes.add(className); else classes.delete(className); },
      contains: (className) => classes.has(className),
    },
    setAttribute(key, value) { attributes[key] = value; },
    getAttribute: (key) => attributes[key],
    addEventListener(type, handler) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(handler);
    },
    emit(type, event = {}) { for (const handler of listeners.get(type) || []) handler({ type, ...event }); },
    focus() { this.focused = true; },
  };
}

function fixture(setup = {}) {
  const buttons = CATEGORIES.map(navButton);
  const sections = CATEGORIES.map((name) => {
    const classes = new Set();
    return {
      dataset: { settingsCategory: name }, hidden: false, classes,
      classList: {
        toggle(className, force) { if (force) classes.add(className); else classes.delete(className); },
        contains: (className) => classes.has(className),
      },
    };
  });
  const main = { scrollTop: 0 };
  const store = new Map(Object.entries(setup.stored || {}));
  const ctx = {
    console, CustomEvent,
    mode: setup.mode || 'settings-view',
    events: [],
    store,
    document: {
      getElementById: () => null,
      querySelector: (selector) => (selector === '.settings-main' ? main : null),
      querySelectorAll: (selector) => {
        if (selector === '.settings-nav-item[data-settings-category]') return buttons;
        if (selector === '.settings-section[data-settings-category]') return sections;
        return [];
      },
      addEventListener(type, handler) {
        if (!ctx.documentListeners) ctx.documentListeners = {};
        (ctx.documentListeners[type] ||= []).push(handler);
      },
      dispatchEvent(event) { ctx.events.push(event); },
    },
    localStorage: {
      getItem: (key) => (store.has(key) ? store.get(key) : null),
      setItem: (key, value) => store.set(key, String(value)),
      removeItem: (key) => store.delete(key),
    },
  };
  ctx.window = {};
  ctx.element = ctx.document.getElementById;
  vm.createContext(ctx);
  ctx.run = () => vm.runInContext(SRC, ctx);
  ctx.run();
  ctx.buttons = buttons;
  ctx.sections = sections;
  ctx.main = main;
  ctx.changes = () => ctx.events.filter((event) => event.type === 'settings-category-change');
  ctx.visible = () => sections.filter((section) => !section.hidden).map((section) => section.dataset.settingsCategory);
  // The shared stylesheet shows a category through .settings-section.active, so
  // exactly the visible section must carry it.
  ctx.activeSections = () => sections.filter((section) => section.classList.contains('active')).map((s) => s.dataset.settingsCategory);
  // The shared stylesheet marks the chosen category with .settings-nav-item.active.
  ctx.active = () => buttons.filter((button) => button.classList.contains('active')).map((b) => b.dataset.settingsCategory);
  return ctx;
}

const press = (ctx, name, key) => {
  const button = ctx.buttons.find((item) => item.dataset.settingsCategory === name);
  button.emit('keydown', { key, preventDefault() {} });
};

test('opens the remembered category on load', () => {
  const ctx = fixture({ stored: { [KEY]: 'providers' } });
  assert.deepEqual(ctx.visible(), ['providers']);
  assert.deepEqual(ctx.active(), ['providers']);
  assert.deepEqual(ctx.activeSections(), ['providers']);
  assert.equal(ctx.buttons.find((b) => b.dataset.settingsCategory === 'providers').getAttribute('aria-current'), 'true');
  assert.equal(ctx.window.settingsCategory(), 'providers');
  // Applying the stored value on load is not a change: nobody is listening yet.
  assert.equal(ctx.changes().length, 0);
});

test('falls back to General for a missing or unknown stored category', () => {
  for (const stored of [undefined, 'bogus', 'Storage', '']) {
    const ctx = fixture({ stored: stored === undefined ? {} : { [KEY]: stored } });
    assert.deepEqual(ctx.visible(), ['general'], `stored ${JSON.stringify(stored)}`);
    assert.equal(ctx.window.settingsCategory(), 'general');
  }
});

test('clicking a category swaps the visible section and announces once', () => {
  const ctx = fixture();
  assert.deepEqual(ctx.visible(), ['general']);
  ctx.buttons.find((b) => b.dataset.settingsCategory === 'mycelium').emit('click');
  assert.deepEqual(ctx.visible(), ['mycelium']);
  assert.deepEqual(ctx.active(), ['mycelium']);
  assert.deepEqual(ctx.activeSections(), ['mycelium']);
  assert.equal(ctx.store.get(KEY), 'mycelium');
  assert.deepEqual(ctx.changes().map((event) => event.detail.name), ['mycelium']);
  // Same category again: no second event, but still the only visible section.
  ctx.buttons.find((b) => b.dataset.settingsCategory === 'mycelium').emit('click');
  assert.deepEqual(ctx.changes().map((event) => event.detail.name), ['mycelium']);
  ctx.buttons.find((b) => b.dataset.settingsCategory === 'storage').emit('click');
  assert.deepEqual(ctx.changes().map((event) => event.detail.name), ['mycelium', 'storage']);
});

test('never dispatches mode-change from the category selector', () => {
  const ctx = fixture();
  ctx.buttons.find((b) => b.dataset.settingsCategory === 'widgets').emit('click');
  assert.equal(ctx.events.some((event) => event.type === 'mode-change'), false);
});

test('ignores an unknown category name', () => {
  const ctx = fixture();
  assert.equal(ctx.window.selectSettingsCategory('bogus'), false);
  assert.deepEqual(ctx.visible(), ['general']);
  assert.equal(ctx.changes().length, 0);
  assert.equal(ctx.store.has(KEY), false);
});

test('scrolls the category column back to the top on a change', () => {
  const ctx = fixture();
  ctx.main.scrollTop = 320;
  ctx.buttons.find((b) => b.dataset.settingsCategory === 'runtimes').emit('click');
  assert.equal(ctx.main.scrollTop, 0);
  ctx.main.scrollTop = 90;
  ctx.buttons.find((b) => b.dataset.settingsCategory === 'runtimes').emit('click');
  assert.equal(ctx.main.scrollTop, 90);
});

test('arrow, Home and End keys move the selection with wrap and focus', () => {
  const ctx = fixture();
  press(ctx, 'general', 'ArrowDown');
  assert.equal(ctx.window.settingsCategory(), 'cores');
  assert.equal(ctx.buttons.find((b) => b.dataset.settingsCategory === 'cores').focused, true);
  press(ctx, 'cores', 'ArrowLeft');
  assert.equal(ctx.window.settingsCategory(), 'general');
  press(ctx, 'general', 'ArrowUp');
  assert.equal(ctx.window.settingsCategory(), 'widgets');
  press(ctx, 'widgets', 'ArrowRight');
  assert.equal(ctx.window.settingsCategory(), 'general');
  press(ctx, 'general', 'End');
  assert.equal(ctx.window.settingsCategory(), 'widgets');
  press(ctx, 'widgets', 'Home');
  assert.equal(ctx.window.settingsCategory(), 'general');
  // A key the nav does not handle leaves the selection alone.
  press(ctx, 'general', 'Tab');
  assert.equal(ctx.window.settingsCategory(), 'general');
});

test('remembers the category across a fresh module load', () => {
  const first = fixture();
  first.buttons.find((b) => b.dataset.settingsCategory === 'widgets').emit('click');
  assert.equal(first.store.get(KEY), 'widgets');
  const second = fixture({ stored: Object.fromEntries(first.store) });
  assert.deepEqual(second.visible(), ['widgets']);
  assert.equal(second.window.settingsCategory(), 'widgets');
});

test('re-applies the remembered category when Settings is entered', () => {
  const ctx = fixture({ mode: 'chat-workbench' });
  ctx.buttons.find((b) => b.dataset.settingsCategory === 'providers').emit('click');
  assert.deepEqual(ctx.visible(), ['providers']);
  ctx.mode = 'settings-view';
  for (const handler of ctx.documentListeners['mode-change']) handler({ type: 'mode-change' });
  assert.deepEqual(ctx.visible(), ['providers']);
  assert.equal(ctx.changes().length, 1);
});

// The markup the module binds to: the real index.html must carry one nav button
// and one section per category, in the same order, with every setting inside its
// category.
function region() {
  const open = HTML.indexOf('<!-- settings-region -->');
  const close = HTML.indexOf('<!-- /settings-region -->');
  assert.notEqual(open, -1, 'settings-region marker');
  assert.notEqual(close, -1, 'end of settings-region');
  return HTML.slice(open, close);
}

function marks(text, pattern) {
  return Array.from(text.matchAll(pattern), (match) => match[1]);
}

function sectionSlice(name, text) {
  const start = text.indexOf(`<section class="settings-section" data-settings-category="${name}"`);
  assert.notEqual(start, -1, `section ${name}`);
  const after = text.slice(start + 1);
  const next = after.indexOf('<section class="settings-section" data-settings-category="');
  return next === -1 ? text.slice(start) : after.slice(0, next);
}

test('index.html carries the seven categories in the required order', () => {
  const text = region();
  const nav = marks(text, /class="settings-nav-item" data-settings-category="([a-z]+)"/g);
  const sections = marks(text, /<section class="settings-section" data-settings-category="([a-z]+)"/g);
  assert.deepEqual(nav, CATEGORIES);
  assert.deepEqual(sections, CATEGORIES);
  for (const name of CATEGORIES) {
    assert.match(text, new RegExp(`aria-labelledby="settings-category-${name}-title"`), name);
    assert.match(text, new RegExp(`id="settings-category-${name}-title"`), name);
    assert.match(text, new RegExp(`data-settings-category="${name}" aria-current="false" aria-pressed="false"`), name);
  }
});

test('every setting sits inside its category section', () => {
  const text = region();
  const expected = {
    general: ['id="appearance-settings"', 'id="appearance-font-scale"'],
    cores: ['id="core-settings-content"', 'id="core-preset-select"', 'id="core-preset-settings"', 'id="core-assignment-form"'],
    providers: ['id="openai-providers-settings"', 'id="openai-provider-add"', 'id="openai-provider-form"', 'id="provider-templates-settings"'],
    mycelium: ['id="memory-processing-settings"', 'id="dreaming-settings"'],
    storage: ['id="storage-settings"', 'class="storage-tabs"', 'id="storage-panel-memories"', 'id="memory-widgets"',
      'id="remember-panel"', 'id="recall-panel"', 'id="ask-panel"', 'id="storage-location"',
      'id="storage-root-form"', 'id="storage-migrate"', 'id="storage-journal"'],
    runtimes: ['id="runtime-settings"', 'id="runtime-list"', 'id="runtime-rescan"', 'id="runtime-register"'],
    widgets: ['id="widget-settings"', 'data-widget="remember-panel"', 'data-widget="recall-panel"', 'data-widget="ask-panel"'],
  };
  for (const [name, ids] of Object.entries(expected)) {
    const slice = sectionSlice(name, text);
    for (const id of ids) assert.ok(slice.includes(id), `${name} contains ${id}`);
  }
});

test('the provider form and the migration record start collapsed', () => {
  const text = region();
  assert.match(text, /<form id="openai-provider-form" class="sidebar-form" hidden>/);
  assert.match(text, /<details class="settings-details">\s*<summary>Migration and recovery record<\/summary>/);
});
