"""Proactive agent, stage P1c: acceptance measurement and automatic pause (stdlib only, no model, no network).

A proactive suggestion is only worth sending if it is taken up. This module measures that without reading any
content: every journal line of a sent suggestion is looked at again a few days later, and a small per-rule
checker (supplied by the source of the rule, see `proactive_tick.CHECKERS`) says from structured data only whether
the suggestion was followed (`accepted`) or ignored (`ignored`). The verdict is a proxy, not a proof: "the item
was closed or its waiting date moved" counts as taken up, whatever the reason.

* `update_outcomes` turns `sent` journal lines into verdicts (idempotent, undecided lines stay open).
* `review` pauses a rule when, after at least 14 days of measurement, fewer than 30 % of its last 14 days of
  decided suggestions were accepted (at least 5 decided ones, so noise cannot pause a rule). A pause runs for
  30 days and ends by itself; then the rule is measured anew from that point on.
* `proactive.evaluate` honours the pause (`rule_paused`); nothing else changes.

State: `proactive_outcomes.json` (rule id, send time, verdict; no content) and `proactive_paused.json` (rule id,
since, until, counts). Both are private files in the state directory, written atomically.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from . import proactive
from .statefiles import file_lock, persist_or_warn, read_private_json

if TYPE_CHECKING:
    from .config import Config

log = logging.getLogger(__name__)

OUTCOME_FILE = "proactive_outcomes.json"
OUTCOME_VERSION = 1
OUTCOME_CAP = 256 * 1024
MAX_OUTCOMES = 600
KEEP_DAYS = 60                # verdicts older than this fall away
OUTCOME_WAIT_DAYS = 3         # a suggestion still unanswered after this long counts as ignored
MEASURE_DAYS = 14             # measuring window and minimum measuring time before a rule can be paused
MIN_OUTCOMES = 5              # decided suggestions needed in the window
MIN_RATE = 0.30               # below this acceptance rate the rule is paused
PAUSE_DAYS = 30
PAUSE_KEEP_DAYS = 30          # a finished pause stays in the table this long (it marks where the new measuring starts)

ACCEPTED, IGNORED = "accepted", "ignored"
VERDICTS = (ACCEPTED, IGNORED)

# (config, key, send time, now) -> "accepted" | "ignored" | None (not decided yet); structured data only
Checker = Callable[["Config", str, float, float], "str | None"]

RULE_PAUSE = "proactive.pause"
PAUSE_TEMPLATES = {
    "de": "Proaktive Regel {rule} pausiert: nur {percent} % angenommen ({accepted} von {total} in 14 Tagen). "
          "Die Pause endet nach 30 Tagen von selbst.",
    "en": "Proactive rule {rule} paused: only {percent}% taken up ({accepted} of {total} in 14 days). "
          "The pause ends by itself after 30 days.",
}


def pause_rule(language: str) -> proactive.Rule:
    """The notice rule for a new pause (class M): a fixed template, filled with the rule id and three numbers."""
    return proactive.Rule(RULE_PAUSE, "outcome", "M", PAUSE_TEMPLATES.get(language, PAUSE_TEMPLATES["en"]))


def pause_facts(report: Mapping[str, object]) -> dict[str, object]:
    """The structured facts of a pause notice (identifier and numbers only)."""
    accepted, ignored = int(report.get("accepted", 0)), int(report.get("ignored", 0))
    total = accepted + ignored
    return {"rule": str(report.get("rule", "")), "percent": round(100 * accepted / total) if total else 0,
            "accepted": accepted, "total": total}


# --- state ------------------------------------------------------------------------------------------------

def _is_num(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _load(state_dir: Path) -> dict[str, dict]:
    """The stored verdicts as {id: {rule, sent, result}}; anything malformed is dropped."""
    data = read_private_json(state_dir, OUTCOME_FILE, OUTCOME_CAP, OUTCOME_VERSION)
    raw = data.get("outcomes") if data else None
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict] = {}
    for oid, item in raw.items():
        if (isinstance(oid, str) and isinstance(item, dict) and isinstance(item.get("rule"), str)
                and _is_num(item.get("sent")) and item.get("result") in VERDICTS):
            out[oid] = {"rule": item["rule"], "sent": float(item["sent"]), "result": item["result"]}
    return out


def _prune(outcomes: dict[str, dict], now_ts: float) -> dict[str, dict]:
    live = {k: v for k, v in outcomes.items() if now_ts - v["sent"] < KEEP_DAYS * proactive.DAY_SECONDS}
    if len(live) > MAX_OUTCOMES:
        newest = sorted(live.items(), key=lambda kv: kv[1]["sent"], reverse=True)[:MAX_OUTCOMES]
        live = dict(newest)
    return live


def _sent_entries(state_dir: Path, since_ts: float, checkers: Mapping[str, Checker]) -> list[tuple[str, str, float]]:
    """(rule, key, send time) of every `sent` journal line of a measured rule since `since_ts`, oldest first."""
    found: list[tuple[str, str, float]] = []
    for item in proactive.read_journal(state_dir, proactive.JOURNAL_MAX_LINES):
        rule, key = item.get("rule"), item.get("key")
        if item.get("decision") != "sent" or not isinstance(rule, str) or not isinstance(key, str):
            continue
        if rule not in checkers:
            continue
        try:
            at = datetime.fromisoformat(str(item.get("t"))).timestamp()
        except (ValueError, OverflowError, OSError):
            continue
        if at >= since_ts:
            found.append((rule, key, at))
    return found


# --- measuring --------------------------------------------------------------------------------------------

def update_outcomes(config: "Config", now_ts: float, checkers: Mapping[str, Checker]) -> dict[str, int]:
    """Decide every sent suggestion that has no verdict yet. Returns {"accepted": n, "ignored": m} for the new ones.

    Idempotent: a suggestion is identified by rule, key and send time and gets its verdict once. A checker that
    fails or cannot decide yet leaves the suggestion open for the next run.
    """
    state_dir = Path(config.state_dir)
    counts = {ACCEPTED: 0, IGNORED: 0}
    if not checkers:
        return counts
    entries = _sent_entries(state_dir, now_ts - KEEP_DAYS * proactive.DAY_SECONDS, checkers)
    if not entries:
        return counts
    known = _load(state_dir)
    fresh: dict[str, dict] = {}
    for rule, key, sent_ts in entries:
        oid = f"{rule}|{key}|{int(sent_ts)}"
        if oid in known:
            continue
        try:
            verdict = checkers[rule](config, key, sent_ts, now_ts)
        except Exception as exc:  # noqa: BLE001 - one broken checker never stops the others
            log.warning("proactive outcome of %s could not be decided: %s", rule, type(exc).__name__)
            continue
        if verdict in VERDICTS:
            fresh[oid] = {"rule": rule, "sent": round(sent_ts, 3), "result": verdict}
            counts[verdict] += 1
    if not fresh:
        return counts
    with file_lock(state_dir / OUTCOME_FILE):
        merged = _load(state_dir)
        merged.update(fresh)
        persist_or_warn(state_dir, OUTCOME_FILE, {"version": OUTCOME_VERSION, "outcomes": _prune(merged, now_ts)},
                        what="proactive verdicts are lost: the acceptance measurement restarts", prefix=".proactive-")
    return counts


def review(state_dir: Path | str, now_ts: float) -> list[dict]:
    """Pause every rule whose acceptance is too low. Returns the new pauses ({rule, accepted, ignored}).

    A rule is judged on the decided suggestions of the last 14 days, counted from the end of its previous pause,
    and only when its first verdict is at least 14 days old and at least 5 are decided. A rule that is paused now
    is left alone; a finished pause is kept for 30 days as the starting point of the next measurement.
    """
    directory = Path(state_dir)
    outcomes = _load(directory)
    if not outcomes:
        return []
    by_rule: dict[str, list[dict]] = {}
    for item in outcomes.values():
        by_rule.setdefault(item["rule"], []).append(item)
    window_start = now_ts - MEASURE_DAYS * proactive.DAY_SECONDS
    new: list[dict] = []
    with file_lock(directory / proactive.PAUSED_FILE):
        table = proactive.read_paused(directory)
        for rule in sorted(by_rule):
            entry = table.get(rule, {})
            until = entry.get("until")
            if _is_num(until) and now_ts < until:
                continue
            since = entry.get("since")
            floor = float(since) if _is_num(since) else 0.0
            fresh = [o for o in by_rule[rule] if o["sent"] > floor]  # measured anew after a pause
            if not fresh or now_ts - min(o["sent"] for o in fresh) < MEASURE_DAYS * proactive.DAY_SECONDS:
                continue
            window = [o for o in fresh if o["sent"] >= window_start]
            if len(window) < MIN_OUTCOMES:
                continue
            accepted = sum(1 for o in window if o["result"] == ACCEPTED)
            if accepted / len(window) >= MIN_RATE:
                continue
            table[rule] = {"since": round(now_ts, 3), "until": round(now_ts + PAUSE_DAYS * proactive.DAY_SECONDS, 3),
                           "accepted": accepted, "ignored": len(window) - accepted, "reported": False}
            new.append({"rule": rule, "accepted": accepted, "ignored": len(window) - accepted})
        stale = [r for r, e in table.items()
                 if _is_num(e.get("until")) and now_ts - e["until"] > PAUSE_KEEP_DAYS * proactive.DAY_SECONDS]
        for rule in stale:
            del table[rule]
        if new or stale:
            persist_or_warn(directory, proactive.PAUSED_FILE, {"version": proactive.PAUSED_VERSION, "rules": table},
                            what="a proactive rule pause is lost: a paused rule would send again after a restart",
                            prefix=".proactive-")
    return new


def pending_reports(state_dir: Path | str, now_ts: float) -> list[dict]:
    """The running pauses whose notice has not gone out yet ({rule, accepted, ignored}); retried on every daily run."""
    found = []
    for rule, entry in sorted(proactive.read_paused(state_dir).items()):
        until = entry.get("until")
        if entry.get("reported") is False and _is_num(until) and now_ts < until:
            found.append({"rule": rule, "accepted": int(entry.get("accepted", 0)),
                          "ignored": int(entry.get("ignored", 0))})
    return found


def mark_reported(state_dir: Path | str, rule: str) -> None:
    """Remember that the notice of the pause of `rule` was delivered or waits as a collected text for the next brief.

    A dry run marks nothing: the notice stays pending, so it still goes out when the mode is switched to on.
    """
    directory = Path(state_dir)
    if not directory.is_dir():
        return
    with file_lock(directory / proactive.PAUSED_FILE):
        table = proactive.read_paused(directory)
        entry = table.get(rule)
        if entry is None or entry.get("reported") is not False:
            return
        entry["reported"] = True
        persist_or_warn(directory, proactive.PAUSED_FILE, {"version": proactive.PAUSED_VERSION, "rules": table},
                        what="a pause notice may be sent again on the next run", prefix=".proactive-")


__all__ = ["ACCEPTED", "IGNORED", "RULE_PAUSE", "Checker", "mark_reported", "pause_facts", "pause_rule",
           "pending_reports", "review", "update_outcomes"]
