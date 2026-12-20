"""The ACP runtime binds the host's shared Hermes runtime store read-only.

``ACPRuntime._launch`` resolves this checkout through ``hermes_store`` and, when
a validated generation exists, adds its store mount to the sandbox settings and
its runtime-dir env to the sandbox environment. When the core is not a Hermes
checkout, or no validated generation exists, the pre-change launch is untouched.

Run with PYTHONPATH=personal python3 -B -m unittest tests.test_hermes_store_binding.
"""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from acp_runtime import ACPRuntime
import hermes_store  # noqa: F401  (the launch mocks below patch this real module)


class _FakeSession:
    """The minimal session surface ``_launch`` reads for a plain core turn."""

    def __init__(self, conversation):
        self.conversation = conversation
        self.path = "/agent"
        self.profile = "personal"
        self.workspace = None
        self.grant = None
        self.recall_server = None
        self.recall_permission = None
        self.recall_enabled = False
        self.plan_token = None
        self.plan_profile = None
        self.plan_metadata = {}
        self.model = None
        self.identity_name = None


class HermesStoreBindingTest(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        # Resolved: a symlinked TMPDIR (/tmp, macOS) would otherwise make the
        # profile path fail the canonical-path check inside _launch.
        self.tmp = Path(self._tmp.name).resolve()
        self.data_root = self.tmp
        self.config = {
            "id": "hermes",
            "command": "/usr/local/bin/hermes",
            "args": [],
            "settings": [(Path("/s"), "/etc/settings.json")],
            "mounts": [(Path("/m"), "/runtime/m")],
            "env": {},
        }
        self.session = _FakeSession("conversation-1")
        self.runtime = ACPRuntime.__new__(ACPRuntime)
        self.runtime.config = self.config
        self.runtime._data_root = self.data_root
        self.runtime._conversations = None

    def _launch(self, checkout, shared):
        with mock.patch("acp_runtime.sandbox_command", return_value=["/usr/bin/bwrap"]) as sandbox, \
                mock.patch("acp_runtime.ACPConnection") as connection, \
                mock.patch("acp_runtime._bun_script_launch", return_value=None), \
                mock.patch("hermes_store.hermes_checkout", return_value=checkout), \
                mock.patch("hermes_store.bindings", return_value=shared):
            self.runtime._launch(self.session, self.config["command"])
        return sandbox, connection

    def test_validated_store_is_mounted_read_only_with_env(self):
        shared = ([(Path("/gen"), "/runtime/hermes-tools")],
                  {"HERMES_RUNTIME_DIR": "/runtime/hermes-tools"})
        sandbox, connection = self._launch(Path("/gen-checkout"), shared)

        settings = sandbox.call_args.kwargs["settings"]
        self.assertIn((Path("/gen"), "/runtime/hermes-tools"), settings)
        env = connection.call_args.args[1]
        self.assertEqual(env["HERMES_RUNTIME_DIR"], "/runtime/hermes-tools")

    def test_non_hermes_checkout_leaves_launch_unchanged(self):
        sandbox, connection = self._launch(None, None)

        settings = sandbox.call_args.kwargs["settings"]
        self.assertEqual(settings, [*self.config["settings"], *self.config["mounts"]])
        self.assertNotIn("HERMES_RUNTIME_DIR", connection.call_args.args[1])

    def test_missing_validated_generation_leaves_launch_unchanged(self):
        sandbox, connection = self._launch(Path("/gen-checkout"), None)

        settings = sandbox.call_args.kwargs["settings"]
        self.assertEqual(settings, [*self.config["settings"], *self.config["mounts"]])
        self.assertNotIn("HERMES_RUNTIME_DIR", connection.call_args.args[1])

    def _fake_checkout(self):
        """A Hermes checkout whose pin oracle always accepts the store."""
        checkout = self.tmp / "checkout"
        (checkout / "pm").mkdir(parents=True, exist_ok=True)
        (checkout / "scripts").mkdir(parents=True, exist_ok=True)
        (checkout / "pm" / "lock.json").write_text('{"packages": {}}', encoding="utf-8")
        (checkout / "scripts" / "tool_store_pins.py").write_text(
            "import sys\nsys.exit(0)\n", encoding="utf-8")
        launcher = checkout / "hermes"
        launcher.write_text("#!/bin/sh\n", encoding="utf-8")
        return checkout, launcher

    def test_a_published_generation_is_bound_through_the_real_module(self):
        """No hermes_store mock: promote() publishes, _launch() binds the real generation."""
        checkout, launcher = self._fake_checkout()
        store = self.tmp / "profile-tools"
        (store / "bin").mkdir(parents=True, exist_ok=True)
        (store / "facts.json").write_text("{}", encoding="utf-8")
        (store / "bin" / "tool").write_bytes(b"payload")
        published = hermes_store.promote(self.data_root, checkout, source=store, apply=True)
        self.assertTrue(published["ok"], published["error"])
        generation = Path(published["generation"]).resolve()

        self.config["command"] = str(launcher)
        with mock.patch("acp_runtime.sandbox_command", return_value=["/usr/bin/bwrap"]) as sandbox, \
                mock.patch("acp_runtime.ACPConnection") as connection, \
                mock.patch("acp_runtime._bun_script_launch", return_value=None):
            self.runtime._launch(self.session, self.config["command"])

        settings = sandbox.call_args.kwargs["settings"]
        self.assertIn((generation, hermes_store.SANDBOX_TARGET), settings)
        env = connection.call_args.args[1]
        self.assertEqual(env["HERMES_RUNTIME_DIR"], hermes_store.SANDBOX_TARGET)
        self.assertEqual(env["HOME"], "/profile")


if __name__ == "__main__":
    unittest.main()
