"""Call a turn-scoped local memory tool from inside Oh My Pi's sandbox."""

import json
import os
import re
import sys
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


LOOKUP_TIMEOUT = 30


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def main():
    endpoint = os.environ.get("CONTROL_ROOM_RECALL_URL")
    if (not endpoint or not re.fullmatch(r"http://127\.0\.0\.1:[1-9][0-9]{0,4}/[a-zA-Z0-9_-]{43}", endpoint)
            or len(sys.argv) not in (2, 3) or sys.argv[1] not in ("recall", "inspect")):
        raise SystemExit("Use recall QUERY or inspect MEMORY_ID while memory access is enabled.")
    action = sys.argv[1]
    value = sys.argv[2] if len(sys.argv) == 3 else ""
    tool, field = ("recall", "query") if action == "recall" else ("inspect_memory", "id")
    request = Request(endpoint, json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": tool, "arguments": {field: value}},
    }).encode(), headers={"Content-Type": "application/json"})
    try:
        opener = build_opener(ProxyHandler({}), NoRedirect())
        with opener.open(request, timeout=LOOKUP_TIMEOUT) as response:
            result = json.loads(response.read(512 * 1024))["result"]
        for part in result["content"]:
            if part.get("type") == "text":
                # Oh My Pi shortens long individual shell-output lines. Keep
                # each result's ID and excerpt visible in an ordinary lookup.
                if result.get("isError"):
                    print(part["text"])
                else:
                    print(json.dumps(json.loads(part["text"]), indent=2, ensure_ascii=False))
        if result.get("isError"):
            raise SystemExit(1)
    except TimeoutError:
        raise SystemExit(f"Memory lookup timed out after {LOOKUP_TIMEOUT} seconds. The service may still be available.") from None
    except (OSError, ValueError, KeyError, TypeError):
        raise SystemExit("The requested memory lookup was unavailable.") from None


if __name__ == "__main__":
    main()
