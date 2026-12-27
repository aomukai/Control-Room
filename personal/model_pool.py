"""Loopback OpenAI-compatible front ends sharing one local inference process.

One pool process is the single authority for one GPU host's model residency: it
owns the backends, keeps **exactly one** model resident, and serialises inference
under one lock, so a model swap never interrupts an active stream. The pool also
answers a small residency API (``/v1/pool/status``, ``/v1/pool/preload``) that a
client can use to load a model *before* its turn, keeping model-load time out of
the client's inference timeout.

A model that must be loaded is waited for under a per-model readiness budget
(``readiness_seconds``); that wait is never an inference timeout. A streaming
request that finds its model unloaded is answered with SSE keepalives while the
model loads, so a streaming client's read timeout cannot fire during the load
either.

Configuration (JSON):

    {
      "aggregate": 18080,         # optional front that lists every model
      "backend": 18190,           # default backend port for models without one
      "idle_seconds": 900,        # omit or null to never unload the resident model
      "mercury_idle_seconds": 3600,
      "readiness_seconds": 120,   # default model-load budget
      "models": [
        {"id": "nano", "port": 18084, "backend": 18083,
         "argv": ["llama-server", "--port", "{port}"],
         "env": {"LD_LIBRARY_PATH": "/home/me/opt/cuda-libs"},
         "ready_seconds": 900}
      ]
    }

Per-model keys: ``id``; ``port`` (the model's own front); ``backend`` (defaults to
the pool's); ``argv`` (start command; ``{port}`` expands to the model's backend
port); ``env`` (extra child environment); ``stop`` (a command that retires a
backend the pool cannot terminate itself, e.g. a docker container); ``detach``
(the start command is a one-shot controller and readiness is probe-only);
``ready_seconds``; ``headers`` (added to every upstream request; ``@path`` inside
a value is replaced by that file's stripped contents); ``overrides`` (request-body
keys forced on every upstream request); ``aliases`` (further model ids this front
answers to and this backend may report under — one engine exposed under more than
one name).
"""
import argparse
from contextlib import ExitStack
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import threading
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

READINESS_SECONDS = 120
KEEPALIVE_SECONDS = 5
POLL_SECONDS = .2
# A cold local model may take minutes to load, so a client waits under this
# budget rather than inside its own inference timeout (CONTROL_ROOM_ROUTED_CHAT_TIMEOUT).
POOL_LOAD_SECONDS = 900
POOL_TIMEOUT = 5
# A pool only serves its residency API on the host that owns the GPU, so only a
# loopback base URL can be one of its fronts.
LOOPBACK_HOSTS = ("localhost", "::1")


# ---- client ----------------------------------------------------------------
# A host that points a card's endpoint at a pool uses these to keep model-load
# time out of its own inference timeouts: it asks the pool to make a model
# resident and waits for the residency API to report it ready before it sends the
# turn. None of them raise; a base URL that is not a pool front is reported
# ("unsupported"), never probed, so a card on any other endpoint is untouched.
# The front is an OpenAI base URL (``…/v1``), so the residency routes hang off it
# as ``/pool/status`` and ``/pool/preload``, beside ``/chat/completions``.

def pool_endpoint(base_url):
    """The pool base URL ``base_url`` names, or None when it is not a pool front."""
    if not isinstance(base_url, str):
        return None
    try:
        host = (urlsplit(base_url).hostname or "").lower()
    except ValueError:
        return None
    if host not in LOOPBACK_HOSTS and not host.startswith("127."):
        return None
    return base_url.rstrip("/")


def _pool_json(request, timeout=POOL_TIMEOUT):
    """Send one pool request and return its JSON object, or None on any failure."""
    try:
        with urlopen(request, timeout=timeout) as response:
            data = json.load(response)
    except HTTPError as error:
        error.close()
        return None
    except (OSError, ValueError, HTTPException):
        return None
    return data if isinstance(data, dict) else None


def pool_status(base_url):
    """The pool's residency status, or None when ``base_url`` is not a pool front."""
    front = pool_endpoint(base_url)
    if front is None:
        return None
    status = _pool_json(Request(front + "/pool/status", headers={"Accept": "application/json"}))
    return status if status and status.get("object") == "pool" else None


