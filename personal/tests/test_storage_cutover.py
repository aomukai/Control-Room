"""The detached cutover: stop the host, move the Mycelium root, start it again.

The orchestrator records each step in the installation catalog before it stops
the host, so progress survives the window in which nothing is running, and it
records a restart command when a step fails so the operator can bring the host
back. Exercised in-process with no service, and with a service whose commands
are recorded rather than run.

Uses disposable stores only; `CONTROL_ROOM_MYCELIUM_SOURCE` must point at the
current Mycelium checkout.
"""
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

import storage_cutover as cutover
from memories import Library

SOURCE = Path(os.environ.get("CONTROL_ROOM_MYCELIUM_SOURCE", Path.home() / "Ninereeds/Mycelium"))


class UnitDetection(unittest.TestCase):
    """The cutover names the unit that owns the host, and nothing invented."""

    def test_the_deepest_service_component_names_the_unit(self):
        self.assertEqual(cutover._unit_from_cgroup(
            "0::/user.slice/user-1000.slice/user@1000.service/app.slice/control-room.service\n"),
            "control-room")

    def test_the_session_manager_is_never_a_cutover_target(self):
        self.assertIsNone(cutover._unit_from_cgroup(
            "0::/user.slice/user-1000.slice/user@1000.service/app.slice/app-gnome-term.scope\n"))

    def test_no_systemd_names_no_unit(self):
        self.assertIsNone(cutover._unit_from_cgroup(""))

    def test_unit_name_reads_this_process_cgroup(self):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory, ignore_errors=True)
        cgroup = directory / "cgroup"
        cgroup.write_text("0::/user.slice/user-1000.slice/user@1000.service/app.slice/control-room.service\n",
                          encoding="utf-8")
        with mock.patch.object(cutover, "CGROUP", cgroup):
            cutover._unit_from_cgroup.cache_clear()
            self.addCleanup(cutover._unit_from_cgroup.cache_clear)
            self.assertEqual(cutover.unit_name(), "control-room")


