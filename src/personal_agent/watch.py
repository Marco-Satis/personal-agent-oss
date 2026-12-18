"""Signs of life (AOS-PA-06): the beat that `serve` writes, and the check that runs outside it.

A service cannot report its own death, so there are two parts:

- `beat` writes state/run/alive.json (time, pid, agent version, build = git describe of the code; 0600, atomic). `serve` calls it from
  its session-watch loop once a minute, so a server that still answers /healthz but whose loop hangs
  stops beating.
- `run_check` (`personal-agent watch check`, every 5 minutes from cron or a timer) looks at /healthz
  on the local port (and the web port when PA_WEB=on), the age of alive.json, the age of the newest
  backup and the last restore probe, and, once a job has left a mark, the age of the last morning
  brief, of the rhythm updates and of the daily metrics line (C4-16: a job that silently stopped
  must not wait for Marco to miss its message). It sends an alert only when the state changes (fine -> trouble,
  trouble -> other trouble, trouble -> fine) and at most one reminder every 6 hours. The state lives
  in state/watch.json.

Texts are fixed sentences without paths or contents. When no alert channel is ready or delivery
fails, the check exits 2 and keeps the old state, so the next run tries again and the job's own
report shows the failure.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Callable

from . import __version__
from .statefiles import read_private_json, write_private_json

if TYPE_CHECKING:
    from .config import Config
    from .notify import Notifier

log = logging.getLogger(__name__)

ALIVE_FILE = "alive.json"
WATCH_FILE = "watch.json"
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
ORDER = ("health", "web", "alive", "backup", "probe", "brief", "rhythm", "metrics")

TEXTS = {
    "en": {
        "trouble": "Personal agent needs a look: {items}",
        "still": "Personal agent, still: {items} (for {minutes} min)",
        "fine": "Personal agent is fine again (was: {items}; {minutes} min)",
        "health": "not answering on its local port",
        "web": "web app not answering",
        "alive": "no sign of life for {minutes} min",
        "alive_never": "no sign of life yet",
        "backup": "newest backup is {hours} h old",
        "backup_bad": "last backup is incomplete or failed its check",
        "backup_unknown": "newest backup has no recorded check",
        "probe": "last restore test failed",
        "probe_old": "last restore test is {days} days old",
        "brief": "last brief is {age} old",
        "rhythm": "rhythm updates stopped: {items}",
        "metrics": "daily metrics line is {age} old",
        "slot_midday": "midday", "slot_evening": "evening", "slot_weekly": "weekly",
        "age_h": "{n} h", "age_d": "{n} days",
        "label_health": "local port", "label_web": "web app", "label_alive": "sign of life",
        "label_backup": "backup age", "label_probe": "restore test",
        "label_brief": "brief", "label_rhythm": "rhythm updates", "label_metrics": "metrics line",
    },
    "de": {
        "trouble": "Personal Agent braucht einen Blick: {items}",
        "still": "Personal Agent, weiterhin: {items} (seit {minutes} min)",
        "fine": "Personal Agent läuft wieder normal (war: {items}; {minutes} min)",
        "health": "antwortet nicht auf seinem lokalen Port",
        "web": "Web-App antwortet nicht",
        "alive": "kein Lebenszeichen seit {minutes} min",
        "alive_never": "noch kein Lebenszeichen",
        "backup": "neueste Sicherung ist {hours} h alt",
        "backup_bad": "letzte Sicherung ist unvollständig oder hat die Prüfung nicht bestanden",
        "backup_unknown": "neueste Sicherung hat kein Prüfergebnis",
        "probe": "letzte Wiederherstellungsprobe fehlgeschlagen",
        "probe_old": "letzte Wiederherstellungsprobe ist {days} Tage alt",
        "brief": "letzter Brief ist {age} alt",
        "rhythm": "Rhythmus-Meldungen sind ausgeblieben: {items}",
        "metrics": "Tageszeile der Messwerte ist {age} alt",
        "slot_midday": "Mittag", "slot_evening": "Abend", "slot_weekly": "Woche",
        "age_h": "{n} h", "age_d": "{n} Tage",
        "label_health": "lokaler Port", "label_web": "Web-App", "label_alive": "Lebenszeichen",
        "label_backup": "Alter der Sicherung", "label_probe": "Wiederherstellungsprobe",
        "label_brief": "Brief", "label_rhythm": "Rhythmus-Meldungen", "label_metrics": "Messwerte-Zeile",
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
    return write_private_json(run, ALIVE_FILE, payload, prefix=".alive-")


def read_alive(state_dir: Path) -> dict | None:
    data = read_private_json(Path(state_dir) / "run", ALIVE_FILE, 4096, VERSION)
    return data if data is not None and isinstance(data.get("time"), int) else None


def _loopback(host: str) -> str:
    host = {"localhost": "127.0.0.1", "0.0.0.0": "127.0.0.1", "::": "::1", "": "127.0.0.1"}.get(host, host)
    return f"[{host}]" if ":" in host else host


def http_ok(url: str, timeout_s: float = HTTP_TIMEOUT_S) -> bool:
    """True when url answers 200 within the time limit (no proxies, no redirects followed)."""
    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):  # noqa: ANN002, ANN003
            return None

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    try:
        with opener.open(url, timeout=timeout_s) as response:
            return response.status == 200
    except (urllib.error.URLError, OSError, ValueError):
        return False


@dataclass(frozen=True)
class Finding:
    key: str
    text: str


def findings(config: "Config", *, now: float, fetch: Callable[[str], bool] = http_ok,
             alive_max_s: int = ALIVE_MAX_S, backup_max_h: float = BACKUP_MAX_H,
             sleep: Callable[[float], None] = time.sleep) -> list[Finding]:
    """What is wrong right now, in a fixed order; an empty list means everything is fine."""
    from .backup import archive_time, backup_dir, list_backups, read_created, read_probe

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
    target = backup_dir(config.state_dir)
    archives = list_backups(target)
    created = read_created(target)
    if created is not None and created.get("ok") is False:  # a bad archive is no fresh backup (T-22)
        found.append(Finding("backup", t["backup_bad"]))
    elif created is not None and archives and created.get("archive") != archives[-1].name:
        found.append(Finding("backup", t["backup_unknown"]))  # created.json was not written for it (review 02.12.)
    elif archives:  # only once a backup job exists; a fresh install without one is not "in trouble"
        try:
            age_h = (now - archive_time(archives[-1])) / 3600
        except OSError:
            age_h = backup_max_h + 1
        if age_h > backup_max_h:
            found.append(Finding("backup", t["backup"].format(hours=int(age_h))))
    probe = read_probe(target)
    if probe is not None:  # only once a probe job exists
        if probe.get("ok") is False:
            found.append(Finding("probe", t["probe"]))
        elif now - probe["time"] > PROBE_MAX_DAYS * 86400:  # the weekly probe stopped running (audit F11)
            found.append(Finding("probe", t["probe_old"].format(days=int((now - probe["time"]) // 86400))))
    found.extend(_job_findings(config, now, t))
    return found


def _age(seconds: float, t: dict) -> str:
    hours = int(seconds // 3600)
    return t["age_d"].format(n=hours // 24) if hours >= 48 else t["age_h"].format(n=hours)


def _stamp(value: object) -> float | None:
    """A usable time stamp from a state file, else None (a missing or broken mark is no trouble here)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not value > 0:
        return None
    return float(value)


