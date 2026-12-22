"""Proactive agent, stage P0: rule register, shared throttle and journal (stdlib only, no model, no network).

Nothing here is wired into `serve` yet and nothing sends by itself: delivery is an injected `deliver`
function, and the default mode is `dry` (decide and journal, deliver nothing); `serve` runs the round only when PA_PROACTIVE is set. The existing timers (brief,
rhythm, mail poll, watcher, roadmap, trash clock) are listed as descriptive, informative entries
(`existing=True`) so the register shows what already runs; they never pass through this throttle.

Limits enforced by the code, not by a prompt:

- Only the classes M (notify) and V (propose) can be registered in P0. B (prepare) and H (act) raise
  `ClassNotAllowed`; a later stage switches them on explicitly (`ALLOWED_CLASSES`).
- A rule only receives structured facts: numbers, booleans, timestamps and short identifier/enum strings.
  Anything else (free text, control characters, long strings) raises `FactError`. Message texts come from
  fixed templates with named fields only; the facts must match the fields exactly.
- The journal holds rule id, class, decision, reason and a safe key, never any content.

Layers: PA_PROACTIVE (off|dry|on, default dry), PA_PROACTIVE_DAILY_LIMIT (default 5), PA_PROACTIVE_QUIET
("23-7" local hours, "off" disables). Read through `settings.merged_environ` (environment wins over
state_dir/web/settings.json). The three keys are editable in the app (settings group "proactive", fresh
second factor); a saved value is checked strictly there, a bad value from the environment falls back.
"""

from __future__ import annotations

import copy
import json
import logging
import math
import os
import re
import string
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from . import availability
from .statefiles import file_lock, persist_or_warn, read_private_json

log = logging.getLogger(__name__)

MODE_OFF, MODE_DRY, MODE_ON = "off", "dry", "on"
MODES = (MODE_OFF, MODE_DRY, MODE_ON)
DEFAULT_MODE = MODE_DRY
DEFAULT_DAILY_LIMIT = 5
MAX_DAILY_LIMIT = 50
DEFAULT_QUIET = (23, 7)
DAY_SECONDS = 86400

ALLOWED_CLASSES = frozenset({"M", "V"})   # P0: notify and propose only; B and H come with later stages
ALL_CLASSES = frozenset({"M", "V", "B", "H"})

STATE_FILE = "proactive_state.json"
JOURNAL_FILE = "proactive.jsonl"
JOURNAL_MAX_LINES = 2000
JOURNAL_KEEP_LINES = 1500
JOURNAL_MAX_BYTES = 1_000_000
MAX_STATE_BYTES = 65536
MAX_KEYS = 500
MAX_TEXT = 200

_SAFE_ID = re.compile(r"[A-Za-z0-9_.:\-]{1,64}")
_FIELD = re.compile(r"[a-z][a-z0-9_]{0,31}")
_RULE_ID = re.compile(r"[a-z][a-z0-9_.\-]{0,47}")

OBSERVED = "observed"   # an existing timer ran; nothing was decided or delivered here (P0b)
DECISIONS = ("sent", "suppressed", "collected", "dry", OBSERVED)

Deliver = Callable[["Rule", str, str], None]


class ProactiveError(ValueError):
    """Base class of every refusal in this module."""


class ClassNotAllowed(ProactiveError):
    """The rule class is not switched on in this stage (P0: only M and V)."""


class FactError(ProactiveError):
    """A fact is not structured data (free text, control characters, wrong type)."""


class TemplateError(ProactiveError):
    """A template is not a fixed text with plain named fields, or the facts do not match its fields."""


@dataclass(frozen=True)
class RuleThrottle:
    """Per-rule throttle: the same message (rule id + key) at most once per `window_s` (never below 24 h)."""
    window_s: int = DAY_SECONDS

    def __post_init__(self) -> None:
        if isinstance(self.window_s, bool) or not isinstance(self.window_s, int) or self.window_s < DAY_SECONDS:
            raise ProactiveError("throttle window must be at least 86400 seconds")


@dataclass(frozen=True)
class Rule:
    """One registered trigger. `title_template` is fixed text with named fields, e.g. "{count} mails wait"."""
    id: str
    source: str
    klass: str
    title_template: str
    throttle: RuleThrottle = RuleThrottle()
    enabled: bool = True
    existing: bool = False   # informative entry of an already running timer, never delivered by this module


@dataclass(frozen=True)
class Decision:
    """The outcome of one evaluation (also written to the journal unless the mode is off)."""
    rule_id: str
    klass: str
    decision: str        # sent | suppressed | collected | dry
    reason: str
    key: str
    text: str = ""


