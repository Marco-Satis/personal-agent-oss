"""The daily trash clock of the file area (MB666): a dry run until Marco switches permanent clean-up on.

Once a day after RUN_AFTER (local time) the scheduler looks at the trash of the registered root:

* `PA_FILES_PURGE` unset or `dry` (the default, and anything that is not `on` or `off`): it only
  counts. How many entries are overdue (older than `filetrash.TRASH_DAYS`), how many fall due by the
  next run, the first few names (made inert). The result goes to `files_purge.json` in the state
  folder (0600), the service log and one audit line with the count; one info notice carries numbers
  only. Nothing is deleted.
* `on`: it removes overdue entries through `filetrash.purge_expired`, but only those it announced in
  the run before ("tomorrow N entries will be deleted"), at most `filetrash.PURGE_BATCH` per run and
  only below the trash folder. An entry that became overdue since the last run waits one more day.
* `off`: it does nothing at all.

The module deletes nothing itself (`filetrash` is the one place that does) and never puts a file name
into a notice or the audit. A failed run never stops the loop; a run that cannot finish is retried a
few times that day and then left to the next day.
"""

from __future__ import annotations

import logging
import os
import time
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Callable

from . import audit, filetrash, settings
from .filecatalog import FileService
from .files import RootError
from .notify import Notifier, watch_notice
from .statefiles import read_private_json, write_private_json

if TYPE_CHECKING:
    from .config import Config

log = logging.getLogger(__name__)

STATE_FILE = "files_purge.json"
STATE_VERSION = 1
STATE_CAP = 512 * 1024
RUN_AFTER = (4, 30)                 # local time; the backup runs at 03:50
MAX_ATTEMPTS = 3
RETRY_AFTER_S = 600.0
MODES = ("off", "dry", "on")


def mode_from(environ: dict) -> str:
    """`on` and `off` only when written exactly so; anything else (unset, typo, noise) is the harmless dry run."""
    value = str(environ.get("PA_FILES_PURGE") or "").strip().lower()
    return value if value in ("on", "off") else "dry"


def _entries(n: int, language: str) -> str:
    if language == "de":
        return f"{n} Eintrag" if n == 1 else f"{n} Einträge"
    return f"{n} entry" if n == 1 else f"{n} entries"


def notice_text(mode: str, language: str, *, due: int, soon: int, removed: int, tomorrow: int) -> str | None:
    """The one sentence of the day, numbers only; None when there is nothing to say."""
    de = language == "de"
    if mode == "dry":
        if not due and not soon:
            return None
        if de:
            return (f"Papierkorb-Probelauf: {_entries(due, 'de')} wären heute endgültig gelöscht worden, "
                    f"{_entries(soon, 'de')} weitere morgen. Es wurde nichts gelöscht.")
        return (f"Trash dry run: {_entries(due, 'en')} would have been deleted for good today, "
                f"{_entries(soon, 'en')} more tomorrow. Nothing was deleted.")
    if not removed and not tomorrow:
        return None
    if de:
        parts = []
        if removed:
            parts.append(f"Papierkorb: {_entries(removed, 'de')} endgültig gelöscht.")
        if tomorrow:
            parts.append(f"Morgen werden {_entries(tomorrow, 'de')} endgültig gelöscht.")
        return " ".join(parts)
    parts = []
    if removed:
        parts.append(f"Trash: {_entries(removed, 'en')} deleted for good.")
    if tomorrow:
        parts.append(f"Tomorrow {_entries(tomorrow, 'en')} will be deleted for good.")
    return " ".join(parts)


