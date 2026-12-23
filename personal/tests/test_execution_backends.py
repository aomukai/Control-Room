"""Exercise host execution with disposable workspaces, profiles and protocol peers."""

import json
import os
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from acp_runtime import ACPRuntime, OmpWorkbenchRuntime
from agent_sandbox import NativeLaunch
from conversations import decision_id
from host import Handler
from memories import InputError
from memory_models import MemoryModels
from native_runtime import CONTINUATION_QUESTION, Runtime, _AppServer, _Session
from tests.support import own_data_root
from tests.test_pending_decisions import RuntimeBase
from yolo import read_settings, write_settings


class Consent(unittest.TestCase):
    def test_settings_route_requires_paired_operator_and_boolean_consent(self):
        with TemporaryDirectory() as root:
            handler = Handler.__new__(Handler)
            handler.server = SimpleNamespace(expected_host="localhost", library=SimpleNamespace(root=root))
            handler.headers = Message()
            handler.headers["Host"] = "localhost"
            handler.path, handler.command = "/api/agent-settings", "POST"
            handler.configuration = Mock(return_value=False)
            handler.json = Mock()
            handler.authenticated = Mock(return_value=False)
            handler.body = Mock(return_value={"sandbox": False, "nativeAcknowledged": True})
            handler.dispatch()
            self.assertEqual(handler.json.call_args.args[0], 401)
            handler.authenticated.return_value = True
            for body in ({"sandbox": False}, {"sandbox": 0}, {"sandbox": None},
                         {"sandbox": False, "nativeAcknowledged": "true"}):
                handler.body.return_value = body
                with self.assertRaises(InputError):
                    handler.dispatch()
            self.assertTrue(read_settings(root)["sandbox"])
            handler.body.return_value = {"sandbox": False, "nativeAcknowledged": True}
            handler.dispatch()
            self.assertFalse(read_settings(root)["sandbox"])

    def test_legacy_opt_out_needs_new_consent(self):
        with TemporaryDirectory() as root:
            file = Path(root) / "agent-settings.json"
            file.write_text('{"version":1,"sandbox":false,"yolo":true}')
            file.chmod(0o600)
            self.assertTrue(read_settings(root)["sandbox"])
            with self.assertRaises(ValueError):
                write_settings(root, sandbox=False)
            with self.assertRaises(ValueError):
                write_settings(root, sandbox=False, nativeAcknowledged=1)
            write_settings(root, sandbox=False, nativeAcknowledged=True)
            self.assertEqual(read_settings(root), {"sandbox": False, "yolo": True})
            write_settings(root, sandbox=True)
            self.assertTrue(read_settings(root)["yolo"])


@unittest.skipUnless(sys.platform == "linux", "Linux agents")
class Continuity(RuntimeBase):
    def setUp(self):
        super().setUp()
        write_settings(self.tmp.name, sandbox=False, nativeAcknowledged=True, yolo=True)

    def test_only_workspace_ide_turn_can_be_native(self):
        for workspace, path, profile, expected in [
            ("ws", self.workspace_path, "ide", True),
            (None, None, "ide", False),
            (None, None, "conversation", False),
        ]:
            report = self.runtime.start(self.scope, workspace, path, None, "fixture", [], profile=profile)
            turn = self.runtime._sessions[report["sessionId"]]
            self.assertIs(turn.native, expected)
            self.assertEqual(self.runtime.events(self.scope, turn.id, 0)["executionMode"],
                             "native" if expected else "confined")

    def test_rollover_cannot_gain_native_access_or_auto_approval(self):
        before = self.session("b" * 32, native=False, auto_approve=False)
        result = self.runtime.start(self.scope, "ws", self.workspace_path, self.chat, CONTINUATION_QUESTION, [],
                                    resume_from=before.id, rollover=True, own_continuation=True)
        after = self.runtime._sessions[result["sessionId"]]
        self.assertFalse(after.native)
        self.assertFalse(after.auto_approve)
        self.assertEqual(after.predecessor, before.id)


