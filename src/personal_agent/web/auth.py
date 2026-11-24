"""Accounts, passwords, TOTP, recovery codes, sessions and lockouts of the web app (design gate G4).

Standard library only. Files live in state_dir/web/ (0700), each 0600, written atomically under a
lock: users.json (accounts) and sessions.json (only hashes of session tokens).

- The first account comes from the CLI (`personal-agent web init`), which prints a one-time setup
  link (15 min). There is no open sign-up page.
- Passwords: scrypt (N=2^17, r=8, p=1, 16-byte salt), at least 12 characters, at most two
  computations at once so a login flood cannot exhaust memory.
- A second factor is required: TOTP (RFC 6238, 30 s, 6 digits, one step of drift, every code once)
  or, from L1-4, a passkey. Ten recovery codes, stored as hashes, shown once.
- Sessions: 32 random bytes in a `__Host-` cookie; the server keeps only the SHA-256. 12 h idle,
  7 days at most; "sign out everywhere" drops all sessions of the person. The CSRF token is derived
  from the session token (HMAC), so nothing extra is stored.
- Lockouts: per account and client address the wait grows after the fifth failure (1, 2, 4 ... 60
  min); per account at most 20 failures an hour over all addresses. Kept in memory: a restart clears
  them, which an attacker cannot trigger from outside.
"""

from __future__ import annotations

import base64
import fcntl
import hashlib
import hmac
import os
import re
import secrets
import struct
import threading
import time
import urllib.parse
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path

from ..roles import Role
from ..statefiles import read_private_json, write_private_json

WEB_SUBDIR = "web"
USERS_FILE = "users.json"
SESSIONS_FILE = "sessions.json"
VERSION = 1
MAX_FILE_BYTES = 256 * 1024
USER_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
MIN_PASSWORD = 12
MAX_PASSWORD = 1024
SCRYPT_N = 2 ** 17
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_MAXMEM = 256 * 1024 * 1024
SETUP_TTL_S = 15 * 60
PENDING_TTL_S = 5 * 60
SESSION_IDLE_S = 12 * 3600
SESSION_MAX_S = 7 * 24 * 3600
SESSION_TOUCH_S = 300
MAX_SESSIONS_PER_USER = 20
TOTP_STEP_S = 30
TOTP_DIGITS = 6
RECOVERY_CODES = 10
FREE_FAILURES = 5
MAX_WAIT_S = 3600
ACCOUNT_FAILURES_PER_HOUR = 20
MAX_TRACKED = 10_000
SESSION_COOKIE = "__Host-pa_session"
PENDING_COOKIE = "__Host-pa_pending"

_SCRYPT_SLOTS = threading.BoundedSemaphore(2)
_B32 = "abcdefghijklmnopqrstuvwxyz234567"  # the base32 alphabet  # pragma: allowlist secret


class AuthError(ValueError):
    """A refused step; the message is safe to show and never names which part was wrong."""


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def web_dir(state_dir: Path) -> Path:
    return Path(state_dir) / WEB_SUBDIR


# --- passwords ------------------------------------------------------------------------------------------


def _scrypt(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    with _SCRYPT_SLOTS:
        return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p, maxmem=SCRYPT_MAXMEM, dklen=32)


def check_password_rules(password: object) -> str:
    if not isinstance(password, str) or not MIN_PASSWORD <= len(password) <= MAX_PASSWORD:
        raise AuthError(f"the password needs {MIN_PASSWORD} to {MAX_PASSWORD} characters")
    return password


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = _scrypt(password, salt, SCRYPT_N, SCRYPT_R, SCRYPT_P)
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${_b64(salt)}${_b64(digest)}"


def verify_password(password: object, stored: str | None) -> bool:
    """Constant work whether or not the account exists: unknown accounts check a dummy hash."""
    if not isinstance(password, str) or len(password) > MAX_PASSWORD:
        password = ""
    target = stored if isinstance(stored, str) else _dummy_hash()
    try:
        scheme, n, r, p, salt, digest = target.split("$")
        n, r, p = int(n), int(r), int(p)
        if scheme != "scrypt" or not (2 ** 10 <= n <= 2 ** 20 and 1 <= r <= 16 and 1 <= p <= 4):
            return False
        expected = _unb64(digest)
        computed = _scrypt(password, _unb64(salt), n, r, p)
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(computed, expected) and stored is not None


_DUMMY: dict[int, str] = {}