@unittest.skipUnless((SOURCE / "mycelium" / "store.py").is_file(), "requires Mycelium")
class StorageCutover(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.root = self.base / "data"
        self.library = Library(self.root, SOURCE)
        self.scope = self.library.start_personal_ai("Alpha")["id"]
        self.library.capture(self.scope, "the first remembered fact", operation_id="cutover-op-1")
        self.mycelium = self.base / "minds"
        self.library.set_mycelium_root(str(self.mycelium))
        self.library.migrate_mind(self.scope, confirm=True)
        self.slug = next(row["slug"] for row in self.library.storage_minds() if row["id"] == self.scope)

    def _reopen(self):
        return Library(self.root, SOURCE)

    def test_in_process_cutover_moves_the_root_and_records_the_operation(self):
        target = self.base / "new"
        report = cutover.run(self.root, SOURCE, target, service=None)
        self.assertEqual(report["state"], "done")
        self.assertTrue(report["changed"])
        self.assertEqual(report["target"], str(target))
        reopened = self._reopen()
        self.assertEqual(reopened.mycelium_root, target)
        self.assertEqual(reopened.layout(self.scope), "manifest")
        self.assertEqual(reopened.store_path(self.scope), target / self.slug / "store.sqlite3")
        self.assertEqual([item["text"] for item in reopened.memories(self.scope)],
                         ["the first remembered fact"])
        operation = reopened.storage_operation()
        self.assertEqual(operation["operation"], "cutover")
        self.assertEqual(operation["state"], "done")
        self.assertEqual(operation["target"], str(target))
        self.assertIsNone(operation["error"])
        entries = operation["steps"]
        self.assertEqual([entry["name"] for entry in entries[:len(cutover.STEPS)]], list(cutover.STEPS))
        self.assertEqual([entry["name"] for entry in entries if entry.get("state")],
                         ["stop", "relocate", "start"])

    def test_a_failed_cutover_restarts_the_host_and_records_the_restart(self):
        occupied = self.base / "occupied"
        occupied.mkdir(mode=0o700)
        os.chmod(occupied, 0o700)
        (occupied / "stray.txt").write_text("not ours", encoding="utf-8")
        calls = []
        with mock.patch.object(cutover, "service_command",
                               lambda service, action, timeout=None: calls.append((service, action)) or []):
            report = cutover.run(self.root, SOURCE, occupied, service="unit")
        self.assertEqual(report["state"], "failed")
        self.assertFalse(report["changed"])
        self.assertIn("Nonempty folder", report["error"])
        self.assertEqual(calls, [("unit", "stop"), ("unit", "start")])
        self.assertEqual(report["restart"]["unit"], "unit")
        self.assertEqual(report["restart"]["argv"], ["systemctl", "--user", "start", "unit"])
        self.assertEqual(report["restart"]["reason"], report["error"])
        operation = self._reopen().storage_operation()
        self.assertEqual(operation["state"], "failed")
        self.assertEqual(operation["error"], report["error"])
        self.assertEqual(operation["restart"], report["restart"])
        # The old root is still the configured one, and the host was told to start.
        self.assertEqual(self._reopen().mycelium_root, self.mycelium)
        self.assertEqual(self._reopen().layout(self.scope), "manifest")

    def test_a_flat_installation_is_migrated_first_only_when_asked(self):
        root = self.base / "flat"
        library = Library(root, SOURCE)
        scope = library.start_personal_ai("Beta")["id"]
        library.capture(scope, "flat fact", operation_id="flat-op")
        migrated = cutover.run(root, SOURCE, self.base / "flat-minds", scopes=[scope],
                               migrate=True, service=None)
        self.assertEqual(migrated["state"], "done")
        self.assertEqual(migrated["scopes"], [scope])
        reopened = Library(root, SOURCE)
        self.assertEqual(reopened.layout(scope), "manifest")
        self.assertEqual(reopened.store_path(scope).parent.parent, self.base / "flat-minds")
        self.assertEqual([item["text"] for item in reopened.memories(scope)], ["flat fact"])

        plain = self.base / "flat-plain"
        left = Library(plain, SOURCE)
        kept = left.start_personal_ai("Gamma")["id"]
        left.capture(kept, "kept flat", operation_id="kept-op")
        report = cutover.run(plain, SOURCE, self.base / "plain-minds", service=None)
        self.assertEqual(report["state"], "done")
        self.assertEqual(report["scopes"], [])
        reopened = Library(plain, SOURCE)
        self.assertEqual(reopened.mycelium_root, self.base / "plain-minds")
        self.assertEqual(reopened.layout(kept), "legacy")
        self.assertEqual(reopened.store_path(kept), plain / f"{kept}.sqlite3")
        self.assertEqual([item["text"] for item in reopened.memories(kept)], ["kept flat"])

    def test_launch_cutover_names_the_migrate_flag_and_the_owning_unit(self):
        recorded = {}

        def start(argv, **options):
            recorded["argv"] = argv
            return SimpleNamespace(returncode=0, stdout="{}", stderr="")
        with mock.patch.object(cutover.subprocess, "run", start), \
                mock.patch.object(cutover, "unit_name", return_value="control-room"):
            report = self.library.launch_cutover(self.base / "new", scopes=[self.scope])
        self.assertTrue(report["started"])
        argv = recorded["argv"]
        self.assertIn("--migrate", argv)
        self.assertEqual([argv[index + 1] for index, item in enumerate(argv) if item == "--scope"],
                         [self.scope])
        self.assertEqual(argv[argv.index("--service") + 1], "control-room")
        with mock.patch.object(cutover.subprocess, "run", start), \
                mock.patch.object(cutover, "unit_name", return_value=None):
            self.library.launch_cutover(self.base / "new", migrate=True)
        self.assertIn("--migrate", recorded["argv"])
        self.assertNotIn("--service", recorded["argv"])

    def test_main_reports_json_and_refuses_a_scope_without_migrate(self):
        target = self.base / "new"
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cutover.main(["--data-root", str(self.root), "--mycelium-source", str(SOURCE),
                                 "--target", str(target), "--run"])
        self.assertEqual(code, 0)
        report = json.loads(out.getvalue())
        self.assertEqual(report["state"], "done")
        self.assertEqual(self._reopen().mycelium_root, target)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as caught:
            cutover.main(["--data-root", str(self.root), "--mycelium-source", str(SOURCE),
                          "--target", str(self.base / "other"), "--scope", self.scope, "--run"])
        self.assertEqual(caught.exception.code, 2)

    def test_detach_rewrites_detach_to_run_and_reports_the_unit(self):
        argv = [sys.executable, "-B", "-m", "storage_cutover", "--data-root", str(self.root),
                "--mycelium-source", str(SOURCE), "--target", str(self.base / "new"), "--detach"]
        recorded = {}

        class _Process:
            pid = 4321

        def fake_popen(command, **kwargs):
            recorded["command"] = command
            recorded["kwargs"] = kwargs
            return _Process()

        with mock.patch.object(cutover.shutil, "which", return_value=None), \
                mock.patch.object(cutover.subprocess, "Popen", fake_popen):
            report = cutover.detach(argv, data_root=str(self.root))
        self.assertTrue(report["started"])
        self.assertEqual(report["unit"], cutover.DETACHED_UNIT)
        self.assertEqual(report["pid"], 4321)
        self.assertNotIn("--detach", recorded["command"])
        self.assertIn("--run", recorded["command"])
        self.assertEqual(recorded["command"][:3], [sys.executable, "-B", "-m"])
        self.assertTrue(recorded["kwargs"]["start_new_session"])
        self.assertEqual(recorded["command"].count("--run"), 1)
        self.addCleanup(os.unlink, report["log"])
        self.assertTrue(Path(report["log"]).is_file())

    def test_the_transient_unit_carries_the_module_directory(self):
        """systemd-run starts the unit with the manager's env and cwd, so the
        module directory must be passed or the unit cannot import the module."""
        argv = [sys.executable, "-B", "-m", "storage_cutover", "--data-root", str(self.root),
                "--mycelium-source", str(SOURCE), "--target", str(self.base / "new"), "--detach"]
        recorded = {}

        class _Completed:
            returncode = 0
            stdout = "Running as unit: cr-mycelium-cutover.service; invocation ID: deadbeef"
            stderr = ""

        def fake_run(command, **kwargs):
            recorded["command"] = command
            recorded["kwargs"] = kwargs
            return _Completed()

        with mock.patch.object(cutover.shutil, "which", return_value="/usr/bin/systemd-run"), \
                mock.patch.object(cutover.Path, "is_socket", return_value=True), \
                mock.patch.object(cutover.subprocess, "run", fake_run):
            report = cutover.detach(argv, data_root=str(self.root))
        self.assertTrue(report["started"])
        self.assertEqual(report["unit"], cutover.DETACHED_UNIT)
        command = recorded["command"]
        self.assertIn("--user", command)
        self.assertIn("--collect", command)
        self.assertIn(f"--working-directory={cutover.MODULE_DIRECTORY}", command)
        self.assertIn(f"--setenv=PYTHONPATH={cutover.MODULE_DIRECTORY}", command)
        self.assertNotIn("--detach", command)
        self.assertEqual(command.count("--run"), 1)


if __name__ == "__main__":
    unittest.main()