@unittest.skipUnless(sys.platform == "linux", "Linux agents")
class AgenticHost(RuntimeBase):
    """A personal-dashboard host runs the mind's own agentic execution, so its
    granted IDE turns are native even with the install-wide sandbox on. The flag
    is the host's, never the request's, and it survives a rollover, a durable
    continuation snapshot and the answer path that replays it after a restart."""

    def setUp(self):
        super().setUp()
        write_settings(self.tmp.name, sandbox=True)  # the operator's sandbox is on

    def start(self, conversation_id, *, workspace="ws", profile="ide", **fields):
        return self.runtime.start(self.scope, workspace, self.workspace_path if workspace else None,
                                  conversation_id, "fixture", [], profile=profile, **fields)

    def test_ide_turn_is_native_on_an_agentic_host_only(self):
        for agentic_host, expected in ((True, True), (False, False)):
            report = self.start(None, agentic_host=agentic_host)
            turn = self.runtime._sessions[report["sessionId"]]
            self.assertIs(turn.native, agentic_host)
            self.assertEqual(self.runtime.events(self.scope, turn.id, 0)["executionMode"],
                             "native" if expected else "confined")
            turn.status = "completed"  # release the workspace for the next start

    def test_an_agentic_host_never_widens_a_conversation(self):
        report = self.start(None, workspace=None, profile="conversation", agentic_host=True)
        turn = self.runtime._sessions[report["sessionId"]]
        self.assertFalse(turn.native)
        self.assertEqual(self.runtime.events(self.scope, turn.id, 0)["executionMode"], "confined")

    def test_a_rollover_continuation_replays_the_agentic_host_flag(self):
        first = self.runtime._sessions[self.start(None, agentic_host=True)["sessionId"]]
        self.assertTrue(first.native)
        self.finish(first)  # the store row must leave running before its successor starts
        # Mirror AgentRuntimes.continue_turn: the successor replays exactly the
        # options the turn was started with, minus the runtime id it dispatches on.
        options = dict(first.resume)
        options.pop("runtime_id")
        result = self.runtime.start(self.scope, "ws", self.workspace_path, first.conversation,
                                    CONTINUATION_QUESTION, [], resume_from=first.id, rollover=True,
                                    own_continuation=True, **options)
        successor = self.runtime._sessions[result["sessionId"]]
        self.assertTrue(successor.native)
        self.assertEqual(self.runtime.events(self.scope, successor.id, 0)["executionMode"], "native")

    def test_the_durable_snapshot_and_its_answer_keep_the_agentic_host(self):
        paused = self.session("b" * 32, prose=False, ripcord_payload=None, native=True)
        paused.resume["agentic_host"] = True
        self.store.seed(self.chat, paused.id, state="running")
        self.accept(paused, ask_user="Which file should I change?")
        self.finish(paused)
        snapshot = self.store.decision_snapshot(self.scope, paused.id)
        self.assertTrue(snapshot["resume"]["agentic_host"])
        # A fresh runtime with no live session answers from the durable snapshot.
        restarted = Runtime(self.tmp.name, conversations=self.store)
        restarted._sealed_checkpoint = lambda session, workspace, read=False: "body"
        restarted._run = lambda *args, **kwargs: None
        restarted._recall_enabled = lambda *args: True
        report = restarted.answer_decision(self.scope, paused.id,
                                           decision_id(self.chat, paused.id), "Change host.py.")
        successor = restarted._sessions[report["sessionId"]]
        self.assertTrue(successor.native)
        self.assertEqual(restarted.events(self.scope, successor.id, 0)["executionMode"], "native")


