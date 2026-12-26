"""The shared Hermes tool store: keying, validation, promotion, reclaim."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock
import contextlib
import fcntl
import io
import os
import unittest

import hermes_store
from hermes_store import (
    CURRENT_LINK, PROFILE_PARENT, RUNTIME_DIR_ENV, SANDBOX_TARGET, HERMES_HOME_DIR,
    aliases, bindings, current_generation, generation_dir, generation_key, hermes_checkout,
    profile_stores, promote, reclaim, report, store_parent, validate, verify,
)
from tests.support import hardlinks_available, symlinks_available

REAL_HERMES = Path("/home/aomukai/mercury-legacy")
REAL_CHECKER = REAL_HERMES / hermes_store.PIN_CHECKER


def _snapshot(root):
    out = {}
    for dirpath, dirnames, filenames in os.walk(root):
        for name in list(dirnames) + list(filenames):
            path = Path(dirpath) / name
            key = str(path.relative_to(root))
            try:
                stat = path.lstat()
            except OSError:
                out[key] = None
                continue
            content = None
            if path.is_file() and not path.is_symlink():
                content = path.read_bytes()
            out[key] = (stat.st_ino, stat.st_mtime_ns, stat.st_size, content)
    return out


class HermesStoreTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        # Resolved: a symlinked TMPDIR (/tmp, macOS) would otherwise make every
        # derived path fail the canonical-path checks the runtime applies.
        self.root = Path(directory.name).resolve()
        self.data_root = self.root / "data"
        self.data_root.mkdir()

    def write(self, path, data=b"data"):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(data, str):
            data = data.encode("utf-8")
        path.write_bytes(data)
        return path

    def checkout(self, exit_code):
        """A fake Hermes checkout whose pin checker exits with ``exit_code``."""
        root = self.root / f"checkout-{exit_code}"
        self.write(root / "pm" / "lock.json", '{"packages": {}}')
        self.write(root / "scripts" / "tool_store_pins.py",
                   f"import sys\nsys.exit({exit_code})\n")
        return root

    def publish(self, exit_code=0, data_root=None):
        """Write a generation for a checkout and point ``current`` at it."""
        data_root = data_root or self.data_root
        root = self.checkout(exit_code)
        generation = generation_dir(data_root, root)
        self.write(generation / "facts.json", "{}")
        parent = store_parent(data_root)
        parent.mkdir(parents=True, exist_ok=True)
        link = parent / CURRENT_LINK
        link.unlink(missing_ok=True)
        link.symlink_to(generation)
        return root, generation

    def profile(self, runtime="omp", conversation="chat", hermes=True):
        profile = self.data_root / PROFILE_PARENT / runtime / conversation
        if hermes:
            (profile / HERMES_HOME_DIR).mkdir(parents=True, exist_ok=True)
        else:
            profile.mkdir(parents=True, exist_ok=True)
        return profile

    def test_bindings_none_absent_dangling_or_invalid(self):
        root = self.checkout(0)
        self.assertIsNone(bindings(self.data_root, root))

        parent = store_parent(self.data_root)
        parent.mkdir(parents=True, exist_ok=True)
        link = parent / CURRENT_LINK

        # A dangling current link is not a generation.
        link.symlink_to(parent / "generations" / "missing")
        self.assertIsNone(current_generation(self.data_root))
        self.assertIsNone(bindings(self.data_root, root))

        # A current link at something that is not a directory is not a generation.
        link.unlink()
        self.write(link, b"not a generation")
        self.assertIsNone(current_generation(self.data_root))
        self.assertIsNone(bindings(self.data_root, root))

    def test_bindings_none_when_validate_fails(self):
        failing = self.checkout(1)
        generation = generation_dir(self.data_root, failing)
        self.write(generation / "facts.json", "{}")
        parent = store_parent(self.data_root)
        parent.mkdir(parents=True, exist_ok=True)
        link = parent / CURRENT_LINK
        link.symlink_to(generation)
        self.assertTrue(current_generation(self.data_root))
        self.assertIsNone(bindings(self.data_root, failing))

    def test_bindings_returns_generation_and_environment(self):
        root, generation = self.publish(0)
        self.assertTrue(validate(generation, root))
        result = bindings(self.data_root, root)
        self.assertIsNotNone(result)
        mounts, environment = result
        self.assertEqual(mounts, [(generation.resolve(), SANDBOX_TARGET)])
        self.assertEqual(environment, {RUNTIME_DIR_ENV: SANDBOX_TARGET})

    def test_generation_key_stable_and_lock_sensitive(self):
        root = self.checkout(0)
        first = generation_key(root)
        self.assertEqual(first, generation_key(root))
        self.write(root / "pm" / "lock.json", '{"packages": {"x": {}}}')
        self.assertNotEqual(first, generation_key(root))
        with self.assertRaises(ValueError):
            generation_key(self.root / "no-such-checkout")

    def test_hermes_checkout_resolves_the_launcher(self):
        root = self.checkout(0)
        launcher = self.write(root / "hermes", "#!/bin/sh\n")
        self.assertEqual(hermes_checkout({"command": str(launcher)}), root)
        self.assertIsNone(hermes_checkout({"command": "/usr/bin/omp"}))
        self.assertIsNone(hermes_checkout({}))

    def _store(self, name="source", payload=b"store-payload"):
        store = self.root / name
        self.write(store / "facts.json", "{}")
        self.write(store / "bin" / "tool", payload)
        return store

    def test_promote_plan_is_pure_and_apply_publishes(self):
        root = self.checkout(0)
        store = self._store()
        before = _snapshot(self.root)

        plan = promote(self.data_root, root, source=store, apply=False)
        self.assertTrue(plan["ok"])
        self.assertFalse(plan["applied"])
        self.assertFalse(plan["validated"])
        self.assertGreater(plan["bytes"], 0)
        self.assertFalse(store_parent(self.data_root).exists())
        self.assertEqual(_snapshot(self.root), before)

        applied = promote(self.data_root, root, source=store, apply=True)
        self.assertTrue(applied["ok"], applied["error"])
        self.assertTrue(applied["applied"])
        self.assertTrue(applied["validated"])
        generation = Path(applied["generation"])
        self.assertTrue(generation.is_dir())
        self.assertEqual(current_generation(self.data_root), generation.resolve())
        self.assertTrue(validate(generation, root))
        self.assertEqual((generation / "bin" / "tool").read_bytes(), b"store-payload")

    def test_promote_publishes_an_independent_copy(self):
        root = self.checkout(0)
        store = self._store()
        applied = promote(self.data_root, root, source=store, apply=True)
        self.assertTrue(applied["ok"], applied["error"])
        source = store / "bin" / "tool"
        published = Path(applied["generation"]) / "bin" / "tool"
        self.assertNotEqual(published.stat().st_ino, source.stat().st_ino)

        # A writable profile file must not reach the bytes a sandbox executes:
        # rewriting the source leaves the published generation intact.
        source.write_bytes(b"mutated-after-publish")
        self.assertEqual(published.read_bytes(), b"store-payload")
        self.assertEqual(_snapshot(store)["bin/tool"][3], b"mutated-after-publish")

    def test_verify_is_clean_for_a_published_copy(self):
        root = self.checkout(0)
        store = self._store()
        self.profile("omp", "chat")
        applied = promote(self.data_root, root, source=store, apply=True)
        self.assertTrue(applied["ok"], applied["error"])

        self.assertEqual(aliases(self.data_root), [])
        result = verify(self.data_root)
        self.assertTrue(result["ok"], result["error"])
        self.assertEqual(result["generation"], str(Path(applied["generation"]).resolve()))
        self.assertEqual(result["aliases"], [])

    @unittest.skipUnless(hardlinks_available(), "creating hard links is not permitted")
    def test_verify_flags_a_hard_linked_writable_path(self):
        _root, generation = self.publish(0)
        payload = self.write(generation / "bin" / "tool", b"payload")
        profile = self.profile("omp", "chat")
        cache = profile / HERMES_HOME_DIR / "cache" / "uv" / "blob"
        cache.parent.mkdir(parents=True, exist_ok=True)
        os.link(payload, cache)

        found = aliases(self.data_root)
        self.assertIn(str(cache), found)
        result = verify(self.data_root)
        self.assertFalse(result["ok"])
        self.assertEqual(result["generation"], str(generation.resolve()))
        self.assertIn(str(cache), result["aliases"])

        cache.unlink()
        clean = verify(self.data_root)
        self.assertTrue(clean["ok"], clean["error"])
        self.assertEqual(clean["aliases"], [])

    def test_promote_failure_leaves_nothing(self):
        root = self.checkout(1)
        store = self._store()
        result = promote(self.data_root, root, source=store, apply=True)
        self.assertFalse(result["ok"])
        self.assertIsNotNone(result["error"])
        self.assertFalse(generation_dir(self.data_root, root).exists())
        self.assertFalse((store_parent(self.data_root) / CURRENT_LINK).exists())

    def _reclaim_profile(self, runtime="omp", conversation="chat"):
        profile = self.profile(runtime, conversation)
        home = profile / HERMES_HOME_DIR
        self.write(home / "tools" / "bin" / "tool", b"x" * 100)
        self.write(home / "cache" / "blob", b"y" * 50)
        self.write(home / "installs" / "key" / "f", b"i" * 20)
        self.write(home / "sessions" / "turn.jsonl", "{}")
        self.write(home / "state.db", "db")
        self.write(home / "memories" / "m.md", "m")
        self.write(home / "skills" / "s.md", "s")
        self.write(home / "SOUL.md", "soul")
        self.write(self.data_root / "ide-tmp" / "scratch", "scratch")
        return profile

    def test_reclaim_plan_lists_only_tools_and_spares_the_rest(self):
        root, _ = self.publish(0)
        profile = self._reclaim_profile()
        home = profile / HERMES_HOME_DIR

        result = reclaim(self.data_root, root, apply=False)
        self.assertTrue(result["ok"], result["error"])
        self.assertFalse(result["applied"])
        self.assertEqual([entry["tools"] for entry in result["removable"]],
                         [str(home / "tools")])
        self.assertEqual(result["bytes"], 100)
        self.assertEqual(result["removable"][0]["reclaimable"], result["reclaimable_bytes"])
        self.assertGreater(result["reclaimable_bytes"], 0)
        for kept in ("cache", "installs", "sessions", "state.db", "memories", "skills", "SOUL.md"):
            self.assertTrue((home / kept).exists(), kept)
        self.assertTrue((self.data_root / "ide-tmp" / "scratch").exists())

    @unittest.skipUnless(symlinks_available(), "creating symlinks is not permitted")
    def test_reclaim_reports_symlinks_and_files_without_following(self):
        root, _ = self.publish(0)
        target = self.write(self.root / "outside" / "payload", b"z" * 30)
        weird = self.profile("omp", "weird")
        link = weird / HERMES_HOME_DIR / "tools"
        link.symlink_to(target.parent)
        odd = self.profile("omp", "odd")
        self.write(odd / HERMES_HOME_DIR / "tools", b"f" * 7)

        result = reclaim(self.data_root, root, apply=False)
        reported = {Path(entry["tools"]) for entry in result["removable"]}
        self.assertIn(link, reported)
        self.assertIn(odd / HERMES_HOME_DIR / "tools", reported)
        self.assertTrue(link.is_symlink())
        self.assertTrue(target.exists())

    def test_reclaim_apply_removes_tools_and_is_idempotent(self):
        root, _ = self.publish(0)
        first = self._reclaim_profile("omp", "one")
        second = self._reclaim_profile("other", "two")

        result = reclaim(self.data_root, root, apply=True)
        self.assertTrue(result["ok"], result["error"])
        self.assertTrue(result["applied"])
        self.assertEqual(set(result["removed"]),
                         {str(first / HERMES_HOME_DIR / "tools"),
                          str(second / HERMES_HOME_DIR / "tools")})
        self.assertEqual(result["bytes"], 200)
        self.assertGreater(result["reclaimable_bytes"], 0)
        self.assertFalse((first / HERMES_HOME_DIR / "tools").exists())
        self.assertFalse((second / HERMES_HOME_DIR / "tools").exists())
        self.assertTrue((first / HERMES_HOME_DIR / "cache").exists())
        self.assertTrue(current_generation(self.data_root))

        again = reclaim(self.data_root, root, apply=True)
        self.assertTrue(again["ok"], again["error"])
        self.assertEqual(again["removable"], [])
        self.assertEqual(again["bytes"], 0)

    @unittest.skipUnless(hardlinks_available(), "creating hard links is not permitted")
    def test_reclaim_frees_only_blocks_without_a_surviving_link(self):
        root, _ = self.publish(0)
        home = self.profile("omp", "chat") / HERMES_HOME_DIR
        tool = self.write(home / "tools" / "bin" / "tool", b"x" * 4096)
        shared = home / "installs" / "key" / "tool"
        shared.parent.mkdir(parents=True, exist_ok=True)
        os.link(tool, shared)  # the installs venv shares the tools inode

        held = reclaim(self.data_root, root, apply=False)
        entry = held["removable"][0]
        self.assertEqual(entry["bytes"], 4096)
        self.assertEqual(entry["reclaimable"], 0)
        self.assertEqual(held["reclaimable_bytes"], 0)

        shared.unlink()
        freed = reclaim(self.data_root, root, apply=False)
        self.assertEqual(freed["removable"][0]["reclaimable"], 4096)
        self.assertEqual(freed["reclaimable_bytes"], 4096)

    def test_reclaim_refuses_while_host_lock_is_held(self):
        root, _ = self.publish(0)
        self._reclaim_profile()
        lock = self.data_root / "personal-host.lock"
        fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

        result = reclaim(self.data_root, root, apply=True)
        self.assertFalse(result["ok"])
        self.assertFalse(result["applied"])
        self.assertIsNotNone(result["error"])

    def test_reclaim_refuses_without_a_store_validated_for_the_checkout(self):
        other, _ = self.publish(0)  # current belongs to another checkout, not `failing`
        failing = self.checkout(1)
        home = self._reclaim_profile() / HERMES_HOME_DIR
        self.assertTrue(other.exists())

        result = reclaim(self.data_root, failing, apply=True)
        self.assertFalse(result["ok"])
        self.assertFalse(result["applied"])
        self.assertIn("validated", result["error"])
        self.assertTrue((home / "tools" / "bin" / "tool").exists())

    def test_promote_without_a_checkout_root_fails_without_touching_disk(self):
        store = self._store()
        before = _snapshot(self.root)
        result = promote(self.data_root, None, source=store, apply=True)
        self.assertFalse(result["ok"])
        self.assertIsNotNone(result["error"])
        self.assertEqual(_snapshot(self.root), before)

    def test_cli_requires_a_checkout_root_for_promote_and_reclaim(self):
        with mock.patch.dict(os.environ, {}, clear=False), \
                contextlib.redirect_stderr(io.StringIO()), \
                contextlib.redirect_stdout(io.StringIO()):
            os.environ.pop("CONTROL_ROOM_HERMES_ROOT", None)
            for command in ("promote", "reclaim"):
                with self.assertRaises(SystemExit) as caught:
                    hermes_store.main([command, "--data-root", str(self.data_root)])
                self.assertEqual(caught.exception.code, 2)
            # `report` stays usable without a checkout root.
            self.assertEqual(hermes_store.main(["report", "--data-root", str(self.data_root)]), 0)

    def test_profile_stores_and_report_sum_bytes(self):
        one = self.profile("omp", "one")
        self.write(one / HERMES_HOME_DIR / "tools" / "bin", b"a" * 40)
        self.write(one / HERMES_HOME_DIR / "cache" / "c", b"b" * 10)
        two = self.profile("omp", "two")
        self.write(two / HERMES_HOME_DIR / "sessions" / "s", "{}")
        three = self.profile("other", "three")
        self.write(three / HERMES_HOME_DIR / "tools" / "bin", b"c" * 25)

        stores = profile_stores(self.data_root)
        self.assertEqual(len(stores), 3)
        self.assertEqual({entry["runtime"] for entry in stores}, {"omp", "other"})
        by_name = {entry["conversation"]: entry for entry in stores}
        self.assertIsNone(by_name["two"]["tools"])
        self.assertEqual(by_name["one"]["bytes"], 50)

        self.publish(0)
        snapshot = report(self.data_root, self.checkout(0))
        self.assertEqual(snapshot["profile_bytes"], sum(entry["bytes"] for entry in snapshot["profiles"]))
        self.assertEqual(snapshot["profile_bytes"], 40 + 10 + 0 + 25)
        self.assertEqual(snapshot["reclaimable_bytes"],
                         sum(entry["reclaimable"] for entry in snapshot["profiles"]))
        self.assertGreater(snapshot["reclaimable_bytes"], 0)
        self.assertTrue(snapshot["shared"])
        self.assertEqual(len(snapshot["generations"]), 1)
        self.assertGreater(snapshot["generations_bytes"], 0)

    def test_report_without_checkout_is_cheap_and_shapely(self):
        self.profile()
        snapshot = report(self.data_root)
        self.assertIsNone(snapshot["current"])
        self.assertIsNone(snapshot["generation_key"])
        self.assertFalse(snapshot["shared"])
        self.assertEqual(snapshot["generations"], [])
        self.assertEqual(len(snapshot["profiles"]), 1)

    @unittest.skipUnless(REAL_CHECKER.is_file(), "the real Hermes checkout is unavailable")
    def test_validate_against_the_real_checkout(self):
        self.assertEqual(generation_key(REAL_HERMES), generation_key(REAL_HERMES))
        empty = self.root / "empty-store"
        empty.mkdir()
        self.assertFalse(validate(empty, REAL_HERMES))


if __name__ == "__main__":
    unittest.main()
