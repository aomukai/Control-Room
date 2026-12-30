"""Own one unrestricted ACP command and its private checkout in a work unit."""
import json
import os
import subprocess
import time

from acp_runtime import ACPConnection
from durable_work import publish
from local_work import locked


def clone(source, checkout, log):
    # Never share the index, object store, or a push target with the parent.
    subprocess.run(["git", "clone", "--no-local", "--single-branch", "--",
                    source, str(checkout)], check=True, stdout=log, stderr=log)
    subprocess.run(["git", "remote", "remove", "origin"], cwd=checkout, check=True)


def run(job, spec, log):
    checkout = job / "checkout"
    clone(spec["cwd"], checkout, log)
    os.chdir(checkout)  # dedicated worker process
    server = ACPConnection(spec["argv"], dict(os.environ))
    chunks = []
    session = None

    def dispatch(message):
        if "id" in message and "method" in message:
            # This detached command has no interactive permission broker.
            server.send(dict(id=message["id"], error=dict(code=-32601, message="Unavailable")))
        elif message.get("method") == "session/update":
            params = message["params"]
            if params.get("sessionId") != session:
                return
            update = params["update"]
            log.write(json.dumps(update).encode() + b"\n")
            log.flush()
            content = update.get("content") or {}
            if update.get("sessionUpdate") == "agent_message_chunk" and content.get("type") == "text":
                chunks.append(content["text"])

    try:
        init = server.call("initialize", dict(protocolVersion=1, clientCapabilities={}), dispatch)
        if init.get("protocolVersion") != 1:
            raise ValueError("Expected ACP v1.")
        session = server.call("session/new", dict(cwd=str(checkout), mcpServers=[]), dispatch)["sessionId"]
        prompt = spec["objective"]
        consumed = 0
        while True:
            chunks.clear()
            rpc = server.request("session/prompt", dict(sessionId=session,
                                 prompt=[dict(type="text", text=prompt)]))
            while True:
                message = server.receive()
                if message is None:
                    continue
                if "method" not in message and message.get("id") == rpc:
                    if message.get("result", {}).get("stopReason") != "end_turn":
                        raise RuntimeError("ACP prompt did not complete.")
                    break
                dispatch(message)
            with locked(job):
                path = job / f"message-{consumed:08}"
                if not path.exists():
                    publish(job / "result", dict(exit=0, finished=time.time(), answer="".join(chunks),
                                                  replies=consumed+1, session=session))
                    return
                prompt = json.loads(path.read_text())["text"]
                consumed += 1
    finally:
        server.close()