def _job_findings(config: "Config", now: float, t: dict) -> list[Finding]:
    """Jobs that ought to have run lately: the morning brief, the rhythm updates, the daily metrics line.

    Same rule as the restore probe: only a job that is switched on and has left a mark can be late, so a fresh
    install or an unconfigured job is no trouble. A rhythm slot is marked before it is sent, so this sees a stopped
    scheduler, not a failed delivery. Texts carry fixed words and ages only, never paths or contents.
    """
    found: list[Finding] = []
    if config.brief_time is not None:
        from .brief import load_state

        state, _corrupt = load_state(config)
        last = _stamp(state.get("last_brief_at")) if state else None
        if last is not None and now - last > BRIEF_MAX_H * 3600:
            found.append(Finding("brief", t["brief"].format(age=_age(now - last, t))))
    slots = [(slot, limit) for slot, on, limit in (
        ("midday", config.rhythm_midday, RHYTHM_DAILY_MAX_H), ("evening", config.rhythm_evening, RHYTHM_DAILY_MAX_H),
        ("weekly", config.rhythm_weekly, RHYTHM_WEEKLY_MAX_H)) if on]
    if slots:
        from .rhythm import STATE_FILE, STATE_VERSION

        sent = (read_private_json(Path(config.state_dir), STATE_FILE, 16 * 1024, STATE_VERSION) or {}).get("sent")
        late = []
        for slot, limit_h in slots:
            entry = sent.get(slot) if isinstance(sent, dict) else None
            at = _stamp(entry.get("at")) if isinstance(entry, dict) else None
            if at is not None and now - at > limit_h * 3600:
                late.append(f"{t['slot_' + slot]} {_age(now - at, t)}")
        if late:
            found.append(Finding("rhythm", t["rhythm"].format(items=", ".join(late))))
    from .metrics import read_metrics

    newest = read_metrics(config.state_dir, 1)
    stamp = _stamp(newest[-1].get("ts")) if newest else None
    if stamp is not None and now - stamp > METRICS_MAX_H * 3600:
        found.append(Finding("metrics", t["metrics"].format(age=_age(now - stamp, t))))
    return found