# --- facts and templates --------------------------------------------------------------------------------

def _template_fields(template: str) -> frozenset[str]:
    """The named fields of a template; raises TemplateError for anything but plain `{name}` fields."""
    if not isinstance(template, str) or not template or len(template) > MAX_TEXT:
        raise TemplateError("template must be a non-empty text of at most 200 characters")
    if any(ord(c) < 32 or ord(c) == 127 for c in template):
        raise TemplateError("template must not contain control characters")
    fields: set[str] = set()
    try:
        parsed = list(string.Formatter().parse(template))
    except ValueError as exc:
        raise TemplateError("template is malformed") from exc
    for _literal, name, spec, conversion in parsed:
        if name is None:
            continue
        if spec or conversion or not _FIELD.fullmatch(name):
            raise TemplateError("only plain named fields like {count} are allowed")
        fields.add(name)
    return frozenset(fields)


def check_facts(facts: Mapping[str, object]) -> dict[str, str]:
    """Validate structured facts and return them as safe strings.

    Allowed: bool, int, finite float, date/datetime (ISO form) and short identifier or enum strings
    (letters, digits and `_ . : -`, at most 64). Everything else raises FactError (it is refused, not cleaned).
    """
    if not isinstance(facts, Mapping):
        raise FactError("facts must be a mapping")
    out: dict[str, str] = {}
    for name, value in facts.items():
        if not isinstance(name, str) or not _FIELD.fullmatch(name):
            raise FactError("fact names must be plain lowercase identifiers")
        if isinstance(value, bool):
            out[name] = "true" if value else "false"
        elif isinstance(value, int):
            out[name] = str(value)
        elif isinstance(value, float):
            if not math.isfinite(value):
                raise FactError(f"fact {name}: number must be finite")
            out[name] = repr(value)
        elif isinstance(value, datetime):
            out[name] = value.isoformat(timespec="seconds")
        elif isinstance(value, date):
            out[name] = value.isoformat()
        elif isinstance(value, str) and _SAFE_ID.fullmatch(value):
            out[name] = value
        else:
            raise FactError(f"fact {name}: only numbers, timestamps and short identifiers are allowed")
    return out


def render(rule: Rule, facts: Mapping[str, object]) -> str:
    """The message text: the fixed template with the checked facts. Facts must match the template fields exactly."""
    safe = check_facts(facts)
    fields = _template_fields(rule.title_template)
    if set(safe) != fields:
        raise TemplateError("facts and template fields do not match")
    return rule.title_template.format(**safe)


def _check_key(key: str) -> str:
    if not isinstance(key, str) or not _SAFE_ID.fullmatch(key):
        raise FactError("key must be a short identifier")
    return key


# --- register -------------------------------------------------------------------------------------------

class Registry:
    """The rule register. Registering checks class, ids and the template once, so evaluation can trust a rule."""

    def __init__(self, allowed_classes: frozenset[str] = ALLOWED_CLASSES) -> None:
        allowed = frozenset(allowed_classes)
        if not allowed <= ALL_CLASSES:
            raise ProactiveError("unknown class")
        # Stage lock: a caller may narrow the classes, never widen them. A class is switched on only by raising
        # ALLOWED_CLASSES in its own commit (with a test), not by an argument.
        if not allowed <= ALLOWED_CLASSES:
            raise ProactiveError("class is not switched on in this stage")
        self._allowed = allowed
        self._rules: dict[str, Rule] = {}

    def register(self, rule: Rule) -> Rule:
        """Add a rule; raises ClassNotAllowed for B and H in P0, TemplateError, ProactiveError for bad or duplicate ids."""
        if rule.klass not in ALL_CLASSES:
            raise ClassNotAllowed(f"unknown class {rule.klass!r}")
        if rule.klass not in self._allowed:
            raise ClassNotAllowed(f"class {rule.klass} is not switched on in this stage (only M and V in P0)")
        if not isinstance(rule.id, str) or not _RULE_ID.fullmatch(rule.id):
            raise ProactiveError("rule id must be a short lowercase identifier")
        if not isinstance(rule.source, str) or not _SAFE_ID.fullmatch(rule.source):
            raise ProactiveError("source must be a short identifier")
        if rule.id in self._rules:
            raise ProactiveError(f"rule {rule.id} is already registered")
        _template_fields(rule.title_template)
        self._rules[rule.id] = rule
        return rule

    def get(self, rule_id: str) -> Rule | None:
        return self._rules.get(rule_id)

    def rules(self) -> tuple[Rule, ...]:
        return tuple(self._rules.values())


