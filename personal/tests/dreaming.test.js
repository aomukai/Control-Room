const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const read = file => fs.readFileSync(`${__dirname}/../public/${file}`, 'utf8');
const defaults = { enabled:false, mode:'idle', time:'03:00', idleMinutes:60, cardId:'', structural:true, associative:true, semantic:false, maxMinutes:120 };

function fixture(settings = defaults) {
  class Node {
    value = '';
    addEventListener(type, fn) { this[type] = fn; }
    replaceChildren(...children) { this.children = children; }
  }
  const nodes = Object.fromEntries([...read('index.html').matchAll(/id="dreaming-([\w-]+)"/g)].map(m => [m[1], new Node()]));
  const calls = [];
  const context = {
    mode:'chat-workbench', document:new Node(), window:{ setInterval() {} }, Option:class {},
    element:id => nodes[id.slice(9)], show(id, text) { context.element(id).textContent = text; },
    async request(path, { body }) {
      calls.push(JSON.parse(JSON.stringify([path, body])));
      if (context.fail) throw Error('Denied');
      if (body?.mode) settings = body;
      return { settings, cards:[{id:'a',name:'A'}, {id:'b',name:'B'}], status:{state:path.endsWith('/run') ? 'running' : 'idle', detail:'test', lastRun:''} };
    }
  };
  vm.runInNewContext(read('dreaming.js'), context);
  context.mode = 'settings-view';
  return { nodes, calls, context, load:context.document['mode-change'], edit:target => nodes.form.input({target}), save:() => nodes.form.submit({preventDefault(){}}) };
}

test('global load, full settings save and manual run use separate endpoints', async () => {
  const { nodes:n, calls, load, edit, save } = fixture();
  assert.equal(calls.length, 0);
  await load();
  assert.equal(n.time.disabled, true);
  for (const mode of ['daily', 'manual', 'daily-idle']) {
    n.mode.value = mode;
    edit(n.mode);
    assert.equal(n.time.disabled, mode === 'manual');
    assert.equal(n.idleMinutes.disabled, mode !== 'daily-idle');
  }
  n.idleMinutes.value = '45';
  n.enabled.checked = true;
  assert.equal(n.run.disabled, true);
  await load();
  await save();
  await n.run.click();
  assert.deepEqual(calls, [['/api/dreaming', null], ['/api/dreaming', {...defaults, enabled:true, mode:'daily-idle', idleMinutes:45}], ['/api/dreaming/run', {}]]);
  assert.match(n.status.textContent, /running/);
  assert.equal(n.run.disabled, true);
});

test('semantic consent never transfers between cores; save errors preserve edits', async () => {
  const { nodes:n, load, edit, save, context } = fixture({ ...defaults, semantic:true, cardId:'removed' });
  await load();
  assert.equal(n.semantic.disabled, true);
  assert.equal(n.run.disabled, true);
  n.cardId.value = 'a';
  edit(n.cardId);
  assert.equal(n.semantic.disabled, false);
  n.semantic.checked = true;
  n.cardId.value = 'b';
  edit(n.cardId);
  assert.equal(n.semantic.checked, false);
  context.fail = true;
  await save();
  assert.equal(n.error.textContent, 'Denied');
  assert.equal(n.save.disabled, false);
  assert.equal(n.cardId.value, 'b');
});
