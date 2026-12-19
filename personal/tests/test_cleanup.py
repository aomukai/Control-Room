"""Profile cleanup: drop disposable caches/logs, keep resumable sessions."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from cleanup import clean_profile, sweep_profiles
from tests.support import symlinks_available


class CleanupTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def make(self, relative, directory=False):
        path = self.root / relative
        if directory:
            path.mkdir(parents=True, exist_ok=True)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("data")
        return path

    def test_acp_profile_drops_cache_and_logs_but_keeps_sessions_skills_and_scratch(self):
        profile = self.root / "acp-profiles" / "omp" / "chat1"
        volatile = [
            self.make("acp-profiles/omp/chat1/.omp/natives/19.4.4/pi.node"),
            self.make("acp-profiles/omp/chat1/.omp/logs/omp.log"),
            self.make("acp-profiles/omp/chat1/.omp/agent/cache/touch.json"),
            self.make("acp-profiles/omp/chat1/.omp/agent/models.db"),
            self.make("acp-profiles/omp/chat1/.cache/mesa/index"),
        ]
        keep = [
            self.make("acp-profiles/omp/chat1/.omp/agent/sessions/--w--/s.jsonl"),
            self.make("acp-profiles/omp/chat1/.omp/agent/skills/mind-memory/SKILL.md"),
            # Conversation-scoped IDE scratch (/tmp symlink target): persists.
            self.make("acp-profiles/omp/chat1/ide-tmp/package.json"),
        ]
        clean_profile(profile, kind="acp")
        for path in volatile:
            self.assertFalse(path.exists(), path)
        for path in keep:
            self.assertTrue(path.exists(), path)
        clean_profile(profile, kind="acp")  # idempotent
        for path in keep:
            self.assertTrue(path.exists(), path)

    def test_session_pruning_keeps_only_the_active_session(self):
        self.make("acp-profiles/omp/chat/.omp/agent/sessions/--workspace--/old_abc111.jsonl")
        self.make("acp-profiles/omp/chat/.omp/agent/sessions/--workspace--/old_abc111/Alpha.jsonl")
        keep = self.make("acp-profiles/omp/chat/.omp/agent/sessions/--workspace--/current_def222.jsonl")
        keep_dir = self.make("acp-profiles/omp/chat/.omp/agent/sessions/--workspace--/current_def222/Beta.jsonl")
        clean_profile(self.root / "acp-profiles/omp/chat", kind="acp", keep_session="def222")
        self.assertFalse((self.root / "acp-profiles/omp/chat/.omp/agent/sessions/--workspace--/old_abc111.jsonl").exists())
        self.assertFalse((self.root / "acp-profiles/omp/chat/.omp/agent/sessions/--workspace--/old_abc111").exists())
        self.assertTrue(keep.exists())
        self.assertTrue(keep_dir.exists())

        self.make("omp-sdk-profiles/omp/chat/workbench-sessions/recall/old_ggg.jsonl")
        keep2 = self.make("omp-sdk-profiles/omp/chat/workbench-sessions/recall/new_hhh.jsonl")
        clean_profile(self.root / "omp-sdk-profiles/omp/chat", kind="workbench", keep_session="hhh")
        self.assertFalse((self.root / "omp-sdk-profiles/omp/chat/workbench-sessions/recall/old_ggg.jsonl").exists())
        self.assertTrue(keep2.exists())

    def test_workbench_and_native_profiles_keep_their_journals(self):
        self.make("omp-sdk-profiles/omp/chat/.bun/install/cache/blob")
        self.make("omp-sdk-profiles/omp/chat/ide-tmp/state")
        self.make("omp-sdk-profiles/omp/chat/.omp/logs/omp.log")
        self.make("omp-sdk-profiles/omp/chat/workbench-sessions/recall/s.jsonl")
        self.make("native-profiles/chat/.codex/cache/tool.json")
        self.make("native-profiles/chat/.codex/logs_2.sqlite-wal")
        self.make("native-profiles/chat/.codex/models_cache.json")
        self.make("native-profiles/chat/.codex/sessions/rollout.jsonl")
        sweep_profiles(self.root)
        self.assertFalse((self.root / "omp-sdk-profiles/omp/chat/.bun").exists())
        self.assertFalse((self.root / "omp-sdk-profiles/omp/chat/.omp/logs").exists())
        self.assertTrue((self.root / "omp-sdk-profiles/omp/chat/workbench-sessions/recall/s.jsonl").exists())
        self.assertTrue((self.root / "omp-sdk-profiles/omp/chat/ide-tmp/state").exists())
        self.assertFalse((self.root / "native-profiles/chat/.codex/cache").exists())
        self.assertFalse((self.root / "native-profiles/chat/.codex/logs_2.sqlite-wal").exists())
        self.assertFalse((self.root / "native-profiles/chat/.codex/models_cache.json").exists())
        self.assertTrue((self.root / "native-profiles/chat/.codex/sessions/rollout.jsonl").exists())

    def test_acp_profile_keeps_opencode_session_database(self):
        profile = self.root / "acp-profiles" / "opencode" / "chat1"
        db = self.make("acp-profiles/opencode/chat1/.local/share/opencode/opencode.db")
        wal = self.make("acp-profiles/opencode/chat1/.local/share/opencode/opencode.db-wal")
        log = self.make("acp-profiles/opencode/chat1/.local/share/opencode/log/opencode.log")
        other = self.make("acp-profiles/opencode/chat1/.local/share/other/cache.bin")
        state = self.make("acp-profiles/opencode/chat1/.local/state/tool/state.json")
        clean_profile(profile, kind="acp")
        self.assertTrue(db.exists())
        self.assertTrue(wal.exists())
        self.assertFalse(log.exists())
        self.assertFalse(other.exists())
        self.assertFalse(state.exists())

    @unittest.skipUnless(symlinks_available(), "creating symlinks is not permitted")
    def test_sweep_ignores_unrelated_files_and_symlinks(self):
        unrelated = self.make("acp-profiles/README.txt")
        target = self.make("outside/keep.txt")
        link = self.root / "acp-profiles/omp/chat/link"
        link.parent.mkdir(parents=True)
        link.symlink_to(target)
        sweep_profiles(self.root)
        self.assertTrue(unrelated.exists())
        self.assertTrue(target.exists())
        self.assertTrue(link.is_symlink())


if __name__ == "__main__":
    unittest.main()
