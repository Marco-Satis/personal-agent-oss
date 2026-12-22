"""Confidential notes: a short text that is read once, behind the approval PIN.

Flow:

1. A process on the same machine (a script, a Claude Code session) posts a note to the
   running `serve` over `POST /internal/notes`, with the note token from
   `<state dir>/note-token` (its own token, not PA_API_TOKEN). Loopback only and without
   forwarding headers, exactly like /internal/approvals.
2. `serve` keeps the note in memory only (never on disk, never in a log line) and answers
   with a one-time link `<public base>/note/<random id>`. The caller decides where the link
   goes; the text itself never leaves the server in a notice.
3. The person opens the link (tailnet or proxy, like /approve/). The page shows level, area
   and title, never the text. After the approval PIN (PA_APPROVAL_PIN) the text is shown
   once and deleted in the same step. Three wrong PINs delete the note, and every wrong PIN
   also counts toward the shared PIN lockout of the approval page (remote.PinLockout).

GET never changes state, so link previews and prefetchers cannot read or burn a note.
"""

from __future__ import annotations

import collections
import hmac
import html
import json
import logging
import os
import re
import secrets
import stat
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .remote import MAX_PIN_ATTEMPTS, PinLockout, _page

log = logging.getLogger(__name__)

NOTE_TOKEN_FILE = "note-token"
NOTE_ID_RE = re.compile(r"[A-Za-z0-9_-]{22}")    # secrets.token_urlsafe(16)
TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{32,128}")  # a hand-made token file must look like one too
MAX_TOKEN_FILE = 256
LEVELS = ("notfall", "sofort", "bald", "leise", "info")
MAX_TITLE = 120
MAX_AREA = 30
MAX_TEXT = 8000
MIN_TTL_MIN = 10
MAX_TTL_MIN = 1440
DEFAULT_TTL_MIN = 720
MAX_NOTES = 50              # unread notes at once; a further one is refused (429), none is pushed out
RATE_LIMIT = 30             # accepted notes ...
RATE_WINDOW_S = 60 * 60     # ... per rolling hour
# A valid note in the worst case: 8150 characters outside the BMP, each sent as a 12-byte
# "\\ud83d\\ude00" escape (json.dumps default), plus the keys. The generic 8 KiB cap would
# refuse an ordinary 8000-character text.
MAX_NOTE_BODY = 100 * 1024
REQUIRED = ("title", "level", "area", "text")
FIELDS = frozenset(REQUIRED + ("ttl_min",))

TEXTS = {
    "en": {
        "title": "Confidential note",
        "level": "Level",
        "area": "Area",
        "once": "The text is shown once and deleted on the server right after.",
        "pin": "Approval PIN",
        "show": "Show note",
        "bad_pin": "Wrong PIN. {left} attempt(s) left.",
        "locked": "Too many wrong PINs. The note was deleted.",
        "disabled": "PIN entry is locked after too many wrong PINs. Try again later.",
        "read": "The note is now deleted on the server. You can close this page.",
        "rejected": "Request rejected.",
    },
    "de": {
        "title": "Vertrauliche Meldung",
        "level": "Stufe",
        "area": "Bereich",
        "once": "Der Text wird einmal angezeigt und danach auf dem Server gelöscht.",
        "pin": "Freigabe-PIN",
        "show": "Meldung anzeigen",
        "bad_pin": "Falsche PIN. Noch {left} Versuch(e).",
        "locked": "Zu viele falsche PINs. Die Meldung wurde gelöscht.",
        "disabled": "Die PIN-Eingabe ist nach zu vielen falschen PINs gesperrt. Bitte später erneut versuchen.",
        "read": "Die Meldung ist jetzt auf dem Server gelöscht. Die Seite kann geschlossen werden.",
        "rejected": "Anfrage abgewiesen.",
    },
}