class TrashScheduler:
    """Decides on every tick whether today's trash run is due; runs it at most once per day."""

    def __init__(self, config: "Config", clock: Callable[[], float] = time.time,
                 notifier: Notifier | None = None, service: FileService | None = None) -> None:
        self.config = config
        self.clock = clock
        self._notifier = notifier
        self._service = service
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
            log.warning("the trash run result could not be written")

    @staticmethod
    def _announced(state: dict) -> set[int]:
        numbers = state.get("announced")
        return {n for n in numbers if isinstance(n, int) and not isinstance(n, bool)} if isinstance(numbers, list) \
            else set()

    # --- the run ---

    def _files(self) -> FileService:
        if self._service is None:
            config = self.config
            protected = [p for p in (config.state_dir, config.vault_dir, config.claude_config_dir) if p]
            self._service = FileService(config.state_dir, Path.home(), protected=protected)
        return self._service

    def _notify(self, text: str | None) -> None:
        if not text:
            return
        try:
            if self._notifier is None:
                self._notifier = Notifier.from_config(self.config, run_thread=False)
            self._notifier.send("info", watch_notice(text), key="files_purge")
        except Exception as exc:  # noqa: BLE001 - a notice never stops the clock
            log.warning("the trash notice could not be sent: %s", type(exc).__name__)

    def run(self, now: float, day: str) -> bool:
        """One run. True when the day is settled (also when there was nothing to do), False to retry."""
        config = self.config
        if "files" not in config.modules:
            return True
        environ = settings.merged_environ(config.state_dir)
        mode = mode_from(environ)
        wanted = environ.get("PA_FILES_ROOT")
        if mode == "off" or not wanted:
            return True
        rec = self._files().catalog.get_root()  # read only: a root nobody registered yet has no trash to clean
        if rec is None or rec.root.path != os.path.realpath(os.path.abspath(wanted)):
            return True
        announced = self._announced(self._read())
        try:
            removed = 0
            if mode == "on" and announced:
                removed = filetrash.purge_expired(rec.root, rec.root_id, config.state_dir, now=now, only=announced)
            scan = filetrash.scan_expired(rec.root, now=now)
        except RootError:
            log.warning("the trash run did not happen: the root is not usable")
            return False
        tomorrow_numbers = sorted(set(scan["batch_numbers"]) | set(scan["soon_numbers"]))
        tomorrow = len(tomorrow_numbers)
        self._write({"day": day, "ran": round(now, 3), "mode": mode, "due": scan["due"], "batch": scan["batch"],
                     "files": scan["files"], "soon": scan["soon"], "removed": removed, "names": scan["names"],
                     "announced": tomorrow_numbers})
        if mode == "dry":
            log.info("trash dry run: %d overdue, %d due tomorrow, nothing deleted; first names %s",
                     scan["due"], scan["soon"], ascii(scan["names"]))
            if scan["due"] or scan["soon"]:
                self._audit("purge_dry_run", rec.root_id, scan["due"], now)
        elif removed:
            log.info("trash clean-up: %d entries deleted for good, %d announced for tomorrow", removed, tomorrow)
        self._notify(notice_text(mode, config.language, due=scan["due"], soon=scan["soon"], removed=removed,
                                 tomorrow=tomorrow if mode == "on" else 0))
        from . import proactive  # P0b: the daily run happened; one journal line, never raises

        proactive.observe_run(config.state_dir, "existing.trash", day, now=now)
        return True

    def _audit(self, op: str, root_id: str, count: int, now: float) -> None:
        try:
            audit.record_change(self.config.state_dir, person="system", actor="system", area="files", op=op,
                                target=f"root:{root_id}", count=count, now=now)
        except OSError:
            log.warning("the audit line for the trash run could not be written")

    def tick(self) -> None:
        """Called every few minutes; cheap until the daily run is due."""
        now = self.clock()
        when = datetime.fromtimestamp(now)
        day = when.strftime("%Y-%m-%d")
        if day != self._day:
            self._day, self._attempts, self._last_attempt = day, 0, 0.0
        if self._done_day == day or (when.hour, when.minute) < RUN_AFTER:
            return
        if self._attempts >= MAX_ATTEMPTS or now - self._last_attempt < RETRY_AFTER_S:
            return
        if self._read().get("day") == day:  # a restart after today's run
            self._done_day = day
            return
        self._attempts += 1
        self._last_attempt = now
        try:
            if self.run(now, day):
                self._done_day = day
        except Exception as exc:  # noqa: BLE001 - log the type only, keep the clock running
            log.error("trash run failed: %s", type(exc).__name__)


__all__ = ["MODES", "TrashScheduler", "mode_from", "notice_text"]
