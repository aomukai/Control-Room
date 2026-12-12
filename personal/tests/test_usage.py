"""Token-usage extraction from runtime payloads (ACP/OMP + Codex app-server).

Run with PYTHONPATH=personal python3 -B -m unittest discover -s personal/tests.
"""

import unittest

from native_runtime import _usage_tokens


class UsageTokensTest(unittest.TestCase):
    def test_reads_acp_camelcase(self):
        self.assertEqual(_usage_tokens({"inputTokens": 1200, "outputTokens": 340}),
                         {"input": 1200, "output": 340})

    def test_reads_codex_snake_case(self):
        self.assertEqual(_usage_tokens({"input_tokens": 10, "output_tokens": 5}),
                         {"input": 10, "output": 5})

    def test_reads_nested_usage_object(self):
        self.assertEqual(_usage_tokens({"usage": {"inputTokens": 7, "outputTokens": 3}}),
                         {"input": 7, "output": 3})
        self.assertEqual(_usage_tokens({"token_usage": {"input_tokens": 4, "output_tokens": 2}}),
                         {"input": 4, "output": 2})

    def test_partial_counts_keep_missing_distinct_from_zero(self):
        self.assertEqual(_usage_tokens({"inputTokens": 9}), {"input": 9})
        self.assertEqual(_usage_tokens({"outputTokens": 0}), {"output": 0})

    def test_missing_shape_is_none(self):
        self.assertIsNone(_usage_tokens({"unrelated": 1}))
        self.assertIsNone(_usage_tokens(None))
        self.assertIsNone(_usage_tokens("nope"))

    def test_reads_acp_context_window(self):
        self.assertEqual(
            _usage_tokens({"sessionUpdate": "usage_update", "used": 4096, "size": 131072}),
            {"context_used": 4096, "context_size": 131072})

    def test_combines_input_output_and_context(self):
        self.assertEqual(
            _usage_tokens({"inputTokens": 100, "outputTokens": 20, "used": 50, "size": 200}),
            {"input": 100, "output": 20, "context_used": 50, "context_size": 200})

    def test_reads_prompt_completion_aliases(self):
        self.assertEqual(_usage_tokens({"prompt_tokens": 30, "completion_tokens": 12}),
                         {"input": 30, "output": 12})


if __name__ == "__main__":
    unittest.main()
