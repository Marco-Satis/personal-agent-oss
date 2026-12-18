"""The mail worker: the only process that ever holds mail passwords.

The chat and `serve` start this file per operation as
`python -I -S <absolute path of this file>` (no PYTHON* variables, no current
directory, no user site, no .pth files) with a minimal environment, send one JSON
request on stdin and read one JSON response on stdout. Only this process opens
the connector config file (PA_MAIL_CONFIG) and only this module imports imaplib
and ssl for mail, so no Claude Code process or child can ever inherit a password.

IMAP is read-only, with one narrow exception (`draft`, below):

- implicit TLS only (IMAP4_SSL, verified certificate and host name, TLS >= 1.2);
  there is no STARTTLS code path, so nothing can be downgraded to plain text;
- EXAMINE instead of SELECT, and only BODY.PEEK[...] fetches, so nothing is
  marked as read; STORE, COPY, MOVE, EXPUNGE, CREATE, DELETE and friends are
  refused by `GuardedIMAP` before anything is sent (a refusal is a bug in our
  code, reported as `protocol`);
- every literal and the whole session are byte-capped;
- each FETCH response is parsed on its own and attributed by its UID item, never
  by position, so an unsolicited response for another message cannot lend its
  sender to the wrong mail.

The first write is `draft`: for an account with "allow_draft_append": true it builds a
plain-text message from our own fields (From is always the account's address) and
APPENDs it with the \\Draft flag to the configured drafts folder, after LIST shows
that folder exists. That session's guard allows LIST and APPEND on top of the read
commands and nothing else; nothing is ever sent, moved or deleted. The person sends
the draft from their own mail program.

The second is `sort` (and its undo, `unsort`), only for an account with "allow_sort": true
and a "sort_folder". Its guard adds exactly this: LIST and CREATE of that one folder,
SELECT of INBOX or that folder, UID MOVE from INBOX to that folder (and back, for undo),
and UID STORE of +FLAGS.SILENT/-FLAGS.SILENT (\\Flagged) in INBOX. No COPY, no EXPUNGE,
no \\Deleted, no other folder, no other flag. A mail the person flagged is never moved.
The server must offer MOVE and UIDPLUS, so every move returns the new UIDs for the undo.

The third is `send` (Mail-Hub stage 5), only for an account with "allow_send": true, an
"address" and an "smtp_host". It is the one SMTP path: plain connect to the submission port,
EHLO, and STARTTLS with the same verified context as IMAP; a server that does not offer
STARTTLS (or a socket that is not TLS afterwards) stops the request before AUTH, so the
password never travels in plain text. The message is built like a draft from our own
validated fields: exactly one recipient, From is always the account's address. The parent
calls `send` only after the person approved that one message at level 3 (tap plus PIN). The worker
sends only in the hardened setup: it runs as its own system user (systemd starts the root-owned
copy once per connection to the worker service's socket, config under /etc; it answers only the
person's own user, checked with SO_PEERCRED) and checks the person's send code (TOTP from an
authenticator app) against a secret
only that user can read, with a lock after five wrong codes. Run as the person's user it answers
send_disabled.

`search` stays read only as well: its guard allows exactly LIST of the whole tree, EXAMINE of one quoted plain
folder name, UID SEARCH in two fixed shapes (OR FROM "x" SUBJECT "x", or TEXT "x", with x 3-80 plain ASCII
characters, no quote, no backslash) and UID FETCH of the UIDs found with BODY.PEEK of FROM, SUBJECT and DATE
only. It looks into every folder (trash and spam too), shows no body and no UID, and in the hardened setup
runs at most once a minute (a lock file in the worker's own state folder).

Errors are fixed codes. Exceptions are reported by type name only: the text of an
imaplib or ssl exception can contain server text or host names. imaplib's
command log (which would hold the LOGIN line) is disabled.
"""

from __future__ import annotations

import os
import sys

if __name__ == "__main__" and not __package__:  # pragma: no cover - exercised through subprocess tests
    # -I drops the script directory from sys.path. The package root is appended (never
    # inserted): the standard library always wins over anything that sits next to the
    # package, e.g. an old backport or a planted ssl.py in site-packages.
    _ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if _ROOT not in sys.path:
        sys.path.append(_ROOT)

import base64  # noqa: E402
import contextlib  # noqa: E402
import hashlib  # noqa: E402
import hmac  # noqa: E402
import imaplib  # noqa: E402
import json  # noqa: E402
import re  # noqa: E402
import secrets  # noqa: E402
import signal  # noqa: E402
import smtplib  # noqa: E402
import socket  # noqa: E402
import ssl  # noqa: E402
import stat  # noqa: E402
import struct  # noqa: E402
import sysconfig  # noqa: E402
import time  # noqa: E402
from datetime import date, timedelta  # noqa: E402
from pathlib import Path  # noqa: E402
from typing import Callable  # noqa: E402

try:  # noqa: E402 - the send code's state lock; without it sending stays off
    import fcntl
except ImportError:  # pragma: no cover - not Linux
    fcntl = None  # type: ignore[assignment]

from personal_agent.mailconfig import (  # noqa: E402
    ADDRESS_RE,
    WORKER_USER,
    ConnectorConfig,
    MailAccount,
    MailConfigError,
    imap_utf7,
    load_connector_config,
    quote_astring,
    quote_mailbox,
    worker_paths,
)
from personal_agent.mailparse import (  # noqa: E402
    MESSAGE_ID_RE,
    UNREADABLE,
    _same_site,
    clean_block,
    clean_line,
    domain_of,
    extract_body,
    imap_date,
    injection_signals,
    parse_headers,
    parse_internaldate,
)

PROTOCOL = 1
MAX_REQUEST = 256 * 1024
MAX_LITERAL = 1024 * 1024 + 4096
MAX_SESSION_BYTES = 32 * 1024 * 1024
MAX_CA_BYTES = 1024 * 1024
MAX_DEADLINE_S = 180.0
OP_TIMEOUT_S = 20.0
MIN_ACCOUNT_SHARE_S = 15.0
FETCH_BATCH = 25
MAX_BODY_ITEMS = 30
MAX_BODY_CHARS = 20_000
MAX_PER_FOLDER = 100
MAX_DAYS = 60
MAX_BACKLOG = 500  # records one backlog request returns (old INBOX mail, read only)
MAX_REVIEW = 100  # records one review request returns (recent mail in the sort folder, read only)
BODY_PEEK_BYTES = 262_144
MAX_PAREN_DEPTH = 16

READ_MODE = frozenset({"CAPABILITY", "LOGIN", "STATUS", "EXAMINE", "UID", "NOOP", "LOGOUT"})
APPEND_MODE = READ_MODE | {"LIST", "APPEND"}
SORT_MODE = READ_MODE | {"LIST", "CREATE", "SUBSCRIBE", "SELECT"}
SEARCH_MODE = (READ_MODE - {"STATUS"}) | {"LIST"}  # LIST of the whole tree, EXAMINE, UID SEARCH/FETCH: see _check_search
MODES = {"read": READ_MODE, "append": APPEND_MODE, "sort": SORT_MODE, "search": SEARCH_MODE}
READ_UID = ("SEARCH", "FETCH")
SORT_UID = ("FETCH", "MOVE", "STORE")  # no SEARCH: the sort session only works on UIDs it was given
SORT_FETCH = "(UID FLAGS)"
# RFC 6154 special-use folders that must never be the sort folder (a provider empties trash and junk on its own)
SPECIAL_USE_REFUSED = frozenset(("\\all", "\\drafts", "\\flagged", "\\junk", "\\sent", "\\trash", "\\noselect",
                                 "\\nonexistent"))
SORT_FLAG = "(\\Flagged)"
# The person's own marks (lower case): a mail with one of them never leaves INBOX. $Important is
# RFC 8457, $label1..$label5 are the default tags of common mail apps ("Important", "Work", ...).
OWNER_MARKS = frozenset({"\\flagged", "$important"} | {f"$label{n}" for n in range(1, 6)})
MAX_SORT_ITEMS = 200
MOVE_BATCH = 50
_UID_SET_RE = re.compile(r"[0-9]{1,10}(?:,[0-9]{1,10}){0,99}")  # plain UIDs only: no ranges, no *

ERROR_CODES = frozenset((
    "config", "connect", "tls", "timeout", "auth", "login_disabled", "folder_missing", "protocol", "too_large",
    "append_disabled", "drafts_folder_missing", "mismatch", "http_status", "redirect_refused", "not_calendar",
    "internal", "bad_request", "sort_disabled", "no_move", "stale", "sort_folder_missing", "sort_folder_special",
    "sort_folder_changed", "send_disabled", "no_starttls", "rejected", "uncertain", "no_auth", "not_a_reply",
    "pin_required", "pin_wrong", "pin_used", "pin_locked", "rate_limited", "search_disabled",
))
COMMANDS = ("describe", "check", "scan", "bodies", "draft", "sort", "unsort", "backlog", "review", "send", "verify",
            "search")

# The server-side search (read only): one connection per account, LIST of all folders, EXAMINE + UID SEARCH per
# folder, headers of the newest hits with PEEK. The search text is checked here and again by the guard.
SEARCH_MIN, SEARCH_MAX = 3, 80       # characters of the search text (printable ASCII, no quote, no backslash)
SEARCH_PER_FOLDER = 25               # hits kept per account and folder (the newest)
SEARCH_PER_ACCOUNT = 100             # headers fetched per account (shared fairly between its folders)
SEARCH_TOTAL = 100                   # hits one answer carries (shared fairly between accounts and folders)
SEARCH_FOLDERS = 40                  # folders searched per account (INBOX, trash and spam first)
SEARCH_ACCOUNT_S = 60.0              # time one account may take
SEARCH_GAP_S = 60.0                  # at least this long between two searches (hardened setup, kept in the state dir)
SEARCH_STATE_FILE = "search-state"   # the time of the last search start (milliseconds)
SEARCH_MODES = ("from_subject", "text")
SEARCH_FETCH = "(UID INTERNALDATE BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])"
_SEARCH_PLAIN = r"[\x20\x21\x23-\x5b\x5d-\x7e]"  # printable ASCII without the double quote and the backslash
_SEARCH_TEXT_RE = re.compile(_SEARCH_PLAIN + r"{3,80}")
_SEARCH_QUOTED_RE = re.compile('"' + _SEARCH_PLAIN + '{3,80}"')
_SEARCH_FOLDER_RE = re.compile(_SEARCH_PLAIN + r"{1,100}")
# server features `check --connect` reports after login (sorting needs MOVE, or UIDPLUS as a fallback)
FEATURES = frozenset(("MOVE", "UIDPLUS", "IDLE", "SPECIAL-USE", "CONDSTORE"))
MAX_DRAFT_CHARS = 20_000

SCAN_FIELDS = "FROM REPLY-TO TO CC SUBJECT DATE MESSAGE-ID LIST-ID LIST-UNSUBSCRIBE PRECEDENCE AUTO-SUBMITTED"
SCAN_ITEMS = f"(UID FLAGS INTERNALDATE RFC822.SIZE BODY.PEEK[HEADER.FIELDS ({SCAN_FIELDS})])"
BODY_FIELDS = "FROM REPLY-TO TO CC SUBJECT DATE MESSAGE-ID IN-REPLY-TO"
BODY_ITEMS = f"(UID RFC822.SIZE BODY.PEEK[HEADER.FIELDS ({BODY_FIELDS})] BODY.PEEK[]<0.{BODY_PEEK_BYTES}>)"

# BODY[...] and BINARY[...] without .PEEK, and RFC822 / RFC822.TEXT / RFC822.HEADER, may set \Seen.
_FETCH_FORBIDDEN = re.compile(r"\b(?:BODY|BINARY)\[|\bRFC822(?!\.SIZE\b)", re.IGNORECASE)
_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
_STDLIB_MODULES = ("ssl", "imaplib", "smtplib", "email", "json", "urllib", "socket", "html")


# RFC 5530 response codes a server may put in brackets on a refused LOGIN. Only these fixed
# tokens ever leave the worker; the server's free text never does (it could echo anything).
LOGIN_REASONS = frozenset((
    "AUTHENTICATIONFAILED", "AUTHORIZATIONFAILED", "UNAVAILABLE", "EXPIRED", "PRIVACYREQUIRED", "CONTACTADMIN",
    "NOPERM", "INUSE", "LIMIT", "OVERQUOTA", "SERVERBUG", "CLIENTBUG", "ALERT",
))
_REASON_RE = re.compile(rb"\[([A-Z]{2,24})[\] ]")


def login_reason(exc: BaseException) -> str | None:
    """The RFC 5530 code of a refused LOGIN (e.g. AUTHENTICATIONFAILED), if the server sent a known one."""
    for arg in exc.args[:1]:
        raw = arg if isinstance(arg, bytes) else str(arg).encode("ascii", "replace")
        match = _REASON_RE.search(raw[:300])
        if match and match.group(1).decode() in LOGIN_REASONS:
            return match.group(1).decode()
    return None


