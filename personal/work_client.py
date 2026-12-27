"""Transport only. Control Room owns the job scope and command launcher."""
import argparse
import json
import os
import socket


def main():
    parser = argparse.ArgumentParser()
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("list")
    run = actions.add_parser("start")
    run.add_argument("id")
    run.add_argument("description")
    run.add_argument("command", nargs="+")
    args = parser.parse_args()
    request = vars(args)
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
