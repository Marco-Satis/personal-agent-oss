"""Steward V2: the plan for open points (pure functions, no I/O, no model, no network).

`plan_full(points, availability, today)` spreads the open points of a person over the coming days:

- Budget per day by type: "frei" 60 min, "arbeit" 20 min, "wenig" 0 min (defaults, changeable in the
  availability data). The sum of `minutes` per day never exceeds it; tasks of 30 minutes and more at most
  two per day; small points (5 minutes or less) are bundled in blocks of their own.
- Order: overdue first, then by deadline, then by age. A deadline is a "latest by" date, so a point is
  planned on the earliest day that fits.
- A block holds at most three points, oldest first; more points make the next block.
- Nothing is pushed silently: a point that does not fit before its deadline is not put into a block but
  becomes a `Proposal` ("deadline X is not enough, suggested: Y") that the person has to confirm. An
  overdue point is planned on the earliest day that fits and carries a proposal as well.
- A point with a condition instead of a deadline is never planned; it becomes a question ("has X happened?").
- Only status "open" counts, "parked" (a suggestion from outside) never.

Same input, same output (testable with a fixed `today`). The availability file itself is read and written
by availability.py; this module only validates and changes the data.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta
from typing import TYPE_CHECKING, Sequence

if TYPE_CHECKING:  # no import at run time: focus.py imports this module
    from .focus import Point

KINDS = ("frei", "arbeit", "wenig")
DEFAULT_KIND_MINUTES = (("frei", 60), ("arbeit", 20), ("wenig", 0))
WEEKDAY_KEYS = ("mo", "di", "mi", "do", "fr", "sa", "so")  # Monday first, like date.weekday()
DEFAULT_WEEKDAYS = (20, 20, 20, 20, 20, 60, 60)
MAX_DAY_MINUTES = 720
MAX_RULES = 200
MAX_RULE_SPAN_DAYS = 366
LONG_MINUTES = 30      # a task of this length or longer counts as long
MAX_LONG_PER_DAY = 2
SMALL_MINUTES = 5      # up to this length a point is bundled with the other small ones
BLOCK_SIZE = 3
HORIZON_DAYS = 120

_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_TOP_KEYS = frozenset({"version", "wochentage", "minuten", "ausnahmen"})
_RULE_KEYS = frozenset({"von", "bis", "typ"})


# --- availability --------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Rule:
    """An exception: from `start` to `end` (both included) the day type is `kind`."""
    start: date
    end: date
    kind: str


@dataclass(frozen=True)
class Availability:
    weekdays: tuple[int, ...] = DEFAULT_WEEKDAYS             # minutes per weekday, Monday first
    kind_minutes: tuple[tuple[str, int], ...] = DEFAULT_KIND_MINUTES
    rules: tuple[Rule, ...] = ()                              # a later rule wins over an earlier one

    def kind_on(self, day: date) -> str | None:
        """The type of the day from an exception, None when only the weekday default applies."""
        found = None
        for rule in self.rules:
            if rule.start <= day <= rule.end:
                found = rule.kind
        return found

    def minutes_on(self, day: date) -> int:
        kind = self.kind_on(day)
        if kind is None:
            return self.weekdays[day.weekday()]
        return dict(self.kind_minutes)[kind]


def _minutes(value: object, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MAX_DAY_MINUTES:
        raise ValueError(f"{what}: whole minutes from 0 to {MAX_DAY_MINUTES}")
    return value


def _iso(value: object, what: str) -> date:
    if not isinstance(value, str) or not _ISO_DATE.fullmatch(value):
        raise ValueError(f"{what}: date as YYYY-MM-DD")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ValueError(f"{what}: date as YYYY-MM-DD") from None


def parse_availability(data: object) -> Availability:
    """The availability from decoded JSON; raises ValueError on anything unknown, mistyped or too large."""
    if not isinstance(data, dict) or not set(data) <= _TOP_KEYS:
        raise ValueError("unknown or missing keys")
    if data.get("version") != 1 or isinstance(data.get("version"), bool):
        raise ValueError("version must be 1")
    weekdays = list(DEFAULT_WEEKDAYS)
    raw = data.get("wochentage", {})
    if not isinstance(raw, dict) or not set(raw) <= set(WEEKDAY_KEYS):
        raise ValueError("wochentage: keys " + ", ".join(WEEKDAY_KEYS))
    for key, value in raw.items():
        weekdays[WEEKDAY_KEYS.index(key)] = _minutes(value, f"wochentage.{key}")
    kinds = dict(DEFAULT_KIND_MINUTES)
    raw = data.get("minuten", {})
    if not isinstance(raw, dict) or not set(raw) <= set(KINDS):
        raise ValueError("minuten: keys " + ", ".join(KINDS))
    for key, value in raw.items():
        kinds[key] = _minutes(value, f"minuten.{key}")
    raw = data.get("ausnahmen", [])
    if not isinstance(raw, list) or len(raw) > MAX_RULES:
        raise ValueError(f"ausnahmen: a list of at most {MAX_RULES} entries")
    rules = []
    for entry in raw:
        if not isinstance(entry, dict) or not set(entry) <= _RULE_KEYS or "von" not in entry or "typ" not in entry:
            raise ValueError("ausnahmen: entries with von, typ and optionally bis")
        start = _iso(entry["von"], "von")
        end = _iso(entry["bis"], "bis") if "bis" in entry else start
        if entry["typ"] not in KINDS:
            raise ValueError("typ: " + ", ".join(KINDS))
        if end < start or (end - start).days >= MAX_RULE_SPAN_DAYS:
            raise ValueError(f"bis: not before von, at most {MAX_RULE_SPAN_DAYS} days")
        rules.append(Rule(start, end, entry["typ"]))
    return Availability(tuple(weekdays), tuple((k, kinds[k]) for k in KINDS), tuple(rules))


def availability_to_json(av: Availability) -> dict:
    out: dict = {
        "version": 1,
        "wochentage": dict(zip(WEEKDAY_KEYS, av.weekdays)),
        "minuten": dict(av.kind_minutes),
        "ausnahmen": [],
    }
    for rule in av.rules:
        entry = {"von": rule.start.isoformat(), "typ": rule.kind}
        if rule.end != rule.start:
            entry["bis"] = rule.end.isoformat()
        out["ausnahmen"].append(entry)
    return out


def with_exception(av: Availability, start: date, end: date, kind: str) -> Availability:
    """The availability with the exception added; older exceptions fully inside the new range are dropped."""
    if kind not in KINDS:
        raise ValueError("typ: " + ", ".join(KINDS))
    if end < start or (end - start).days >= MAX_RULE_SPAN_DAYS:
        raise ValueError(f"range of at most {MAX_RULE_SPAN_DAYS} days, end not before start")
    kept = [r for r in av.rules if not (start <= r.start and r.end <= end)]
    if len(kept) >= MAX_RULES:
        raise ValueError(f"at most {MAX_RULES} exceptions")
    return Availability(av.weekdays, av.kind_minutes, tuple(kept) + (Rule(start, end, kind),))


def without_exception(av: Availability, start: date, end: date | None = None) -> tuple[Availability, int]:
    """(availability, number removed): the exceptions lying completely inside start..end (a single date by default)."""
    end = start if end is None else end
    kept = [r for r in av.rules if not (start <= r.start and r.end <= end)]
    return Availability(av.weekdays, av.kind_minutes, tuple(kept)), len(av.rules) - len(kept)


# --- plan ----------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Block:
    """At most three points for one sitting, oldest first."""
    points: tuple["Point", ...]

    @property
    def minutes(self) -> int:
        return sum(p.minutes for p in self.points)


@dataclass(frozen=True)
class Proposal:
    """"The deadline does not hold, suggested day": only shown, never applied."""
    point: "Point"
    due: str | None
    suggested: str | None   # ISO date, None when nothing fits within the horizon
    reason: str             # capacity (not enough time before the deadline), overdue, too_big (never fits a day)


@dataclass(frozen=True)
class Plan:
    days: dict[str, list[Block]]          # ISO day -> blocks, only days with something to do
    proposals: list[Proposal]
    questions: list["Point"]              # points with a condition: "has it happened?"


def _valid_due(point: "Point") -> str | None:
    if not point.due:
        return None
    try:
        return date.fromisoformat(point.due).isoformat()
    except ValueError:
        return None


def _blocks(points: list["Point"]) -> list[Block]:
    ordered = sorted(points, key=lambda p: (p.created_at, p.id))
    return [Block(tuple(ordered[i:i + BLOCK_SIZE])) for i in range(0, len(ordered), BLOCK_SIZE)]


def plan_full(points: Sequence["Point"], availability: Availability, today: date) -> Plan:
    open_points = [p for p in points if p.status == "open"]
    questions = sorted((p for p in open_points if p.condition), key=lambda p: (p.created_at, p.id))
    candidates = sorted((p for p in open_points if not p.condition),
                        key=lambda p: (_valid_due(p) is None, _valid_due(p) or "", p.created_at, p.id))
    days = [today + timedelta(days=i) for i in range(HORIZON_DAYS)]
    left = [availability.minutes_on(d) for d in days]
    longs = [0] * len(days)
    biggest = max(left) if left else 0
    placed: dict[int, list["Point"]] = {}
    proposals: list[Proposal] = []
    today_iso = today.isoformat()
    for point in candidates:
        minutes = max(1, point.minutes)
        due = _valid_due(point)
        is_long = minutes >= LONG_MINUTES
        index = next((i for i in range(len(days))
                      if left[i] >= minutes and not (is_long and longs[i] >= MAX_LONG_PER_DAY)), None)
        if index is None:
            proposals.append(Proposal(point, due, None, "too_big" if minutes > biggest else "capacity"))
            continue
        left[index] -= minutes
        longs[index] += is_long
        day_iso = days[index].isoformat()
        if due is None or day_iso <= due:
            placed.setdefault(index, []).append(point)
        elif due < today_iso:
            placed.setdefault(index, []).append(point)       # overdue: do it as early as possible
            proposals.append(Proposal(point, due, day_iso, "overdue"))
        else:
            proposals.append(Proposal(point, due, day_iso, "capacity"))   # time reserved, not planned
    result: dict[str, list[Block]] = {}
    for index in sorted(placed):
        group = placed[index]
        regular = [p for p in group if p.minutes > SMALL_MINUTES]
        small = [p for p in group if p.minutes <= SMALL_MINUTES]
        result[days[index].isoformat()] = _blocks(regular) + _blocks(small)
    return Plan(result, proposals, questions)


def plan(points: Sequence["Point"], availability: Availability, today: date) -> dict[str, list[Block]]:
    """Day (ISO) -> blocks of at most three points. See `plan_full` for proposals and questions."""
    return plan_full(points, availability, today).days