def pool_preload(base_url, model, budget=POOL_LOAD_SECONDS, poll=POLL_SECONDS):
    """Ask the pool behind ``base_url`` to make ``model`` resident, and wait for it.

    Returns the pool's status once it reports ``model`` ready, or ``"unsupported"``
    when ``base_url`` is not a pool front (or stops answering as one). ``budget`` is
    the pool's load budget, never an inference timeout; a budget of zero asks for
    the load and returns its first status without waiting, so a caller can start a
    load in one request and poll :func:`pool_status` in others. Never raises.
    """
    front = pool_endpoint(base_url)
    if front is None:
        return "unsupported"
    status = pool_status(front)
    if status is None:
        return "unsupported"
    if status.get("resident") == model:
        return status
    asked = _pool_json(Request(front + "/pool/preload", data=json.dumps({"model": model}).encode(),
                              headers={"Content-Type": "application/json", "Accept": "application/json"}))
    if asked is None:
        return "unsupported"
    deadline = time.monotonic() + max(budget, 0)
    while True:
        status = pool_status(front)
        if status is None:
            return "unsupported"
        if status.get("resident") == model and status.get("state") == "ready":
            return status
        if time.monotonic() >= deadline:
            return status
        time.sleep(poll)


def _expand(value):
    """``Bearer @/path/key`` → the file's contents inline; other values as-is."""
    if not isinstance(value, str) or "@" not in value:
        return value
    head, _, tail = value.partition("@")
    if not tail.startswith("/"):
        return value
    return head + Path(tail).read_text().strip()


def _terminate(process):
    process.terminate()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


class Model:
    """One model the pool can make resident: a front, a backend and how to start it."""

    def __init__(self, item, backend=None, readiness=READINESS_SECONDS):
        self.id = item["id"]
        self.front = item.get("port")
        self.backend = item.get("backend", backend)
        if self.backend is None:
            raise ValueError(f"{self.id}: no backend port")
        self.argv = [arg.replace("{port}", str(self.backend)) for arg in item["argv"]]
        self.env = item.get("env")
        self.stop_argv = item.get("stop")
        self.detach = bool(item.get("detach"))
        self.ready = float(item.get("ready_seconds", readiness))
        self.accept = {self.id, *item.get("aliases", ())}
        self.headers = {key: _expand(value) for key, value in item.get("headers", {}).items()}
        self.overrides = dict(item.get("overrides", {}))

    def probe(self):
        """True when this model answers on its backend port under one of its names."""
        conn = HTTPConnection("127.0.0.1", self.backend, timeout=1)
        try:
            conn.request("GET", "/v1/models", headers=self.headers)
            response = conn.getresponse()
            if response.status != 200:
                return False
            return any(item.get("id") in self.accept for item in json.load(response)["data"])
        except (OSError, HTTPException, ValueError, KeyError, TypeError):
            return False
        finally:
            conn.close()

    def start(self):
        """Launch the backend; return the child we own, or None for a detached one."""
        env = dict(os.environ, **self.env) if self.env else None
        if self.detach:
            subprocess.run(self.argv, check=False, timeout=120, stdin=subprocess.DEVNULL, env=env)
            return None
        # Refuse to send prompts to an unrelated listener on the backend port.
        with socket.socket() as check:
            check.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            check.bind(("127.0.0.1", self.backend))
        return subprocess.Popen(self.argv, stdin=subprocess.DEVNULL, env=env)


