"""Typed transcript parsing, system-message filtering and deduplication."""
import unittest

from transcript import render_records, strip_system_blocks, transcript_records


class TranscriptTest(unittest.TestCase):
    def test_system_roles_reminders_and_duplicates_never_reach_memory(self):
        rows = [
            {"type": "session", "id": "sid-1"},
            {"type": "message", "id": "s1", "message": {
                "role": "system", "content": [{"type": "text", "text": "secret system prompt"}]}},
            {"type": "message", "id": "d1", "message": {
                "role": "developer", "content": "developer-only note"}},
            {"type": "message", "id": "u1", "message": {
                "role": "user", "content": [{"type": "text",
                    "text": "<system-reminder>hidden context</system-reminder> real question"}]}},
            {"type": "message", "id": "a1", "message": {
                "role": "assistant", "content": [
                    {"type": "text", "text": "found it"},
                    {"type": "toolCall", "name": "grep"}]}},
            {"type": "message", "id": "a1", "message": {
                "role": "assistant", "content": [{"type": "text", "text": "found it"}]}},
            {"type": "message", "message": {
                "role": "assistant", "content": [{"type": "text", "text": "same text"}]}},
            {"type": "message", "message": {
                "role": "assistant", "content": [{"type": "text", "text": "same text"}]}},
            {"type": "message", "id": "r1", "message": {
                "role": "toolResult", "content": [{"type": "text", "text": "result"}]}},
            {"type": "message", "id": "e1", "message": {
                "role": "user", "content": [{"type": "text",
                    "text": "<system-reminder>entirely hidden</system-reminder>"}]}},
        ]
        session_id, records = transcript_records(rows)
        self.assertEqual(session_id, "sid-1")
        rendered = render_records(records)
        self.assertNotIn("secret system prompt", rendered)
        self.assertNotIn("developer-only note", rendered)
        self.assertNotIn("hidden context", rendered)
        self.assertNotIn("entirely hidden", rendered)
        self.assertIn("User: real question", rendered)
        self.assertIn("Assistant: found it [tool call] grep", rendered)
        self.assertEqual(rendered.count("Assistant: found it"), 1)
        self.assertEqual(rendered.count("Assistant: same text"), 1)
        self.assertEqual(rendered.count("Tool result: result"), 1)

    def test_limits_and_whitespace_cleanup(self):
        self.assertEqual(strip_system_blocks("  a\n b  "), "a b")
        _, records = transcript_records([
            {"type": "message", "message": {"role": "assistant", "content": "x" * 30}},
            {"type": "message", "message": {"role": "toolResult", "content": "y" * 30}},
        ])
        rendered = render_records(records, message_limit=5, tool_limit=3)
        self.assertIn("Assistant: xxxxx …", rendered)
        self.assertIn("Tool result: yyy …", rendered)
        short = render_records(records, limit=20, message_limit=5, tool_limit=3)
        self.assertLessEqual(len(short), 20)

    def test_malformed_rows_are_ignored(self):
        _, records = transcript_records([
            None, {"type": "message"}, {"type": "message", "message": {}},
            {"type": "message", "message": {"role": "assistant", "content": 3}},
            {"type": "message", "message": {"role": "assistant", "content": []}},
        ])
        self.assertEqual(records, [])


if __name__ == "__main__":
    unittest.main()