class WorkerFailure(Exception):
    """An expected failure with a fixed code (and, for a refused login, an RFC 5530 reason)."""

    def __init__(self, code: str, reason: str | None = None) -> None:
        super().__init__(code)
        self.code = code if code in ERROR_CODES else "internal"
        self.reason = reason if reason in LOGIN_REASONS else None


class ProtocolGuard(Exception):
    """Our own code tried a command the read-only guard does not allow (a bug, never sent)."""


class BudgetExceeded(Exception):
    """A literal or the whole session is larger than its cap."""


class DeadlineExceeded(Exception):
    pass


class FetchSyntax(Exception):
    pass


# --- process hygiene -------------------------------------------------------------------


def harden_process() -> None:
    """No core dumps, private files only, and (Linux) not ptrace-able or /proc-readable by
    other processes of the same user."""
    os.umask(0o077)
    try:
        import resource

        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    except (ImportError, ValueError, OSError):
        pass
    if sys.platform.startswith("linux"):
        try:
            import ctypes

            libc = ctypes.CDLL(None, use_errno=True)
            libc.prctl(4, 0, 0, 0, 0)  # PR_SET_DUMPABLE = 4
        except (OSError, AttributeError):
            pass


def stdlib_problem() -> str | None:
    """Why one of the security-relevant modules was not loaded from the standard library."""
    roots = {os.path.realpath(p) for p in (sysconfig.get_paths().get("stdlib"),
                                           sysconfig.get_paths().get("platstdlib")) if p}
    for name in _STDLIB_MODULES:
        module = sys.modules.get(name)
        path = getattr(module, "__file__", None)
        if module is None or path is None:
            continue
        real = os.path.realpath(path)
        if not any(real == root or real.startswith(root + os.sep) for root in roots):
            return f"{name} is not the standard library module"
    return None


# --- time ------------------------------------------------------------------------------


class Deadline:
    def __init__(self, end: float, clock=time.monotonic) -> None:
        self.end = end
        self.clock = clock

    def remaining(self) -> float:
        return self.end - self.clock()

    def expired(self) -> bool:
        return self.remaining() <= 0

    def check(self) -> None:
        if self.expired():
            raise DeadlineExceeded()

    def op_timeout(self) -> float:
        self.check()
        return max(0.5, min(OP_TIMEOUT_S, self.remaining()))

    def share(self, seconds: float) -> "Deadline":
        return Deadline(min(self.end, self.clock() + seconds), self.clock)


ALARM_GRACE_S = 10  # the parent kills its child 5 s after the deadline; the service's worker has no such parent


def arm_alarm(request: object) -> None:
    """A hard end for this process (SIGALRM's default action) shortly after the request's own deadline."""
    seconds = request.get("deadline_s") if isinstance(request, dict) else None
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not 0 < seconds <= MAX_DEADLINE_S:
        seconds = MAX_DEADLINE_S
    if hasattr(signal, "alarm"):
        signal.alarm(int(seconds) + ALARM_GRACE_S)


# --- the send code (hardened setup) ------------------------------------------------------


CODE_RE = re.compile(r"[0-9]{6}")
CODE_DIGITS, CODE_PERIOD_S, CODE_WINDOW = 6, 30, 1  # RFC 6238 with SHA-1: what authenticator apps use
MAX_CODE_FAILS = 10                  # wrong codes within CODE_FAIL_WINDOW_S; serve stops its own pages at 6
CODE_FAIL_WINDOW_S = 24 * 60 * 60
CODE_FAILS_FILE = "send-code-state"  # "<count> <last accepted time step> <time of each wrong code>"
_CODE_RECORD_RE = re.compile(r"totp-sha1\$6\$30\$([A-Z2-7]{32})")  # 20 random bytes, base32 without padding
_STATE_FLAGS = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC


def totp(secret: bytes, step: int, digits: int = CODE_DIGITS) -> str:
    """The RFC 6238 code for one time step (HMAC-SHA1, dynamic truncation, `digits` digits)."""
    digest = hmac.new(secret, struct.pack(">Q", step), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = int.from_bytes(digest[offset:offset + 4], "big") & 0x7FFFFFFF
    return str(value % 10 ** digits).zfill(digits)


def make_code_record(secret: bytes) -> str:
    """One line for the send-code file: scheme, digits, period and the secret (base32, as the apps take it)."""
    if not isinstance(secret, bytes) or len(secret) != 20:
        raise ValueError("the secret must be 20 bytes")
    return "totp-sha1$6$30$" + base64.b32encode(secret).decode("ascii")


def open_private_state(state_dir: Path, name: str, failure: str) -> int:
    """A file of the worker's state directory (0700, ours) opened read-write, or WorkerFailure(failure)."""
    try:
        info = os.lstat(state_dir)
    except OSError:
        raise WorkerFailure(failure) from None
    if (not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o077
            or (hasattr(os, "getuid") and info.st_uid != os.getuid())):
        raise WorkerFailure(failure)
    try:
        fd = os.open(state_dir / name, _STATE_FLAGS, 0o600)
    except OSError:
        raise WorkerFailure(failure) from None
    try:
        info = os.fstat(fd)
    except OSError:
        os.close(fd)
        raise WorkerFailure(failure) from None
    if not stat.S_ISREG(info.st_mode) or (hasattr(os, "getuid") and info.st_uid != os.getuid()):
        os.close(fd)
        raise WorkerFailure(failure)
    return fd


class SearchGate:
    """At most one search per SEARCH_GAP_S (hardened setup): the time of the last start lives in the worker's own
    state directory, so a process of the person's user cannot reset it. A search that is refused records
    nothing; a state directory that cannot be used refuses the search (search_disabled)."""

    def __init__(self, state_dir: Path, gap_s: float = SEARCH_GAP_S, clock: Callable[[], float] = time.time) -> None:
        self.state_dir = Path(state_dir)
        self.gap_s = gap_s
        self.clock = clock

    def take(self) -> None:
        """Returns when a search may start now (and notes the time); raises rate_limited or search_disabled."""
        if fcntl is None:
            raise WorkerFailure("search_disabled")
        fd = open_private_state(self.state_dir, SEARCH_STATE_FILE, "search_disabled")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)  # parallel workers take the gap one after the other
            try:
                text = os.pread(fd, 64, 0).decode("ascii", "replace").strip()
            except OSError:
                raise WorkerFailure("search_disabled") from None
            last = int(text) / 1000.0 if text.isdigit() and len(text) < 16 else None  # a broken note counts as none
            now = self.clock()
            if last is not None and 0 <= now - last < self.gap_s:
                raise WorkerFailure("rate_limited")
            try:
                os.ftruncate(fd, 0)
                os.pwrite(fd, f"{int(now * 1000)}\n".encode("ascii"), 0)
                os.fsync(fd)
            except OSError:
                raise WorkerFailure("search_disabled") from None
        finally:
            os.close(fd)


class SendCode:
    """The person's send code from an authenticator app (TOTP), checked by this process before any connection.

    In the hardened setup the secret (SEND_CODE_FILE) and the state (in WORKER_STATE_DIR) belong to the worker's
    own user: no process of the person's user can read the secret or reset the count. A code is valid for its
    30-second step and one step on either side; each step is accepted once (a code seen on the screen cannot be
    used again, and offering it a second time is pin_used, not a wrong guess). With MAX_CODE_FAILS wrong codes
    within 24 hours the code is locked until the oldest one is a day old, or until root clears the state
    (scripts/install_mail_worker.sh unlock). A right code does NOT reset the count: otherwise a process of the
    person's user could guess a few times after every real use, forever. Anything unexpected about the two files
    refuses sending (send_disabled or pin_locked), never the other way round.
    """

    def __init__(self, record_file: Path, state_dir: Path, max_fails: int = MAX_CODE_FAILS,
                 clock: Callable[[], float] = time.time) -> None:
        self.record_file = Path(record_file)
        self.state_dir = Path(state_dir)
        self.max_fails = max_fails
        self.clock = clock

    def check(self, code: object) -> None:
        """Returns for a right, unused code; raises WorkerFailure (pin_required, pin_wrong, pin_used,
        pin_locked, send_disabled)."""
        if not isinstance(code, str) or not code:
            raise WorkerFailure("pin_required")  # nothing was tried: not counted
        if fcntl is None:
            raise WorkerFailure("send_disabled")
        secret = self._secret()
        fd = self._open_state()
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)  # parallel workers try one code after the other
            wrong, last = self._read_state(fd)
            clock = self.clock()
            wrong = [t for t in wrong if clock - t < CODE_FAIL_WINDOW_S]
            if len(wrong) >= self.max_fails:
                raise WorkerFailure("pin_locked")
            now = int(clock) // CODE_PERIOD_S
            if CODE_RE.fullmatch(code):
                matched = [step for step in range(now - CODE_WINDOW, now + CODE_WINDOW + 1)
                           if hmac.compare_digest(totp(secret, step), code)]
                for step in matched:
                    if step > last:
                        self._write_state(fd, wrong, step)
                        return
                if matched:
                    raise WorkerFailure("pin_used")  # the right code once more: nothing was guessed
            wrong.append(int(clock))
            self._write_state(fd, wrong, last)
            raise WorkerFailure("pin_locked" if len(wrong) >= self.max_fails else "pin_wrong")
        finally:
            os.close(fd)

    def _secret(self) -> bytes:
        try:
            fd = os.open(self.record_file, _READ_FLAGS)
        except OSError:
            raise WorkerFailure("send_disabled") from None  # no code set up: no sending
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_size > 256
                    or (hasattr(os, "getuid") and info.st_uid != os.getuid())):
                raise WorkerFailure("send_disabled")
            raw = os.read(fd, 257)
        except OSError:
            raise WorkerFailure("send_disabled") from None
        finally:
            os.close(fd)
        match = _CODE_RECORD_RE.fullmatch(raw.decode("ascii", "replace").strip())
        if match is None:
            raise WorkerFailure("send_disabled")
        return base64.b32decode(match.group(1))

    def _open_state(self) -> int:
        return open_private_state(self.state_dir, CODE_FAILS_FILE, "send_disabled")

    def _read_state(self, fd: int) -> tuple[list[float], int]:
        """(times of the wrong codes, last accepted step). A broken file locks (pin_locked)."""
        try:
            text = os.pread(fd, 1024, 0).decode("ascii", "replace").strip()
        except OSError:
            raise WorkerFailure("send_disabled") from None
        if not text:
            return [], -1
        parts = text.split()
        if len(parts) < 2 or not all(p.isdigit() and len(p) < 16 for p in parts):
            raise WorkerFailure("pin_locked")
        count, last, times = int(parts[0]), int(parts[1]), [int(p) for p in parts[2:]]
        if not times:  # the state of an older worker: that many wrong codes, counted from now
            return [self.clock()] * min(count, self.max_fails), last
        if len(times) != count or any(t < 10 ** 9 for t in times):
            raise WorkerFailure("pin_locked")
        return times, last

    @staticmethod
    def _write_state(fd: int, wrong: list[float], last: int) -> None:
        line = " ".join(str(v) for v in (len(wrong), max(last, 0), *(int(t) for t in wrong)))
        try:
            os.ftruncate(fd, 0)
            os.pwrite(fd, f"{line}\n".encode("ascii"), 0)
            os.fsync(fd)
        except OSError:
            raise WorkerFailure("send_disabled") from None


def system_mode(user: str = WORKER_USER) -> bool:
    """True when this process runs as the worker's own system user (the hardened setup, started by its service)."""
    try:
        import pwd

        return pwd.getpwuid(os.getuid()).pw_name == user
    except (ImportError, KeyError, AttributeError):
        return False


PEER_UID_ENV = "PA_MAIL_PEER_UID"  # set by the service unit: the one user that may talk to the worker
INSTANCE_ENV = "PA_INSTANCE"  # set by the unit of a further instance: selects its user, config and state


def peer_problem(fd: int = 0) -> str | None:
    """Started by systemd for one connection (stdin is the socket): only the user named in PA_MAIL_PEER_UID may
    talk to the worker, checked with SO_PEERCRED. A pipe from a parent process (the default setup) is no peer."""
    try:
        if not stat.S_ISSOCK(os.fstat(fd).st_mode):
            return None
    except OSError:
        return None
    expected = os.environ.get(PEER_UID_ENV, "")
    if not expected.isdigit():
        return f"{PEER_UID_ENV} is not set"
    if not hasattr(socket, "SO_PEERCRED"):
        return "SO_PEERCRED is not available"
    sock = socket.socket(fileno=os.dup(fd))
    try:
        creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    except OSError:
        return "the peer is unknown"
    finally:
        sock.close()
    _pid, uid, _gid = struct.unpack("3i", creds)
    return None if uid == int(expected) else "the peer is not the agreed user"