class Pool:
    """Single-residency owner of one GPU host's backends.

    ``idle`` is the residency TTL after the last stream; ``None`` keeps the
    resident model until another one is requested. A ``Mercury/``-agent stream
    extends the TTL to ``mercury_idle``.
    """

    def __init__(self, models, idle=None, mercury_idle=None):
        self.models = {model.id: model for model in models}
        self.idle = idle
        self.mercury_idle = mercury_idle if mercury_idle is not None else idle
        self.lock = threading.Lock()
        self.process = None
        self.model = None
        self.deadline = 0.0
        self.info = {"wanted": None, "loading": None, "started": 0.0, "error": None}
        self.requests = threading.Lock()

    # ---- state ---------------------------------------------------------------
    def alive(self, model_id):
        model = self.models.get(model_id)
        if model is None:
            return False
        if self.process is not None and model_id == self.model:
            return self.process.poll() is None
        return model.probe()

    def resident(self, model_id):
        return self.model == model_id and self.alive(model_id)

    def adopt(self):
        """Take ownership of a backend that survived a previous pool process."""
        for model in self.models.values():
            if model.probe():
                self.model = model.id
                self.deadline = self._expiry()
                return model.id
        return None

    def status(self):
        resident = self.model if self.model and self.alive(self.model) else None
        # A preload only becomes a load on the service tick; report it as one at
        # once, so a client that just asked for a model never sees it as ready.
        wanted = self.info["wanted"] if self.info["wanted"] != resident else None
        loading = self.info["loading"] or wanted
        return {
            "object": "pool",
            "state": "loading" if loading else ("ready" if resident else "idle"),
            "resident": resident,
            "loading": loading,
            "loading_seconds": round(time.monotonic() - self.info["started"], 1)
                              if self.info["loading"] else None,
            "error": self.info["error"],
            "models": sorted(self.models),
            "idle_seconds": self.idle,
        }

    def _expiry(self):
        return 0.0 if self.idle is None else time.monotonic() + self.idle

    # ---- residency -----------------------------------------------------------
    def stop(self):
        """Unload the resident model; run the retire command when the pool cannot end it."""
        model = self.models.get(self.model)
        process, self.process, self.model = self.process, None, None
        self.deadline = 0.0
        self.info["error"] = None
        if process is not None:
            _terminate(process)
        if model is not None and model.stop_argv and (process is None or model.probe()):
            subprocess.run(model.stop_argv, check=False, capture_output=True, timeout=model.ready)

    def ensure(self, model_id, progress=None):
        """Make ``model_id`` the resident model. Called with ``self.lock`` held."""
        model = self.models[model_id]
        if self.model is None:
            self.adopt()
        if self.resident(model_id):
            return
        self.stop()
        # Exactly one model resident: retire anything else still answering.
        for other in self.models.values():
            if other.id != model_id and other.stop_argv and other.probe():
                subprocess.run(other.stop_argv, check=False, capture_output=True, timeout=other.ready)
        self.info.update(loading=model_id, started=time.monotonic(), error=None)
        try:
            self.process = model.start()
            deadline = time.monotonic() + model.ready
            while time.monotonic() < deadline:
                if progress is not None:
                    progress()
                if self.process is not None and self.process.poll() is not None:
                    break
                if model.probe():
                    self.model = model_id
                    self.deadline = self._expiry()
                    return
                time.sleep(POLL_SECONDS)
            self.stop()
            raise RuntimeError(f"{model_id} did not become ready")
        except RuntimeError:
            self.info["error"] = f"{model_id} did not become ready"
            raise
        finally:
            self.info["loading"] = None

    def request(self, model_id):
        """Ask, without blocking, for a model to become resident before it is used."""
        if model_id not in self.models:
            raise KeyError(model_id)
        if self.resident(model_id):
            return
        with self.requests:
            self.info["wanted"] = model_id

    def cancel_requests(self):
        """A live stream's own model becomes the resident; drop a pending wish."""
        with self.requests:
            self.info["wanted"] = None

    def service(self):
        """One residency tick: honour a pending preload, then expire an idle model."""
        with self.requests:
            wanted = self.info["wanted"] if self.model != self.info["wanted"] else None
            if wanted is None:
                self.info["wanted"] = None
        if wanted is not None and self.lock.acquire(blocking=False):
            try:
                with self.requests:
                    if self.info["wanted"] != wanted:
                        return
                    self.info["wanted"] = None
                self.ensure(wanted)
            except (RuntimeError, OSError):
                pass
            finally:
                self.lock.release()
        self.expire()

    def expire(self):
        if self.idle is None or self.model is None:
            return
        if self.lock.acquire(blocking=False):
            try:
                if time.monotonic() >= self.deadline:
                    self.stop()
            finally:
                self.lock.release()

    def touch(self, mercury=False):
        """Extend the residency TTL after a stream (see ``idle``/``mercury_idle``)."""
        if self.idle is None:
            return
        ttl = self.mercury_idle if mercury else self.idle
        if ttl is None:
            ttl = self.idle
        self.deadline = max(self.deadline, time.monotonic() + ttl)


