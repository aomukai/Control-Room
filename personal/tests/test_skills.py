"""Progressive skill catalogue and read_skill tool tests."""
import json
import tempfile
import unittest
from types import SimpleNamespace
from urllib.request import ProxyHandler, Request, build_opener

from pathlib import Path
from unittest.mock import patch
from mercury_mcp import server_for
from native_runtime import Runtime, _Session
from recall_tools import TurnRecallServer
from skills import SkillCatalog


def rpc(url, name=None, arguments=None):
    msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    if name is not None:
        msg.update(method="tools/call", params={"name": name, "arguments": arguments or {}})
    request = Request(url, json.dumps(msg).encode(), {"Content-Type": "application/json"})
    with build_opener(ProxyHandler({})).open(request, timeout=3) as response:
        return json.load(response)["result"]


class SkillCatalogTest(unittest.TestCase):
    def test_mercury_connection_is_per_mind(self):
        with tempfile.TemporaryDirectory() as root, patch.object(Path, "home", return_value=Path(root)):
            directory = Path(root) / ".config/control-room/mercury-mcp"
            directory.mkdir(parents=True)
            path = directory / ("a" * 32 + ".json")
            args = ["-I", "-m", "mercury.mcp_server", "/local/gateway"]
            path.write_text(json.dumps({"command": "/local/python", "args": args}))
            self.assertEqual(server_for("a" * 32)["args"], args)
            self.assertIsNone(server_for("b" * 32))
            self.assertIsNone(server_for("../bad"))
            path.write_text('{"command":"bad","args":[]}')
            with self.assertRaises(ValueError):
                server_for("a" * 32)

    def test_catalogue_loads_descriptions_not_body(self):
        catalog = SkillCatalog.builtin(rollover=False)
        entries = catalog.catalogue()
        self.assertEqual([entry["name"] for entry in entries], ["mind-memory", "gramps", "mind-reading", "lantern-line"])
        description = catalog.tool_description()
        self.assertIn("mind-memory", description)
        self.assertIn(entries[0]["description"], description)
        self.assertNotIn("omp_memory.py", description)
        skill = catalog.read("mind-memory")
        self.assertEqual(skill["name"], "mind-memory")
        self.assertIn("omp_memory.py", skill["instructions"])
        self.assertNotIn("name: mind-memory", skill["instructions"])

    def test_rollover_adds_ripcord_skill(self):
        catalog = SkillCatalog.builtin(rollover=True)
        self.assertEqual({entry["name"] for entry in catalog.catalogue()},
                         {"mind-memory", "gramps", "mind-reading", "lantern-line", "ripcord"})
        self.assertIn("To check context without ending the turn", catalog.read("ripcord")["instructions"])
        self.assertIn("ripcord", catalog.tool_description())
        self.assertNotIn("To check context without ending the turn", catalog.tool_description())

    def test_bad_or_missing_skill_is_rejected(self):
        catalog = SkillCatalog.builtin(rollover=False)
        for name in (None, "", "  ", "missing", 3):
            with self.assertRaises(ValueError):
                catalog.read(name)
        with self.assertRaises(ValueError):
            SkillCatalog.builtin(rollover=False).read("ripcord")


class ReadSkillToolTest(unittest.TestCase):
    def setUp(self):
        self.skills = SkillCatalog.builtin(rollover=True)
        server = TurnRecallServer(None, skills=self.skills)
        self.addCleanup(server.close)
        self.url = server.url

    def test_tool_is_advertised_with_catalogue(self):
        tools = rpc(self.url)["tools"]
        self.assertEqual([tool["name"] for tool in tools], ["read_skill"])
        description = tools[0]["description"]
        self.assertIn("mind-memory", description)
        self.assertIn("ripcord", description)
        for name in ("gramps", "mind-reading", "lantern-line"):
            self.assertIn(name, description)
            result = rpc(self.url, "read_skill", {"name": name})
            self.assertEqual(json.loads(result["content"][0]["text"])["name"], name)
        self.assertEqual(tools[0]["inputSchema"]["required"], ["name"])

    def test_read_skill_returns_full_instructions(self):
        result = rpc(self.url, "read_skill", {"name": "ripcord"})
        payload = json.loads(result["content"][0]["text"])
        self.assertEqual(payload["name"], "ripcord")
        self.assertIn("CONTROL_ROOM_RECALL_URL", payload["instructions"])

    def test_invalid_skill_requests_are_errors(self):
        for arguments in ({}, {"name": "missing"}, {"name": "ripcord", "extra": 1}, {"name": ""}):
            result = rpc(self.url, "read_skill", arguments)
            self.assertTrue(result["isError"])

    def test_without_catalogue_tool_is_absent(self):
        server = TurnRecallServer(None)
        self.addCleanup(server.close)
        self.assertEqual(rpc(server.url)["tools"], [])


class RuntimeSkillWiringTest(unittest.TestCase):
    def test_start_recall_exposes_read_skill(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime = Runtime(tmp, conversations=SimpleNamespace(library=object()))
            session = _Session(id="s", mycelium="m", workspace="w", path="/w", conversation="c",
                               thread_id="t", recall_enabled=True, rollover_enabled=True)
            runtime._start_recall(session)
            try:
                names = [tool["name"] for tool in rpc(session.recall_server.url)["tools"]]
                self.assertEqual(names, ["recall", "inspect_memory", "ripcord",
                                         "context_status", "time_left", "read_skill"])
            finally:
                runtime._close_recall(session)


if __name__ == "__main__":
    unittest.main()
