"""Delivery counters for the notifier and the web push sender (ML-C).

Every notice ends in one of a few outcomes: sent, held back as a repeat (same key within the hour),
dropped by the rate budget, failed on every channel, or never routed because no channel exists for its
kind. Without a count the operator only learns about the last two when a notice he waited for does not
arrive. This module keeps one small file in the state folder with those numbers, per local day and kind.

Only numbers are stored: no text, no channel names, no addresses, no keys. A count can never raise
into the sender, because losing a counter must not lose a notice.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from pathlib import Path

from .statefiles import file_lock, persist_or_warn, read_private_json

log = logging.getLogger(__name__)

STATS_FILE = "notify_stats.json"
STATS_VERSION = 1
STATS_CAP = 64 * 1024
KEEP_DAYS = 14
MAX_KINDS_PER_DAY = 16
MAX_COUNT = 10**9

# What can happen to a notice. `limited` and `queued` are the web push sender's verdicts.
WHATS = ("sent", "deduped", "dropped_rate", "failed", "no_route", "limited", "queued")

# Kinds whose loss the operator should hear about (watcher hint, see watch.notice_hint).
LOSS_KINDS = ("alert", "security", "mail")
ROUTE_KINDS = ("alert", "security")

_KIND_RE = re.compile(r"[a-z][a-z_]{0,23}")
_DAY_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _day(epoch: float) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(epoch))


class NotifyStats:
    """Read-modify-write counter file; safe across threads and across processes (flock)."""

    def __init__(self, state_dir: Path | str, clock=time.time):
        self.state_dir = Path(state_dir)
        self.clock = clock
        self._lock = threading.Lock()

    def count(self, kind: str, what: str, n: int = 1) -> None:
        """Add `n` to today's counter. Unknown kinds or outcomes are ignored; never raises."""
        try:
            if what not in WHATS or not isinstance(kind, str) or not _KIND_RE.fullmatch(kind):
                return
            if not isinstance(n, int) or isinstance(n, bool) or n < 1:
                return
            with self._lock:
                self._bump(kind, what, n)
        except Exception as exc:  # a counter must never break a send
            log.warning("notify stats not updated: %s", type(exc).__name__)

    def _bump(self, kind: str, what: str, n: int) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = self.state_dir / STATS_FILE
        now = self.clock()
        today = _day(now)
        cutoff = _day(now - KEEP_DAYS * 86400)
        with file_lock(path):
            days = self._load()
            for day in [d for d in days if d < cutoff]:
                del days[day]
            kinds = days.setdefault(today, {})
            if kind not in kinds and len(kinds) >= MAX_KINDS_PER_DAY:
                return
            row = kinds.setdefault(kind, {})
            row[what] = min(MAX_COUNT, row.get(what, 0) + n)
            persist_or_warn(self.state_dir, STATS_FILE, {"version": STATS_VERSION, "days": days},
                            what="delivery counters are not kept", prefix=".notify-stats-")

    def _load(self) -> dict[str, dict[str, dict[str, int]]]:
        raw = read_private_json(self.state_dir, STATS_FILE, STATS_CAP, STATS_VERSION, set_aside=True)
        return _clean(raw.get("days") if raw else None)

    def read(self) -> dict[str, dict[str, dict[str, int]]]:
        """{day: {kind: {outcome: count}}}, only valid entries; {} when nothing is there."""
        try:
            return self._load()
        except Exception as exc:
            log.warning("notify stats not readable: %s", type(exc).__name__)
            return {}

    def today(self) -> dict[str, dict[str, int]]:
        return self.read().get(_day(self.clock()), {})


def _clean(days) -> dict[str, dict[str, dict[str, int]]]:
    """Keep only well-formed days, kinds, outcomes and counts of a stored (or tampered) file."""
    out: dict[str, dict[str, dict[str, int]]] = {}
    if not isinstance(days, dict):
        return out
    for day, kinds in days.items():
        if not isinstance(day, str) or not _DAY_RE.fullmatch(day) or not isinstance(kinds, dict):
            continue
        for kind, row in kinds.items():
            if not isinstance(kind, str) or not _KIND_RE.fullmatch(kind) or not isinstance(row, dict):
                continue
            if len(out.setdefault(day, {})) >= MAX_KINDS_PER_DAY and kind not in out[day]:
                continue
            for what, value in row.items():
                if what in WHATS and isinstance(value, int) and not isinstance(value, bool) and value > 0:
                    out[day].setdefault(kind, {})[what] = min(MAX_COUNT, value)
        if not out.get(day):
            out.pop(day, None)
    return out


def loss_counts(today: dict[str, dict[str, int]]) -> tuple[dict[str, int], dict[str, int]]:
    """(lost, unrouted): notices of the important kinds that did not leave, and kinds without any channel."""
    lost: dict[str, int] = {}
    for kind in LOSS_KINDS:
        row = today.get(kind, {})
        total = row.get("dropped_rate", 0) + row.get("failed", 0)
        if total:
            lost[kind] = total
    unrouted = {k: today[k]["no_route"] for k in ROUTE_KINDS if today.get(k, {}).get("no_route")}
    return lost, unrouted


def recent_days(days: dict[str, dict[str, dict[str, int]]], last: int) -> dict[str, dict[str, dict[str, int]]]:
    """The newest `last` days of a `read()` result (oldest first)."""
    return {day: days[day] for day in sorted(days)[-max(1, last):]}


def format_lines(days: dict[str, dict[str, dict[str, int]]]) -> list[str]:
    """One text line per day and kind, e.g. `2026-12-18 alert: sent 3, failed 1`."""
    return [f"{day} {kind}: " + ", ".join(f"{what} {row[what]}" for what in WHATS if what in row)
            for day in sorted(days) for kind, row in sorted(days[day].items())]


__all__ = ["KEEP_DAYS", "LOSS_KINDS", "NotifyStats", "ROUTE_KINDS", "STATS_FILE", "WHATS", "format_lines",
           "loss_counts", "recent_days"]
