"""Adoption of an existing Mycelium root into a fresh installation's catalog.

Acceptance — an independent Mycelium directory's minds become this
installation's without rewriting a store byte or minting an identity, and the
refusals name the state that blocks adoption.
"""
from contextlib import closing
import json
import os
from pathlib import Path
import tempfile
import unittest

from memories import InputError, Library, file_digest
import storage_authority as authority
from storage_adopt import adopt, preview

SOURCE = Path(os.environ.get("CONTROL_ROOM_MYCELIUM_SOURCE", Path.home() / "Ninereeds/Mycelium"))


@unittest.skipUnless((SOURCE / "mycelium" / "store.py").is_file(), "requires Mycelium")
class StorageAdoptTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)

    def _source_root(self):
        other = Library(self.base / "other", SOURCE, mycelium_root=self.base / "other-minds")
        mind = other.start_personal_ai("Earlier")
        other.capture(mind["id"], "the first remembered fact", operation_id="adopt-op-1")
        return other, mind

    def test_preview_and_adopt_an_existing_root(self):
        other, mind = self._source_root()
        root = other.mycelium_root
        store = other.store_path(mind["id"])
        before = file_digest(store)

        lib = Library(self.base / "data", SOURCE)
        report = preview(lib, root)
        self.assertFalse(report["conflict"])
        self.assertEqual([c["id"] for c in report["candidates"]], [mind["id"]])
        candidate = report["candidates"][0]
        self.assertEqual(candidate["identity"], mind["identity"])
        self.assertEqual(candidate["name"], "Earlier")
        self.assertTrue(candidate["valid"])
        self.assertFalse(candidate["registered"])

        result = adopt(lib, root, confirm=True)
        self.assertTrue(result["changed"])
        self.assertEqual(result["myceliumRoot"], str(root))
        self.assertEqual(result["adopted"],
                         [{"id": mind["id"], "slug": store.parent.name, "name": "Earlier"}])
        self.assertEqual(lib.mycelium_root, root)
        self.assertEqual(lib.layout(mind["id"]), "manifest")
        self.assertEqual(lib.store_path(mind["id"]), store)
        self.assertTrue(lib.store_path(mind["id"]).is_relative_to(root))
        self.assertEqual(file_digest(store), before)
        self.assertIn(mind["id"], lib.registered_ids())

        # The adopted mind survives a reopen and reads its original memory.
        reopened = Library(lib.root, SOURCE)
        self.assertEqual(reopened.mycelium_root, root)
        active = reopened.start_personal_ai("Earlier", source_id=mind["id"])
        self.assertEqual(active["id"], mind["id"])
        texts = [entry["text"] for entry in reopened.memories(mind["id"])]
        self.assertIn("the first remembered fact", texts)

    def test_adoption_gates(self):
        other, mind = self._source_root()
        root = other.mycelium_root

        lib = Library(self.base / "data", SOURCE)
        with self.assertRaises(InputError):
            adopt(lib, root)

        configured = Library(self.base / "configured", SOURCE,
                             mycelium_root=self.base / "configured-minds")
        with self.assertRaises(InputError):
            adopt(configured, root, confirm=True)

        registered = Library(self.base / "registered", SOURCE)
        with closing(registered._catalog_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("INSERT INTO mycelia (id, name, normalized_name, layout, slug) VALUES (?,?,?,?,?)",
                       (mind["id"], "Earlier", "earlier", "legacy", None))
        with self.assertRaises(InputError):
            adopt(registered, root, confirm=True)

        empty = self.base / "empty"
        empty.mkdir(mode=0o700)
        self.assertEqual(preview(lib, empty)["candidates"], [])

    def test_foreign_claim_is_reported_and_overwritten(self):
        other, _mind = self._source_root()
        root = other.mycelium_root
        claim = root / ".control-room-owner"
        claim.write_text(json.dumps(["f" * 32, list(authority.identity(root))]), encoding="utf-8")

        lib = Library(self.base / "data", SOURCE)
        self.assertEqual(preview(lib, root)["owner"], "foreign")

        adopt(lib, root, confirm=True)
        self.assertEqual(claim.read_text(encoding="utf-8"),
                         json.dumps([lib._token, authority.identity(root)]))


if __name__ == "__main__":
    unittest.main()
