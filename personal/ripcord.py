"""Submit an IDE handoff using only the current turn's loopback capability."""

import argparse
from http.client import HTTPConnection, HTTPException
import json
import os
import sys
import re


def main():
    mode = (sys.argv[1] if len(sys.argv) == 2 and sys.argv[1] in ("--context-status", "--time-left")
            else None)
    checking = mode is not None
    tool = "context_status" if mode == "--context-status" else "time_left" if mode == "--time-left" else "ripcord"
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--objective", required=True)
    parser.add_argument("--verified", required=True)
    parser.add_argument("--outstanding", default="")
    parser.add_argument("--next-action", required=True)
    parser.add_argument("--blockers", default="")
    parser.add_argument("--ask-user", default=argparse.SUPPRESS, help="Display these questions and wait for a reply")
    parser.add_argument("--continuation", choices=("resume", "wait"), default=argparse.SUPPRESS)
    parser.add_argument("--restart", action="store_true")
    fields = {} if checking else vars(parser.parse_args())
    if fields.pop("restart", False):
        tool = "restart_control_room"
    match = re.fullmatch(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})(/[a-zA-Z0-9_-]{43})",
                         os.environ.get("CONTROL_ROOM_RECALL_URL", ""))
    if not match or int(match[1]) > 65535:
        raise SystemExit("Ripcord is unavailable outside an enabled IDE turn.")
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": tool, "arguments": fields}})
    # Direct loopback only: never proxy or follow redirects with the capability.
    connection = HTTPConnection("127.0.0.1", int(match[1]), timeout=30)
    try:
        try:
            connection.request("POST", match[2], body, {"Content-Type": "application/json"})
            response = connection.getresponse()
        except (HTTPException, OSError):
            # Never reached the endpoint: a transport failure, not a refusal.
            raise SystemExit(f"Could not reach the ripcord endpoint on 127.0.0.1:{match[1]}.") from None
        if response.status != 200:
            try:
                excerpt = " ".join(response.read(512).decode("utf-8", "replace").split())[:200]
            except (HTTPException, OSError):
                excerpt = ""
            raise SystemExit(f"The ripcord endpoint rejected the handoff (HTTP {response.status})."
                             + (f" {excerpt}" if excerpt else ""))
        try:
            payload = response.read(512 * 1024)
        except (HTTPException, OSError):
            raise SystemExit("The ripcord endpoint reply was cut short.") from None
        try:
            result = json.loads(payload)["result"]
            text = result["content"][0]["text"]
        except (ValueError, KeyError, IndexError, TypeError):
            raise SystemExit("The ripcord endpoint returned an unreadable response.") from None
        if result.get("isError"):
            raise SystemExit(text)
        print(text)
    finally:
        connection.close()


if __name__ == "__main__":
    main()
