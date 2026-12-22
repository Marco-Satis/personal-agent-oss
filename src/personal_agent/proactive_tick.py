"""The proactive clock (stage P1a): one rule-based source, no model, idle until the switch is set.

Once a day after RUN_AFTER (local time) the clock asks its sources for triggers and hands each one to
`proactive.evaluate`, which applies the shared throttle (quiet hours, low-time days, daily limit, same message
only once in 24 h) and journals the decision. The first source is "waiting overdue": an open focus item whose
"waiting for" date has passed gets one suggestion (class V), nothing more.

* `PA_PROACTIVE` unset, `off` or anything else: the clock is idle. It reads nothing, writes nothing and does
  not mark the day as done, so switching it on later the same day still takes effect.
* `dry`: the whole path runs and the journal records what would have happened. Nothing is delivered.
* `on`: the suggestion goes out as one info notice per trigger, at most the daily limit.

Facts and text hold numbers only (item number, days overdue). The text of an item, a name or any foreign
text never enters a notice, so nothing a third party wrote can steer what the agent says (stage P0 rule).
A suggestion triggers no action. A failed source or trigger never stops the clock; only the error type is logged.

Stage P1c-1 adds the acceptance measurement (`proactive_outcome`): before the sources run, earlier sent
suggestions are decided from structured data (taken up or ignored), and a rule that is taken up less than 30 %
of the time over 14 days is paused for 30 days; the pause is reported once with the rule id and three numbers.
"""

from __future__ import annotations

import logging
import re
import time
from datetime import date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Iterable

from . import proactive, proactive_outcome, settings
from .focus import DB_FILE, OWNER_ID, FocusStore, Person
from .notify import Notifier, watch_notice
from .statefiles import read_private_json, write_private_json

if TYPE_CHECKING:
    from .config import Config

log = logging.getLogger(__name__)

STATE_FILE = "proactive_tick.json"
STATE_VERSION = 1
STATE_CAP = 16 * 1024
RUN_AFTER = (8, 0)                  # local time, after the quiet hours end and the morning brief went out
RETRY_AFTER_S = 600.0
MAX_ATTEMPTS = 3
MAX_PER_RULE = 5                    # triggers one source may hand over per run
MAX_ITEMS = 500                     # focus items one source reads
WAIT_REPEAT_DAYS = 7                # the same overdue item is suggested again after a week (the state keeps 7 days)

RULE_WAIT_OVERDUE = "wait.overdue"
TEMPLATES = {
    "de": "Punkt #{item}: Die Frist fürs Warten ist überschritten (Tage: {days}). Nachfassen?",
    "en": "Item #{item}: the waiting date has passed (days: {days}). Follow up?",
}

Trigger = tuple[str, dict]          # (key, facts)
Source = Callable[["Config", float], Iterable[Trigger]]


def active_mode(environ: dict) -> str | None:
    """"dry" or "on" when the switch is set explicitly, else None (idle)."""
    value = str(environ.get("PA_PROACTIVE", "")).strip().lower()
    return value if value in (proactive.MODE_DRY, proactive.MODE_ON) else None


def build_registry(language: str) -> proactive.Registry:
    """The built-in rules of the clock (class V only; the registry refuses B and H in this stage)."""
    registry = proactive.default_registry()
    registry.register(proactive.Rule(RULE_WAIT_OVERDUE, "focus", "V", TEMPLATES.get(language, TEMPLATES["en"]),
                                     throttle=proactive.RuleThrottle(window_s=WAIT_REPEAT_DAYS * proactive.DAY_SECONDS)))
    registry.register(proactive_outcome.pause_rule(language))
    return registry


def wait_overdue_triggers(config: "Config", now_ts: float) -> list[Trigger]:
    """Open focus items whose waiting date lies in the past, the longest overdue first (read only).

    An item suggested within the repeat window goes to the end: it would only be refused as a repeat, and with more
    than MAX_PER_RULE overdue items it would keep the others from ever being suggested.
    """
    if "focus" not in config.modules or not (Path(config.state_dir) / DB_FILE).is_file():
        return []
    today = datetime.fromtimestamp(now_ts).date()
    store = FocusStore(config.state_dir, clock=lambda: now_ts)
    found: list[tuple[int, int]] = []
    for item in store.items(Person(OWNER_ID), "focus", limit=MAX_ITEMS):
        if not item.waiting_for or not item.waiting_until:
            continue
        try:
            due = date.fromisoformat(item.waiting_until)
        except ValueError:
            continue
        days = (today - due).days
        if days >= 1:
            found.append((days, item.id))
    repeated = proactive.recently_sent(config.state_dir, build_registry(config.language).get(RULE_WAIT_OVERDUE),
                                       proactive.load_config(config.state_dir).mode, datetime.fromtimestamp(now_ts))
    found.sort(key=lambda pair: (f"item{pair[1]}" in repeated, -pair[0], pair[1]))
    return [(f"item{item_id}", {"item": item_id, "days": days}) for days, item_id in found[:MAX_PER_RULE]]


