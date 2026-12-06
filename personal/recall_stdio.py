"""stdio transport for an ACP runtime that delegates MCP over subprocesses."""

import json
import os
import sys
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def main():
    endpoint = os.environ["CONTROL_ROOM_RECALL_URL"]
    opener = build_opener(ProxyHandler({}), NoRedirect())
    while line := sys.stdin.buffer.readline(16 * 1024 + 1):
        if len(line) > 16 * 1024 or not line.endswith(b"\n"):
            return
        request = Request(endpoint, line, headers={
            "Content-Type": "application/json", "Accept": "application/json, text/event-stream",
        })
        try:
            with opener.open(request, timeout=6) as response:
                if response.status == 202:
                    continue
                payload = json.load(response)
        except (OSError, ValueError):
            return
        print(json.dumps(payload, ensure_ascii=True), flush=True)


if __name__ == "__main__":
    main()