def new_code_command(clock: Callable[[], float] = time.time) -> int:
    """`mail_worker.py new-code`: make a new send-code secret, show it for the authenticator app (on stderr), and
    print its record line on stdout only after the person typed a current code from the app."""
    import getpass

    secret = secrets.token_bytes(20)
    key = base64.b32encode(secret).decode("ascii")
    print("Add this key in your authenticator app (e.g. Google Authenticator: + > Enter a setup key,\n"
          "time based):\n\n    " + " ".join(key[i:i + 4] for i in range(0, len(key), 4)) + "\n\n"
          "or as a link: otpauth://totp/personal-agent:send?secret=" + key
          + "&issuer=personal-agent&algorithm=SHA1&digits=6&period=30\n", file=sys.stderr)
    for _ in range(3):
        try:
            code = getpass.getpass("Current 6-digit code from the app: ").strip()
        except (EOFError, KeyboardInterrupt, OSError):
            return 2
        now = int(clock()) // CODE_PERIOD_S
        if CODE_RE.fullmatch(code) and any(hmac.compare_digest(totp(secret, s), code)
                                           for s in range(now - CODE_WINDOW, now + CODE_WINDOW + 1)):
            print(make_code_record(secret))
            return 0
        print("that code does not match; check the key and the clock of the phone", file=sys.stderr)
    return 2


# --- TLS -------------------------------------------------------------------------------


