"""Signs of life (AOS-PA-06): the beat that `serve` writes, and the check that runs outside it.

A service cannot report its own death, so there are two parts:

- `beat` writes state/run/alive.json (time, pid, agent version, build = git describe of the code; 0600, atomic). `serve` calls it from
  its session-watch loop once a minute, so a server that still answers /healthz but whose loop hangs
  stops beating.
- `run_check` (`personal-agent watch check`, every 5 minutes from cron or a timer) looks at /healthz
  on the local port (and the web port when PA_WEB=on), the age of alive.json, the age of the newest
  backup and the last restore probe, and, once a job has left a mark, the age of the last morning
  brief, of the rhythm updates and of the daily metrics line (C4-16: a job that silently stopped
  must not wait for the owner to miss its message). It sends an alert only when the state changes (fine -> trouble,
  trouble -> other trouble, trouble -> fine; a further thread, slot, file or setting of a known kind of
  trouble counts as other trouble) and at most one reminder every 6 hours. The state lives in state/watch.json;
  while that file cannot be written (full disk) a substitute mark in the user's runtime folder keeps the notice
  from going out again every round.
- Only backups in the standard place (`backups` in the state folder) are checked, not those made with `--dir`.
- Saved settings that no longer pass are left out at the start (settings.load_config); the check names their keys.
- The background threads of `serve` (brief, rhythm, trash clock, proactive clock, mail check) mark every round with
  `tick_mark`; `beat` copies the marks into alive.json (`ticks`), and the check names a thread that has not come
  round for 30 minutes or three of its intervals (O-01: the beat comes from the session-watch loop, so a dead
  thread beside it would not stop the beat).
- The check also measures the volume of the state folder and names it once less than 1 GiB or 5 % is free (O-07).
- A state file that was unreadable or came from a newer version is set aside next to itself (`<name>.corrupt-<epoch>`,
  `<name>.v<N>-<epoch>`); the check names such a file for a week, so the loss does not stay unseen (O-06b).

Texts are fixed sentences without paths or contents. When no alert channel is ready or delivery
fails, the check exits 2 and keeps the old state, so the next run tries again and the job's own
report shows the failure.
"""

from __future__ import annotations

import hashlib
import http.client
import logging
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Iterable

from . import __version__, agent_decisions
from .notify_stats import NotifyStats, loss_counts
from .statefiles import aside_files, read_private_json, remove_private, write_private_json

if TYPE_CHECKING:
    from .config import Config
    from .notify import Notifier

log = logging.getLogger(__name__)

ALIVE_FILE = "alive.json"
WATCH_FILE = "watch.json"
JOBS_FILE = "jobs.json"  # in run/: since when the check has seen each daily job switched on and running
VERSION = 1
ALIVE_MAX_S = 300
BACKUP_MAX_H = 30.0
REMIND_S = 6 * 3600
PROBE_MAX_DAYS = 8  # the restore probe runs weekly
HTTP_TIMEOUT_S = 5.0
HEALTH_RETRY_S = 10.0  # silent ports are asked once more after one shared wait (restart ~4 s; unit limit 60 s)
BRIEF_MAX_H = 36.0  # the brief is daily: a day and a half without a new one is a stopped job
RHYTHM_DAILY_MAX_H = 36.0  # midday and evening updates are daily
RHYTHM_WEEKLY_MAX_H = 8 * 24.0  # the weekly review comes once a week
METRICS_MAX_H = 36.0  # one metrics line per day (metrics.SNAPSHOT_HOUR)
TICK_LATE_MIN_S = 1800  # a brief with a model polish or an API run takes minutes, so a tick is late only after 30 min
TICK_LATE_FACTOR = 3  # ... or three of its own intervals, whichever is longer
_TICK_NAME = re.compile(r"[a-z][a-z0-9-]{0,30}")  # the fixed thread names of serve; anything else is not reported
_TICK_NAMES_MAX = 16
DISK_MIN_FREE_BYTES = 1 << 30  # O-07: a full disk makes every state write fail quietly, so warn below 1 GiB ...
DISK_MIN_FREE_PERCENT = 5.0  # ... or below 5 % of the volume, whichever comes first
ASIDE_WINDOW_DAYS = 7  # O-06b: a set-aside state file is news for a week, then it stays for a look without an alarm
_ASIDE_SHOWN = 4  # names in the text; more are counted
_ITEMS_MAX = 40  # names per finding that watch.json remembers
_ASIDE_BASE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,39}")  # the state files' own names; anything else shows as "?"
ORDER = ("health", "web", "alive", "ticks", "login", "disk", "aside", "settings", "backup", "probe", "brief", "rhythm",
         "metrics", "journal")
