import sqlite3
import tempfile
import unittest

from native_runtime import Runtime


class ConversationDbTest(unittest.TestCase):
    def test_connection_closes_on_context_exit(self):
        with tempfile.TemporaryDirectory() as directory:
            runtime = Runtime(directory)
            with runtime._conversation_db() as db:
                db.execute("CREATE TABLE IF NOT EXISTS sample(value)")
            with self.assertRaises(sqlite3.ProgrammingError):
                db.execute("SELECT 1")