@unittest.skipUnless(sys.platform == "linux", "Linux agents")
class BackendTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.data = self.root / "data"
        self.ws = self.root / "workspace with spaces"
        self.profile = self.root / "profile"
        for path in (self.data, self.ws, self.profile):
            path.mkdir()
        self.session = _Session("turn", "scope", "ws", str(self.ws), "chat", None, native=True)
        self.agent = Runtime(self.data)
        self.config = dict(id="fixture", name="Fixture", args=[], settings=[], mounts=[], env={})
        write_settings(self.data, sandbox=False, nativeAcknowledged=True)
        mounts = patch("agent_sandbox.resolve_mounts", return_value=([], {}))
        self.mounts = mounts.start()
        self.addCleanup(mounts.stop)

    def test_acp_real_cwd_profile_resources_and_host_visibility(self):
        source = self.root / "settings"
        source.write_text("fixture")
        package = self.root / "package"
        package.mkdir()
        script = package / "agent.py"
        script.write_text("""
import json, os, pathlib, sys
p = pathlib.Path
home = p.home()
config = home / '.config' / 'settings'
assert config.read_text() == 'fixture'
assert os.environ['OMP_ACP_RUNTIME_COMMAND'] == sys.argv[1]
assert os.environ['SDK_HOME'] == sys.argv[2]
config.write_text('private')
p('../outside').write_text(json.dumps([str(p.cwd()), str(home), os.environ['TMPDIR']]))
""")
        self.mounts.return_value = ([(str(package), "/sdk", "ro")], {"SDK_HOME": "/sdk"})
        self.owner = own_data_root(self.data)
        self.config.update(args=["/runtime/pkg/agent.py", "/runtime/omp", "/sdk"],
                           settings=[(source, "/profile/.config/settings")],
                           mounts=[(package, "/runtime/pkg"), (script, "/runtime/omp")],
                           env={"OMP_ACP_RUNTIME_COMMAND": "/runtime/omp"})
        runtime = ACPRuntime(self.data, None, self.config)
        with patch("agent_sandbox.shutil.which", return_value=None):
            server = runtime._launch(self.session, sys.executable)
        try:
            self.assertEqual(server.process.wait(timeout=5), 0)
        finally:
            server.close()
        home = self.data / "acp-profiles/fixture/chat"
        self.assertEqual(json.loads((self.root / "outside").read_text()),
                         [str(self.ws), str(home), str(home / "ide-tmp")])
        self.assertEqual(source.read_text(), "fixture")
        self.assertFalse((home / ".config/settings").exists())
        self.assertEqual(self.config["args"][0], "/runtime/pkg/agent.py")

    def test_acp_new_and_loaded_sessions_receive_host_cwd_and_recall_bridge(self):
        script = self.root / "acp.py"
        script.write_text("""
import sys, json, pathlib
for line in sys.stdin:
    request = json.loads(line)
    method, params = request['method'], request['params']
    if method == 'initialize':
        result = {'protocolVersion': 1, 'agentCapabilities': {'loadSession': True}}
    elif method in ('session/new', 'session/load'):
        assert params['cwd'] == str(pathlib.Path.cwd())
        assert pathlib.Path(params['mcpServers'][0]['args'][0]).is_file()
        if method == 'session/load':
            assert params['sessionId'] == 'saved'
        with open('calls', 'a') as f:
            print(method, file=f)
        result = {'sessionId': 'saved'}
    else:
        assert method == 'session/prompt'
        result = {'stopReason': 'end_turn'}
    print(json.dumps({'jsonrpc': '2.0', 'result': result, 'id': request['id']}), flush=True)
""")
        self.config["args"] = [str(script)]
        runtime = ACPRuntime(self.data, None, self.config)
        with runtime._conversation_db() as db:
            runtime._initialize_db(db)
        for thread in (None, "saved"):
            session = _Session("turn", "scope", "ws", str(self.ws), "chat", thread, native=True,
                               recall_server=Mock(url="http://127.0.0.1/fixture"))
            runtime._run(session, sys.executable, "fixture", [])
            self.assertEqual(session.status, "completed")
        self.assertEqual((self.ws / "calls").read_text().splitlines(), ["session/new", "session/load"])

    def test_omp_session_location_survives_mode_switch(self):
        self.config.update(id="oh-my-pi", args=["acp"], family="oh-my-pi")
        runtime = ACPRuntime(self.data, None, self.config)
        self.session.auto_approve = False
        with patch("acp_runtime.ACPConnection") as connection:
            runtime._launch(self.session, "/bin/true")
        argv = connection.call_args.args[0]
        sessions = self.data / "acp-profiles/oh-my-pi/chat/.omp/agent/sessions/--workspace--"
        self.assertIn(f"--session-dir={sessions}", argv)
        self.assertNotIn("--approval-mode=yolo", argv)
        self.assertEqual(self.config["args"], ["acp"])

    def test_unsafe_profile_and_failed_spawn_leave_source_alone(self):
        source = self.root / "auth"
        source.write_text("fixture")
        settings = [(source, "/profile/.codex/auth.json")]
        with self.assertRaises(FileNotFoundError):
            _AppServer(["/missing/runtime"], {}, native=NativeLaunch(self.profile, self.ws, settings))
        self.assertFalse((self.profile / ".codex/auth.json").exists())
        (self.profile / ".codex").rmdir()
        (self.profile / ".codex").symlink_to(self.ws)
        with self.assertRaises(OSError):
            _AppServer(["/bin/true"], {}, native=NativeLaunch(self.profile, self.ws, settings))
        self.assertFalse((self.ws / "auth.json").exists())
        self.assertEqual(source.read_text(), "fixture")

    def test_cancellation_stops_the_process_group(self):
        server = _AppServer(["/bin/sh", "-c", 'sleep 60 & echo "{\\"ready\\":true}"; wait'],
                            {}, native=NativeLaunch(self.profile, self.ws, []))
        try:
            self.assertEqual(server.inbox.get(timeout=3), {"ready": True})
            server.terminate()
        finally:
            server.close()
        server.reader.join(timeout=2)
        self.assertFalse(server.reader.is_alive(), "child kept the runtime pipe open")
        self.assertIsNotNone(server.process.returncode)

    def test_codex_profile_auth_and_tools(self):
        home = self.root / "operator"
        (home / ".codex").mkdir(parents=True)
        auth = home / ".codex/auth.json"
        auth.write_text("fixture")
        self.session.recall_server = Mock(url="http://127.0.0.1/fixture")
        self.session.rollover_enabled = True
        with patch.object(Path, "home", return_value=home), patch.object(self.agent, "_provider_settings",
                                                                        return_value=("", "", "")):
            server = self.agent._launch(self.session, "/bin/true")
        codex = self.data / "native-profiles/chat/.codex"
        try:
            self.assertEqual((codex / "auth.json").read_text(), "fixture")
            for skill in ("mind-memory", "ripcord"):
                self.assertIn("CONTROL_ROOM_HELPERS", (codex / f"skills/{skill}/SKILL.md").read_text())
            self.assertIn(f'projects."{self.ws}".trust_level="untrusted"', server.process.args)
            self.assertEqual(server.process.args[0], str(Path("/bin/true").resolve()))
        finally:
            server.close()
        self.assertFalse((codex / "auth.json").exists())
        self.assertEqual(auth.read_text(), "fixture")

    def test_codex_start_resume_approval_and_turn_policies(self):
        with self.agent._conversation_db() as db:
            self.agent._initialize_db(db)
        for native, yolo, thread in [(True, False, None), (True, True, "saved"),
                                     (False, True, None), (False, False, "saved")]:
            session = _Session("turn", "scope", "ws", str(self.ws), "chat", thread,
                               native=native, auto_approve=yolo)
            server = Mock()
            cwd = str(self.ws) if native else "/workspace"
            approval = "never" if yolo else "on-request"
            policy = "dangerFullAccess" if native else "workspaceWrite"
            server.call.side_effect = [{}, {"thread": {"id": "saved"}, "cwd": cwd,
                                            "sandbox": {"type": policy}, "approvalPolicy": approval},
                                       {"turn": {"id": "turn"}}]
            with patch.object(self.agent, "_launch", return_value=server), patch.object(self.agent, "_follow"):
                self.agent._run(session, "/bin/true", "test", [])
            _, setup, turn = server.call.call_args_list
            self.assertEqual(setup.args[0], "thread/resume" if thread else "thread/start")
            self.assertEqual(setup.args[1]["sandbox"], "danger-full-access" if native else "workspace-write")
            self.assertEqual(turn.args[1]["sandboxPolicy"]["type"], policy)
            for call in (setup, turn):
                self.assertEqual(call.args[1]["cwd"], cwd)
                self.assertEqual(call.args[1]["approvalPolicy"], approval)

    def test_codex_rejects_unconfirmed_native_policy(self):
        self.session.thread_id = "saved"
        server = Mock()
        server.call.side_effect = [{}, {"thread": {"id": "saved"}, "sandbox": {"type": "workspaceWrite"}}]
        with patch.object(self.agent, "_launch", return_value=server):
            self.agent._run(self.session, "/bin/true", "test", [])
        self.assertFalse(self.session.started_turn)
        self.assertEqual(self.session.status, "failed")
        server.close.assert_called_once()

    def test_workers_fail_closed_without_bubblewrap(self):
        workbench = OmpWorkbenchRuntime.__new__(OmpWorkbenchRuntime)
        workbench.config = dict(self.config, binding=["cli", [], "provider/model"])
        workbench._runtime_id = "fixture"
        workbench._data_root = self.data
        turn = _Session("turn", "scope", "", "", "chat", None)
        with patch("agent_sandbox.shutil.which", return_value=None), \
                patch("omp_sdk.sdk_launch", return_value=("/bin/true", {}, [])), \
                patch("omp_tunnel.prepare_tunnel"), patch("memory_models._tunnel_identity", return_value=None), \
                patch("acp_runtime.ACPConnection") as connection:
            with self.assertRaisesRegex(RuntimeError, "Bubblewrap"):
                workbench._launch(turn, "/bin/true")
            with self.assertRaisesRegex(RuntimeError, "Bubblewrap"):
                MemoryModels._omp(("omp", self.config, None, None, "provider", "model"), "system", "test")
            connection.assert_not_called()

    def test_read_grant_closes_aliases_in_both_adapters(self):
        self.mounts.return_value = ([(str(self.root), "/alias", "rw")], {})
        self.owner = own_data_root(self.data)
        self.session.native = False
        self.session.profile = "conversation"
        self.session.grant = {"mode": "read"}
        with patch("agent_sandbox.shutil.which", return_value="/usr/bin/bwrap"), \
                patch("native_runtime._AppServer") as codex, patch("acp_runtime.ACPConnection") as acp, \
                patch.object(Path, "home", return_value=self.root):
            self.agent._launch(self.session, "/bin/true")
            ACPRuntime(self.data, None, self.config)._launch(self.session, "/bin/true")
        for launch in (codex, acp):
            args = launch.call_args.args[0]
            self.assertIn("--unshare-all", args)
            self.assertNotIn("/home", args)
            for target in ("/workspace", "/alias"):
                self.assertEqual(args[args.index(target) - 2], "--ro-bind")

    def test_a_native_launch_gives_its_tools_the_user_session_environment(self):
        with patch.dict(os.environ, {"XDG_RUNTIME_DIR": "/run/user/4242",
                                     "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/4242/bus"}):
            server = self.agent._launch(self.session, "/bin/true")
        try:
            policy = next(arg for arg in server.process.args
                          if arg.startswith("shell_environment_policy.set="))
            self.assertIn('XDG_RUNTIME_DIR="/run/user/4242"', policy)
            self.assertIn('DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/4242/bus"', policy)
        finally:
            server.close()