# the thread of serve that does each daily job (server.py); the check only expects a job whose thread runs
_JOB_THREADS = {"brief": "morning-brief", "midday": "rhythm", "evening": "rhythm", "weekly": "rhythm"}

TEXTS = {
    "en": {
        "trouble": "Personal agent needs a look: {items}",
        "still": "Personal agent, still: {items} (for {minutes} min)",
        "fine": "Personal agent is fine again (was: {items}; {minutes} min)",
        "health": "not answering on its local port",
        "web": "web app not answering",
        "alive": "no sign of life for {minutes} min",
        "alive_never": "no sign of life yet",
        "ticks": "background jobs stopped coming round: {items}",
        "login": "Claude login refused for {age}: background tasks, briefs and chat fail until it is renewed",
        "disk": "disk nearly full: only {free} free, saving state and backups will fail",
        "aside": "state file set aside as unusable: {items} (latest {age} ago); its content is kept next to it, "
                 "look at it before it is cleaned up",
        "settings": "saved settings no longer pass the checks and are not in use: {items}",
        "decimal": ".",
        "backup": "newest backup is {hours} h old",
        "backup_bad": "last backup is incomplete or failed its check",
        "backup_unknown": "newest backup has no recorded check",
        "backup_gone": "all backups are gone",
        "probe": "last restore test failed",
        "probe_old": "last restore test is {days} days old",
        "brief": "last brief is {age} old",
        "rhythm": "rhythm updates stopped: {items}",
        "metrics": "daily metrics line is {age} old",
        "journal": "{n} own actions of the assistant were begun and never closed",
        "journal_bad": "the assistant's decision journal cannot be read",
        "slot_midday": "midday", "slot_evening": "evening", "slot_weekly": "weekly",
        "hint": "Delivery today: {items}",
        "hint_lost": "{n} {kind} not delivered",
        "hint_unrouted": "{n} {kind} without any channel",
        "age_min": "{n} min", "age_h": "{n} h", "age_d": "{n} days",
        "label_health": "local port", "label_web": "web app", "label_alive": "sign of life",
        "label_ticks": "background jobs", "label_login": "Claude login", "label_disk": "disk space",
        "label_aside": "set-aside state files", "label_settings": "saved settings", "label_backup": "backup age",
        "label_probe": "restore test", "label_brief": "brief", "label_rhythm": "rhythm updates", "label_metrics": "metrics line",
        "label_journal": "decision journal",
    },
    "de": {
        "trouble": "Personal Agent braucht einen Blick: {items}",
        "still": "Personal Agent, weiterhin: {items} (seit {minutes} min)",
        "fine": "Personal Agent läuft wieder normal (war: {items}; {minutes} min)",
        "health": "antwortet nicht auf seinem lokalen Port",
        "web": "Web-App antwortet nicht",
        "alive": "kein Lebenszeichen seit {minutes} min",
        "alive_never": "noch kein Lebenszeichen",
        "ticks": "Hintergrund-Aufgaben melden sich nicht mehr: {items}",
        "login": "Claude-Login seit {age} abgelehnt: Hintergrundaufgaben, Briefe und Chat scheitern, bis er erneuert ist",
        "disk": "Festplatte fast voll: nur noch {free} frei, Speichern und Sicherungen scheitern",
        "aside": "Zustandsdatei als unbrauchbar beiseitegelegt: {items} (zuletzt vor {age}); der Inhalt liegt daneben, "
                 "vor dem Aufräumen ansehen",
        "settings": "gespeicherte Einstellungen bestehen die Prüfung nicht mehr und gelten nicht: {items}",
        "decimal": ",",
        "backup": "neueste Sicherung ist {hours} h alt",
        "backup_bad": "letzte Sicherung ist unvollständig oder hat die Prüfung nicht bestanden",
        "backup_unknown": "neueste Sicherung hat kein Prüfergebnis",
        "backup_gone": "alle Sicherungen sind verschwunden",
        "probe": "letzte Wiederherstellungsprobe fehlgeschlagen",
        "probe_old": "letzte Wiederherstellungsprobe ist {days} Tage alt",
        "brief": "letzter Brief ist {age} alt",
        "rhythm": "Rhythmus-Meldungen sind ausgeblieben: {items}",
        "metrics": "Tageszeile der Messwerte ist {age} alt",
        "journal": "Eigene Aktionen des Assistenten begonnen, aber nie abgeschlossen: {n}",
        "journal_bad": "Entscheidungsjournal des Assistenten ist nicht lesbar",
        "slot_midday": "Mittag", "slot_evening": "Abend", "slot_weekly": "Woche",
        "hint": "Zustellung heute: {items}",
        "hint_lost": "{n} {kind} nicht zugestellt",
        "hint_unrouted": "{n} {kind} ohne Kanal",
        "age_min": "{n} min", "age_h": "{n} h", "age_d": "{n} Tage",
        "label_health": "lokaler Port", "label_web": "Web-App", "label_alive": "Lebenszeichen",
        "label_ticks": "Hintergrund-Aufgaben", "label_login": "Claude-Login", "label_disk": "Plattenplatz",
        "label_aside": "beiseitegelegte Zustandsdateien", "label_settings": "gespeicherte Einstellungen",
        "label_backup": "Alter der Sicherung",
        "label_probe": "Wiederherstellungsprobe", "label_brief": "Brief", "label_rhythm": "Rhythmus-Meldungen", "label_metrics": "Messwerte-Zeile",
        "label_journal": "Entscheidungsjournal",
    },
}


