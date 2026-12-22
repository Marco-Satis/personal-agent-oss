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
  7 days at most; "sign out everywhere" drops all sessions and push subscriptions of the person. The
  CSRF token is derived from the session token (HMAC), so nothing extra is stored.
- Lockouts: per account and client address the wait grows after the fifth failure (1, 2, 4 ... 60
  min); per account at most 20 failures an hour over all addresses. Kept in memory: a restart clears
  them, which an attacker cannot trigger from outside.
- Daily cap (W-M2): 50 wrong second-factor codes (authenticator or recovery code after a right
  password, or the confirmation code inside a session) lock the codes of that account for 24 hours.
  Saved in users.json, so a restart does not open it; a right code does not reset the count. While
  locked the authenticator code is refused even when it is right; only a passkey sign-in or a recovery
  code (after the password) opens it, never the clock inside the day and never the password alone.
  Only a caller who passed the password or holds a session can count, so nobody outside can lock an account.
"""

from __future__ import annotations

import base64
import fcntl
import hashlib
import hmac
import ipaddress
import json
import logging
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

log = logging.getLogger(__name__)

WEB_SUBDIR = "web"
USERS_FILE = "users.json"
SESSIONS_FILE = "sessions.json"
VERSION = 1
MAX_FILE_BYTES = 256 * 1024
USER_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
RESERVED_USERS = frozenset({"me", "shared", "system"})  # names the focus lists and records use for no account
MIN_PASSWORD = 12
MAX_PASSWORD = 1024
SCRYPT_N = 2 ** 17
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_MAXMEM = 256 * 1024 * 1024
SETUP_TTL_S = 15 * 60
SECOND_OWNER_READY = False  # flips to True with the two-person chain for level 3 (MB334/MB352); tests set it
PENDING_TTL_S = 5 * 60
PENDING_MAX_FAILS = 5  # wrong second factors before a passed password is discarded (review W-M2)
SESSION_IDLE_S = 12 * 3600
SESSION_MAX_S = 7 * 24 * 3600
SESSION_TOUCH_S = 300
CONFIRM_TTL_S = 300  # a fresh second factor counts for 5 minutes (G4)
MAX_SESSIONS_PER_USER = 20
TOTP_STEP_S = 30
TOTP_DIGITS = 6
RECOVERY_CODES = 10
MAX_PASSKEYS = 10
FREE_FAILURES = 5
MAX_WAIT_S = 3600
ACCOUNT_FAILURES_PER_HOUR = 20   # beyond: one try a minute per account, a brake, never a lock-out
CODE_FAILS_PER_DAY = 50          # wrong second-factor codes per account and window; then the codes are locked (W-M2)
CODE_WINDOW_S = 24 * 3600        # the window of that count, from the first wrong code
CODE_LOCK_S = 24 * 3600          # how long the lock lasts; a passkey or a recovery code opens it earlier
ADDRESS_FAILURES_PER_HOUR = 30   # one address over all accounts
BRAKE_S = 60
SCRYPT_WAIT_S = 2.0
TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{20,100}")
MAX_TRACKED = 10_000
SESSION_COOKIE = "__Host-pa_session"
PENDING_COOKIE = "__Host-pa_pending"

_SCRYPT_SLOTS = threading.BoundedSemaphore(2)
_B32 = "abcdefghijklmnopqrstuvwxyz234567"  # the base32 alphabet  # pragma: allowlist secret


class AuthError(ValueError):
    """A refused step; the message is safe to show and never names which part was wrong."""


class Busy(RuntimeError):
    """Too many password checks at once: answer 503 instead of queueing without end."""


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
    data = password.encode("utf-8", "surrogatepass")
    if not _SCRYPT_SLOTS.acquire(timeout=SCRYPT_WAIT_S):
        raise Busy("too many sign-ins at once")
    try:
        return hashlib.scrypt(data, salt=salt, n=n, r=r, p=p, maxmem=SCRYPT_MAXMEM, dklen=32)
    finally:
        _SCRYPT_SLOTS.release()


def check_password_rules(password: object) -> str:
    if not isinstance(password, str) or not MIN_PASSWORD <= len(password) <= MAX_PASSWORD:
        raise AuthError(f"the password needs {MIN_PASSWORD} to {MAX_PASSWORD} characters")
    try:
        password.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise AuthError("the password holds characters that cannot be stored") from exc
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


def prepare() -> None:
    """Compute the dummy hash at start, so the first unknown account takes no longer (review N7)."""
    _dummy_hash()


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


def private_dir(directory: Path) -> Path:
    """Create state_dir/web with 0700, or tighten an existing one that we own (review 24.11.)."""
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        info = os.stat(directory, follow_symlinks=False)
        if info.st_uid == os.getuid() and info.st_mode & 0o077:
            os.chmod(directory, 0o700)
    except OSError:
        pass
    return directory


class _LockedFile:
    """Read-modify-write of one private JSON file under an flock.

    A file that exists but cannot be read (wrong owner, damaged, newer version, I/O error) is never
    replaced by an empty one: the update fails instead (review 24.11., M2). Before every write the
    previous state is kept as `<name>.last-good`; reads fall back to it. Nothing is written when the
    change left the data as it was (e.g. a wrong code).
    """

    def __init__(self, state_dir: Path, name: str, empty: Callable[[], dict]) -> None:
        self.directory = web_dir(state_dir)
        self.name = name
        self.empty = empty

    def _load(self, name: str) -> dict | None:
        return read_private_json(self.directory, name, MAX_FILE_BYTES, VERSION)

    def read(self) -> dict:
        data = self._load(self.name)
        if data is None:
            data = self._load(self.name + ".last-good")
        return data if data is not None else self.empty()

    def update(self, change: Callable[[dict], object]) -> object:
        private_dir(self.directory)
        fd = os.open(self.directory / f".{self.name}.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
                     0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            current = self._load(self.name)
            if current is None:
                if os.path.lexists(self.directory / self.name):
                    raise OSError(f"{self.name} is unreadable; refusing to overwrite it")
                current = self._load(self.name + ".last-good") or self.empty()
            before = json.dumps(current, sort_keys=True)
            result = change(current)
            if json.dumps(current, sort_keys=True) == before:
                return result
            if os.path.lexists(self.directory / self.name) and not write_private_json(
                    self.directory, self.name + ".last-good", json.loads(before)):
                raise OSError("could not save " + self.name)
            if not write_private_json(self.directory, self.name, current):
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
        """Owners who can sign in (password and authenticator set). An account still waiting for its setup
        does not count, or a pending second owner would block every level-3 approval of the first."""
        return sum(1 for _, role, has_password, has_totp, _ in self.people()
                   if role == Role.OWNER.value and has_password and has_totp)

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
            if user not in users and user in RESERVED_USERS:  # "me" would own the items of the sole owner
                raise AuthError("this id is reserved; choose another one")
            if (user not in users and role == Role.OWNER.value and not SECOND_OWNER_READY
                    and any(isinstance(e, dict) and e.get("role") == Role.OWNER.value for e in users.values())):
                # Two owners need the two-person chain for level 3 (MB334/MB352); until it exists a second owner
                # would leave every level-3 approval waiting for nobody. An account that is created but not yet
                # set up counts here as well, so it cannot be slipped in before the first owner's setup ends.
                raise AuthError("a second owner needs the two-person approval chain, which is not built yet")
            users[user] = {"role": role if not reset else users[user].get("role", role), "password": None,
                           "totp": None, "recovery": [], "created": users.get(user, {}).get("created", now),
                           "setup": {"hash": _sha256("setup:" + token), "expires": now + SETUP_TTL_S}}

        self.file.update(change)
        return token

    def setup_user(self, token: object) -> str | None:
        if not isinstance(token, str) or not TOKEN_RE.fullmatch(token):
            return None
        wanted, now = _sha256("setup:" + token).encode(), self.clock()
        for user, entry in self._users(self.file.read()).items():
            setup = entry.get("setup") if isinstance(entry, dict) else None
            if not isinstance(setup, dict):
                continue
            try:
                stored, expires = str(setup.get("hash", "")).encode("ascii"), float(setup.get("expires", 0))
            except (ValueError, TypeError, UnicodeEncodeError):
                continue
            if hmac.compare_digest(stored, wanted) and now < expires:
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
            try:
                step = match_totp(str(totp.get("secret", "")), code, now, int(totp.get("last_step", -1)))
            except (ValueError, TypeError):  # a damaged file: refuse, never crash
                return False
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
                if isinstance(stored, str) and stored.isascii() and hmac.compare_digest(stored, wanted):
                    codes.remove(stored)
                    return len(codes)
            return None

        return self.file.update(change)  # type: ignore[return-value]

    # --- daily cap of wrong codes (W-M2) ---

    @staticmethod
    def _lock_active(fails: object, now: float) -> bool:
        """Whether a code_fails record locks now. A damaged record locks too: it opens only with a passkey or a
        recovery code, like the send-code state of the mail worker."""
        if not isinstance(fails, dict) or "locked_until" not in fails:
            return False
        try:
            return float(fails["locked_until"]) > now
        except (TypeError, ValueError, OverflowError):
            return True

    def code_locked(self, user: str) -> bool:
        """True while the codes of this account are locked: only a passkey or a recovery code opens it."""
        entry = self.get(user)
        return bool(entry) and self._lock_active(entry.get("code_fails"), self.clock())

    def note_wrong_code(self, user: str) -> bool:
        """Count one wrong second-factor code; True when this one reached CODE_FAILS_PER_DAY and locked the account.

        A right code does not reset the count (otherwise guessing could start again after every real sign-in);
        the count ends with its window. Nothing is counted for an unknown account or while the lock holds.
        """
        now = self.clock()

        def change(data: dict) -> bool:
            entry = self._users(data).get(user)
            if not isinstance(entry, dict):
                return False
            fails = entry.get("code_fails")
            if self._lock_active(fails, now):
                return False
            try:
                since = float(fails.get("since", 0)) if isinstance(fails, dict) else 0.0
                count = int(fails.get("count", 0)) if isinstance(fails, dict) else 0
            except (TypeError, ValueError, OverflowError):
                since, count = 0.0, 0
            if now - since >= CODE_WINDOW_S or count < 0:
                since, count = now, 0
            count += 1
            record: dict = {"since": since, "count": count}
            locked = count >= CODE_FAILS_PER_DAY
            if locked:
                record["locked_until"] = now + CODE_LOCK_S
            entry["code_fails"] = record
            return locked

        return bool(self.file.update(change))

    def clear_code_lock(self, user: str) -> bool:
        """Forget the count and the lock after a passkey sign-in or a recovery code; True when a lock was open."""
        now = self.clock()

        def change(data: dict) -> bool:
            entry = self._users(data).get(user)
            if not isinstance(entry, dict) or "code_fails" not in entry:
                return False
            return self._lock_active(entry.pop("code_fails"), now)

        return bool(self.file.update(change))

    # --- passkeys (L1-4) ---

    def user_handle(self, user: str) -> bytes:
        """The WebAuthn user handle: 16 random bytes per account, never the login id (privacy)."""
        def change(data: dict) -> str:
            entry = self._users(data).get(user)
            if not isinstance(entry, dict):
                raise AuthError("no such account")
            if not isinstance(entry.get("handle"), str):
                entry["handle"] = _b64(secrets.token_bytes(16))
            return entry["handle"]

        return _unb64(str(self.file.update(change)))

    def passkeys(self, user: str) -> list[dict]:
        entry = self.get(user) or {}
        keys = entry.get("passkeys")
        return [k for k in keys if isinstance(k, dict)] if isinstance(keys, list) else []

    def add_passkey(self, user: str, credential_id: bytes, public_key: bytes, algorithm: int, count: int,
                    name: str) -> None:
        cid = _b64(credential_id)
        now = self.clock()

        def change(data: dict) -> None:
            entry = self._users(data).get(user)
            if not isinstance(entry, dict):
                raise AuthError("no such account")
            for other in self._users(data).values():
                if isinstance(other, dict) and any(isinstance(k, dict) and k.get("id") == cid
                                                   for k in other.get("passkeys") or []):
                    raise AuthError("this passkey is registered already")
            keys = entry.setdefault("passkeys", [])
            if len(keys) >= MAX_PASSKEYS:
                raise AuthError(f"at most {MAX_PASSKEYS} passkeys per account")
            keys.append({"id": cid, "cose": _b64(public_key), "alg": int(algorithm), "count": int(count),
                         "created": now, "name": (name or "passkey")[:40]})

        self.file.update(change)

    def find_passkey(self, credential_id: bytes) -> tuple[str, dict] | None:
        """(account, stored passkey) for a credential id, over all accounts (sign-in without a name)."""
        cid = _b64(credential_id)
        for user, entry in self._users(self.file.read()).items():
            for key in (entry.get("passkeys") or []) if isinstance(entry, dict) else []:
                if isinstance(key, dict) and key.get("id") == cid:
                    return user, key
        return None

    def update_passkey_count(self, user: str, credential_id: bytes, count: int) -> None:
        cid = _b64(credential_id)

        def change(data: dict) -> None:
            entry = self._users(data).get(user)
            for key in (entry.get("passkeys") or []) if isinstance(entry, dict) else []:
                if isinstance(key, dict) and key.get("id") == cid:
                    # only upwards: two parallel sign-ins must not set the counter back (review W-N3)
                    key["count"] = max(int(count), int(key.get("count") or 0))

        self.file.update(change)

    def remove_passkey(self, user: str, credential_id: str) -> bool:
        def change(data: dict) -> bool:
            entry = self._users(data).get(user)
            keys = entry.get("passkeys") if isinstance(entry, dict) else None
            if not isinstance(keys, list):
                return False
            kept = [k for k in keys if not (isinstance(k, dict) and k.get("id") == credential_id)]
            entry["passkeys"] = kept
            return len(kept) != len(keys)

        return bool(self.file.update(change))


# --- sessions -------------------------------------------------------------------------------------------


def csrf_token(session_token: str) -> str:
    return _b64(hmac.new(session_token.encode(), b"pa-csrf-v1", hashlib.sha256).digest())


class Sessions:
    """sessions.json: SHA-256 of each session token -> person, created, last seen."""

    def __init__(self, state_dir: Path, clock: Callable[[], float] = time.time) -> None:
        self.state_dir = state_dir
        self.file = _LockedFile(state_dir, SESSIONS_FILE, lambda: {"version": VERSION, "sessions": {}})
        self.clock = clock

    def _sessions(self, data: dict) -> dict:
        sessions = data.get("sessions")
        if not isinstance(sessions, dict):
            sessions = data["sessions"] = {}
        return sessions

    def _alive(self, entry: object, now: float) -> bool:
        try:
            return (isinstance(entry, dict) and now - float(entry.get("created", 0)) < SESSION_MAX_S
                    and now - float(entry.get("seen", 0)) < SESSION_IDLE_S)
        except (ValueError, TypeError):
            return False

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
            # signing in is a fresh second factor: it confirms for CONFIRM_TTL_S (G4)
            sessions[_sha256(token)] = {"user": user, "created": now, "seen": now, "confirmed_until": now + CONFIRM_TTL_S}

        self.file.update(change)
        return token

    def user(self, token: object) -> str | None:
        if not isinstance(token, str) or not TOKEN_RE.fullmatch(token):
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

    def peek(self, token: object) -> str | None:
        """Like user(), but never counts as activity: for long-lived streams that re-check their session."""
        if not isinstance(token, str) or not TOKEN_RE.fullmatch(token):
            return None
        entry = self._sessions(self.file.read()).get(_sha256(token))
        return str(entry.get("user")) if self._alive(entry, self.clock()) else None

    def confirmed(self, token: object) -> bool:
        """A second factor was given in this session within the last CONFIRM_TTL_S."""
        if not isinstance(token, str) or not TOKEN_RE.fullmatch(token):
            return False
        entry = self._sessions(self.file.read()).get(_sha256(token))
        try:
            return self._alive(entry, self.clock()) and self.clock() < float(entry.get("confirmed_until", 0))
        except (ValueError, TypeError, AttributeError):
            return False

    def confirm(self, token: str) -> None:
        now = self.clock()

        def change(data: dict) -> None:
            entry = self._sessions(data).get(_sha256(token))
            if isinstance(entry, dict):
                entry["confirmed_until"] = now + CONFIRM_TTL_S

        self.file.update(change)

    def end(self, token: str) -> None:
        self.file.update(lambda data: self._sessions(data).pop(_sha256(token), None))

    def end_all(self, user: str) -> int:
        """End every session of a person and forget their push subscriptions; returns the ended sessions."""
        def change(data: dict) -> int:
            sessions = self._sessions(data)
            keys = [k for k, v in sessions.items() if isinstance(v, dict) and v.get("user") == user]
            for key in keys:
                del sessions[key]
            return len(keys)

        from .push import Subscriptions  # late: push.py uses this module's file class

        ended = int(self.file.update(change))
        try:
            Subscriptions(self.state_dir).remove_all(user)
        except OSError as exc:  # the sessions are gone all the same
            log.warning("push subscriptions not removed: %s", type(exc).__name__)
        return ended


# --- short-lived state in memory ------------------------------------------------------------------------


class Pending:
    """Tokens that live a few minutes: a passed password waiting for its second factor, and the TOTP
    secret shown during setup before it is confirmed."""

    def __init__(self, ttl_s: float = PENDING_TTL_S, clock: Callable[[], float] = time.time) -> None:
        self.ttl_s = ttl_s
        self.clock = clock
        self._items: OrderedDict[str, tuple[float, str]] = OrderedDict()
        self._failures: dict[str, int] = {}
        self._lock = threading.Lock()

    def put(self, value: str, key: str | None = None) -> str:
        token = key or secrets.token_urlsafe(32)
        with self._lock:
            self._items[_sha256(token)] = (self.clock() + self.ttl_s, value)
            while len(self._items) > MAX_TRACKED:
                self._failures.pop(self._items.popitem(last=False)[0], None)
        return token

    def fail(self, token: object, limit: int = PENDING_MAX_FAILS) -> bool:
        """Count one wrong answer for a token; True when it reached `limit` and the token is gone."""
        if not isinstance(token, str) or not token:
            return False
        key = _sha256(token)
        with self._lock:
            if key not in self._items:
                return False
            count = self._failures.get(key, 0) + 1
            if count < limit:
                self._failures[key] = count
                return False
            self._items.pop(key, None)
            self._failures.pop(key, None)
            return True

    def get(self, token: object, *, take: bool = False) -> str | None:
        if not isinstance(token, str) or not token:
            return None
        key = _sha256(token)
        with self._lock:
            item = self._items.get(key)
            if item is None or item[0] < self.clock():
                self._items.pop(key, None)
                self._failures.pop(key, None)
                return None
            if take:
                del self._items[key]
                self._failures.pop(key, None)
            return item[1]


def address_key(address: str) -> str:
    """The lockout key of a client address: IPv6 per /64, since one host owns a whole /64 (review N6)."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return address
    if ip.version == 6:
        return str(ipaddress.ip_network(f"{ip}/64", strict=False))
    return str(ip)