def _inside(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def read_ca_file(path: str | None, forbidden_roots: tuple[str, ...]) -> bytes | None:
    """The PEM bundle of a private CA, read once from a file only this user can change.

    ca_file replaces the system trust store, so whoever can swap it can read every
    password and mail: it must be a regular file (no symlink) owned by this user, not
    group/other-writable, at most 1 MiB, and outside the vault and the state directory.
    """
    if path is None:
        return None
    real = os.path.realpath(path)
    for root in forbidden_roots:
        if _inside(real, os.path.realpath(root)) or _inside(os.path.abspath(path), os.path.abspath(root)):
            raise MailConfigError("ca_file must not be inside the vault or the state directory")
    try:
        fd = os.open(path, _READ_FLAGS)
    except OSError:
        raise MailConfigError("ca_file must be a regular file owned by you") from None
    try:
        info = os.fstat(fd)
        # root may own it too: in the hardened setup the bundle sits next to the config under /etc
        if (not stat.S_ISREG(info.st_mode) or info.st_mode & 0o022 or info.st_size > MAX_CA_BYTES
                or (hasattr(os, "getuid") and info.st_uid not in (os.getuid(), 0))):
            raise MailConfigError("ca_file must be a regular file owned by you, not writable by others")
        data = os.read(fd, MAX_CA_BYTES + 1)
    except OSError:
        raise MailConfigError("ca_file cannot be read") from None
    finally:
        os.close(fd)
    if len(data) > MAX_CA_BYTES or b"-----BEGIN CERTIFICATE-----" not in data:
        raise MailConfigError("ca_file must be a PEM certificate bundle")
    return data


def tls_context(ca_data: bytes | None) -> ssl.SSLContext:
    """Verified TLS >= 1.2. With ca_data, only that bundle is trusted. Never weakened."""
    if ca_data is not None:
        try:
            context = ssl.create_default_context(cadata=ca_data.decode("ascii"))
        except (ssl.SSLError, ValueError, UnicodeDecodeError):
            raise MailConfigError("ca_file must be a PEM certificate bundle") from None
    else:
        context = ssl.create_default_context()
    context.check_hostname = True
    context.verify_mode = ssl.CERT_REQUIRED
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return context


# --- the guarded IMAP client -----------------------------------------------------------


def _texts(args: tuple) -> list[str]:
    return [a.decode("ascii", "replace") if isinstance(a, bytes) else str(a) for a in args if a is not None]


def check_command(allowed: frozenset[str], name: str, args: tuple, uid_subs: tuple[str, ...] = READ_UID) -> None:
    """Refuse any command outside the mode, any UID sub-command outside uid_subs (SEARCH/FETCH
    unless sorting), and any FETCH item that could set \\Seen. Raises ProtocolGuard; nothing is sent."""
    upper = str(name).upper()
    if upper not in allowed:
        raise ProtocolGuard(upper)
    texts = _texts(args)
    if any(ch in text for text in texts for ch in "\r\n\0"):
        raise ProtocolGuard("line break in an argument")  # it would start a second command
    if upper == "UID":
        sub = texts[0].upper() if texts else ""
        if sub not in uid_subs:
            raise ProtocolGuard(f"UID {sub}")
        if sub == "FETCH" and _FETCH_FORBIDDEN.search(" ".join(texts[1:])):
            raise ProtocolGuard("FETCH without PEEK")


def check_search_command(name: str, texts: list[str]) -> None:
    """The search session may send exactly these commands (after check_command): LIST of the whole tree,
    EXAMINE of one plain quoted folder name, UID SEARCH in the two fixed forms with one quoted plain search text,
    UID FETCH of plain UIDs with the three header fields and PEEK. Anything else raises ProtocolGuard; nothing
    is sent. The same text rules as the worker's input check apply again here (no quote, no backslash, no
    control character), so the text cannot end its string and add a search key or a command."""
    if name in ("CAPABILITY", "LOGIN", "NOOP", "LOGOUT"):
        return
    if name == "LIST":
        if texts != ['""', '"*"']:
            raise ProtocolGuard("LIST beyond the whole tree")
    elif name == "EXAMINE":
        if len(texts) != 1 or not re.fullmatch('"' + _SEARCH_PLAIN + '{1,100}"', texts[0]):
            raise ProtocolGuard("EXAMINE of another name")
    elif name == "UID":
        sub = texts[0].upper() if texts else ""
        rest = texts[1:]
        if sub == "SEARCH":
            by_sender = (len(rest) == 5 and rest[0].upper() == "OR" and rest[1].upper() == "FROM"
                         and rest[3].upper() == "SUBJECT" and _SEARCH_QUOTED_RE.fullmatch(rest[2])
                         and rest[4] == rest[2])
            by_text = len(rest) == 2 and rest[0].upper() == "TEXT" and _SEARCH_QUOTED_RE.fullmatch(rest[1])
            if not (by_sender or by_text):
                raise ProtocolGuard("UID SEARCH beyond the two fixed forms")
        elif sub == "FETCH":
            if len(rest) != 2 or not _UID_SET_RE.fullmatch(rest[0]) or rest[1] != SEARCH_FETCH:
                raise ProtocolGuard("UID FETCH beyond the search headers")
        else:
            raise ProtocolGuard(f"UID {sub}")
    else:
        raise ProtocolGuard(name)


class GuardedIMAP(imaplib.IMAP4_SSL):
    """imaplib over implicit TLS with a command allowlist and byte caps."""

    def __init__(self, host: str, port: int, *, context: ssl.SSLContext, timeout_s: float, mode: str,
                 sort_folder: str | None = None) -> None:
        if mode not in MODES or (mode == "sort") != bool(sort_folder):
            raise ValueError("unknown mode")
        # IMAP4.__init__ already sends CAPABILITY: the guard and the budget come first.
        self._pa_allowed = MODES[mode]
        self._pa_uid = SORT_UID if mode == "sort" else READ_UID
        self._pa_later = quote_mailbox(sort_folder) if sort_folder else None
        self._pa_search = mode == "search"
        self._pa_selected: tuple[str, bool] | None = None  # (quoted mailbox, writable) as last asked for
        self._pa_budget = MAX_SESSION_BYTES
        super().__init__(host, port, ssl_context=context, timeout=timeout_s)

    def _command(self, name, *args):  # noqa: ANN001 - imaplib's signature
        check_command(self._pa_allowed, name, args, self._pa_uid)
        if self._pa_later is not None:
            self._check_sort(str(name).upper(), _texts(args))
        if self._pa_search:
            check_search_command(str(name).upper(), _texts(args))
        return super()._command(name, *args)

    def select(self, mailbox="INBOX", readonly=False):  # noqa: ANN001, D102 - imaplib's signature
        try:
            typ, data = super().select(mailbox, readonly)
        except BaseException:
            self._pa_selected = None
            raise
        if typ != "OK":
            self._pa_selected = None  # a refused SELECT leaves nothing selected
        return typ, data

    def _check_sort(self, name: str, texts: list[str]) -> None:
        """The sort session: one folder, INBOX <-> that folder, \\Flagged only. Raises ProtocolGuard."""
        inbox, later = '"INBOX"', self._pa_later
        if name in ("SELECT", "EXAMINE"):
            if texts not in ([inbox], [later]):
                raise ProtocolGuard(f"{name} of another folder")
            self._pa_selected = (texts[0], name == "SELECT")  # reset by select() when refused
        elif name in ("CREATE", "SUBSCRIBE", "LIST"):
            if texts != (['""', later] if name == "LIST" else [later]):
                raise ProtocolGuard(f"{name} of another folder")
        elif name == "UID" and texts[0].upper() == "FETCH":
            if len(texts) != 3 or not _UID_SET_RE.fullmatch(texts[1]) or texts[2].upper() != SORT_FETCH:
                raise ProtocolGuard("UID FETCH beyond flags")
        elif name == "UID" and texts[0].upper() in ("MOVE", "STORE"):
            box, writable = self._pa_selected or ("", False)
            if not writable or len(texts) < 3 or not _UID_SET_RE.fullmatch(texts[1]):
                raise ProtocolGuard(f"UID {texts[0].upper()}")
            if texts[0].upper() == "MOVE":
                target = later if box == inbox else inbox if box == later else None
                if len(texts) != 3 or target is None or texts[2] != target:
                    raise ProtocolGuard("UID MOVE to another folder")
            elif (len(texts) != 4 or box != inbox or texts[2].upper() not in ("+FLAGS.SILENT", "-FLAGS.SILENT")
                  or texts[3] != SORT_FLAG):
                raise ProtocolGuard("UID STORE of another flag")

    def _log(self, line):  # noqa: ANN001 - never keep a command log (it would hold LOGIN)
        pass

    def print_log(self):  # noqa: D102
        pass

    def _spend(self, count: int) -> None:
        self._pa_budget -= count
        if self._pa_budget < 0:
            raise BudgetExceeded()

    def read(self, size):  # noqa: ANN001
        if size < 0 or size > MAX_LITERAL:
            raise BudgetExceeded()
        self._spend(size)
        return super().read(size)

    def readline(self):  # noqa: D102
        line = super().readline()
        self._spend(len(line))
        return line

    def set_timeout(self, seconds: float) -> None:
        try:
            self.sock.settimeout(seconds)
        except OSError:
            pass


def error_code(exc: BaseException) -> str:
    """A fixed code for an exception; its text is never used."""
    if isinstance(exc, WorkerFailure):
        return exc.code
    if isinstance(exc, MailConfigError):
        return "config"
    if isinstance(exc, (DeadlineExceeded, socket.timeout, TimeoutError)):
        return "timeout"
    if isinstance(exc, BudgetExceeded):
        return "too_large"
    if isinstance(exc, (ProtocolGuard, FetchSyntax)):
        return "protocol"
    if isinstance(exc, (ssl.SSLError, ssl.CertificateError)):
        return "tls"
    # smtplib errors are OSErrors: map them before the generic "connect"
    if isinstance(exc, smtplib.SMTPAuthenticationError):
        # only a definite refusal pauses the account; 454 and friends are temporary
        return "auth" if exc.smtp_code in (530, 534, 535) else "protocol"
    if isinstance(exc, (smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused, smtplib.SMTPDataError)):
        return "rejected"
    if isinstance(exc, smtplib.SMTPNotSupportedError):
        return "no_auth"  # STARTTLS itself is checked explicitly before; this is login() without AUTH
    if isinstance(exc, (smtplib.SMTPConnectError, smtplib.SMTPServerDisconnected)):
        return "connect"
    if isinstance(exc, smtplib.SMTPException):
        return "protocol"
    if isinstance(exc, imaplib.IMAP4.error):
        return "protocol"
    if isinstance(exc, OSError):
        return "connect"
    if isinstance(exc, (ValueError, UnicodeError)):
        return "protocol"
    return "internal"


def connect(account: MailAccount, context: ssl.SSLContext, deadline: Deadline, mode: str = "read") -> GuardedIMAP:
    """Connect, check capabilities and log in. Raises WorkerFailure or a mapped exception."""
    imap = GuardedIMAP(account.host, account.port, context=context, timeout_s=deadline.op_timeout(), mode=mode,
                       sort_folder=account.sort_folder if mode == "sort" else None)
    try:
        capabilities = tuple(str(c).upper() for c in getattr(imap, "capabilities", ()))
        if "IMAP4REV1" not in capabilities:
            raise WorkerFailure("protocol")
        if "LOGINDISABLED" in capabilities:
            raise WorkerFailure("login_disabled")
        imap.set_timeout(deadline.op_timeout())
        try:
            imap.login(quote_astring(account.user), account.password)
        except imaplib.IMAP4.abort:
            raise WorkerFailure("protocol") from None
        except imaplib.IMAP4.error as exc:
            raise WorkerFailure("auth", login_reason(exc)) from None
    except BaseException:
        close_quietly(imap)
        raise
    return imap


def close_quietly(imap: GuardedIMAP | None) -> None:
    if imap is None:
        return
    try:
        if imap.state != "LOGOUT":
            imap.set_timeout(3.0)
            imap.logout()
    except Exception:  # noqa: BLE001 - LOGOUT errors never matter
        pass
    try:
        imap.shutdown()
    except Exception:  # noqa: BLE001
        pass


# --- response parsing ------------------------------------------------------------------


def _tokens(text: bytes, out: list) -> None:
    i, n = 0, len(text)
    while i < n:
        c = text[i:i + 1]
        if c in (b" ", b"\t"):
            i += 1
        elif c in (b"(", b")"):
            out.append(c.decode("ascii"))
            i += 1
        elif c == b'"':
            j = i + 1
            buf = bytearray()
            while j < n:
                ch = text[j:j + 1]
                if ch == b"\\" and j + 1 < n:
                    buf += text[j + 1:j + 2]
                    j += 2
                    continue
                if ch == b'"':
                    break
                buf += ch
                j += 1
            else:
                raise FetchSyntax("open quote")
            out.append(("str", bytes(buf)))
            i = j + 1
        elif c == b"{":
            if not re.fullmatch(rb"\{\d+\}", text[i:]):
                raise FetchSyntax("literal marker")
            out.append(("litmark",))
            i = n
        else:
            j = i
            while j < n:
                ch = text[j:j + 1]
                if ch == b"[":
                    k = text.find(b"]", j)
                    if k < 0:
                        raise FetchSyntax("open bracket")
                    j = k + 1
                    continue
                if ch in (b" ", b"(", b")", b'"', b"{"):
                    break
                j += 1
            atom = text[i:j]
            out.append(("nil",) if atom.upper() == b"NIL" else ("atom", atom))
            i = j


def _response_tokens(segments: list[tuple[bytes, bytes | None]]) -> list:
    tokens: list = []
    for text, literal in segments:
        _tokens(text, tokens)
        if literal is not None:
            if not tokens or tokens[-1] != ("litmark",):
                raise FetchSyntax("literal without marker")
            tokens[-1] = ("lit", literal)
        elif tokens and tokens[-1] == ("litmark",):
            raise FetchSyntax("marker without literal")
    return tokens


def _value(tokens: list, pos: int, depth: int = 0) -> tuple[object, int]:
    if depth > MAX_PAREN_DEPTH:
        raise FetchSyntax("too deep")
    if pos >= len(tokens):
        raise FetchSyntax("truncated")
    token = tokens[pos]
    if token == "(":
        items: list = []
        pos += 1
        while True:
            if pos >= len(tokens):
                raise FetchSyntax("open list")
            if tokens[pos] == ")":
                return items, pos + 1
            item, pos = _value(tokens, pos, depth + 1)
            items.append(item)
    if token == ")":
        raise FetchSyntax("unexpected )")
    kind = token[0]
    if kind in ("str", "lit"):
        return token[1], pos + 1
    if kind == "nil":
        return None, pos + 1
    if kind == "atom":
        return token[1].decode("ascii", "replace"), pos + 1
    raise FetchSyntax("unexpected token")


def _item_key(name: str) -> str | None:
    upper = name.upper()
    if upper.startswith("BODY[HEADER"):
        return "HEADER"
    if upper.startswith("BODY[]"):
        return "BODY"
    if upper in ("UID", "FLAGS", "INTERNALDATE", "RFC822.SIZE"):
        return upper
    return None


def parse_fetch_response(segments: list[tuple[bytes, bytes | None]]) -> dict[str, object]:
    """The items of one untagged FETCH response ('<seq> (<item> <value> ...)')."""
    tokens = _response_tokens(segments)
    if len(tokens) < 3 or tokens[0][0] != "atom" or not tokens[0][1].isdigit() or tokens[1] != "(":
        raise FetchSyntax("not a FETCH response")
    items: dict[str, object] = {}
    pos = 2
    while True:
        if pos >= len(tokens):
            raise FetchSyntax("open FETCH")
        if tokens[pos] == ")":
            break
        name = tokens[pos]
        if not isinstance(name, tuple) or name[0] != "atom":
            raise FetchSyntax("item name")
        value, pos = _value(tokens, pos + 1)
        key = _item_key(name[1].decode("ascii", "replace"))
        if key is not None:
            if key in items:
                raise FetchSyntax("item twice")
            items[key] = value
    return items


def group_fetch(data: list) -> list[list[tuple[bytes, bytes | None]]]:
    """imaplib's flat FETCH data regrouped into one segment list per response.

    A response starts with '<seq> ('; the text that follows a literal starts with a
    space or ')' and belongs to the response before it.
    """
    responses: list[list[tuple[bytes, bytes | None]]] = []
    for element in data or ():
        if isinstance(element, tuple) and len(element) == 2 and isinstance(element[0], bytes) \
                and isinstance(element[1], bytes):
            text, literal = element
        elif isinstance(element, bytes):
            text, literal = element, None
        else:
            continue
        if re.match(rb"\d+ \(", text):
            responses.append([(text, literal)])
        elif responses:
            responses[-1].append((text, literal))
    return responses


def collect_fetch(data: list, requested: set[int]) -> tuple[dict[int, dict], set[int]]:
    """{uid: items} for requested UIDs only, and the UIDs with conflicting data.

    Responses without a requested UID item (unsolicited flag updates, other messages)
    are ignored; nothing is ever paired by position. Two responses for one UID are
    merged only when they do not disagree.
    """
    found: dict[int, dict] = {}
    conflicts: set[int] = set()
    for segments in group_fetch(data):
        try:
            items = parse_fetch_response(segments)
        except FetchSyntax:
            continue
        uid_text = items.get("UID")
        if not isinstance(uid_text, str) or not uid_text.isdigit():
            continue
        uid = int(uid_text)
        if uid not in requested:
            continue
        if uid in found:
            for key, value in items.items():
                if key in found[uid] and found[uid][key] != value:
                    conflicts.add(uid)
                found[uid].setdefault(key, value)
        else:
            found[uid] = items
    return found, conflicts


def parse_status(data: list, folder: str) -> dict[str, int]:
    """MESSAGES/UNSEEN/UIDNEXT/UIDVALIDITY of the STATUS response for folder."""
    wanted = imap_utf7(folder)
    candidates: list[tuple[bool, str, dict[str, int]]] = []
    literal_name: str | None = None
    for element in data or ():
        if isinstance(element, tuple) and len(element) == 2 and isinstance(element[1], bytes):
            literal_name = element[1].decode("ascii", "replace")  # the mailbox came as a literal
            continue
        if not isinstance(element, bytes):
            continue
        match = re.search(rb"\(([A-Za-z0-9 ]*)\)\s*$", element)
        if match is None:
            literal_name = None
            continue
        head = element[: match.start()].strip()
        if not head and literal_name is not None:
            mailbox = literal_name
        else:
            tokens: list = []
            try:
                _tokens(head, tokens)
            except FetchSyntax:
                tokens = []
            first = tokens[0] if len(tokens) == 1 else None
            mailbox = first[1].decode("ascii", "replace") if isinstance(first, tuple) and len(first) > 1 else ""
        literal_name = None
        words = match.group(1).split()
        counts: dict[str, int] = {}
        for key, value in zip(words[0::2], words[1::2]):
            if value.isdigit() and len(value) <= 12:
                counts[key.decode("ascii").upper()] = int(value)
        same = mailbox == wanted or (mailbox.upper() == "INBOX" and wanted.upper() == "INBOX")  # INBOX: any case
        candidates.append((same, mailbox, counts))
    for matched, _, counts in candidates:
        if matched:
            return counts
    if len(candidates) == 1 and not candidates[0][1]:
        return candidates[0][2]  # a name we could not read: the one answer is ours
    # an unsolicited STATUS for another folder must not become this folder's counts (review M-N5)
    raise FetchSyntax("no STATUS response")


def parse_search(data: list) -> list[int]:
    uids: set[int] = set()
    for element in data or ():
        if element is None:
            continue
        if not isinstance(element, bytes):
            raise FetchSyntax("SEARCH")
        for word in element.split():
            if not word.isdigit() or len(word) > 10:
                raise FetchSyntax("SEARCH")
            value = int(word)
            if 0 < value < 2 ** 32:
                uids.add(value)
    return sorted(uids)


# --- records ---------------------------------------------------------------------------


def _flags(value: object) -> tuple[bool, bool]:
    names = {str(f).lower() for f in value} if isinstance(value, list) else set()
    return "\\seen" in names, "\\answered" in names


def _int_item(value: object) -> int:
    return int(value) if isinstance(value, str) and value.isdigit() and len(value) <= 12 else 0


def message_record(uid: int, items: dict) -> dict:
    """The allowlisted, cleaned summary of one message. A message that cannot be parsed
    becomes an '(unreadable)' record; the rest of the folder continues."""
    seen, answered = _flags(items.get("FLAGS"))
    internal = items.get("INTERNALDATE")
    record = {
        "uid": uid, "date": parse_internaldate(internal if isinstance(internal, bytes) else None),
        "flags": {"seen": seen, "answered": answered}, "size": _int_item(items.get("RFC822.SIZE")),
        "from_name": "", "from_addr": None, "subject": UNREADABLE, "list": False, "auto": False,
        "to_count": 0, "cc_count": 0, "message_id": None,
    }
    header = items.get("HEADER")
    try:
        fields = parse_headers(header if isinstance(header, bytes) else b"")
    except Exception:  # noqa: BLE001 - one hostile message must not stop the folder
        return record
    sender = fields["from"]
    record.update(
        from_name=sender.name, from_addr=sender.addr, subject=fields["subject"], list=fields["list"],
        auto=fields["auto"], to_count=fields["to_count"], cc_count=fields["cc_count"],
        message_id=fields["message_id"],
    )
    if record["date"] is None:
        record["date"] = fields["date"]
    return record


# --- commands --------------------------------------------------------------------------


def _uidvalidity(imap: GuardedIMAP) -> int | None:
    values = imap.untagged_responses.get("UIDVALIDITY") or []
    for value in reversed(values):
        if isinstance(value, bytes) and value.strip().isdigit() and len(value.strip()) <= 12:
            return int(value.strip())
    return None


def _examine(imap: GuardedIMAP, folder: str, deadline: Deadline) -> int:
    imap.set_timeout(deadline.op_timeout())
    typ, _ = imap.select(quote_mailbox(folder), readonly=True)
    if typ != "OK":
        raise WorkerFailure("folder_missing")
    uidvalidity = _uidvalidity(imap)
    if uidvalidity is None:
        raise WorkerFailure("protocol")
    return uidvalidity


def scan_folder(imap: GuardedIMAP, folder: str, deadline: Deadline, days: int, max_per_folder: int,
                today: date) -> dict:
    result: dict = {"uidvalidity": None, "uidnext": None, "messages": None, "unseen": None, "error": None,
                    "records": [], "skipped": 0}
    imap.set_timeout(deadline.op_timeout())
    typ, data = imap.status(quote_mailbox(folder), "(MESSAGES UNSEEN UIDNEXT UIDVALIDITY)")
    if typ != "OK":
        result["error"] = "folder_missing"
        return result
    counts = parse_status(data, folder)
    result.update(uidnext=counts.get("UIDNEXT"), messages=counts.get("MESSAGES"), unseen=counts.get("UNSEEN"))
    uidvalidity = _examine(imap, folder, deadline)
    result["uidvalidity"] = uidvalidity
    imap.set_timeout(deadline.op_timeout())
    typ, data = imap.uid("SEARCH", "SINCE", imap_date(today - timedelta(days=days)))
    if typ != "OK":
        raise WorkerFailure("protocol")
    result["records"], result["skipped"] = fetch_records(imap, parse_search(data)[-max_per_folder:], deadline)
    return result


def fetch_records(imap: GuardedIMAP, uids: list[int], deadline: Deadline,
                  items: str = SCAN_ITEMS) -> tuple[list[dict], int]:
    """(records, skipped) for the given UIDs of the selected folder, headers only with PEEK."""
    records: list[dict] = []
    skipped = 0
    for start in range(0, len(uids), FETCH_BATCH):
        batch = uids[start:start + FETCH_BATCH]
        imap.set_timeout(deadline.op_timeout())
        typ, data = imap.uid("FETCH", ",".join(str(u) for u in batch), items)
        if typ != "OK":
            raise WorkerFailure("protocol")
        found, conflicts = collect_fetch(data, set(batch))
        for uid in batch:
            if uid not in found or uid in conflicts:
                skipped += 1
                continue
            records.append(message_record(uid, found[uid]))
    return records, skipped


def scan_account(account: MailAccount, deadline: Deadline, days: int, max_per_folder: int, today: date,
                 forbidden_roots: tuple[str, ...]) -> dict:
    result: dict = {"name": account.name, "error": None, "folders": {}}
    imap = None
    try:
        context = tls_context(read_ca_file(account.ca_file, forbidden_roots))
        imap = connect(account, context, deadline)
        for folder in account.folders:
            try:
                result["folders"][folder] = scan_folder(imap, folder, deadline, days, max_per_folder, today)
            except (WorkerFailure, FetchSyntax) as exc:
                code = error_code(exc)
                if code not in ("folder_missing", "protocol"):
                    raise
                result["folders"][folder] = {"uidvalidity": None, "uidnext": None, "messages": None,
                                             "unseen": None, "error": code, "records": [], "skipped": 0}
    except Exception as exc:  # noqa: BLE001 - mapped to a fixed code; other accounts continue
        result["error"] = error_code(exc)
        if isinstance(exc, WorkerFailure) and exc.reason:
            result["reason"] = exc.reason
    finally:
        close_quietly(imap)
    return result


# --- the server-side search over all folders (read only) --------------------------------------


_LIST_RE = re.compile(rb'\(([^)]*)\) (?:"(?:[^"\\]|\\.)*"|NIL) (.*)', re.DOTALL)
_TRASH_LIKE_NAMES = frozenset(("trash", "spam", "junk", "papierkorb", "bulk", "bulk mail", "deleted items",
                                   "deleted messages"))


def search_text(value: object) -> str:
    """The search text as it must arrive: 3 to 80 printable ASCII characters, no double quote, no backslash, no
    control character (so it cannot end its quoted string), not only blanks. Anything else is bad_request."""
    if type(value) is not str or not _SEARCH_TEXT_RE.fullmatch(value) or len(value.strip()) < SEARCH_MIN:
        raise WorkerFailure("bad_request")
    return value


def _utf7_decode(wire: str) -> str:
    """A folder name from IMAP's modified UTF-7 (RFC 3501 5.1.3), for showing it to the person."""
    def piece(match: re.Match) -> str:
        chunk = match.group(1)
        if not chunk:
            return "&"
        try:
            return base64.b64decode(chunk.replace(",", "/") + "=" * (-len(chunk) % 4)).decode("utf-16-be")
        except (ValueError, UnicodeDecodeError):
            return "?"

    return re.sub(r"&([A-Za-z0-9+,]*)-", piece, wire)


def list_folders(imap: GuardedIMAP, deadline: Deadline) -> tuple[list[tuple[str, frozenset[str]]], int]:
    """([(wire name, lower-case attributes)], unreadable) for every selectable folder of the account, INBOX and
    the trash and junk folders first. A name that is not plain (a quote, a backslash, a literal) is counted in
    `unreadable` and never examined."""
    imap.set_timeout(deadline.op_timeout())
    typ, data = imap.list('""', '"*"')
    if typ != "OK":
        raise WorkerFailure("protocol")
    folders: list[tuple[str, frozenset[str]]] = []
    unreadable = 0
    seen: set[str] = set()
    for element in data or ():
        if element is None or (isinstance(element, bytes) and not element.strip()):
            continue
        match = _LIST_RE.fullmatch(element.strip()) if isinstance(element, bytes) else None
        if match is None:
            unreadable += 1  # a name sent as a literal, or something that is not a LIST line
            continue
        attrs = frozenset(a.lower() for a in match.group(1).decode("ascii", "replace").split())
        if attrs & {"\\noselect", "\\nonexistent"}:
            continue
        raw = match.group(2).strip()
        if len(raw) >= 2 and raw.startswith(b'"') and raw.endswith(b'"'):
            raw = raw[1:-1]
        name = raw.decode("ascii", "replace")
        if not _SEARCH_FOLDER_RE.fullmatch(name):
            unreadable += 1
            continue
        if name not in seen:
            seen.add(name)
            folders.append((name, attrs))

    def rank(item: tuple[str, frozenset[str]]) -> int:
        name, attrs = item
        last = re.split(r"[/.]", name)[-1].lower()
        if name.upper() == "INBOX":
            return 0
        return 1 if attrs & {"\\trash", "\\junk"} or last in _TRASH_LIKE_NAMES else 2

    folders.sort(key=rank)  # stable: the server's order within a rank
    return folders, unreadable


def _round_robin(groups: list[list], limit: int) -> list:
    """Up to `limit` items, one from each group in turn (each group newest first): no group starves another."""
    out: list = []
    depth = 0
    while len(out) < limit and any(depth < len(group) for group in groups):
        for group in groups:
            if depth < len(group) and len(out) < limit:
                out.append(group[depth])
        depth += 1
    return out


def _hit(account: str, folder: str, record: dict) -> dict:
    return {"account": account, "folder": folder, "date": record["date"], "from_name": record["from_name"],
            "from_addr": record["from_addr"], "subject": record["subject"]}


def search_account(account: MailAccount, query: str, mode: str, deadline: Deadline,
                   forbidden_roots: tuple[str, ...]) -> tuple[dict, list[list[dict]]]:
    """(result, hit groups) for one account: one connection, every folder examined and searched on the server
    (UIDs only), then the headers of the newest hits of each folder (a fair share per folder) with PEEK. The
    groups hold one list of hits per folder, newest first. After an error the hits found so far are kept."""
    result: dict = {"name": account.name, "error": None, "folders": 0, "folders_total": 0, "unreadable": 0,
                    "found": 0, "skipped": 0, "limits": []}
    groups: list[list[dict]] = []
    limits: set[str] = set()
    imap = None
    try:
        context = tls_context(read_ca_file(account.ca_file, forbidden_roots))
        imap = connect(account, context, deadline, "search")
        listed, result["unreadable"] = list_folders(imap, deadline)
        result["folders_total"] = len(listed)
        if len(listed) > SEARCH_FOLDERS:
            limits.add("folders")
        quoted = f'"{query}"'
        criteria = (("SEARCH", "OR", "FROM", quoted, "SUBJECT", quoted) if mode == "from_subject"
                    else ("SEARCH", "TEXT", quoted))
        reserve = deadline.remaining() * 0.3  # the headers need time too: the search of folders stops before that
        found: list[tuple[str, list[int]]] = []
        for wire, _attrs in listed[:SEARCH_FOLDERS]:
            if deadline.remaining() < reserve:
                limits.add("time")
                break
            imap.set_timeout(deadline.op_timeout())
            typ, _ = imap.select(f'"{wire}"', readonly=True)  # EXAMINE: never SELECT
            if typ != "OK":
                result["unreadable"] += 1
                continue
            imap.set_timeout(deadline.op_timeout())
            typ, data = imap.uid(*criteria)
            if typ != "OK":
                result["unreadable"] += 1
                continue
            try:
                uids = parse_search(data)
            except FetchSyntax:
                result["unreadable"] += 1
                continue
            result["folders"] += 1
            result["found"] += len(uids)
            if len(uids) > SEARCH_PER_FOLDER:
                limits.add("per_folder")
            if uids:
                found.append((wire, uids[-SEARCH_PER_FOLDER:][::-1]))  # the newest UIDs first
        if sum(len(uids) for _, uids in found) > SEARCH_PER_ACCOUNT:
            limits.add("per_account")
        picked: dict[int, list[int]] = {}
        for index, uid in _round_robin([[(i, u) for u in uids] for i, (_, uids) in enumerate(found)],
                                       SEARCH_PER_ACCOUNT):
            picked.setdefault(index, []).append(uid)
        for index in sorted(picked):
            wire = found[index][0]
            imap.set_timeout(deadline.op_timeout())
            typ, _ = imap.select(f'"{wire}"', readonly=True)
            if typ != "OK":
                result["unreadable"] += 1
                continue
            records, skipped = fetch_records(imap, sorted(picked[index]), deadline, SEARCH_FETCH)
            result["skipped"] += skipped
            folder = clean_line(_utf7_decode(wire), 60)
            hits = [_hit(account.name, folder, r) for r in records]
            hits.sort(key=lambda h: -(h["date"] or 0.0))
            groups.append(hits)
    except Exception as exc:  # noqa: BLE001 - mapped to a fixed code; the hits found so far stay
        result["error"] = error_code(exc)
        if isinstance(exc, WorkerFailure) and exc.reason:
            result["reason"] = exc.reason
    finally:
        close_quietly(imap)
    result["limits"] = sorted(limits)
    return result, groups


def _search(request: dict, config: ConnectorConfig, deadline: Deadline, gate: "SearchGate | None") -> dict:
    """Mail matching a text in FROM or SUBJECT (mode text: anywhere in the message) over all folders of the named
    accounts, trash and spam included. Read only: the answer holds account, folder, date, sender and subject of at
    most SEARCH_TOTAL mails, never a body or a UID. Every cut is named in `limits`."""
    roots = _forbidden_roots(request)
    query = search_text(request.get("query"))
    mode = request.get("mode", "from_subject")
    if mode not in SEARCH_MODES:
        raise WorkerFailure("bad_request")
    accounts = _selected(request, config)
    if not accounts:
        return {"ok": True, "errors": [], "accounts": [], "hits": [], "limits": []}
    if gate is not None:
        gate.take()  # one search per minute: refused searches record nothing and open no connection
    results: list[dict] = []
    groups: list[list[dict]] = []
    for index, account in enumerate(accounts):
        if deadline.expired():
            results.append({"name": account.name, "error": "timeout", "folders": 0, "folders_total": 0,
                            "unreadable": 0, "found": 0, "skipped": 0, "limits": []})
            continue
        share = min(SEARCH_ACCOUNT_S, max(MIN_ACCOUNT_SHARE_S, deadline.remaining() / (len(accounts) - index)))
        result, account_groups = search_account(account, query, mode, deadline.share(share), roots)
        results.append(result)
        groups.extend(account_groups)
    hits = _round_robin(groups, SEARCH_TOTAL)
    hits.sort(key=lambda h: -(h["date"] or 0.0))
    limits = {cut for r in results for cut in r["limits"]}
    if sum(len(g) for g in groups) > SEARCH_TOTAL:
        limits.add("total")
    errors = [{"account": r["name"], "code": r["error"], **({"reason": r["reason"]} if r.get("reason") else {})}
              for r in results if r["error"]]
    return {"ok": not errors, "errors": errors, "accounts": results, "hits": hits, "limits": sorted(limits)}


def _bodies_for_account(account: MailAccount, items: list[dict], deadline: Deadline, body_chars: int,
                        forbidden_roots: tuple[str, ...]) -> list[dict]:
    out: list[dict] = []
    imap = None

    def failed(item: dict, code: str) -> dict:
        return {"ref_key": [item["account"], item["folder"], item["uidvalidity"], item["uid"]], "error": code}

    try:
        context = tls_context(read_ca_file(account.ca_file, forbidden_roots))
        imap = connect(account, context, deadline)
    except Exception as exc:  # noqa: BLE001
        close_quietly(imap)
        return [failed(item, error_code(exc)) for item in items]
    try:
        selected: tuple[str, int] | None = None
        for index, item in enumerate(items):
            try:
                if selected is None or selected[0] != item["folder"]:
                    selected = (item["folder"], _examine(imap, item["folder"], deadline))
                if selected[1] != item["uidvalidity"]:
                    out.append(failed(item, "mismatch"))
                    continue
                imap.set_timeout(deadline.op_timeout())
                typ, data = imap.uid("FETCH", str(item["uid"]), BODY_ITEMS)
                if typ != "OK":
                    raise WorkerFailure("protocol")
                found, conflicts = collect_fetch(data, {item["uid"]})
                if item["uid"] not in found or item["uid"] in conflicts:
                    out.append(failed(item, "protocol"))
                    continue
                out.append(body_record(item, found[item["uid"]], body_chars, deadline))
            except (WorkerFailure, FetchSyntax) as exc:
                out.append(failed(item, error_code(exc)))
                if error_code(exc) == "folder_missing":
                    selected = None
            except Exception as exc:  # noqa: BLE001 - the connection is unusable now
                code = error_code(exc)
                out.extend(failed(rest, code) for rest in items[index:])
                break
    finally:
        close_quietly(imap)
    return out


def body_record(item: dict, items: dict, body_chars: int, deadline: Deadline) -> dict:
    """What the parent may see of one message: cleaned headers and bounded, inert text."""
    ref_key = [item["account"], item["folder"], item["uidvalidity"], item["uid"]]
    header = items.get("HEADER")
    raw = items.get("BODY")
    size = _int_item(items.get("RFC822.SIZE"))
    try:
        fields = parse_headers(header if isinstance(header, bytes) else b"")
    except Exception:  # noqa: BLE001
        fields = None
    try:
        body = extract_body(raw if isinstance(raw, bytes) else b"", max_chars=body_chars,
                            declared_size=size or None, deadline=deadline.expired)
    except Exception:  # noqa: BLE001
        body = None
    if fields is None:
        return {"ref_key": ref_key, "from_name": "", "from_addr": None, "reply_to_addr": None,
                "subject": UNREADABLE, "date": None, "message_id_ok": False, "text": "(could not read this mail)",
                "source": "none", "truncated": False, "attachments": 0, "signals": []}
    sender, reply_to = fields["from"], fields["reply_to"]
    extra = list(body.signals) if body is not None else []
    from_domain, reply_domain = domain_of(sender.addr), domain_of(reply_to.addr)
    if reply_domain and (not from_domain or not _same_site(reply_domain, from_domain)):
        extra.append("reply_to_differs")
    if reply_to.idn:
        extra.append("idn")
    text = body.text if body is not None else "(could not read this mail)"
    signals = injection_signals(f"{fields['subject']}\n{text}", body.hidden_dropped if body else 0, 0, sender,
                                tuple(extra))
    return {
        "ref_key": ref_key, "from_name": sender.name, "from_addr": sender.addr, "reply_to_addr": reply_to.addr,
        "subject": fields["subject"], "date": fields["date"], "message_id_ok": fields["message_id_ok"],
        "text": text, "source": body.source if body is not None else "none",
        "truncated": body.truncated if body is not None else False,
        "attachments": body.attachments if body is not None else 0, "signals": list(signals),
    }


def _forbidden_roots(request: dict) -> tuple[str, ...]:
    roots = request.get("forbidden_roots", [])
    if not isinstance(roots, list) or len(roots) > 10:
        raise WorkerFailure("bad_request")
    if not all(isinstance(r, str) and os.path.isabs(r) and "\0" not in r for r in roots):
        raise WorkerFailure("bad_request")
    return tuple(roots)


def _int_field(request: dict, key: str, low: int, high: int, default: int) -> int:
    value = request.get(key, default)
    if type(value) is not int or not low <= value <= high:
        raise WorkerFailure("bad_request")
    return value


def _describe(config: ConnectorConfig) -> dict:
    return {
        "accounts": [{"name": a.name, "folders": list(a.folders), "has_address": a.address is not None,
                      "address": a.address,  # the owner's own address, to name the account to the owner
                      "allow_draft_append": a.allow_draft_append, "drafts_folder": a.drafts_folder,
                      "allow_sort": a.allow_sort, "allow_send": a.allow_send}
                     for a in config.accounts],
        "calendars": [{"name": c.name} for c in config.calendars],
    }


def _selected(request: dict, config: ConnectorConfig) -> list[MailAccount]:
    """The accounts a request names ("accounts": [names]), or all of them."""
    names = request.get("accounts")
    if names is None:
        return list(config.accounts)
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        raise WorkerFailure("bad_request")
    return [a for a in config.accounts if a.name in names]


def _check(request: dict, config: ConnectorConfig, deadline: Deadline) -> dict:
    roots = _forbidden_roots(request)
    connect_now = request.get("connect", False) is True
    accounts = _selected(request, config)  # a paused account (refused login) is left out by the caller
    results: list[dict] = []
    for account in accounts:
        code = "ok"
        features: list[str] = []
        imap = None
        try:
            context = tls_context(read_ca_file(account.ca_file, roots))
            if connect_now:
                share = deadline.share(max(MIN_ACCOUNT_SHARE_S, deadline.remaining() / len(accounts)))
                imap = connect(account, context, share)
                imap.set_timeout(share.op_timeout())
                typ, data = imap.capability()  # after login: many servers announce more than in the greeting
                if typ == "OK":
                    words = b" ".join(d for d in data or () if isinstance(d, bytes)).decode("ascii", "replace")
                    features = sorted(FEATURES & set(words.upper().split()))
                for folder in account.folders:
                    imap.set_timeout(share.op_timeout())
                    typ, _ = imap.status(quote_mailbox(folder), "(MESSAGES)")
                    if typ != "OK":
                        code = "folder_missing"
                        break
        except Exception as exc:  # noqa: BLE001
            code = error_code(exc)
        finally:
            close_quietly(imap)
        results.append({"account": account.name, "code": code, **({"features": features} if features else {})})
    calendars = [{"calendar": c.name, "code": "not_checked"} for c in config.calendars]
    errors = [{"account": r["account"], "code": r["code"]} for r in results if r["code"] != "ok"]
    return {"ok": not errors, "errors": errors, "accounts": results, "calendars": calendars}


def _scan(request: dict, config: ConnectorConfig, deadline: Deadline, today: date) -> dict:
    roots = _forbidden_roots(request)
    days = _int_field(request, "days", 1, MAX_DAYS, 7)
    per_folder = _int_field(request, "max_per_folder", 1, MAX_PER_FOLDER, 50)
    accounts = _selected(request, config)
    results: list[dict] = []
    share = max(MIN_ACCOUNT_SHARE_S, deadline.remaining() / max(1, len(accounts)))
    for account in accounts:
        if deadline.expired():
            results.append({"name": account.name, "error": "timeout", "folders": {}})
            continue
        results.append(scan_account(account, deadline.share(share), days, per_folder, today, roots))
    errors = [{"account": r["name"], "code": r["error"], **({"reason": r["reason"]} if r.get("reason") else {})}
              for r in results if r["error"]]
    return {"ok": not errors, "errors": errors, "accounts": results}


def _bodies(request: dict, config: ConnectorConfig, deadline: Deadline) -> dict:
    roots = _forbidden_roots(request)
    body_chars = _int_field(request, "body_chars", 100, MAX_BODY_CHARS, 4000)
    raw_items = request.get("items")
    if not isinstance(raw_items, list) or not 1 <= len(raw_items) <= MAX_BODY_ITEMS:
        raise WorkerFailure("bad_request")
    grouped: dict[str, list[dict]] = {}
    for raw in raw_items:
        if not isinstance(raw, dict) or set(raw) != {"account", "folder", "uidvalidity", "uid"}:
            raise WorkerFailure("bad_request")
        account = config.account(raw["account"]) if isinstance(raw["account"], str) else None
        if account is None or raw["folder"] not in account.folders:
            raise WorkerFailure("bad_request")
        for key in ("uidvalidity", "uid"):
            if type(raw[key]) is not int or not 0 < raw[key] < 2 ** 32:
                raise WorkerFailure("bad_request")
        grouped.setdefault(account.name, []).append(raw)
    records: list[dict] = []
    for name, items in grouped.items():
        account = config.account(name)
        assert account is not None
        records.extend(_bodies_for_account(account, sorted(items, key=lambda i: (i["folder"], i["uid"])),
                                           deadline, body_chars, roots))
    errors = [{"account": r["ref_key"][0], "code": r["error"]} for r in records if "error" in r]
    return {"ok": not errors, "errors": errors, "items": records}


def _draft_message(account: MailAccount, request: dict) -> bytes:
    """The draft as RFC 5322 bytes, built only from validated fields."""
    from email.message import EmailMessage
    from email.utils import formatdate, make_msgid

    to = request.get("to")
    subject = request.get("subject")
    body = request.get("body")
    reply_to_id = request.get("in_reply_to")
    if not isinstance(to, str) or len(to) > 254 or not ADDRESS_RE.fullmatch(to):
        raise WorkerFailure("bad_request")
    if not isinstance(subject, str) or not isinstance(body, str) or len(body) > MAX_DRAFT_CHARS:
        raise WorkerFailure("bad_request")
    if reply_to_id is not None and (not isinstance(reply_to_id, str) or not MESSAGE_ID_RE.fullmatch(reply_to_id)):
        raise WorkerFailure("bad_request")
    text, _ = clean_block(body, MAX_DRAFT_CHARS)
    msg = EmailMessage()
    msg["From"] = account.address
    msg["To"] = to
    msg["Subject"] = clean_line(subject, 200)
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=domain_of(account.address) or None)
    if reply_to_id:
        msg["In-Reply-To"] = reply_to_id
        msg["References"] = reply_to_id
    msg.set_content(text or "\n")
    return bytes(msg).replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")


