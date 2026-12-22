"""Audit log: who decided which approval, when (state_dir/audit.jsonl).

One JSON line per decided approval of level 2 (write) or 3 (danger), and per approval that
failed before a level was known. Reads (level 1) are allowed by rule and not logged, or the
log would hold every file the assistant looked at. The one exception is a plugin skill: each
allowed run is logged with the skill's name (taken from the checked plugin, never from the
request), because a skill can steer a whole turn.

A line holds the time, the scope (`main`, a helper task, `mail` or `web`), the channel, the tool
name, the level, allow/deny and the reason, which is one of our own fixed texts. The channel is
where the asking session runs (`chat`, `telegram`), not where the person answered: a chat approval
decided on the one-time page still says `chat`. Two kinds of lines name the deciding side instead:
`web` (decided in the app) and a mail send, which names the route of its one-time page (`ntfy`,
`discord`). A line never holds the tool input (paths, mail text, notes) or anything a sender wrote.
The log is append-only for the agent, 0600, capped at MAX_BYTES (the oldest lines go first);
`personal-agent audit` shows the newest lines.

With roles (M4) a line can name the person who answered (`person`, a login id, never a name
from outside). One owner can appear under two ids: `me` for changes made in the terminal or a
chat, which know no accounts, and the account name for changes made in the app.
Changes to shared state (for example the focus lists) get their own lines
(`action: "change"`): who changed it (`person`), whether the person or the assistant acting
for the person did it (`actor`), the area, the operation and a target such as `item:12`.
Item texts, list contents and settings values are never written, only ids and fixed words.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

AUDIT_FILE = "audit.jsonl"
MAX_BYTES = 1024 * 1024
KEEP_LINES = 5000
_NAME_RE = re.compile(r"[A-Za-z0-9_:.\-]{1,80}")
_TEXT_RE = re.compile(r"[^\x20-\x7e]")


def _name(value: object, fallback: str = "?") -> str:
    return value if isinstance(value, str) and _NAME_RE.fullmatch(value) else fallback


def _text(value: object, limit: int = 120) -> str:
    return _TEXT_RE.sub("?", str(value))[:limit] if value is not None else ""


ACTORS = ("person", "assistant", "system")      # "system": a run nobody asked for in that moment (trash cleanup)
_TARGET_RE = re.compile(r"(?:[a-z_]{1,20}:)?[A-Za-z0-9_.\-]{1,40}")


def record_approval(state_dir: Path | str, *, scope: str, channel: str, tool: str, level: int | None,
                    allow: bool, reason: str, now: float | None = None, person: str | None = None) -> None:
    entry = {
        "ts": round(time.time() if now is None else now, 3),
        "action": "approval",
        "scope": _name(scope),
        "channel": _name(channel),
        "tool": _name(tool),
        "level": int(level) if isinstance(level, int) and 1 <= int(level) <= 3 else None,
        "decision": "allow" if allow else "deny",
        "reason": _text(reason),
    }
    if person is not None:
        entry["person"] = _name(person)
    _append(state_dir, entry)


def record_change(state_dir: Path | str, *, person: str, actor: str, area: str, op: str,
                  target: str | None = None, now: float | None = None, count: int | None = None) -> None:
    """One line per change to shared state: ids and fixed words only, never the changed text.

    `count` is the number of objects a bulk change touched (permanent delete, trash cleanup).
    """
    entry = {
        "ts": round(time.time() if now is None else now, 3),
        "action": "change",
        "person": _name(person),
        "actor": actor if actor in ACTORS else "?",
        "area": _name(area),
        "op": _name(op),
    }
    if target is not None:
        entry["target"] = target if isinstance(target, str) and _TARGET_RE.fullmatch(target) else "?"
    if isinstance(count, int) and not isinstance(count, bool) and count >= 0:
        entry["count"] = count
    _append(state_dir, entry)


def _append(state_dir: Path | str, entry: dict) -> None:
    from .statefiles import append_capped_line

    directory = Path(state_dir)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    # serve and a chat process both write here: append and trim under one lock (audit F04, 01.12.2026)
    append_capped_line(directory / AUDIT_FILE, json.dumps(entry, separators=(",", ":")), MAX_BYTES, KEEP_LINES)


def read_audit(state_dir: Path | str, last: int = 20) -> list[dict]:
    """The newest `last` entries, oldest first; broken lines are skipped."""
    try:
        raw = (Path(state_dir) / AUDIT_FILE).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    out = []
    for line in raw.splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict) and isinstance(entry.get("ts"), (int, float)):
            out.append(entry)
    return out[-max(1, last):]


def format_entry(entry: dict) -> str:
    when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(entry["ts"]))
    who = f"  by {_name(entry.get('person'))}" if "person" in entry else ""
    if entry.get("action") == "change":
        target = f" {_name(entry.get('target'))}" if "target" in entry else ""
        return (f"{when}  change  {_name(entry.get('area'))}.{_name(entry.get('op'))}{target}"
                f"  [{_name(entry.get('actor'))}]{who}")
    level = entry.get("level")
    return (f"{when}  {_name(entry.get('decision'))}  level {level if level else '-'}  {_name(entry.get('tool'))}"
            f"  [{_name(entry.get('scope'))} via {_name(entry.get('channel'))}]  {_text(entry.get('reason'))}{who}")


__all__ = ["ACTORS", "AUDIT_FILE", "format_entry", "read_audit", "record_approval", "record_change"]
