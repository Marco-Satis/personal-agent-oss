"""Measurement per instance (K1): one snapshot a day with numbers only, never contents.

What a managed instance costs is read from these lines: memory and CPU of the serve process, the size of
the state folder, the free disk space, the spend ledger and a few counters of the mail poller. The file is
state/metrics.jsonl (0600, newest 400 lines). `serve` writes at most one line per local calendar day, from
the beat of its session-watch loop (no new daemon or timer), the first round at or after midday; the
command `personal-agent metrics` reads it. Nothing leaves the machine.

Only `VmRSS` of /proc/<pid>/status and the CPU times of /proc/<pid>/stat are read. The process environment
(/proc/<pid>/environ) and the command line are never opened. The mail worker is started per connection by
its socket unit and has no lasting process, so its memory is not measured (`mail_worker_rss_kb` stays None).
The spend ledger holds dollars, not tokens, so no token count exists to report.
`cost_day_usd` is the ledger at the moment of the snapshot, so the morning of that day only; what a whole day or
month cost is the difference between two lines' `cost_month_usd`.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING

from .statefiles import append_capped_line, read_private_json

if TYPE_CHECKING:
    from .config import Config

log = logging.getLogger(__name__)

METRICS_FILE = "metrics.jsonl"
KEEP_LINES = 400
SNAPSHOT_HOUR = 12  # local time: the first round at or after this hour takes the day's snapshot
SCAN_LIMIT = 50_000  # directory entries counted for the size of the state folder
MAX_LINE = 4096
_INSTANCE_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
_DAY_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_RSS_RE = re.compile(r"^VmRSS:\s+(\d+)\s+kB\s*$", re.MULTILINE)
# numeric fields of a line (None allowed), in the order they are shown
FIELDS = ("serve_rss_kb", "serve_cpu_s", "mail_worker_rss_kb", "state_bytes", "disk_free_bytes", "cost_day_usd",
          "cost_month_usd", "mail_accounts", "mail_paused")
_lock = threading.Lock()
_last_day: dict[str, str] = {}


def _number(value: object) -> float | int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value if value == value and abs(value) < 1e15 else None  # not NaN, not absurd


def process_rss_kb(pid: int) -> int | None:
    """VmRSS of a process in kB; None when it is gone or unreadable. Reads only /proc/<pid>/status."""
    try:
        text = Path(f"/proc/{int(pid)}/status").read_text(encoding="ascii", errors="replace")
    except (OSError, ValueError):
        return None
    found = _RSS_RE.search(text)
    return int(found.group(1)) if found else None


def process_cpu_s(pid: int) -> float | None:
    """utime + stime of a process in seconds; None when unreadable. Reads only /proc/<pid>/stat."""
    try:
        text = Path(f"/proc/{int(pid)}/stat").read_text(encoding="ascii", errors="replace")
        rest = text[text.rindex(")") + 2:].split()  # the name in front may hold spaces and brackets
        ticks = int(rest[11]) + int(rest[12])  # fields 14 and 15 of the line
        return round(ticks / os.sysconf("SC_CLK_TCK"), 2)
    except (OSError, ValueError, IndexError):
        return None


def tree_bytes(root: Path, limit: int = SCAN_LIMIT) -> int | None:
    """Total size of the regular files below root (links not followed); None when root cannot be read."""
    if not Path(root).is_dir():
        return None
    total, seen, stack = 0, 0, [Path(root)]
    while stack:
        try:
            with os.scandir(stack.pop()) as entries:
                for entry in entries:
                    seen += 1
                    if seen > limit:
                        return total
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def _spend(state_dir: Path, now: float) -> tuple[float | None, float | None]:
    data = read_private_json(state_dir, "spend.json", 4096, 1)
    if data is None:
        return None, None
    local = time.localtime(now)
    day, month = time.strftime("%Y-%m-%d", local), time.strftime("%Y-%m", local)
    day_usd = _number(data.get("day_usd")) if data.get("day") == day else 0.0
    month_usd = _number(data.get("month_usd")) if data.get("month") == month else 0.0
    return (None if day_usd is None else round(float(day_usd), 4),
            None if month_usd is None else round(float(month_usd), 4))


def _mail_counts(state_dir: Path) -> tuple[int | None, int | None]:
    data = read_private_json(state_dir, "mail-poll.json", 64 * 1024, 1)
    if data is None:
        return None, None
    inbox, paused = data.get("inbox"), data.get("paused")
    return (len(inbox) if isinstance(inbox, dict) else 0, len(paused) if isinstance(paused, dict) else 0)


def snapshot(config: "Config", *, now: float | None = None, pid: int | None = None) -> dict:
    """The numbers of this moment for the process `pid` (default: this process). Never raises."""
    now = time.time() if now is None else now
    pid = os.getpid() if pid is None else pid
    state_dir = Path(config.state_dir)
    accounts, paused = _mail_counts(state_dir)
    cost_day, cost_month = _spend(state_dir, now)
    try:
        free = shutil.disk_usage(state_dir).free
    except OSError:
        free = None
    instance = config.instance if _INSTANCE_RE.fullmatch(config.instance or "") else ""
    return {
        "ts": round(now), "day": time.strftime("%Y-%m-%d", time.localtime(now)), "instance": instance,
        "serve_rss_kb": process_rss_kb(pid), "serve_cpu_s": process_cpu_s(pid), "mail_worker_rss_kb": None,
        "state_bytes": tree_bytes(state_dir), "disk_free_bytes": free,
        "cost_day_usd": cost_day, "cost_month_usd": cost_month, "mail_accounts": accounts, "mail_paused": paused,
    }


def _clean(raw: object) -> dict | None:
    """A line of the file reduced to the known fields; anything else is dropped."""
    if not isinstance(raw, dict) or not isinstance(raw.get("ts"), (int, float)) or isinstance(raw.get("ts"), bool):
        return None
    if _number(raw["ts"]) is None:  # Infinity, NaN or absurd: int() would raise OverflowError (K-06)
        return None
    day, instance = raw.get("day"), raw.get("instance")
    entry: dict = {"ts": int(raw["ts"]), "day": day if isinstance(day, str) and _DAY_RE.fullmatch(day) else "",
                   "instance": instance if isinstance(instance, str) and _INSTANCE_RE.fullmatch(instance) else ""}
    for name in FIELDS:
        entry[name] = _number(raw.get(name))
    return entry


def read_metrics(state_dir: Path, last: int = 400) -> list[dict]:
    """The newest `last` lines, oldest first; broken lines are skipped."""
    try:
        with open(Path(state_dir) / METRICS_FILE, "rb") as handle:
            raw = handle.read(KEEP_LINES * (MAX_LINE + 1) + 1)
    except OSError:
        return []
    out = []
    for line in raw.decode("utf-8", errors="replace").splitlines():
        if len(line) > MAX_LINE:
            continue
        try:
            entry = _clean(json.loads(line))
        except (ValueError, RecursionError):
            continue
        if entry is not None:
            out.append(entry)
    return out[-max(1, last):]


def record_daily(config: "Config", *, now: float | None = None, pid: int | None = None) -> bool:
    """Write today's snapshot unless there is one already or it is before midday. True when a line was written.

    Never raises: a failing measurement must not disturb the session watch that calls it.
    """
    now = time.time() if now is None else now
    local = time.localtime(now)
    if local.tm_hour < SNAPSHOT_HOUR:
        return False
    day = time.strftime("%Y-%m-%d", local)
    state_dir = Path(config.state_dir)
    key = str(state_dir)
    try:
        with _lock:
            if _last_day.get(key) == day:
                return False
            entries = read_metrics(state_dir, 1)
            if entries and entries[-1]["day"] == day:
                _last_day[key] = day
                return False
            entry = snapshot(config, now=now, pid=pid)
            state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            # max_bytes=1: the trim runs after every line, so the file always holds exactly the newest KEEP_LINES
            append_capped_line(state_dir / METRICS_FILE, json.dumps(entry, separators=(",", ":")), 1, KEEP_LINES)
            _last_day[key] = day
            return True
    except Exception as exc:  # noqa: BLE001 - log the type only
        log.warning("metrics snapshot failed: %s", type(exc).__name__)
        return False


def _fmt(name: str, value: float | int | None) -> str:
    if value is None:
        return "-"
    if name.endswith("_bytes"):
        return f"{value / 1e9:.2f} GB" if value >= 1e9 else f"{value / 1e6:.1f} MB"
    if name.endswith("_rss_kb"):
        return f"{value / 1024:.0f} MB"
    if name.endswith("_cpu_s"):
        return f"{value / 3600:.2f} h" if value >= 3600 else f"{value:.0f} s"
    if name.endswith("_usd"):
        return f"${value:.2f}"
    return str(int(value))


def format_line(entry: dict) -> str:
    who = f" [{entry['instance']}]" if entry.get("instance") else ""
    parts = " ".join(f"{name}={_fmt(name, entry.get(name))}" for name in FIELDS)
    return f"{entry.get('day') or time.strftime('%Y-%m-%d', time.localtime(entry['ts']))}{who} {parts}"


__all__ = ["METRICS_FILE", "FIELDS", "format_line", "read_metrics", "record_daily", "snapshot"]