LEVEL_NAMES = {
    "en": {"notfall": "emergency", "sofort": "now", "bald": "soon", "leise": "quiet", "info": "info"},
    "de": {"notfall": "Notfall", "sofort": "Sofort", "bald": "Bald", "leise": "Leise", "info": "Info"},
}


def texts(language: str) -> dict[str, str]:
    return TEXTS.get(language, TEXTS["en"])


# --- the token file -------------------------------------------------------------


def _token_file_problem(info: os.stat_result) -> str | None:
    if stat.S_ISLNK(info.st_mode):
        return "is a symbolic link"
    if not stat.S_ISREG(info.st_mode):
        return "is not a regular file"
    if hasattr(os, "getuid") and info.st_uid != os.getuid():
        return "belongs to another user"
    if info.st_mode & 0o077:
        return "is open to group or others (chmod 600)"
    if info.st_size > MAX_TOKEN_FILE:
        return "is too large"
    return None


def _read_token(path: Path) -> str | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError as exc:
        log.warning("confidential notes off: %s cannot be opened (%s)", NOTE_TOKEN_FILE, type(exc).__name__)
        return None
    try:
        problem = _token_file_problem(os.fstat(fd))  # the file that was opened, not only the name
        raw = os.read(fd, MAX_TOKEN_FILE + 1) if problem is None else b""
    except OSError as exc:
        log.warning("confidential notes off: %s cannot be read (%s)", NOTE_TOKEN_FILE, type(exc).__name__)
        return None
    finally:
        os.close(fd)
    if problem is not None:
        log.warning("confidential notes off: %s %s", NOTE_TOKEN_FILE, problem)
        return None
    try:
        token = raw.decode("ascii").strip()
    except UnicodeDecodeError:
        token = ""
    if not TOKEN_RE.fullmatch(token):
        log.warning("confidential notes off: %s does not hold a valid token", NOTE_TOKEN_FILE)
        return None
    return token


def _create_token(directory: Path) -> str | None:
    token = secrets.token_urlsafe(32)
    tmp: str | None = None
    try:
        fd, tmp = tempfile.mkstemp(dir=directory, prefix="." + NOTE_TOKEN_FILE + "-", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="ascii") as f:
            os.fchmod(f.fileno(), 0o600)
            f.write(token)  # no newline: a plain read gives a valid header value
            f.flush()
            os.fsync(f.fileno())
        # link, not replace: a second serve starting at the same moment must not overwrite the token
        # the first one already holds; whoever loses the race reads the winner's file instead
        os.link(tmp, directory / NOTE_TOKEN_FILE)
    except FileExistsError:
        return ensure_note_token(directory)
    except OSError as exc:
        log.warning("confidential notes off: could not create %s (%s)", NOTE_TOKEN_FILE, type(exc).__name__)
        return None
    finally:
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass
    log.info("confidential notes: created %s (0600) in the state directory", NOTE_TOKEN_FILE)
    return token


def ensure_note_token(state_dir: Path) -> str | None:
    """The note token from <state_dir>/note-token; created (0600, atomic) when the file is missing.

    An existing file is only read, never replaced. A symbolic link, another owner, group or
    other permissions, or content that is not a token turn the endpoint off (None) with a
    warning. The token value is never logged.
    """
    directory = Path(state_dir)
    path = directory / NOTE_TOKEN_FILE
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return _create_token(directory)
    except OSError as exc:
        log.warning("confidential notes off: %s cannot be checked (%s)", NOTE_TOKEN_FILE, type(exc).__name__)
        return None
    problem = _token_file_problem(info)
    if problem is not None:
        log.warning("confidential notes off: %s %s", NOTE_TOKEN_FILE, problem)
        return None
    return _read_token(path)


# --- input ----------------------------------------------------------------------


def _text_field(value: object, limit: int) -> bool:
    if not isinstance(value, str) or not 1 <= len(value) <= limit:
        return False
    try:
        value.encode("utf-8")  # json.loads lets lone surrogates through; they could not be sent back
    except UnicodeEncodeError:
        return False
    return True


