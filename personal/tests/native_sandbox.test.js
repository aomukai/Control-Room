const test = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const source = require("node:fs").readFileSync(`${__dirname}/../public/native.js`, "utf8");

test("IDE sandbox toggles directly and leaves auto-approval unchanged", async () => {
  const nodes = {}, writes = [];
  const element = id => nodes[id] ??= {
    addEventListener(type, fn) { this[type] = fn; },
    setAttribute(key, value) { this[key] = value; },
    getAttribute(key) { return this[key]; },
  };
  const request = async (url, options) => {
    assert.equal(url, "/api/agent-settings");
    if (options) writes.push({ ...options.body });
    return { sandbox: options?.body.sandbox ?? true, yolo: true };
  };
  vm.runInNewContext(source.slice(source.indexOf("function renderYolo"), source.indexOf("const activityExpandKey")),
    { element, request, window: {} });
  await new Promise(resolve => setImmediate(resolve));
  const button = element("native-sandbox");
  await button.click();
  assert.equal(button.textContent, "IDE sandbox: off");
  await button.click();
  assert.equal(button.textContent, "IDE sandbox: on");
  assert.equal(element("native-yolo")["aria-pressed"], "true");
  assert.deepEqual(writes, [{ sandbox: false }, { sandbox: true }]);
});
