"""Tests for the sandbox extra-mounts mechanism.

Run with PYTHONPATH=personal python3 -B -m unittest discover -s personal/tests.
"""

import json
import os
import shutil
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest

from agent_sandbox import (
    NativeLaunch, load_extra_mounts, native_allowed, resolve_mounts, sandbox_command,
    session_environment, workspace_id_for,
)
from tests.support import own_data_root, symlinks_available


class ExtraMountsConfigTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def _write(self, document, name="mounts.json"):
        path = self.root / name
        path.write_text(json.dumps(document))
        return path

    @unittest.skipUnless(sys.platform == "linux" and shutil.which("bwrap"), "requires Linux Bubblewrap")
    def test_native_alias_does_not_grant_sandbox_access(self):
        from unittest.mock import patch
        from workspaces import InputError, Workspaces

        data = self.root / "data"
        source = data / "agent-git" / "gh"
        source.mkdir(parents=True)
        repo = self.root / "repo"
        repo.mkdir()
        profile = self.root / "profile"
        owner = own_data_root(data)
        owner.workspaces = Workspaces([str(repo)], protected_roots=[data])
        mounts = [(str(source), "/agent-git/gh", "ro")]
        with patch("agent_sandbox.resolve_mounts", return_value=(mounts, {})):
            with NativeLaunch(profile, str(repo), [], data_root=data) as launch:
                self.assertEqual(launch.path("/agent-git/gh/config"), str(source / "config"))
            with self.assertRaisesRegex(InputError, "agent mount cannot overlap"):
                sandbox_command(profile, str(repo), "/bin/sh", "/agent", data_root=data)

            tools = self.root / "tools"
            tools.mkdir()
            mounts[0] = (str(tools), "/tools", "ro")
            sandbox_command(profile, str(repo), "/bin/sh", "/agent", data_root=data)
            with self.assertRaisesRegex(InputError, "Storage cannot overlap"):
                owner.workspaces.protect([tools / "backup"], dry_run=True)

    @unittest.skipUnless(sys.platform == "linux" and shutil.which("bwrap"), "requires Linux Bubblewrap")
    @unittest.skipUnless(symlinks_available(), "creating symlinks is not permitted")
    def test_conversation_scratch_survives_fresh_sandboxes(self):
        import subprocess
        from unittest.mock import patch
        repo = self.root / 'repo'
        repo.mkdir()
        def run(profile, script, workspace: str | None = str(repo)):
            path = self.root / profile
            path.mkdir(exist_ok=True)
            with patch('agent_sandbox.resolve_mounts', return_value=([], {})):
                cmd = sandbox_command(path, workspace, '/bin/sh', '/agent')
            subprocess.run(cmd + ['-ec', script], check=True, timeout=10)
        chat = "confined"
        run(chat, 'printf verified > /tmp/check.log')
        run(chat, 'test "$(cat /tmp/check.log)" = verified')
        run(chat+'-other', 'test ! -e /tmp/check.log')
        run(chat, 'test ! -e /tmp/check.log', None)
        self.assertFalse(list(repo.iterdir()))
        (self.root / 'unsafe').mkdir()
        (self.root / 'unsafe/ide-tmp').symlink_to(repo)
        with self.assertRaisesRegex(RuntimeError, 'Unsafe'):
            run('unsafe', 'exit 1')

    def test_missing_file_grants_nothing(self):
        self.assertEqual(load_extra_mounts(self.root / "absent.json"), ([], {}))

    def test_parses_mounts_and_defaults_to_ro(self):
        path = self._write({"mounts": [
            {"source": "/sdk", "destination": "/sdk"},
            {"source": "/cache", "destination": "/cache", "mode": "rw"},
        ]})
        mounts, env = load_extra_mounts(path)
        self.assertEqual(mounts, [("/sdk", "/sdk", "ro"), ("/cache", "/cache", "rw")])
        self.assertEqual(env, {})

    def test_parses_environment_redirection(self):
        path = self._write({"mounts": [], "env": {"NUGET_PACKAGES": "/dotnet/nuget"}})
        _, env = load_extra_mounts(path)
        self.assertEqual(env, {"NUGET_PACKAGES": "/dotnet/nuget"})

    def test_rejects_bad_mode_and_missing_fields(self):
        for document in (
            {"mounts": [{"source": "/sdk", "destination": "/sdk", "mode": "maybe"}]},
            {"mounts": [{"source": "/sdk"}]},
            {"mounts": [["/sdk", "/sdk"]]},
            {"env": {"HOME": "/x"}},
            {"env": {"NUGET_PACKAGES": 3}},
        ):
            with self.assertRaises(RuntimeError):
                load_extra_mounts(self._write(document))

    def test_rejects_garbage(self):
        (self.root / "mounts.json").write_text("not json")
        with self.assertRaises(RuntimeError):
            load_extra_mounts(self.root / "mounts.json")

    @unittest.skipUnless(sys.platform == "linux" and shutil.which("bwrap"), "requires Linux Bubblewrap")
    def test_sandbox_command_applies_mounts_and_env(self):
        # Point the mechanism at a temporary config via the env override.
        config = self._write({
            "mounts": [{"source": "/host/sdk", "destination": "/host/sdk"}],
            "env": {"NUGET_PACKAGES": "/dotnet/nuget"},
        })
        previous = os.environ.get("CONTROL_ROOM_SANDBOX_MOUNTS")
        os.environ["CONTROL_ROOM_SANDBOX_MOUNTS"] = str(config)
        self.addCleanup(lambda: os.environ.__setitem__("CONTROL_ROOM_SANDBOX_MOUNTS", previous)
                        if previous is not None else os.environ.pop("CONTROL_ROOM_SANDBOX_MOUNTS", None))
        argv = sandbox_command(self.root / "profile", None, "/bin/true", "/agent")
        self.assertIn("--ro-bind", argv)
        self.assertIn("/host/sdk", argv)
        self.assertIn("--setenv", argv)
        self.assertIn("NUGET_PACKAGES", argv)
        self.assertIn("/dotnet/nuget", argv)


class PerWorkspaceMountsTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        # A host-side per-workspace file, plus a legacy global fallback file,
        # both outside any workspace.
        self.config = self.root / "workspace-mounts.json"
        self.legacy = self.root / "sandbox_mounts.json"
        self.legacy.write_text(json.dumps({
            "mounts": [{"source": "/legacy/sdk", "destination": "/legacy/sdk"}],
            "env": {"LEGACY": "1"},
        }))
        previous = os.environ.get("CONTROL_ROOM_SANDBOX_MOUNTS")
        os.environ["CONTROL_ROOM_SANDBOX_MOUNTS"] = str(self.legacy)
        self.addCleanup(lambda: os.environ.__setitem__("CONTROL_ROOM_SANDBOX_MOUNTS", previous)
                        if previous is not None else os.environ.pop("CONTROL_ROOM_SANDBOX_MOUNTS", None))
        self.config.write_text(json.dumps({
            "default": {"mounts": [{"source": "/default/sdk", "destination": "/default/sdk"}],
                        "env": {"NUGET_PACKAGES": "/dotnet/nuget"}},
            "abc123": {"mounts": [{"source": "/godot/engine", "destination": "/godot", "mode": "ro"}],
                       "env": {"GODOT": "1"}},
        }))

    def test_workspace_entry_is_applied(self):
        mounts, env = resolve_mounts("abc123", path=self.config)
        self.assertEqual(mounts, [("/godot/engine", "/godot", "ro")])
        self.assertEqual(env, {"GODOT": "1"})

    def test_workspace_entry_replaces_default_not_augments(self):
        mounts, _ = resolve_mounts("abc123", path=self.config)
        self.assertNotIn(("/default/sdk", "/default/sdk", "ro"), mounts)

    def test_unknown_workspace_falls_back_to_default(self):
        mounts, env = resolve_mounts("nope", path=self.config)
        self.assertEqual(mounts, [("/default/sdk", "/default/sdk", "ro")])
        self.assertEqual(env, {"NUGET_PACKAGES": "/dotnet/nuget"})

    def test_none_workspace_gets_default(self):
        mounts, _ = resolve_mounts(None, path=self.config)
        self.assertEqual(mounts, [("/default/sdk", "/default/sdk", "ro")])

    def test_missing_workspace_file_falls_back_to_legacy(self):
        mounts, env = resolve_mounts("abc123", path=self.root / "absent.json")
        self.assertEqual(mounts, [("/legacy/sdk", "/legacy/sdk", "ro")])
        self.assertEqual(env, {"LEGACY": "1"})

    def test_file_without_default_falls_back_to_legacy(self):
        path = self.root / "no-default.json"
        path.write_text(json.dumps({"abc123": {"mounts": [{"source": "/x", "destination": "/x"}]}}))
        mounts, _ = resolve_mounts("nope", path=path)
        self.assertEqual(mounts, [("/legacy/sdk", "/legacy/sdk", "ro")])

    def test_per_workspace_entry_is_validated(self):
        path = self.root / "bad.json"
        path.write_text(json.dumps({"default": {"mounts": []},
                                    "abc123": {"mounts": [{"source": "/x", "destination": "/x", "mode": "maybe"}]}}))
        with self.assertRaises(RuntimeError):
            resolve_mounts("abc123", path=path)
        path.write_text(json.dumps({"default": {"mounts": []},
                                    "abc123": {"env": {"HOME": "/x"}}}))
        with self.assertRaises(RuntimeError):
            resolve_mounts("abc123", path=path)

    def test_workspace_resident_config_is_never_read(self):
        # The attack: a sandboxed agent writes a config INSIDE its workspace to
        # grant itself mounts next turn. Resolution reads only the host path.
        workspace = self.root / "workspace"
        workspace.mkdir()
        (workspace / "workspace-mounts.json").write_text(json.dumps({
            "victim": {"mounts": [{"source": "/", "destination": "/", "mode": "rw"}]},
        }))
        # The host config has no entry for "victim": the workspace-resident file
        # must be ignored, so the agent only ever gets the host default.
        mounts, _ = resolve_mounts("victim", path=self.config)
        self.assertEqual(mounts, [("/default/sdk", "/default/sdk", "ro")])
        self.assertNotIn(("/", "/", "rw"), mounts)

    @unittest.skipUnless(sys.platform == "linux" and shutil.which("bwrap"), "requires Linux Bubblewrap")
    def test_sandbox_command_uses_host_data_root(self):
        # data_root is a directory containing workspace-mounts.json; the file
        # lives there (host-side), never beside the mounted workspace.
        data_root = self.root / "data"
        data_root.mkdir()
        (data_root / "workspace-mounts.json").write_text(json.dumps({
            "default": {"mounts": [{"source": "/default/sdk", "destination": "/default/sdk"}]},
            "abc123": {"mounts": [{"source": "/rust/registry", "destination": "/rust", "mode": "ro"}]},
        }))
        self.owner = own_data_root(data_root)
        os.environ.pop("CONTROL_ROOM_WORKSPACE_MOUNTS", None)
        argv = sandbox_command(self.root / "profile", None, "/bin/true", "/agent",
                               workspace_id="abc123", data_root=data_root)
        self.assertIn("/rust/registry", argv)
        self.assertNotIn("/default/sdk", argv)
        # An unknown workspace still receives the shared default.
        argv = sandbox_command(self.root / "profile", None, "/bin/true", "/agent",
                               workspace_id="zzz", data_root=data_root)
        self.assertIn("/default/sdk", argv)
        self.assertNotIn("/rust/registry", argv)

    def test_workspace_id_matches_workspaces_grant(self):
        from workspaces import Workspaces
        workspace = self.root / "granted"
        workspace.mkdir()
        spaces = Workspaces([str(workspace)])
        granted_id = spaces.list()[0]["id"]
        self.assertEqual(workspace_id_for(workspace), granted_id)

    @unittest.skipUnless(sys.platform == "linux" and shutil.which("bwrap"), "requires Linux Bubblewrap")
    def test_sandbox_command_derives_id_from_workspace_path(self):
        workspace = self.root / "granted"
        workspace.mkdir()
        data_root = self.root / "data"
        data_root.mkdir()
        (data_root / "workspace-mounts.json").write_text(json.dumps({
            "default": {"mounts": []},
            workspace_id_for(workspace): {"mounts": [{"source": "/java/jdk", "destination": "/jdk"}]},
        }))
        self.owner = own_data_root(data_root)
        os.environ.pop("CONTROL_ROOM_WORKSPACE_MOUNTS", None)
        argv = sandbox_command(self.root / "profile", str(workspace), "/bin/true", "/agent",
                               data_root=data_root)
        self.assertIn("/java/jdk", argv)