_BUILD_RE = re.compile(r"[A-Za-z0-9._/+-]{1,80}")
_builds: dict[str, str | None] = {}


def build_id(repo: Path | None = None) -> str | None:
    """`git describe --tags --always` of the code checkout (e.g. v1.2.0), or None when this is no git checkout.

    Asked once per process and folder: serve restarts after an update, so the answer is always the running code's.
    """
    repo = Path(__file__).resolve().parents[2] if repo is None else Path(repo)
    key = str(repo)
    if key not in _builds:
        found = None
        if (repo / ".git").exists():
            try:
                done = subprocess.run(["git", "-C", key, "describe", "--tags", "--always"], capture_output=True, text=True,
                                      timeout=5, stdin=subprocess.DEVNULL, check=False)
                text = done.stdout.strip()
                found = text if done.returncode == 0 and _BUILD_RE.fullmatch(text) else None
            except (OSError, subprocess.SubprocessError):
                found = None
        _builds[key] = found
    return _builds[key]


_TICKS: dict[str, tuple[float, int]] = {}  # thread name -> (last round, its interval in seconds), this process only
_TICKS_LOCK = threading.Lock()


def tick_mark(name: str, every_s: float, *, now: float | None = None) -> None:
    """A background thread of serve says it came round (O-01). Never raises.

    The beat copies the marks into alive.json. Without them the file only proves that the session-watch loop lives:
    the brief, rhythm, trash, proactive and mail-check threads could all be dead and the beat would go on.
    """
    try:
        stamp = time.time() if now is None else float(now)
        every = max(1, int(every_s))
    except (TypeError, ValueError, OverflowError):
        return
    with _TICKS_LOCK:
        if name in _TICKS or len(_TICKS) < _TICK_NAMES_MAX:
            _TICKS[name] = (stamp, every)


def beat(state_dir: Path, *, now: float | None = None) -> bool:
    """Write state/run/alive.json. Never raises; False when it could not be written."""
    run = Path(state_dir) / "run"
    try:
        run.mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError as exc:
        log.warning("sign of life: run folder unavailable (%s)", type(exc).__name__)
        return False
    payload = {"version": VERSION, "time": round(time.time() if now is None else now), "pid": os.getpid(),
               "agent": __version__}
    build = build_id()
    if build:
        payload["build"] = build
    with _TICKS_LOCK:
        ticks = {name: {"time": round(at), "every": every} for name, (at, every) in _TICKS.items()}
    if ticks:
        payload["ticks"] = ticks
    return write_private_json(run, ALIVE_FILE, payload, prefix=".alive-")


def read_alive(state_dir: Path) -> dict | None:
    data = read_private_json(Path(state_dir) / "run", ALIVE_FILE, 4096, VERSION)
    # _stamp: a broken number (an integer beyond every date) reads as no mark; the arithmetic on it would raise.
    return data if data is not None and isinstance(data.get("time"), int) and _stamp(data["time"]) else None


