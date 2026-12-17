"""Exercise both provider routes against a disposable, real Mycelium store."""
import os
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import Mock, patch

from conversations import Conversations
from memories import Library, InputError
from simple_chat import SimpleChat, WebActivity
from chatgpt_plan import ChatGPTPlan
from tests.test_chatgpt_plan_web import stream, tool, ANSWER

SOURCE = Path(os.environ.get("CONTROL_ROOM_MYCELIUM_SOURCE", Path(__file__).resolve().parents[2]/"dependencies/mycelium"))


@skipUnless((SOURCE/"mycelium/store.py").is_file(), "requires Mycelium")
class NativeWorkbench(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.library = Library(root, SOURCE)
        self.scope = self.library.start_personal_ai("TestMind")["id"]
        self.conv = Conversations(self.library, root)
        self.addCleanup(self.conv.close)
        self.card: dict = dict(id="a"*32, name="Test", provider="openai-compatible", endpoint="local", model="test", internet=False)
        presets, providers = Mock(), Mock()
        presets.get.return_value = self.card
        providers.credentials.return_value = ("http://localhost", "fake-key")
        providers.label.return_value = "Local"
        self.plan = ChatGPTPlan(None)
        self.plan.credentials_for_model = Mock(return_value=("fake-key", "acct"))
        self.s = SimpleChat(root, self.library, presets, providers, self.conv, self.plan)
        self.s.compact_tokens = 1
        self.s.keep_recent = 0

    def send(self, text, thread=None):
        return self.s.turn(self.scope, dict(presetId=self.card["id"], question=text,
                                             conversationId=thread, remember=True))

    @patch("simple_chat.chat_completion_message")
    def test_two_threads(self, model):
        model.side_effect = [{"content":"violet"}, {"content":"unrelated"},
            {"tool_calls":[{"id":"one", "function":{"name":"recall_memories", "arguments":'{"query":""}'}}]},
            {"content":"done"}]
        a = self.send("choose a colour")
        self.send("other topic")
        b = self.send("which one?", a["conversationId"])
        self.assertEqual(len(b["turns"]),4)
        self.assertFalse(b["memoryWarning"])
        self.assertIn("[New session]", model.call_args_list[0].args[3][0]["content"])
        messages = model.call_args_list[2].args[3]
        self.assertIn("[Continuation]",messages[0]["content"])
        self.assertNotIn("violet",json.dumps(messages[:2]))
        self.assertNotIn(a["conversationId"],json.dumps(messages))
        result = model.call_args.args[3][-1]["content"]
        self.assertIn("violet", result)
        self.assertNotIn("unrelated", result)
        with self.conv.db(self.scope) as db:
            self.assertFalse(any("[Continuation]" in row[0] or "[New session]" in row[0]
                                 for row in db.execute("SELECT body FROM outbox")))

    @patch("simple_chat.chat_completion_message")
    def test_denied_endpoint_never_receives_recalled_data(self, model):
        model.side_effect = [{"tool_calls":[{"id":"one", "function":{"name":"recall_memories",
                             "arguments":'{"query":""}'}}]}, {"content":"ok"}]
        with patch.object(self.library, "memories") as lookup:
            self.s.turn(self.scope, {"presetId": self.card["id"], "question":"hello"}, allowed=lambda card: False)
        lookup.assert_not_called()
        self.assertIsNone(model.call_args.kwargs["tools"])
        self.assertIn("disabled", model.call_args.args[3][-1]["content"])

    def test_subscription(self):
        self.card.update(provider="chatgpt-plan",endpoint=None,cli="codex")
        self.library.memory_access.choose(self.card["id"],"openai","allow",True)
        self.plan._request = Mock(side_effect=[stream(ANSWER),stream(tool(name="recall",arguments='{"query":""}',namespace="mind_memory")),stream(ANSWER)])
        first = self.send("remember amethyst")
        self.send("what colour?",first["conversationId"])
        second = self.plan._request.call_args_list[1].args[2]
        self.assertNotIn("context_management",second)
        self.assertNotIn("amethyst",json.dumps(second))
        self.assertIn("[Continuation]",second["instructions"])
        self.assertIn("amethyst",json.dumps(self.plan._request.call_args.args[2]))

    def test_wait_ignores_writer(self):
        self.conv.close()
        with patch("simple_chat.chat_completion_message",return_value={"content":"saved"}):
            a = self.send("test")
        args = (self.scope,a["conversationId"],a["turns"],WebActivity())
        with self.assertRaisesRegex(InputError,"still being saved"):
            self.s._continuation(*args,timeout=0)
        with self.conv.db(self.scope) as db:
            db.execute("UPDATE outbox SET state='failed'")
        with self.assertRaisesRegex(InputError,"capture failed"):
            self.s._continuation(*args,timeout=0)
