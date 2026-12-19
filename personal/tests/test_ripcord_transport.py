import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import Mock
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from recall_tools import TurnRecallServer


FIELDS = dict(objective="a", verified="b", next_action="cd")


def rpc(url, args=None, **headers):
    msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    if args is not None:
        msg.update(method="tools/call", params={"name": "ripcord", "arguments": args})
    request = Request(url, json.dumps(msg).encode(), {"Content-Type": "application/json", **headers})
    with build_opener(ProxyHandler({})).open(request, timeout=3) as response:
        return json.load(response)["result"]


def cli_env(url):
    env = {"CONTROL_ROOM_RECALL_URL": url}
    if sys.platform == "win32" and os.environ.get("SYSTEMROOT"):
        env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
    return env


def cli(url):
    script = Path(__file__).resolve().parents[1] / "ripcord.py"
    return subprocess.run([sys.executable, "-I", str(script), "--objective", "a", "--verified", "b",
                           "--next-action", "cd"], env=cli_env(url),
                          capture_output=True, text=True, timeout=5)


class RipcordTransportTest(unittest.TestCase):
    def setUp(self):
        self.submit = Mock(return_value="Accepted")
        server = TurnRecallServer(None, ripcord=self.submit)
        self.addCleanup(server.close)
        self.url = server.url

    def test_turn_scope(self):
        memory = Mock()
        other = TurnRecallServer(memory)
        self.addCleanup(other.close)
        self.assertEqual([t['name'] for t in rpc(other.url)['tools']], ['recall', 'inspect_memory'])
        self.assertTrue(rpc(other.url, FIELDS)['isError'])
        memory.call.assert_not_called()
        self.assertEqual([t['name'] for t in rpc(self.url)['tools']], ['ripcord'])
        wrong = self.url.rsplit('/', 1)[0] + '/' + other.url.rsplit('/', 1)[1]
        for url, headers in [(wrong, {}), (self.url, {'Origin': 'https://example.org'})]:
            with self.assertRaises(HTTPError) as error:
                rpc(url, FIELDS, **headers)
            error.exception.close()
            self.assertEqual(error.exception.code, 403)
        self.submit.assert_not_called()

    def test_validation_and_total_utf8_limit(self):
        full = dict(FIELDS, outstanding='é' * 16382)
        for bad in [[], {}, dict(FIELDS, objective=' '), dict(FIELDS, verified=None),
                    dict(FIELDS, next_action=1), dict(FIELDS, blockers=[]), dict(FIELDS, path='x'),
                    dict(full, blockers='x'), dict(FIELDS, continuation='wait'), dict(FIELDS, ask_user='  '),
                    dict(FIELDS, continuation='resume', ask_user='Question?')]:
            self.assertTrue(rpc(self.url, bad)['isError'])
        self.submit.assert_not_called()
        self.assertEqual(rpc(self.url, full)['content'][0]['text'], 'Accepted')
        self.submit.assert_called_once_with(dict(full, blockers=''))

    def test_cli_and_callback_rejection(self):
        result = cli(self.url)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), 'Accepted')
        self.submit.assert_called_once_with(dict(FIELDS, outstanding='', blockers=''))
        self.submit.side_effect = ValueError('private details')
        result = cli(self.url)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('rejected', result.stderr)
        self.assertNotIn('private details', result.stderr)
        self.assertNotIn(self.url, result.stderr)
        self.assertNotEqual(cli('').returncode, 0)
        self.assertEqual(self.submit.call_count, 2)

    def test_context_status_cli(self):
        server = TurnRecallServer(None, context_status=lambda: {"used": 7})
        self.addCleanup(server.close)
        script = Path(__file__).resolve().parents[1] / "ripcord.py"
        result = subprocess.run([sys.executable, "-I", str(script), "--context-status"],
                                env=cli_env(server.url), capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {"used": 7})