def _draft(request: dict, config: ConnectorConfig, deadline: Deadline) -> dict:
    roots = _forbidden_roots(request)
    name = request.get("account")
    account = config.account(name) if isinstance(name, str) else None
    if account is None:
        raise WorkerFailure("bad_request")
    if not account.allow_draft_append or not account.drafts_folder or not account.address:
        raise WorkerFailure("append_disabled")
    raw = _draft_message(account, request)
    imap = None
    try:
        context = tls_context(read_ca_file(account.ca_file, roots))
        imap = connect(account, context, deadline, mode="append")
        imap.set_timeout(deadline.op_timeout())
        typ, data = imap.list('""', quote_mailbox(account.drafts_folder))
        if typ != "OK" or not any(isinstance(d, bytes) and d.strip() for d in data or ()):
            raise WorkerFailure("drafts_folder_missing")
        imap.set_timeout(deadline.op_timeout())
        typ, _ = imap.append(quote_mailbox(account.drafts_folder), "(\\Draft)", None, raw)
        if typ != "OK":
            raise WorkerFailure("protocol")
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "errors": [{"account": account.name, "code": error_code(exc)}]}
    finally:
        close_quietly(imap)
    return {"ok": True, "errors": [], "account": account.name, "folder": account.drafts_folder}


# --- sending (Mail-Hub stage 5): one own message over SMTP submission, STARTTLS enforced -----------