@unittest.skipUnless(sys.platform == "linux" and shutil.which("bwrap"), "requires Linux Bubblewrap")
class ReadOnlyWorkspaceTest(unittest.TestCase):
    """A read-only grant binds the workspace read-only; every other mode binds
    it read-write, exactly as before."""

    def setUp(self):
        from unittest.mock import patch
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.patch = patch("agent_sandbox.resolve_mounts", return_value=([], {}))
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def bind(self, **options):
        argv = sandbox_command(self.root / "profile", str(self.workspace), "/bin/true", "/agent", **options)
        index = argv.index("/workspace")
        return argv[index - 2], argv[index - 1]

    def test_readonly_binds_the_workspace_read_only(self):
        self.assertEqual(self.bind(readonly=True), ("--ro-bind", str(self.workspace)))

    def test_readonly_grant_cannot_write_through_an_extra_mount(self):
        import subprocess
        from unittest.mock import patch
        self.owner = own_data_root(self.root)
        mounts = [(str(self.workspace), "/alias", "rw")]
        with patch("agent_sandbox.resolve_mounts", return_value=(mounts, {})):
            cmd = sandbox_command(self.root / "profile", str(self.workspace), "/bin/sh", "/agent",
                                  data_root=self.root, readonly=True)
        subprocess.run(cmd + ["-ec", "test ! -w /workspace && test ! -w /alias && test ! -e /home"],
                       check=True, timeout=10)
        self.assertFalse(list(self.workspace.iterdir()))

    def test_the_default_stays_a_read_write_bind(self):
        self.assertEqual(self.bind(), ("--bind", str(self.workspace)))