SOURCES: tuple[tuple[str, Source], ...] = ((RULE_WAIT_OVERDUE, wait_overdue_triggers),)

_ITEM_KEY = re.compile(r"item(\d+)")


def wait_overdue_outcome(config: "Config", key: str, sent_ts: float, now_ts: float) -> str | None:
    """Was a "waiting overdue" suggestion taken up? Structured data only, never the item text (read only).

    Taken up: the item is no longer open on the focus list (done, dropped or moved), or its waiting date is gone
    or lies ahead again. Ignored: still overdue three days after the suggestion. Otherwise undecided (None).
    """
    match = _ITEM_KEY.fullmatch(key)
    if match is None or "focus" not in config.modules or not (Path(config.state_dir) / DB_FILE).is_file():
        return None
    store = FocusStore(config.state_dir, clock=lambda: now_ts)
    item = next((i for i in store.items(Person(OWNER_ID), "focus", limit=MAX_ITEMS)
                 if i.id == int(match.group(1))), None)
    if item is None:
        return proactive_outcome.ACCEPTED
    try:
        due = date.fromisoformat(item.waiting_until) if item.waiting_for and item.waiting_until else None
    except ValueError:
        due = None
    if due is None or due >= datetime.fromtimestamp(now_ts).date():
        return proactive_outcome.ACCEPTED
    if now_ts - sent_ts >= proactive_outcome.OUTCOME_WAIT_DAYS * proactive.DAY_SECONDS:
        return proactive_outcome.IGNORED
    return None


CHECKERS: dict[str, proactive_outcome.Checker] = {RULE_WAIT_OVERDUE: wait_overdue_outcome}


