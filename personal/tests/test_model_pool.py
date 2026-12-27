import json
import os
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import Mock, patch

from model_pool import Model, Pool, pool_endpoint, pool_preload, pool_status


class FakeModel:
    """A model with no backend process: readiness and retirement are scripted."""

    def __init__(self, name, running=True, stop_argv=None, detach=False, ready=1):
        self.id = self.front = name
        self.accept = {name}
        self.backend = 1
        self.argv = [name]
        self.env = None
        self.stop_argv = stop_argv
        self.detach = detach
        self.ready = ready
        self.headers = {}
        self.overrides = {}
        self.running = running
        self.process = Mock()
        self.process.poll = lambda: None if self.running else 1

    def probe(self):
        return self.running

    def start(self):
        return None if self.detach else self.process


class ResidencyTest(unittest.TestCase):
    def test_an_idle_model_expires_on_its_deadline(self):
        pool = Pool([FakeModel("one")], idle=900, mercury_idle=3600)
        pool.model, pool.process = "one", pool.models["one"].process
        with patch("model_pool.time.monotonic", return_value=1000.0):
            pool.touch(mercury=True)
        self.assertEqual(pool.deadline, 4600.0)
        with patch("model_pool.time.monotonic", return_value=4599.0):
            pool.expire()
            self.assertEqual(pool.model, "one")
        with patch("model_pool.time.monotonic", return_value=4600.0):
            pool.expire()
        self.assertIsNone(pool.model)
        pool.models["one"].process.terminate.assert_called_once()

    def test_a_plain_stream_shortens_the_mercury_deadline_no_further_than_idle(self):
        pool = Pool([FakeModel("one")], idle=900, mercury_idle=3600)
        pool.model, pool.process = "one", pool.models["one"].process
        with patch("model_pool.time.monotonic", return_value=0.0):
            pool.touch(mercury=True)
            self.assertEqual(pool.deadline, 3600.0)
            pool.touch()
            self.assertEqual(pool.deadline, 3600.0)

    def test_a_pool_without_idle_never_unloads(self):
        pool = Pool([FakeModel("nano")], idle=None)
        pool.model, pool.process = "nano", pool.models["nano"].process
        with patch("model_pool.time.monotonic", return_value=10 ** 9.0):
            pool.expire()
        self.assertEqual(pool.model, "nano")
        pool.models["nano"].process.terminate.assert_not_called()

    def test_a_switch_waits_for_the_active_stream(self):
        pool = Pool([FakeModel("one"), FakeModel("two")], idle=None)
        pool.model, pool.process = "one", pool.models["one"].process
        order = []
        pool.lock.acquire()  # one stream is in flight
        done = threading.Event()

        def second():
            while not pool.lock.acquire(timeout=.01):
                order.append("waited")
            pool.ensure("two")
            order.append("switched")
            pool.lock.release()
            done.set()

        thread = threading.Thread(target=second)
        thread.start()
        time.sleep(.05)
        self.assertNotIn("switched", order)
        order.append("stream ended")
        pool.lock.release()
        self.assertTrue(done.wait(5))
        thread.join()
        self.assertLess(order.index("stream ended"), order.index("switched"))
        self.assertEqual(pool.model, "two")

    def test_only_one_model_stays_resident(self):
        first = FakeModel("one")
        stale = FakeModel("two", stop_argv=["docker", "stop", "two"])
        pool = Pool([first, stale, FakeModel("three")], idle=None)
        pool.model, pool.process = "one", first.process
        with patch("model_pool.subprocess.run") as run:
            pool.ensure("three")
        first.process.terminate.assert_called_once()
        run.assert_called_once_with(["docker", "stop", "two"], check=False,
                                    capture_output=True, timeout=1)
        self.assertEqual(pool.model, "three")

    def test_adopt_takes_over_a_surviving_backend(self):
        pool = Pool([FakeModel("one"), FakeModel("two")], idle=None)
        self.assertEqual(pool.adopt(), "one")
        self.assertEqual(pool.model, "one")

    def test_a_failed_load_leaves_nothing_resident(self):
        pool = Pool([FakeModel("one", running=False, ready=0)], idle=None)
        with self.assertRaises(RuntimeError):
            pool.ensure("one")
        self.assertIsNone(pool.model)
        self.assertTrue(pool.info["error"])


class PreloadTest(unittest.TestCase):
    def test_a_requested_model_becomes_resident_before_use(self):
        pool = Pool([FakeModel("one", running=False), FakeModel("two")], idle=None)
        pool.request("two")
        self.assertIsNone(pool.model)
        self.assertEqual(pool.status()["state"], "loading")
        self.assertEqual(pool.status()["loading"], "two")
        pool.service()
        self.assertEqual(pool.model, "two")
        self.assertEqual(pool.status()["state"], "ready")
        self.assertIsNone(pool.info["wanted"])

    def test_status_reports_the_load_in_progress(self):
        model = FakeModel("two", running=False)
        pool = Pool([model], idle=None)
        seen = []

        def progress():
            seen.append(pool.status()["state"])
            model.running = True

        pool.ensure("two", progress=progress)
        self.assertEqual(seen, ["loading"])
        self.assertEqual(pool.status()["resident"], "two")

    def test_a_live_stream_drops_a_pending_preload(self):
        pool = Pool([FakeModel("one"), FakeModel("two")], idle=None)
        pool.request("one")
        pool.cancel_requests()
        pool.service()
        self.assertIsNone(pool.model)

    def test_preloading_an_unknown_model_is_refused(self):
        pool = Pool([FakeModel("one")], idle=None)
        with self.assertRaises(KeyError):
            pool.request("missing")