# (id, source, template): the six timers that already run; informative only (see module docstring)
_EXISTING = (
    ("existing.brief", "brief", "Morning brief at a fixed time"),
    ("existing.rhythm", "rhythm", "Midday, evening and weekly rhythm"),
    ("existing.mailpoll", "mailpoll", "Mail check, push for important mail"),
    ("existing.watch", "watch", "Watcher: heartbeat missing"),
    ("existing.roadmap", "roadmap", "Roadmap deadline hint"),
    ("existing.trash", "trash", "Trash clock (dry run)"),
)


def default_registry() -> Registry:
    """A register that already lists the existing timers (class M, `existing=True`, never delivered here)."""
    registry = Registry()
    for rule_id, source, text in _EXISTING:
        registry.register(Rule(rule_id, source, "M", text, existing=True))
    return registry


# --- settings -------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class ProactiveConfig:
    mode: str = DEFAULT_MODE
    daily_limit: int = DEFAULT_DAILY_LIMIT
    quiet: tuple[int, int] | None = DEFAULT_QUIET


def _parse_quiet(raw: str | None) -> tuple[int, int] | None:
    text = (raw or "").strip().lower()
    if not text:
        return DEFAULT_QUIET
    if text in ("off", "none", "-"):
        return None
    match = re.fullmatch(r"(\d{1,2})-(\d{1,2})", text)
    if not match:
        return DEFAULT_QUIET
    start, end = int(match.group(1)), int(match.group(2))
    if start > 23 or end > 23 or start == end:
        return DEFAULT_QUIET
    return start, end


def value_is_valid(key: str, value: str) -> bool:
    """Strict check of a value the app is about to save; the loader above falls back instead of refusing."""
    text = value.strip().lower()
    if key == "PA_PROACTIVE":
        return text in MODES
    if key == "PA_PROACTIVE_DAILY_LIMIT":
        return text.isascii() and text.isdecimal() and int(text) <= MAX_DAILY_LIMIT
    if key == "PA_PROACTIVE_QUIET":
        if text in ("off", "none", "-"):
            return True
        match = re.fullmatch(r"(\d{1,2})-(\d{1,2})", text)
        if not match:
            return False
        start, end = int(match.group(1)), int(match.group(2))
        return start <= 23 and end <= 23 and start != end
    return True


def clock_state(state_dir: Path | str, environ: Mapping[str, str] | None = None) -> str:
    """What the proactive clock does with the current settings, for the status view: "off", "dry", "on" or "idle (…)".

    Only an explicit value starts the clock (`proactive_tick.active_mode`). Without one `load_config` still falls
    back to dry for the journal of the existing timers, but no run happens and nothing is measured.
    """
    from . import settings

    merged = settings.merged_environ(Path(state_dir), os.environ if environ is None else environ)
    value = (merged.get("PA_PROACTIVE") or "").strip().lower()
    if value in MODES:
        return value
    return "idle (PA_PROACTIVE is not off, dry or on)" if value else "idle (PA_PROACTIVE not set)"


def load_config(state_dir: Path | str, environ: Mapping[str, str] | None = None) -> ProactiveConfig:
    """The configuration from the layers (defaults < settings.json < environment). Bad values fall back to the defaults."""
    from . import settings  # local import: settings imports config, which this module does not need otherwise

    environ = os.environ if environ is None else environ
    merged = settings.merged_environ(Path(state_dir), environ)
    mode = (merged.get("PA_PROACTIVE") or "").strip().lower()
    if mode not in MODES:
        mode = DEFAULT_MODE
    limit = DEFAULT_DAILY_LIMIT
    raw_limit = (merged.get("PA_PROACTIVE_DAILY_LIMIT") or "").strip()
    if raw_limit.isascii() and raw_limit.isdecimal() and int(raw_limit) <= MAX_DAILY_LIMIT:
        limit = int(raw_limit)
    return ProactiveConfig(mode, limit, _parse_quiet(merged.get("PA_PROACTIVE_QUIET")))


# --- throttle -------------------------------------------------------------------------------------------

def in_quiet_hours(now: datetime, quiet: tuple[int, int] | None) -> bool:
    """True when the local hour of `now` lies in [start, end) (wrapping over midnight)."""
    if quiet is None:
        return False
    start, end = quiet
    hour = now.hour
    return start <= hour < end if start < end else (hour >= start or hour < end)


def quiet_hours_end_later_today(now: datetime, quiet: tuple[int, int] | None) -> bool:
    """True when `now` lies in the quiet hours and they are over before midnight."""
    return quiet is not None and in_quiet_hours(now, quiet) and now.hour < quiet[1]


