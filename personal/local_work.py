"""A tool-free local inference job. Only its own worker owns the conversation."""
from contextlib import contextmanager
import json
import time


@contextmanager
def locked(job):
    import fcntl
    with (job / "lock").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def enqueue(job, token, text):
    from durable_work import publish
    import re
    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", token):
        raise ValueError("Choose a stable message ID.")
    if not isinstance(text, str) or not text.strip():
        raise ValueError("Enter a message.")
    with locked(job):
        messages = sorted(job.glob("message-*"))
        for path in messages:
            record = json.loads(path.read_text())
            if record["id"] == token:
                if record["text"] != text:
                    raise ValueError("Message ID already used.")
                return {"accepted": token}
        if (job / "result").exists():
            raise ValueError("This job already finished.")
        publish(job / f"message-{len(messages):08}", dict(id=token, text=text))
        return {"accepted": token}


def run(job, spec, log):
    from assistant_provider import loopback_base_url
    from durable_work import publish
    from memory_models import _chat_request
    from openai_provider import OpenAICompatible
    # native-work/<scope>/<id> lives below the private data root.
    endpoint, key = OpenAICompatible(job.parents[2]).agent_snapshot(spec["endpoint"])
    url = loopback_base_url(endpoint["baseUrl"])
    if url != spec["url"]:
        raise ValueError("Provider address changed.")
    history = [dict(role="user", content=spec["objective"])]
    consumed = 0
    while True:
        response = _chat_request(url, key, dict(model=spec["model"], messages=history,
                                 stream=False, max_tokens=spec["limit"]), effort=spec["effort"],
                                 timeout=900)
        choice = response["choices"][0]
        answer = choice["message"]["content"]
        if not isinstance(answer, str) or not answer.strip():
            raise ValueError("Empty model reply.")
        log.write(json.dumps(dict(answer=answer, finish=choice.get("finish_reason"))).encode()+b"\n")
        log.flush()
        history.append(dict(role="assistant", content=answer))
        # Serialize accepting another message with publication of the final answer.
        with locked(job):
            path = job / f"message-{consumed:08}"
            if not path.exists():
                publish(job / "result", dict(exit=0, finished=time.time(), answer=answer,
                                              finish=choice.get("finish_reason"), replies=consumed+1))
                return
            history.append(dict(role="user", content=json.loads(path.read_text())["text"]))
            consumed += 1
