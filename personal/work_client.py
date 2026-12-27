"""Transport only. Control Room owns the job scope and command launcher."""
import argparse
import json
import os
import socket
import sys


def main():
    parser = argparse.ArgumentParser()
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("list")
    actions.add_parser("cards")
    actions.add_parser("helpers")
    actions.add_parser("result").add_argument("id")
    delegate = actions.add_parser("delegate")
    delegate.add_argument("id")
    delegate.add_argument("card")
    delegate.add_argument("objective")
    for action in ("read", "stop", "cancel", "steer", "send", "local"):
        subparser = actions.add_parser(action)
        subparser.add_argument("id")
        if action == "local":
            subparser.add_argument("card")
            subparser.add_argument("objective")
            subparser.add_argument("--file", action="append", default=[])
        if action == "send":
            subparser.add_argument("token")
        if action in ("send", "steer"):
            subparser.add_argument("text")
    acp = actions.add_parser("acp")
    acp.add_argument("id")
    acp.add_argument("objective")
    acp.add_argument("command", nargs="+")
    run = actions.add_parser("start")
    run.add_argument("id")
    run.add_argument("description")
    run.add_argument("command", nargs="+")
    args = parser.parse_args()
    request = vars(args)
    if args.action in ("delegate", "local", "acp") and args.objective == "-":
        request["objective"] = sys.stdin.read()
    if args.action == "start":
        request["cwd"] = os.getcwd()
    with socket.socket(socket.AF_UNIX) as client:
        client.connect(os.environ["CONTROL_ROOM_WORK_SOCKET"])
        client.sendall(json.dumps(request).encode() + b"\n")
        with client.makefile("rb") as stream:
            reply = json.loads(stream.readline())
    if "error" in reply:
        parser.exit(1, reply["error"] + "\n")
    print(json.dumps(reply["value"]))


if __name__ == "__main__":
    main()