def _close_smtp(smtp: smtplib.SMTP | None) -> None:
    if smtp is None:
        return
    try:
        smtp.quit()
    except Exception:  # noqa: BLE001 - closing must never raise
        try:
            smtp.close()
        except Exception:  # noqa: BLE001
            pass


REPLY_CHECK_ITEMS = "(UID BODY.PEEK[HEADER.FIELDS (FROM)])"


def _reply_target(request: dict, account: MailAccount) -> dict:
    """The mail being answered: {"folder", "uidvalidity", "uid"} in one of the account's folders."""
    item = request.get("reply_to_mail")
    if not isinstance(item, dict) or set(item) != {"folder", "uidvalidity", "uid"}:
        raise WorkerFailure("bad_request")
    if item["folder"] not in account.folders:
        raise WorkerFailure("bad_request")
    for key in ("uidvalidity", "uid"):
        if type(item[key]) is not int or not 0 < item[key] < 2 ** 32:
            raise WorkerFailure("bad_request")
    return item


def _check_reply_target(account: MailAccount, context: ssl.SSLContext, item: dict, to: str,
                        deadline: Deadline) -> None:
    """The recipient must be the sender of a mail that is in the account right now (read-only look).

    Any process of this user can start the worker; without this check a direct call could send to anyone
    once allow_send is on. With it a direct call can only answer someone who wrote to this account.
    """
    imap = None
    try:
        imap = connect(account, context, deadline)
        if _examine(imap, item["folder"], deadline) != item["uidvalidity"]:
            raise WorkerFailure("not_a_reply")
        imap.set_timeout(deadline.op_timeout())
        typ, data = imap.uid("FETCH", str(item["uid"]), REPLY_CHECK_ITEMS)
        if typ != "OK":
            raise WorkerFailure("protocol")
        found, conflicts = collect_fetch(data, {item["uid"]})
        if item["uid"] not in found or item["uid"] in conflicts:
            raise WorkerFailure("not_a_reply")
        header = found[item["uid"]].get("HEADER")
        sender = parse_headers(header if isinstance(header, bytes) else b"")["from"].addr
        if not sender or sender.lower() != to.lower():
            raise WorkerFailure("not_a_reply")
    finally:
        close_quietly(imap)