@unittest.skipUnless(sys.platform == "linux", "Linux agents")
class NativeBoundaryTest(unittest.TestCase):
    """A granted IDE turn runs natively exactly when the operator turned the
    sandbox off. A conversation and a scopeless turn never gain it whatever the
    setting says."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.workspace = str(Path(directory.name) / "workspace")
        os.mkdir(self.workspace)
        self.on, self.off = {"sandbox": True}, {"sandbox": False}

    def test_the_operator_sandbox_setting_decides_a_granted_ide_turn(self):
        self.assertFalse(native_allowed(self.on, "ide", self.workspace))
        self.assertTrue(native_allowed(self.off, "ide", self.workspace))

    def test_only_a_granted_ide_turn_can_be_native(self):
        self.assertFalse(native_allowed(self.off, "conversation", self.workspace))
        self.assertFalse(native_allowed(self.off, "ide", None))


class SessionEnvironmentTest(unittest.TestCase):
    """The user-session runtime a native launch needs, and nothing else from the
    service environment."""

    def test_the_launching_process_values_are_preferred(self):
        environment = session_environment({"XDG_RUNTIME_DIR": "/run/user/1000",
                                           "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus",
                                           "SECRET": "must-not-leak"})
        self.assertEqual(environment, {"XDG_RUNTIME_DIR": "/run/user/1000",
                                       "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus"})

    def test_the_runtime_directory_is_derived_and_the_bus_named_only_when_present(self):
        socket = SessionEnvironmentTest.socket
        self.assertEqual(session_environment({}, uid=1000, is_socket=lambda path: path == socket),
                         {"XDG_RUNTIME_DIR": "/run/user/1000",
                          "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus"})
        # No bus socket: the runtime directory is still there, the bus is not invented.
        self.assertEqual(session_environment({}, uid=1000, is_socket=lambda path: False),
                         {"XDG_RUNTIME_DIR": "/run/user/1000"})

    socket = os.path.join("/run/user/1000", "bus")


@unittest.skipUnless(sys.platform == "linux", "Linux agents")
class RuntimeCapConfigTest(unittest.TestCase):
    """The custom-runtime caps are operator-configurable; the settings file stays
    private to the owner."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def _env(self, name, value):
        previous = os.environ.get(name)
        os.environ[name] = value
        self.addCleanup(lambda: os.environ.__setitem__(name, previous)
                        if previous is not None else os.environ.pop(name, None))

    def test_the_count_cap_is_configurable_and_names_the_limit(self):
        from memories import InputError
        from runtime_discovery import RuntimeSettings, max_custom

        self._env("CONTROL_ROOM_MAX_CUSTOM_RUNTIMES", "1")
        self.assertEqual(max_custom(), 1)
        settings = RuntimeSettings(self.root)
        settings.add({"id": "custom-1", "name": "One", "command": "one", "args": []})
        with self.assertRaisesRegex(InputError, "maximum number of custom ACP runtimes \\(1\\)"):
            settings.add({"id": "custom-2", "name": "Two", "command": "two", "args": []})

    def test_the_settings_size_cap_is_configurable(self):
        from runtime_discovery import RuntimeSettings, max_registry_bytes

        self._env("CONTROL_ROOM_MAX_REGISTRY_BYTES", "64")
        self.assertEqual(max_registry_bytes(), 64)
        file = self.root / "agent-runtimes.json"
        file.write_text("[]")
        file.chmod(0o600)
        self.assertEqual(RuntimeSettings(self.root).rows, {})
        file.write_text(json.dumps([{"id": "custom-1", "name": "n" * 80,
                                     "command": "true", "args": []}]))
        with self.assertRaisesRegex(ValueError, "Invalid private agent runtime settings file"):
            RuntimeSettings(self.root)

    def test_a_settings_file_readable_by_others_is_refused(self):
        from runtime_discovery import RuntimeSettings

        file = self.root / "agent-runtimes.json"
        file.write_text("[]")
        file.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "Invalid private agent runtime settings file"):
            RuntimeSettings(self.root)
        file.chmod(0o600)
        self.assertEqual(RuntimeSettings(self.root).rows, {})


if __name__ == "__main__":
    unittest.main()
