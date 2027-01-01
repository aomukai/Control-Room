"""Real cross-service backup isolation: two disposable Mycelium stores end to end.

Library A (Alpha + Beta) is driven through the real Control Room host, the
Mercury admin plane and the CR ``BackupTargets`` manager; Library B (Gamma)
owns the manager and the registry, so every operation must touch exactly one
store, one active binding, one policy and one backup index. Adoption gets the
same treatment with two populated legacy source stores and a fresh library.

Disposable temp roots only, synthetic minds and texts, test secrets only.
Skipped unless the mercury-next source tree is present.

Run with CONTROL_ROOM_MYCELIUM_SOURCE=/home/aomukai/Mycelium PYTHONPATH=personal \
    .venv/bin/python -B -m unittest personal.tests.test_backup_isolation_real -v
"""

import hashlib
import os
import socket
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

from app_registry import AppRegistry, ROLES
import backup_targets
from backup_targets import BackupTargets, TargetUnavailable
from host import Handler as HostHandler
from memories import InputError, Library

SOURCE = Path(os.environ.get("CONTROL_ROOM_MYCELIUM_SOURCE", "/home/aomukai/Mycelium"))
MERCURY_NEXT_SRC = os.environ.get("MERCURY_NEXT_SRC", "/home/aomukai/mercury-next/src")
ADMIN_SECRET = "isolation-admin-secret"
NOTIFY_SECRET = "isolation-notify-secret"


class QuietHostHandler(HostHandler):
    def log_message(self, fmt, *args):
        pass


def _texts(library, scope):
    """Read a mind's texts, restoring the previously active mind afterwards.

    ``Library.memories`` only serves the active mind, so a read of a non-active
    mind borrows the active binding and returns it exactly as found.
    """
    previous = library.personal_ai()
    if previous is not None and previous["id"] != scope:
        library.switch_mind(scope)
        try:
            return [entry["text"] for entry in library.memories(scope)]
        finally:
            library.switch_mind(previous["id"])
    return [entry["text"] for entry in library.memories(scope)]


def _free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@unittest.skipUnless((SOURCE / "mycelium" / "store.py").is_file(),
                     "Set CONTROL_ROOM_MYCELIUM_SOURCE to the current Mycelium checkout")
@unittest.skipUnless(Path(MERCURY_NEXT_SRC).is_dir(),
                     f"mercury-next source missing: {MERCURY_NEXT_SRC}")
class CrossServiceIsolationTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.a_root = root / "a-data"
        self.a_myc = root / "a-mycelium"
        self.b_root = root / "b-data"
        self.b_myc = root / "b-mycelium"

        saved = {key: os.environ.get(key) for key in
                 ("CONTROL_ROOM_MERCURY_ADMIN_SECRET", "CONTROL_ROOM_MERCURY_NOTIFY_SECRET",
                  "MERCURY_PERSONAL_ROOT", "MERCURY_CONFIG")}

        def restore_env():
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
        self.addCleanup(restore_env)
        os.environ["CONTROL_ROOM_MERCURY_ADMIN_SECRET"] = ADMIN_SECRET
        os.environ["CONTROL_ROOM_MERCURY_NOTIFY_SECRET"] = NOTIFY_SECRET
        os.environ["MERCURY_PERSONAL_ROOT"] = str(self.a_root)
        os.environ["MERCURY_CONFIG"] = str(root / "absent.json")
        if MERCURY_NEXT_SRC not in sys.path:
            sys.path.insert(0, MERCURY_NEXT_SRC)
        from mercury import proxy
        self.proxy_module = proxy

        # Library A: Alpha started and captured, Beta added, captured, then
        # the active binding returned to Alpha.
        self.lib_a = Library(self.a_root, SOURCE, mycelium_root=self.a_myc)
        self.alpha = self.lib_a.start_personal_ai("Alpha")["id"]
        self.lib_a.capture(self.alpha, "alpha fact one", operation_id="iso-alpha-1")
        self.beta = self.lib_a.add_mind("Beta")["id"]
        self.lib_a.switch_mind(self.beta)
        self.lib_a.capture(self.beta, "beta fact one", operation_id="iso-beta-1")
        self.lib_a.switch_mind(self.alpha)

        # Library B: Gamma only; it owns the manager and the registry.
        self.lib_b = Library(self.b_root, SOURCE, mycelium_root=self.b_myc)
        self.gamma = self.lib_b.start_personal_ai("Gamma")["id"]
        self.lib_b.capture(self.gamma, "gamma fact one", operation_id="iso-gamma-1")

        # Real hub on Library A: pairing file in the data root, agents stubbed.
        from pairing import Pairing
        self.hub = ThreadingHTTPServer(("127.0.0.1", 0), QuietHostHandler)
        self.hub.library = self.lib_a
        self.hub.pairing = Pairing.start(self.a_root, self.hub.server_address[1])
        self.hub.expected_host = self.hub.pairing.host
        self.hub.agents = SimpleNamespace(active_sessions=lambda scope: [])
        threading.Thread(target=self.hub.serve_forever, daemon=True).start()
        self.addCleanup(self._stop_server, self.hub)

        self.proxy = self._start_proxy()
        self.addCleanup(self._stop_server, self.proxy)

        self.registry = AppRegistry(self.b_root)
        _record, self.mercury_secret = self.registry.enroll("mercury", list(ROLES))
        self.registry.register("mercury", self.mercury_secret, name="Mercury",
                               kind="assistant", endpoint=self._proxy_endpoint())
        self.targets = BackupTargets(self.lib_b, self.registry)
        self.addCleanup(self.targets.close)
        self.targets.bind("mercury", "mercury")

    # -- helpers -----------------------------------------------------------------

    @staticmethod
    def _stop_server(server):
        server.shutdown()
        server.server_close()

    def _start_proxy(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), self.proxy_module.Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server

    def _proxy_endpoint(self):
        return f"http://127.0.0.1:{self.proxy.server_address[1]}"

    def _restart_proxy(self):
        self._stop_server(self.proxy)
        self.proxy = self._start_proxy()
        self.registry.register("mercury", self.mercury_secret, name="Mercury",
                               kind="assistant", endpoint=self._proxy_endpoint())

    # -- tests -------------------------------------------------------------------

    def test_mercury_policy_backup_preview_restore_leaves_other_mind_and_library_untouched(self):
        status = self.targets.operation("mercury", "status", {})
        self.assertEqual(status["policy"]["intervalHours"], 168)
        self.assertEqual(status["policy"]["retention"], 3)

        result = self.targets.operation("mercury", "policy",
                                        {"intervalHours": 12, "retention": 2})
        self.assertEqual(result["intervalHours"], 12)
        self.assertEqual(result["retention"], 2)
        self.assertEqual(self.lib_a.backup_policy()["intervalHours"], 12)
        self.assertEqual(self.lib_b.backup_policy()["intervalHours"], 168)
        self.assertEqual(self.lib_b.backup_policy()["retention"], 3)

        backup = self.targets.operation("mercury", "backup", {"mind": self.alpha})
        self.assertTrue(Path(backup["path"]).is_file())

        self.lib_a.capture(self.alpha, "alpha fact after backup",
                           operation_id="iso-alpha-after")
        preview = self.targets.operation(
            "mercury", "previewRestore", {"mind": self.alpha, "archive": backup["path"]})
        self.assertEqual(preview["id"], self.alpha)
        restored = self.targets.operation(
            "mercury", "restore",
            {"mind": self.alpha, "archive": backup["path"], "confirm": True})
        self.assertEqual(restored["mind"], self.alpha)

        self.assertIn("alpha fact one", _texts(self.lib_a, self.alpha))
        self.assertNotIn("alpha fact after backup", _texts(self.lib_a, self.alpha))
        self.assertEqual(_texts(self.lib_a, self.beta), ["beta fact one"])
        self.assertEqual(_texts(self.lib_b, self.gamma), ["gamma fact one"])
        self.assertEqual(self.lib_a.personal_ai()["id"], self.alpha)
        self.assertEqual(self.lib_b.personal_ai()["id"], self.gamma)
        kinds = sorted(row["kind"] for row in self.lib_a.backup_index(self.alpha))
        self.assertEqual(kinds, ["manual", "pre-restore"])
        self.assertEqual(self.lib_a.backup_index(self.beta), [])
        self.assertEqual(self.lib_b.backup_index(self.gamma), [])

    def test_mismatched_archive_and_mind_are_rejected_without_side_effects(self):
        alpha_backup = self.targets.operation("mercury", "backup", {"mind": self.alpha})
        beta_backup = self.targets.operation("mercury", "backup", {"mind": self.beta})
        self.lib_a.capture(self.alpha, "alpha fact before mismatched restores",
                           operation_id="iso-alpha-before-mismatch")
        alpha_index_before = self.lib_a.backup_index(self.alpha)

        for name, payload in (
            ("previewRestore", {"mind": self.alpha, "archive": beta_backup["path"]}),
            ("previewRestore", {"mind": self.beta, "archive": alpha_backup["path"]}),
            ("restore", {"mind": self.alpha, "archive": beta_backup["path"], "confirm": True}),
        ):
            with self.assertRaises(TargetUnavailable):
                self.targets.operation("mercury", name, payload)

        self.assertIn("alpha fact before mismatched restores", _texts(self.lib_a, self.alpha))
        self.assertEqual(_texts(self.lib_a, self.beta), ["beta fact one"])
        self.assertEqual(self.lib_a.personal_ai()["id"], self.alpha)
        self.assertEqual(self.lib_a.backup_index(self.alpha), alpha_index_before)

    def test_stale_offline_and_revoked_endpoints_fail_closed_without_fallback(self):
        self.registry.register("mercury", self.mercury_secret, name="Mercury",
                               kind="assistant", endpoint=f"http://127.0.0.1:{_free_port()}")
        with self.assertRaises(TargetUnavailable):
            self.targets.operation("mercury", "status", {})

        self._restart_proxy()
        self._stop_server(self.proxy)
        with self.assertRaises(TargetUnavailable):
            self.targets.operation("mercury", "status", {})
        self._restart_proxy()
        self.targets.operation("mercury", "status", {})  # recovery needs no rebinding

        self.registry.revoke("mercury")
        with self.assertRaises(TargetUnavailable) as caught:
            self.targets.operation("mercury", "status", {})
        self.assertIn("revoked or spent", str(caught.exception))

    def test_reused_admin_and_notify_secret_disables_administration_fail_closed(self):
        self.assertEqual(backup_targets._admin_secret(), ADMIN_SECRET)
        os.environ["CONTROL_ROOM_MERCURY_ADMIN_SECRET"] = "isolation-shared-secret"
        os.environ["CONTROL_ROOM_MERCURY_NOTIFY_SECRET"] = "isolation-shared-secret"
        self.assertEqual(backup_targets._admin_secret(), "")
        with self.assertRaises(TargetUnavailable):
            self.targets.operation("mercury", "status", {})
        os.environ["CONTROL_ROOM_MERCURY_ADMIN_SECRET"] = ADMIN_SECRET
        os.environ["CONTROL_ROOM_MERCURY_NOTIFY_SECRET"] = NOTIFY_SECRET
        self.assertEqual(backup_targets._admin_secret(), ADMIN_SECRET)
        self.targets.operation("mercury", "status", {})

    def test_local_gamma_binding_touches_library_b_only(self):
        _record, gamma_secret = self.registry.enroll("gamma", list(ROLES))
        self.registry.register("gamma", gamma_secret, name="Gamma", kind="assistant")
        self.targets.bind("gamma", "local", scope=self.gamma)

        status = self.targets.operation("gamma", "status", {})
        self.assertEqual(status["policy"]["intervalHours"], 168)
        self.assertEqual(status["archives"], [])
        backup = self.targets.operation("gamma", "backup", {})
        self.assertTrue(Path(backup["path"]).is_file())
        self.assertEqual(len(self.lib_b.backup_index(self.gamma)), 1)
        self.assertEqual(self.lib_a.backup_policy()["intervalHours"], 168)
        self.assertEqual(self.lib_a.backup_index(self.alpha), [])
        self.assertEqual(self.lib_a.backup_index(self.beta), [])
        self.assertEqual(self.lib_a.personal_ai()["id"], self.alpha)
        self.assertEqual(self.lib_b.personal_ai()["id"], self.gamma)


