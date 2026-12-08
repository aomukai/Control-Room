"""Tests for the ACP tool-call categoriser that feeds the live activity strip.

Run with PYTHONPATH=personal python3 -B -m unittest discover -s personal/tests.
"""

import unittest

from acp_runtime import _tool_category, _tool_name


class ToolCategoryTest(unittest.TestCase):
    def test_memory_tool_counts_as_memory(self):
        self.assertEqual(
            _tool_category({"title": "mind_memory", "rawInput": {"op": "recall"}}),
            "memory",
        )

    def test_search_tool_matched_by_name(self):
        self.assertEqual(_tool_category({"title": "zvec_grep_search", "kind": "search"}), "search")

    def test_edit_tool_matched_by_kind(self):
        self.assertEqual(_tool_category({"title": "Apply patch", "kind": "edit"}), "edit")

    def test_execute_tool_matched_by_kind(self):
        self.assertEqual(_tool_category({"title": "Run command", "kind": "execute"}), "run")

    def test_read_tool_matched_by_kind(self):
        self.assertEqual(_tool_category({"title": "Read file", "kind": "read"}), "read")

    def test_unclassified_is_other(self):
        self.assertEqual(_tool_category({}), "other")
        self.assertEqual(_tool_category({"title": "Something odd", "kind": "think"}), "other")

    def test_non_serialisable_raw_input_does_not_raise(self):
        self.assertEqual(_tool_category({"title": "x", "rawInput": {1, 2, 3}}), "other")

    def test_name_prefers_title_then_kind(self):
        self.assertEqual(_tool_name({"title": "Read file", "kind": "read"}), "Read file")
        self.assertEqual(_tool_name({"kind": "search"}), "search")
        self.assertEqual(_tool_name({}), "Agent tool")


if __name__ == "__main__":
    unittest.main()
