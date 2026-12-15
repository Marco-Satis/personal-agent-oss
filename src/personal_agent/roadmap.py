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
                     "trigger": _text(item.get("ausloeser"))}
        else:
            entry = {"text": _text(item), "reason": "", "trigger": ""}
        if entry["text"]:
            out.append(entry)
    return out


def normalize(data: object) -> dict | None:
    """The page's structure from the parsed file, or None when the top level is not an object."""
    if not isinstance(data, dict):
        return None
    projects = []
    for item in _items(data.get("projekte")):
        if not isinstance(item, dict) or not _text(item.get("name"), 200):
            continue
        projects.append({"name": _text(item.get("name"), 200), "now": _lines(item.get("jetzt")),
                         "next": _lines(item.get("naechstes")), "later": _later(item.get("spaeter")),
                         "done": _lines(item.get("erledigt"))})
    open_items = []
    for item in _items(data.get("offene_mb")):
        if not isinstance(item, dict) or not _text(item.get("titel")):
            continue
        open_items.append({"nr": _text(item.get("nr"), 40), "project": _text(item.get("projekt"), 200),
                           "title": _text(item.get("titel")), "duration": _text(item.get("dauer"), 80)})
    return {"stand": _text(data.get("stand"), 80), "note": _text(data.get("hinweis")),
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