@unittest.skipUnless((SOURCE / "mycelium" / "store.py").is_file(),
                     "Set CONTROL_ROOM_MYCELIUM_SOURCE to the current Mycelium checkout")
class AdoptionIsolationTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.lib1 = Library(root / "source1-data", SOURCE,
                            mycelium_root=root / "source1-mycelium")
        self.alpha = self.lib1.start_personal_ai("SourceAlpha")["id"]
        self.lib1.capture(self.alpha, "source alpha fact", operation_id="adopt-alpha-1")
        self.beta = self.lib1.add_mind("SourceBeta")["id"]
        self.lib1.switch_mind(self.beta)
        self.lib1.capture(self.beta, "source beta fact", operation_id="adopt-beta-1")
        self.lib1.switch_mind(self.alpha)
        self.source1_myc = root / "source1-mycelium"

        self.lib2 = Library(root / "source2-data", SOURCE,
                            mycelium_root=root / "source2-mycelium")
        self.gamma = self.lib2.start_personal_ai("SourceGamma")["id"]
        self.lib2.capture(self.gamma, "source gamma fact", operation_id="adopt-gamma-1")
        self.source2_myc = root / "source2-mycelium"

        self.fresh_root = root / "fresh-data"
        self.fresh = Library(self.fresh_root, SOURCE)

    def test_adopting_one_source_leaves_the_other_source_and_store_bytes_untouched(self):
        alpha_store = self.lib1.store_path(self.alpha)
        digest_before = hashlib.sha256(alpha_store.read_bytes()).hexdigest()

        preview = self.fresh.preview_adoption(self.source1_myc)
        self.assertEqual(preview["root"], str(self.source1_myc))
        self.assertEqual({c["id"] for c in preview["candidates"]}, {self.alpha, self.beta})
        self.assertTrue(all(c["valid"] and not c["registered"] for c in preview["candidates"]))
        # Read lib1 while it still owns source1's claim: adoption transfers
        # the claim to the fresh library, after which lib1 is stale by design.
        self.assertEqual(_texts(self.lib1, self.alpha), ["source alpha fact"])
        self.assertEqual(_texts(self.lib1, self.beta), ["source beta fact"])
        with self.assertRaises(InputError):
            self.fresh.adopt_mycelium_root(self.source1_myc)  # unconfirmed
        with self.assertRaises(InputError):
            self.fresh.adopt_mycelium_root(self.source1_myc, scopes=[self.gamma],
                                           confirm=True)  # not a candidate here
        result = self.fresh.adopt_mycelium_root(self.source1_myc, scopes=[self.alpha],
                                                confirm=True)
        self.assertEqual(result["myceliumRoot"], str(self.source1_myc))
        self.assertEqual(self.fresh.registered_ids(), [self.alpha])
        self.assertIsNone(self.fresh.personal_ai())
        self.assertEqual(self.fresh.mycelium_root, self.source1_myc)

        reopened = Library(self.fresh_root, SOURCE)
        self.assertEqual(reopened.mycelium_root, self.source1_myc)
        self.assertEqual(reopened.registered_ids(), [self.alpha])
        self.assertIsNone(reopened.personal_ai())
        self.assertEqual(reopened.backup_index(self.alpha), [])
        self.assertEqual(hashlib.sha256(reopened.store_path(self.alpha).read_bytes()).hexdigest(),
                         digest_before)

        # Both sources keep their own minds, active bindings and stores.
        # lib1's catalog is untouched by adoption; only its ownership claim moved.
        self.assertEqual(sorted(self.lib1.registered_ids()), sorted([self.alpha, self.beta]))
        self.assertEqual(self.lib1.personal_ai()["id"], self.alpha)
        self.assertEqual(self.lib2.personal_ai()["id"], self.gamma)
        self.assertEqual(_texts(self.lib2, self.gamma), ["source gamma fact"])
        self.assertEqual(self.lib2.backup_index(self.gamma), [])


if __name__ == "__main__":
    unittest.main()
