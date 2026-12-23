"""Scheduler cursor recovery and sweep accounting (audit B-2, B-4).

A corrupt or unreadable ``backup_scheduler.json`` must not make the scheduler
unconstructible: the evidence is quarantined beside the live file and a safe
default cursor is rebuilt, which fires no sweep on its own. An empty sweep is a
success that advances the cursor without a retry, while a per-mind failure still
records the bounded retry. The existing guarantees (one scheduler per lease,
duplicate-owner refusal, interval change, catch-up) are pinned here.
"""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest import mock

import backup_scheduler
from backup_scheduler import BackupScheduler, RETRY_SECONDS
from memories import Library

SOURCE = Path(os.environ.get("CONTROL_ROOM_MYCELIUM_SOURCE", Path.home() / "Ninereeds/Mycelium"))


def _now():
    return datetime.now(timezone.utc)


class FlakyLibrary(Library):
    """Fails the first sweep at the archive fault-injection boundary, then passes.

    The retry therefore runs the real ``backup_all``/``publish`` pipeline against
    a real SQLite store and a real destination on the second attempt."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.partials = 0

    def _backup_checkpoint(self, step):
        if step == "partial":
            self.partials += 1
            if self.partials == 1:
                raise OSError("injected first-sweep failure")


class BackupSchedulerTest(unittest.TestCase):
    def setUp(self):
        if not (SOURCE / "mycelium" / "store.py").is_file():
            self.skipTest("Set CONTROL_ROOM_MYCELIUM_SOURCE to the current Mycelium checkout")
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "data"
        self.mycelium = Path(self._tmp.name) / "mycelium"
        self.library = Library(self.root, SOURCE, mycelium_root=self.mycelium)

    def tearDown(self):
        self._tmp.cleanup()

    def _mind(self, name="Alpha"):
        scope = self.library.start_personal_ai(name)["id"]
        self.library.capture(scope, "the first remembered fact", operation_id="scheduler-op")
        return scope

    def _cursor(self):
        return self.root / "backup_scheduler.json"

    def _quarantined(self):
        return sorted(self.root.glob("backup_scheduler.json.corrupt-*"))

    def _assert_scheduler_recovered(self, payload, *, evidence_readable=True):
        scheduler = BackupScheduler(self.library, self.root)
        try:
            status = scheduler.status()
            self.assertEqual(status["state"], "idle")
            self.assertTrue(status["nextDue"])
            # The rebuilt cursor carries no lastRun, so its first sweep is a
            # full interval away: construction never fires a backup.
            self.assertFalse(scheduler._due(_now()))
            self.assertTrue(scheduler._due(_now() + timedelta(hours=169)))
        finally:
            scheduler.close()
        quarantined = self._quarantined()
        self.assertEqual(len(quarantined), 1)
        self.assertEqual(quarantined[0].parent, self.root)
        if evidence_readable:
            self.assertEqual(quarantined[0].read_bytes(), payload)
        # A durable, valid replacement cursor exists and nothing was archived.
        self.assertEqual(json.loads(self._cursor().read_text("utf8"))["state"], "idle")
        self.assertEqual(self.library.backup_index(), [])

    def test_corrupt_cursor_is_quarantined_and_rebuilt(self):
        cases = {
            "truncated-json": b'{"state": "idle", "interval":',
            "empty-file": b"",
            "wrong-json-type": b'["idle", 24]',
            "wrong-value-type": b'{"state": "idle", "interval": "24"}',
        }
        for name, payload in cases.items():
            with self.subTest(name):
                self._quarantine_file(payload)
                self._assert_scheduler_recovered(payload)

    def test_unreadable_cursor_is_quarantined_and_rebuilt(self):
        payload = b'{"state": "complete", "interval": 24, "lastRun": "2020-01-01T00:00:00+00:00"}'
        path = self._quarantine_file(payload)
        os.chmod(path, 0o000)
        if os.access(path, os.R_OK):
            os.chmod(path, 0o600)
            self.skipTest("This user can read any file; a permission error cannot be simulated.")
        self._assert_scheduler_recovered(payload, evidence_readable=False)
        quarantined = self._quarantined()[0]
        os.chmod(quarantined, 0o600)
        self.assertEqual(quarantined.read_bytes(), payload)

    def _quarantine_file(self, payload):
        """Put ``payload`` at the cursor path so the next construction must cope."""
        path = self._cursor()
        for stale in self._quarantined():
            stale.unlink()
        path.write_bytes(payload)
        return path

    def test_quarantine_is_logged_with_the_path(self):
        path = self._quarantine_file(b"{")
        with self.assertLogs(level="WARNING") as captured:
            scheduler = BackupScheduler(self.library, self.root)
        scheduler.close()
        self.assertIn(str(path), captured.output[-1])

    def test_rebuilt_cursor_defers_a_disabled_policy(self):
        self.library.set_backup_policy(interval_hours=0)
        self._quarantine_file(b'{"state": "error", "interval":')
        scheduler = BackupScheduler(self.library, self.root)
        try:
            self.assertIsNone(scheduler.status()["nextDue"])
            self.assertFalse(scheduler._due(_now()))
        finally:
            scheduler.close()
        self.assertEqual(len(self._quarantined()), 1)

    def test_empty_sweep_is_success_without_retry(self):
        self.assertEqual(self.library.storage_minds(), [])
        scheduler = BackupScheduler(self.library, self.root)
        try:
            self.assertTrue(scheduler.run_once())
            status = scheduler.status()
            self.assertEqual(status["state"], "complete")
            self.assertIsNone(status["retryAt"])
            self.assertIsNone(status["lastError"])
            self.assertTrue(status["lastRun"])
            self.assertTrue(status["nextDue"])
            self.assertEqual(self.library.backup_index(), [])
        finally:
            scheduler.close()

    def test_failed_sweep_still_sets_the_bounded_retry(self):
        scope = self._mind()
        self.library.store_path(scope).unlink()
        scheduler = BackupScheduler(self.library, self.root)
        try:
            self.assertFalse(scheduler.run_once())
            status = scheduler.status()
            self.assertEqual(status["state"], "error")
            self.assertTrue(status["lastError"])
            self.assertIsNone(status["lastRun"])
            delta = (datetime.fromisoformat(status["retryAt"]) - _now()).total_seconds()
            self.assertGreater(delta, RETRY_SECONDS - 30)
            self.assertLessEqual(delta, RETRY_SECONDS + 30)
            self.assertEqual(self.library.backup_index(scope), [])
        finally:
            scheduler.close()

    def _await(self, condition, timeout=20):
        deadline = time.monotonic() + timeout
        while not condition() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(condition(), "the retry did not fire within the bound")

    def test_retry_deadline_is_not_masked_by_the_interval(self):
        scope = self._mind()
        self.library.store_path(scope).unlink()
        scheduler = BackupScheduler(self.library, self.root)
        try:
            self.assertFalse(scheduler.run_once())
            status = scheduler.status()
            retry = datetime.fromisoformat(status["retryAt"])
            self.assertAlmostEqual((retry - _now()).total_seconds(), RETRY_SECONDS, delta=30)
            self.assertGreater(datetime.fromisoformat(status["nextDue"]), retry + timedelta(hours=1))
            # The computed wake deadline is the retry, never the later interval.
            self.assertEqual(scheduler._next(), retry)
            self.assertTrue(scheduler._due(retry + timedelta(seconds=1)))
            self.assertFalse(scheduler._due(retry - timedelta(seconds=60)))
        finally:
            scheduler.close()

    def test_a_failed_sweep_is_retried_within_the_bound(self):
        self._mind()
        flaky = FlakyLibrary(self.root, SOURCE, mycelium_root=self.mycelium)
        with mock.patch.object(backup_scheduler, "RETRY_SECONDS", 1):
            scheduler = BackupScheduler(flaky, self.root, autostart=True)
            try:
                self.assertTrue(scheduler.request_run())
                self._await(lambda: flaky.partials >= 2 and scheduler.status()["state"] == "complete")
                self.assertEqual(scheduler.status()["state"], "complete")
                self.assertEqual(len(flaky.backup_index()), 1)
            finally:
                scheduler.close()

    def test_disabled_interval_retry_deadline_is_the_retry(self):
        self.library.set_backup_policy(interval_hours=0)
        scope = self._mind()
        self.library.store_path(scope).unlink()
        scheduler = BackupScheduler(self.library, self.root)
        try:
            self.assertIsNone(scheduler.status()["nextDue"])
            self.assertFalse(scheduler.run_once())
            status = scheduler.status()
            self.assertIsNone(status["nextDue"])
            retry = datetime.fromisoformat(status["retryAt"])
            self.assertEqual(scheduler._next(), retry)
            self.assertTrue(scheduler._due(retry + timedelta(seconds=1)))
            self.assertFalse(scheduler._due(retry - timedelta(seconds=60)))
        finally:
            scheduler.close()

    def test_disabled_interval_still_retries_a_failed_sweep(self):
        self.library.set_backup_policy(interval_hours=0)
        self._mind()
        flaky = FlakyLibrary(self.root, SOURCE, mycelium_root=self.mycelium)
        with mock.patch.object(backup_scheduler, "RETRY_SECONDS", 1):
            scheduler = BackupScheduler(flaky, self.root, autostart=True)
            try:
                self.assertTrue(scheduler.request_run())
                self._await(lambda: flaky.partials >= 2 and scheduler.status()["state"] == "complete")
                status = scheduler.status()
                self.assertEqual(status["state"], "complete")
                self.assertIsNone(status["nextDue"])
                self.assertEqual(len(flaky.backup_index()), 1)
            finally:
                scheduler.close()

    def test_interval_change_and_catch_up_behave_as_before(self):
        self._mind()
        self.library.set_backup_policy(interval_hours=0)
        scheduler = BackupScheduler(self.library, self.root)
        try:
            self.assertIsNone(scheduler.status()["nextDue"])
            self.assertFalse(scheduler._due(_now()))
            self.library.set_backup_policy(interval_hours=24)
            now = _now()
            self.assertFalse(scheduler._due(now))
            self.assertEqual(scheduler.status()["interval"], 24)
            next_due = datetime.fromisoformat(scheduler.status()["nextDue"])
            self.assertGreaterEqual(next_due, now + timedelta(hours=24) - timedelta(seconds=5))
            self.assertTrue(scheduler._due(now + timedelta(hours=25)))
            self.assertFalse(scheduler._due(now + timedelta(hours=23)))
            self.assertTrue(scheduler.run_once())
            status = scheduler.status()
            self.assertEqual(status["state"], "complete")
            self.assertIsNone(status["retryAt"])
            self.assertGreaterEqual(datetime.fromisoformat(status["nextDue"]),
                                    _now() + timedelta(hours=24) - timedelta(seconds=5))
            self.assertEqual(len(self.library.backup_index()), 1)
        finally:
            scheduler.close()

    def test_duplicate_scheduler_is_refused_and_the_lease_is_reusable(self):
        first = BackupScheduler(self.library, self.root)
        try:
            with self.assertRaises(ValueError):
                BackupScheduler(self.library, self.root)
        finally:
            first.close()
        second = BackupScheduler(self.library, self.root)
        second.close()

    def test_scheduler_requires_the_installation_root(self):
        other = Path(self._tmp.name) / "elsewhere"
        other.mkdir(mode=0o700)
        with self.assertRaises(ValueError):
            BackupScheduler(self.library, other)


if __name__ == "__main__":
    unittest.main()
