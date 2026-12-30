import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from mercury_mcp import native_worker


class MercuryChatTest(unittest.TestCase):
    @patch.dict(os.environ, CONTROL_ROOM_MERCURY_CHECKOUT="/opt/mercury",
                CONTROL_ROOM_MERCURY_MIND="a" * 32)
    def test_dedicated_chat_only(self):
        fields = dict(native=True, card_cwd="/work", card_chat=True,
                      profile="conversation", recall_server=object(), mycelium="a" * 32)
        self.assertEqual(native_worker(SimpleNamespace(**fields)), Path("/opt/mercury"))
        for key, value in dict(native=False, card_cwd="", card_chat=False, profile="ide",
                               recall_server=None, mycelium="b" * 32).items():
            with self.subTest(key=key):
                self.assertIsNone(native_worker(SimpleNamespace(**{**fields, key: value})))
