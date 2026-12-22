"""Settings the app may change: defaults < state_dir/web/settings.json < environment (design gate G2).

The environment always wins, so the operator can override anything; a key set there is shown as
"set by the operator" and cannot be changed from the app. Only the keys of a fixed list can be
stored here (EDITABLE); commands, paths, network, phone, access and models stay environment only.

Saving takes a lock, checks the revision (an older revision means someone saved in between:
RevisionConflict, the app reloads) and validates the whole merged state with the same
`Config.from_env` and `check_serve` as the start of `serve`. Only a state that passes is
written; the previous file is kept as `settings.json.last-good` and read when the main file is
damaged; `load_config` then names the main file in `settings_dropped`, where the watcher sees it. A saved
change applies with the next start of `serve`, except for APPLIES_NOW_KEYS. Nothing here ever holds a
secret: credentials get their own file (L1-6).
"""

from __future__ import annotations

import dataclasses
import fcntl
import logging
import os
import re
from collections.abc import Mapping
from pathlib import Path

from . import proactive
from .config import Config, ConfigError, state_dir_from
from .statefiles import _set_aside, read_private_json, write_private_json

log = logging.getLogger(__name__)

SETTINGS_SUBDIR = "web"
SETTINGS_FILE = "settings.json"
LAST_GOOD_FILE = "settings.json.last-good"
LOCK_FILE = ".settings.lock"
VERSION = 1
MAX_FILE_BYTES = 64 * 1024
MAX_VALUE_CHARS = 200
_BAD_CHARS = re.compile(r"[\x00-\x1f\x7f]")

# (group, keys, needs a fresh second factor) - the fixed list of design gate G2
GROUPS: tuple[tuple[str, tuple[str, ...], bool], ...] = (
    ("day", ("PA_BRIEF_TIME", "PA_BRIEF_POLISH", "PA_BRIEF_TELEGRAM", "PA_RHYTHM_MIDDAY", "PA_RHYTHM_EVENING",
             "PA_RHYTHM_WEEKLY"), False),
    # quiet hours silence escalation calls: a stolen session must not switch alarms off unnoticed
    ("alarms", ("PA_QUIET_HOURS",), True),
    ("language", ("PA_LANGUAGE",), False),
    ("mail", ("PA_MAIL_DAYS", "PA_MAIL_TELEGRAM"), False),
    ("notices", ("PA_NOTIFY_TASK_DETAIL", "PA_TELEGRAM_MAX_TURNS_PER_HOUR"), False),
    ("voice", ("PA_VOICE_MAX_S",), False),
    ("modules", ("PA_MODULES",), True),
    ("costs", ("PA_SPEND_CAP_DAY_USD", "PA_SPEND_CAP_MONTH_USD", "PA_QUOTA_STOP", "PA_TASK_QUOTA_STOP"), True),
    # the file root is the security border of the file management: a fresh factor, and the listener checks the
    # path with files.register_root before it is saved (MB622, D1b)
    # whether the chat assistant may read the text of files (D6a); anything but "on" or empty means off
    ("roots", ("PA_FILES_ROOT", "PA_FILES_ASSISTANT_CONTENT", "PA_FILES_PURGE"), True),
    # the proactive agent (P1d): it writes to the owner on its own, so every change needs a fresh factor; the
    # saved value is checked strictly in save_settings (proactive.value_is_valid), the default stays off
    ("proactive", ("PA_PROACTIVE", "PA_PROACTIVE_DAILY_LIMIT", "PA_PROACTIVE_QUIET"), True),
    # PA_ROADMAP_FILE (roadmap page, R1) is deliberately NOT editable here: it is read from the process
    # environment only. On a shared host an owner of one instance could otherwise point it at the file of
    # another instance (tenants never see the operator's data).
)
EDITABLE: dict[str, tuple[str, bool]] = {key: (group, confirm) for group, keys, confirm in GROUPS for key in keys}
RESTART_KEYS = frozenset({"PA_MODULES"})  # the Telegram token joins these with the credentials (L1-6)
# Keys whose readers ask `merged_environ` again on every request or run instead of using the configuration of
# the start: the file area (web/listener.py, filetool.py), the trash run (filepurge.py) and the proactive run
# (proactive_tick.py, proactive.load_config). A key belongs here only when every one of its readers does that.
APPLIES_NOW_KEYS = frozenset({"PA_FILES_ROOT", "PA_FILES_ASSISTANT_CONTENT", "PA_FILES_PURGE",
                              "PA_PROACTIVE", "PA_PROACTIVE_DAILY_LIMIT", "PA_PROACTIVE_QUIET"})