def status(config: "Config", *, now: float) -> dict:
    """What the System screen shows: the sign of life, the newest backup and the last restore test.

    States and times only, never paths or file names. Read only; unreadable files count as "none".
    """
    from .backup import archive_time, backup_dir, list_backups, read_created, read_probe

    alive = read_alive(config.state_dir)
    if alive is None:
        agent = {"state": "never", "time": None, "build": None}
    else:
        build = alive.get("build")
        agent = {"state": "ok" if now - alive["time"] <= ALIVE_MAX_S else "stale", "time": alive["time"],
                 "build": build if isinstance(build, str) and _BUILD_RE.fullmatch(build) else None}
    target = backup_dir(config.state_dir)
    archives = list_backups(target)
    created = read_created(target)
    backup: dict = {"state": "none", "time": None}
    if archives:
        try:
            last = archive_time(archives[-1])
        except OSError:
            last = None
        bad = created is not None and created.get("ok") is False
        old = last is None or (now - last) / 3600 > BACKUP_MAX_H
        backup = {"state": "bad" if bad else "old" if old else "ok", "time": None if last is None else round(last)}
    probe_data = read_probe(target)
    probe: dict = {"state": "none", "time": None}
    if probe_data is not None and isinstance(probe_data.get("time"), (int, float)):
        failed = probe_data.get("ok") is False
        old = now - probe_data["time"] > PROBE_MAX_DAYS * 86400
        probe = {"state": "failed" if failed else "old" if old else "ok", "time": round(probe_data["time"])}
    return {"agent": agent, "backup": backup, "probe": probe}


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
    saved = read_private_json(state_dir, WATCH_FILE, 16 * 1024, VERSION) or {}
    before = [k for k in saved.get("bad", []) if k in ORDER] if isinstance(saved.get("bad"), list) else []
    since = saved.get("since") if isinstance(saved.get("since"), int) else round(now)
    sent = saved.get("sent") if isinstance(saved.get("sent"), int) else 0
    items = "; ".join(f.text for f in current)
    if keys and keys != before:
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
        return 2, text
    if not notifier.send_now("alert", watch_notice(text)):
        return 2, text
    if not write_private_json(state_dir, WATCH_FILE, {"version": VERSION, **state}, prefix=".watch-"):
        log.warning("watch: state not saved; the next round may repeat the notice")
    return 0, text


__all__ = ["ALIVE_FILE", "WATCH_FILE", "Finding", "beat", "findings", "http_ok", "read_alive", "run_check", "status"]
