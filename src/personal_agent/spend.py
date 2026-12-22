"""Spend guard: bound the cost of an installation that pays per token (access mode "api").

In access mode "subscription" the QuotaGuard watches the plan's usage windows. With an
API key there are no such windows: every token is billed. This guard takes their place
and offers the same interface (check, observe, block_paid, reset, describe) plus
record_cost, which guarded_send calls after every turn.

Claude Code reports `total_cost_usd` in each `result` event. It is cumulative for the
conversation: it grows from turn to turn (spike 2026-10-27: 0.215, then 0.233) and goes on
after a clean stop and `--resume` (measured with CLI 2.1.354). So the guard books the
difference to the last value it saw for the same session id. It counts from zero for a new
session id, for a value smaller than the last one, and after a turn whose process died: that
process may not have saved its total, and booking too much is the safe side. A process killed
between two turns is not noticed unless the next total is smaller. The ledger holds the
cost per calendar day and month (local time) in state_dir/spend.json, written
atomically under an flock, because chat, serve, briefs and helpers share it.

A turn is refused before any model is called once the day or month cap is reached. The
cap can be overrun by the turns that run at the same time: the cost is only known when a
turn ends, and the check before a turn does not reserve anything (review C1-03). A turn
that ends without a cost figure (deadline, crash, stop by a tripwire; bridge.py limits a turn
in api mode to 15 minutes and 40 steps) is booked with a flat amount, record_aborted
(Tiefen-Audit T-07, T-08). A ledger
that exists but cannot be read, holds an invalid amount, or a booking that cannot be saved, also refuses paid turns:
counting from zero would lift the caps (Tiefen-Audit T-07).
Workspace spend limits in the Claude Console stay the hard outer bound.
"""

from __future__ import annotations

import contextlib
import fcntl
import logging
import math
import os
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Callable

from .quota import QuotaCheck, QuotaGuard, note_login
from .statefiles import read_private_json, write_private_json

if TYPE_CHECKING:
    from .config import Config

log = logging.getLogger(__name__)

LEDGER_FILE = "spend.json"
LOCK_FILE = "spend.lock"
LEDGER_VERSION = 1
LEDGER_CAP = 4096
WARN_PERCENTS = (50, 80, 100)
SESSION_ATTR = "_pa_cost_seen"  # (session id, last cumulative cost) seen on a session object
UNREADABLE = ("the spend ledger (spend.json) cannot be read; paid turns stay off until it is fixed "
              "or moved away (moving it away starts the count at 0)")
UNSAVED = "a cost could not be saved to the spend ledger (spend.json); paid turns stay off until restart"
UNLOCKABLE = "the lock of the spend ledger (spend.lock) cannot be opened, so no cost could be booked; paid turns stay off until it can"
# Booked for a turn that was aborted without a cost report (deadline, crash, tripwire). A guess: the real cost
# is unknown. Sonnet-class turns of up to 40 steps stay mostly below it, so it neither hides nor exaggerates much.
ABORTED_TURN_USD = 0.50


