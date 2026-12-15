"""The roadmap page: a read-only view of one JSON file that somebody else maintains (R1, MB630).

The file is data from outside this project. It is parsed defensively: only what has the expected type is kept,
every text is cut and stripped of control characters, every list is capped, and nothing of the file is ever
interpreted or executed. The page only displays it. The path never leaves this module (not in an answer, not in a
log line); a problem is reported as one of three fixed codes.
"""

from __future__ import annotations

import json
import os
import re
import stat
from datetime import date
from pathlib import Path

MAX_FILE_BYTES = 256 * 1024
MAX_LIST = 100
MAX_TEXT = 500
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f  ]+")


def _text(value: object, limit: int = MAX_TEXT) -> str:
    """A plain string (numbers count as text), control characters become a space, cut to `limit`."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return ""
    return _CONTROL.sub(" ", str(value)).strip()[:limit]


def _items(value: object) -> list[object]:
    """The first MAX_LIST entries of a list; a lone string counts as a list of one; anything else is empty."""
    if isinstance(value, str):
        return [value]
    return list(value[:MAX_LIST]) if isinstance(value, list) else []


_ISO_DATE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")


def _is_date(text: str) -> bool:
    """True for a real ISO calendar date (YYYY-MM-DD)."""
    if not _ISO_DATE.match(text):
        return False
    try:
        date.fromisoformat(text)
    except ValueError:
        return False
    return True


def _german(date_text: str) -> str:
    """A real ISO date (YYYY-MM-DD) as DD.MM.YYYY; any other text stays as it is."""
    return f"{date_text[8:]}.{date_text[5:7]}.{date_text[:4]}" if _is_date(date_text) else date_text


def _entries(value: object) -> list[dict[str, str]]:
    """Entries {text, until}: a string, or an object with text and an optional `bis` (a date as text)."""
    out = []
    for item in _items(value):
        if isinstance(item, dict):
            entry = {"text": _text(item.get("text")), "until": _german(_text(item.get("bis"), 80))}
        else:
            entry = {"text": _text(item), "until": ""}
        if entry["text"]:
            out.append(entry)
    return out


def _lines(value: object) -> list[str]:
    out = []
    for item in _items(value):
        text = _text(item.get("text") if isinstance(item, dict) else item)
        if text:
            out.append(text)
    return out


def _later(value: object) -> list[dict[str, str]]:
    out = []
    for item in _items(value):
        if isinstance(item, dict):
            entry = {"text": _text(item.get("text")), "reason": _text(item.get("grund")),
                     "trigger": _text(item.get("ausloeser")), "until": _german(_text(item.get("bis"), 80))}
        else:
            entry = {"text": _text(item), "reason": "", "trigger": "", "until": ""}
        if entry["text"]:
            out.append(entry)
    return out


def _mb_key(value: object) -> str:
    """'MB552', 'mb 552' and 552 all become 'MB552'; anything without a number becomes ''."""
    digits = re.sub(r"^MB\s*", "", _text(value, 40).upper())
    return f"MB{digits}" if digits else ""


def _deadlines(value: object) -> dict[str, tuple[str, bool]]:
    """MB key -> (text, is_condition). An ISO date is a deadline, any other text is a condition."""
    out: dict[str, tuple[str, bool]] = {}
    if not isinstance(value, dict):
        return out
    for key, raw in list(value.items())[:MAX_LIST * 5]:
        mb, text = _mb_key(key), _text(raw, 200)
        if mb and text:
            out[mb] = (_german(text), not _is_date(text))
    return out


def normalize(data: object) -> dict | None:
    """The page's structure from the parsed file, or None when the top level is not an object."""
    if not isinstance(data, dict):
        return None
    projects = []
    for item in _items(data.get("projekte")):
        if not isinstance(item, dict) or not _text(item.get("name"), 200):
            continue
        projects.append({"name": _text(item.get("name"), 200), "now": _entries(item.get("jetzt")),
                         "next": _entries(item.get("naechstes")), "later": _later(item.get("spaeter")),
                         "done": _lines(item.get("erledigt"))})
    deadlines = _deadlines(data.get("fristen_mb"))
    open_items = []
    for item in _items(data.get("offene_mb")):
        if not isinstance(item, dict) or not _text(item.get("titel")):
            continue
        nr = re.sub(r"^MB\s*", "", _text(item.get("nr"), 40), flags=re.IGNORECASE)
        until, condition = deadlines.get(_mb_key(nr), ("", False))
        open_items.append({"nr": nr, "project": _text(item.get("projekt"), 200),
                           "title": _text(item.get("titel")), "duration": _text(item.get("dauer"), 80),
                           "until": until, "condition": condition})
    return {"stand": _text(data.get("stand"), 80), "note": _text(data.get("hinweis")),
            "deadline_note": _text(data.get("hinweis_fristen")),
            "projects": projects, "open": open_items}


def load(path_text: str | None) -> dict:
    """The answer of GET /api/roadmap for the configured path (empty or None: not set up)."""
    if not (path_text or "").strip():
        return {"configured": False}
    missing = {"configured": True, "available": False, "reason": "missing"}
    unreadable = {"configured": True, "available": False, "reason": "unreadable"}
    invalid = {"configured": True, "available": False, "reason": "invalid"}
    try:
        fd = os.open(Path(path_text.strip()).expanduser(), os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        return missing
    except (OSError, ValueError):
        return unreadable
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):  # a folder, a device or a pipe is never read
            return unreadable
        if info.st_size > MAX_FILE_BYTES:
            return invalid
        with os.fdopen(fd, "rb", closefd=False) as handle:
            raw = handle.read(MAX_FILE_BYTES + 1)
    except OSError:
        return unreadable
    finally:
        os.close(fd)
    if len(raw) > MAX_FILE_BYTES:
        return invalid
    try:
        view = normalize(json.loads(raw.decode("utf-8")))
    except (ValueError, RecursionError):
        return invalid
    if view is None:
        return invalid
    return {"configured": True, "available": True, **view}
