"""Owner-private pairing for the loopback Control Room."""

from contextlib import closing
import hmac
from http.client import HTTPConnection, HTTPException
import os
import sys
from pathlib import Path
import re
import secrets
import sqlite3
import time

from memories import checked_database, checked_path

PAIRING_LIFETIME = 300
COOKIE_LIFETIME = 365 * 24 * 60 * 60
PAIR_TOKEN = re.compile(r"([0-9]{1,12})\.([a-zA-Z0-9_-]{32})\.([0-9a-f]{64})")
CHALLENGE = re.compile(r"[a-zA-Z0-9_-]{32}")
APP_ID = 0x43525031
_WINDOWS = sys.platform == "win32"
OPERATOR_ERROR = "Run ./service.py open on this computer to pair this browser."


def loopback_host(port):
    return "127.0.0.1" if port == 80 else f"127.0.0.1:{port}"


def pairing_path(root, *, create=False):
    root = checked_path(Path(root))
    info = root.stat()
    if not root.is_dir() or (not _WINDOWS and (info.st_uid != os.getuid() or info.st_mode & 0o077)):
        raise ValueError("The data directory must be private to its owner.")
    path = checked_database(root / "browser-pairing.sqlite3")
    if create and not path.exists():
        try:
            flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
            if not _WINDOWS:
                flags |= os.O_NOFOLLOW
            fd = os.open(path, flags, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
    info = path.stat(follow_symlinks=False)
    if not path.is_file() or (not _WINDOWS and (info.st_uid != os.getuid() or info.st_mode & 0o077)):
        raise ValueError("Browser pairing requires an owner-private state file.")
    return path


class Pairing:
    def __init__(self, path, key, port):
        self.path = path
        self._key = key
        self.port = port
        self.host = loopback_host(port)
        self.cookie_name = f"control_room_session_{port}"
        self.session = self.sign("browser-session", "")

    @classmethod
    def start(cls, root, port):
        path = pairing_path(root, create=True)
        with closing(sqlite3.connect(path)) as db, db:
            current = db.execute("PRAGMA application_id").fetchone()[0]
            if current not in (0, APP_ID):
                raise ValueError("The browser pairing file has an unexpected format.")
            db.execute("BEGIN IMMEDIATE")
            db.execute(f"PRAGMA application_id = {APP_ID}")
            db.execute("""CREATE TABLE IF NOT EXISTS pairing(
                id INTEGER PRIMARY KEY CHECK(id=1), key BLOB NOT NULL, port INTEGER NOT NULL
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS redeemed(
                nonce TEXT PRIMARY KEY, expires INTEGER NOT NULL
            )""")
            db.execute("INSERT OR IGNORE INTO pairing VALUES (1,?,?)", (secrets.token_bytes(32), port))
            db.execute("UPDATE pairing SET port=? WHERE id=1", (port,))
            db.execute("DELETE FROM redeemed WHERE expires<?", (int(time.time()),))
            key = db.execute("SELECT key FROM pairing WHERE id=1").fetchone()[0]
        return cls.checked(path, key, port)

    @classmethod
    def load(cls, root):
        path = pairing_path(root)
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            if db.execute("PRAGMA application_id").fetchone()[0] != APP_ID:
                raise ValueError("The browser pairing file has an unexpected format.")
            row = db.execute("SELECT key, port FROM pairing WHERE id=1").fetchone()
            if row is None:
                raise ValueError("No browser pairing state has been initialized.")
        return cls.checked(path, *row)

    @classmethod
    def checked(cls, path, key, port):
        if not isinstance(key, bytes) or len(key) != 32 or not 1 <= port <= 65535:
            raise ValueError("The browser pairing file has an unexpected format.")
        return cls(path, key, port)

    def sign(self, purpose, value):
        data = f"{purpose}:{self.host}:{value}".encode("ascii")
        return hmac.digest(self._key, data, "sha256").hex()

    def launch_url(self):
        expires = int(time.time()) + PAIRING_LIFETIME
        data = f"{expires}.{secrets.token_urlsafe(24)}"
        return f"http://{self.host}/open/{data}.{self.sign('launch', data)}"

    def redeem(self, token):
        match = PAIR_TOKEN.fullmatch(token)
        if not match:
            return False
        expires, nonce, proof = match.groups()
        now = int(time.time())
        if not now <= int(expires) <= now + PAIRING_LIFETIME:
            return False
        if not hmac.compare_digest(proof, self.sign("launch", f"{expires}.{nonce}")):
            return False
        with closing(sqlite3.connect(checked_database(self.path))) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM redeemed WHERE expires<?", (now,))
            change = db.execute("INSERT OR IGNORE INTO redeemed VALUES (?,?)", (nonce, expires))
            return change.rowcount == 1

    def verify_running(self, requested_port):
        if requested_port not in (0, self.port):
            raise ValueError("The configured port does not match the running Control Room.")
        nonce = secrets.token_urlsafe(24)
        connection = HTTPConnection("127.0.0.1", self.port, timeout=2)
        try:
            connection.request("GET", f"/pairing-status?nonce={nonce}")
            response = connection.getresponse()
            expected = self.sign("status", nonce).encode("ascii")
            if response.status != 200 or not hmac.compare_digest(response.read(65), expected):
                raise ValueError("The running listener did not match this data directory.")
        except (OSError, HTTPException) as error:
            raise ValueError("Control Room is not running on the configured port.") from error
        finally:
            connection.close()
