"""The web listener (PA_WEB=on): the app's own port next to the internal one (design gate G1).

The internal listener (PA_PORT, 8787) keeps /internal/... and /escalate for local processes.
This one (PA_WEB_PORT, 8788) serves only the rows of `routes.ROUTES`: the app, its API and the
existing public routes /approve/, /twilio/ and /chat with their own checks. A route that is not in
the table does not exist here, so no proxy mistake can expose an internal route.

Both bind to 127.0.0.1; `tailscale serve` (stage A) or Caddy (stage B) sits in front. Measured on
24.11.2026: tailscale serve always connects from loopback and replaces X-Forwarded-For with exactly
the caller's tailnet address, which `client_ip` reads only from trusted proxies (PA_TRUSTED_PROXIES).

Every answer carries the security headers (CSP, nosniff, same-origin referrer and opener policy,
microphone only for the app itself, HSTS when the origin is https). At most MAX_THREADS requests run
at once; the next one gets 503 at once instead of a thread.

A route that needs a session answers 401 without one (`auth.py`).
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import logging
import os
import secrets
import sqlite3
import stat
import sys
import threading
import time
import urllib.parse
from datetime import datetime
from http.server import ThreadingHTTPServer
from pathlib import Path

from ..server import MAX_BODY, Agent, Handler
from .auth import (
    CODE_FAILS_PER_DAY, DEVICE_COOKIE, DEVICE_MAX_S, PASSKEY_BEGINS_PER_MINUTE, PENDING_COOKIE, PENDING_MAX_FAILS,
    NOTICED_WINDOW_S, NOTICED_WRITES, PENDING_TTL_S, SESSION_COOKIE, SESSION_MAX_S,
    USER_RE, Accounts, AuthError, Busy, Lockout, Pending, RateLimit, Sessions, address_key, csrf_token, device_token, device_user,
    new_totp_secret, otpauth_uri, prepare, server_key, verify_password,
)
from ..audit import record_approval, record_change
from ..config import Config, ConfigError
from ..feedback import CATEGORIES, FeedbackError, add_feedback
from ..filecatalog import ID_RE as FILE_ID_RE, FileService
from .. import filetrash, fileupload
from ..fileorganize import ORIGIN, Organizer
from ..files import (Busy as FilesBusy, Conflict, FilesError, InvalidName, LimitError, NotFound as FileNotFound, NotUndoable,
                     OpError, Precondition, QuotaError, RootError, StaleError, check_name)
from ..notify_stats import NotifyStats
from ..focus import (
    LISTS as FOCUS_LISTS, OWNER_ID, SHARED, FocusCommand, FocusError, FocusService, FocusStore,
    Person as FocusPerson, clean as clean_focus_text,
)
from .. import connections, roadmap
from .. import settings as layers
from .. import watch
from ..roles import allowed, may_see_approval
from . import events as live
from .filesend import (
    BULK_FILES, BULK_WINDOW_S, CACHE_CONTROL, FILE_CSP, FILE_READS_PER_MINUTE, BulkWatch, TransferGate,
    classify, content_disposition, etag_header, etag_matches, magic_ok, strict_if_match,
)
from .push import PushError, PushSender, Subscriptions, VapidKeys, check_subscription
from .routes import resolve
from .webauthn import ALGORITHMS, WebAuthnError, b64url, unb64url, verify_assertion, verify_registration

log = logging.getLogger(__name__)

MAX_API_BODY = 64 * 1024
STREAMING_ROUTES = frozenset({"files_upload"})  # these read their own body, as a stream with its own limit (D4)
MAX_UPLOAD_QUERY = 2048
DRAIN_MAX_BYTES = 1024 * 1024    # a refused upload up to this size is read out so the answer arrives
DRAIN_TIMEOUT_S = 2.0
MAX_THREADS = 32
MAX_STATIC_BYTES = 5 * 1024 * 1024
DIST_DIR = Path(__file__).parent / "dist"
STATIC_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json",
    ".webmanifest": "application/manifest+json",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
    ".txt": "text/plain; charset=utf-8",  # the font licence
}
# Built assets carry a content hash in their name (Vite), so they never change under the same URL.
IMMUTABLE_PREFIX = "assets/"
IMMUTABLE_CACHE = "public, max-age=31536000, immutable"
APP_CSP = ("default-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; "
           "base-uri 'none'; form-action 'self'")
BASE_HEADERS = (
    ("X-Content-Type-Options", "nosniff"),
    # same-origin, not no-referrer: with no-referrer browsers send `Origin: null` on their own POSTs (G4)
    ("Referrer-Policy", "same-origin"),
    ("Cross-Origin-Opener-Policy", "same-origin"),
    ("Permissions-Policy", "microphone=(self)"),
)
_BUSY_BODY = b'{"error":"busy"}'
BUSY_RESPONSE = (b"HTTP/1.0 503 Service Unavailable\r\nContent-Type: application/json\r\n"
                 b"Content-Length: " + str(len(_BUSY_BODY)).encode() + b"\r\nRetry-After: 5\r\n"
                 b"Cache-Control: no-store\r\nX-Content-Type-Options: nosniff\r\nConnection: close\r\n\r\n"
                 + _BUSY_BODY)

Network = ipaddress.IPv4Network | ipaddress.IPv6Network
Address = ipaddress.IPv4Address | ipaddress.IPv6Address


def _ip(raw: str) -> Address | None:
    try:
        address = ipaddress.ip_address(raw.strip().split("%", 1)[0])
    except ValueError:
        return None
    mapped = getattr(address, "ipv4_mapped", None)
    return mapped if mapped is not None else address


def _trusted(address: Address, proxies: tuple[Network, ...]) -> bool:
    return any(address.version == net.version and address in net for net in proxies)


def client_ip(peer: str, forwarded_for: str | None, proxies: tuple[Network, ...]) -> Address | None:
    """The caller's address for lockouts and sign-in notices (G1).

    X-Forwarded-For counts only when the direct peer is a trusted proxy, and then its rightmost
    entry that is not a trusted proxy itself. A malformed entry ends the walk at the proxy's own
    address: a garbled header never lets a caller pick an address of its choice.
    """
    address = _ip(peer)
    if address is None or not forwarded_for or not _trusted(address, proxies):
        return address
    for part in reversed(forwarded_for.split(",")):
        hop = _ip(part)
        if hop is None:
            return address
        if not _trusted(hop, proxies):
            return hop
    return address


def parse_cookies(header: str | None) -> dict[str, str]:
    """name -> value; the first occurrence of a name wins, oversized values are dropped."""
    cookies: dict[str, str] = {}
    for part in (header or "").split(";"):
        name, sep, value = part.strip().partition("=")
        if sep and name and name not in cookies and len(value) <= 200:
            cookies[name] = value
    return cookies


def cookie(name: str, value: str, max_age: int) -> str:
    return f"{name}={value}; Path=/; Secure; HttpOnly; SameSite=Strict; Max-Age={max(0, int(max_age))}"


# Writing routes with the narrower bucket: dropping an entry, settings and everything that holds secrets (MB621).
SENSITIVE_WRITES = frozenset({"focus_drop", "settings_put", "secret_put", "secret_delete", "mail_accounts_put",
                              "mail_accounts_delete", "feedback", "files_trash_purge", "files_trash_empty"})


class WebState:
    """What the web listener keeps besides the agent: accounts, sessions and the short-lived state."""

    def __init__(self, state_dir: Path) -> None:
        self.accounts = Accounts(state_dir)
        self.sessions = Sessions(state_dir)
        self.lockout = Lockout()
        self.rate = RateLimit()  # writing calls per session (MB621)
        self.key = server_key(state_dir)  # known-device cookies (review M3)
        prepare()  # the dummy hash, so the first unknown account takes no longer (review N7)
        self.pending_login = Pending()           # password passed, second factor missing
        self.pending_setup = Pending(ttl_s=900)  # TOTP secret shown on the setup page, not yet confirmed
        self.pending_passkey = Pending()         # passkey registration challenges (signed in): one use, 5 minutes
        # sign-in challenges are public: their own pot, so a flood of them cannot push out a registration (C3-05)
        self.pending_passkey_login = Pending()
        self.passkey_rate = RateLimit(general=PASSKEY_BEGINS_PER_MINUTE)  # begin calls per client address (C3-05)
        # what an account can trigger at will must not use up the notices a foreign sign-in needs
        self.feedback_notices = RateLimit(general=NOTICED_WRITES, window_s=NOTICED_WINDOW_S)  # all accounts together
        self.push_adds = RateLimit(general=NOTICED_WRITES, window_s=NOTICED_WINDOW_S)         # per account
        self.events = live.EventHub()
        self.push: PushSender  # set by make_web_server (needs the configuration)
        self.file_rate = RateLimit(general=FILE_READS_PER_MINUTE)  # file reads per session (D2)
        self.transfers = TransferGate()   # content deliveries at once (D2)
        self.file_bulk = BulkWatch()      # a session that reads far too many files (D2)
        self.files_home = Path.home()  # the home folder the file root must lie in (tests set their own)
        self._files: FileService | None = None
        self._organizer: Organizer | None = None
        self._files_lock = threading.Lock()
        self._mail: object | None = None
        self._mail_lock = threading.Lock()

    def mail_service(self, config):  # noqa: ANN001, ANN201 - Config; MailService or None
        """The mail service of this listener (lstat of the config file only, no password is read), built once."""
        with self._mail_lock:
            if self._mail is None:
                from ..mail import MailService  # late: the module is large and only needed with mail on

                self._mail = MailService.from_config(config) or False
            return self._mail or None

    def file_service(self, config) -> FileService:  # noqa: ANN001 - Config
        """The one file service of this listener (catalog in the state folder), built on first use."""
        with self._files_lock:
            if self._files is None:
                protected = [p for p in (config.state_dir, config.vault_dir, config.claude_config_dir) if p]
                self._files = FileService(config.state_dir, self.files_home, protected=protected)
            return self._files

    def file_organizer(self, config) -> Organizer:  # noqa: ANN001 - Config
        """The one write side of the file area (D3); its lock serializes every ordering change."""
        service = self.file_service(config)
        with self._files_lock:
            if self._organizer is None:
                self._organizer = Organizer(service)
            return self._organizer


def static_file(dist: Path, rest: str) -> Path | None:
    """The file under `dist` for the URL rest, or None: no dot segments, no symlinks, known types only."""
    segments = (rest or "index.html").split("/")
    if any(not s or s.startswith(".") or "\\" in s or "\0" in s for s in segments):
        return None
    target = dist.joinpath(*segments)
    if target.suffix.lower() not in STATIC_TYPES:
        return None
    try:
        base = dist.resolve(strict=True)
        current = base
        for segment in segments:  # refuse a symlink anywhere below dist
            current = current / segment
            info = os.lstat(current)
            if stat.S_ISLNK(info.st_mode):
                return None
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_STATIC_BYTES:
        return None
    return current


class WebHandler(Handler):
    """Routes by `routes.ROUTES` only; reuses the checks of the existing public routes."""

    dist_dir: Path = DIST_DIR
    web: WebState  # set by make_web_server
    session_token: str | None = None
    user: str | None = None

    def setup(self) -> None:
        super().setup()
        self._sent_headers: set[str] = set()

    def send_header(self, keyword: str, value: str) -> None:
        self._sent_headers.add(keyword.lower())
        super().send_header(keyword, value)

    def end_headers(self) -> None:
        path = (getattr(self, "path", "") or "").split("?", 1)[0]  # no parsing here: it must never fail
        extra = list(BASE_HEADERS)
        if "content-security-policy" not in self._sent_headers:
            extra.append(("Content-Security-Policy", APP_CSP))  # the approval page brings its own, stricter one
        if path.startswith("/api/"):
            extra.append(("Cache-Control", "no-store"))
        if (self.agent.config.web_origin or "").startswith("https://"):
            extra.append(("Strict-Transport-Security", "max-age=31536000"))
        for name, value in extra:
            if name.lower() not in self._sent_headers:
                super().send_header(name, value)
        self._sent_headers = set()
        super().end_headers()

    def client_ip(self) -> Address | None:
        forwarded = ", ".join(self.headers.get_all("X-Forwarded-For") or [])  # every header line (review N5)
        return client_ip(str(self.client_address[0]), forwarded or None, self.agent.config.trusted_proxies)

    def _read_body(self, limit: int = MAX_BODY) -> bytes | None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return None
        if length < 0 or length > limit:
            return None
        return self.rfile.read(length)

    # --- routing ---

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def do_PUT(self) -> None:
        self._dispatch("PUT")

    def do_DELETE(self) -> None:
        self._dispatch("DELETE")

    def _dispatch(self, method: str) -> None:
        try:
            parts = urllib.parse.urlsplit(self.path)
        except ValueError:
            self._json(400, {"error": "invalid request"})
            return
        route, params, allowed = resolve(method, parts.path)
        if route is None:
            if allowed:
                self._send(405, json.dumps({"error": "method not allowed"}), "application/json",
                           {"Allow": ", ".join(allowed)})
            else:
                self._json(404, {"error": "not found"})
            return
        if route.access in ("session", "confirm"):
            # the live stream reconnects by itself, so an open tab alone must not keep the idle limit away
            session = self._session(touch=route.name != "events" and not self._background(method))
            if session is None:
                self._json(401, {"error": "unauthorized"})
                return
            self.session_token, self.user = session
            if method != "GET":  # before any check, so refused calls count too (MB621)
                wait = self.web.rate.hit(self.session_token, route.name in SENSITIVE_WRITES)
                if wait:
                    self._rate_limited(wait)
                    return
            sent = self.headers.get("X-CSRF-Token", "").encode("utf-8", "replace")  # bytes: any header is safe
            if method != "GET" and not (self._same_origin() and hmac.compare_digest(
                    sent, csrf_token(self.session_token).encode())):
                self._json(403, {"error": "forbidden"})
                return
            if route.access == "confirm" and not self.web.sessions.confirmed(self.session_token):
                self._json(403, {"error": "confirm required"})  # fail closed (review M4)
                return
        elif route.access == "public" and method != "GET" and not self._same_origin():
            self._json(403, {"error": "forbidden"})  # sign-in forms only from the app itself (login CSRF)
            return
        body = b""
        if method != "GET" and route.name not in STREAMING_ROUTES:
            body = self._read_body(MAX_API_BODY if parts.path.startswith("/api/") else MAX_BODY)
            if body is None:
                self._json(413, {"error": "body too large or invalid"})
                return
        handler = getattr(self, "_web_" + route.name, None)
        if handler is None:
            self._json(501, {"error": "not available yet"})
            return
        try:
            handler(params, parts.query, body)
        except Busy:
            self._reply(503, {"error": "busy, try again"}, extra={"Retry-After": "2"})
        except Exception as exc:  # noqa: BLE001 - one bad request never takes the listener down
            log.warning("web %s %s failed: %s", method, route.path, type(exc).__name__)
            self._json(500, {"error": "internal error"})

    # --- handlers ---

    def _web_health(self, params: dict, query: str, body: bytes) -> None:
        self._json(200, {"ok": True})

    # --- sign-in (L1-3) ---

    def _same_origin(self) -> bool:
        """Origin equals PA_WEB_ORIGIN exactly; a fetch metadata header, if sent, says same-origin."""
        origin = (self.headers.get("Origin") or "").strip().lower()
        if not origin or origin != (self.agent.config.web_origin or "").lower():
            return False
        site = self.headers.get("Sec-Fetch-Site")
        return site is None or site.strip().lower() == "same-origin"

    def _background(self, method: str) -> bool:
        """A poll the app sent on its own (header `X-Background: 1`): it reads as usual, but it is no activity of the
        person, so the idle limit goes on. Only for GET: a change is always something the person did."""
        return method == "GET" and (self.headers.get("X-Background") or "").strip() == "1"

    def _session(self, touch: bool = True) -> tuple[str, str] | None:
        token = parse_cookies(self.headers.get("Cookie")).get(SESSION_COOKIE)
        user = self.web.sessions.user(token) if touch else self.web.sessions.peek(token)
        if user is None or self.web.accounts.get(user) is None:
            return None
        return token, user  # type: ignore[return-value]

    def _address(self) -> str:
        return address_key(str(self.client_ip() or "?"))

    def _known_device(self, user: str) -> bool:
        return device_user(self.web.key, parse_cookies(self.headers.get("Cookie")).get(DEVICE_COOKIE)) == user

    def _payload(self, body: bytes) -> dict | None:
        if self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != "application/json":
            return None
        try:
            data = json.loads(body.decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError, RecursionError):
            return None
        return data if isinstance(data, dict) else None

    def _reply(self, code: int, payload: dict, cookies: list[str] = (), extra: dict[str, str] | None = None) -> None:
        data = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        for value in cookies:
            self.send_header("Set-Cookie", value)
        for name, value in (extra or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

    def _too_many(self, wait_s: int) -> None:
        self._reply(429, {"error": "too many attempts, wait", "retry_after": wait_s}, extra={"Retry-After": str(wait_s)})

    def _rate_limited(self, wait_s: int) -> None:
        self._reply(429, {"error": "rate limited", "retry_after": wait_s}, extra={"Retry-After": str(wait_s)})

    def _notice(self, text: str, key: str | None = None, code: str | None = None, person: str | None = None,
                always_ntfy: bool = False) -> None:
        """A security notice. `code` and `person` name it for web push (PA_SECURITY_PUSH, 2d): the browser notice
        has a fixed title from push.NOTICE_TITLES and the time only; `text` (with the address) goes to ntfy.
        `always_ntfy`: the push never replaces ntfy, for a notice about the push way itself."""
        notifier = self.agent.notifier
        mode = self.agent.config.security_push
        via_push = "none"
        send_ntfy = notifier is not None
        replaces = mode == "auto" and not always_ntfy

        def ntfy() -> None:
            if notifier is None:
                return
            try:
                notifier.send("security", lambda _target: text, key=key)  # own kind, ntfy by default (MB412)
            except Exception as exc:  # noqa: BLE001 - a notice never blocks a sign-in
                log.warning("sign-in notice failed: %s", type(exc).__name__)

        if code and person and mode != "off":
            try:
                via_push = self.web.push.notice(code, person, key, fallback=ntfy if replaces else None)
            except Exception as exc:  # noqa: BLE001 - a notice never blocks a sign-in; ntfy stays the way out
                log.warning("web push notice failed: %s", type(exc).__name__)
            if replaces and via_push == "queued":
                # A subscription takes it; ntfy follows only if the push reaches nobody. "limited" (same key within the
                # hour, or the rate cap) sends no push at all, so ntfy stays the way out: a second sign-in with stolen
                # credentials must not go unreported (review 17.12., C3-01).
                send_ntfy = False
        if send_ntfy:
            ntfy()

    def _signed_in(self, user: str, how: str) -> None:
        token = self.web.sessions.create(user)
        role = (self.web.accounts.get(user) or {}).get("role")
        self._notice(f"web sign-in: {user} ({how}) from {self._address()}", code="signin", person=user)
        self._reply(200, {"authenticated": True, "user": user, "role": role, "csrf": csrf_token(token)},
                    [cookie(SESSION_COOKIE, token, SESSION_MAX_S), cookie(PENDING_COOKIE, "", 0),
                     cookie(DEVICE_COOKIE, device_token(self.web.key, user), DEVICE_MAX_S)])

    def _code_locked(self) -> None:
        """The answer for a refused code while the account's daily cap is reached (W-M2). The caller passed the
        password or holds a session, so naming the reason tells nobody anything new."""
        self._reply(423, {"error": "locked", "detail": "too many wrong codes today: sign in with a passkey or a "
                                                       "recovery code"})

    def _wrong_code(self, user: str) -> None:
        """Count one wrong second-factor code toward the daily cap; the notice names no code (W-M2)."""
        try:
            locked = self.web.accounts.note_wrong_code(user)
        except OSError as exc:  # the code is refused anyway and the in-memory brakes still hold
            log.warning("wrong code not counted: %s", type(exc).__name__)
            return
        if locked:
            self._notice(f"web: {user} locked for 24 hours after {CODE_FAILS_PER_DAY} wrong codes (last from "
                         f"{self._address()}); only a passkey or a recovery code opens it again",
                         key=f"code-lock:{user}", code="code_lock", person=user)

    def _lift_code_lock(self, user: str, how: str) -> None:
        try:
            lifted = self.web.accounts.clear_code_lock(user)
        except OSError as exc:  # signed in all the same; the next passkey or recovery code tries again
            log.warning("code lock not cleared: %s", type(exc).__name__)
            return
        if lifted:
            self._notice(f"web: the code lock of {user} was lifted by {how} from {self._address()}",
                         key=f"code-lock:{user}", code="code_unlock", person=user)

    def _web_session_state(self, params: dict, query: str, body: bytes) -> None:
        session = self._session(touch=not self._background("GET"))  # the route exists for GET only
        if session is None:
            self._json(200, {"authenticated": False})
            return
        token, user = session
        role = (self.web.accounts.get(user) or {}).get("role")
        self._json(200, {"authenticated": True, "user": user, "role": role, "csrf": csrf_token(token)})

    def _web_login_password(self, params: dict, query: str, body: bytes) -> None:
        data = self._payload(body)
        if data is None:
            self._json(400, {"error": "invalid request"})
            return
        user = data.get("user")
        account = user if isinstance(user, str) and USER_RE.fullmatch(user) else "?"
        wait = self.web.lockout.attempt(account, self._address(), self._known_device(account))
        if wait:
            self._too_many(wait)
            return
        entry = self.web.accounts.get(user)
        stored = entry.get("password") if entry else None
        if not verify_password(data.get("password"), stored) or not (entry or {}).get("totp"):
            self._json(401, {"error": "sign-in failed"})
            return
        self.web.lockout.success(account, self._address())
        pending = self.web.pending_login.put(account)
        self._reply(200, {"next": "totp"}, [cookie(PENDING_COOKIE, pending, PENDING_TTL_S)])

    def _second_factor(self, body: bytes, check, how: str, unlocks: bool = False) -> None:  # noqa: ANN001 - check(user, code) -> bool
        """`unlocks`: this factor still works while the account's daily cap of wrong codes is reached, and a right
        one lifts the lock (a recovery code). The authenticator code is refused then, even when it is right."""
        data = self._payload(body)
        pending = parse_cookies(self.headers.get("Cookie")).get(PENDING_COOKIE)
        user = self.web.pending_login.get(pending)
        if data is None or user is None:
            self._json(401, {"error": "sign-in failed"})
            return
        if not unlocks and self.web.accounts.code_locked(user):
            self._code_locked()
            return
        key = "2fa:" + user  # its own counter: guessing passwords never blocks the second step (review M3)
        wait = self.web.lockout.attempt(key, self._address(), self._known_device(user))
        if wait:
            self._too_many(wait)
            return
        if not check(user, data.get("code")):
            self._wrong_code(user)
            if self.web.pending_login.fail(pending):  # the password was right: someone may be guessing (W-M2)
                self._notice(f"web: {PENDING_MAX_FAILS} wrong second factors after a correct password for {user} "
                             f"from {self._address()}; that sign-in was discarded", code="second_factor", person=user)
            self._json(401, {"error": "sign-in failed"})
            return
        self.web.lockout.success(key, self._address())
        self.web.pending_login.get(pending, take=True)
        if unlocks:
            self._lift_code_lock(user, how)
        self._signed_in(user, how)

    def _web_login_totp(self, params: dict, query: str, body: bytes) -> None:
        self._second_factor(body, self.web.accounts.use_totp, "authenticator")

    def _web_recovery(self, params: dict, query: str, body: bytes) -> None:
        def check(user: str, code: object) -> bool:
            left = self.web.accounts.use_recovery(user, code)
            if left is not None:
                self._notice(f"web: {user} used a recovery code, {left} left", code="recovery", person=user)
            return left is not None

        self._second_factor(body, check, "recovery code", unlocks=True)

    def _web_confirm(self, params: dict, query: str, body: bytes) -> None:
        """A fresh second factor inside a session (5 min), for confirm routes and level-3 approvals (G4)."""
        data = self._payload(body)
        user = self.user or ""
        if self.web.accounts.code_locked(user):
            self._code_locked()
            return
        key = "confirm:" + user
        wait = self.web.lockout.attempt(key, self._address())
        if wait:
            self._too_many(wait)
            return
        if data is None or not self.web.accounts.use_totp(user, data.get("code")):
            if data is not None:
                self._wrong_code(user)
            self._json(401, {"error": "the code does not match"})
            return
        self.web.lockout.success(key, self._address())
        self.web.sessions.confirm(self.session_token or "")
        self._json(200, {"confirmed": True})

    # --- today, approvals, system (L1-5) ---

    def _role(self) -> str:
        return str((self.web.accounts.get(self.user or "") or {}).get("role", ""))

    def _web_today(self, params: dict, query: str, body: bytes) -> None:
        inbox = self.agent.approvals
        pending = len(self._visible(inbox.pending())) if inbox is not None and self._may_approve() else 0
        # goal: no source of revenue figures exists yet, so the app shows "no data yet" (never an invented number)
        self._json(200, {"user": self.user, "role": self._role(), "approvals_pending": pending,
                         "time": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "focus": self._focus_view(), "goal": None})

    def _focus_person(self) -> FocusPerson:
        role = self._role()
        sole_owner = role == "owner" and self.web.accounts.owners() == 1
        return FocusPerson(OWNER_ID if sole_owner else (self.user or ""), role)

    # --- focus writes (L1-8 stage B2): a request becomes one FocusCommand, the module does the rest ---

    # fixed answer codes for what the module refuses; its own texts can carry item text and are never passed on
    _FOCUS_REFUSED = (("focus list is full", 409, "full"), ("no item", 404, "not found"),
                      (" is already ", 409, "already closed"), ("your role", 403, "forbidden"),
                      ("private items", 403, "forbidden"), ("focus unavailable", 503, "unavailable"))

    def _focus_item_id(self, params: dict) -> int | None:
        raw = params.get("id", "")
        return int(raw) if raw.isascii() and raw.isdigit() and len(raw) <= 9 and int(raw) >= 1 else None

    def _focus_write(self, cmd: FocusCommand, report_landed: bool = False) -> None:
        config = self.agent.config
        if "focus" not in config.modules:
            self._json(404, {"error": "module off"})
            return
        person = self._focus_person()
        service = FocusService(FocusStore(config.state_dir), person, config.language)
        try:
            if not service.own_change(cmd):  # another person's or an invisible item: refuse before any write
                self._json(403, {"error": "forbidden"})
                return
        except (FocusError, sqlite3.Error, OSError) as exc:
            log.warning("focus check failed: %s", type(exc).__name__)
            self._json(503, {"error": "unavailable"})
            return
        reply, failed = service.command(cmd, source="web")
        if failed:
            for marker, code, error in self._FOCUS_REFUSED:
                if marker in reply:
                    self._json(code, {"error": error})
                    return
            self._json(400, {"error": "rejected"})
            return
        answer: dict = {"ok": True, "focus": self._focus_view()}
        if report_landed and service.landed is not None:  # what the write transaction decided, not a count before it
            answer["landed"] = service.landed
        self._json(200, answer)

    def _web_feedback(self, params: dict, query: str, body: bytes) -> None:
        """POST: one feedback note to the operator (F1). The text goes into a 0600 file and nowhere else:
        not into the audit line, not into the notice, never to a model."""
        if not allowed(self._role(), "feedback.send"):
            self._json(403, {"error": "forbidden"})
            return
        data = self._payload(body)
        if data is None or set(data) != {"category", "text"} or data["category"] not in CATEGORIES \
                or not isinstance(data["text"], str):
            self._json(400, {"error": "invalid request"})
            return
        state_dir = self.agent.config.state_dir
        try:
            note_id = add_feedback(state_dir, user=self.user or "?", role=self._role(),
                                 category=data["category"], text=data["text"])
        except FeedbackError:
            self._json(400, {"error": "invalid request"})
            return
        except OSError as exc:
            log.warning("feedback not stored: %s", type(exc).__name__)
            self._json(500, {"error": "not stored"})
            return
        try:
            record_change(state_dir, person=self.user or "?", actor="person", area="feedback", op="send",
                          target=note_id)
        except Exception as exc:  # noqa: BLE001 - the note is stored; a missing audit line must not fail it
            log.warning("feedback audit failed: %s", type(exc).__name__)
        if not self.web.feedback_notices.hit("feedback"):  # beyond that the note is only stored
            # one key per note: a second note within the hour must not be swallowed as a repeat
            self._notice(f"New feedback ({data['category']})", key=f"feedback:{note_id}")
        self._json(200, {"ok": True})

    def _web_focus_add(self, params: dict, query: str, body: bytes) -> None:
        data = self._payload(body)
        if data is None or not set(data) <= {"list", "text", "shared", "private"}:
            self._json(400, {"error": "invalid request"})
            return
        list_name, text = data.get("list"), data.get("text")
        shared, private = data.get("shared", False), data.get("private", False)
        if list_name not in FOCUS_LISTS or not isinstance(text, str) or type(shared) is not bool \
                or type(private) is not bool or (shared and private):
            self._json(400, {"error": "invalid request"})
            return
        try:
            text = clean_focus_text(text)
        except FocusError:
            self._json(400, {"error": "invalid text"})
            return
        self._focus_write(FocusCommand("add", list_name, text, shared=shared, private=private), report_landed=True)

    def _web_focus_done(self, params: dict, query: str, body: bytes) -> None:
        item_id = self._focus_item_id(params)
        if item_id is None:
            self._json(400, {"error": "invalid request"})
            return
        self._focus_write(FocusCommand("done", item_id=item_id))

    def _web_focus_move(self, params: dict, query: str, body: bytes) -> None:
        item_id, data = self._focus_item_id(params), self._payload(body)
        if item_id is None or data is None or not set(data) <= {"list", "shared"}:
            self._json(400, {"error": "invalid request"})
            return
        list_name, shared = data.get("list"), data.get("shared", False)
        if list_name not in FOCUS_LISTS or type(shared) is not bool:
            self._json(400, {"error": "invalid request"})
            return
        self._focus_write(FocusCommand("move", list_name, shared=shared, item_id=item_id))

    def _web_focus_drop(self, params: dict, query: str, body: bytes) -> None:
        item_id = self._focus_item_id(params)
        if item_id is None:
            self._json(400, {"error": "invalid request"})
            return
        self._focus_write(FocusCommand("drop", item_id=item_id))

    def _focus_view(self) -> dict | None:
        """The focus lists, the inbox and the joy island of the signed-in person; None when the module is off.

        Read only, through the module's own rules (private items stay private, done items of today stay visible).
        Item text is user or model text: the app shows it as plain text only (Masterplan 5.1). The sole owner of an
        installation is the person the assistant itself acts for (OWNER_ID), until channels are paired per person (M4).
        """
        config = self.agent.config
        if "focus" not in config.modules:
            return None
        person = self._focus_person()
        me = person.id
        store = FocusStore(config.state_dir)
        midnight = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()

        today_iso = datetime.now().date().isoformat()

        def row(i) -> dict:
            out = {"id": i.id, "text": i.text[:300], "done": i.status == "done"}
            if i.waiting_for and i.status == "open":  # J3: absent when the item is not waiting (backwards compatible)
                out["waiting"] = {"for": i.waiting_for[:100], "until": i.waiting_until,
                                  "overdue": bool(i.waiting_until and i.waiting_until < today_iso)}
            return out

        def rows(items: list) -> list[dict]:
            return [row(i) for i in items]

        try:
            lists = []
            for owner in store.focus_owners(person):
                items = rows(store.items(person, "focus", owner=owner, include_done_since=midnight))
                kind = "own" if owner == me else "shared" if owner == SHARED else "other"
                if items or kind != "other":
                    name = self._shown_name(owner)[:64] if kind == "other" else ""
                    lists.append({"kind": kind, "name": name, "items": items})
            # "mine": whether this person may assign or drop the entry; other accounts' entries are only shown
            inbox = [{"id": i.id, "text": i.text[:300], "mine": i.owner in (me, SHARED)}
                     for i in store.items(person, "inbox")]
            joy = [{"id": i.id, "text": i.text[:300]} for i in store.items(person, "joy")]
            points = [{"id": q.id, "text": q.text[:300], "due": q.due, "condition": q.condition,
                       "minutes": q.minutes, "overdue": bool(q.due and q.due < today_iso)}
                      for q in store.points(person)]  # data only for now, the app screen follows (steward V0)
        except (FocusError, sqlite3.Error, OSError) as exc:
            log.warning("focus view failed: %s", type(exc).__name__)
            return {"unavailable": True}
        return {"lists": lists, "inbox": inbox, "joy": joy, "points": points}

    def _shown_name(self, owner: str) -> str:
        """The account name behind a list owner: OWNER_ID stands for the sole owner; for display only."""
        if owner != OWNER_ID:
            return owner
        names = [user for user, role, password, totp, _ in self.web.accounts.people()
                 if role == "owner" and password and totp]
        return names[0] if len(names) == 1 else owner

    def _may_approve(self) -> bool:
        role = self._role()
        return allowed(role, "approve.level2", own=True) or allowed(role, "approve.level3")

    def _visible(self, entries: list) -> list:
        """Only the approvals this person could decide (an employee: their own level 2)."""
        role, person = self._role(), self.user or ""
        return [e for e in entries if may_see_approval(role, person, e.level, e.initiator)]

    def _may_see_event(self, kind: str, data: dict) -> bool:
        """An approval event goes out only if its entry is visible to this person. An owner sees every id, and
        everybody who sees approvals gets `approval.resolved`, so their list empties; a new entry that is gone
        or not theirs is skipped (fail closed)."""
        if allowed(self._role(), "approve.level3") or kind == "approval.resolved":
            return True  # owners see all; a decided id opens nothing any more (review 2, A4)
        inbox = self.agent.approvals
        entry = inbox.get(str(data.get("id", ""))) if inbox is not None else None
        return entry is not None and bool(self._visible([entry]))

    def _web_approvals(self, params: dict, query: str, body: bytes) -> None:
        if not self._may_approve():
            self._json(403, {"error": "forbidden"})
            return
        inbox, now = self.agent.approvals, time.time()
        entries = self._visible(inbox.pending()) if inbox is not None else []
        # the summary is model or tool text: the app shows it as plain text only (Masterplan 5.1)
        self._json(200, {"approvals": [{"id": e.id, "number": e.sequence, "tool": e.tool_name, "level": e.level,
                                        "summary": e.summary[:2000], "origin": e.origin, "context": e.context,
                                        "link_only": bool(e.send_pin),
                                        "expires_in": max(0, int(e.expires_at - now))} for e in entries]})

    def _web_approval_decide(self, params: dict, query: str, body: bytes) -> None:
        data = self._payload(body)
        inbox = self.agent.approvals
        if data is None or inbox is None:
            self._json(400 if data is None else 404, {"error": "invalid request" if data is None else "not found"})
            return
        entry = inbox.get(params["id"])
        decision = data.get("decision")
        outcome = inbox.decide(params["id"], decision if isinstance(decision, str) else "", person=self.user or "",
                               role=self._role(), owners=self.web.accounts.owners(),
                               confirmed=self.web.sessions.confirmed(self.session_token))
        answers = {"ok": (200, {"ok": True}), "invalid": (404, {"error": "not found"}),
                   "bad_request": (400, {"error": "decision must be allow or deny"}),
                   "forbidden": (403, {"error": "forbidden"}), "need_confirm": (403, {"error": "confirm required"}),
                   "four_eyes": (403, {"error": "another owner has to approve this"}),
                   "pin_disabled": (403, {"error": "level-3 approvals are locked"})}
        code, payload = answers.get(outcome, (400, {"error": "invalid request"}))
        if outcome == "ok" and entry is not None:
            try:  # who decided, with the person (B9 W2); the chat process adds its own line for the outcome
                record_approval(self.agent.config.state_dir, scope="web", channel="web", tool=entry.tool_name,
                                level=entry.level, allow=decision == "allow",
                                reason="approved in the app" if decision == "allow" else "denied in the app",
                                person=self.user)
            except OSError as exc:
                log.warning("approval audit failed: %s", type(exc).__name__)
        self._json(code, payload)

    def _mail_view(self) -> dict | None:
        """States of the mail connections (names, state words, times), or None for a role without mail.read."""
        return connections.view("mail", self.agent.config, self.web, lambda p: allowed(self._role(), p))

    def _web_mail_accounts(self, params: dict, query: str, body: bytes) -> None:
        """GET: the state of each mail connection. Adding or removing an account is deliberately not offered here:
        the password would have to pass through this process (see the report of L1-6 part 2)."""
        view = self._mail_view()
        if view is None:
            self._json(403, {"error": "forbidden"})
            return
        self._json(200, view)

    def _web_system(self, params: dict, query: str, body: bytes) -> None:
        config = self.agent.config
        blocks = connections.collect(config, self.web, lambda p: allowed(self._role(), p))  # one block per kind
        self._json(200, {"modules": list(config.modules), "access_mode": config.access_mode, "language": config.language,
                         "mail": blocks.get("mail"),  # states and times of the connections, never an address
                         "connections": blocks,
                         "approvals": self.agent.approvals is not None, "telegram": bool(config.telegram_token),
                         "phone_escalation": config.escalation_enabled, "brief_time": config.brief_time,
                         "health": watch.status(config, now=time.time()),  # states and times only, no paths
                         "push_key": self.web.push.keys.public_b64})  # the browser needs it to subscribe

    def _web_roadmap(self, params: dict, query: str, body: bytes) -> None:
        """GET: the roadmap file named by PA_ROADMAP_FILE, normalized (R1). Owners only; the path never leaves.
        The path comes from the process environment only, never from settings.json or the app."""
        if not allowed(self._role(), "roadmap.view"):
            self._json(403, {"error": "forbidden"})
            return
        path_text = os.environ.get("PA_ROADMAP_FILE")
        self._json(200, roadmap.load(path_text))

    def _web_push_subscribe(self, params: dict, query: str, body: bytes) -> None:
        try:
            subscription = check_subscription(self._payload(body))
        except PushError as exc:
            self._json(400, {"error": str(exc)})
            return
        person, endpoint = self.user or "", subscription["endpoint"]
        if not any(p == person and s.get("endpoint") == endpoint for p, s in self.web.push.subscriptions.all()):
            wait = self.web.push_adds.hit(person)
            if wait:  # refused rather than stored without its notice
                self._rate_limited(wait)
                return
            # before it is stored, so the devices known so far hear of it; and always over ntfy, because a new
            # subscription is what could redirect every later notice
            self._notice(f"web: {person} added a device for notices from {self._address()}",
                         key="push_add:" + hashlib.sha256(endpoint.encode()).hexdigest()[:16], code="push_add",
                         person=person, always_ntfy=True)
        self.web.push.subscriptions.add(person, subscription)
        self._json(200, {"ok": True})

    def _web_push_unsubscribe(self, params: dict, query: str, body: bytes) -> None:
        endpoint = (self._payload(body) or {}).get("endpoint")
        if not isinstance(endpoint, str) or not self.web.push.subscriptions.remove(self.user or "", endpoint):
            self._json(404, {"error": "no such subscription"})
            return
        self._json(200, {"ok": True})

    def _web_events(self, params: dict, query: str, body: bytes) -> None:
        """Server-sent events (G3): ids and fixed words only; reconnect with Last-Event-ID."""
        hub = self.web.events
        person = self.user or ""
        role = self._role()
        # approval ids open /approve/<id>: only people who may decide approvals get them (Tiefen-Audit T-02)
        sees_approvals = allowed(role, "approve.level2", own=True) or allowed(role, "approve.level3")
        sees_files = allowed(role, "files.view", own=False)  # "the file area changed" is for the people who may open it
        if not hub.open_stream(person):
            self._reply(503, {"error": "too many live connections"}, extra={"Retry-After": "30"})
            return
        try:
            last = hub.parse_last_id(self.headers.get("Last-Event-ID"))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            started = time.monotonic()
            self.wfile.write(b"retry: 5000\n\n")
            while time.monotonic() - started < live.MAX_STREAM_S:
                batch = hub.wait(last, live.HEARTBEAT_S)
                if self.web.sessions.peek(self.session_token) != self.user:
                    break  # signed out (here or everywhere): end the stream within one heartbeat (audit F14)
                if batch is None:
                    last = hub.last_id  # with an id of this run, so the next reconnect does not reset again
                    self.wfile.write(f"id: {hub.boot}-{last}\nevent: reset\ndata: {{}}\n\n".encode())
                elif batch:
                    for event_id, kind, data in batch:
                        last = event_id
                        if (kind.startswith("approval.") and not (sees_approvals and self._may_see_event(kind, data))) \
                                or (kind.startswith("files.") and not sees_files):
                            # an id line alone moves the browser's Last-Event-ID without an event (SSE spec)
                            self.wfile.write(f"id: {hub.boot}-{event_id}\n\n".encode())
                            continue
                        line = f"id: {hub.boot}-{event_id}\nevent: {kind}\ndata: {json.dumps(data)}\n\n"
                        self.wfile.write(line.encode())
                else:
                    self.wfile.write(b": ping\n\n")
                self.wfile.flush()
        except OSError:
            pass  # the browser went away; it reconnects by itself
        finally:
            hub.close_stream(person)

    # --- settings (L1-6, G2) ---

    def _web_settings_get(self, params: dict, query: str, body: bytes) -> None:
        if not allowed(self._role(), "settings.edit"):
            self._json(403, {"error": "forbidden"})
            return
        state_dir = self.agent.config.state_dir
        revision, saved = layers.read_settings(state_dir)
        merged, locked = layers.merged_environ(state_dir), layers.operator_keys()
        groups = [{"name": name, "confirm": confirm,
                   "keys": [{"key": k, "value": merged.get(k), "locked": k in locked} for k in keys]}
                  for name, keys, confirm in layers.GROUPS]
        self._json(200, {"revision": revision, "groups": groups, "ignored": bool(saved) and self._ignored(merged)})

    @staticmethod
    def _ignored(merged: dict) -> bool:
        """The saved values no longer pass together with the environment: `settings.load_config` leaves all of
        them out at the next start, so the values shown here do not apply."""
        try:
            Config.from_env(merged)
        except ConfigError:
            return True
        return False

    def _web_settings_put(self, params: dict, query: str, body: bytes) -> None:
        """Save a change of the fixed list; marked groups need a fresh factor (G2); 409 when someone saved first."""
        data = self._payload(body)
        changes, revision = (data or {}).get("changes"), (data or {}).get("revision")
        if not allowed(self._role(), "settings.edit"):
            self._json(403, {"error": "forbidden"})
            return
        if not isinstance(changes, dict) or not changes or type(revision) is not int:
            self._json(400, {"error": "send revision and changes"})
            return
        sensitive = [k for k in changes if layers.EDITABLE.get(k, ("", False))[1]]
        if sensitive and not self.web.sessions.confirmed(self.session_token):
            self._json(403, {"error": "confirm required"})
            return
        new_root = None
        if changes.get("PA_FILES_ROOT") is not None:  # the root is the border of the file management: check first
            service = self.web.file_service(self.agent.config)
            current = service.active(layers.merged_environ(self.agent.config.state_dir).get("PA_FILES_ROOT"))
            try:
                new_root = service.validate_root(changes["PA_FILES_ROOT"], [current.root] if current else [])
            except RootError as exc:  # fixed messages, never the path
                self._json(400, {"error": f"root rejected: {exc}"})
                return
        try:
            new_revision = layers.save_settings(self.agent.config.state_dir, changes, revision)
        except layers.RevisionConflict as exc:
            self._json(409, {"error": str(exc)})
            return
        except layers.SettingsError as exc:
            self._json(400, {"error": str(exc)})
            return
        if new_root is not None:
            try:
                self.web.file_service(self.agent.config).commit_root(new_root)
            except RootError as exc:
                log.warning("file root could not be stored: %s", exc)  # the next request registers it again
        for key in sorted(changes):  # who changed which key, never the value (B9 W3)
            try:
                record_change(self.agent.config.state_dir, person=self.user or "?", actor="person", area="settings",
                              op="set", target=key)
            except OSError as exc:
                log.warning("settings audit failed: %s", type(exc).__name__)
        self.web.events.publish("settings.changed", {"revision": new_revision, "keys": sorted(changes)})
        if sensitive:
            self._notice(f"web: {self.user} changed {', '.join(sorted(sensitive))} from {self._address()}",
                     code="settings", person=self.user)
        # most of the running service reads the start configuration, so a change applies with the next start, except
        # for the keys in `applies_now`: their readers take the saved settings on every use
        self._json(200, {"revision": new_revision, "applies": "after restart",
                         "applies_now": sorted(set(changes) & layers.APPLIES_NOW_KEYS),
                         "restart_keys": sorted(set(changes) & layers.RESTART_KEYS)})

    # --- file management (D1b): ids and names only, no content, no paths ---

    def _files_context(self) -> tuple[FileService, object] | None:
        """(service, root record or None) or None after an answer was sent (module off, no right, rate limit)."""
        config = self.agent.config
        if "files" not in config.modules:
            self._json(404, {"error": "not found"})
            return None
        wait = self.web.file_rate.hit(self.session_token or "")  # every file read counts, refused ones too (D2)
        if wait:
            self._rate_limited(wait)
            return None
        if not allowed(self._role(), "files.view", own=False):  # D1b: no per-person root list yet, owners only
            self._json(403, {"error": "forbidden"})
            return None
        service = self.web.file_service(config)
        return service, service.active(layers.merged_environ(config.state_dir).get("PA_FILES_ROOT"))

    def _files_answer(self, service: FileService, rec: object, call) -> None:  # noqa: ANN001
        empty = {"root": None, "entries": [], "total": 0, "next_offset": None, "complete": True, "truncated": False,
                 "path": []}
        if rec is None:
            self._json(200, empty)
            return
        try:
            result = call()
        except FileNotFound:
            self._json(404, {"error": "not found"})
        except StaleError:
            self._json(409, {"error": "changed, reload the folder"})
        except RootError:
            self._json(409, {"error": "the file root is not available"})
        except InvalidName:
            self._json(400, {"error": "invalid request"})
        except LimitError:
            self._reply(503, {"error": "busy, try again"}, extra={"Retry-After": "2"})
        except FilesError:  # review A6: any other refusal gets a fixed answer instead of a bare 500
            self._json(500, {"error": "the request failed"})
        else:
            self._json(200, {"root": service.public_root(rec), **result})

    def _web_files_list(self, params: dict, query: str, body: bytes) -> None:
        context = self._files_context()
        if context is None:
            return
        service, rec = context
        args = urllib.parse.parse_qs(query, max_num_fields=10)
        parent = args.get("parent", [""])[0]
        if parent and not FILE_ID_RE.fullmatch(parent):
            self._json(404, {"error": "not found"})
            return
        self._files_answer(service, rec, lambda: service.list_dir(
            rec, parent, args.get("offset", ["0"])[0], args.get("limit", ["200"])[0]))

    def _web_files_search(self, params: dict, query: str, body: bytes) -> None:
        context = self._files_context()
        if context is None:
            return
        service, rec = context
        args = urllib.parse.parse_qs(query, max_num_fields=10)
        self._files_answer(service, rec, lambda: service.search(
            rec, args.get("q", [""])[0], args.get("label", [""])[0], args.get("offset", ["0"])[0],
            args.get("limit", ["200"])[0]))

    # --- ordering (D3): labels, rename, move, folders, copy, journal and undo; no deletion anywhere ---

    def _files_write(self, body: bytes, need_match: bool, extra_actions: tuple[str, ...] = (),
                     empty_ok: bool = False) -> tuple[FileService, object, dict, str | None] | None:
        """(service, root record, JSON body, If-Match) or None after an answer was sent.

        Order of the refusals: module off 404, role 403, bad body 400, missing If-Match 428, malformed
        If-Match 400, no root 404. Session, CSRF, same origin and the write rate limit were applied
        by `_dispatch` for every POST before this runs. `extra_actions` are further rights the role
        needs (the trash: files.trash, permanent delete: files.purge); `empty_ok` lets a call without
        any body (DELETE) through as an empty request.
        """
        config = self.agent.config
        if "files" not in config.modules:
            self._json(404, {"error": "not found"})
            return None
        role = self._role()
        if not (allowed(role, "files.view", own=False) and allowed(role, "files.organize", own=False)
                and all(allowed(role, action, own=False) for action in extra_actions)):
            self._json(403, {"error": "forbidden"})  # D3: no per-person root yet, so owners only
            return None
        payload = {} if (empty_ok and not body) else self._payload(body)
        if payload is None:
            self._json(400, {"error": "invalid request"})
            return None
        wanted = None
        if need_match:
            header = self.headers.get("If-Match")
            if header is None:
                self._json(428, {"error": "If-Match is required"})
                return None
            wanted = strict_if_match(header)
            if wanted is None:
                self._json(400, {"error": "invalid If-Match"})
                return None
        service = self.web.file_service(config)
        rec = service.active(layers.merged_environ(config.state_dir).get("PA_FILES_ROOT"))
        if rec is None:
            self._json(404, {"error": "not found"})
            return None
        return service, rec, payload, wanted

    def _organize(self, params: dict, body: bytes, op: str, call, *, need_match: bool = True,  # noqa: ANN001
                  need_id: bool = True, gate: bool = False, extra_actions: tuple[str, ...] = (),
                  empty_ok: bool = False, target_of=None) -> None:  # noqa: ANN001
        """Run one ordering change and answer; audit line (op, actor, id) only after it succeeded.

        `target_of(result)` gives the audit target and count when the result is no single entry (the
        trash clean-up); the audit never gets a name.
        """
        context = self._files_write(body, need_match, extra_actions, empty_ok)
        if context is None:
            return
        service, rec, payload, wanted = context
        fid = params.get("id", "")
        if need_id and not FILE_ID_RE.fullmatch(fid):
            self._json(404, {"error": "not found"})
            return
        organizer = self.web.file_organizer(self.agent.config)
        if gate and not self.web.transfers.try_enter():  # a copy reads and writes a whole file
            self._reply(503, {"error": "busy, try again"}, extra={"Retry-After": "2"})
            return
        try:
            result = call(organizer, rec, fid, payload, wanted)
        except FileNotFound:
            self._json(404, {"error": "not found"})
        except Precondition as exc:
            extra = {"ETag": etag_header(exc.current)} if exc.current else None
            self._reply(412, {"error": "changed, reload", "etag": exc.current}, extra=extra)
        except StaleError:
            self._json(409, {"error": "changed, reload the folder"})
        except Conflict as exc:
            self._json(409, {"error": "name taken", "suggestion": exc.suggestion})
        except NotUndoable as exc:
            self._json(409, {"error": "cannot be undone", "reason": str(exc)})
        except filetrash.OriginMissing:
            self._json(409, {"error": "origin folder missing"})
        except filetrash.TooMany as exc:  # F-04: the person confirms the exact count and sends it again as `files`
            self._json(409, {"error": "too many files", "files": exc.count, "limit": filetrash.MAX_PERMANENT_FILES,
                             "reason": "more files than the limit: send the current number as `files` to confirm"})
        except QuotaError:
            self._json(507, {"error": "the file area is full"})
        except RootError:
            self._json(409, {"error": "the file root is not available"})
        except InvalidName as exc:
            self._json(400, {"error": "invalid request", "reason": str(exc)})
        except FilesBusy:  # review A7: a class, not a look at the message text
            self._reply(503, {"error": "busy, try again"}, extra={"Retry-After": "2"})
        except LimitError as exc:
            self._json(400, {"error": "invalid request", "reason": str(exc)})
        except OpError:
            self._json(500, {"error": "the change failed"})
        else:
            try:  # ids and fixed words only, never a name (MB621)
                target, count = target_of(result) if target_of else (f"file:{result['id']}", None)
                record_change(self.agent.config.state_dir, person=self.user or "?", actor="person", area="files",
                              op=op, target=target, count=count)
            except OSError:
                log.warning("audit line for a file change could not be written")
            self._files_changed(rec)
            self._json(200, {"root": service.public_root(rec), "entry": result})
        finally:
            if gate:
                self.web.transfers.leave()

    def _files_changed(self, rec: object) -> None:
        """Tell the open screens that the file area changed (D7): the root id only, never a name or a path.

        The one place for it: every successful write (organize, trash, restore, purge, empty, undo, upload) calls this.
        """
        self.web.events.publish("files.changed", {"root": rec.root_id})

    def _web_files_labels(self, params: dict, query: str, body: bytes) -> None:
        self._organize(params, body, "label", lambda o, rec, fid, data, tag: o.label(
            rec, fid, data.get("labels"), tag, self.user or "?"))

    def _web_files_rename(self, params: dict, query: str, body: bytes) -> None:
        self._organize(params, body, "rename", lambda o, rec, fid, data, tag: o.rename(
            rec, fid, data.get("name"), tag, self.user or "?"))

    def _web_files_move(self, params: dict, query: str, body: bytes) -> None:
        self._organize(params, body, "move", lambda o, rec, fid, data, tag: o.move(
            rec, fid, data.get("parent"), tag, self.user or "?"))

    def _web_files_copy(self, params: dict, query: str, body: bytes) -> None:
        self._organize(params, body, "copy", lambda o, rec, fid, data, tag: o.copy(
            rec, fid, data.get("parent"), data.get("name"), tag, self.user or "?"), gate=True)

    def _web_files_folders(self, params: dict, query: str, body: bytes) -> None:
        self._organize(params, body, "mkdir", lambda o, rec, fid, data, tag: o.mkdir(
            rec, data.get("parent"), data.get("name"), self.user or "?"), need_match=False, need_id=False)

    def _web_files_undo(self, params: dict, query: str, body: bytes) -> None:
        number = params.get("id", "")
        self._organize({}, body, "undo", lambda o, rec, fid, data, tag: o.undo(
            rec, int(number) if number.isdigit() and len(number) < 10 else None, self.user or "?"),
            need_match=False, need_id=False)

    def _files_read_rate(self) -> bool:
        """True when the read may go on; otherwise the 429 is sent (journal and trash list count like every file read, F-06)."""
        wait = self.web.file_rate.hit(self.session_token or "")
        if wait:
            self._rate_limited(wait)
            return False
        return True

    def _web_files_journal(self, params: dict, query: str, body: bytes) -> None:
        config = self.agent.config
        if "files" not in config.modules:
            self._json(404, {"error": "not found"})
            return
        if not self._files_read_rate():
            return
        role = self._role()
        if not (allowed(role, "files.view", own=False) and allowed(role, "files.organize", own=False)):
            self._json(403, {"error": "forbidden"})
            return
        service = self.web.file_service(config)
        rec = service.active(layers.merged_environ(config.state_dir).get("PA_FILES_ROOT"))
        if rec is None:
            self._json(200, {"root": None, "entries": []})
            return
        try:
            entries = self.web.file_organizer(config).journal(rec)
        except RootError:
            self._json(409, {"error": "the file root is not available"})
        except LimitError:
            self._reply(503, {"error": "busy, try again"}, extra={"Retry-After": "2"})
        else:
            self._json(200, {"root": service.public_root(rec), "entries": entries})

    # --- the trash (D5): move in, list, restore, delete for good (fresh second factor); owners only ---

    @staticmethod
    def _trash_number(params: dict) -> int | None:
        number = params.get("nr", "")
        return int(number) if number.isdigit() and len(number) < 10 else None

    def _web_files_trash(self, params: dict, query: str, body: bytes) -> None:
        self._organize(params, body, "trash", lambda o, rec, fid, data, tag: o.trash(
            rec, fid, tag, self.user or "?"), extra_actions=("files.trash",))

    def _web_files_trash_restore(self, params: dict, query: str, body: bytes) -> None:
        number = self._trash_number(params)
        self._organize({}, body, "restore", lambda o, rec, fid, data, tag: o.restore(
            rec, number, self.user or "?", data["parent"] if "parent" in data else ORIGIN, data.get("name")),
            need_match=False, need_id=False, extra_actions=("files.trash",), empty_ok=True)

    def _web_files_trash_purge(self, params: dict, query: str, body: bytes) -> None:
        number = self._trash_number(params)
        self._organize({}, body, "purge", lambda o, rec, fid, data, tag: o.purge(
            rec, number, self.user or "?", confirmed_files=data.get("files")),
                       need_match=False, need_id=False, extra_actions=("files.trash", "files.purge"), empty_ok=True,
                       target_of=lambda result: (f"trash:{number}", result["removed"]))

    def _web_files_trash_empty(self, params: dict, query: str, body: bytes) -> None:
        context = {"root": ""}

        def target_of(result: dict) -> tuple[str, int]:
            return f"root:{context['root']}", result["removed"]

        def call(o, rec, fid, data, tag):  # noqa: ANN001, ANN202
            context["root"] = rec.root_id
            return o.empty_trash(rec, self.user or "?", confirmed_files=data.get("files"))

        self._organize({}, body, "empty", call, need_match=False, need_id=False,
                       extra_actions=("files.trash", "files.purge"), empty_ok=True, target_of=target_of)

    def _web_files_trash_list(self, params: dict, query: str, body: bytes) -> None:
        config = self.agent.config
        if "files" not in config.modules:
            self._json(404, {"error": "not found"})
            return
        if not self._files_read_rate():
            return
        role = self._role()
        if not all(allowed(role, action, own=False) for action in ("files.view", "files.organize", "files.trash")):
            self._json(403, {"error": "forbidden"})
            return
        service = self.web.file_service(config)
        rec = service.active(layers.merged_environ(config.state_dir).get("PA_FILES_ROOT"))
        if rec is None:
            self._json(200, {"root": None, "entries": [], "total": 0, "bytes": 0})
            return
        try:
            listing = self.web.file_organizer(config).trash_list(rec)
        except RootError:
            self._json(409, {"error": "the file root is not available"})
        except LimitError:
            self._reply(503, {"error": "busy, try again"}, extra={"Retry-After": "2"})
        else:
            self._json(200, {"root": service.public_root(rec), **listing})

    # --- upload (D4): one raw PUT stream into a folder; the body is read here, never by `_dispatch` ---

    def _discard_body(self, length: int) -> None:
        """Read an unwanted small body so the answer to an early refusal is not lost in a connection reset."""
        if not 0 < length <= DRAIN_MAX_BYTES:
            return
        try:
            self.connection.settimeout(DRAIN_TIMEOUT_S)
            self.rfile.read(length)
        except (OSError, ValueError):
            pass

    def _upload_name(self, query: str) -> str | None:
        """The percent-decoded `name` of the query (exactly one parameter, no `+` decoding), None if unusable."""
        if len(query) > MAX_UPLOAD_QUERY or not query.startswith("name="):
            return None
        raw = query[len("name="):]
        if "&" in raw or "=" in raw or "#" in raw:
            return None
        try:
            return urllib.parse.unquote(raw, errors="strict")
        except UnicodeDecodeError:
            return None

    def _upload_length(self) -> tuple[int | None, int, str]:
        """(length, status, message): the announced length of the body or the refusal for it (411/400)."""
        if self.headers.get("Transfer-Encoding") is not None:
            return None, 411, "Content-Length is required"
        values = self.headers.get_all("Content-Length") or []
        if not values:
            return None, 411, "Content-Length is required"
        text = values[0].strip()
        if len(values) != 1 or not text.isascii() or not text.isdigit() or len(text) > 12:
            return None, 400, "invalid Content-Length"
        return int(text), 200, ""

    def _extra_waiting(self) -> bool:
        """Whether bytes are already waiting behind the announced length (a heuristic: only bytes that arrived)."""
        sock = self.connection
        before = sock.gettimeout()
        try:
            sock.settimeout(0)
            try:
                return bool(self.rfile.peek(1))
            except (OSError, ValueError):
                return False
        finally:
            try:
                sock.settimeout(before)
            except OSError:
                pass

    def _web_files_upload(self, params: dict, query: str, body: bytes) -> None:
        """PUT /api/files/folders/<id>/upload?name=<percent-encoded>: the raw bytes become a new file.

        Order of the refusals: module off 404, role 403, name 400, Content-Length missing 411 (or
        malformed 400), too large 413 (before any byte is read), folder or root unknown 404, name taken
        409, quota or disk 507, content against extension 415, too many transfers at once 503.
        Session, CSRF, same origin and the write rate limit were applied by `_dispatch`.
        """
        self.close_connection = True  # a stream is never reused: whatever is left on the socket is dropped
        config = self.agent.config
        if "files" not in config.modules:
            self._json(404, {"error": "not found"})
            return
        role = self._role()
        if not (allowed(role, "files.view", own=False) and allowed(role, "files.upload", own=False)):
            self._json(403, {"error": "forbidden"})  # D4: no per-person root yet, so owners only
            return
        name = self._upload_name(query)
        if name is not None:
            try:
                name = check_name(name)
            except InvalidName:
                name = None
        if name is None:
            self._json(400, {"error": "invalid name"})
            return
        length, status, message = self._upload_length()
        if length is None:
            self._json(status, {"error": message})
            return
        if length > min(fileupload.MAX_UPLOAD_BYTES, fileupload.UPLOAD_CEILING_BYTES):
            self._json(413, {"error": "the file is too large", "max_bytes": fileupload.MAX_UPLOAD_BYTES})
            self._discard_body(length)
            return
        service = self.web.file_service(config)
        rec = service.active(layers.merged_environ(config.state_dir).get("PA_FILES_ROOT"))
        folder = params.get("id", "")
        if rec is not None and folder == rec.root_id:
            folder = ""
        if rec is None or (folder and not FILE_ID_RE.fullmatch(folder)):
            self._json(404, {"error": "not found"})
            self._discard_body(length)
            return
        organizer = self.web.file_organizer(config)
        try:
            organizer.upload_check(rec, folder, name, length)
        except FilesError as exc:
            self._upload_refused(exc)
            self._discard_body(length)
            return
        if not self.web.transfers.try_enter():  # an upload holds a thread for as long as it lasts
            self._reply(503, {"error": "busy, try again"}, extra={"Retry-After": "2"})
            self._discard_body(length)
            return
        try:
            result = organizer.upload(rec, folder, name, length, self.rfile.read, self.user or "?",
                                      magic=magic_ok, extra_waiting=self._extra_waiting)
        except FilesError as exc:
            self._upload_refused(exc)
        else:
            try:  # ids and fixed words only, never a name or content (MB621)
                record_change(config.state_dir, person=self.user or "?", actor="person", area="files",
                              op="upload", target=f"file:{result['id']}")
            except OSError:
                log.warning("audit line for a file change could not be written")
            self._files_changed(rec)
            self._json(200, {"root": service.public_root(rec), "entry": result})
        finally:
            self.web.transfers.leave()

    def _upload_refused(self, exc: Exception) -> None:
        """Answer a refused upload; fixed words only (never a name, a path or content)."""
        try:
            if isinstance(exc, Conflict):
                self._json(409, {"error": "name taken", "suggestion": exc.suggestion})
            elif isinstance(exc, fileupload.TooLarge):
                self._json(413, {"error": "the file is too large", "max_bytes": fileupload.MAX_UPLOAD_BYTES})
            elif isinstance(exc, fileupload.TypeMismatch):
                self._json(415, {"error": "the content does not fit the file type"})
            elif isinstance(exc, fileupload.BadLength):
                self._json(400, {"error": "the body does not match Content-Length"})
            elif isinstance(exc, fileupload.TooSlow):
                self._json(408, {"error": "the upload was too slow and was stopped; try again with a better connection"})
            elif isinstance(exc, fileupload.Aborted):
                self._json(400, {"error": "the upload was interrupted"})
            elif isinstance(exc, QuotaError):
                self._json(507, {"error": "the file area is full", "reason": str(exc)})
            elif isinstance(exc, RootError):
                self._json(409, {"error": "the file root is not available"})
            elif isinstance(exc, FileNotFound):
                self._json(404, {"error": "not found"})
            elif isinstance(exc, StaleError):
                self._json(409, {"error": "changed, try again"})
            elif isinstance(exc, InvalidName):
                self._json(400, {"error": "invalid request", "reason": str(exc)})
            elif isinstance(exc, FilesBusy):  # review A7: a class, not a look at the message text
                self._reply(503, {"error": "busy, try again"}, extra={"Retry-After": "2"})
            elif isinstance(exc, LimitError):
                self._json(400, {"error": "invalid request", "reason": str(exc)})
            else:
                self._json(500, {"error": "the upload failed"})
        except OSError:
            pass  # the sender is gone; the answer has no reader

    # --- file content (D2): raw (inline only for safe raster images) and download (always an attachment) ---

    def _web_files_raw(self, params: dict, query: str, body: bytes) -> None:
        self._serve_file(params, inline_allowed=True)

    def _web_files_download(self, params: dict, query: str, body: bytes) -> None:
        self._serve_file(params, inline_allowed=False)

    def _serve_file(self, params: dict, inline_allowed: bool) -> None:
        context = self._files_context()
        if context is None:
            return
        service, rec = context
        fid = params.get("id", "")
        if rec is None or not FILE_ID_RE.fullmatch(fid):  # unknown, foreign and locked ids all look the same
            self._json(404, {"error": "not found"})
            return
        if self.headers.get("Range") is not None:  # one whole answer only (ranges come with audio and video)
            self._json(416, {"error": "ranges are not supported"})
            return
        if not self.web.transfers.try_enter():  # only a few deliveries at once: the listener has 32 threads
            self._reply(503, {"error": "busy, try again"}, extra={"Retry-After": "2"})
            return
        try:
            self._deliver_file(service, rec, fid, inline_allowed)
        finally:
            self.web.transfers.leave()

    def _deliver_file(self, service: FileService, rec: object, fid: str, inline_allowed: bool) -> None:
        try:
            wanted = self.headers.get("If-None-Match")
            if wanted:  # a revalidation: judged on the disk (fstat), nothing is read
                meta = service.resolve(rec, fid)
                if meta["kind"] != "file":
                    raise FileNotFound()
                if etag_matches(wanted, meta["etag"]):
                    self.send_response(304)
                    self.send_header("ETag", etag_header(meta["etag"]))
                    self.send_header("Cache-Control", CACHE_CONTROL)
                    self.end_headers()
                    return
            data, meta = service.read(rec, fid)
        except FileNotFound:
            self._json(404, {"error": "not found"})
            return
        except StaleError:
            self._json(409, {"error": "changed, reload the folder"})
            return
        except RootError:
            self._json(409, {"error": "the file root is not available"})
            return
        except FilesBusy:  # C3-04: Busy is a LimitError, but a busy area is no oversized file
            self._reply(503, {"error": "busy, try again"}, extra={"Retry-After": "2"})
            return
        except LimitError:
            self._json(413, {"error": "the file is too large"})
            return
        if self.web.file_bulk.note(self.session_token or ""):
            self._bulk_read_notice()
        content_type, inline = classify(meta["name"], data)
        service.note_mime(rec, fid, content_type)
        disposition = "inline" if inline and inline_allowed else "attachment"
        self.send_response(200)
        for name, value in (
            ("Content-Type", content_type),
            ("Content-Length", str(len(data))),
            ("Content-Disposition", content_disposition(disposition, meta["name"])),
            ("ETag", etag_header(meta["etag"])),
            ("Cache-Control", CACHE_CONTROL),
            ("Content-Security-Policy", FILE_CSP),
            ("X-Content-Type-Options", "nosniff"),
            ("Cross-Origin-Resource-Policy", "same-origin"),
        ):
            self.send_header(name, value)
        self.end_headers()
        try:
            self.wfile.write(data)
        except OSError as exc:  # the browser went away: nothing to answer any more
            log.info("file delivery cut off: %s", type(exc).__name__)

    def _bulk_read_notice(self) -> None:
        """One audit line and one notice when a session reads more than BULK_FILES files in BULK_WINDOW_S (no names)."""
        try:
            record_change(self.agent.config.state_dir, person=self.user or "?", actor="person", area="files",
                          op="bulk_read")
        except OSError as exc:
            log.warning("files audit failed: %s", type(exc).__name__)
        self._notice(f"web: {self.user} read more than {BULK_FILES} files within {BULK_WINDOW_S // 60} minutes "
                     f"from {self._address()}", key=f"files-bulk:{self.user}")

    # --- passkeys (L1-4) ---

    def _rp_id(self) -> str:
        return urllib.parse.urlsplit(self.agent.config.web_origin or "").hostname or ""

    def _web_passkeys(self, params: dict, query: str, body: bytes) -> None:
        keys = self.web.accounts.passkeys(self.user or "")
        self._json(200, {"passkeys": [{"id": k.get("id"), "name": k.get("name"), "created": k.get("created")}
                                      for k in keys]})

    def _web_passkey_begin(self, params: dict, query: str, body: bytes) -> None:
        user = self.user or ""
        challenge = b64url(secrets.token_bytes(32))
        self.web.pending_passkey.put(challenge, key="reg:" + (self.session_token or ""))
        self._json(200, {"publicKey": {
            "challenge": challenge, "rp": {"id": self._rp_id(), "name": "Personal Agent"},
            "user": {"id": b64url(self.web.accounts.user_handle(user)), "name": user, "displayName": user},
            "pubKeyCredParams": [{"type": "public-key", "alg": alg} for alg in ALGORITHMS],
            "authenticatorSelection": {"residentKey": "required", "userVerification": "required"},
            "attestation": "none", "timeout": 300000,
            "excludeCredentials": [{"type": "public-key", "id": k.get("id")}
                                   for k in self.web.accounts.passkeys(user)]}})

    def _web_passkey_finish(self, params: dict, query: str, body: bytes) -> None:
        data = self._payload(body)
        challenge = self.web.pending_passkey.get("reg:" + (self.session_token or ""), take=True)
        if data is None or challenge is None:
            self._json(409, {"error": "start adding the passkey again"})
            return
        try:
            new = verify_registration(unb64url(data.get("clientDataJSON")), unb64url(data.get("attestationObject")),
                                      unb64url(challenge), self.agent.config.web_origin or "", self._rp_id())
            self.web.accounts.add_passkey(self.user or "", new.credential_id, new.public_key, new.algorithm,
                                          new.sign_count, str(data.get("name") or "passkey"))
        except (WebAuthnError, AuthError) as exc:
            self._json(400, {"error": str(exc)})
            return
        self._notice(f"web: {self.user} added a passkey from {self._address()}", code="passkey_add", person=self.user)
        self._json(200, {"ok": True})

    def _web_passkey_delete(self, params: dict, query: str, body: bytes) -> None:
        data = self._payload(body) or {}
        cid = data.get("id")
        if not isinstance(cid, str) or not self.web.accounts.remove_passkey(self.user or "", cid):
            self._json(404, {"error": "no such passkey"})
            return
        self._notice(f"web: {self.user} removed a passkey", code="passkey_remove", person=self.user)
        self._json(200, {"ok": True})

    def _web_login_passkey_begin(self, params: dict, query: str, body: bytes) -> None:
        wait = self.web.passkey_rate.hit(self._address())  # public route: every call counts (C3-05)
        if wait:
            self._rate_limited(wait)
            return
        challenge = b64url(secrets.token_bytes(32))
        self.web.pending_passkey_login.put("login", key=challenge)
        self._json(200, {"publicKey": {"challenge": challenge, "rpId": self._rp_id(), "userVerification": "required",
                                       "timeout": 300000, "allowCredentials": []}})

    def _web_login_passkey_finish(self, params: dict, query: str, body: bytes) -> None:
        """Passkey sign-in: no password, no lockout (a passkey cannot be guessed, G4), one challenge use."""
        data = self._payload(body)
        try:
            if data is None:
                raise WebAuthnError("malformed passkey response")
            client = unb64url(data.get("clientDataJSON"), 4096)
            sent = json.loads(client.decode("utf-8")).get("challenge")
            if not isinstance(sent, str) or self.web.pending_passkey_login.get(sent, take=True) != "login":
                raise WebAuthnError("the passkey challenge does not match")
            credential_id = unb64url(data.get("id"), 1024)
            found = self.web.accounts.find_passkey(credential_id)
            if found is None:
                raise WebAuthnError("unknown passkey")
            user, stored = found
            handle = data.get("userHandle")
            if handle not in (None, "") and unb64url(handle, 64) != self.web.accounts.user_handle(user):
                raise WebAuthnError("the passkey belongs to another account")
            count = verify_assertion(client, unb64url(data.get("authenticatorData")), unb64url(data.get("signature"), 1024),
                                     unb64url(sent), self.agent.config.web_origin or "", self._rp_id(),
                                     unb64url(str(stored.get("cose", ""))), int(stored.get("count", 0)))
        except (WebAuthnError, ValueError, UnicodeDecodeError, AttributeError, TypeError, RecursionError):
            self._json(401, {"error": "sign-in failed"})
            return
        self.web.accounts.update_passkey_count(user, credential_id, count)
        self._lift_code_lock(user, "passkey")
        self._signed_in(user, "passkey")

    def _web_logout(self, params: dict, query: str, body: bytes) -> None:
        self.web.sessions.end(self.session_token or "")
        self._reply(200, {"ok": True}, [cookie(SESSION_COOKIE, "", 0)], {"Clear-Site-Data": '"cache", "storage"'})

    def _web_logout_all(self, params: dict, query: str, body: bytes) -> None:
        ended = self.web.sessions.end_all(self.user or "")
        self._notice(f"web: {self.user} signed out everywhere ({ended} sessions)", code="signout_all", person=self.user)
        self._reply(200, {"ok": True, "ended": ended}, [cookie(SESSION_COOKIE, "", 0)],
                    {"Clear-Site-Data": '"cache", "storage"'})

    def _setup_guard(self, data: dict | None) -> tuple[str, str] | None:
        """(token, user) of a valid setup link, or None after an answer was sent."""
        key = "setup@" + self._address()  # per address only: a 256-bit link needs no global cap (review N1)
        wait = self.web.lockout.attempt(key, self._address())
        if wait:
            self._too_many(wait)
            return None
        token = data.get("token") if data else None
        user = self.web.accounts.setup_user(token)
        if user is None:
            self._json(401, {"error": "the setup link is invalid or expired"})
            return None
        self.web.lockout.success(key, self._address())
        return token, user  # type: ignore[return-value]

    def _web_setup_begin(self, params: dict, query: str, body: bytes) -> None:
        found = self._setup_guard(self._payload(body))
        if found is None:
            return
        token, user = found
        secret = self.web.pending_setup.get(token) or new_totp_secret()
        self.web.pending_setup.put(secret, key=token)
        self._json(200, {"user": user, "totp_secret": secret, "otpauth_uri": otpauth_uri(secret, user)})

    def _web_setup_finish(self, params: dict, query: str, body: bytes) -> None:
        data = self._payload(body)
        found = self._setup_guard(data)
        if found is None:
            return
        token, user = found
        secret = self.web.pending_setup.get(token)
        if secret is None:
            self._json(409, {"error": "start the setup again"})
            return
        try:
            user, codes = self.web.accounts.finish_setup(token, data.get("password"), secret, data.get("code"))
        except AuthError as exc:
            self.web.lockout.attempt("setup@" + self._address(), self._address())
            self._json(400, {"error": str(exc)})
            return
        self.web.pending_setup.get(token, take=True)
        session = self.web.sessions.create(user)
        role = (self.web.accounts.get(user) or {}).get("role")
        self._notice(f"web: account {user} set up from {self._address()}", code="account", person=user)
        self._reply(200, {"authenticated": True, "user": user, "role": role, "csrf": csrf_token(session),
                          "recovery_codes": codes},
                    [cookie(SESSION_COOKIE, session, SESSION_MAX_S),
                     cookie(DEVICE_COOKIE, device_token(self.web.key, user), DEVICE_MAX_S)])

    def _web_app(self, params: dict, query: str, body: bytes) -> None:
        target = static_file(self.dist_dir, params["rest"])
        if target is None:
            self._json(404, {"error": "not found"})
            return
        data = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", STATIC_TYPES[target.suffix.lower()])
        self.send_header("Content-Length", str(len(data)))
        hashed = params["rest"].startswith(IMMUTABLE_PREFIX)
        self.send_header("Cache-Control", IMMUTABLE_CACHE if hashed else "no-cache")  # the shell is always revalidated
        self.end_headers()
        self.wfile.write(data)

    def _web_approve_page(self, params: dict, query: str, body: bytes) -> None:
        self._approve_page(params["id"])

    def _web_approve_post(self, params: dict, query: str, body: bytes) -> None:
        self._approve_post(params["id"], body)

    def _web_twilio(self, params: dict, query: str, body: bytes) -> None:
        self._twilio(urllib.parse.urlsplit(self.path).path, body)

    def _web_chat_post(self, params: dict, query: str, body: bytes) -> None:
        self._chat_post(body)

    def _web_chat_result(self, params: dict, query: str, body: bytes) -> None:
        self._chat_result(params["id"], query)


class BoundedThreadingHTTPServer(ThreadingHTTPServer):
    """A thread per request, but at most `max_threads` at once; beyond that 503 without a thread."""

    def __init__(self, address: tuple[str, int], handler: type, max_threads: int = MAX_THREADS) -> None:
        super().__init__(address, handler)
        self._slots = threading.BoundedSemaphore(max_threads)

    def process_request(self, request, client_address) -> None:  # noqa: ANN001 - socketserver signature
        if not self._slots.acquire(blocking=False):
            try:
                request.sendall(BUSY_RESPONSE)
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address) -> None:  # noqa: ANN001
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def handle_error(self, request, client_address) -> None:  # noqa: ANN001
        """Only the type, never a traceback with request data (review N4)."""
        log.warning("web connection failed: %s", getattr(sys.exc_info()[0], "__name__", "?"))


def make_web_server(agent: Agent, max_threads: int = MAX_THREADS) -> BoundedThreadingHTTPServer:
    state = WebState(agent.config.state_dir)

    def may_receive(person: str, ref: str = "") -> bool:  # approval notices only to people who may decide them
        role = str((state.accounts.get(person) or {}).get("role", ""))
        if allowed(role, "approve.level3"):
            return True
        entry = agent.approvals.get(ref) if agent.approvals is not None and ref else None
        return entry is not None and may_see_approval(role, person, entry.level, entry.initiator)

    def notice_recipients(person: str) -> set[str]:  # security notices: the person concerned and every owner (2d)
        return {person} | {user for user, role, *_ in state.accounts.people() if allowed(role, "settings.edit")}

    state.push = PushSender(Subscriptions(agent.config.state_dir), VapidKeys.load_or_create(agent.config.state_dir),
                            agent.config.web_origin or "", agent.config.language, may_receive,
                            recipients=notice_recipients, stats=NotifyStats(agent.config.state_dir))
    if agent.approvals is not None:
        agent.approvals.listeners.append(state.events.approval_listener)
        agent.approvals.listeners.append(state.push.approval_listener)
    handler = type("BoundWebHandler", (WebHandler,), {"agent": agent, "web": state})
    return BoundedThreadingHTTPServer((agent.config.bind_host, agent.config.web_port), handler, max_threads)


def start_web_listener(agent: Agent) -> tuple[BoundedThreadingHTTPServer, threading.Thread]:
    server = make_web_server(agent)
    thread = threading.Thread(target=server.serve_forever, daemon=True, name="web-listener")
    thread.start()
    log.info("web listener on %s:%s for %s", agent.config.bind_host, agent.config.web_port, agent.config.web_origin)
    return server, thread
