"""Decides whether an event is worth a phone call.

A phone call is the loudest channel there is, so the default answer is "no".
Only `critical` events can call, and even those are limited by de-duplication,
a minimum interval between calls, a daily cap and optional quiet hours.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .status import clean_text

log = logging.getLogger(__name__)

SEVERITIES = ("info", "warning", "critical")
ACK_WINDOW_S = 24 * 3600  # an acknowledged key does not call for this long
RETRY_FAILED_S = 600  # a key whose call the provider refused may try again after 10 min (T-24)


@dataclass(frozen=True)
class Event:
    key: str
    severity: str
    summary: str
    source: str = "unknown"

    @classmethod
    def from_dict(cls, data: dict) -> "Event":
        if not isinstance(data, dict):
            raise ValueError("event must be a JSON object")
        severity = data.get("severity", "info")
        if severity not in SEVERITIES:
            raise ValueError(f"severity must be one of {', '.join(SEVERITIES)}")
        key = clean_text(data.get("key") or "", 80)
        if not key:
            raise ValueError("key is required")
        return cls(
            key=key,
            severity=severity,
            summary=clean_text(data.get("summary")) or key,
            source=clean_text(data.get("source"), 40) or "unknown",
        )


@dataclass(frozen=True)
class Decision:
    call: bool
    reason: str


def in_quiet_hours(hour: int, quiet: tuple[int, int] | None) -> bool:
    if quiet is None:
        return False
    start, end = quiet
    if start == end:
        return False
    if start < end:
        return start <= hour < end
    return hour >= start or hour < end


class EscalationPolicy:
    """Rate-limits calls. State is persisted so a restart does not reset limits."""

    def __init__(
        self,
        state_file: Path,
        max_calls_per_day: int,
        min_interval_min: int,
        quiet_hours: tuple[int, int] | None,
    ) -> None:
        self.state_file = state_file
        self.max_calls_per_day = max_calls_per_day
        self.min_interval_s = min_interval_min * 60
        self.quiet_hours = quiet_hours
        self._lock = threading.Lock()
        self._state = self._load()

    def _load(self) -> dict:
        """The saved limits; broken entries are dropped one by one, an unreadable file starts fresh (logged)."""
        try:
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"calls": [], "acknowledged": {}}
        except (OSError, ValueError) as exc:
            log.warning("escalation state unreadable (%s): call limits start fresh", type(exc).__name__)
            return {"calls": [], "acknowledged": {}}
        if not isinstance(data, dict):
            log.warning("escalation state has an unexpected shape: call limits start fresh")
            return {"calls": [], "acknowledged": {}}
        calls = data.get("calls") if isinstance(data.get("calls"), list) else []
        acknowledged = data.get("acknowledged") if isinstance(data.get("acknowledged"), dict) else {}
        return {
            "calls": [c for c in calls if isinstance(c, dict) and isinstance(c.get("key"), str)
                      and isinstance(c.get("at"), (int, float)) and not isinstance(c.get("at"), bool)],
            "acknowledged": {k: v for k, v in acknowledged.items()
                             if isinstance(k, str) and isinstance(v, (int, float)) and not isinstance(v, bool)},
        }

    def _save(self, now: float) -> bool:
        """Atomic, 0600, fsync (statefiles). False when it could not be written. Expired acknowledgements go."""
        from .statefiles import write_private_json

        acknowledged = self._state["acknowledged"]
        self._state["acknowledged"] = {k: at for k, at in acknowledged.items() if now - at < ACK_WINDOW_S}
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            return False
        return write_private_json(self.state_file.parent, self.state_file.name, self._state)

    def decide(self, event: Event, now: float | None = None) -> Decision:
        now = now or time.time()
        with self._lock:
            calls = [c for c in self._state["calls"] if now - c["at"] < 24 * 3600]
            self._state["calls"] = calls

            if event.severity != "critical":
                return Decision(False, f"severity {event.severity} never calls")
            ack_at = self._state["acknowledged"].get(event.key)
            if ack_at is not None and now - ack_at < ACK_WINDOW_S:
                return Decision(False, "acknowledged within the last 24 h")
            if any(c["key"] == event.key
                   and now - c["at"] < (RETRY_FAILED_S if c.get("failed") else max(self.min_interval_s, 3600))
                   for c in calls):
                return Decision(False, "same key called recently")
            placed = [c for c in calls if not c.get("failed")]  # a call that never went out costs nothing (T-24)
            if placed and now - placed[-1]["at"] < self.min_interval_s:
                return Decision(False, "minimum interval between calls not reached")
            if len(placed) >= self.max_calls_per_day:
                return Decision(False, "daily call limit reached")
            if in_quiet_hours(datetime.fromtimestamp(now).hour, self.quiet_hours):
                return Decision(False, "quiet hours")

            calls.append({"key": event.key, "at": now})
            if not self._save(now):
                # Without a saved count the daily limit could not hold after a restart: no call
                # (cost), but the caller still sends the alert notice (audit F02, 01.12.2026).
                calls.pop()
                return Decision(False, "call limits could not be saved")
            return Decision(True, "critical event within limits")

    def call_failed(self, key: str) -> None:
        """The provider refused the call: it leaves the daily limit, and the key may retry after
        RETRY_FAILED_S instead of an hour (Tiefen-Audit T-24)."""
        with self._lock:
            for entry in reversed(self._state["calls"]):
                if entry["key"] == key and not entry.get("failed"):
                    entry["failed"] = True
                    if not self._save(time.time()):
                        log.warning("failed call kept in memory only: the state could not be saved")
                    return

    def acknowledge(self, key: str, now: float | None = None) -> None:
        now = now or time.time()
        with self._lock:
            self._state["acknowledged"][key] = now
            if not self._save(now):
                log.warning("acknowledgement kept in memory only: the state could not be saved")