class Lockout:
    """Brakes against guessing, checked and counted in one step (review N3).

    - per (account, address): FREE_FAILURES free tries, then a growing wait (1, 2, 4 ... 60 min);
    - per account over all addresses: beyond ACCOUNT_FAILURES_PER_HOUR one try a minute. A brake, not a
      lock-out, so nobody can shut the owner out for an hour (review M3); a device that signed in before
      (`known_device`) is not slowed by it at all;
    - per address over all accounts: beyond ADDRESS_FAILURES_PER_HOUR one try a minute (review N2).

    `attempt` counts the try at once; `success` takes it back. Kept in memory: a restart clears it.
    """

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self.clock = clock
        self._pairs: OrderedDict[tuple[str, str], tuple[int, float]] = OrderedDict()
        self._accounts: OrderedDict[str, list[float]] = OrderedDict()
        self._addresses: OrderedDict[str, list[float]] = OrderedDict()
        self._lock = threading.Lock()

    def _wait(self, account: str, address: str, now: float, known_device: bool) -> float:
        failures, last = self._pairs.get((account, address), (0, 0.0))
        wait = 0.0
        if failures >= FREE_FAILURES:
            wait = last + min(MAX_WAIT_S, 60 * 2 ** (failures - FREE_FAILURES)) - now
        for table, limit, exempt in ((self._accounts, ACCOUNT_FAILURES_PER_HOUR, known_device),
                                     (self._addresses, ADDRESS_FAILURES_PER_HOUR, False)):
            key = account if table is self._accounts else address
            recent = [t for t in table.get(key, []) if now - t < 3600]
            if not exempt and len(recent) >= limit:
                wait = max(wait, recent[-1] + BRAKE_S - now)
        return wait

    def wait_s(self, account: str, address: str, known_device: bool = False) -> int:
        """Seconds until the next try is allowed (0: go ahead), without counting anything."""
        with self._lock:
            return max(0, int(self._wait(account, address, self.clock(), known_device) + 0.999))

    def attempt(self, account: str, address: str, known_device: bool = False) -> int:
        """0: go ahead, and the try counts as a failure until `success`; otherwise the seconds to wait."""
        now = self.clock()
        with self._lock:
            wait = self._wait(account, address, now, known_device)
            if wait > 0:
                return max(1, int(wait + 0.999))
            failures, _ = self._pairs.pop((account, address), (0, 0.0))
            self._pairs[(account, address)] = (failures + 1, now)
            for table, key, limit in ((self._accounts, account, ACCOUNT_FAILURES_PER_HOUR),
                                      (self._addresses, address, ADDRESS_FAILURES_PER_HOUR)):
                recent = [t for t in table.pop(key, []) if now - t < 3600] + [now]
                table[key] = recent[-limit:]
                while len(table) > MAX_TRACKED:
                    table.popitem(last=False)
            while len(self._pairs) > MAX_TRACKED:
                self._pairs.popitem(last=False)
            return 0

    def success(self, account: str, address: str) -> None:
        """The counted try was right: forget the pair's failures and take the try back from the totals."""
        with self._lock:
            self._pairs.pop((account, address), None)
            for table, key in ((self._accounts, account), (self._addresses, address)):
                recent = table.get(key)
                if recent:
                    recent.pop()


