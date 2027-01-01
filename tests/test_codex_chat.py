import sqlite3
from contextlib import nullcontext
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from simple_chat import SimpleChat, InputError


class CodexChatTests(unittest.TestCase):
    def setUp(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.scope = "a" * 32
        self.card = {"id": "b" * 32, "name": "Codex Native", "provider": "configured",
                     "cli": "codex", "runtimeId": "codex", "model": None}
        library, presets, history = Mock(), Mock(), Mock()
        presets.get.return_value = self.card
        library.identity.return_value = {"id": "c" * 32, "name": "Vesta"}
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("CREATE TABLE turns(chat,id,state,answer,continuation)")
        db.execute("INSERT INTO turns VALUES('chat','turn','complete','hello',NULL)")
        history.db.return_value = nullcontext(db)
        self.runtime = Mock()
        self.runtime.start.return_value = dict(sessionId="turn", turnId="turn", conversationId="chat")
        self.runtime.events.return_value = dict(cursor=1, status="completed")
        self.chat = SimpleChat(root.name, library, presets, None, history, codex=self.runtime)
        self.data = dict(presetId=self.card["id"], question="hi", remember=False, conversationId=None)

    def test_live_request_exposes_only_its_own_session(self):
        key = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"

        def events(*args):
            self.assertEqual(self.chat.activity(self.scope, key)["nativeSessionId"], "turn")
            self.assertFalse(self.chat.activity("other", key)["active"])
            return dict(cursor=1, status="completed")

        self.runtime.events.side_effect = events
        self.chat.turn(self.scope, dict(self.data, requestId=key))
        self.assertFalse(self.chat.activity(self.scope, key)["active"])

    def test_resume_without_workspace_or_duplicate_capture(self):
        first = self.chat.turn(self.scope, self.data)
        self.assertEqual(first["reply"], "hello")
        self.assertIsNone(self.runtime.start.call_args.args[3])
        self.chat.turn(self.scope, dict(self.data, conversationId=first["conversationId"]))
        call = self.runtime.start.call_args
        self.assertEqual(call.args[:4], (self.scope, "", "", "chat"))
        self.assertEqual(call.kwargs["identity"]["name"], "Vesta")
        self.assertEqual(call.kwargs["profile"], "conversation")
        self.assertTrue(call.kwargs["_card_chat"])
        self.chat.conversations.record_exchange.assert_not_called()

    def test_remember_captures_one_exchange(self):
        result = self.chat.turn(self.scope, dict(self.data, remember=True))
        self.assertFalse(result["memoryWarning"])
        self.chat.conversations.record_exchange.assert_called_once()
        self.assertEqual(self.chat.conversations.record_exchange.call_args.args[-2:], ("hi", "hello"))

    def test_approval_cancels(self):
        self.runtime.events.return_value = dict(cursor=1, status="approval")
        with self.assertRaisesRegex(InputError, "approval"):
            self.chat.turn(self.scope, self.data)
        self.runtime.cancel.assert_called_once_with(self.scope, "turn")

    def test_only_completed_public_commentary_is_forwarded(self):
        from native_runtime import Runtime
        from unittest.mock import patch
        from simple_chat import WebActivity
        session = Mock(card_chat=True, message_ids=set())
        session.public_message.return_value = "Checking progress."
        events = []
        session.emit.side_effect = lambda kind, **kw: events.append(dict(type=kind, **kw))
        for kind, phase in [("reasoning", "commentary"), ("agentMessage", "commentary"),
                            ("agentMessage", "final_answer")]:
            Runtime._notification(self.runtime, session, "item/completed",
                                  {"item": dict(id=phase, type=kind, phase=phase, text="text")})
        self.runtime.events.return_value = dict(cursor=3, status="completed", events=events)
        with patch.object(WebActivity, "tool_started") as publish:
            self.chat.turn(self.scope, self.data)
            publish.assert_called_once_with("publicCommentary", "Checking progress.")
