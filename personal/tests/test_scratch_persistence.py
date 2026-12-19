"""Conversation-scoped IDE scratch outlives runtime cleanup and continuation.

The sandbox maps a workspace conversation's /tmp onto <profile>/ide-tmp
(agent_sandbox.sandbox_command). Per-turn profile cleanup runs between
_finish_capture and _schedule_continuation (acp_runtime._run), and startup
sweeps every profile store, so cleanup must treat ide-tmp as durable while it
keeps dropping genuinely disposable caches. Automatic rollovers, manual
checkpoint resumes and pending decisions all continue the same conversation
under a new thread id, and a host restart only re-sweeps resumable stores:
every one of those paths must still see the scratch. Isolation comes from the
per-conversation profile directory itself, never from deleting its contents.

Run with PYTHONPATH=personal python3 -B -m unittest discover -s personal/tests.
"""

from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from acp_runtime import ACPRuntime
from cleanup import sweep_profiles
from native_runtime import _Session


def turn(conversation, thread_id):
    return _Session(id=f"s-{thread_id}", mycelium="m", workspace="w", path="/w",
                    conversation=conversation, thread_id=thread_id,
                    status="running", started_turn=True)


class ScratchPersistenceTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.runtime = ACPRuntime(self.root, conversations=None,
                                  config={"id": "omp-test", "name": "OMP"})

    def profile(self, conversation):
        return self.runtime._profile_path(turn(conversation, "t0"))

    def seed(self, conversation, name="scratch.log"):
        scratch = self.profile(conversation) / "ide-tmp"
        scratch.mkdir(parents=True, exist_ok=True)
        (scratch / name).write_text("venv ready")
        for disposable in (".cache/gpu/index", ".dotnet/shared/tool", ".omp/logs/omp.log"):
            path = self.profile(conversation) / disposable
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("disposable")

    def assert_scratch(self, conversation, name="scratch.log"):
        self.assertEqual((self.profile(conversation) / "ide-tmp" / name).read_text(),
                         "venv ready")

    def test_turn_cleanup_keeps_scratch_and_still_drops_caches(self):
        """The _run finally step between _finish_capture and continuation."""
        self.seed("chat1")
        self.runtime._clean_profile(turn("chat1", "t1"))
        self.assert_scratch("chat1")
        profile = self.profile("chat1")
        for disposable in (".cache", ".dotnet", ".omp/logs"):
            self.assertFalse((profile / disposable).exists(), disposable)

    def test_continuation_turns_keep_the_same_conversation_scratch(self):
        """Automatic rollover, checkpoint resume and a pending decision all
        continue one conversation under a new thread id."""
        self.seed("chat1")
        first = turn("chat1", "t1")
        self.runtime._clean_profile(first)
        for successor in (turn("chat1", "t2"), turn("chat1", "t3")):
            self.assertEqual(self.runtime._profile_path(successor),
                             self.runtime._profile_path(first))
            self.runtime._clean_profile(successor)
            self.assert_scratch("chat1")

    def test_an_armed_continuation_starts_and_keeps_the_scratch(self):
        """Drive the real continuation arm/wait path after cleanup."""
        self.seed("chat1")
        first = turn("chat1", "t1")
        self.runtime._clean_profile(first)
        first.status = "completed"
        first.continuation = "waiting"
        with patch.object(self.runtime, "_sealed_checkpoint", return_value=True), \
                patch.object(self.runtime, "_start_continuation") as start:
            self.runtime._schedule_continuation(first)
            deadline = time.monotonic() + 5
            while not start.called and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(start.called)
        self.assert_scratch("chat1")

    def test_conversations_stay_isolated(self):
        self.seed("chat1", "mine.log")
        self.seed("chat2", "theirs.log")
        self.runtime._clean_profile(turn("chat1", "t1"))
        self.assertEqual((self.profile("chat1") / "ide-tmp" / "mine.log").read_text(),
                         "venv ready")
        self.assertFalse((self.profile("chat1") / "ide-tmp" / "theirs.log").exists())
        self.assertEqual((self.profile("chat2") / "ide-tmp" / "theirs.log").read_text(),
                         "venv ready")

    def test_host_restart_sweep_keeps_resumable_scratch(self):
        """AgentRuntimes.__init__ sweeps every profile store at startup."""
        self.seed("chat1")
        sweep_profiles(self.root)
        self.assert_scratch("chat1")
        self.assertFalse((self.profile("chat1") / ".cache").exists())


if __name__ == "__main__":
    unittest.main()