"""No external inference. Even installed clients talk to a synthetic loopback responder."""
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from threading import Event, Thread
from unittest import TestCase, skipUnless
from unittest.mock import Mock, patch
from urllib.request import Request, build_opener, ProxyHandler

from acp_runtime import ACPRuntime
from chatgpt_plan import ChatGPTPlan
from core_presets import CorePresets
from core_registry import execution_digest
from memories import InputError
from memory_models import MemoryModels
from native_runtime import Runtime, _Session
from openai_provider import OpenAICompatible
from plan_proxy import PlanProxy
from reasoning_effort import OPENAI, OPENROUTER, chat_parameters
from simple_chat import SimpleChat
from tests.test_simple_chat import FakeLibrary, SCOPE


class Effort(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.plan = ChatGPTPlan(Mock())
        self.plan.auth.plan_credentials.return_value = ("synthetic-token", "fixture")
        self.plan._cache = ("fixture", float("inf"), [
            {"id": "gpt-5.4", "reasoningEfforts": ["none", "low", "high"]}], {})
        self.providers = OpenAICompatible(self.root)
        self.cards = CorePresets(self.root, None, self.plan, self.providers)

    def test_seal_clone_and_pin_effort_on_any_route(self):
        original = self.cards.create(dict(name="Astra Low", model="gpt-5.4", cli="codex"))
        self.assertIsNone(original["effort"])
        low = self.cards.create(dict(name="Other", parentId=original["id"], effort="low"))
        self.cards.rename(low["id"], "High")
        reopened = CorePresets(self.root, None, self.plan, self.providers)
        self.assertEqual(reopened.get(low["id"])["effort"], "low")
        self.assertEqual(reopened.create(dict(name="Clone", parentId=low["id"]))["effort"], "low")
        self.assertIsNone(reopened.create(dict(name="Reset", parentId=low["id"], effort=None))["effort"])
        self.assertNotEqual(execution_digest(low), execution_digest({**low, "effort": "high"}))
        self.assertEqual(execution_digest(original), execution_digest(
            {key: value for key, value in original.items() if key != "effort"}))
        # Any card that names a model may pin a level, whatever the route: an
        # endpoint plus an IDE CLI, a plan card, or an endpoint-only card. The
        # store checks the shape, not whether the route advertises the level.
        endpoint = self.providers.configure(dict(name="Local", baseUrl="http://127.0.0.1:18099/v1",
                                                 apiKey="k", models=["vendor/a"]))["id"]
        for row in (dict(name="Local CLI", endpoint=endpoint, model="vendor/a", cli="oh-my-pi", effort="xhigh"),
                    dict(name="Plan codex", model="gpt-5.4", cli="codex", effort="medium"),
                    dict(name="Local only", endpoint=endpoint, model="vendor/a", effort="max")):
            with self.subTest(row=row):
                self.assertEqual(reopened.create(row)["effort"], row["effort"])
        # The store still refuses a card with no model, and a blank or non-token level.
        for row in (dict(name="Orphan", cli="codex", effort="low"),
                    dict(name="Blank", model="gpt-5.4", cli="codex", effort=""),
                    dict(name="Long", model="gpt-5.4", cli="codex", effort="x" * 40)):
            with self.subTest(row=row), self.assertRaises(InputError):
                reopened.create(row)

    def test_catalog_intersection_and_processing_request(self):
        from io import BytesIO
        from tests.test_chatgpt_plan_web import stream, ANSWER
        rows = [{"slug": "gpt-5.4", "display_name": "Test", "visibility": "list",
                 "supported_reasoning_levels": [{"effort": "high"}, {"effort": "invalid value"},
                                                {"effort": "none"}, {"effort": "high"}]}]
        with patch.object(self.plan, "_request", return_value=BytesIO(json.dumps({"models": rows}).encode())):
            self.assertEqual(self.plan.models(refresh=True)[0]["reasoningEfforts"], ["high", "none"])
        # A level the catalog does not advertise is still stored: the store is not
        # the gate, and the plan proxy reports an unadvertised level at execution.
        unadvertised = self.cards.create(dict(name="Unadvertised", model="gpt-5.4", cli="codex", effort="low"))
        self.assertEqual(unadvertised["effort"], "low")
        card = self.cards.create(dict(name="Astra", model="gpt-5.4", cli="codex", effort="high"))
        self.plan.auth.status.return_value = {"account": {"id": "fixture", "planUsage": True}}
        models = MemoryModels(None, self.plan)
        with patch.object(self.plan, "_request", return_value=stream(ANSWER)) as request:
            self.assertEqual(models.complete(card, "system", "hello", expected_binding=models.binding(card)), "done")
            self.assertEqual(request.call_args.args[2]["reasoning"]["effort"], "high")

    def test_old_processing_worker_without_effort_is_accepted(self):
        # A worker that predates reasoning-effort support is no longer refused:
        # the host applies the pinned level and reports whatever the provider does.
        models = MemoryModels(None, self.plan)
        remote = {"key": "a" * 64, "label": "worker", "worker": "b" * 64}
        binding = models._remote_binding(lambda *args: remote, {"effort": "low", "model": "m"}, "worker")
        self.assertEqual(binding["_remote"], "a" * 64)

    def test_direct_cards_concurrent_requests(self):
        from tests.test_simple_chat import EchoProvider
        echo = EchoProvider()
        self.addCleanup(echo.close)
        chat = SimpleChat(self.root, FakeLibrary(self.root), self.cards, self.providers)
        pairs = [(OPENAI, "gpt-5", "low"), (OPENROUTER, "openai/gpt-5", "high")]
        cards = []
        for url, model, effort in pairs:
            endpoint = self.providers.configure(dict(name=effort, baseUrl=url, apiKey="synthetic-key",
                                                     models=[model]))["id"]
            cards.append(self.cards.create(dict(name=effort, endpoint=endpoint, model=model,
                                                internet=False, effort=effort)))
            # An endpoint plus an IDE CLI stores the level too: the store no longer
            # refuses effort for CLI cards.
            with_cli = self.cards.create(dict(name=effort + " cli", endpoint=endpoint, model=model,
                                              cli="oh-my-pi", effort=effort))
            self.assertEqual(with_cli["effort"], effort)
        # Only change the network destination after the real Request has been serialized.
        def redirect(request, timeout):
            self.assertIn(request.full_url, [url + "/chat/completions" for url, _, _ in pairs])
            request.full_url = echo.base_url + "/chat/completions"
            return build_opener(ProxyHandler({})).open(request, timeout=timeout)

        def send(card):
            return chat.turn(SCOPE, dict(presetId=card["id"], question="hello"))["reasoning"]
        with patch("memory_models.build_opener", return_value=Mock(open=redirect)), ThreadPoolExecutor(2) as pool:
            results = list(pool.map(send, cards))
        self.assertEqual([row["transmittedEffort"] for row in results], ["low", "high"])
        bodies = {body["model"]: body for _, _, body in echo.requests}
        self.assertEqual(bodies["gpt-5"]["reasoning_effort"], "low")
        self.assertNotIn("reasoning", bodies["gpt-5"])
        self.assertEqual(bodies["openai/gpt-5"]["reasoning"], {"effort": "high"})
        self.assertTrue(bodies["openai/gpt-5"]["provider"]["require_parameters"])
        self.assertNotIn("reasoning_effort", bodies["openai/gpt-5"])
        # A destination the host cannot verify still receives the level: an unknown
        # model on a known host, a bare model name on OpenRouter, and a local server.
        self.assertEqual(chat_parameters(OPENAI, "unknown", "low"), {"reasoning_effort": "low"})
        self.assertEqual(chat_parameters(OPENROUTER, "gpt-5", "low"),
                         {"reasoning": {"effort": "low"}, "provider": {"require_parameters": True}})
        self.assertEqual(chat_parameters(echo.base_url, "gpt-5", "low"), {"reasoning_effort": "low"})
        self.assertEqual(chat_parameters(echo.base_url, "gpt-5", None), {})
        # A card whose endpoint the host cannot verify still sends its pinned level.
        with patch.object(self.providers, "credentials", return_value=(echo.base_url, "fixture-key")):
            send(cards[0])
        self.assertEqual(len(echo.requests), 3)
        self.assertEqual(echo.requests[-1][2]["reasoning_effort"], "low")

    def loopback(self):
        received, ready = [], Event()

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                received.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                ready.set()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(b'data: {"type":"response.completed","response":{"id":"resp_test",'
                                 b'"status":"completed","output":[],"reasoning":{"effort":"medium"}}}\n\n')

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        transport = patch("plan_proxy._connection", lambda: HTTPConnection(*server.server_address, timeout=5))
        transport.start()
        self.addCleanup(transport.stop)
        return received, ready

    def test_unconfirmed_effort_does_not_truncate_or_fail_the_stream(self):
        # The reported bug: a route that never echoes the selected effort must
        # still deliver the reply. The proxy forwards the completion event even
        # when the reported level differs, and records it as evidence alone.
        received, _ = self.loopback()
        observed = {}
        proxy = PlanProxy("synthetic-token", "gpt-5", effort="low", observed=observed)
        try:
            request = Request(proxy.base_url + "/responses",
                              data=json.dumps(dict(model="gpt-5", input=["x"], stream=True, store=False)).encode(),
                              headers={"Content-Type": "application/json",
                                       "Authorization": "Bearer " + proxy.capability})
            with build_opener(ProxyHandler({})).open(request, timeout=8) as response:
                body = response.read()
            self.assertIn(b"response.completed", body)
            self.assertEqual(observed, {"transmittedEffort": "low", "acknowledgedEffort": "medium"})
        finally:
            proxy.close()
        self.assertEqual(received[0]["reasoning"]["effort"], "low")

    def test_plan_response_mismatch_is_recorded_not_failed(self):
        # Reuse the synthetic SSE response with a different reported level: the
        # reply is kept and the reported level recorded; it no longer fails.
        from tests.test_chatgpt_plan_web import stream, ANSWER
        response = stream(ANSWER)
        body = response.getvalue().replace(b'"status"', b'"reasoning":{"effort":"high"},"status"')
        response.seek(0)
        response.write(body)
        response.seek(0)
        observed = {}
        with patch.object(self.plan, "_request", return_value=response):
            answer, _, metadata = self.plan.ask("gpt-5.4", "hello", [], history=[], token="synthetic-token",
                                                account="fixture", effort="low", observed=observed)
        self.assertEqual(answer, "done")
        self.assertEqual(observed, {"transmittedEffort": "low", "acknowledgedEffort": "high"})
        self.assertEqual(metadata["effort"], "high")

    def test_parallel_plan_proxies_override_conflicting_defaults(self):
        received, _ = self.loopback()

        def send(effort):
            observed = {}
            proxy = PlanProxy("synthetic-token", "gpt-5", effort=effort, observed=observed)
            try:
                payload = dict(model="gpt-5", input=[effort], stream=True, store=False,
                               reasoning=dict(effort="high", summary="auto"))
                request = Request(proxy.base_url + "/responses", data=json.dumps(payload).encode(),
                                  headers={"Content-Type": "application/json",
                                           "Authorization": "Bearer " + proxy.capability})
                with build_opener(ProxyHandler({})).open(request, timeout=8) as response:
                    response.read()
                self.assertEqual(observed.get("transmittedEffort"), effort)
                self.assertEqual(observed["acknowledgedEffort"], "medium")
                self.assertNotIn("effectiveEffort", observed)
            finally:
                proxy.close()

        with ThreadPoolExecutor(3) as pool:
            list(pool.map(send, ["low", "high", None]))
        for body in received:
            self.assertEqual(body["reasoning"], dict(effort=body["input"][0] or "high", summary="auto"))

    @skipUnless(os.getenv("CONTROL_ROOM_TEST_INSTALLED_EFFORT") == "1", "opt-in installed CLI probes")
    def test_installed_clients(self):
        for cli in ("oh-my-pi", "codex"):
            with self.subTest(cli=cli):
                self.probe(cli)

    def probe(self, cli):
        received, ready = self.loopback()
        work = self.root / cli
        work.mkdir()
        card = self.cards.create(dict(name=cli, cli=cli, effort="low", model="gpt-5.4",
                                      endpoint="chatgpt-plan" if cli == "oh-my-pi" else None))
        if cli == "oh-my-pi":
            config = dict(name="fixture", id="omp-card-test", subscription=card["id"], model=card["model"],
                          settings=[], mounts=[], env={}, family=cli, args=["acp"], command=shutil.which("omp"))
            runtime = ACPRuntime(self.root, None, config)
        else:
            runtime = Runtime(self.root)
            card["runtimeId"] = "codex"
        effort = runtime._selected_effort(card["provider"], card["model"], None, card)
        session = _Session("a"*32, "b"*32, "ws", str(work), "c"*32, None, provider=card["provider"],
                           model=card["model"], effort=effort, plan_metadata=self.plan.models()[0],
                           plan_token="synthetic-token")
        session.native = True
        session.plan_profile = TemporaryDirectory()
        self.addCleanup(session.plan_profile.cleanup)
        client = runtime._launch(session, runtime._command())
        try:
            def call(method, **params):
                return client.call(method, params, lambda msg: None)
            info = dict(name="control-room", version="1")
            if cli == "oh-my-pi":
                call("initialize", protocolVersion=1, clientCapabilities={}, clientInfo=info)
                setup = call("session/new", cwd=str(work), mcpServers=[])
                client.request("session/prompt", dict(sessionId=setup["sessionId"],
                                                      prompt=[dict(type="text", text="Say hello")]))
            else:
                call("initialize", clientInfo=info)
                client.send({"method": "initialized"})
                setup = call("thread/start", model=session.model, cwd=str(work), sandbox="read-only")
                call("turn/start", threadId=setup["thread"]["id"], effort=session.effort,
                     input=[dict(type="text", text="Say hello")])
            self.assertTrue(ready.wait(15), cli)
            self.assertEqual(received[0]["model"], session.model)
            self.assertEqual(received[0]["reasoning"]["effort"], "low")
        finally:
            client.close()
            session.plan_proxy.close()