def _send(request: dict, config: ConnectorConfig, deadline: Deadline, send_pin: SendCode | None) -> dict:
    """Send one reply for an account with "allow_send": true.

    The parent asks only after the person's level-3 approval; this process checks what it can on its own:
    it runs as its own system user (send_pin is only set then) and the person's send code is right, the
    account allows sending, the recipient is the sender of the answered mail (looked up in the account
    first), the message is built from our validated fields (one recipient, From is the account's address),
    and the password only ever travels inside TLS. The server must offer STARTTLS; without it the worker
    stops before AUTH (no plain-text fallback, no implicit-TLS guessing).
    """
    roots = _forbidden_roots(request)
    name = request.get("account")
    account = config.account(name) if isinstance(name, str) else None
    if account is None:
        raise WorkerFailure("bad_request")
    if not account.allow_send or not account.smtp_host or not account.address or send_pin is None:
        raise WorkerFailure("send_disabled")
    raw = _draft_message(account, request)
    target = _reply_target(request, account)
    send_pin.check(request.get("pin"))  # the send code, before any connection; a wrong one counts towards the lock
    smtp = None
    in_data = False
    try:
        context = tls_context(read_ca_file(account.ca_file, roots))
        _check_reply_target(account, context, target, request["to"], deadline)
        deadline.check()
        # a fixed EHLO name: never our host name (it would reach the recipient in Received headers),
        # and no unbounded getfqdn() lookup
        smtp = smtplib.SMTP(account.smtp_host, account.smtp_port, local_hostname="[127.0.0.1]",
                            timeout=deadline.op_timeout())
        smtp.set_debuglevel(0)  # never print the dialogue (it would hold AUTH)
        deadline.check()
        code, _ = smtp.ehlo()
        if code != 250 or not smtp.has_extn("starttls"):
            raise WorkerFailure("no_starttls")
        smtp.starttls(context=context)
        if not isinstance(smtp.sock, ssl.SSLSocket):
            raise WorkerFailure("no_starttls")
        deadline.check()
        code, _ = smtp.ehlo()
        if code != 250:
            raise WorkerFailure("protocol")
        smtp.login(account.user, account.password)
        deadline.check()
        code, _ = smtp.mail(account.address)
        if code != 250:
            raise WorkerFailure("rejected")
        code, _ = smtp.rcpt(request["to"])
        if code not in (250, 251):
            raise WorkerFailure("rejected")
        in_data = True  # from here on a lost answer may mean the server already took the mail
        code, _ = smtp.data(raw)
        if code != 250:
            raise WorkerFailure("rejected")
    except Exception as exc:  # noqa: BLE001 - the code only, never the text
        code = error_code(exc)
        if in_data and not isinstance(exc, (WorkerFailure, smtplib.SMTPDataError)):
            code = "uncertain"  # never "connect"/"timeout": the parent must not offer a retry
        return {"ok": False, "errors": [{"account": account.name, "code": code}]}
    finally:
        _close_smtp(smtp)
    return {"ok": True, "errors": [], "account": account.name, "sent": True}


# --- sorting (Mail-Hub stage 2): flag important mail, move automated mail to one folder ----------


_COPYUID_UNTAGGED = re.compile(rb"\s*([0-9]{1,10}) ([0-9:,]{1,2000}) ([0-9:,]{1,2000})\s*")
_COPYUID_TAGGED = re.compile(rb"\[COPYUID ([0-9]{1,10}) ([0-9:,]{1,2000}) ([0-9:,]{1,2000})\]")


def _uid_list(value: object) -> list[int]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > MAX_SORT_ITEMS:
        raise WorkerFailure("bad_request")
    if not all(type(u) is int and 0 < u < 2 ** 32 for u in value) or len(set(value)) != len(value):
        raise WorkerFailure("bad_request")
    return sorted(value)


def _validity_field(request: dict, key: str) -> int:
    value = request.get(key)
    if type(value) is not int or not 0 < value < 2 ** 32:
        raise WorkerFailure("bad_request")
    return value


def _sort_account(request: dict, config: ConnectorConfig) -> MailAccount:
    name = request.get("account")
    account = config.account(name) if isinstance(name, str) else None
    if account is None:
        raise WorkerFailure("bad_request")
    if not account.allow_sort or not account.sort_folder:
        raise WorkerFailure("sort_disabled")
    return account


def _expand(text: bytes, cap: int) -> list[int] | None:
    """A UID set from COPYUID as a list in order (a range counts upwards, also when written 4:2),
    or None when it is not plain or larger than cap."""
    out: list[int] = []
    for part in text.split(b","):
        low_text, _, high_text = part.partition(b":")
        if not low_text.isdigit() or (high_text and not high_text.isdigit()):
            return None
        low = int(low_text)
        high = int(high_text) if high_text else low
        low, high = min(low, high), max(low, high)
        if len(out) + high - low + 1 > cap:
            return None
        out.extend(range(low, high + 1))
    return out


def _copyuid(untagged: list, tagged: list, batch: list[int]) -> tuple[int | None, dict[int, int]]:
    """(destination UIDVALIDITY, {old uid: new uid}) from the COPYUID answers of one MOVE (RFC 4315:
    source and destination sets correspond in order; a server may split one MOVE into several
    answers). Empty when there is none or when the answers contradict each other."""
    raws = [(_COPYUID_UNTAGGED.fullmatch(r) if isinstance(r, bytes) else None) for r in untagged or ()]
    raws += [(_COPYUID_TAGGED.search(r) if isinstance(r, bytes) else None) for r in tagged or ()]
    validity: int | None = None
    mapping: dict[int, int] = {}
    for match in raws:
        if match is None:
            continue
        source, target = _expand(match.group(2), len(batch)), _expand(match.group(3), len(batch))
        if source is None or target is None or len(source) != len(target) or not set(source) <= set(batch):
            return None, {}
        if validity is not None and int(match.group(1)) != validity:
            return None, {}
        validity = int(match.group(1))
        for old, new in zip(source, target):
            if mapping.get(old, new) != new:
                return None, {}
            mapping[old] = new
    if len(set(mapping.values())) != len(mapping):
        return None, {}  # two mails cannot get the same new UID
    return validity, mapping


def _features(imap: GuardedIMAP, deadline: Deadline) -> set[str]:
    imap.set_timeout(deadline.op_timeout())
    typ, data = imap.capability()
    if typ != "OK":
        return set()
    return set(b" ".join(d for d in data or () if isinstance(d, bytes)).decode("ascii", "replace").upper().split())


def _open_folder(imap: GuardedIMAP, folder: str, deadline: Deadline) -> int:
    """SELECT (read-write) and return the UIDVALIDITY. Only INBOX and the sort folder pass the guard."""
    imap.set_timeout(deadline.op_timeout())
    imap.untagged_responses.pop("UIDVALIDITY", None)
    typ, _ = imap.select(quote_mailbox(folder))
    if typ != "OK":
        raise WorkerFailure("folder_missing")
    uidvalidity = _uidvalidity(imap)
    if uidvalidity is None:
        raise WorkerFailure("protocol")
    return uidvalidity


def _ensure_sort_folder(imap: GuardedIMAP, folder: str, deadline: Deadline) -> bool:
    """The sort folder exists afterwards and is no special-use folder (trash, junk, sent, drafts,
    all); True when this call created (and subscribed) it."""
    def attributes() -> set[str] | None:
        imap.set_timeout(deadline.op_timeout())
        typ, data = imap.list('""', quote_mailbox(folder))
        if typ != "OK":
            return None
        found: set[str] | None = None
        for line in data or ():
            match = re.match(rb"\s*\(([^)]*)\)", line) if isinstance(line, bytes) else None
            if match:
                found = (found or set()) | {w.decode("ascii", "replace").lower() for w in match.group(1).split()}
        return found

    attrs = attributes()
    created = False
    if attrs is None:
        imap.set_timeout(deadline.op_timeout())
        typ, _ = imap.create(quote_mailbox(folder))
        attrs = attributes() if typ == "OK" else None
        if attrs is None:
            raise WorkerFailure("sort_folder_missing")
        created = True
        try:
            imap.set_timeout(deadline.op_timeout())
            imap.subscribe(quote_mailbox(folder))  # mail apps that show subscribed folders only
        except imaplib.IMAP4.error:
            pass
    if attrs & SPECIAL_USE_REFUSED:
        raise WorkerFailure("sort_folder_special")
    return created


def _current_flags(imap: GuardedIMAP, uids: list[int], deadline: Deadline) -> dict[int, set[str]]:
    """{uid: lower-case flags} for the UIDs that still exist in the selected folder. A UID with
    conflicting answers is left out: it is not touched."""
    found: dict[int, set[str]] = {}
    for start in range(0, len(uids), FETCH_BATCH):
        batch = uids[start:start + FETCH_BATCH]
        imap.set_timeout(deadline.op_timeout())
        typ, data = imap.uid("FETCH", ",".join(map(str, batch)), "(UID FLAGS)")
        if typ != "OK":
            raise WorkerFailure("protocol")
        items, conflicts = collect_fetch(data, set(batch))
        for uid, fields in items.items():
            if uid in conflicts:
                continue
            flags = fields.get("FLAGS")
            if isinstance(flags, list):  # without FLAGS we cannot tell whether the person flagged it: skip
                found[uid] = {str(f).lower() for f in flags}
    return found


def _store(imap: GuardedIMAP, uids: list[int], sign: str, deadline: Deadline, done: list,
           uncertain: list) -> None:
    """UID STORE in batches; done grows as each batch is confirmed. While a batch is on its way
    it sits in uncertain: if the answer never comes, the server may or may not have done it."""
    for start in range(0, len(uids), MOVE_BATCH):
        batch = uids[start:start + MOVE_BATCH]
        imap.set_timeout(deadline.op_timeout())
        uncertain[:] = batch
        typ, _ = imap.uid("STORE", ",".join(map(str, batch)), f"{sign}FLAGS.SILENT", SORT_FLAG)
        uncertain.clear()
        if typ != "OK":
            raise WorkerFailure("protocol")
        done.extend(batch)


def _move(imap: GuardedIMAP, uids: list[int], target: str, deadline: Deadline, done: list,
          uncertain: list) -> int | None:
    """UID MOVE in batches; appends [old uid, new uid or None] to done as each batch completes,
    so a later failure still reports what already moved (uncertain as in _store). Returns the
    target UIDVALIDITY."""
    validity: int | None = None
    for start in range(0, len(uids), MOVE_BATCH):
        batch = uids[start:start + MOVE_BATCH]
        imap.set_timeout(deadline.op_timeout())
        imap.untagged_responses.pop("COPYUID", None)
        uncertain[:] = batch
        # _simple_command (not uid()) keeps the tagged text, where some servers put COPYUID.
        typ, tagged = imap._simple_command("UID", "MOVE", ",".join(map(str, batch)), quote_mailbox(target))
        uncertain.clear()
        if typ != "OK":
            raise WorkerFailure("protocol")
        batch_validity, mapping = _copyuid(imap.untagged_responses.pop("COPYUID", None) or [], tagged, batch)
        validity = batch_validity or validity
        done.extend([uid, mapping.get(uid)] for uid in batch)
    return validity


def _sort(request: dict, config: ConnectorConfig, deadline: Deadline) -> dict:
    """Flag the given INBOX UIDs and move the others to the sort folder. Mails that are gone or
    that the person flagged are skipped, and so is a mail to move that carries one of the person's
    tags (OWNER_MARKS). The answer lists every change, for the undo log."""
    roots = _forbidden_roots(request)
    account = _sort_account(request, config)
    inbox_validity = _validity_field(request, "uidvalidity")
    flag, later = _uid_list(request.get("flag")), _uid_list(request.get("later"))
    if set(flag) & set(later) or len(flag) + len(later) > MAX_SORT_ITEMS:
        raise WorkerFailure("bad_request")
    result: dict = {"account": account.name, "folder": account.sort_folder, "code": "ok", "created": False,
                    "uidvalidity": inbox_validity, "flagged": [], "moved": [], "later_uidvalidity": None,
                    "skipped": 0, "uncertain_flag": [], "uncertain_move": []}
    imap = None
    try:
        context = tls_context(read_ca_file(account.ca_file, roots))
        imap = connect(account, context, deadline, mode="sort")
        if not {"MOVE", "UIDPLUS"} <= _features(imap, deadline):
            raise WorkerFailure("no_move")
        result["created"] = _ensure_sort_folder(imap, account.sort_folder, deadline)
        if _open_folder(imap, "INBOX", deadline) != inbox_validity:
            raise WorkerFailure("stale")
        present = _current_flags(imap, flag + later, deadline)
        to_flag = [u for u in flag if u in present and "\\flagged" not in present[u]]
        to_move = [u for u in later if u in present and not present[u] & OWNER_MARKS]
        result["skipped"] = len(flag) + len(later) - len(to_flag) - len(to_move)
        _store(imap, to_flag, "+", deadline, result["flagged"], result["uncertain_flag"])
        result["later_uidvalidity"] = _move(imap, to_move, account.sort_folder, deadline, result["moved"],
                                            result["uncertain_move"])
    except Exception as exc:  # noqa: BLE001 - what already changed is still reported
        result["code"] = error_code(exc)
    finally:
        close_quietly(imap)
    errors = [] if result["code"] == "ok" else [{"account": account.name, "code": result["code"]}]
    return {"ok": not errors, "errors": errors, **result}