def _amount(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        value = float(value)
    except OverflowError:  # a whole number beyond the range of a float
        return None
    return value if math.isfinite(value) and value >= 0 else None


class SpendGuard:
    def __init__(
        self,
        cap_day_usd: float,
        cap_month_usd: float,
        state_dir: Path,
        clock: Callable[[], float] = time.time,
        on_threshold: Callable[[int, dict], bool | None] | None = None,
        aborted_usd: float = ABORTED_TURN_USD,
    ) -> None:
        """on_threshold(percent, ledger) reports a month threshold. It returns False (or raises) when the notice
        reached nobody: the threshold then counts as not reported and fires again with the next booking
        (review ML-02, 17.12.2026). None or True means delivered."""
        self.cap_day = cap_day_usd
        self.cap_month = cap_month_usd
        self.aborted_usd = aborted_usd
        self.state_dir = Path(state_dir)
        self.clock = clock
        self.on_threshold = on_threshold
        self._lock = threading.Lock()
        self._paid_reason: str | None = None

    # --- ledger ---------------------------------------------------------------------------

    def _periods(self) -> tuple[str, str]:
        now = time.localtime(self.clock())
        return time.strftime("%Y-%m-%d", now), time.strftime("%Y-%m", now)

    def _load(self) -> dict | None:
        """The ledger of this day and month; None when spend.json exists but cannot be read or holds an
        invalid amount for the current day or month (counting it as zero would lift the caps)."""
        day, month = self._periods()
        data = read_private_json(self.state_dir, LEDGER_FILE, LEDGER_CAP, LEDGER_VERSION)
        if data is None:
            if os.path.lexists(self.state_dir / LEDGER_FILE):
                return None
            data = {}
        ledger = {"version": LEDGER_VERSION, "day": day, "day_usd": 0.0, "month": month, "month_usd": 0.0, "warned": []}
        if data.get("month") == month:
            month_usd = _amount(data.get("month_usd"))
            if month_usd is None:
                return None
            ledger["month_usd"] = month_usd
            warned = data.get("warned")
            if isinstance(warned, list):
                ledger["warned"] = [p for p in warned if p in WARN_PERCENTS]
            if data.get("day") == day:
                day_usd = _amount(data.get("day_usd"))
                if day_usd is None:
                    return None
                ledger["day_usd"] = day_usd
        return ledger

    def record_cost(self, session: object, total_usd: object) -> bool:
        """Book the part of a session's cumulative cost that is new since the last turn.
        False when total_usd is not a usable figure (nothing is booked; the caller may book a flat amount)."""
        total = _amount(total_usd)
        if total is None:
            return False
        session_id = getattr(session, "session_id", None)
        seen_id, seen = getattr(session, SESSION_ATTR, None) or (session_id, 0.0)
        delta = total if session_id != seen_id or total < seen else total - seen
        self._remember(session, (session_id, total))
        self._book(delta)
        return True

    @staticmethod
    def _remember(session: object, seen: tuple[object, float] | None) -> None:
        try:
            setattr(session, SESSION_ATTR, seen)
        except AttributeError:
            pass

    def record_aborted(self, session: object, reason: str) -> None:
        """Book a flat amount for a turn that ended without a cost report: a deadline, a crash, a stop by a
        tripwire or an error result without a figure. The process may have used tokens, and counting nothing
        would leave them outside the caps (audit T-07). `reason` is a fixed word, never text of the model."""
        log.warning("spend: a turn ended without a cost report (%s); booking a flat $%.2f", reason, self.aborted_usd)
        if not getattr(session, "running", False):  # the process died: its total may start again (see the module text)
            self._remember(session, None)
        self._book(self.aborted_usd)

    def note_turn(self, result: object) -> None:
        """Called by guarded_send after every finished turn: lets the watcher see a refused login (O-02)."""
        note_login(self.state_dir, result, self.clock())

    def _book(self, delta: float) -> None:
        """Add an amount to the day and month of the ledger (under the flock) and fire the notices."""
        if delta <= 0:
            return
        warnings: list[tuple[int, dict]] = []
        try:
            with self._lock, self._ledger_lock():
                ledger = self._load()
                if ledger is None:  # never overwrite a ledger we could not read; check() refuses until fixed
                    log.error("spend: %s; $%.4f of this turn is not booked", UNREADABLE, delta)
                    return
                ledger["day_usd"] += delta
                ledger["month_usd"] += delta
                for percent in WARN_PERCENTS:
                    if percent not in ledger["warned"] and ledger["month_usd"] >= self.cap_month * percent / 100:
                        ledger["warned"].append(percent)
                        warnings.append((percent, dict(ledger)))
                if not write_private_json(self.state_dir, LEDGER_FILE, ledger):
                    log.error("spend: %s", UNSAVED)
                    self._paid_reason = UNSAVED
        except OSError as exc:  # no folder or no lock: the paid answer still goes out, further paid turns do not start
            log.error("spend: %s (%s); $%.4f of this turn is not booked", UNSAVED, type(exc).__name__, delta)
            self._paid_reason = UNSAVED
            return
        if self.on_threshold is None:
            return
        undelivered: list[int] = []
        for percent, snapshot in warnings:
            try:
                delivered = self.on_threshold(percent, snapshot)
            except Exception:  # a failing notice must never break the turn
                log.warning("spend notice failed")
                delivered = False
            if delivered is False:
                undelivered.append(percent)
        if undelivered:
            self._unwarn(undelivered)

    def _open_lock(self) -> int:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        return os.open(self.state_dir / LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o600)

    @contextlib.contextmanager
    def _ledger_lock(self):
        """The flock every writer of the ledger holds. OSError when the folder or the lock file is unusable."""
        fd = self._open_lock()
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)  # also releases the flock

    def _unwarn(self, percents: list[int]) -> None:
        """Take thresholds whose notice reached nobody out of the ledger again, so the next booking repeats them.
        Reloads under the flock: bookings of other processes since the first write stay."""
        month = self._periods()[1]
        try:
            with self._lock, self._ledger_lock():
                ledger = self._load()
                if ledger is None or ledger["month"] != month:
                    return
                kept = [p for p in ledger["warned"] if p not in percents]
                if kept == ledger["warned"]:
                    return
                ledger["warned"] = kept
                saved = write_private_json(self.state_dir, LEDGER_FILE, ledger)
        except OSError:
            saved = False
        if not saved:
            log.warning("spend: could not reopen the threshold notice; it stays marked as sent")

    # --- QuotaGuard interface -------------------------------------------------------------

    def check(self, stop_at: float | None = None, require_fresh_s: float | None = None) -> QuotaCheck:
        """stop_at and require_fresh_s exist for the QuotaGuard interface and are ignored."""
        if self._paid_reason:
            return QuotaCheck(False, self._paid_reason)
        ledger = self._load()
        if ledger is None:
            return QuotaCheck(False, UNREADABLE)
        try:
            os.close(self._open_lock())  # opened, not taken: a turn that could not be booked must not start
        except OSError:
            return QuotaCheck(False, UNLOCKABLE)
        if ledger["day_usd"] >= self.cap_day:
            return QuotaCheck(False, f"daily spend cap reached ({self.describe_ledger(ledger)})")
        if ledger["month_usd"] >= self.cap_month:
            return QuotaCheck(False, f"monthly spend cap reached ({self.describe_ledger(ledger)})")
        return QuotaCheck(True, self.describe_ledger(ledger))

    def observe(self, info: dict | None) -> None:
        """Usage-window reports do not apply to API keys."""

    def block_paid(self, reason: str) -> None:
        self._paid_reason = reason

    def reset(self) -> None:
        """The spend ledger is never cleared from chat; that would lift the caps."""

    def describe_ledger(self, ledger: dict) -> str:
        return (
            f"spend today ${ledger['day_usd']:.2f} of ${self.cap_day:.2f}, "
            f"this month ${ledger['month_usd']:.2f} of ${self.cap_month:.2f}"
        )

    def describe(self) -> str:
        ledger = self._load()
        return UNREADABLE if ledger is None else self.describe_ledger(ledger)


def make_guard(config: "Config") -> QuotaGuard | SpendGuard:
    """The usage guard for the installation's access mode (a fresh one sees other processes' usage)."""
    if config.access_mode == "api":
        def notify(percent: int, ledger: dict) -> bool:
            from .notify import Notifier, spend_notice  # lazy: notify imports much of the package

            # strict: a route whose channel is down reads False, so the threshold is reported again later
            return Notifier.from_config(config, run_thread=False).send_now(
                "alert",
                spend_notice(percent, ledger["day_usd"], config.spend_cap_day_usd,
                             ledger["month_usd"], config.spend_cap_month_usd, config.language),
                key=f"spend-{percent}", strict=True)

        return SpendGuard(config.spend_cap_day_usd, config.spend_cap_month_usd, config.state_dir,
                          on_threshold=notify)
    return QuotaGuard(config.quota_stop, config.state_dir / "quota.json")