WRITES_PER_MINUTE = 60          # every writing route, per signed-in session (MB621)
SENSITIVE_WRITES_PER_MINUTE = 10  # drop, settings and secrets: the narrower bucket
PASSKEY_BEGINS_PER_MINUTE = 20  # public sign-in challenges per client address (C3-05)
NOTICED_WRITES = 3              # writes that each cause a security notice: new push devices, feedback ...
NOTICED_WINDOW_S = 10 * 60      # ... per this window, the one in which the notifier sends at most ten notices
RATE_WINDOW_S = 60
MAX_RATE_SESSIONS = 1_000


class RateLimit:
    """A sliding window of writing calls per session (MB621): too many in a minute get a wait, never a lock-out.

    `hit` counts the call at once, before anything is run, so refused calls (401/403/400) count too and
    guessing cannot be used to dodge the limit. A call over the limit is not counted again, so the wait
    ends one window after the last accepted call. Kept in memory: a restart clears it.
    """

    def __init__(self, clock: Callable[[], float] = time.time, general: int | None = None,
                 sensitive: int | None = None, window_s: float = RATE_WINDOW_S) -> None:
        self.clock = clock
        self.window_s = window_s
        self.general = WRITES_PER_MINUTE if general is None else general
        self.sensitive = SENSITIVE_WRITES_PER_MINUTE if sensitive is None else sensitive
        self._calls: OrderedDict[tuple[str, bool], list[float]] = OrderedDict()
        self._lock = threading.Lock()

    def hit(self, key: str, sensitive: bool = False) -> int:
        """0: go ahead (and the call is counted); otherwise the seconds to wait."""
        now = self.clock()
        with self._lock:
            waits = []
            fresh = {}
            for bucket, limit in (((key, False), self.general), ((key, True), self.sensitive)):
                if bucket[1] and not sensitive:
                    continue
                recent = [t for t in self._calls.get(bucket, []) if now - t < self.window_s]
                fresh[bucket] = recent
                if len(recent) >= limit:
                    waits.append(recent[len(recent) - limit] + self.window_s - now)
            if waits:
                for bucket, recent in fresh.items():
                    self._calls.pop(bucket, None)
                    if recent:
                        self._calls[bucket] = recent
                return max(1, int(max(waits) + 0.999))
            for bucket, recent in fresh.items():
                self._calls.pop(bucket, None)
                self._calls[bucket] = recent + [now]
            while len(self._calls) > MAX_RATE_SESSIONS * 2:
                self._calls.popitem(last=False)
            return 0