class ModelConfigTest(unittest.TestCase):
    def test_the_backend_defaults_to_the_pool_and_the_port_expands(self):
        entry = Model({"id": "nano", "argv": ["llama", "--port", "{port}"]}, backend=18190)
        self.assertEqual(entry.backend, 18190)
        self.assertEqual(entry.argv, ["llama", "--port", "18190"])
        self.assertEqual(entry.ready, 120)

    def test_a_model_needs_a_backend_port(self):
        with self.assertRaises(ValueError):
            Model({"id": "x", "argv": ["x"]})

    def test_a_header_value_can_come_from_a_file(self):
        with tempfile.NamedTemporaryFile("w", delete=False) as handle:
            handle.write("secret\n")
        try:
            entry = Model({"id": "q", "backend": 1, "argv": ["q"],
                           "headers": {"Authorization": "Bearer @" + handle.name}})
        finally:
            os.unlink(handle.name)
        self.assertEqual(entry.headers, {"Authorization": "Bearer secret"})

    def test_a_readiness_budget_overrides_the_pool_default(self):
        entry = Model({"id": "q", "backend": 1, "argv": ["q"], "ready_seconds": 900}, readiness=120)
        self.assertEqual(entry.ready, 900)

    def test_a_real_model_reuses_its_process_even_when_not_probed(self):
        entry = Model({"id": "one", "backend": 2, "argv": ["one"]})
        pool = Pool([entry], idle=None)
        process = Mock(poll=Mock(return_value=None))
        pool.model, pool.process = "one", process
        pool.ensure("one")
        self.assertIs(pool.process, process)
        process.terminate.assert_not_called()


class PoolClientTest(unittest.TestCase):
    """The host-side client helpers: loopback-only, and they never raise."""

    def setUp(self):
        test = self
        self.requests = []
        self.bodies = []
        self.status_code = 200
        self.status_payload = {"object": "pool", "state": "ready", "resident": "one"}

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _reply(self, status, payload):
                body = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                test.requests.append(("GET", self.path))
                if self.path != "/v1/pool/status":   # a wrong path must fail loudly
                    return self._reply(404, {"error": "not found"})
                self._reply(test.status_code, test.status_payload)

            def do_POST(self):
                test.requests.append(("POST", self.path))
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length) or b"{}"
                if self.path != "/v1/pool/preload":
                    return self._reply(404, {"error": "not found"})
                test.bodies.append(json.loads(body))
                self._reply(202, {"object": "pool", "state": "loading"})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}/v1"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def test_only_a_loopback_base_url_names_a_pool_front(self):
        self.assertEqual(pool_endpoint("http://127.0.0.1:18084/v1/"), "http://127.0.0.1:18084/v1")
        self.assertEqual(pool_endpoint("http://localhost:18084/v1"), "http://localhost:18084/v1")
        self.assertIsNone(pool_endpoint("https://models.example.com/v1"))
        self.assertIsNone(pool_endpoint(None))

    def test_a_non_loopback_endpoint_is_never_probed(self):
        with patch("model_pool.urlopen") as probe:
            self.assertIsNone(pool_status("https://models.example.com/v1"))
            self.assertEqual(pool_preload("https://models.example.com/v1", "one", budget=0), "unsupported")
        probe.assert_not_called()

    def test_a_base_url_that_is_not_a_pool_is_unsupported(self):
        self.status_code = 404
        self.assertIsNone(pool_status(self.base))
        self.assertEqual(pool_preload(self.base, "one", budget=.3), "unsupported")
        self.assertEqual(self.requests, [("GET", "/v1/pool/status")] * 2)  # status, then preload's
        self.assertEqual(self.bodies, [])          # nothing was ever asked to load

    def test_a_ready_model_is_returned_without_asking_for_a_load(self):
        status = pool_preload(self.base, "one", budget=5)
        self.assertEqual(status["state"], "ready")
        self.assertEqual(status["resident"], "one")
        self.assertEqual(self.requests, [("GET", "/v1/pool/status")])
        self.assertEqual(self.bodies, [])

    def test_a_pool_that_never_becomes_ready_returns_its_last_status(self):
        self.status_payload = {"object": "pool", "state": "loading", "resident": None}
        status = pool_preload(self.base, "one", budget=.3, poll=.05)
        self.assertIsInstance(status, dict)
        self.assertEqual(status["state"], "loading")
        self.assertEqual(self.requests[:2], [("GET", "/v1/pool/status"),
                                             ("POST", "/v1/pool/preload")])
        self.assertEqual({path for _, path in self.requests}, {"/v1/pool/status", "/v1/pool/preload"})
        self.assertEqual(self.bodies, [{"model": "one"}])   # asked exactly once

    def test_a_zero_budget_starts_the_load_and_returns_at_once(self):
        self.status_payload = {"object": "pool", "state": "loading", "resident": None}
        status = pool_preload(self.base, "one", budget=0)
        self.assertEqual(status["state"], "loading")
        self.assertEqual(self.requests, [("GET", "/v1/pool/status"),
                                         ("POST", "/v1/pool/preload"),
                                         ("GET", "/v1/pool/status")])
        self.assertEqual(self.bodies, [{"model": "one"}])


if __name__ == "__main__":
    unittest.main()
