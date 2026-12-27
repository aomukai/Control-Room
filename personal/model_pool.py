"""Loopback OpenAI-compatible front ends sharing one local inference process."""
import argparse
from contextlib import ExitStack
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import signal
import socket
import subprocess
import threading
import time


class Pool:
    def __init__(self, port, idle):
        self.port = port
        self.idle = idle
        self.lock = threading.Lock()
        self.process = None
        self.model = None
        self.last = 0

    def stop(self):
        if self.process is not None:
            self.process.terminate()
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
            self.process = self.model = None

    def expire(self):
        if self.lock.acquire(blocking=False):
            try:
                if time.monotonic() - self.last >= self.idle:
                    self.stop()
            finally:
                self.lock.release()

    def load(self, model, argv):
        if self.process is not None and self.model == model and self.process.poll() is None:
            return
        self.stop()
        # Refuse to send prompts to an unrelated listener on the backend port.
        with socket.socket() as check:
            check.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            check.bind(("127.0.0.1", self.port))
        self.process = subprocess.Popen(argv, stdin=subprocess.DEVNULL)
        deadline = time.monotonic() + 120
        while self.process.poll() is None and time.monotonic() < deadline:
            conn = HTTPConnection("127.0.0.1", self.port, timeout=1)
            try:
                conn.request("GET", "/v1/models")
                response = conn.getresponse()
                if response.status == 200 and any(
                        item.get("id") == model for item in json.load(response)["data"]):
                    self.model = model
                    return
            except (OSError, HTTPException, ValueError, KeyError):
                pass
            finally:
                conn.close()
            time.sleep(.2)
        self.stop()
        raise RuntimeError("Model did not become ready")


class Gateway(BaseHTTPRequestHandler):
    # One inference at a time. Keep the lock until the last streaming byte.
    def do_GET(self):
        if self.path != "/v1/models" or self.headers.get("Origin"):
            return self.send_error(404)
        body = json.dumps({"object": "list", "data": [
            {"object": "model", "id": self.server.model}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if self.headers.get("Origin") or self.path not in (
                "/v1/chat/completions", "/v1/completions", "/v1/responses"):
            return self.send_error(404)
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if self.headers.get("Transfer-Encoding") or not 0 < size <= 64 * 1024**2:
                return self.send_error(413)
            body = self.rfile.read(size)
            data = json.loads(body)
            if not isinstance(data, dict) or data.get("model") != self.server.model:
                return self.send_error(400, "Wrong model for this endpoint")
        except ValueError:
            return self.send_error(400)
        pool = self.server.pool
        with pool.lock:
            conn = HTTPConnection("127.0.0.1", pool.port, timeout=1800)
            sent = False
            try:
                pool.load(self.server.model, self.server.argv)
                conn.request("POST", self.path, body, {"Content-Type": "application/json"})
                response = conn.getresponse()
                self.send_response(response.status)
                self.send_header("Content-Type", response.getheader("Content-Type", "application/json"))
                self.end_headers()
                sent = True
                while chunk := response.read1(65536):
                    self.wfile.write(chunk)
            except (OSError, HTTPException, RuntimeError):
                if not sent:
                    self.send_error(503, "Local model unavailable")
            finally:
                conn.close()
                pool.last = time.monotonic()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("config", type=Path)
    args = parser.parse_args()
    config = json.loads(args.config.read_text())
    pool = Pool(config["backend"], config.get("idle_seconds", 900))
    stopped = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stopped.set())
    with ExitStack() as cleanup:
        cleanup.callback(pool.stop)
        for item in config["models"]:
            server = cleanup.enter_context(ThreadingHTTPServer(("127.0.0.1", item["port"]), Gateway))
            server.model = item["id"]
            server.pool = pool
            server.argv = [arg.replace("{port}", str(pool.port)) for arg in item["argv"]]
            threading.Thread(target=server.serve_forever, daemon=True).start()
            cleanup.callback(server.shutdown)
        while not stopped.wait(1):
            pool.expire()


if __name__ == "__main__":
    main()