def parse_note(body: bytes) -> dict | None:
    """The fields of a POST /internal/notes body, or None when anything is off."""
    try:
        data = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, RecursionError):
        return None
    if not isinstance(data, dict) or not set(data) <= FIELDS or any(key not in data for key in REQUIRED):
        return None
    ttl_min = data.get("ttl_min", DEFAULT_TTL_MIN)
    if (
        not _text_field(data["title"], MAX_TITLE)
        or not isinstance(data["level"], str) or data["level"] not in LEVELS
        or not _text_field(data["area"], MAX_AREA)
        or not _text_field(data["text"], MAX_TEXT)
        or type(ttl_min) is not int or not MIN_TTL_MIN <= ttl_min <= MAX_TTL_MIN
    ):
        return None
    return {"title": data["title"], "level": data["level"], "area": data["area"], "text": data["text"],
            "ttl_min": ttl_min}


# --- the store in the server process --------------------------------------------


@dataclass
class Note:
    id: str = field(repr=False)     # a bearer capability, like an approval id
    title: str
    level: str
    area: str
    text: str = field(repr=False)
    expires_at: float
    csrf: str = field(repr=False)
    pin_attempts: int = 0


class NoteStore:
    """Confidential notes in memory only: at most MAX_NOTES, a further one is refused.

    Expired notes are removed on access. Log lines carry an id prefix, the level and the
    length, never the title, the area or the text.
    """

    def __init__(self, public_base: str | None, pin: str | None, lockout: PinLockout | None = None,
                 clock: Callable[[], float] = time.time) -> None:
        self.public_base = public_base.rstrip("/") if public_base else None
        self._pin = pin
        self.clock = clock
        self.lockout = lockout if lockout is not None else PinLockout(None, clock)
        self._lock = threading.Lock()
        self._notes: collections.OrderedDict[str, Note] = collections.OrderedDict()
        self._accepted: collections.deque[float] = collections.deque()

    def __repr__(self) -> str:
        return f"NoteStore({len(self._notes)} notes)"

    @property
    def ready(self) -> bool:
        """Notes need the public base (for the link) and the approval PIN (to read them)."""
        return bool(self.public_base and self._pin)

    def __len__(self) -> int:
        with self._lock:
            self._prune(self.clock())
            return len(self._notes)

    # --- under the lock ---

    def _prune(self, now: float) -> None:
        for note in [n for n in self._notes.values() if now >= n.expires_at]:
            del self._notes[note.id]
            log.info("note %s expired", note.id[:6])

    def _open(self, note_id: str, csrf: str, pin: str) -> tuple[str, Note | None, bool]:
        self._prune(self.clock())
        note = self._notes.get(note_id)
        if note is None:
            return "invalid", None, False
        if not hmac.compare_digest(csrf.encode("utf-8"), note.csrf.encode("utf-8")):
            return "bad_csrf", None, False
        if self.lockout.disabled():
            return "disabled", None, False  # no comparison at all while locked; the note waits
        expected = self._pin or ""
        if expected and hmac.compare_digest(pin.strip().encode("utf-8"), expected.encode("utf-8")):
            del self._notes[note.id]
            log.info("note %s read once and deleted", note.id[:6])
            return "ok", note, False
        note.pin_attempts += 1
        log.warning("note %s: wrong PIN", note.id[:6])
        if note.pin_attempts >= MAX_PIN_ATTEMPTS:
            del self._notes[note.id]
            log.warning("note %s deleted after %d wrong PINs", note.id[:6], note.pin_attempts)
            return "locked", None, True
        return "bad_pin", note, True

    # --- API ---

    def add(self, title: str, level: str, area: str, text: str, ttl_min: int = DEFAULT_TTL_MIN) -> Note | None:
        """Store a note; None (429) after RATE_LIMIT notes in an hour or while MAX_NOTES unread ones wait."""
        now = self.clock()
        with self._lock:
            self._prune(now)
            while self._accepted and now - self._accepted[0] >= RATE_WINDOW_S:
                self._accepted.popleft()
            if len(self._accepted) >= RATE_LIMIT:
                log.warning("note refused: %d notes in the last hour", RATE_LIMIT)
                return None
            if len(self._notes) >= MAX_NOTES:  # never push out an unread note: the new one is refused
                log.warning("note refused: %d unread notes are waiting", MAX_NOTES)
                return None
            self._accepted.append(now)
            note = Note(id=secrets.token_urlsafe(16), title=title, level=level, area=area, text=text,
                        expires_at=now + ttl_min * 60, csrf=secrets.token_urlsafe(24))
            self._notes[note.id] = note
        log.info("note %s stored: level %s, %d characters", note.id[:6], level, len(text))
        return note

    def link(self, note: Note) -> str:
        return f"{self.public_base}/note/{note.id}"

    def get(self, note_id: str) -> Note | None:
        """The note while it can still be read, else None. Never changes the note."""
        with self._lock:
            self._prune(self.clock())
            return self._notes.get(note_id)

    def open(self, note_id: str, csrf: str, pin: str) -> tuple[str, Note | None]:
        """ok | invalid | bad_csrf | bad_pin | locked | disabled, with the note for ok and bad_pin.

        ok hands the note out and deletes it in the same step. Every wrong PIN counts toward
        the shared lockout (outside the store lock: it writes a file); when that disables PIN
        entry, the answer is "disabled" and the note stays until it expires or the lock is cleared.
        """
        with self._lock:
            outcome, note, wrong = self._open(note_id, csrf, pin)
        if wrong:
            disabled = self.lockout.record_wrong(lockout=outcome == "locked")
            if disabled and outcome == "bad_pin":
                return "disabled", None
        return outcome, note

    def attempts_left(self, note: Note) -> int:
        return max(0, MAX_PIN_ATTEMPTS - note.pin_attempts)


