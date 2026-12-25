"""Context for plan chat and configuration for native agent runtimes."""

import json
import re
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler

from hooks import env_count


# Match the composer's 2 MiB inline budget, including base64 padding.
MAX_INLINE_IMAGE_BASE64 = env_count("CONTROL_ROOM_CHAT_INLINE_IMAGE_BASE64",
                                    ((2 * 1024 * 1024 + 2) // 3) * 4)
_INLINE_IMAGE = re.compile(r"!\[[^\]\n]{0,256}\]\(data:(image/[A-Za-z0-9.+-]{1,120});base64,([A-Za-z0-9+/=]+)\)")


def _split_inline_images(text):
    images = []

    def lift(match):
        mime, data = match.groups()
        if len(data) > MAX_INLINE_IMAGE_BASE64 or (len(data) == MAX_INLINE_IMAGE_BASE64 and not data.endswith("=")):
            raise ValueError("Inline images may be at most 2 MiB.")
        images.append((mime, data))
        return f"[attached image: {mime}]"

    return _INLINE_IMAGE.sub(lift, text), images


MAX_MEMORIES = env_count("CONTROL_ROOM_CHAT_EXCERPT_COUNT", 12)
MAX_EXCERPT_CHARS = env_count("CONTROL_ROOM_CHAT_EXCERPT_CHARS", 2_000)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def loopback_base_url(base_url: str) -> str:
    invalid_url = "Choose a loopback server URL ending in /v1."
    if any(char.isspace() or ord(char) < 32 for char in base_url):
        raise ValueError(invalid_url)
    try:
        url = urlsplit(base_url)
        host = url.hostname
        port = url.port
    except ValueError:
        raise ValueError(invalid_url) from None
    if (
        url.scheme not in ("http", "https")
        or host not in ("localhost", "127.0.0.1", "::1")
        or url.username is not None
        or url.password is not None
        or "?" in base_url
        or "#" in base_url
        or url.path.rstrip("/") != "/v1"
        or port == 0
    ):
        raise ValueError(invalid_url)
    # Resolve localhost explicitly so the destination is always a loopback IP.
    address = {"localhost": "127.0.0.1", "127.0.0.1": "127.0.0.1", "::1": "[::1]"}[host]
    if port is not None:
        address = f"{address}:{port}"
    return f"{url.scheme}://{address}/v1"


def memory_excerpts(memories):
    excerpts = []
    for memory in memories[:MAX_MEMORIES]:
        text = memory["text"]
        excerpt = {
            "id": memory["id"][:256],
            "text": text[:MAX_EXCERPT_CHARS],
            "createdAt": memory["createdAt"][:128],
        }
        # A clipped excerpt is marked so a reader can tell "nothing more stored"
        # from "stored but truncated" -- the clip is otherwise silent.
        if len(text) > MAX_EXCERPT_CHARS:
            excerpt["text"] = excerpt["text"] + "\u2026"
            excerpt["truncated"] = True
        # The reader supplies the public origin of this sealed experience.
        if memory.get("provenance"):
            excerpt["provenance"] = memory["provenance"]
        excerpts.append(excerpt)
    return excerpts


def plan_user_message(question, memories):
    return {
        "type": "message", "role": "user",
        "content": json.dumps({"question": question, "recollections": memory_excerpts(memories)}, ensure_ascii=False),
    }