def is_low_time_day(state_dir: Path | str, day: date) -> bool:
    """True when the working plan (availability.json, read only) gives `day` no minutes or the type "wenig"."""
    plan, _hint = availability.load(state_dir)
    return plan.kind_on(day) == "wenig" or plan.minutes_on(day) <= 0


def _empty_bucket() -> dict:
    """sent: count of the day; last: when each message went out; held: when its text was last collected instead."""
    return {"sent": 0, "last": {}, "held": {}}


def _times(raw: object) -> dict[str, float]:
    """The {message key: time} entries of a stored table; anything else in it is dropped."""
    if not isinstance(raw, dict):
        return {}
    return {k: v for k, v in raw.items()
            if isinstance(k, str) and isinstance(v, (int, float)) and not isinstance(v, bool)}


# State of a directory whose last write failed (C4-04). It is newer than the file, so the daily limit and the repeat
# gap still hold in this process; the entry is dropped as soon as a write succeeds.
_UNSAVED: dict[str, dict] = {}


def _load_state(directory: Path, day: str) -> dict:
    data = _UNSAVED.get(str(directory))
    if data is None:
        # an unusable file is set aside: the fresh state below is written over it on the next save
        data = read_private_json(directory, STATE_FILE, MAX_STATE_BYTES, 1, set_aside=True)
    state: dict = {"version": 1, "day": day, "modes": {MODE_DRY: _empty_bucket(), MODE_ON: _empty_bucket()}}
    if not data or not isinstance(data.get("modes"), dict):
        return state
    for mode in (MODE_DRY, MODE_ON):
        bucket = data["modes"].get(mode)
        if not isinstance(bucket, dict) or not isinstance(bucket.get("last"), dict):
            continue
        sent = bucket.get("sent")
        same_day = data.get("day") == day and isinstance(sent, int) and not isinstance(sent, bool) and sent >= 0
        state["modes"][mode] = {"sent": sent if same_day else 0, "last": _times(bucket["last"]),
                                "held": _times(bucket.get("held"))}
    return state


def _save_state(directory: Path, state: dict, now_ts: float) -> None:
    for bucket in state["modes"].values():
        for table in ("last", "held"):
            # an entry older than the longest sensible window is dead weight; keep the newest MAX_KEYS
            live = {k: v for k, v in bucket[table].items() if now_ts - v < 7 * DAY_SECONDS}
            newest = sorted(live.items(), key=lambda item: item[1], reverse=True)[:MAX_KEYS]
            bucket[table] = dict(newest)
    saved = persist_or_warn(directory, STATE_FILE, state, prefix=".proactive-",
                            what="proactive throttle state is lost: daily limit and repeat gaps restart after a "
                                 "restart")
    if saved:
        _UNSAVED.pop(str(directory), None)
    else:
        _UNSAVED[str(directory)] = copy.deepcopy(state)


def recently_told(state_dir: Path | str, rule: Rule, mode: str, now: datetime) -> set[str]:
    """The keys of `rule` that went out or were collected for a brief in `mode` within its repeat window (read only)."""
    directory, prefix = Path(state_dir), f"{rule.id}:"
    data = _UNSAVED.get(str(directory)) or read_private_json(directory, STATE_FILE, MAX_STATE_BYTES, 1) or {}
    modes = data.get("modes")
    bucket = modes.get(mode) if isinstance(modes, dict) else None
    if not isinstance(bucket, dict):
        return set()
    return {k[len(prefix):] for table in ("last", "held") for k, at in _times(bucket.get(table)).items()
            if k.startswith(prefix) and now.timestamp() - at < rule.throttle.window_s}


# --- journal --------------------------------------------------------------------------------------------