# --- pages ----------------------------------------------------------------------


def _header(note: Note, language: str) -> list[str]:
    t = texts(language)
    level = LEVEL_NAMES.get(language, LEVEL_NAMES["en"]).get(note.level, note.level)
    return [
        f"<h1>{html.escape(t['title'])}</h1>",
        f"<p><strong>{html.escape(note.title)}</strong></p>",
        f"<p>{html.escape(t['level'])}: {html.escape(level)} &middot; "
        f"{html.escape(t['area'])}: {html.escape(note.area)}</p>",
    ]


def render_note_page(note: Note, language: str = "en", error: str | None = None) -> str:
    """Level, area, title and the PIN form; never the text. No JavaScript, every value escaped."""
    t = texts(language)
    parts = _header(note, language) + [f"<p>{html.escape(t['once'])}</p>"]
    if error:
        parts.append(f'<p class="err">{html.escape(error)}</p>')
    parts += [
        '<form method="post">',
        f'<input type="hidden" name="csrf" value="{html.escape(note.csrf, quote=True)}">',
        f'<p><label>{html.escape(t["pin"])}<br>'
        '<input name="pin" type="password" inputmode="numeric" autocomplete="off"></label></p>',
        f'<p><button type="submit">{html.escape(t["show"])}</button></p>',
        "</form>",
    ]
    return _page(t["title"], "".join(parts), language)


def render_note_text(note: Note, language: str = "en") -> str:
    """The text, shown once: escaped, line breaks kept."""
    t = texts(language)
    lines = note.text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    body = "<br>".join(html.escape(line) for line in lines)
    parts = _header(note, language) + [f"<p>{body}</p>", f"<p>{html.escape(t['read'])}</p>"]
    return _page(t["title"], "".join(parts), language)


def render_note_message(key: str, language: str = "en", **values: object) -> str:
    t = texts(language)
    return _page(t["title"], f"<p>{html.escape(t[key].format(**values))}</p>", language)