class SettingsError(ValueError):
    """The change was not saved; the message is safe to show (never echoes a value)."""


class RevisionConflict(SettingsError):
    """Someone saved in between: reload and try again (409)."""


def settings_dir(state_dir: Path) -> Path:
    return Path(state_dir) / SETTINGS_SUBDIR


def _valid_value(value: object) -> bool:
    return isinstance(value, str) and len(value) <= MAX_VALUE_CHARS and not _BAD_CHARS.search(value)


def _read(directory: Path, name: str) -> tuple[int, dict[str, str]] | None:
    data = read_private_json(directory, name, MAX_FILE_BYTES, VERSION)
    if data is None:
        return None
    revision, values = data.get("revision"), data.get("values")
    if type(revision) is not int or revision < 0 or not isinstance(values, dict):
        return None
    # Unknown keys and odd values are dropped, never applied: the file cannot widen the fixed list.
    return revision, {k: v for k, v in values.items() if k in EDITABLE and _valid_value(v)}


def read_settings(state_dir: Path) -> tuple[int, dict[str, str]]:
    """(revision, values) of settings.json, else of the last good copy, else (0, {}).

    The last good copy is one save older than the lost file. Its revision is raised by two, so neither a page
    that was loaded before the damage nor the next save can meet a number that was already given out.
    """
    return _read_layers(state_dir)[:2]


def _read_layers(state_dir: Path) -> tuple[int, dict[str, str], bool]:
    """`read_settings` plus whether settings.json itself is lost (damaged, from a newer version, or gone)."""
    directory = settings_dir(state_dir)
    current = _read(directory, SETTINGS_FILE)
    if current is not None:
        return *current, False
    previous = _read(directory, LAST_GOOD_FILE)
    if previous is None and not os.path.lexists(directory / SETTINGS_FILE):
        return 0, {}, False  # nothing was ever saved
    revision, values = previous or (0, {})
    log.warning("%s is missing or unreadable: using %s", SETTINGS_FILE,
                "the last good copy, the latest change is lost" if previous else "no saved settings")
    return revision + 2, values, True


def operator_keys(environ: Mapping[str, str] | None = None) -> frozenset[str]:
    """Editable keys the environment already sets: the app shows them as locked."""
    environ = os.environ if environ is None else environ
    return frozenset(k for k in EDITABLE if (environ.get(k) or "").strip())


def _layered(values: Mapping[str, str], environ: Mapping[str, str]) -> dict[str, str]:
    """Saved values below the environment. An editable key set but empty in the environment counts as
    not set (as in operator_keys), so it does not hide the saved value."""
    return {**values, **{k: v for k, v in environ.items() if k not in EDITABLE or (v or "").strip()}}