def append_journal(state_dir: Path | str, now: datetime, decision: Decision) -> None:
    """Append one line to state_dir/proactive.jsonl (0600). Over 2000 lines or 1 MB the oldest fall away.

    Best effort: a failed write is logged and never raised. The line holds no content, only ids and enums.
    """
    directory = Path(state_dir)
    path = directory / JOURNAL_FILE
    line = json.dumps({"t": now.isoformat(timespec="seconds"), "rule": decision.rule_id, "class": decision.klass,
                       "decision": decision.decision, "reason": decision.reason, "key": decision.key},
                      ensure_ascii=True, sort_keys=True)
    tmp: str | None = None
    try:
        with file_lock(path):
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            size = os.fstat(fd).st_size
            torn = size > 0 and os.pread(fd, 1, size - 1) != b"\n"   # a line cut off by a crash or a full disk
            with os.fdopen(fd, "a", encoding="utf-8") as f:
                f.write(("\n" if torn else "") + line + "\n")
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            if len(lines) <= JOURNAL_MAX_LINES and path.stat().st_size <= JOURNAL_MAX_BYTES:
                return
            keep = lines[-JOURNAL_KEEP_LINES:]
            fd, tmp = tempfile.mkstemp(dir=directory, prefix=".proactive-journal-", suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                os.fchmod(f.fileno(), 0o600)
                f.write("\n".join(keep) + "\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
            tmp = None
    except OSError as exc:
        log.warning("could not write the proactive journal: %s", type(exc).__name__)
    finally:
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def read_journal(state_dir: Path | str, limit: int = 100) -> list[dict]:
    """The newest `limit` journal entries (oldest first); unreadable lines are skipped."""
    path = Path(state_dir) / JOURNAL_FILE
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[-max(0, limit):]
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict):
            out.append(item)
    return out


# --- digest (P1b) -----------------------------------------------------------------------------------------

DIGEST_WINDOW_S = 24 * 3600
DIGEST_TEXTS = {
    "en": "Held back by the daily limit: {n} notices the agent would have sent on its own (last 24 hours)",
    "de": "Wegen Tageslimit zurückgehalten: {n} Hinweise, die der Agent von sich aus gesendet hätte "
          "(letzte 24 Stunden)",
}


def collected_count(state_dir: Path | str, now: datetime, window_s: int = DIGEST_WINDOW_S) -> int:
    """How many journal entries were decided `collected` (daily limit) in the window before `now`.

    A pure count: the journal holds no content, so neither does the digest. Entries with an unreadable time are
    skipped. Only mode `on` can produce `collected` (mode `dry` journals `dry`), so a switched-off agent counts 0.
    """
    until = now.timestamp()
    since = until - window_s
    n = 0
    for item in read_journal(state_dir, JOURNAL_MAX_LINES):
        if item.get("decision") != "collected":
            continue
        try:
            at = datetime.fromisoformat(str(item.get("t"))).timestamp()
        except (ValueError, OverflowError, OSError):
            continue
        if since <= at <= until:
            n += 1
    return n


def digest_line(state_dir: Path | str, now: datetime, language: str = "en") -> str:
    """One line for the morning brief and the evening update, "" when nothing was held back. Never raises."""
    try:
        n = collected_count(state_dir, now)
    except Exception as exc:  # noqa: BLE001 - a brief or an update never fails because of this line
        log.warning("proactive digest unreadable (%s)", type(exc).__name__)
        return ""
    return DIGEST_TEXTS.get(language, DIGEST_TEXTS["en"]).format(n=n) if n > 0 else ""


# --- collected texts (P0b) --------------------------------------------------------------------------------
#
# A notice that mode `on` holds back (daily limit, quiet hours, low-time day) is not lost: its rendered text waits in
# proactive_collected.json until the next morning brief or evening update lists and clears it. The text is only what
# `render` made of checked facts and a fixed template, so no mail, chat or web text can get in here.

COLLECTED_FILE = "proactive_collected.json"
COLLECTED_VERSION = 1
COLLECTED_CAP = 128 * 1024
COLLECTED_MAX = 50
COLLECTED_TEXT_MAX = 300


def _load_collected(directory: Path, *, set_aside: bool = True) -> list[dict]:
    """The stored items (oldest first); a missing or unusable file means none (an unusable one is set aside).

    A pure reader (the status view) passes set_aside=False: it must not move a file it only looks at.
    """
    data = read_private_json(directory, COLLECTED_FILE, COLLECTED_CAP, COLLECTED_VERSION, set_aside=set_aside)
    items = data.get("items") if data else None
    if not isinstance(items, list):
        return []
    out: list[dict] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        t, text = item.get("t"), item.get("text")
        if isinstance(t, bool) or not isinstance(t, (int, float)) or not math.isfinite(t):
            continue
        if not isinstance(text, str) or not text:
            continue
        out.append({"t": float(t), "rule": str(item.get("rule", ""))[:64], "key": str(item.get("key", ""))[:64],
                    "reason": str(item.get("reason", ""))[:32], "text": text[:COLLECTED_TEXT_MAX]})
    return out


def _store_collected(directory: Path, items: list[dict]) -> bool:
    return persist_or_warn(directory, COLLECTED_FILE, {"version": COLLECTED_VERSION, "items": items},
                           prefix=".proactive-collected-",
                           what="held-back proactive notices are lost: the brief will not list them")


def collect_text(state_dir: Path | str, now_ts: float, rule_id: str, key: str, reason: str, text: str) -> bool:
    """Keep the rendered `text` of a held-back notice for the next brief or evening update.

    At most COLLECTED_MAX items: a newer notice of the same rule and key replaces the older one, and when the file is
    full the oldest item falls away. Never raises (a collector must not break an evaluation); True when stored.
    """
    if not isinstance(text, str) or not text:
        return False
    try:
        directory = Path(state_dir)
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        with file_lock(directory / COLLECTED_FILE):
            items = [i for i in _load_collected(directory) if not (i["rule"] == rule_id and i["key"] == key)]
            items.append({"t": float(now_ts), "rule": rule_id[:64], "key": key[:64], "reason": reason[:32],
                          "text": text[:COLLECTED_TEXT_MAX]})
            return _store_collected(directory, items[-COLLECTED_MAX:])
    except Exception as exc:  # noqa: BLE001 - collecting is best effort by contract
        log.warning("could not collect a held-back proactive notice (%s)", type(exc).__name__)
        return False


def is_collected(state_dir: Path | str, rule_id: str, key: str) -> bool:
    """True while the text of this rule and key waits for the next brief or evening update (read only)."""
    items = _load_collected(Path(state_dir), set_aside=False)
    return any(i["rule"] == rule_id and i["key"] == key for i in items)


def collected_lines(state_dir: Path | str, now: datetime, window_s: int | None = None) -> list[str]:
    """The held-back texts that wait up to `now`, oldest first, each as "- text". Never raises.

    Without a window every waiting text counts, however old: `clear_collected` drops them all after the listing.
    """
    try:
        until = now.timestamp()
        since = -math.inf if window_s is None else until - window_s
        items = _load_collected(Path(state_dir))
        return [f"- {i['text']}" for i in items if since <= i["t"] <= until]
    except Exception as exc:  # noqa: BLE001 - a brief never fails because of this
        log.warning("held-back proactive notices unreadable (%s)", type(exc).__name__)
        return []


def clear_collected(state_dir: Path | str, upto_ts: float) -> None:
    """Drop the items collected up to `upto_ts` (what a brief just listed); later ones stay. Never raises."""
    try:
        directory = Path(state_dir)
        with file_lock(directory / COLLECTED_FILE):
            items = _load_collected(directory)
            keep = [i for i in items if i["t"] > upto_ts]
            if len(keep) != len(items):
                _store_collected(directory, keep)
    except Exception as exc:  # noqa: BLE001 - clearing is best effort by contract
        log.warning("could not clear the held-back proactive notices (%s)", type(exc).__name__)


DIGEST_LISTED_TEXTS = {
    "en": "Held back: {n} notices the agent would have sent on its own",
    "de": "Zurückgehalten: {n} Hinweise, die der Agent von sich aus gesendet hätte",
}


def held_back_summary(state_dir: Path | str, now: datetime, language: str = "en") -> str:
    """Brief and evening block: the held-back texts under a line with their number. "" if none.

    The number is that of the texts listed below it, whatever held them back. Only without a text (its file is gone,
    or an earlier update listed it) the count line of the journal stands alone.
    """
    lines = collected_lines(state_dir, now)
    if not lines:
        return digest_line(state_dir, now, language)
    return "\n".join([DIGEST_LISTED_TEXTS.get(language, DIGEST_LISTED_TEXTS["en"]).format(n=len(lines)), *lines])


# --- pause (P1c) ------------------------------------------------------------------------------------------

PAUSED_FILE = "proactive_paused.json"
PAUSED_VERSION = 1
PAUSED_CAP = 16 * 1024


def read_paused(state_dir: Path | str) -> dict[str, dict]:
    """The pause table written by `proactive_outcome` ({rule id: {since, until, accepted, ignored}}), {} if none.

    Read only here: the writer lives in `proactive_outcome`, which imports this module, not the other way round.
    """
    data = read_private_json(Path(state_dir), PAUSED_FILE, PAUSED_CAP, PAUSED_VERSION)
    rules = data.get("rules") if data else None
    if not isinstance(rules, dict):
        return {}
    return {str(k): v for k, v in rules.items() if isinstance(v, dict)}


def is_paused(state_dir: Path | str, rule_id: str, now_ts: float) -> bool:
    """True while the rule is paused for a low acceptance rate. An unreadable table means not paused."""
    entry = read_paused(state_dir).get(rule_id)
    if entry is None:
        return False
    until = entry.get("until")
    return isinstance(until, (int, float)) and not isinstance(until, bool) and now_ts < until


# --- status (P0b) -----------------------------------------------------------------------------------------

STATUS_WINDOW_S = 24 * 3600
STATUS_MAX_LAST = 200


def _state_sent_today(directory: Path, day: str) -> dict[str, int]:
    """How many notices each mode counted today (state file read only, nothing is set aside or written)."""
    data = read_private_json(directory, STATE_FILE, MAX_STATE_BYTES, 1)
    out = {MODE_DRY: 0, MODE_ON: 0}
    modes = data.get("modes") if data and data.get("day") == day else None
    if not isinstance(modes, dict):
        return out
    for mode in out:
        bucket = modes.get(mode)
        sent = bucket.get("sent") if isinstance(bucket, dict) else None
        if isinstance(sent, int) and not isinstance(sent, bool) and sent >= 0:
            out[mode] = sent
    return out


def status_summary(state_dir: Path | str, now: datetime, config: ProactiveConfig | None = None,
                   last: int = 20) -> dict:
    """The read-only overview behind `personal-agent proactive status`.

    Settings ("mode" says "idle" when no switch is set: the clock does not run then), the 24-hour tally of decisions,
    what each mode counted today, the active pauses, how many held-back texts wait for the next brief and the newest
    `last` journal lines. Identifiers, numbers and decision words only:
    the journal holds no content and no notice text is read out here. Writes nothing and sets nothing aside; an
    unreadable file gives an empty part, never an exception.
    """
    directory = Path(state_dir)
    cfg = config if config is not None else load_config(directory)
    until = now.timestamp()
    since = until - STATUS_WINDOW_S
    journal = read_journal(directory, JOURNAL_MAX_LINES)
    tally: dict[str, int] = {}
    for item in journal:
        try:
            at = datetime.fromisoformat(str(item.get("t"))).timestamp()
        except (ValueError, OverflowError, OSError):
            continue
        decision = item.get("decision")
        if since <= at <= until and decision in DECISIONS:
            tally[decision] = tally.get(decision, 0) + 1
    newest = [{field: str(item.get(field, ""))[:64] for field in ("t", "rule", "class", "decision", "reason", "key")}
              for item in journal[-max(1, min(int(last), STATUS_MAX_LAST)):]]
    pauses = []
    for rule_id, entry in sorted(read_paused(directory).items()):
        until_ts = entry.get("until")
        if isinstance(until_ts, bool) or not isinstance(until_ts, (int, float)) or until_ts <= until:
            continue  # not a time, or the pause is over
        try:
            ends = datetime.fromtimestamp(until_ts, now.tzinfo).isoformat()
        except (ValueError, OverflowError, OSError):
            continue
        pauses.append({"rule": rule_id[:64], "until": ends,
                       "accepted": entry.get("accepted") if isinstance(entry.get("accepted"), int) else None,
                       "ignored": entry.get("ignored") if isinstance(entry.get("ignored"), int) else None})
    try:
        waiting = len(_load_collected(directory, set_aside=False))
    except Exception:  # noqa: BLE001 - a status view never fails because of one unusable file
        waiting = 0
    return {"mode": cfg.mode if config is not None else clock_state(directory), "daily_limit": cfg.daily_limit,
            "quiet": None if cfg.quiet is None else f"{cfg.quiet[0]:02d}-{cfg.quiet[1]:02d}",
            "sent_today": _state_sent_today(directory, now.date().isoformat()),
            "last_24h": tally, "journal_lines": len(journal), "paused": pauses, "held_back_waiting": waiting,
            "newest": newest}


# --- evaluation -----------------------------------------------------------------------------------------

def evaluate(registry: Registry, rule_id: str, facts: Mapping[str, object], *, key: str, state_dir: Path | str,
             config: ProactiveConfig, now: datetime, deliver: Deliver | None = None) -> Decision:
    """Decide what happens with one trigger of rule `rule_id`, journal it and (mode `on` only) deliver it.

    `now` is local time (injected). Order of checks: mode, rule known and enabled, not an existing timer,
    quiet hours, low-time day, same message within the window, daily limit (the rest is "collected" for the
    digest). Mode `dry` runs every check against its own counters and delivers nothing; mode `off` does nothing
    and writes nothing. Raises FactError/TemplateError for facts that are not structured data.
    """
    rule = registry.get(rule_id)
    if rule is None:
        raise ProactiveError(f"unknown rule {rule_id!r}")
    key = _check_key(key)
    text = render(rule, facts)  # raises before anything is decided or written
    directory = Path(state_dir)

    def done(decision: str, reason: str, journal: bool = True) -> Decision:
        result = Decision(rule.id, rule.klass, decision, reason, key, text if decision in ("sent", "dry") else "")
        if journal:
            append_journal(directory, now, result)
        return result

    if config.mode == MODE_OFF:
        return done("suppressed", "mode_off", journal=False)
    dry = config.mode != MODE_ON
    message_key = f"{rule.id}:{key}"

    def hold_back(reason: str) -> Decision:
        """Quiet hours or a low-time day: keep the text for the next brief, once per repeat window of the rule."""
        if not dry:
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            now_ts = now.timestamp()
            with file_lock(directory / STATE_FILE):
                state = _load_state(directory, now.date().isoformat())
                bucket = state["modes"][MODE_ON]
                seen = [table[message_key] for table in (bucket["last"], bucket["held"]) if message_key in table]
                if not seen or now_ts - max(seen) >= rule.throttle.window_s:
                    if collect_text(directory, now_ts, rule.id, key, reason, text):
                        bucket["held"][message_key] = now_ts
                        _save_state(directory, state, now_ts)
        return done("dry" if dry else "suppressed", reason)

    if not rule.enabled:
        return done("dry" if dry else "suppressed", "rule_disabled")
    if rule.existing:
        return done("dry" if dry else "suppressed", "existing_timer")
    if is_paused(directory, rule.id, now.timestamp()):
        return done("dry" if dry else "suppressed", "rule_paused")
    if in_quiet_hours(now, config.quiet):
        return hold_back("quiet_hours")
    if is_low_time_day(directory, now.date()):
        return hold_back("low_time_day")

    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    now_ts = now.timestamp()
    bucket_name = MODE_DRY if dry else MODE_ON
    with file_lock(directory / STATE_FILE):
        state = _load_state(directory, now.date().isoformat())
        bucket = state["modes"][bucket_name]
        last = bucket["last"].get(message_key)
        if last is not None and now_ts - last < rule.throttle.window_s:
            return done("dry" if dry else "suppressed", "duplicate_within_window")
        if bucket["sent"] >= config.daily_limit:
            if not dry:
                held = bucket["held"].get(message_key)
                if held is not None and now_ts - held < rule.throttle.window_s:
                    return done("suppressed", "duplicate_within_window")  # waits for the next brief or was listed
                if collect_text(directory, now_ts, rule.id, key, "daily_limit", text):
                    bucket["held"][message_key] = now_ts
                    _save_state(directory, state, now_ts)
            return done("dry" if dry else "collected", "daily_limit")
        if not dry:
            if deliver is None:
                return done("suppressed", "no_deliver")
            try:
                deliver(rule, text, key)
            except Exception as exc:  # noqa: BLE001 - a failing channel must not break the caller or burn the budget
                log.warning("proactive delivery failed: %s", type(exc).__name__)
                return done("suppressed", "deliver_failed")
        bucket["sent"] += 1
        bucket["last"][message_key] = now_ts
        state["day"] = now.date().isoformat()
        _save_state(directory, state, now_ts)
    return done("dry" if dry else "sent", "would_send" if dry else "ok")


# --- observation of the existing timers (P0b) -----------------------------------------------------------------

def observe(registry: Registry, rule_id: str, key: str, *, state_dir: Path | str, config: ProactiveConfig,
            now: datetime) -> Decision | None:
    """Journal one `observed` line: the existing timer `rule_id` just ran its action.

    Only for rules registered with `existing=True` (the six timers that already run); every other rule goes through
    `evaluate`. It decides nothing, delivers nothing and touches no counter, so it changes no behaviour of the timer.
    Mode `off` writes nothing and returns None. Raises ProactiveError for an unknown or non-existing rule or a bad key.
    """
    rule = registry.get(rule_id)
    if rule is None or not rule.existing:
        raise ProactiveError(f"{rule_id!r} is not an existing timer")
    key = _check_key(key)
    if config.mode == MODE_OFF:
        return None
    result = Decision(rule.id, rule.klass, OBSERVED, "timer_ran", key)
    append_journal(state_dir, now, result)
    return result


def observe_run(state_dir: Path | str, rule_id: str, key: str | None = None, *, now: datetime | float | None = None,
                environ: Mapping[str, str] | None = None) -> None:
    """What a timer calls after its action: `observe` with the configured mode and the default register.

    `now` may be a datetime or an epoch (what the timers hold); `key` defaults to the local day, so a timer that
    runs several times a day still adds one clear line per run, never a growing key space.
    Never raises: a timer must not change or fail because of the journal (the reason is logged, without content).
    """
    try:
        if now is None:
            moment = datetime.now()
        elif isinstance(now, datetime):
            moment = now
        else:
            moment = datetime.fromtimestamp(float(now))
        observe(default_registry(), rule_id, key if key is not None else moment.date().isoformat(),
                state_dir=state_dir, config=load_config(state_dir, environ), now=moment)
    except Exception as exc:  # noqa: BLE001 - observation is best effort by contract
        log.warning("proactive observation of %s skipped (%s)", str(rule_id)[:48], type(exc).__name__)
