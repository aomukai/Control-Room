"""Quicksave slots, named checkpoints and opt-in autosave rotation (Vesta task 1).

Each mind owns one fixed quicksave slot that verification replaces atomically;
a confirmed quickload restores only the active mind's store and never consumes
the save; named checkpoints and automatic snapshots rotate under the autosave
policy while the slot and checkpoint survive it.
"""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import tarfile
import tempfile
import unittest

from memories import InputError, Library, file_digest
from storage_backup import AUTO, CHECKPOINT, QUICKSAVE, prune_autosaves, publish

SOURCE = Path(os.environ.get("CONTROL_ROOM_MYCELIUM_SOURCE", Path.home() / "Ninereeds/Mycelium"))


class QuicksaveTest(unittest.TestCase):
    def setUp(self):
        if not (SOURCE / "mycelium" / "store.py").is_file():
            self.skipTest("Set CONTROL_ROOM_MYCELIUM_SOURCE to the current Mycelium checkout")
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "data"
        self.mycelium = Path(self._tmp.name) / "mycelium"
        self.library = Library(self.root, SOURCE, mycelium_root=self.mycelium)
        self.scope = self.library.start_personal_ai("Alpha")["id"]
        self.library.capture(self.scope, "the first remembered fact", operation_id="qs-op")

    def tearDown(self):
        self._tmp.cleanup()

    # --- helpers -------------------------------------------------------------

    def _add_beta(self):
        beta = self.library.add_mind("Beta")
        beta_id = beta["id"]
        # capture() binds to the active personal mind (the Library.open gate),
        # so switch for the write and restore the scope before returning.
        self.library.switch_mind(beta_id)
        self.library.capture(beta_id, "the beta fact", operation_id="qs-beta")
        self.library.switch_mind(self.scope)
        return beta_id

    def _destination(self, scope, library=None):
        library = library or self.library
        return Path(library.backup_policy()["root"]) / scope

    @staticmethod
    def _partials(folder):
        # Slot partials are hidden dotfiles; iterdir avoids glob's dotfile rules.
        return sorted(p.name for p in Path(folder).iterdir() if p.name.endswith(".partial"))

    def _backdate(self, row, hours, library=None):
        """Rewrite one archive's own timestamps and its index row together."""
        library = library or self.library
        path = Path(row["path"])
        with tarfile.open(path, "r:gz") as tar:
            members = sorted(tar.getnames())
            payloads = {name: tar.extractfile(name).read() for name in members}
        stamp = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
        meta = json.loads(payloads["meta.json"])
        manifest = json.loads(payloads["manifest.json"])
        meta["created"] = stamp
        manifest["created"] = stamp
        payloads["manifest.json"] = json.dumps(manifest).encode("utf8")
        # validate() re-hashes every member but meta.json itself, so the
        # rewritten manifest's digest must be recorded before serialising meta.
        meta["sha256"]["manifest.json"] = hashlib.sha256(payloads["manifest.json"]).hexdigest()
        payloads["meta.json"] = json.dumps(meta).encode("utf8")
        with tarfile.open(path, "w:gz", format=tarfile.USTAR_FORMAT) as tar:
            for name in members:
                info = tarfile.TarInfo(name)
                info.size = len(payloads[name])
                tar.addfile(info, io.BytesIO(payloads[name]))
        with closing(sqlite3.connect(library.catalog)) as db, db:
            db.execute("UPDATE backup_index SET created=?, bytes=?, sha256=? "
                       "WHERE mind=? AND path=?",
                       (stamp, path.stat().st_size, file_digest(path), row["mind"], str(path)))

    # --- quicksave slots ------------------------------------------------------

    def test_each_mind_owns_one_slot_replaced_atomically(self):
        alpha_row = self.library.quicksave_mind(self.scope)
        beta_id = self._add_beta()
        beta_row = self.library.quicksave_mind(beta_id)
        self.assertEqual(Path(alpha_row["path"]), self._destination(self.scope) / "quicksave.tar.gz")
        self.assertEqual(Path(beta_row["path"]), self._destination(beta_id) / "quicksave.tar.gz")
        for scope, row in ((self.scope, alpha_row), (beta_id, beta_row)):
            quicksaves = [r for r in self.library.backup_index(scope) if r["kind"] == QUICKSAVE]
            self.assertEqual([r["path"] for r in quicksaves], [row["path"]])
        # The second save replaces the same slot; nothing accumulates beside it.
        self.library.capture(self.scope, "a fact added after the first save", operation_id="qs-op2")
        second = self.library.quicksave_mind(self.scope)
        self.assertEqual(second["path"], alpha_row["path"])
        self.assertNotEqual(second["sha256"], alpha_row["sha256"])
        quicksaves = [r for r in self.library.backup_index(self.scope) if r["kind"] == QUICKSAVE]
        self.assertEqual([r["path"] for r in quicksaves], [alpha_row["path"]])
        archives = sorted(p.name for p in self._destination(self.scope).iterdir()
                          if p.name.endswith(".tar.gz"))
        self.assertEqual(archives, ["quicksave.tar.gz"])
        self.assertEqual(self._partials(self._destination(self.scope)), [])

    def test_quickload_restores_only_the_active_mind(self):
        beta_id = self._add_beta()
        self.library.quicksave_mind(self.scope)
        beta_row = self.library.quicksave_mind(beta_id)
        self.library.capture(self.scope, "a fact added after the quicksave", operation_id="qs-op2")
        self.assertEqual(len(self.library.memories(self.scope)), 2)

        result = self.library.quickload_mind(self.scope, confirm=True)
        self.assertEqual(result["counts"]["memories"], 1)
        texts = [entry["text"] for entry in self.library.memories(self.scope)]
        self.assertIn("the first remembered fact", texts)
        self.assertNotIn("a fact added after the quicksave", texts)
        # Beta keeps its store untouched; minds() counts it read-only from the
        # sqlite file directly, so non-interference needs no mind switch.
        beta_mind = next(m for m in self.library.minds() if m["id"] == beta_id)
        self.assertEqual(beta_mind["memoryCount"], 1)
        current = next(r for r in self.library.backup_index(beta_id) if r["kind"] == QUICKSAVE)
        self.assertEqual(current["sha256"], beta_row["sha256"])
        kinds = [r["kind"] for r in self.library.backup_index(self.scope)]
        self.assertEqual(sorted(kinds), ["pre-restore", "quicksave"])

    def test_quickload_is_repeatable_and_never_consumes_the_save(self):
        row = self.library.quicksave_mind()  # implicit scope: the active mind
        self.assertEqual(Path(row["path"]).parent, self._destination(self.scope))
        self.library.capture(self.scope, "a fact added after the quicksave", operation_id="qs-op2")
        first = self.library.quickload_mind(self.scope, confirm=True)
        second = self.library.quickload_mind(confirm=True)  # implicit scope again
        self.assertEqual(first["counts"], second["counts"])
        self.assertEqual([entry["text"] for entry in self.library.memories(self.scope)],
                         ["the first remembered fact"])
        current = next(r for r in self.library.backup_index(self.scope) if r["kind"] == QUICKSAVE)
        self.assertEqual(current["path"], row["path"])
        self.assertEqual(file_digest(Path(row["path"])), current["sha256"])
        with self.assertRaises(InputError):
            self.library.quickload_mind(self.scope)  # confirm defaults to False

    def test_a_failed_save_keeps_the_last_good_slot(self):
        good = self.library.quicksave_mind(self.scope)
        scope = self.scope

        class Torn(Library):
            """Corrupt the partial archive just before the real verification."""

            def _backup_checkpoint(self, step):
                if step == "partial":
                    partials = [p for p in (self.backup_root() / scope).iterdir()
                                if p.name.endswith(".partial")]
                    # Plain assert: a Torn instance is a Library, not a TestCase.
                    assert len(partials) == 1, partials
                    partials[0].write_bytes(b"torn")

        torn = Torn(self.root, SOURCE, mycelium_root=self.mycelium)
        with self.assertRaises(InputError):
            torn.quicksave_mind(scope)
        row = next(r for r in torn.backup_index(scope) if r["kind"] == QUICKSAVE)
        self.assertEqual(row["path"], good["path"])
        self.assertEqual(row["sha256"], good["sha256"])
        self.assertEqual(file_digest(Path(good["path"])), good["sha256"])
        self.assertEqual(self._partials(self._destination(scope, torn)), [])

    def test_quickload_gates_confirm_active_mind_and_slot(self):
        with self.assertRaises(InputError):
            self.library.quickload_mind(self.scope)  # not confirmed
        beta_id = self._add_beta()
        beta_row = self.library.quicksave_mind(beta_id)
        with self.assertRaisesRegex(InputError, "active mind"):
            self.library.quickload_mind(beta_id, confirm=True)  # not the active mind
        with self.assertRaises((InputError, KeyError)):
            # The generic restore path binds identity per scope; Beta is
            # registered but is not this installation's personal mind.
            self.library.restore_backup(beta_id, beta_row["path"], confirm=True,
                                        digest=beta_row["sha256"])
        with self.assertRaisesRegex(InputError, "no quicksave"):
            self.library.quickload_mind(self.scope, confirm=True)  # Alpha has no slot yet

    def test_quicksave_status_reports_slot_availability(self):
        empty = self.library.quicksave_status()
        self.assertFalse(empty["exists"])
        self.assertFalse(empty["available"])
        row = self.library.quicksave_mind()  # implicit scope: the active mind
        status = self.library.quicksave_status(self.scope)
        self.assertTrue(status["exists"])
        self.assertTrue(status["available"])
        self.assertEqual(status["state"], "verified")
        self.assertEqual(status["bytes"], Path(row["path"]).stat().st_size)
        Path(row["path"]).write_bytes(b"short")
        damaged = self.library.quicksave_status()
        self.assertFalse(damaged["available"])
        self.assertIn(damaged["state"], ("unavailable", "diverged"))

    # --- named checkpoints ----------------------------------------------------

    def test_named_checkpoints_survive_autosave_rotation(self):
        self.library.quicksave_mind(self.scope)
        saved = self.library.checkpoint_mind(self.scope, "Launch v1.2")
        self.assertEqual(Path(saved["path"]).name, "checkpoint-launch-v1-2.tar.gz")
        self.assertEqual(saved["kind"], CHECKPOINT)
        for name in ("!!!", "", None):
            with self.assertRaises(InputError):
                self.library.checkpoint_mind(self.scope, name)
        self.library.set_autosave_policy(enabled=True, retention_count=1)
        rows = [publish(self.library, self.scope, AUTO) for _ in range(3)]
        removed = prune_autosaves(self.library, self.scope)
        self.assertEqual(set(removed), {rows[0]["path"], rows[1]["path"]})
        kinds = sorted(r["kind"] for r in self.library.backup_index(self.scope))
        self.assertEqual(kinds, ["auto", "checkpoint", "quicksave"])
        self.assertTrue(Path(saved["path"]).is_file())
        self.assertTrue((self._destination(self.scope) / "quicksave.tar.gz").is_file())

    # --- autosave policy ------------------------------------------------------

    def test_autosave_defaults_and_schedule(self):
        self.assertEqual(self.library.autosave_policy(),
                         {"enabled": False, "intervalHours": 24, "retentionCount": 7,
                          "retentionAgeHours": 720, "retentionBytes": None})
        self.assertEqual(self.library.autosave_schedule(), {"intervalHours": 0})
        self.library.set_autosave_policy(enabled=True)
        self.assertEqual(self.library.autosave_schedule(), {"intervalHours": 24})
        self.library.set_autosave_policy(enabled=False, interval_hours=6)
        self.assertEqual(self.library.autosave_schedule(), {"intervalHours": 0})
        self.assertEqual(self.library.autosave_policy()["intervalHours"], 6)

    def test_autosave_policy_validation(self):
        for kwargs in ({"interval_hours": 0}, {"interval_hours": 8761},
                       {"retention_count": 0}, {"retention_count": True},
                       {"retention_age_hours": 0}, {"enabled": "yes"},
                       {"retention_bytes": -1}, {"retention_bytes": True}):
            with self.assertRaises(InputError):
                self.library.set_autosave_policy(**kwargs)
        # A refused edit changes nothing.
        self.assertEqual(self.library.autosave_policy(),
                         {"enabled": False, "intervalHours": 24, "retentionCount": 7,
                          "retentionAgeHours": 720, "retentionBytes": None})

    def test_autosave_policy_is_independent_of_the_backup_policy(self):
        self.library.set_backup_policy(interval_hours=12)
        with closing(sqlite3.connect(self.library.catalog)) as db:
            row = db.execute("SELECT updated, backup_interval_hours, backup_retention "
                             "FROM storage_settings WHERE singleton=1").fetchone()
        self.library.set_autosave_policy(enabled=True, interval_hours=6, retention_count=3,
                                         retention_age_hours=100, retention_bytes=4096)
        self.assertEqual(self.library.autosave_policy(),
                         {"enabled": True, "intervalHours": 6, "retentionCount": 3,
                          "retentionAgeHours": 100, "retentionBytes": 4096})
        with closing(sqlite3.connect(self.library.catalog)) as db:
            after = db.execute("SELECT updated, backup_interval_hours, backup_retention "
                               "FROM storage_settings WHERE singleton=1").fetchone()
        self.assertEqual(after, row)  # the autosave writer touches only auto_* columns
        # Omitted fields keep their value; a None disk limit clears to unlimited.
        self.library.set_autosave_policy(interval_hours=48)
        policy = self.library.autosave_policy()
        self.assertEqual((policy["retentionCount"], policy["retentionAgeHours"],
                          policy["retentionBytes"]), (3, 100, 4096))
        self.library.set_autosave_policy(retention_bytes=None)
        self.assertIsNone(self.library.autosave_policy()["retentionBytes"])
        with closing(sqlite3.connect(self.library.catalog)) as db:
            self.assertIsNone(db.execute("SELECT auto_retention_bytes FROM storage_settings "
                                         "WHERE singleton=1").fetchone()[0])

    # --- autosave rotation ----------------------------------------------------

    def test_count_rotation_keeps_the_newest(self):
        rows = [publish(self.library, self.scope, AUTO) for _ in range(3)]
        self.library.set_autosave_policy(retention_count=1)
        removed = prune_autosaves(self.library, self.scope)
        self.assertEqual(set(removed), {rows[0]["path"], rows[1]["path"]})
        kept = [r["path"] for r in self.library.backup_index(self.scope)]
        self.assertEqual(kept, [rows[2]["path"]])

    def test_age_rotation_drops_only_the_older_snapshot(self):
        rows = [publish(self.library, self.scope, AUTO) for _ in range(2)]
        self._backdate(rows[0], 800)
        removed = prune_autosaves(self.library, self.scope)
        self.assertEqual(set(removed), {rows[0]["path"]})
        kinds = [r["kind"] for r in self.library.backup_index(self.scope)]
        self.assertEqual(kinds, ["auto"])

    def test_a_bytes_breach_never_deletes_the_last_autosave(self):
        row = publish(self.library, self.scope, AUTO)
        self.library.set_autosave_policy(retention_bytes=1)
        self.assertEqual(prune_autosaves(self.library, self.scope), [])
        self.assertTrue(Path(row["path"]).is_file())
        self.assertEqual(len(self.library.backup_index(self.scope)), 1)

    def test_a_corrupt_autosave_is_skipped_and_kept(self):
        self.library.set_autosave_policy(retention_count=1)
        rows = [publish(self.library, self.scope, AUTO) for _ in range(2)]
        Path(rows[1]["path"]).write_bytes(b"corrupt")
        self.assertEqual(prune_autosaves(self.library, self.scope), [])
        kinds = [r["kind"] for r in self.library.backup_index(self.scope)]
        self.assertEqual(kinds, ["auto", "auto"])
        self.assertTrue(Path(rows[0]["path"]).is_file())

    def test_autosave_all_isolates_a_failing_mind(self):
        beta_id = self._add_beta()
        Path(self.library.store_path(beta_id)).unlink()
        results = self.library.autosave_all()
        failures = [item for item in results if item.get("error")]
        self.assertEqual([item["mind"] for item in failures], [beta_id])
        good = [item for item in results if not item.get("error")]
        self.assertEqual([item["mind"] for item in good], [self.scope])
        self.assertTrue(Path(good[0]["path"]).is_file())
        kinds = [r["kind"] for r in self.library.backup_index(self.scope)]
        self.assertEqual(kinds, ["auto"])
        self.assertEqual(self.library.backup_index(beta_id), [])


if __name__ == "__main__":
    unittest.main()