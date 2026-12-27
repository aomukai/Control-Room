import sys
import tempfile
import unittest
from pathlib import Path

from yolo import (approval_granted, read_settings, write_settings, yolo_enabled,
                  sandbox_enabled)


class YoloSettingsTest(unittest.TestCase):
    def test_defaults_off(self):
        with tempfile.TemporaryDirectory() as root:
            self.assertEqual(read_settings(root), {"yolo": False, "sandbox": True})
            self.assertFalse(yolo_enabled(root))

    def test_round_trip(self):
        with tempfile.TemporaryDirectory() as root:
            self.assertEqual(write_settings(root, yolo=True), {"yolo": True, "sandbox": True})
            self.assertTrue(yolo_enabled(root))
            self.assertEqual(write_settings(root, yolo=False), {"yolo": False, "sandbox": True})
            self.assertFalse(yolo_enabled(root))

    def test_sandbox_toggle(self):
        with tempfile.TemporaryDirectory() as root:
            self.assertTrue(sandbox_enabled(root))
            write_settings(root, yolo=False, sandbox=False)
            self.assertFalse(sandbox_enabled(root))
            self.assertEqual(read_settings(root), {"yolo": False, "sandbox": False})

    def test_a_plain_sandbox_off_file_is_honoured(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "agent-settings.json"
            path.write_text('{"version":1,"sandbox":false}')
            path.chmod(0o600)
            self.assertFalse(sandbox_enabled(root))

    def test_toggling_yolo_preserves_existing_sandbox_setting(self):
        with tempfile.TemporaryDirectory() as root:
            write_settings(root, yolo=False, sandbox=False)
            self.assertEqual(write_settings(root, yolo=True), {"yolo": True, "sandbox": False})
            self.assertEqual(write_settings(root, yolo=False), {"yolo": False, "sandbox": False})

    @unittest.skipIf(sys.platform == "win32", "POSIX permission bits")
    def test_file_is_0600(self):
        with tempfile.TemporaryDirectory() as root:
            write_settings(root, yolo=True)
            mode = (Path(root) / "agent-settings.json").stat().st_mode & 0o777
            self.assertEqual(mode, 0o600)

    @unittest.skipIf(sys.platform == "win32", "POSIX permission bits")
    def test_refuses_lax_permissions(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "agent-settings.json"
            path.write_text('{"yolo": true}')
            path.chmod(0o644)
            self.assertFalse(yolo_enabled(root))

    def test_garbage_reads_as_off(self):
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "agent-settings.json").write_text("not json")
            self.assertFalse(yolo_enabled(root))

    def test_the_window_grants_approval_whatever_the_session_recorded(self):
        """A session that recorded False — a chain whose predecessor ran with the
        window off, or whose snapshot predates the field — must still obey the
        window the operator turns on, or Auto-approve is dead for that chain."""
        with tempfile.TemporaryDirectory() as root:
            self.assertFalse(approval_granted(root, False))
            write_settings(root, yolo=True)
            self.assertTrue(approval_granted(root, None))
            self.assertTrue(approval_granted(root, False))
            self.assertTrue(approval_granted(root, True))
            # Turning the window off never revokes a grant a session recorded.
            write_settings(root, yolo=False)
            self.assertFalse(approval_granted(root, None))
            self.assertFalse(approval_granted(root, False))
            self.assertTrue(approval_granted(root, True))


if __name__ == "__main__":
    unittest.main()