class ProactiveScheduler:
    """Decides on every tick whether today's proactive run is due; runs it at most once per day."""

    def __init__(self, config: "Config", notifier: Notifier | None = None, clock: Callable[[], float] = time.time,
                 sources: tuple[tuple[str, Source], ...] | None = None,
                 checkers: dict[str, proactive_outcome.Checker] | None = None) -> None:
        self.config = config
        self.clock = clock
        self._notifier = notifier
        self._sources = SOURCES if sources is None else sources
        self._checkers = CHECKERS if checkers is None else checkers
        self._done_day: str | None = None
        self._day: str | None = None
        self._attempts = 0
        self._last_attempt = 0.0

    # --- state ---

    def _read(self) -> dict:
        data = read_private_json(Path(self.config.state_dir), STATE_FILE, STATE_CAP, STATE_VERSION, set_aside=True)
        return data if isinstance(data, dict) else {}

    def _write(self, payload: dict) -> None:
        if not write_private_json(Path(self.config.state_dir), STATE_FILE, {"version": STATE_VERSION, **payload}):
            log.warning("the proactive run result could not be written")

    # --- delivery ---

    def _deliver(self, rule: proactive.Rule, text: str, key: str) -> None:
        """Send one info notice and wait for the verdict. Raises when nothing went out (no channel, a channel that
        refused, the 10-minute budget), so neither the daily budget nor the 24-hour block is spent on a lost notice."""
        if self._notifier is None:
            self._notifier = Notifier.from_config(self.config, run_thread=False)
        if not self._notifier.targets_for("info"):
            raise RuntimeError("no channel")
        if not self._notifier.send_now("info", watch_notice(text), key=f"proactive_{rule.id}_{key}",
                                       strict=True, need_all=False):
            raise RuntimeError("not delivered")

    # --- measuring ---

    def _measure(self, registry: proactive.Registry, pconfig: proactive.ProactiveConfig, now: float,
                 local: datetime, counts: dict[str, int]) -> None:
        """Decide earlier suggestions, pause rules that are rarely taken up and report each new pause once.

        A failure here is logged by type and counted; it never stops the run. A notice that waits as a collected
        text for the next brief counts as reported; one that could not be delivered is tried again on the next run.
        """
        state_dir = Path(self.config.state_dir)
        try:
            proactive_outcome.update_outcomes(self.config, now, self._checkers)
            proactive_outcome.review(state_dir, now)
            pending = proactive_outcome.pending_reports(state_dir, now)
        except Exception as exc:  # noqa: BLE001 - measuring is a bonus, the suggestions still go out
            log.warning("proactive measurement failed: %s", type(exc).__name__)
            counts["measure_failed"] = counts.get("measure_failed", 0) + 1
            return
        for report in pending:
            try:
                decision = proactive.evaluate(registry, proactive_outcome.RULE_PAUSE,
                                              proactive_outcome.pause_facts(report), key=report["rule"],
                                              state_dir=state_dir, config=pconfig, now=local, deliver=self._deliver)
                if decision.decision == "sent" or proactive.is_collected(
                        state_dir, proactive_outcome.RULE_PAUSE, report["rule"]):
                    proactive_outcome.mark_reported(state_dir, report["rule"])
            except Exception as exc:  # noqa: BLE001 - one bad entry skips only its own notice
                log.warning("proactive pause notice skipped: %s", type(exc).__name__)
                counts["trigger_failed"] = counts.get("trigger_failed", 0) + 1
                continue
            counts[decision.decision] = counts.get(decision.decision, 0) + 1

    # --- the run ---

    def run(self, now: float, day: str, mode: str) -> dict:
        """One run; returns the counts per decision. Individual failures are logged by type and skipped."""
        config = self.config
        state_dir = Path(config.state_dir)
        registry = build_registry(config.language)
        pconfig = proactive.load_config(state_dir)
        local = datetime.fromtimestamp(now)
        counts: dict[str, int] = {}
        self._measure(registry, pconfig, now, local, counts)
        for rule_id, source in self._sources:
            try:
                triggers = list(source(config, now))
            except Exception as exc:  # noqa: BLE001 - one source never stops the others
                log.warning("proactive source %s failed: %s", rule_id, type(exc).__name__)
                counts["source_failed"] = counts.get("source_failed", 0) + 1
                continue
            for key, facts in triggers:
                try:
                    decision = proactive.evaluate(registry, rule_id, facts, key=key, state_dir=state_dir,
                                                  config=pconfig, now=local, deliver=self._deliver)
                except Exception as exc:  # noqa: BLE001 - bad facts or a full disk skip this trigger only
                    log.warning("proactive trigger %s skipped: %s", rule_id, type(exc).__name__)
                    counts["trigger_failed"] = counts.get("trigger_failed", 0) + 1
                    continue
                counts[decision.decision] = counts.get(decision.decision, 0) + 1
        self._write({"day": day, "ran": round(now, 3), "mode": mode, "counts": counts})
        if counts:
            log.info("proactive run (%s): %s", mode, ", ".join(f"{k}={v}" for k, v in sorted(counts.items())))
        return counts

    def tick(self) -> None:
        """Called every few minutes; cheap until the daily run is due, and a no-op while the switch is not set."""
        now = self.clock()
        when = datetime.fromtimestamp(now)
        day = when.strftime("%Y-%m-%d")
        if day != self._day:
            self._day, self._attempts, self._last_attempt = day, 0, 0.0
        if self._done_day == day or (when.hour, when.minute) < RUN_AFTER:
            return
        if self._attempts >= MAX_ATTEMPTS or now - self._last_attempt < RETRY_AFTER_S:
            return
        try:
            mode = active_mode(settings.merged_environ(self.config.state_dir))
        except Exception as exc:  # noqa: BLE001 - unreadable settings mean idle, not a crash
            log.warning("proactive settings could not be read: %s", type(exc).__name__)
            return
        if mode is None:
            return
        if self._read().get("day") == day:  # a restart after today's run
            self._done_day = day
            return
        if proactive.quiet_hours_end_later_today(when, proactive.load_config(self.config.state_dir).quiet):
            return  # quiet hours that reach past RUN_AFTER: run once they are over, or no notice would ever go out
        self._attempts += 1
        self._last_attempt = now
        try:
            self.run(now, day, mode)
            self._done_day = day
        except Exception as exc:  # noqa: BLE001 - log the type only, keep the clock running
            log.error("proactive run failed: %s", type(exc).__name__)


__all__ = ["CHECKERS", "ProactiveScheduler", "RULE_WAIT_OVERDUE", "active_mode", "build_registry",
           "wait_overdue_outcome", "wait_overdue_triggers"]