def _dummy_hash() -> str:
    if SCRYPT_N not in _DUMMY:
        _DUMMY[SCRYPT_N] = hash_password(secrets.token_urlsafe(16))
    return _DUMMY[SCRYPT_N]


# --- TOTP (RFC 6238) and recovery codes -----------------------------------------------------------------


def new_totp_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def _totp_key(secret_b32: str) -> bytes:
    return base64.b32decode(secret_b32.upper() + "=" * (-len(secret_b32) % 8))


def totp_code(secret_b32: str, step: int) -> str:
    digest = hmac.new(_totp_key(secret_b32), struct.pack(">Q", step), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(value % 10 ** TOTP_DIGITS).zfill(TOTP_DIGITS)


def totp_step(now: float) -> int:
    return int(now // TOTP_STEP_S)


def match_totp(secret_b32: str, code: object, now: float, last_step: int) -> int | None:
    """The matching step within one step of drift that was not used before, or None."""
    if not isinstance(code, str):
        return None
    code = code.strip().replace(" ", "")
    if not re.fullmatch(rf"[0-9]{{{TOTP_DIGITS}}}", code):
        return None
    current = totp_step(now)
    found = None
    for step in (current - 1, current, current + 1):
        if hmac.compare_digest(totp_code(secret_b32, step), code) and step > last_step:
            found = step
    return found


def otpauth_uri(secret_b32: str, user: str, issuer: str = "Personal Agent") -> str:
    label = urllib.parse.quote(f"{issuer}:{user}")
    query = urllib.parse.urlencode({"secret": secret_b32, "issuer": issuer, "algorithm": "SHA1",
                                    "digits": TOTP_DIGITS, "period": TOTP_STEP_S})
    return f"otpauth://totp/{label}?{query}"


def new_recovery_codes() -> list[str]:
    codes = []
    for _ in range(RECOVERY_CODES):
        raw = "".join(secrets.choice(_B32) for _ in range(12))
        codes.append(f"{raw[:4]}-{raw[4:8]}-{raw[8:]}")
    return codes


def _normalize_recovery(code: object) -> str | None:
    if not isinstance(code, str):
        return None
    raw = re.sub(r"[\s-]", "", code.lower())
    return raw if re.fullmatch(f"[{_B32}]{{12}}", raw) else None


def _recovery_hash(code: str) -> str:
    return _sha256("recovery:" + code)


# --- locked JSON files ----------------------------------------------------------------------------------


class _LockedFile:
    """Read-modify-write of one private JSON file under an flock."""

    def __init__(self, state_dir: Path, name: str, empty: Callable[[], dict]) -> None:
        self.directory = web_dir(state_dir)
        self.name = name
        self.empty = empty

    def read(self) -> dict:
        data = read_private_json(self.directory, self.name, MAX_FILE_BYTES, VERSION)
        return data if data is not None else self.empty()

    def update(self, change: Callable[[dict], object]) -> object:
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(self.directory / f".{self.name}.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
                     0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            data = self.read()
            result = change(data)
            if not write_private_json(self.directory, self.name, data):
                raise OSError("could not save " + self.name)
            return result
        finally:
            os.close(fd)


# --- accounts -------------------------------------------------------------------------------------------


class Accounts:
    """users.json: role, password hash, TOTP secret and last step, recovery hashes, setup link."""

    def __init__(self, state_dir: Path, clock: Callable[[], float] = time.time) -> None:
        self.file = _LockedFile(state_dir, USERS_FILE, lambda: {"version": VERSION, "users": {}})
        self.clock = clock

    def _users(self, data: dict) -> dict:
        users = data.get("users")
        if not isinstance(users, dict):
            users = data["users"] = {}
        return users

    def get(self, user: object) -> dict | None:
        if not isinstance(user, str) or not USER_RE.fullmatch(user):
            return None
        entry = self._users(self.file.read()).get(user)
        return entry if isinstance(entry, dict) else None

    def people(self) -> list[tuple[str, str, bool, bool, int]]:
        """(id, role, has password, has TOTP, recovery codes left) for the CLI."""
        rows = []
        for user, entry in sorted(self._users(self.file.read()).items()):
            if isinstance(entry, dict):
                rows.append((user, str(entry.get("role")), bool(entry.get("password")), bool(entry.get("totp")),
                             len(entry.get("recovery") or [])))
        return rows

    def owners(self) -> int:
        return sum(1 for _, role, _, _, _ in self.people() if role == Role.OWNER.value)

    def start_setup(self, user: str, role: Role | str = Role.OWNER, *, reset: bool = False) -> str:
        """A one-time setup token for a new account (or a reset one); every earlier factor is dropped."""
        if not USER_RE.fullmatch(user or ""):
            raise AuthError("the id may hold a-z, 0-9, - and _ (at most 32 characters)")
        role = Role(role).value
        token = secrets.token_urlsafe(32)
        now = self.clock()

        def change(data: dict) -> None:
            users = self._users(data)
            if user in users and not reset:
                raise AuthError("this account exists already; use reset")
            if user not in users and reset:
                raise AuthError("no such account")
            users[user] = {"role": role if not reset else users[user].get("role", role), "password": None,
                           "totp": None, "recovery": [], "created": users.get(user, {}).get("created", now),
                           "setup": {"hash": _sha256("setup:" + token), "expires": now + SETUP_TTL_S}}

        self.file.update(change)
        return token

    def setup_user(self, token: object) -> str | None:
        if not isinstance(token, str) or not 20 <= len(token) <= 100:
            return None
        wanted, now = _sha256("setup:" + token), self.clock()
        for user, entry in self._users(self.file.read()).items():
            setup = entry.get("setup") if isinstance(entry, dict) else None
            if (isinstance(setup, dict) and hmac.compare_digest(str(setup.get("hash", "")), wanted)
                    and now < float(setup.get("expires", 0))):
                return user
        return None

    def finish_setup(self, token: object, password: object, totp_secret: str, code: object) -> tuple[str, list[str]]:
        """Set password and TOTP from the setup link; (user, recovery codes shown once)."""
        user = self.setup_user(token)
        if user is None:
            raise AuthError("the setup link is invalid or expired")
        password = check_password_rules(password)
        step = match_totp(totp_secret, code, self.clock(), -1)
        if step is None:
            raise AuthError("the code from the authenticator app does not match")
        password_hash = hash_password(password)
        codes = new_recovery_codes()

        def change(data: dict) -> None:
            entry = self._users(data).get(user)
            if not isinstance(entry, dict) or self.setup_user(token) != user:
                raise AuthError("the setup link is invalid or expired")
            entry.update(password=password_hash, totp={"secret": totp_secret, "last_step": step},
                         recovery=[_recovery_hash(_normalize_recovery(c) or "") for c in codes], setup=None)

        self.file.update(change)
        return user, codes

    def use_totp(self, user: str, code: object) -> bool:
        """True and the step is used up, or False. Atomic, so a code works once even in a race."""
        now = self.clock()

        def change(data: dict) -> bool:
            entry = self._users(data).get(user)
            totp = entry.get("totp") if isinstance(entry, dict) else None
            if not isinstance(totp, dict):
                return False
            step = match_totp(str(totp.get("secret", "")), code, now, int(totp.get("last_step", -1)))
            if step is None:
                return False
            totp["last_step"] = step
            return True

        return bool(self.file.update(change))

    def use_recovery(self, user: str, code: object) -> int | None:
        """The number of codes left after using this one, or None when it does not match."""
        normalized = _normalize_recovery(code)
        if normalized is None:
            return None
        wanted = _recovery_hash(normalized)

        def change(data: dict) -> int | None:
            entry = self._users(data).get(user)
            codes = entry.get("recovery") if isinstance(entry, dict) else None
            if not isinstance(codes, list):
                return None
            for stored in codes:
                if isinstance(stored, str) and hmac.compare_digest(stored, wanted):
                    codes.remove(stored)
                    return len(codes)
            return None

        return self.file.update(change)  # type: ignore[return-value]


# --- sessions -------------------------------------------------------------------------------------------


def csrf_token(session_token: str) -> str:
    return _b64(hmac.new(session_token.encode(), b"pa-csrf-v1", hashlib.sha256).digest())


class Sessions:
    """sessions.json: SHA-256 of each session token -> person, created, last seen."""

    def __init__(self, state_dir: Path, clock: Callable[[], float] = time.time) -> None:
        self.file = _LockedFile(state_dir, SESSIONS_FILE, lambda: {"version": VERSION, "sessions": {}})
        self.clock = clock

    def _sessions(self, data: dict) -> dict:
        sessions = data.get("sessions")
        if not isinstance(sessions, dict):
            sessions = data["sessions"] = {}
        return sessions

    def _alive(self, entry: object, now: float) -> bool:
        return (isinstance(entry, dict) and now - float(entry.get("created", 0)) < SESSION_MAX_S
                and now - float(entry.get("seen", 0)) < SESSION_IDLE_S)

    def create(self, user: str) -> str:
        token = secrets.token_urlsafe(32)
        now = self.clock()

        def change(data: dict) -> None:
            sessions = self._sessions(data)
            for key in [k for k, v in sessions.items() if not self._alive(v, now)]:
                del sessions[key]
            mine = sorted((v.get("created", 0), k) for k, v in sessions.items() if v.get("user") == user)
            for _, key in mine[:max(0, len(mine) - MAX_SESSIONS_PER_USER + 1)]:
                del sessions[key]
            sessions[_sha256(token)] = {"user": user, "created": now, "seen": now}

        self.file.update(change)
        return token

    def user(self, token: object) -> str | None:
        if not isinstance(token, str) or not 20 <= len(token) <= 100:
            return None
        key, now = _sha256(token), self.clock()
        entry = self._sessions(self.file.read()).get(key)
        if not self._alive(entry, now):
            return None
        if now - float(entry.get("seen", 0)) > SESSION_TOUCH_S:
            def touch(data: dict) -> None:
                current = self._sessions(data).get(key)
                if isinstance(current, dict):
                    current["seen"] = now
            try:
                self.file.update(touch)
            except OSError:
                pass
        return str(entry.get("user"))

    def end(self, token: str) -> None:
        self.file.update(lambda data: self._sessions(data).pop(_sha256(token), None))

    def end_all(self, user: str) -> int:
        def change(data: dict) -> int:
            sessions = self._sessions(data)
            keys = [k for k, v in sessions.items() if isinstance(v, dict) and v.get("user") == user]
            for key in keys:
                del sessions[key]
            return len(keys)
        return int(self.file.update(change))


# --- short-lived state in memory ------------------------------------------------------------------------


class Pending:
    """Tokens that live a few minutes: a passed password waiting for its second factor, and the TOTP
    secret shown during setup before it is confirmed."""

    def __init__(self, ttl_s: float = PENDING_TTL_S, clock: Callable[[], float] = time.time) -> None:
        self.ttl_s = ttl_s
        self.clock = clock
        self._items: OrderedDict[str, tuple[float, str]] = OrderedDict()
        self._lock = threading.Lock()

    def put(self, value: str, key: str | None = None) -> str:
        token = key or secrets.token_urlsafe(32)
        with self._lock:
            self._items[_sha256(token)] = (self.clock() + self.ttl_s, value)
            while len(self._items) > MAX_TRACKED:
                self._items.popitem(last=False)
        return token

    def get(self, token: object, *, take: bool = False) -> str | None:
        if not isinstance(token, str) or not token:
            return None
        key = _sha256(token)
        with self._lock:
            item = self._items.get(key)
            if item is None or item[0] < self.clock():
                self._items.pop(key, None)
                return None
            if take:
                del self._items[key]
            return item[1]


class Lockout:
    """Growing waits per (account, address) after FREE_FAILURES, and a cap per account per hour."""

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self.clock = clock
        self._pairs: OrderedDict[tuple[str, str], tuple[int, float]] = OrderedDict()
        self._accounts: OrderedDict[str, list[float]] = OrderedDict()
        self._lock = threading.Lock()

    def wait_s(self, account: str, address: str) -> int:
        """Seconds until the next try is allowed (0: go ahead)."""
        now = self.clock()
        with self._lock:
            failures, last = self._pairs.get((account, address), (0, 0.0))
            wait = 0.0
            if failures >= FREE_FAILURES:
                wait = last + min(MAX_WAIT_S, 60 * 2 ** (failures - FREE_FAILURES)) - now
            recent = [t for t in self._accounts.get(account, []) if now - t < 3600]
            if len(recent) >= ACCOUNT_FAILURES_PER_HOUR:
                wait = max(wait, recent[0] + 3600 - now)
            return max(0, int(wait + 0.999))

    def fail(self, account: str, address: str) -> None:
        now = self.clock()
        with self._lock:
            failures, _ = self._pairs.pop((account, address), (0, 0.0))
            self._pairs[(account, address)] = (failures + 1, now)
            recent = [t for t in self._accounts.pop(account, []) if now - t < 3600] + [now]
            self._accounts[account] = recent[-ACCOUNT_FAILURES_PER_HOUR:]
            while len(self._pairs) > MAX_TRACKED:
                self._pairs.popitem(last=False)
            while len(self._accounts) > MAX_TRACKED:
                self._accounts.popitem(last=False)

    def success(self, account: str, address: str) -> None:
        with self._lock:
            self._pairs.pop((account, address), None)
