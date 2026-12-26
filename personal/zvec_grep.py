"""The host's zvec-grep code-search MCP server, when its daemon is running.

zg (ripgrep + BM25 + vector search) runs as a shared loopback daemon. Both
runtime families reach it over HTTP — the same transport as ``mind_memory`` —
so this advertises one MCP server definition to the ACP and Codex launch paths.
"""

import os
import shutil
import socket


def mcp_server():
    """The zvec-grep hybrid code-search MCP server, if the daemon answers.

    The server is only advertised when the daemon actually accepts a TCP
    connect, so a stopped daemon never breaks session setup.
    """
    host = os.environ.get("CONTROL_ROOM_ZVEC_GREP_HOST", "127.0.0.1")
    try:
        port = int(os.environ.get("CONTROL_ROOM_ZVEC_GREP_PORT", "7999"))
    except ValueError:
        return None
    if not (0 < port < 65536) or shutil.which("zg") is None:
        return None
    try:
        with socket.create_connection((host, port), timeout=0.25):
            pass
    except OSError:
        return None
    return {"type": "http", "name": "zvec_grep", "url": f"http://{host}:{port}/mcp", "headers": []}