# --- known devices (review M3) --------------------------------------------------------------------------

DEVICE_COOKIE = "__Host-pa_device"
DEVICE_MAX_S = 365 * 24 * 3600
SERVER_KEY_FILE = "server_key.json"


def server_key(state_dir: Path) -> bytes:
    """32 random bytes per installation (0600), for values only this server can make (device cookies)."""
    directory = private_dir(web_dir(state_dir))
    data = read_private_json(directory, SERVER_KEY_FILE, 4096, VERSION)
    if data is not None:
        try:
            key = base64.urlsafe_b64decode(str(data.get("key", "")) + "==")
            if len(key) == 32:
                return key
        except (ValueError, TypeError):
            pass
        raise OSError(f"{SERVER_KEY_FILE} is damaged; move it away to create a new one")
    if os.path.lexists(directory / SERVER_KEY_FILE):
        raise OSError(f"{SERVER_KEY_FILE} is unreadable")
    key = secrets.token_bytes(32)
    if not write_private_json(directory, SERVER_KEY_FILE, {"version": VERSION, "key": _b64(key)}):
        raise OSError("could not save " + SERVER_KEY_FILE)
    return key


def device_token(key: bytes, user: str) -> str:
    return user + "." + _b64(hmac.new(key, b"pa-device-v1:" + user.encode(), hashlib.sha256).digest())


def device_user(key: bytes, token: object) -> str | None:
    """The account a known-device cookie belongs to, or None."""
    if not isinstance(token, str) or "." not in token or len(token) > 120:
        return None
    user = token.split(".", 1)[0]
    if not USER_RE.fullmatch(user):
        return None
    expected = device_token(key, user)
    return user if hmac.compare_digest(token.encode(), expected.encode()) else None
