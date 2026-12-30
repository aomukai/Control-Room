"""Operator opt-in for a project mind to use the local Mercury stdio server."""
import json
from pathlib import Path
import re


def server_for(mind):
    """Use the dashboard's raw command and arguments, never workspace configuration."""
    if not isinstance(mind, str) or not re.fullmatch("[a-f0-9]{32}", mind):
        return None
    path = Path.home() / ".config/control-room/mercury-mcp" / (mind + ".json")
    try:
        entry = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    command = entry.get("command") if isinstance(entry, dict) else None
    args = entry.get("args") if isinstance(entry, dict) else None
    if not (isinstance(command, str) and Path(command).is_absolute()
            and isinstance(args, list) and len(args) == 4
            and args[:3] == ["-I", "-m", "mercury.mcp_server"]
            and isinstance(args[3], str) and Path(args[3]).is_absolute()):
        raise ValueError("Expected the raw Mercury MCP command and arguments in " + str(path))
    return {"name": "mercury", "command": command, "args": args, "env": []}


def native_worker(session):
    """Only the dedicated host's trusted native chat card can dispatch to a worker."""
    import os

    root = os.environ.get("CONTROL_ROOM_MERCURY_CHECKOUT")
    if not (root and session.native and session.card_cwd and session.card_chat
            and session.profile == "conversation" and session.recall_server is not None
            and session.mycelium == os.environ.get("CONTROL_ROOM_MERCURY_MIND")):
        return None
    checkout = Path(root)
    if not checkout.is_absolute():
        raise ValueError("Expected an absolute Mercury checkout")
    return checkout
