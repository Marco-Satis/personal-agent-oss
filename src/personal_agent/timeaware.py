"""Time awareness: each model turn knows the time, the gap since the last message and what happened since.

The router puts one short line in front of every tier-2 and tier-3 turn (plugin commands keep
their own "(local time: ...)" suffix):

    [time: Fri 2026-11-13 19:20 · 1 h 7 min since the last message (18:13) · since then: 3 new mails (1 request), 1 approval resolved]

The gap is kept per channel (console, telegram; later per person) in state_dir/last_seen.json.
Events come from an append-only log, state_dir/events.jsonl, written by `record_event`. The log
holds kinds, short labels and counts only, never message content: it is read back into the
model's context, so nothing a sender wrote may end up there. The log is capped; a broken line
is skipped.
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections import Counter
from pathlib import Path
from typing import Callable

from .statefiles import file_lock, persist_or_warn, read_private_json

log = logging.getLogger(__name__)

EVENTS_FILE = "events.jsonl"
LAST_SEEN_FILE = "last_seen.json"
LAST_SEEN_VERSION = 1
MAX_LOG_BYTES = 256 * 1024
KEEP_LINES = 1000
GAP_MIN_S = 60  # below a minute the gap is not worth a mention

# kind -> (singular, plural) for the summary; unknown kinds are counted under their own name
KINDS = {
    "mail.new": ("new mail", "new mails"),
    "approval.resolved": ("approval resolved", "approvals resolved"),
    "approval.new": ("new approval", "new approvals"),
    "task.done": ("background task done", "background tasks done"),
    "task.failed": ("background task failed", "background tasks failed"),
    "brief.sent": ("brief sent", "briefs sent"),
}
_KIND_RE = re.compile(r"[a-z]{1,16}(\.[a-z]{1,16})?")
_LABEL_RE = re.compile(r"[a-z][a-z0-9_-]{0,23}")


def record_event(state_dir: Path | str, kind: str, label: str | None = None, *, now: float | None = None) -> None:
    """Append one event. `label` is a fixed category word (e.g. a mail category), never free text."""
    if not _KIND_RE.fullmatch(kind):
        raise ValueError("event kind must look like 'mail.new'")
    entry: dict = {"ts": round(time.time() if now is None else now, 3), "kind": kind}
    if label is not None:
        if not _LABEL_RE.fullmatch(label):
            raise ValueError("event label must be a short lowercase word")
        entry["label"] = label
    from .statefiles import append_capped_line

    directory = Path(state_dir)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    append_capped_line(directory / EVENTS_FILE, json.dumps(entry, separators=(",", ":")), MAX_LOG_BYTES, KEEP_LINES)


def read_events(state_dir: Path | str, since: float) -> list[dict]:
    """Events newer than `since`, oldest first. Broken or unexpected lines are skipped."""
    path = Path(state_dir) / EVENTS_FILE
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    out = []
    for line in raw.splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict) or not isinstance(entry.get("ts"), (int, float)):
            continue
        kind, label = entry.get("kind"), entry.get("label")
        if not isinstance(kind, str) or not _KIND_RE.fullmatch(kind):
            continue
        if label is not None and (not isinstance(label, str) or not _LABEL_RE.fullmatch(label)):
            label = None
        if entry["ts"] > since:
            out.append({"ts": float(entry["ts"]), "kind": kind, "label": label})
    return out


def format_gap(seconds: float) -> str:
    minutes = int(seconds // 60)
    days, rest = divmod(minutes, 24 * 60)
    hours, mins = divmod(rest, 60)
    parts = []
    if days:
        parts.append(f"{days} d")
    if hours:
        parts.append(f"{hours} h")
    if mins and not days:
        parts.append(f"{mins} min")
    return " ".join(parts) or "0 min"


def summarize(events: list[dict]) -> str:
    """'3 new mails (1 request), 1 approval resolved' — counts per kind in a stable order."""
    by_kind = Counter(e["kind"] for e in events)
    order = [k for k in KINDS if k in by_kind] + sorted(k for k in by_kind if k not in KINDS)
    parts = []
    for kind in order:
        n = by_kind[kind]
        one, many = KINDS.get(kind, (kind, kind))
        text = f"{n} {one if n == 1 else many}"
        labels = Counter(e["label"] for e in events if e["kind"] == kind and e["label"])
        if labels:
            text += " (" + ", ".join(f"{c} {lab}" for lab, c in sorted(labels.items(), key=lambda x: (-x[1], x[0]))) + ")"
        parts.append(text)
    return ", ".join(parts)


class TimeAwareness:
    """Builds the time note for one channel and remembers when that channel last spoke."""

    def __init__(self, state_dir: Path | str, channel: str = "console", clock: Callable[[], float] = time.time) -> None:
        self.state_dir = Path(state_dir)
        self.channel = channel if _LABEL_RE.fullmatch(channel) else "console"
        self.clock = clock
        self._noted_at: float | None = None  # the time of the last note(), until remember() has stored it

    def _last_seen(self) -> dict:
        data = read_private_json(self.state_dir, LAST_SEEN_FILE, 16 * 1024, LAST_SEEN_VERSION, set_aside=True) or {}
        seen = data.get("seen")
        return dict(seen) if isinstance(seen, dict) else {}

    def note(self, remember: bool = True) -> str:
        """The time note of this turn. With remember=False the caller stores the time itself, with remember()
        after the turn went through: a failed turn then does not swallow what happened since the last one."""
        now = self.clock()
        last = self._last_seen().get(self.channel)
        parts = [time.strftime("%a %Y-%m-%d %H:%M", time.localtime(now))]
        if isinstance(last, (int, float)) and 0 <= now - last:
            if now - last >= GAP_MIN_S:
                parts.append(f"{format_gap(now - last)} since the last message ({time.strftime('%H:%M', time.localtime(last))})")
            events = summarize(read_events(self.state_dir, last))
            parts.append(f"since then: {events}" if events else "nothing new since then")
        self._noted_at = now
        if remember:
            self.remember()
        return "[time: " + " · ".join(parts) + "]"

    def remember(self) -> None:
        """Store the time of the last note() as this channel's last message. Never raises for a file problem."""
        noted, self._noted_at = self._noted_at, None
        if noted is None:
            return
        what = "last-seen times are not kept; the next message reports no gap"
        try:
            self.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            with file_lock(self.state_dir / LAST_SEEN_FILE):  # the other channels write the same file
                seen = self._last_seen()
                seen[self.channel] = noted
                persist_or_warn(self.state_dir, LAST_SEEN_FILE, {"version": LAST_SEEN_VERSION, "seen": seen}, what=what)
        except OSError as exc:
            log.error("state not persisted: %s (%s)", what, type(exc).__name__)


__all__ = ["TimeAwareness", "format_gap", "read_events", "record_event", "summarize"]