class Gateway(BaseHTTPRequestHandler):
    """One front: a fixed model's endpoint, or the aggregate model menu."""

    def log_message(self, *args):
        pass

    def _json(self, status, payload):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _chunk(self, payload):
        self.wfile.write(b"%x\r\n" % len(payload) + payload + b"\r\n")
        self.wfile.flush()

    def do_GET(self):
        if self.headers.get("Origin"):
            return self.send_error(404)
        pool = self.server.pool
        if self.path == "/v1/pool/status":
            return self._json(200, pool.status())
        if self.path != "/v1/models":
            return self.send_error(404)
        ids = [self.server.model] if self.server.model else sorted(pool.models)
        self._json(200, {"object": "list", "data": [{"object": "model", "id": i} for i in ids]})

    def do_POST(self):
        if self.headers.get("Origin") or self.path not in (
                "/v1/chat/completions", "/v1/completions", "/v1/responses", "/v1/pool/preload"):
            return self.send_error(404)
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if self.headers.get("Transfer-Encoding") or not 0 < size <= 64 * 1024**2:
                return self.send_error(413)
            body = self.rfile.read(size)
            data = json.loads(body)
            if not isinstance(data, dict):
                raise ValueError
        except ValueError:
            return self.send_error(400)
        pool = self.server.pool
        if self.path == "/v1/pool/preload":
            if data.get("model") not in pool.models:
                return self.send_error(400, "Unknown model")
            pool.request(data["model"])
            return self._json(202, pool.status())
        model = self.server.model or data.get("model")
        if model not in pool.models:
            return self.send_error(400, "Wrong model for this endpoint")
        entry = pool.models[model]
        if self.server.model and data.get("model") not in entry.accept:
            return self.send_error(400, "Wrong model for this endpoint")
        data.update(entry.overrides)
        headers = {"Content-Type": "application/json"}
        headers.update(entry.headers)
        if "Authorization" not in headers and self.headers.get("Authorization"):
            headers["Authorization"] = self.headers["Authorization"]
        # A cold model behind a streaming request is answered with SSE keepalives
        # so the load cannot trip the client's read timeout.
        early = bool(data.get("stream")) and not pool.resident(model)
        if early:
            self.wfile.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                             b"Cache-Control: no-cache\r\nTransfer-Encoding: chunked\r\n\r\n")
            self.wfile.flush()
        last = [time.monotonic()]

        def progress():
            if time.monotonic() - last[0] >= KEEPALIVE_SECONDS:
                last[0] = time.monotonic()
                try:
                    self._chunk(b": keepalive\n\n")
                except OSError:
                    pass

        while not pool.lock.acquire(timeout=1):
            if early:
                progress()
        sent = early
        conn = None
        try:
            pool.cancel_requests()
            pool.ensure(model, progress=progress if early else None)
            conn = HTTPConnection("127.0.0.1", entry.backend, timeout=1800)
            conn.request("POST", self.path, json.dumps(data).encode(), headers)
            response = conn.getresponse()
            if early:
                while chunk := response.read1(65536):
                    self._chunk(chunk)
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            else:
                self.send_response(response.status)
                self.send_header("Content-Type", response.getheader("Content-Type", "application/json"))
                self.end_headers()
                sent = True
                while chunk := response.read1(65536):
                    self.wfile.write(chunk)
        except (OSError, HTTPException, RuntimeError):
            if early:
                try:
                    self._chunk(b'data: {"error": {"message": "Local model unavailable"}}\n\n')
                    self._chunk(b"data: [DONE]\n\n")
                    self.wfile.write(b"0\r\n\r\n")
                except OSError:
                    pass
            elif not sent:
                self.send_error(503, "Local model unavailable")
        finally:
            if conn is not None:
                conn.close()
            self.close_connection = True
            pool.touch(mercury=self.headers.get("User-Agent", "").startswith("Mercury/"))
            pool.lock.release()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("config", type=Path)
    args = parser.parse_args()
    config = json.loads(args.config.read_text())
    readiness = config.get("readiness_seconds", READINESS_SECONDS)
    pool = Pool([Model(item, config.get("backend"), readiness) for item in config["models"]],
                config.get("idle_seconds"), config.get("mercury_idle_seconds"))
    fronts = [(item["port"], item["id"]) for item in config["models"] if item.get("port")]
    if config.get("aggregate") is not None:
        fronts.append((config["aggregate"], None))
    stopped = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stopped.set())
    with ExitStack() as cleanup:
        cleanup.callback(pool.stop)
        for port, model in fronts:
            server = cleanup.enter_context(ThreadingHTTPServer(("127.0.0.1", port), Gateway))
            server.model = model
            server.pool = pool
            threading.Thread(target=server.serve_forever, daemon=True).start()
            cleanup.callback(server.shutdown)
        pool.adopt()
        while not stopped.wait(1):
            pool.service()


if __name__ == "__main__":
    main()
