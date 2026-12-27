"""Kill the host, keep the ACP process, then roll the child over on its card."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock

from tests.test_native_workbench import SOURCE


FIXTURE = """
import json, sys, subprocess, pathlib
p = pathlib.Path('trace')
def note(text):
    with p.open('a') as f:
        f.write(text+'\\n')
for line in sys.stdin:
    m=json.loads(line)
    method=m['method']
    if method=='initialize':
        result=dict(protocolVersion=1,_meta=dict(steering=dict(supported=True)))
    elif method=='session/new':
        result=dict(sessionId='child')
    elif method=='session/prompt':
        if not p.exists():
            note('ready')
            prompt=m['id']
            continue
        assert 'stage two' in str(m)
        note('resumed')
        print(json.dumps(dict(method='session/update',params=dict(sessionId='child',
            update=dict(sessionUpdate='agent_message_chunk',content=dict(type='text',text='finished'))))),flush=True)
        result=dict(stopReason='end_turn')
    elif method=='_session/steering':
        note(m['params']['prompt'][0]['text'])
        data=subprocess.check_output(['/usr/bin/python3','/runtime/omp_memory.py','recall',''])
        assert 'memories' in json.loads(data)
        note('recalled')
        result=dict(outcome='injected')
    elif method=='session/cancel':
        print(json.dumps(dict(id=prompt,result=dict(stopReason='cancelled'))),flush=True)
        continue
    else:
        continue
    print(json.dumps(dict(id=m['id'],result=result)),flush=True)
    if method=='_session/steering':
        import time
        time.sleep(.4)
        subprocess.check_call(['/usr/bin/python3','/runtime/ripcord.py','--continuation','resume',
            '--objective','test','--verified','one','--next-action','stage two'],stdout=subprocess.DEVNULL)
"""


def host(tmp):
    from acp_runtime import AgentRuntimes
    from conversations import Conversations
    from memories import Library
    from native_runtime import Runtime
    from openai_provider import OpenAICompatible
    from core_presets import CorePresets
    from helper_dispatch import dispatch
    root = tmp / "data"
    root.mkdir(mode=0o700, exist_ok=True)
    lib = Library(root, SOURCE)
    first = not (tmp / "parent").exists()
    scope = (lib.start_personal_ai("TestMind") if first else lib.personal_ai())["id"]
    conv = Conversations(lib, root)
    providers = OpenAICompatible(root)
    conv.presets = CorePresets(root, None, None, providers)
    if first:
        endpoint = providers.configure(dict(name="Fixture", models=["test"], baseUrl="http://127.0.0.1:1/v1"))
        card = conv.presets.create(dict(name="Child", endpoint=endpoint["id"], model="test", cli="oh-my-pi"))
    codex = Runtime(root, conversations=conv)
    codex._run = Mock()
    codex._command = Mock(return_value=["codex"])
    codex.memory_destination = lambda provider: None
    agents = AgentRuntimes(root, conv, codex, providers=providers)
    prepare = agents._prepare
    def fixture(row, **kwargs):
        if row["id"].startswith("omp-card-"):
            row = dict(row, command="/usr/bin/python3", args=["/profile/fixture.py"],
                       settings={**row.get("settings", {}), "/profile/fixture.py": str(tmp / "fixture.py")})
        return prepare(row, **kwargs)
    agents._prepare = fixture
    if first:
        result = agents.start("codex", scope, "ws", str(tmp / "repo"), None, "start", [],
                              identity=lib.identity(scope), rollover=True)
        parent = codex._sessions[result["sessionId"]]
        parent.worker.join()
        parent.native = True
        parent.set_status("running")
        request = dict(action="delegate", id="scout", card=card["id"], objective="task")
        child = dispatch(agents, parent, request)
        for index in range(2):
            parent.started_turn = True
            codex._accept_ripcord(parent, dict(objective="supervise", verified="commissioned",
                                                next_action=f"check helper {index}"))
            codex._finish_capture(parent, "completed")
            parent.set_status("completed")
            codex._schedule_continuation(parent)
            deadline = time.monotonic() + 15
            while not parent.continuation_session:
                if time.monotonic() > deadline:
                    raise AssertionError(parent.continuation_error)
                time.sleep(.05)
            parent = codex._sessions[parent.continuation_session]
            parent.worker.join()
            parent.set_status("running")
            assert dispatch(agents, parent, request)["conversation"] == child["conversation"]
        (tmp / "parent").write_text(parent.conversation)
        time.sleep(60)
    else:
        from types import SimpleNamespace
        parent = SimpleNamespace(mycelium=scope, workspace="ws", conversation=(tmp / "parent").read_text())
        agents.adopt_pending()
        agents.adopt_pending()
        dispatch(agents, parent, dict(action="steer", id="scout", text="continue"))
        for _ in range(300):
            result = dispatch(agents, parent, dict(action="result", id="scout"))
            if result.get("answer") == "finished":
                assert len(conv.read(scope, result["conversation"])["turns"]) == 2
                break
            time.sleep(.1)
        else:
            raise AssertionError(result)
        agents.close()
        conv.close()


@unittest.skipUnless((SOURCE/"mycelium/store.py").exists() and shutil.which("bwrap")
                     and shutil.which("systemd-run"), "Linux native card integration")
class CardWorkerTest(unittest.TestCase):
    def test_restart(self):
        if subprocess.run(["systemctl","--user","show-environment"],stdout=subprocess.DEVNULL).returncode:
            self.skipTest("no user manager")
        with tempfile.TemporaryDirectory() as path:
            tmp = Path(path)
            (tmp / "fixture.py").write_text(FIXTURE)
            repo = tmp / "repo"
            repo.mkdir()
            subprocess.check_call(["git","init","-q"],cwd=repo)
            subprocess.check_call(["git","-c","user.name=test","-c","user.email=test@example.org",
                                   "commit","--allow-empty","-qm","init"],cwd=repo)
            cmd = [sys.executable,"-B","-m","tests.test_card_worker",path]
            try:
                with subprocess.Popen(cmd) as proc:
                    try:
                        for _ in range(400):
                            trace = next(tmp.glob("data/card-work/*/*/checkout/trace"), None)
                            if trace and (tmp/"parent").exists():
                                break
                            if proc.poll() is not None or list(tmp.glob("data/card-work/*/*/*/result")):
                                self.fail("worker did not reach prompt")
                            time.sleep(.1)
                        self.assertTrue(trace and (tmp / "parent").exists())
                    finally:
                        proc.kill()
                        proc.wait()
                subprocess.run(cmd, check=True, timeout=50)
                self.assertEqual(trace.read_text().splitlines(), ["ready","continue","recalled","resumed"])
                self.assertFalse((repo / "trace").exists())
            except Exception:
                for log in [*tmp.rglob("*.log"), *tmp.rglob("result")]:
                    print(log.read_text()[-1500:], flush=True)
                raise


if __name__ == "__main__":
    host(Path(sys.argv[1]))
