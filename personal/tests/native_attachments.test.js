const test = require("node:test");
const assert = require("node:assert/strict");
const source = require("node:fs").readFileSync(`${__dirname}/../public/native.js`, "utf8");
const section = (start, end) => source.slice(source.indexOf(start), source.indexOf(end, source.indexOf(start)));

test("attachment-only follow-up keeps its upload through queue dispatch", async () => {
  const view = { available: true, workspaceId: "w" };
  const state = { queued: [], sessionId: "s", status: "running" };
  let submit, sent;
  const input = { value: "", addEventListener: (_, fn) => { submit = fn; } };
  const attachments = {
    items: [{ id: 1 }],
    resolve: async (workspace, batch) => {
      assert.equal(workspace, "w");
      assert.equal(batch[0].id, 1);
      return { note: "![shot](data:image/png;base64,AAAA)" };
    },
    removeItem: () => attachments.items.pop(),
  };
  const dispatch = require("node:vm").runInNewContext(
    section("function turnRunning(", "async function steerNativeTurn") +
    section('element("native-form").addEventListener("submit"', "async function startNativeTurn") +
    "dispatchQueuedTurn", {
      nativeView: view, currentConversation: () => state, nativeMode: "chat-workbench",
      terminalStatuses: new Set(["completed"]), element: () => input, TextEncoder,
      nativeAttachments: attachments, refreshNativeControls() {},
      startNativeTurn: async (_, __, question, options) => { sent = question + options.attachmentNote; return true; },
    });
  await submit({ preventDefault() {} });
  assert.equal(attachments.items.length, 0);
  assert.equal(state.queued.length, 1);
  state.status = "completed";
  dispatch(view, state);
  assert.equal(sent, "![shot](data:image/png;base64,AAAA)");
});
