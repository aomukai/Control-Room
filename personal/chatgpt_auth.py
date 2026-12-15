"""Local OAuth client for Sign in with ChatGPT plan usage."""

import base64
from copy import deepcopy
from dataclasses import dataclass
from hashlib import sha256
from html import escape
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
import sys
from pathlib import Path
import re
import secrets
import shutil
import stat
import subprocess
from tempfile import TemporaryDirectory, mkstemp
import threading
import time
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import uuid4

from memories import InputError

ISSUER = "https://auth.openai.com"
AUTHORIZE = ISSUER + "/api/accounts/authorize"
TOKEN = ISSUER + "/api/accounts/oauth/token"
DISCOVERY = ISSUER + "/.well-known/openid-configuration"
JWKS = ISSUER + "/.well-known/jwks.json"
RESOURCE = "https://api.openai.com/v1"
MANAGE = "https://chatgpt.com/settings/usage"
DYNAMIC = "dynamic_agent_client"
APP_NAME = "Control Room"
CALLBACK = "/auth/callback"
SCOPES = "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct"
PLAN_SCOPE = "chatgpt.tokens.use.direct"
TOKEN_FIELDS = ("access_token", "refresh_token", "id_token", "scopes", "expires_at", "earliest_refresh_at")
INVALID_REFRESH = {
    "invalid_grant", "invalid_refresh_token", "token_expired",
    "refresh_token_expired", "refresh_token_invalidated", "refresh_token_reused",
}
ROUTE = re.compile(r"/api/chatgpt-auth/(status|start|disconnect)")
CLIENT_ID = re.compile(r"[A-Za-z0-9._~-]{1,256}")
BASE64URL = re.compile(r"[A-Za-z0-9_-]+")
BEARER = re.compile(r"[A-Za-z0-9._~+/-]{1,32000}={0,2}")
ACCOUNT_ID = re.compile(r"[a-f0-9]{64}")
MAX_FILE = 2_000_000
MAX_HTTP = 1_000_000
MAX_ACCOUNTS = 16
SIGNIN_SECONDS = 300
UNAVAILABLE = "ChatGPT sign-in is temporarily unavailable. Try again."
IDENTITY_ERROR = "The identity returned by ChatGPT could not be verified. Try signing in again."
REAUTHORIZE = "Reconnect your ChatGPT account to use your plan."
GRANT_REQUIRED = "Enable ChatGPT plan usage for the selected account before sending a request."


class ChatGPTAuthError(RuntimeError):
    """Safe to show to the local operator."""


class _OAuthError(ChatGPTAuthError):
    def __init__(self, status, code):
        super().__init__(UNAVAILABLE)
        self.status = status
        self.code = code if isinstance(code, str) else None


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _b64(value):
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _decode(value, limit=32_000):
    if not isinstance(value, str) or len(value) > limit or not BASE64URL.fullmatch(value):
        raise ValueError("Invalid base64url.")
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def _json(raw):
    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("Duplicate data fields.")
        return result

    result = json.loads(raw, object_pairs_hook=unique)
    if not isinstance(result, dict):
        raise ValueError("Expected a JSON object.")
    return result


def _request(url, form=None, *, expect_json=True):
    request = Request(
        url, data=urlencode(form).encode("ascii") if form is not None else None,
        headers={"Content-Type": "application/x-www-form-urlencoded"} if form is not None else {},
    )
    try:
        with build_opener(ProxyHandler({}), _NoRedirect()).open(request, timeout=8) as response:
            raw = response.read(MAX_HTTP + 1)
            if response.status != 200 or len(raw) > MAX_HTTP:
                raise ChatGPTAuthError(UNAVAILABLE)
            return _json(raw) if expect_json else None
    except HTTPError as error:
        try:
            with error:
                code = _json(error.read(16_000)).get("error")
        except (ValueError, OSError, RecursionError):
            code = None
        raise _OAuthError(error.code, code) from None
    except (ValueError, OSError, RecursionError):
        raise ChatGPTAuthError(UNAVAILABLE) from None