def _loopback(host: str) -> str:
    host = {"localhost": "127.0.0.1", "0.0.0.0": "127.0.0.1", "::": "::1", "": "127.0.0.1"}.get(host, host)
    return f"[{host}]" if ":" in host else host


def http_ok(url: str, timeout_s: float = HTTP_TIMEOUT_S) -> bool:
    """True when url answers 200 within the time limit (no proxies, no redirects followed).

    Something on the port that does not speak HTTP is a silent port as well, never an error of the check.
    """
    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):  # noqa: ANN002, ANN003
            return None

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    try:
        with opener.open(url, timeout=timeout_s) as response:
            return response.status == 200
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError):
        return False


@dataclass(frozen=True)
class Finding:
    key: str
    text: str
    items: tuple[str, ...] = ()  # the names behind a finding that covers several things (threads, slots, files, keys)


def findings(config: "Config", *, now: float, fetch: Callable[[str], bool] = http_ok,
             alive_max_s: int = ALIVE_MAX_S, backup_max_h: float = BACKUP_MAX_H,
             sleep: Callable[[float], None] = time.sleep) -> list[Finding]:
    """What is wrong right now, in a fixed order; an empty list means everything is fine."""
    from .backup import backup_dir, read_probe

    t = TEXTS.get(config.language, TEXTS["en"])
    found: list[Finding] = []
    host = _loopback(config.bind_host)
    ports = [("health", f"http://{host}:{config.port}/healthz")]
    if config.web_enabled:
        ports.append(("web", f"http://127.0.0.1:{config.web_port}/healthz"))
    silent = [(key, url) for key, url in ports if not fetch(url)]
    if silent and HEALTH_RETRY_S > 0:
        # one shared wait, then only the silent ports again: a restart that falls on a round is no alarm,
        # and two hanging ports stay within 2 x 5 s + 10 s + 2 x 5 s under the unit's 60 s (review 02.12.)
        sleep(HEALTH_RETRY_S)
        silent = [(key, url) for key, url in silent if not fetch(url)]
    found.extend(Finding(key, t[key]) for key, _ in silent)
    alive = read_alive(config.state_dir)
    if alive is None:
        found.append(Finding("alive", t["alive_never"]))
    elif now - alive["time"] > alive_max_s:
        found.append(Finding("alive", t["alive"].format(minutes=int((now - alive["time"]) // 60))))
    else:  # a stale sign of life already says everything; the thread marks only matter while the beat itself runs
        found.extend(_tick_findings(alive, now, t))
    found.extend(_login_findings(config, now, t))
    found.extend(_disk_findings(config, t))
    found.extend(_aside_findings(config, now, t))
    found.extend(_settings_findings(config, t))
    target = backup_dir(config.state_dir)
    state, made = backup_state(target, now=now, max_h=backup_max_h)
    if state == "old":
        hours = backup_max_h + 1 if made is None else (now - made) / 3600
        found.append(Finding("backup", t["backup"].format(hours=int(hours))))
    elif state in ("bad", "gone", "unknown"):
        found.append(Finding("backup", t["backup_" + state]))
    probe = read_probe(target)
    if probe is not None:  # only once a probe job exists
        if probe.get("ok") is False:
            found.append(Finding("probe", t["probe"]))
        elif now - probe["time"] > PROBE_MAX_DAYS * 86400:  # the weekly probe stopped running (audit F11)
            found.append(Finding("probe", t["probe_old"].format(days=int((now - probe["time"]) // 86400))))
    found.extend(_job_findings(config, alive, now, t))
    found.extend(_journal_findings(config, now, t))
    return found


def backup_state(target: Path, *, now: float, max_h: float = BACKUP_MAX_H) -> tuple[str, float | None]:
    """(state, time of the newest archive) of the backup folder: the one judgement for the check and the System screen.

    "none": no backup job yet (a fresh install is not "in trouble"); "bad": the last run failed or its archive did
    not pass (a bad archive is no fresh backup); "gone": a run is on record but no archive is left; "unknown":
    the newest archive has no record of its own (created.json is missing, broken or names another one); "old"; "ok".
    """
    from .backup import archive_time, list_backups, read_created

    archives = list_backups(target)
    created = read_created(target)
    made: float | None = None
    if archives:
        try:
            made = archive_time(archives[-1])
        except OSError:
            made = None
    if created is not None and created.get("ok") is False:
        return "bad", made
    if not archives:
        return ("none" if created is None else "gone"), None
    if created is None or created.get("archive") != archives[-1].name:
        return "unknown", made
    return ("old" if made is None or (now - made) / 3600 > max_h else "ok"), made


def _age(seconds: float, t: dict) -> str:
    hours = int(seconds // 3600)
    return t["age_d"].format(n=hours // 24) if hours >= 48 else t["age_h"].format(n=hours)


def _stamp(value: object) -> float | None:
    """A usable time stamp from a state file, else None (a missing or broken mark is no trouble here)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not value > 0:
        return None
    try:
        return float(value)
    except OverflowError:  # an integer beyond every date
        return None


def _tick_findings(alive: dict, now: float, t: dict) -> list[Finding]:
    """Background threads that stopped coming round (O-01), named with the time since their last round.

    A thread is late after 30 minutes or three of its own intervals, whichever is longer: a brief with a model
    polish takes minutes and must not alarm. An alive.json without `ticks` (written by an older build) and
    entries that are not well formed are ignored, so a broken file is never a false alarm. Names are checked against
    the fixed thread-name pattern, so nothing but known words and ages reaches the message.
    """
    ticks = alive.get("ticks")
    if not isinstance(ticks, dict):
        return []
    late, names = [], []
    for name in sorted(ticks, key=str)[:_TICK_NAMES_MAX]:
        entry = ticks[name]
        if not isinstance(name, str) or not _TICK_NAME.fullmatch(name) or not isinstance(entry, dict):
            continue
        at, every = _stamp(entry.get("time")), _stamp(entry.get("every"))
        if at is not None and every is not None and now - at > max(TICK_LATE_MIN_S, TICK_LATE_FACTOR * every):
            late.append(f"{name} {_tick_age(now - at, t)}")
            names.append(name)
    return [Finding("ticks", t["ticks"].format(items=", ".join(late)), tuple(names))] if late else []


def _tick_age(seconds: float, t: dict) -> str:
    return t["age_min"].format(n=int(seconds // 60)) if seconds < 7200 else _age(seconds, t)


def _login_findings(config: "Config", now: float, t: dict) -> list[Finding]:
    """A Claude login that every background turn is refused for (O-02).

    quota.note_login keeps a mark that the next turn which goes through removes again, so the finding clears
    itself once the login is renewed. A subscription that is used up is deliberately no finding: it heals itself
    and the reset time is known. The text carries a fixed sentence and an age, never the error text of a turn.
    """
    from .quota import read_login

    mark = read_login(config.state_dir)
    if mark is None:
        return []
    return [Finding("login", t["login"].format(age=_tick_age(max(0.0, now - mark["since"]), t)))]


def _disk_usage(path: Path) -> tuple[int, int, int]:
    """(total, used, free) of the volume that holds path; a seam for the tests."""
    return tuple(shutil.disk_usage(path))  # type: ignore[return-value]


def _size_text(free: int, t: dict) -> str:
    """Free space in MB below one GB, else in GB with one decimal; the decimal sign follows the language."""
    text = f"{free >> 20} MB" if free < 1 << 30 else f"{free / (1 << 30):.1f} GB"
    return text.replace(".", t["decimal"])


def _disk_findings(config: "Config", t: dict) -> list[Finding]:
    """The volume of the state folder is nearly full (O-07).

    `write_private_json` and the backup only log when the disk is full, so nobody would notice until a brief or a
    backup went missing. The state folder may not exist yet on a fresh install: the nearest existing parent is
    measured, because it sits on the same volume. A volume that cannot be measured is no trouble here (the other
    findings still run), and the text carries only a size, never a path. The vault and the backup target can lie on
    other volumes; those are not measured.
    """
    path = Path(config.state_dir)
    while not path.exists() and path != path.parent:
        path = path.parent
    try:
        total, _used, free = _disk_usage(path)
    except (OSError, ValueError, TypeError):
        log.debug("watch: disk usage not readable")
        return []
    if not isinstance(total, int) or not isinstance(free, int) or total <= 0 or free < 0:
        return []
    if free < DISK_MIN_FREE_BYTES or free * 100 < total * DISK_MIN_FREE_PERCENT:
        return [Finding("disk", t["disk"].format(free=_size_text(free, t)))]
    return []


def _aside_findings(config: "Config", now: float, t: dict) -> list[Finding]:
    """State files that were set aside as unusable lately (O-06b).

    `read_private_json(set_aside=True)` and the task board move an unreadable or too-new state file next to itself
    instead of overwriting it (O-06), and the program then runs as if it were empty. Nothing else would tell the owner
    that something was lost, so the check names the file for ASIDE_WINDOW_DAYS days after the newest set-aside.
    Older files stay in the folder for a look but raise no alarm, so the finding ends by itself and the end is
    announced. The state folder itself and its web folder (settings.json) are listed; the text carries the names of the
    state files and an age, never a path or a content.
    """
    from .settings import settings_dir

    found = aside_files(Path(config.state_dir)) + aside_files(settings_dir(config.state_dir))
    names: list[str] = []
    latest = 0
    for stamp, path in found:
        if now - stamp > ASIDE_WINDOW_DAYS * 86400:
            continue
        base = path.name.rsplit(".", 1)[0]
        names.append(base if _ASIDE_BASE.fullmatch(base) else "?")
        latest = max(latest, stamp)
    if not names:
        return []
    unique = sorted(set(names))
    return [Finding("aside", t["aside"].format(items=_shown(unique), age=_tick_age(max(0.0, now - latest), t)),
                    tuple(unique))]


def _journal_findings(config: "Config", now: float, t: dict) -> list[Finding]:
    """An action the assistant wrote down before it started and never closed (agent_decisions.py)."""
    from .focus import DB_FILE

    try:
        stuck = agent_decisions.stuck(Path(config.state_dir) / DB_FILE, now)
    except sqlite3.Error as exc:
        if "locked" in str(exc) or "busy" in str(exc):  # someone is writing right now: the next round looks again
            log.info("watch: decision journal busy, skipped this round")
            return []
        return [Finding("journal", t["journal_bad"])]
    return [Finding("journal", t["journal"].format(n=stuck))] if stuck else []


def _shown(names: "list[str] | tuple[str, ...]") -> str:
    """The first names of a list, the rest as a number."""
    return ", ".join(names[:_ASIDE_SHOWN]) + (f" +{len(names) - _ASIDE_SHOWN}" if len(names) > _ASIDE_SHOWN else "")


def _settings_findings(config: "Config", t: dict) -> list[Finding]:
    """Saved settings that settings.load_config left out: the agent runs, but not the way the app shows it.

    Without this a dropped brief time would also silence the check of the brief. Key names only, never a value.
    """
    names = tuple(config.settings_dropped)
    return [Finding("settings", t["settings"].format(items=_shown(names)), names)] if names else []


def _active_jobs(config: "Config", alive: dict | None, now: float) -> dict[str, float]:
    """The daily jobs that ought to run (brief and rhythm slots) and since when, as far as the check has seen it.

    A setting saved in the app reaches `serve` only with its next start, so a job counts once its thread is in
    alive.json. The time is kept in run/jobs.json: a job that was off for a while starts with a fresh limit instead
    of the age of its old mark. 0 means "no such record": the job was on before the check began to keep them, or the
    record could not be written, and then the mark alone decides. In the first minute after a start alive.json has
    no or only some thread marks: a job on record stays expected with its time, a job that is not waits for its
    thread. Without thread marks nothing is recorded, and without a record either (an older build) every
    switched-on job is expected.
    """
    on = [job for job, value in (("brief", config.brief_time), ("midday", config.rhythm_midday),
                                 ("evening", config.rhythm_evening), ("weekly", config.rhythm_weekly)) if value]
    run = Path(config.state_dir) / "run"
    saved = read_private_json(run, JOBS_FILE, 4096, VERSION)
    since = saved.get("since") if saved is not None else None
    since = since if isinstance(since, dict) else {}
    known = {job: _stamp(at) or 0.0 for job, at in since.items() if job in _JOB_THREADS}
    ticks = alive.get("ticks") if alive is not None else None
    if not isinstance(ticks, dict) or not ticks:
        return {job: known.get(job, 0.0) for job in on if saved is None or job in known}
    running = [job for job in on if job in known or _JOB_THREADS[job] in ticks]
    active = {job: known.get(job, 0.0 if saved is None else round(now)) for job in running}
    if (saved is None or active != known) and not write_private_json(
            run, JOBS_FILE, {"version": VERSION, "since": active}, prefix=".jobs-"):
        return {job: known.get(job, 0.0) for job in running}
    return active


def _job_findings(config: "Config", alive: dict | None, now: float, t: dict) -> list[Finding]:
    """Jobs that ought to have run lately: the morning brief, the rhythm updates, the daily metrics line.

    Same rule as the restore probe: only a job that is switched on and has left a mark can be late, so a fresh
    install or an unconfigured job is no trouble. A job that was switched on again after its last mark gets the full
    limit from then on (_active_jobs). A rhythm slot is marked before it is sent, so this sees a stopped
    scheduler, not a failed delivery. Texts carry fixed words and ages only, never paths or contents.
    """
    found: list[Finding] = []
    active = _active_jobs(config, alive, now)
    if "brief" in active:
        from .brief import load_state

        state, _corrupt = load_state(config)
        last = _stamp(state.get("last_brief_at")) if state else None
        if last is not None and now - max(last, active["brief"]) > BRIEF_MAX_H * 3600:
            found.append(Finding("brief", t["brief"].format(age=_age(now - last, t))))
    slots = [(slot, limit) for slot, limit in (
        ("midday", RHYTHM_DAILY_MAX_H), ("evening", RHYTHM_DAILY_MAX_H),
        ("weekly", RHYTHM_WEEKLY_MAX_H)) if slot in active]
    if slots:
        from .rhythm import STATE_FILE, STATE_VERSION

        sent = (read_private_json(Path(config.state_dir), STATE_FILE, 16 * 1024, STATE_VERSION) or {}).get("sent")
        late, names = [], []
        for slot, limit_h in slots:
            entry = sent.get(slot) if isinstance(sent, dict) else None
            at = _stamp(entry.get("at")) if isinstance(entry, dict) else None
            if at is not None and now - max(at, active[slot]) > limit_h * 3600:
                late.append(f"{t['slot_' + slot]} {_age(now - at, t)}")
                names.append(slot)
        if late:
            found.append(Finding("rhythm", t["rhythm"].format(items=", ".join(late)), tuple(names)))
    from .metrics import read_metrics

    newest = read_metrics(config.state_dir, 1)
    stamp = _stamp(newest[-1].get("ts")) if newest else None
    if stamp is not None and now - stamp > METRICS_MAX_H * 3600:
        found.append(Finding("metrics", t["metrics"].format(age=_age(now - stamp, t))))
    return found


def status(config: "Config", *, now: float) -> dict:
    """What the System screen shows: the sign of life, the newest backup, the last restore test and whether the
    saved settings are in use.

    States, times and names of settings only, never paths or file names. Read only; unreadable files count as "none".
    A backup without a record of its check and a lost backup both show as "bad", the word the screen has for it.
    """
    from .backup import backup_dir, read_probe

    alive = read_alive(config.state_dir)
    if alive is None:
        agent = {"state": "never", "time": None, "build": None}
    else:
        build = alive.get("build")
        agent = {"state": "ok" if now - alive["time"] <= ALIVE_MAX_S else "stale", "time": alive["time"],
                 "build": build if isinstance(build, str) and _BUILD_RE.fullmatch(build) else None}
    target = backup_dir(config.state_dir)
    state, made = backup_state(target, now=now)
    backup: dict = {"state": "bad" if state in ("gone", "unknown") else state,
                    "time": None if made is None else round(made)}
    probe_data = read_probe(target)
    probe: dict = {"state": "none", "time": None}
    if probe_data is not None and isinstance(probe_data.get("time"), (int, float)):
        failed = probe_data.get("ok") is False
        old = now - probe_data["time"] > PROBE_MAX_DAYS * 86400
        probe = {"state": "failed" if failed else "old" if old else "ok", "time": round(probe_data["time"])}
    dropped = list(config.settings_dropped)
    return {"agent": agent, "backup": backup, "probe": probe,
            "settings": {"state": "dropped" if dropped else "ok", "dropped": dropped}}


def notice_hint(config: "Config", now: float, t: dict[str, str]) -> str | None:
    """ML-C: one clause about today's lost notices, or None. Never an alarm of its own: `run_check` only
    attaches it to a watcher line that goes out anyway. Reads numbers only; a broken counter file reads as none."""
    lost, unrouted = loss_counts(NotifyStats(config.state_dir, clock=lambda: now).today())
    parts = [t["hint_lost"].format(n=n, kind=kind) for kind, n in lost.items()]
    parts += [t["hint_unrouted"].format(n=n, kind=kind) for kind, n in unrouted.items()]
    return t["hint"].format(items=", ".join(parts)) if parts else None


def _spare_mark(state_dir: Path) -> tuple[Path, str] | None:
    """(folder, file name) of the substitute for watch.json in the user's runtime folder, or None without one.

    The runtime folder is a small memory disk of its own, so it still takes a file when the state disk is full.
    Only a folder that belongs to this user and that nobody else can write to is used: a mark planted by someone
    else could silence a notice.
    """
    folder = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
    try:
        info = os.lstat(folder)
    except (OSError, ValueError):
        return None
    if not folder.is_absolute() or not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        return None
    digest = hashlib.sha256(os.path.realpath(state_dir).encode("utf-8", "surrogateescape")).hexdigest()[:16]
    return folder, f"personal-agent-watch-{digest}.json"  # one mark per instance


def _sent_at(saved: dict) -> int:
    return saved["sent"] if isinstance(saved.get("sent"), int) else 0


def _more(now_items: dict[str, Iterable[str]], saved: object) -> bool:
    """Whether a finding covers a name the last notice did not; a mark without names (older build) says nothing."""
    if not isinstance(saved, dict):
        return False
    return any(isinstance(saved.get(key), list) and set(names) - {n for n in saved[key] if isinstance(n, str)}
               for key, names in now_items.items())


def run_check(config: "Config", *, now: float | None = None, notifier: "Notifier | None" = None,
              fetch: Callable[[str], bool] = http_ok, alive_max_s: int = ALIVE_MAX_S,
              backup_max_h: float = BACKUP_MAX_H,
              sleep: Callable[[float], None] = time.sleep) -> tuple[int, str | None]:
    """One round: (exit code, the line that was sent or None). Exit 2: a due notice did not go out."""
    from .notify import Notifier, watch_notice

    now = time.time() if now is None else now
    t = TEXTS.get(config.language, TEXTS["en"])
    current = findings(config, now=now, fetch=fetch, alive_max_s=alive_max_s, backup_max_h=backup_max_h,
                       sleep=sleep)
    keys = [f.key for f in current]
    state_dir = Path(config.state_dir)
    saved = read_private_json(state_dir, WATCH_FILE, 16 * 1024, VERSION, set_aside=True) or {}
    spare = _spare_mark(state_dir)
    if spare is not None:  # written while watch.json could not be: the newer of the two counts
        saved = max(saved, read_private_json(*spare, 16 * 1024, VERSION) or {}, key=_sent_at)
    before = [k for k in saved.get("bad", []) if k in ORDER] if isinstance(saved.get("bad"), list) else []
    since = saved.get("since") if isinstance(saved.get("since"), int) else round(now)
    sent = _sent_at(saved)
    names = {f.key: list(f.items[:_ITEMS_MAX]) for f in current if f.items}
    items = "; ".join(f.text for f in current)
    if keys and (keys != before or _more(names, saved.get("items"))):
        text, state = t["trouble"].format(items=items), {"bad": keys, "since": round(now), "sent": round(now)}
    elif keys and now - sent >= REMIND_S:
        minutes = int((now - since) // 60)
        text, state = t["still"].format(items=items, minutes=minutes), {"bad": keys, "since": since, "sent": round(now)}
    elif not keys and before:
        labels = ", ".join(t["label_" + k] for k in before)
        text, state = t["fine"].format(items=labels, minutes=int((now - since) // 60)), {"bad": [], "since": round(now),
                                                                                       "sent": round(now)}
    else:
        return 0, None
    notifier = notifier or Notifier.from_config(config, run_thread=False)
    if not notifier.targets_for("alert"):
        note = getattr(notifier, "note", None)  # test fakes have no counter
        if note:
            note("alert", "no_route")
        return 2, text
    hint = notice_hint(config, now, t)
    if hint:
        text = f"{text} [{hint}]"
    if not notifier.send_now("alert", watch_notice(text)):
        return 2, text
    state = {"version": VERSION, **state, "items": names}
    if write_private_json(state_dir, WATCH_FILE, state, prefix=".watch-"):
        if spare is not None:
            remove_private(*spare)
    elif spare is None or not write_private_json(*spare, state, prefix=".personal-agent-watch-"):
        log.warning("watch: state not saved; the next round may repeat the notice")
    from . import proactive  # P0b: the notice went out; one journal line per timer that acted, never raises

    proactive.observe_run(state_dir, "existing.watch", now=now)
    return 0, text


__all__ = ["ALIVE_FILE", "WATCH_FILE", "Finding", "beat", "findings", "http_ok", "notice_hint", "read_alive",
           "run_check", "status"]
