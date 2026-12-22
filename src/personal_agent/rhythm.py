"""The day's rhythm after the morning brief: a midday and an evening update, a weekly review.

All three are off by default (one brief a day is the rule; more messages are opt-in):
PA_RHYTHM_MIDDAY and PA_RHYTHM_EVENING take HH:MM, PA_RHYTHM_WEEKLY takes a weekday and a
time ("fri 16:30"). They belong to the `brief` module.

An update is counts only, built without a model from the mail cache and the task board:
what came in since the last message, what is still unread and needs a person
(deadline/legal, complaint, request), how the background tasks went, and any mailbox
problem. The weekly review counts the week by category and how many requests were
answered: numbers about the process, never about a person.

Each slot is sent at most once per day (the weekly once per week), within
GRACE_S after its time; state_dir/rhythm.json records what went out, so a restart
never repeats a message and a server that was down does not send a stale one.

An update that no channel took (a channel down, the 10-minute budget used up) is not
lost: its marker is taken back and the slot is tried again after RETRY_AFTER_S, at most
MAX_TRIES times and only inside the grace window. The attempt counter lives in this
process: a restart starts counting again, the window still ends the tries. After the
last failed try one info notice per day says so; the slot is then not sent again.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Callable

from .mailtriage import category_counts, classify, health_notes, label
from .statefiles import persist_or_warn, read_private_json

if TYPE_CHECKING:
    from .config import Config
    from .notify import Notifier

log = logging.getLogger(__name__)

STATE_FILE = "rhythm.json"
STATE_VERSION = 1
GRACE_S = 60 * 60
MAX_TRIES = 3
# As the brief. Kind "brief" has no key window and no budget in the notifier, so nothing swallows a retry.
RETRY_AFTER_S = 5 * 60
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
NEEDS_PERSON = ("call", "deadline", "complaint", "request")

TEXTS = {
    "en": {"midday": "Midday update", "evening": "Evening update", "weekly": "Weekly review, week {week}",
           "new": "Mail since {since}: {n} new", "open": "Still unread and waiting for you: {items}",
           "nothing_open": "Nothing unread that needs you", "tasks": "Background tasks: {done} done, {failed} failed, "
           "{running} running, {queued} queued", "check": "Check: {note}",
           "week_mail": "Mail this week: {n} ({items})", "answered": "Requests answered: {a} of {n}"},
    "de": {"midday": "Mittags-Update", "evening": "Abend-Update", "weekly": "Wochenrückblick, KW {week}",
           "new": "Mail seit {since}: {n} neu", "open": "Noch ungelesen und für dich: {items}",
           "nothing_open": "Nichts Ungelesenes, das dich braucht", "tasks": "Hintergrund-Aufgaben: {done} fertig, "
           "{failed} fehlgeschlagen, {running} laufen, {queued} wartend", "check": "Prüfen: {note}",
           "week_mail": "Mail diese Woche: {n} ({items})", "answered": "Anfragen beantwortet: {a} von {n}"},
}


def parse_slot_time(raw: str | None) -> tuple[int, int] | None:
    """HH:MM -> (hour, minute); None for unset or empty. Raises ValueError otherwise."""
    if raw is None or not raw.strip():
        return None
    hour, _, minute = raw.strip().partition(":")
    h, m = int(hour), int(minute)
    if not (0 <= h <= 23 and 0 <= m <= 59) or len(minute) != 2:
        raise ValueError("expected HH:MM")
    return h, m


def parse_weekly(raw: str | None) -> tuple[int, int, int] | None:
    """'fri 16:30' -> (weekday 0-6, hour, minute); None for unset or empty. Raises ValueError otherwise."""
    if raw is None or not raw.strip():
        return None
    day, _, clock = raw.strip().lower().partition(" ")
    if day[:3] not in WEEKDAYS:
        raise ValueError("expected a weekday such as 'fri 16:30'")
    slot = parse_slot_time(clock)
    if slot is None:
        raise ValueError("expected a weekday and HH:MM")
    return WEEKDAYS.index(day[:3]), slot[0], slot[1]


@dataclass(frozen=True)
class Snapshot:
    """What an update is built from (tests build it directly)."""
    mails: list            # MessageMeta of the cached window
    health: list[str]      # health notes
    tasks: dict[str, int]  # task board counts by status
    proactive: str = ""    # count line: notices the agent held back by its daily limit (P1b); "" when none


def take_snapshot(config: "Config", now: float) -> Snapshot:
    mails: list = []
    health: list[str] = []
    if config.mail_config is not None:
        try:
            from .mail import MailCache

            view = MailCache(config.state_dir).load()
            mails = view.messages()
            health = health_notes(view, now, config.language)
        except Exception as exc:  # noqa: BLE001 - an update never fails because of mail
            log.warning("rhythm: mail cache unreadable (%s)", type(exc).__name__)
    tasks: dict[str, int] = {}
    if config.tasks_enabled:
        try:
            from .tasks import TaskBoard

            tasks = TaskBoard(config.state_dir).counts()
        except Exception as exc:  # noqa: BLE001
            log.warning("rhythm: task board unreadable (%s)", type(exc).__name__)
    from . import proactive  # held_back_summary never raises

    held_back = proactive.held_back_summary(config.state_dir, datetime.fromtimestamp(now), config.language)
    return Snapshot(mails, health, tasks, held_back)


def _items(counts: list[tuple[str, int]], language: str) -> str:
    return ", ".join(f"{label(c, language)} {n}" for c, n in counts)


def update_lines(snap: Snapshot, since: float, since_text: str, language: str = "en") -> list[str]:
    t = TEXTS.get(language, TEXTS["en"])
    new = [m for m in snap.mails if m.date is not None and m.date > since]
    counts = category_counts((m.subject, m.is_list, m.is_auto) for m in new)
    line = t["new"].format(since=since_text, n=len(new))
    lines = [line + (f" ({_items(counts, language)})" if counts else "")]
    waiting = [m for m in snap.mails if not m.seen
               and classify(m.subject, is_list=m.is_list, is_auto=m.is_auto) in NEEDS_PERSON]
    open_counts = category_counts((m.subject, m.is_list, m.is_auto) for m in waiting)
    lines.append(t["open"].format(items=_items(open_counts, language)) if open_counts else t["nothing_open"])
    if snap.tasks:
        lines.append(t["tasks"].format(done=snap.tasks.get("done", 0), failed=snap.tasks.get("failed", 0),
                                       running=snap.tasks.get("running", 0), queued=snap.tasks.get("queued", 0)))
    lines += [t["check"].format(note=note) for note in snap.health]
    return lines


def weekly_lines(snap: Snapshot, week_start: float, language: str = "en") -> list[str]:
    t = TEXTS.get(language, TEXTS["en"])
    week = [m for m in snap.mails if m.date is not None and m.date >= week_start]
    counts = category_counts((m.subject, m.is_list, m.is_auto) for m in week)
    lines = [t["week_mail"].format(n=len(week), items=_items(counts, language) or "-")]
    requests = [m for m in week if classify(m.subject, is_list=m.is_list, is_auto=m.is_auto) == "request"]
    if requests:
        lines.append(t["answered"].format(a=sum(1 for m in requests if m.answered), n=len(requests)))
    if snap.tasks:
        lines.append(t["tasks"].format(done=snap.tasks.get("done", 0), failed=snap.tasks.get("failed", 0),
                                       running=snap.tasks.get("running", 0), queued=snap.tasks.get("queued", 0)))
    lines += [t["check"].format(note=note) for note in snap.health]
    return lines


def focus_evening_lines(config: "Config", now: float) -> list[str]:
    """The evening part of the focus lists (done today, still open, carry-over, how to review).

    Never creates the db. The evening is also when open focus items of today or earlier move to the next day
    (only the field "day", nothing is deleted) and when the day note lands in the vault (outputs/tag-<day>.md).
    """
    if "focus" not in getattr(config, "modules", ()):
        return []
    try:
        from .focus import DB_FILE, OWNER_ID, FocusService, FocusStore, Person

        if not (Path(config.state_dir) / DB_FILE).is_file():
            return []
        service = FocusService(FocusStore(config.state_dir, clock=lambda: now), Person(OWNER_ID), config.language)
        lines = service.evening_lines()
        # Name everything that waits for tomorrow, not only what this run moved: a retry of a failed update, or an
        # item added after "/übertrag", must not hide the items carried earlier today.
        service.carry_over()
        carried = service.waiting_for_tomorrow()
        if carried:
            lines.insert(len(lines) - 1, service.t["carried"].format(items=service._items_text(carried)))
        plan = service.plan_evening_line()   # steward V3: tomorrow's block; never raises
        if plan:
            lines.insert(len(lines) - 1, plan)
        _write_day_note(config, service, carried)
        return lines
    except Exception as exc:  # noqa: BLE001 - an update never fails because of the lists
        log.warning("rhythm: focus lists unreadable (%s)", type(exc).__name__)
        return []


def _write_day_note(config: "Config", service, carried: list) -> None:
    """The day note into the vault when one exists; never creates the vault, never fails the update."""
    try:
        from .vault import Vault

        vault = Vault(config.vault_path, config.language)
        if not vault.root.is_dir():
            return
        name, text = service.day_note(carried)
        vault.write_output(name, text)
    except Exception as exc:  # noqa: BLE001
        log.warning("rhythm: day note not written (%s)", type(exc).__name__)


class RhythmScheduler:
    """Ticks every 30 s next to the brief scheduler; sends each due slot once."""

    def __init__(self, config: "Config", notifier: "Notifier | None" = None, clock: Callable[[], float] = time.time,
                 snapshot: Callable[["Config", float], Snapshot] = take_snapshot) -> None:
        self.config = config
        self.clock = clock
        self._notifier = notifier
        self._snapshot = snapshot
        # Slots marked by this process. Newer than the file when its last write failed (C4-03): without this the
        # slot would stay due and go out again on every 30 s tick until the grace window ends.
        self._marked: dict[str, dict] = {}
        # Slots whose update no channel took: {"key", "tries", "next" (earliest new try)}. The grace window ends them.
        self._retry: dict[str, dict] = {}
        self._gave_up_day: str | None = None

    @property
    def active(self) -> bool:
        c = self.config
        return any((c.rhythm_midday, c.rhythm_evening, c.rhythm_weekly))

    def _state(self) -> dict:
        data = read_private_json(self.config.state_dir, STATE_FILE, 16 * 1024, STATE_VERSION, set_aside=True) or {}
        raw = data.get("sent")
        sent = {slot: entry for slot, entry in raw.items() if isinstance(entry, dict)} if isinstance(raw, dict) else {}
        sent.update(self._marked)
        return {"version": STATE_VERSION, "sent": sent}

    def _mark(self, state: dict, slot: str, key: str, now: float) -> None:
        entry = {"key": key, "at": now}
        state["sent"][slot] = entry
        self._marked[slot] = entry
        Path(self.config.state_dir).mkdir(parents=True, exist_ok=True)
        persist_or_warn(Path(self.config.state_dir), STATE_FILE, state,
                        what="rhythm slot marker is not kept: the same update may be sent again after a restart")

    def _last_message_at(self, state: dict, today: date) -> float:
        """The latest of: this morning's brief time, and any update already sent today."""
        start = datetime.combine(today, datetime.min.time()).timestamp()
        if self.config.brief_time is not None:
            h, m = self.config.brief_time
            start = datetime(today.year, today.month, today.day, h, m).timestamp()
        for entry in state["sent"].values():
            at = entry.get("at") if isinstance(entry, dict) else None
            if isinstance(at, (int, float)) and at >= start and str(entry.get("key", "")).endswith(today.isoformat()):
                start = max(start, float(at))
        return start

    def due(self) -> list[tuple[str, str, float]]:
        """(slot, key, scheduled) for every slot that is due now and not yet sent.

        A slot shortly before midnight keeps its hour of grace after midnight, so yesterday's slots count too.
        """
        now = self.clock()
        today = datetime.fromtimestamp(now).date()
        state = self._state()
        found: list[tuple[str, str, float]] = []
        for day in (today - timedelta(days=1), today):
            for slot, hm in (("midday", self.config.rhythm_midday), ("evening", self.config.rhythm_evening)):
                if hm is not None:
                    at = datetime(day.year, day.month, day.day, hm[0], hm[1]).timestamp()
                    found.append((slot, f"{slot}:{day.isoformat()}", at))
            weekly = self.config.rhythm_weekly
            if weekly is not None and day.weekday() == weekly[0]:
                at = datetime(day.year, day.month, day.day, weekly[1], weekly[2]).timestamp()
                year, week, _ = day.isocalendar()
                found.append(("weekly", f"weekly:{year}-W{week:02d}", at))
        return [(slot, key, at) for slot, key, at in found
                if at <= now < at + GRACE_S and state["sent"].get(slot, {}).get("key") != key
                and not self._waiting(slot, key, now)]

    def _waiting(self, slot: str, key: str, now: float) -> bool:
        """True while a failed update waits for its next try."""
        entry = self._retry.get(slot)
        return bool(entry and entry.get("key") == key and now < entry["next"])

    def _messenger(self) -> "Notifier":
        if self._notifier is None:
            from .notify import Notifier

            self._notifier = Notifier.from_config(self.config, run_thread=False)
        return self._notifier

    def tick(self) -> list[str]:
        """The slots sent on this tick."""
        if not self.active:
            return []
        sent: list[str] = []
        language = self.config.language
        t = TEXTS.get(language, TEXTS["en"])
        for slot, key, at in self.due():
            now = self.clock()
            today = datetime.fromtimestamp(at).date()   # the slot's own day: a retry may run after midnight
            state = self._state()
            snap = self._snapshot(self.config, now)
            if slot == "weekly":
                monday = today - timedelta(days=today.weekday())
                start = datetime.combine(monday, datetime.min.time()).timestamp()
                title = t["weekly"].format(week=today.isocalendar()[1])
                lines = weekly_lines(snap, start, language)
            else:
                since = self._last_message_at(state, today)
                title = f"{t[slot]} {datetime.fromtimestamp(at).strftime('%H:%M')}"
                lines = update_lines(snap, since, datetime.fromtimestamp(since).strftime("%H:%M"), language)
                if slot == "evening":
                    day_end = datetime.combine(today + timedelta(days=1), datetime.min.time()).timestamp() - 1
                    lines += focus_evening_lines(self.config, min(now, day_end))
                    if snap.proactive:
                        lines.extend(snap.proactive.split("\n"))
            # Marked before sending: a crash mid-send must not repeat the message on restart.
            self._mark(state, slot, key, now)
            if self._deliver(slot, key, title, lines):
                self._retry.pop(slot, None)
                sent.append(slot)
                from . import proactive  # P0b: the update went out; one journal line per slot, never raises

                proactive.observe_run(self.config.state_dir, "existing.rhythm", f"{today.isoformat()}.{slot}", now=now)
                if slot == "evening":
                    proactive.clear_collected(self.config.state_dir, now)  # listed in this update: nothing waits twice
                continue
            tries = self._tries(slot, key) + 1
            if tries < MAX_TRIES:
                # Nothing took the update: take the marker back so the slot is due again after the pause.
                self._retry[slot] = {"key": key, "tries": tries, "next": now + RETRY_AFTER_S}
                self._unmark(state, slot)
                log.warning("rhythm %s: not delivered (try %d of %d), next try in %d min", slot, tries, MAX_TRIES,
                            RETRY_AFTER_S // 60)
            else:
                # The marker stays: the slot is not sent again. One notice per day says so.
                self._retry.pop(slot, None)
                log.warning("rhythm %s: not delivered after %d tries, given up", slot, MAX_TRIES)
                self._note_gave_up(today)
        return sent

    def _deliver(self, slot: str, key: str, title: str, lines: list[str]) -> bool:
        """True when a channel took the update. strict: a channel named by the route that is not ready, or
        the 10-minute budget, reads False. need_all=False: a second channel that is down must not make the
        working one repeat the update."""
        from .notify import rhythm_notice

        try:
            return bool(self._messenger().send_now("brief", rhythm_notice(title, lines), key=key, strict=True,
                                                   need_all=False))
        except Exception as exc:  # noqa: BLE001 - one failed update never stops the loop
            log.warning("rhythm %s failed: %s", slot, type(exc).__name__)
            return False

    def _tries(self, slot: str, key: str) -> int:
        entry = self._retry.get(slot)
        return int(entry["tries"]) if entry and entry.get("key") == key else 0

    def _unmark(self, state: dict, slot: str) -> None:
        state["sent"].pop(slot, None)
        self._marked.pop(slot, None)
        persist_or_warn(Path(self.config.state_dir), STATE_FILE, state,
                        what="rhythm retry is not kept: a failed update is not tried again")

    def _note_gave_up(self, today: date) -> None:
        """One info notice per day when an update could not be delivered at all."""
        day = today.isoformat()
        if self._gave_up_day == day:
            return
        self._gave_up_day = day
        try:
            from .notify import info_notice

            self._messenger().send("info", info_notice("rhythm_gave_up", self.config.language), key="rhythm_gave_up")
        except Exception as exc:  # noqa: BLE001 - the notice is best effort
            log.warning("rhythm: give-up notice failed: %s", type(exc).__name__)


__all__ = ["RhythmScheduler", "Snapshot", "parse_slot_time", "parse_weekly", "update_lines", "weekly_lines"]