def merged_environ(state_dir: Path, environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """The layers for `Config.from_env`: saved settings below the environment."""
    environ = os.environ if environ is None else environ
    _, values = read_settings(state_dir)
    return _layered(values, environ)


def load_config(environ: Mapping[str, str] | None = None) -> Config:
    """The configuration with the saved settings applied (what `personal-agent` starts with).

    The state directory comes from the environment alone, so the settings file is always found.
    Saved settings that no longer pass (the environment changed since) are ignored with a warning:
    a bad file never keeps the agent from starting. `settings_dropped` names the keys that were left
    out, so the watcher can report it; a settings.json that cannot be used is named there by its file name,
    also when the last good copy stands in for it. The environment alone is only judged when the layers
    together fail: it may be incomplete without them.
    """
    environ = os.environ if environ is None else environ
    _, values, lost = _read_layers(state_dir_from(environ))
    config = _with_saved(values, environ)
    return dataclasses.replace(config, settings_dropped=(SETTINGS_FILE, *config.settings_dropped)) if lost else config


def _with_saved(values: Mapping[str, str], environ: Mapping[str, str]) -> Config:
    if not values:
        return Config.from_env(environ)
    try:
        config = Config.from_env(_layered(values, environ))
    except ConfigError as exc:
        config = Config.from_env(environ)
        # key names only: some checks quote the input, and a watcher round would repeat it every few minutes
        reasons = [k for k in EDITABLE if k in values and k in str(exc)]
        log.warning("saved settings ignored, they no longer pass: %s", ", ".join(reasons or sorted(values)))
        return dataclasses.replace(config, settings_dropped=(*reasons, *sorted(set(values) - set(reasons))))
    return _without_orphaned_brief(config, values, environ)


def _without_orphaned_brief(config: Config, values: Mapping[str, str], environ: Mapping[str, str]) -> Config:
    """`config` without a saved brief time whose notice channel the operator has removed since.

    `serve` refuses a brief without a channel, and the app that could switch it off runs inside `serve`: without
    this the service would restart in a loop. Only this one key is left out, and only when that is the whole
    problem; every other refusal stays one.
    """
    if "PA_BRIEF_TIME" not in values or "PA_BRIEF_TIME" in operator_keys(environ):
        return config
    try:
        config.check_serve()
        return config
    except ConfigError:
        pass
    try:
        Config.from_env(environ).check_serve()
        reduced = Config.from_env(_layered({k: v for k, v in values.items() if k != "PA_BRIEF_TIME"}, environ))
        reduced.check_serve()
    except ConfigError:
        return config
    log.warning("saved settings ignored, they no longer pass: PA_BRIEF_TIME (no channel for the brief)")
    return dataclasses.replace(reduced, settings_dropped=("PA_BRIEF_TIME",))


def save_settings(state_dir: Path, changes: Mapping[str, str | None], revision: int,
                  environ: Mapping[str, str] | None = None) -> int:
    """Apply `changes` (None removes a key) on top of revision `revision`; the new revision.

    Raises RevisionConflict when the file moved on, SettingsError for a key outside the list, a key
    the operator set, a malformed value or a merged state that does not pass validation.
    """
    environ = dict(os.environ if environ is None else environ)
    locked = operator_keys(environ)
    for key, value in changes.items():
        if key not in EDITABLE:
            raise SettingsError("this setting cannot be changed from the app")
        if key in locked:
            raise SettingsError(f"{key} is set by the operator")
        if value is not None and not _valid_value(value):
            raise SettingsError(f"{key} has an invalid value")
        if value is not None and key.startswith("PA_PROACTIVE") and not proactive.value_is_valid(key, value):
            raise SettingsError(f"{key} has an invalid value")
    directory = settings_dir(state_dir)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(directory / LOCK_FILE, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        current = _read(directory, SETTINGS_FILE)
        current_revision, values = current or read_settings(state_dir)
        if revision != current_revision:
            raise RevisionConflict("the settings changed in the meantime; reload")
        merged = dict(values)
        for key, value in changes.items():
            if value is None:
                merged.pop(key, None)
            else:
                merged[key] = value
        try:
            config = Config.from_env(_layered(merged, environ))
            config.check_serve()
        except ConfigError as exc:
            # name the keys, never echo a value (some checks quote the input, e.g. module names)
            names = [k for k in EDITABLE if k in str(exc)] or sorted(changes)
            raise SettingsError(f"{', '.join(names)}: the change does not pass the checks") from exc
        if current is None:  # an unusable file is kept for a look instead of being overwritten
            if read_private_json(directory, SETTINGS_FILE, MAX_FILE_BYTES, VERSION, set_aside=True) is not None:
                path = directory / SETTINGS_FILE  # good JSON, but `revision` or `values` is not what _read accepts
                _set_aside(path, os.lstat(path), "corrupt")
        if current_revision > 0 and not write_private_json(
                directory, LAST_GOOD_FILE, {"version": VERSION, "revision": current_revision, "values": values}):
            raise SettingsError("the settings could not be saved")
        new_revision = current_revision + 1
        if not write_private_json(directory, SETTINGS_FILE,
                                  {"version": VERSION, "revision": new_revision, "values": merged}):
            raise SettingsError("the settings could not be saved")
        return new_revision
    finally:
        os.close(fd)