def _der(tag, data):
    size = len(data)
    length = bytes([size]) if size < 128 else size.to_bytes((size.bit_length() + 7) // 8, "big")
    if size >= 128:
        length = bytes([0x80 | len(length)]) + length
    return bytes([tag]) + length + data


def _integer(data):
    number = data.lstrip(b"\0")
    if not number:
        return _der(2, b"\0")
    return _der(2, (b"\0" if number[0] & 0x80 else b"") + number)


def _verify_signature(key, signed, signature, openssl):
    modulus, exponent = _decode(key.get("n"), 1400), _decode(key.get("e"), 16)
    if not 256 <= len(modulus) <= 1024 or not 3 <= int.from_bytes(exponent, "big") <= 2**32 - 1:
        raise ValueError("Invalid RSA public key.")
    rsa = _der(0x30, _integer(modulus) + _integer(exponent))
    pem = b"-----BEGIN RSA PUBLIC KEY-----\n" + base64.encodebytes(rsa) + b"-----END RSA PUBLIC KEY-----\n"
    with TemporaryDirectory(prefix="control-room-jwks-") as directory:
        public, sig = Path(directory) / "public.pem", Path(directory) / "signature"
        public.write_bytes(pem)
        sig.write_bytes(signature)
        checked = subprocess.run(
            [openssl, "dgst", "-sha256", "-verify", str(public), "-signature", str(sig)],
            input=signed, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=5, check=False, env={"PATH": "/usr/bin:/bin", "LANG": "C"},
        )
    if checked.returncode != 0:
        raise ValueError("Signature verification failed.")


def _verify_identity(token, client_id, nonce, openssl):
    try:
        if not isinstance(token, str) or len(token) > 32_000:
            raise ValueError("Invalid identity token.")
        header, claims, sig = token.split(".")
        info = _json(_decode(header, 4000))
        kid = info.get("kid")
        if info.get("alg") != "RS256" or not isinstance(kid, str) or not kid or info.get("crit"):
            raise ValueError("Invalid JWT header.")
        keys = _request(JWKS).get("keys")
        if not isinstance(keys, list):
            raise ValueError("Invalid trusted JWKS.")
        matched = [key for key in keys if isinstance(key, dict) and key.get("kid") == kid
                   and key.get("kty") == "RSA" and key.get("use", "sig") == "sig"
                   and key.get("alg", "RS256") == "RS256"]
        if len(matched) != 1:
            raise ValueError("Ambiguous or unknown signing key.")
        _verify_signature(matched[0], (header + "." + claims).encode("ascii"), _decode(sig, 1500), openssl)
        identity = _json(_decode(claims))
        audience = identity.get("aud")
        if (not (audience == client_id or (isinstance(audience, list) and client_id in audience))
                or (isinstance(audience, list) and len(audience) > 1 and identity.get("azp") != client_id)
                or identity.get("azp", client_id) != client_id or identity.get("iss") != ISSUER):
            raise ValueError("Invalid audience or issuer.")
        now = time.time()
        expires, issued = identity.get("exp"), identity.get("iat")
        not_before = identity.get("nbf", issued)
        if not all(type(value) is int for value in (expires, issued, not_before)):
            raise ValueError("JWT timing claims are absent.")
        if expires <= now or issued > now + 30 or not_before > now + 30:
            raise ValueError("Identity token has expired or is not valid yet.")
        received_nonce = identity.get("nonce")
        if not isinstance(received_nonce, str) or not secrets.compare_digest(received_nonce.encode(), nonce.encode()):
            raise ValueError("Nonce mismatch.")
        subject = identity.get("sub")
        if not isinstance(subject, str) or not subject.strip() or len(subject) > 256:
            raise ValueError("Invalid subject.")
        return identity
    except (ValueError, OSError, subprocess.SubprocessError, RecursionError):
        raise ChatGPTAuthError(IDENTITY_ERROR) from None


def _token_response(data, *, refreshing=False):
    access, refresh, identity = (data.get(key) for key in ("access_token", "refresh_token", "id_token"))
    scopes, token_type, lifetime = (data.get(key) for key in ("scope", "token_type", "expires_in"))
    if (
        not isinstance(access, str) or not BEARER.fullmatch(access)
        or not isinstance(scopes, str) or len(scopes) > 4096
        or not isinstance(token_type, str) or token_type.lower() != "bearer"
        or type(lifetime) is not int or not 0 < lifetime <= 86_400
    ):
        raise ChatGPTAuthError("ChatGPT returned unusable credentials. Reconnect your account.")
    scope_set = set(scopes.split())
    if (refreshing or "offline_access" in scope_set) and (
        not isinstance(refresh, str) or not refresh or len(refresh) > 32_000 or not refresh.isascii()
    ):
        raise ChatGPTAuthError("ChatGPT did not return a renewable session. Reconnect your account.")
    now = time.time()
    earliest = data.get("earliest_refresh_at")
    return {
        "access_token": access, "refresh_token": refresh if isinstance(refresh, str) else None,
        "id_token": identity, "scopes": sorted(scope_set), "expires_at": now + lifetime,
        "earliest_refresh_at": earliest if type(earliest) is int and now < earliest < now + lifetime else now,
    }


class _CallbackHandler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(2)
        super().setup()

    def log_message(self, *args):
        pass  # The URL can contain a one-use authorization code.

    def do_GET(self):
        try:
            path = urlsplit(self.path)
        except ValueError:
            self.result(400, "Invalid sign-in response.")
            return
        expected_host = f"127.0.0.1:{self.server.server_port}"
        if (path.scheme or path.netloc or path.path != CALLBACK
                or self.headers.get_all("Host") != [expected_host] or len(path.query) > 16_000):
            self.result(404, "Sign-in callback unavailable.")
            return
        try:
            values = parse_qs(path.query, max_num_fields=16, keep_blank_values=True,
                              strict_parsing=True, errors="strict")
            if any(len(parts) != 1 for parts in values.values()):
                raise ValueError("Duplicate parameter.")
        except ValueError:
            self.result(400, "Invalid sign-in response.")
            return
        status, message = self.server.auth._callback(self.server.attempt, {k: v[0] for k, v in values.items()})
        self.result(status, message)

    def result(self, status, message):
        mind = self.server.auth.mind() if self.server.auth.mind else None
        label = escape(mind["name"]) if mind else "your personal AI"
        page = (f"<!doctype html><html lang=en><meta charset=utf-8><title>{label} · Sign in</title>"
                f"<h1>{escape(message)}</h1><p>You can return to {label}.</p></html>").encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(page)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(page)


@dataclass
class _Attempt:
    server: HTTPServer
    state: str
    nonce: str
    verifier: str
    redirect: str
    client_id: str
    account_id: str | None
    deadline: float
    claimed: bool = False


class ChatGPTAuth:
    def __init__(self, data_root, *, mind=None):
        self.mind = mind
        self.path = Path(data_root) / "chatgpt-auth.json"
        self._lock = threading.RLock()
        self._attempt = None
        self._worker = None
        self._closed = False
        self._error = None
        self._openssl = shutil.which("openssl", path="/usr/bin:/bin")
        self._data = self._load()

    def _load(self):
        windows = sys.platform == "win32"
        try:
            if windows:
                if stat.S_ISLNK(os.lstat(self.path).st_mode):
                    raise ValueError("The credential file is not private.")
                flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
            else:
                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            with os.fdopen(os.open(self.path, flags), "rb") as file:
                info = os.fstat(file.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                        or (not windows and (info.st_mode & 0o077 or info.st_uid != os.geteuid()))):
                    raise ValueError("The credential file is not private.")
                raw = file.read(MAX_FILE + 1)
                if len(raw) > MAX_FILE:
                    raise ValueError("The credential file is too large.")
                result = _json(raw)
                if result.get("version") != 1 or not isinstance(result.get("profiles"), dict):
                    raise ValueError("Unsupported credential file.")
                return result
        except FileNotFoundError:
            return {"version": 1, "host_id": "urn:uuid:" + str(uuid4()), "active": None,
                    "profiles": {}, "pending_client": None}
        except (OSError, ValueError, RecursionError):
            raise ChatGPTAuthError("Could not read the private ChatGPT connection file.") from None

    def _save(self, data):
        file_path = None
        try:
            fd, file_path = mkstemp(prefix=".chatgpt-auth-", dir=self.path.parent)
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                json.dump(data, file, ensure_ascii=True, separators=(",", ":"))
                file.flush()
                os.fsync(file.fileno())
            os.replace(file_path, self.path)
        except (OSError, ValueError):
            raise ChatGPTAuthError("Could not save the private ChatGPT connection file.") from None
        finally:
            if file_path is not None:
                Path(file_path).unlink(missing_ok=True)
        self._data = data

    @staticmethod
    def _account(account_id, profile):
        connected = bool(profile.get("access_token") and (
            profile.get("refresh_token") or profile.get("expires_at", 0) > time.time()
        ))
        return {
            "id": account_id, "email": profile.get("email"), "name": profile.get("name"),
            "connected": connected, "planUsage": connected and PLAN_SCOPE in profile.get("scopes", ()),
        }

    def status(self):
        with self._lock:
            accounts = {key: self._account(key, p) for key, p in self._data["profiles"].items()}
            account = accounts.get(self._data["active"])
            connected = bool(account and account["connected"])
            return {
                "state": "connecting" if self._attempt else ("connected" if connected else "disconnected"),
                "planUsage": bool(connected and account["planUsage"]),
                "account": account if connected else None,
                "accounts": list(accounts.values()),
                "error": self._error, "manageUrl": MANAGE,
            }

    def start(self, *, account_id=None, add=False, reconsent=False):
        if account_id is not None and (not isinstance(account_id, str) or not ACCOUNT_ID.fullmatch(account_id)):
            raise InputError("Choose a saved ChatGPT account.")
        if type(add) is not bool or type(reconsent) is not bool or (add and (account_id or reconsent)):
            raise InputError("Choose a saved ChatGPT account or add another account.")
        with self._lock:
            if self._closed:
                raise ChatGPTAuthError("The app is shutting down.")
            if self._attempt:
                raise ChatGPTAuthError("A ChatGPT sign-in is already in progress. Cancel it or wait for it to finish.")
            if not self._openssl:
                raise ChatGPTAuthError("Install OpenSSL to verify ChatGPT sign-in.")
            data = self._data
            profiles = data["profiles"]
            selected = None if add else (account_id or data["active"] or next(iter(profiles), None))
            profile = profiles.get(selected)
            if account_id and profile is None or reconsent and profile is None:
                raise InputError("Choose a saved ChatGPT account.")
            if not profile and len(profiles) >= MAX_ACCOUNTS:
                raise ChatGPTAuthError("The maximum number of ChatGPT registrations has been reached.")
            client = profile["client_id"] if profile else (data["pending_client"] or DYNAMIC)
            self._save(deepcopy(data))  # Persist the host identifier before first authorization.
            try:
                server = HTTPServer(("127.0.0.1", 0), _CallbackHandler)
            except OSError:
                raise ChatGPTAuthError("Could not open the local ChatGPT sign-in callback.") from None
            server.timeout = 0.25
            server.auth = self
            redirect = f"http://127.0.0.1:{server.server_port}{CALLBACK}"
            attempt = _Attempt(server, secrets.token_urlsafe(32), secrets.token_urlsafe(32),
                               secrets.token_urlsafe(48), redirect, client, selected,
                               time.monotonic() + SIGNIN_SECONDS)
            server.attempt = attempt
            values = {
                "client_id": client, "ext_agent_host_id": data["host_id"], "response_type": "code",
                "redirect_uri": redirect, "scope": SCOPES, "resource": RESOURCE, "state": attempt.state,
                "nonce": attempt.nonce, "code_challenge_method": "S256",
                "code_challenge": _b64(sha256(attempt.verifier.encode("ascii")).digest()),
            }
            if client == DYNAMIC:
                values["agent_name_hint"] = APP_NAME
            if reconsent:
                values["prompt"] = "consent"
            self._error = None
            self._attempt = attempt
            self._worker = threading.Thread(target=self._listen, args=(attempt,), daemon=True)
            self._worker.start()
            return {**self.status(), "authorizeUrl": AUTHORIZE + "?" + urlencode(values)}

    def _listen(self, attempt):
        with attempt.server:
            while True:
                with self._lock:
                    if self._attempt is not attempt:
                        return
                    if time.monotonic() >= attempt.deadline:
                        self._attempt = None
                        self._error = "ChatGPT sign-in timed out. Try again."
                        return
                attempt.server.handle_request()

    def _callback(self, attempt, values):
        with self._lock:
            state = values.get("state", "")
            if (self._attempt is not attempt or attempt.claimed or time.monotonic() >= attempt.deadline
                    or not secrets.compare_digest(state.encode(), attempt.state.encode())):
                return 400, "Invalid or expired sign-in response."
            attempt.claimed = True
        try:
            if "error" in values:
                raise ChatGPTAuthError("ChatGPT sign-in was canceled or declined.")
            self._exchange(attempt, values)
        except ChatGPTAuthError as error:
            with self._lock:
                if self._attempt is attempt:
                    self._attempt = None
                    self._error = str(error)
            return 400, "ChatGPT sign-in did not complete."
        with self._lock:
            if self._attempt is not attempt:
                return 409, "ChatGPT sign-in was canceled."
            self._attempt = None
        return 200, "ChatGPT sign-in complete."

    def _exchange(self, attempt, values):
        code = values.get("code")
        client = values.get("client_id") or attempt.client_id
        if (not code or len(code) > 8000 or client == DYNAMIC or not CLIENT_ID.fullmatch(client)
                or (attempt.client_id != DYNAMIC and client != attempt.client_id)):
            raise ChatGPTAuthError("ChatGPT returned an incomplete or mismatched sign-in response.")
        with self._lock:
            if self._attempt is not attempt:
                return
            if attempt.client_id == DYNAMIC:
                data = deepcopy(self._data)
                data["pending_client"] = client
                self._save(data)
        try:
            response = _request(TOKEN, {
                "grant_type": "authorization_code", "client_id": client, "code": code,
                "code_verifier": attempt.verifier, "redirect_uri": attempt.redirect, "resource": RESOURCE,
            })
        except _OAuthError as error:
            message = "This ChatGPT sign-in code expired. Try signing in again." if error.code == "invalid_grant" else UNAVAILABLE
            raise ChatGPTAuthError(message) from None
        identity = _verify_identity(response.get("id_token"), client, attempt.nonce, self._openssl)
        tokens = _token_response(response)
        subject = identity["sub"]
        key = sha256(json.dumps([ISSUER, client, subject], separators=(",", ":")).encode()).hexdigest()
        if attempt.account_id and key != attempt.account_id:
            raise ChatGPTAuthError("The verified ChatGPT account did not match the selected registration.")
        with self._lock:
            if self._attempt is not attempt:
                return
            data = deepcopy(self._data)
            row = {
                "client_id": client, "subject": subject,
                "email": _display(identity.get("email")), "name": _display(identity.get("name")),
                **tokens,
            }
            data["profiles"][key] = row
            data["active"] = key
            if data["pending_client"] == client:
                data["pending_client"] = None
            self._save(data)

    def plan_credentials(self, *, force_refresh=False):
        with self._lock:
            key = self._data["active"]
            profile = self._data["profiles"].get(key)
            if self._closed or not profile or not profile.get("access_token"):
                raise ChatGPTAuthError(REAUTHORIZE)
            if PLAN_SCOPE not in profile.get("scopes", ()):
                raise ChatGPTAuthError(GRANT_REQUIRED)
            now = time.time()
            if force_refresh or profile["expires_at"] - now <= 120:
                if now < profile["earliest_refresh_at"]:
                    if force_refresh:
                        raise ChatGPTAuthError("The ChatGPT session cannot renew yet. Try again shortly.")
                else:
                    profile = self._refresh(key, profile)
            if PLAN_SCOPE not in profile.get("scopes", ()):
                raise ChatGPTAuthError(GRANT_REQUIRED)
            return profile["access_token"], key

    def access_token(self, *, force_refresh=False):
        return self.plan_credentials(force_refresh=force_refresh)[0]

    def _refresh(self, key, profile):
        if not profile.get("refresh_token"):
            if profile["expires_at"] > time.time():
                return profile
            raise ChatGPTAuthError(REAUTHORIZE)
        data = deepcopy(self._data)
        try:
            response = _request(TOKEN, {
                "grant_type": "refresh_token", "client_id": profile["client_id"],
                "refresh_token": profile["refresh_token"], "resource": RESOURCE,
            })
        except _OAuthError as error:
            if error.code in INVALID_REFRESH:
                _clear(data["profiles"][key])
                self._save(data)
                self._error = REAUTHORIZE
                raise ChatGPTAuthError(REAUTHORIZE) from None
            if error.code == "invalid_client":
                raise ChatGPTAuthError("ChatGPT could not renew this registration. Reconnect your account.") from None
            raise
        tokens = _token_response(response, refreshing=True)
        # Refresh retains the previously verified identity and the registration.
        tokens["id_token"] = profile.get("id_token")
        data["profiles"][key].update(tokens)
        self._save(data)
        self._error = None
        return data["profiles"][key]

    def disconnect(self):
        with self._lock:
            if self._attempt:
                self._attempt = None
                self._error = None
                return self.status()
            key = self._data["active"]
            data = deepcopy(self._data)
            profile = data["profiles"].get(key)
            revoked = self._revoke(profile) if profile and profile.get("refresh_token") else True
            if profile:
                _clear(profile)
                self._save(data)
            self._error = None if revoked else (
                "Signed out locally. Remote revocation could not be confirmed. "
                "Disconnect Control Room in ChatGPT settings to revoke its access."
            )
            return self.status()

    @staticmethod
    def _revoke(profile):
        for attempt in range(2):
            try:
                document = _request(DISCOVERY)
                endpoint = document.get("revocation_endpoint")
                if not isinstance(endpoint, str):
                    return False
                url = urlsplit(endpoint)
                if (document.get("issuer") != ISSUER or url.scheme != "https"
                        or url.netloc != "auth.openai.com" or not url.path.startswith("/")
                        or url.query or url.fragment):
                    return False
                _request(endpoint, {
                    "token": profile["refresh_token"], "token_type_hint": "refresh_token",
                    "client_id": profile["client_id"],
                }, expect_json=False)
                return True
            except _OAuthError as error:
                if error.status < 500:
                    return False
            except (ChatGPTAuthError, ValueError):
                pass
            if attempt == 0:
                time.sleep(0.25)
        return False

    def close(self):
        with self._lock:
            self._closed = True
            self._attempt = None
            worker = self._worker
        if worker is not None:
            worker.join(timeout=3)


def _clear(profile):
    for field in TOKEN_FIELDS:
        profile.pop(field, None)


def _display(value):
    return value[:256] if isinstance(value, str) and value.strip() else None


def route(handler, target):
    match = ROUTE.fullmatch(target.path)
    if not match:
        return False
    auth = handler.server.chatgpt_auth
    action = match[1]
    try:
        if handler.command == "GET" and action == "status":
            result = auth.status()
        elif handler.command == "POST" and action == "start":
            data = handler.body((), ("accountId", "add", "reconsent"))
            result = auth.start(account_id=data.get("accountId"), add=data.get("add", False),
                                reconsent=data.get("reconsent", False))
        elif handler.command == "POST" and action == "disconnect":
            handler.body()
            result = auth.disconnect()
        else:
            raise KeyError(target.path)
    except ChatGPTAuthError as error:
        handler.json(503, {"error": str(error)})
    else:
        handler.json(200, result)
    return True