def _unsort(request: dict, config: ConnectorConfig, deadline: Deadline) -> dict:
    """The undo: move the given sort-folder UIDs back to INBOX and remove \\Flagged from the given
    INBOX UIDs. Each side runs on its own and reports its own code (back_code, unflag_code), so a
    changed folder on one side does not block the other. The folder must still be the one the run
    used (the log names it): a renamed sort folder stops the move back (sort_folder_changed)."""
    roots = _forbidden_roots(request)
    account = _sort_account(request, config)
    back, unflag = _uid_list(request.get("back")), _uid_list(request.get("unflag"))
    if not back and not unflag:
        raise WorkerFailure("bad_request")
    later_validity = _validity_field(request, "later_uidvalidity") if back else None
    inbox_validity = _validity_field(request, "uidvalidity") if unflag else None
    folder = request.get("folder")
    if back and not isinstance(folder, str):
        raise WorkerFailure("bad_request")
    result: dict = {"account": account.name, "code": "ok", "back_code": "ok", "unflag_code": "ok",
                    "returned": [], "unflagged": [], "skipped": 0, "uncertain_back": [], "uncertain_unflag": []}
    imap = None
    try:
        context = tls_context(read_ca_file(account.ca_file, roots))
        imap = connect(account, context, deadline, mode="sort")
    except Exception as exc:  # noqa: BLE001
        result["code"] = result["back_code"] = result["unflag_code"] = error_code(exc)
    try:
        if imap is not None and back:
            try:
                if folder != account.sort_folder:
                    raise WorkerFailure("sort_folder_changed")
                if "MOVE" not in _features(imap, deadline):
                    raise WorkerFailure("no_move")
                if _open_folder(imap, account.sort_folder, deadline) != later_validity:
                    raise WorkerFailure("stale")
                present = _current_flags(imap, back, deadline)
                result["skipped"] += len(back) - len(present)
                _move(imap, [u for u in back if u in present], "INBOX", deadline, result["returned"],
                      result["uncertain_back"])
            except Exception as exc:  # noqa: BLE001
                result["back_code"] = error_code(exc)
        if imap is not None and unflag:
            try:
                if _open_folder(imap, "INBOX", deadline) != inbox_validity:
                    raise WorkerFailure("stale")
                present = _current_flags(imap, unflag, deadline)
                flagged = [u for u in unflag if "\\flagged" in present.get(u, set())]
                result["skipped"] += len(unflag) - len(flagged)
                _store(imap, flagged, "-", deadline, result["unflagged"], result["uncertain_unflag"])
            except Exception as exc:  # noqa: BLE001
                result["unflag_code"] = error_code(exc)
    finally:
        close_quietly(imap)
    if result["code"] == "ok":
        result["code"] = next((c for c in (result["back_code"], result["unflag_code"]) if c != "ok"), "ok")
    errors = [] if result["code"] == "ok" else [{"account": account.name, "code": result["code"]}]
    return {"ok": not errors, "errors": errors, **result}


def _optional_uid(request: dict, key: str, low: int) -> int | None:
    value = request.get(key)
    if value is not None and (type(value) is not int or not low <= value < 2 ** 32):
        raise WorkerFailure("bad_request")
    return value


def _backlog(request: dict, config: ConnectorConfig, deadline: Deadline, today: date) -> dict:
    """Old INBOX mail of one sort account, read only (STATUS, EXAMINE, UID SEARCH BEFORE, FETCH with
    PEEK). Old means: arrived before `days` days ago (the complement of the scan window). Up to
    `limit` records: first the old UIDs between `above` and `ceiling` (mail that became old since the
    backlog started), oldest first, then the old UIDs below `below`, newest first. The answer names
    the UIDs it was asked to look at (asked_up, asked_down) so the caller can move its marks past
    mails that could not be read."""
    roots = _forbidden_roots(request)
    account = _sort_account(request, config)
    days = _int_field(request, "days", 1, MAX_DAYS, 7)
    limit = _int_field(request, "limit", 1, MAX_BACKLOG, 100)
    below = _optional_uid(request, "below", 1)
    above = _optional_uid(request, "above", 0)
    ceiling = _optional_uid(request, "ceiling", 1)
    if (above is None) != (ceiling is None) or (above is not None and above >= ceiling):
        raise WorkerFailure("bad_request")
    result: dict = {"account": account.name, "code": "ok", "uidvalidity": None, "uidnext": None, "older": 0,
                    "newest": 0, "remaining": 0, "asked_up": None, "asked_down": None, "records": [], "skipped": 0}
    imap = None
    try:
        context = tls_context(read_ca_file(account.ca_file, roots))
        imap = connect(account, context, deadline)
        imap.set_timeout(deadline.op_timeout())
        typ, data = imap.status(quote_mailbox("INBOX"), "(UIDNEXT UIDVALIDITY)")
        if typ != "OK":
            raise WorkerFailure("folder_missing")
        result["uidnext"] = parse_status(data, "INBOX").get("UIDNEXT")
        result["uidvalidity"] = _examine(imap, "INBOX", deadline)
        imap.set_timeout(deadline.op_timeout())
        typ, data = imap.uid("SEARCH", "BEFORE", imap_date(today - timedelta(days=days)))
        if typ != "OK":
            raise WorkerFailure("protocol")
        uids = parse_search(data)
        up = [u for u in uids if above is not None and above < u < ceiling]
        down = [u for u in uids if (below is None or u < below) and (above is None or u <= above)]
        up_asked = up[:limit]
        down_asked = down[-(limit - len(up_asked)):] if limit > len(up_asked) else []
        result.update(older=len(uids), newest=uids[-1] if uids else 0, remaining=len(up) + len(down),
                      asked_up=up_asked[-1] if up_asked else None, asked_down=down_asked[0] if down_asked else None)
        result["records"], result["skipped"] = fetch_records(imap, sorted(up_asked + down_asked), deadline)
    except Exception as exc:  # noqa: BLE001 - the code only, never the text
        result["code"] = error_code(exc)
        result["records"] = []
    finally:
        close_quietly(imap)
    errors = [] if result["code"] == "ok" else [{"account": account.name, "code": result["code"]}]
    return {"ok": not errors, "errors": errors, **result}


def _review(request: dict, config: ConnectorConfig, deadline: Deadline, today: date) -> dict:
    """The mail in the sort folder of one sort account that arrived in the last `days` days, read only
    (EXAMINE, UID SEARCH SINCE, FETCH with PEEK), newest `limit` of them: to check what sorting moved
    there. A sort folder that does not exist yet answers folder_missing."""
    roots = _forbidden_roots(request)
    account = _sort_account(request, config)
    days = _int_field(request, "days", 1, MAX_DAYS, 7)
    limit = _int_field(request, "limit", 1, MAX_REVIEW, 50)
    result: dict = {"account": account.name, "code": "ok", "uidvalidity": None, "found": 0,
                    "records": [], "skipped": 0}
    imap = None
    try:
        context = tls_context(read_ca_file(account.ca_file, roots))
        imap = connect(account, context, deadline)
        result["uidvalidity"] = _examine(imap, account.sort_folder, deadline)
        imap.set_timeout(deadline.op_timeout())
        typ, data = imap.uid("SEARCH", "SINCE", imap_date(today - timedelta(days=days)))
        if typ != "OK":
            raise WorkerFailure("protocol")
        uids = parse_search(data)
        result["found"] = len(uids)
        result["records"], result["skipped"] = fetch_records(imap, uids[-limit:], deadline)
    except Exception as exc:  # noqa: BLE001 - the code only, never the text
        result["code"] = error_code(exc)
        result["records"] = []
    finally:
        close_quietly(imap)
    errors = [] if result["code"] == "ok" else [{"account": account.name, "code": result["code"]}]
    return {"ok": not errors, "errors": errors, **result}


def _verify(request: dict, send_pin: SendCode | None) -> dict:
    """Checks one authenticator code and does nothing else (no connection): serve asks for it on level-3
    approvals, so the secret stays with this process. Counts and locks like `send`."""
    if send_pin is None:
        raise WorkerFailure("send_disabled")
    send_pin.check(request.get("pin"))
    return {"ok": True, "errors": []}


def handle(request: dict, config: ConnectorConfig, now: float, *, today: date | None = None,
           clock=time.monotonic, send_pin: SendCode | None = None, search_gate: SearchGate | None = None) -> dict:
    """One request -> one response dict (protocol, ok, errors, ...). send_pin and search_gate are set only in the
    hardened setup; without send_pin `send` answers send_disabled, without search_gate the one-search-a-minute
    limit is the caller's (the worker of the default setup keeps no state)."""
    try:
        if not isinstance(request, dict) or request.get("protocol") != PROTOCOL:
            raise WorkerFailure("bad_request")
        command = request.get("command")
        if command not in COMMANDS:
            raise WorkerFailure("bad_request")
        seconds = request.get("deadline_s", 45)
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not 0 < seconds <= MAX_DEADLINE_S:
            raise WorkerFailure("bad_request")
        deadline = Deadline(now + float(seconds), clock)
        if command == "describe":
            body = {"ok": True, "errors": [], **_describe(config)}
        elif command == "check":
            body = _check(request, config, deadline)
        elif command == "scan":
            body = _scan(request, config, deadline, today or date.today())
        elif command == "draft":
            body = _draft(request, config, deadline)
        elif command == "send":
            body = _send(request, config, deadline, send_pin)
        elif command == "verify":
            body = _verify(request, send_pin)
        elif command == "sort":
            body = _sort(request, config, deadline)
        elif command == "unsort":
            body = _unsort(request, config, deadline)
        elif command == "backlog":
            body = _backlog(request, config, deadline, today or date.today())
        elif command == "review":
            body = _review(request, config, deadline, today or date.today())
        elif command == "search":
            body = _search(request, config, deadline, search_gate)
        else:
            body = _bodies(request, config, deadline)
    except WorkerFailure as exc:
        body = {"ok": False, "errors": [{"code": exc.code}]}
    except Exception as exc:  # noqa: BLE001 - type name only, never the text
        body = {"ok": False, "errors": [{"code": "internal", "type": type(exc).__name__}]}
    return {"protocol": PROTOCOL, **body}


def main(argv: list[str] | None = None) -> int:
    """Read one request from stdin, write one response to stdout, exit 0. Never raises.

    Run as the worker's own system user (the hardened setup: its service starts it with stdin and stdout on the
    connection), it answers only the agreed peer (exit 1 without a byte otherwise), reads the config from
    the system config of its instance (PA_INSTANCE, set by the unit), ignores PA_MAIL_CONFIG, and only then can `send` (with the send code).
    `new-code` as the only argument sets up a new send code instead (the install script)."""
    args = argv or []
    if args == ["new-code"]:
        return new_code_command()
    if args:
        return 2
    if peer_problem(0) is not None:
        return 1  # a stranger on the service's socket gets nothing, not even an error code
    try:
        harden_process()
        arm_alarm(None)  # a peer that never closes its side must not hold the worker past MAX_DEADLINE_S
        problem = stdlib_problem()
        if problem:
            response = {"protocol": PROTOCOL, "ok": False, "errors": [{"code": "internal", "type": "stdlib"}]}
        else:
            raw = sys.stdin.buffer.read(MAX_REQUEST + 1)
            if len(raw) > MAX_REQUEST:
                raise WorkerFailure("bad_request")
            try:
                request = json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                raise WorkerFailure("bad_request") from None
            arm_alarm(request)
            # The unit (not the caller) sets PA_INSTANCE, and system mode also needs this process to run as that
            # instance's own user: the variable cannot point a worker at the files of another instance.
            paths = worker_paths(os.environ.get(INSTANCE_ENV, ""))
            system = system_mode(paths.user)
            path = str(paths.system_config) if system else os.environ.get("PA_MAIL_CONFIG", "")
            if not path or not os.path.isabs(path):
                raise WorkerFailure("config")
            try:
                config = load_connector_config(Path(path))
            except MailConfigError as exc:
                # Key paths only (never a value): safe to show the person.
                response = {"protocol": PROTOCOL, "ok": False, "errors": [{"code": "config", "detail": str(exc)}]}
            else:
                send_pin = SendCode(paths.send_code_file, paths.state_dir) if system else None
                search_gate = SearchGate(paths.state_dir) if system else None
                response = handle(request, config, time.monotonic(), send_pin=send_pin, search_gate=search_gate)
    except WorkerFailure as exc:
        response = {"protocol": PROTOCOL, "ok": False, "errors": [{"code": exc.code}]}
    except BaseException as exc:  # noqa: BLE001 - type name only
        response = {"protocol": PROTOCOL, "ok": False, "errors": [{"code": "internal", "type": type(exc).__name__}]}
    try:
        sys.stdout.buffer.write(json.dumps(response, ensure_ascii=True, sort_keys=True).encode("ascii"))
        sys.stdout.buffer.flush()
    except BaseException:  # noqa: BLE001 - the parent sees an empty answer
        return 0
    return 0


if __name__ == "__main__":  # pragma: no cover - run as a subprocess
    sys.exit(main(sys.argv[1:]))
