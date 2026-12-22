"""Feedback from the people of an instance to its operator (F1): a note from the app, kept as data.

`POST /api/feedback` stores one line in state/feedback.jsonl (0600, newest 500 lines): time, id, who (login id and
role), a category and the text. The text is free writing of a person and therefore only ever data: it is
cleaned of control and invisible characters when it arrives, it is never sent to a model or a third party, it is
never part of a notice, an audit line or a log line, and `personal-agent feedback list` prints it as inert text
for the operator. The operator is told only "new feedback (category)".
"""

from __future__ import annotations

import json
import re
import secrets
import time
import unicodedata
from pathlib import Path

from .statefiles import append_capped_line

FEEDBACK_FILE = "feedback.jsonl"
CATEGORIES = ("fehler", "wunsch", "lob")
MAX_TEXT = 2000
KEEP_LINES = 500
MAX_READ = 8 * 1024 * 1024  # 500 lines of 2000 characters (up to 4 bytes each) stay far below this
MAX_TS = 1e11  # far beyond any real time, still a year that localtime() and strftime() can handle
_USER_RE = re.compile(r"[a-z0-9_-]{1,32}")
_ROLES = ("owner", "office", "employee", "device")
_ID_RE = re.compile(r"[0-9a-f]{8}")
_NEWLINES = re.compile(r"\r\n|\r| | |\x0b|\x0c|\x85")


class FeedbackError(ValueError):
    """The request is not a valid note; the message is a fixed word, never part of the text."""


def clean_feedback_text(value: object) -> str:
    """The text without control, invisible and private-use characters (line breaks and tabs stay as one kind).

    Raises FeedbackError when it is not a string, empty after cleaning, or longer than MAX_TEXT characters.
    """
    if not isinstance(value, str) or len(value) > MAX_TEXT * 2:
        raise FeedbackError("text")
    out = []
    for ch in _NEWLINES.sub("\n", value):
        if ch in "\n\t":
            out.append(ch)
        elif unicodedata.category(ch) in ("Cc", "Cf", "Co", "Cs", "Cn", "Zl", "Zp"):
            continue
        else:
            out.append(ch)
    text = "\n".join(line.rstrip() for line in "".join(out).split("\n")).strip()
    text = re.sub(r"\n{3,}", "\n\n", text)  # no walls of empty lines
    if not text or len(text) > MAX_TEXT:
        raise FeedbackError("text")
    return text


def add_feedback(state_dir: Path | str, *, user: str, role: str, category: object, text: object,
                 now: float | None = None) -> str:
    """Store one note and return its id. Raises FeedbackError for anything invalid (nothing is written then)."""
    if category not in CATEGORIES:
        raise FeedbackError("category")
    clean = clean_feedback_text(text)
    entry = {
        "ts": round(time.time() if now is None else now),
        "id": secrets.token_hex(4),
        "user": user if isinstance(user, str) and _USER_RE.fullmatch(user) else "?",
        "role": role if role in _ROLES else "?",
        "category": category,
        "text": clean,
    }
    directory = Path(state_dir)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    # max_bytes=1: the trim runs after every line, so the file always holds exactly the newest KEEP_LINES
    append_capped_line(directory / FEEDBACK_FILE, json.dumps(entry, ensure_ascii=False, separators=(",", ":")), 1,
                       KEEP_LINES)
    return entry["id"]


def read_feedback(state_dir: Path | str, last: int = KEEP_LINES) -> list[dict]:
    """The newest `last` notes, oldest first; broken lines are skipped and every field is checked again."""
    try:
        with open(Path(state_dir) / FEEDBACK_FILE, "rb") as handle:
            raw = handle.read(MAX_READ)
    except OSError:
        return []
    out = []
    for line in raw.decode("utf-8", errors="replace").splitlines():
        try:
            item = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(item, dict) or isinstance(item.get("ts"), bool) or not isinstance(item.get("ts"), (int, float)):
            continue
        if not 0 <= item["ts"] < MAX_TS:  # also NaN and Infinity: one such line must not hide all the others
            continue
        category, ident, user, role = item.get("category"), item.get("id"), item.get("user"), item.get("role")
        try:
            text = clean_feedback_text(item.get("text"))
        except FeedbackError:
            continue
        if category not in CATEGORIES:
            continue
        out.append({"ts": int(item["ts"]), "id": ident if isinstance(ident, str) and _ID_RE.fullmatch(ident) else "?",
                    "user": user if isinstance(user, str) and _USER_RE.fullmatch(user) else "?",
                    "role": role if role in _ROLES else "?", "category": category, "text": text})
    return out[-max(1, last):]


def format_feedback(item: dict) -> str:
    """One note for the operator's terminal: a header line and the text, indented.

    The text holds no control characters (they are removed on arrival and again on reading), so no terminal escape
    sequence can come out of it; markup and commands in it are only printed.
    """
    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(item["ts"]))
    head = f"{when}  {item['category']}  {item['user']} ({item['role']})  #{item['id']}"
    return head + "\n" + "\n".join("    " + line.replace("\t", "    ") for line in item["text"].split("\n"))


__all__ = ["CATEGORIES", "FEEDBACK_FILE", "FeedbackError", "MAX_TEXT", "add_feedback", "clean_feedback_text",
           "format_feedback", "read_feedback"]
