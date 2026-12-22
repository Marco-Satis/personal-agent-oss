"""Small private JSON files in the state directory (brief state, chunk lists, ...).

Writes are atomic: a unique temp file in the same directory, mode 0600, fsync, then
os.replace. Reads refuse symbolic links (O_NOFOLLOW), anything that is not a regular
file owned by this user, files over a size cap and JSON objects of another version.
Every failure is reported as "missing", never as an exception. A caller whose fresh state would
overwrite an unusable file (broken JSON, over the cap, another version) can ask for it to be set
aside under a new name first (set_aside=True, see read_private_json). The default leaves the
file where it is, because callers such as the spend ledger or the account store rely on an
unreadable file staying in place and blocking.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import os
import re
import stat
import tempfile
import time
from pathlib import Path

log = logging.getLogger(__name__)

_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
KEEP_ASIDE = 5
_ASIDE_NAME = re.compile(r"^(?P<base>.+)\.(?:corrupt|v\d+)-(?P<stamp>\d+)$")


def write_private_json(directory: Path, name: str, payload: dict, *, prefix: str = ".state-") -> bool:
    """Write directory/<name> atomically (unique temp file, 0600). False on any error."""
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    tmp: str | None = None
    try:
        fd, tmp = tempfile.mkstemp(dir=directory, prefix=prefix, suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            os.fchmod(f.fileno(), 0o600)
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, Path(directory) / name)
        tmp = None
        return True
    except OSError as exc:
        log.warning("could not save %s: %s", name, type(exc).__name__)
        return False
    finally:
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def persist_or_warn(directory: Path, name: str, payload: dict, *, what: str, prefix: str = ".state-") -> bool:
    """write_private_json for state whose loss changes behaviour (locks, latches, markers).

    The caller keeps its in-memory state either way; a failed write is logged at ERROR with the
    consequence (`what`, e.g. "PIN lock is memory-only and gets lost on restart"), so it never
    passes silently. Returns the write result. A bare write_private_json call whose result is
    dropped is forbidden by tests/test_statefiles_persist.py; use this instead.
    """
    ok = write_private_json(directory, name, payload, prefix=prefix)
    if not ok:
        log.error("state not persisted: %s (%s)", what, name)
    return ok


def _set_aside(path: Path, seen: os.stat_result, kind: str) -> None:
    """Rename a file this reader judged unusable to <name>.<kind>-<epoch>. Never raises.

    The caller treats the file as missing and usually writes fresh state; without this the
    unreadable or newer-version file would be overwritten and its content lost (an older build
    after a rollback would destroy what the newer one saved). Only the file that was judged is
    moved: if the path was replaced since the read, nothing happens. At most KEEP_ASIDE set-aside
    files per name are kept, so a file that breaks again and again cannot fill the disk.
    """
    try:
        now = os.lstat(path)
        if (now.st_dev, now.st_ino, now.st_mtime_ns) != (seen.st_dev, seen.st_ino, seen.st_mtime_ns):
            return
        stamp = int(time.time())
        target = path.with_name(f"{path.name}.{kind}-{stamp}")
        while target.exists() and stamp < int(time.time()) + 50:
            stamp += 1
            target = path.with_name(f"{path.name}.{kind}-{stamp}")
        os.rename(path, target)
    except OSError as exc:
        log.warning("state file %s is unusable (%s) and could not be set aside: %s", path.name, kind, type(exc).__name__)
        return
    log.warning("state file %s is unusable (%s); set aside as %s", path.name, kind, target.name)
    _prune_aside(path)


def aside_files(directory: Path, name: str | None = None) -> list[tuple[int, Path]]:
    """(epoch, path) of set-aside files in the directory, oldest first; of one state file if name is given."""
    found: list[tuple[int, Path]] = []
    try:
        entries = list(Path(directory).iterdir())
    except OSError:
        return found
    for entry in entries:
        match = _ASIDE_NAME.match(entry.name)
        if match and (name is None or match.group("base") == name):
            found.append((int(match.group("stamp")), entry))
    return sorted(found, key=lambda item: (item[0], item[1].name))


def _prune_aside(path: Path) -> None:
    for _stamp, old in aside_files(path.parent, path.name)[:-KEEP_ASIDE]:
        try:
            os.unlink(old)
        except OSError:
            pass


def read_private_json(directory: Path, name: str, cap: int, version: int | tuple[int | None, ...], *,
                      set_aside: bool = False) -> dict | None:
    """directory/<name> as a JSON object of the given version(s), or None (missing or unusable).

    `None` among the versions stands for a file without a version field: a state file that gets its
    first version number passes (None, 1), or the files already on disk would count as unusable.

    Default: an unusable file (not JSON, not an object, over the cap, another version) is only
    reported as None and stays where it is. Callers that treat None as "start fresh and
    overwrite" pass set_aside=True: the file is then renamed to <name>.corrupt-<epoch> or
    <name>.v<found>-<epoch> and logged, so the fresh state cannot destroy it (an older build
    after a rollback would otherwise erase what the newer one saved). Callers that fail closed on
    an unreadable file (ledger, accounts, send logs, locks) must NOT set it: their protection is
    that the file is still there. Symbolic links and files of another owner are only ignored.
    """
    versions = (version,) if isinstance(version, int) else tuple(version)
    path = Path(directory) / name
    try:
        fd = os.open(path, _READ_FLAGS)
    except OSError:
        return None
    problem: str | None = None
    raw = b""
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return None
        if hasattr(os, "getuid") and info.st_uid != os.getuid():
            return None
        if info.st_size > cap:
            problem = "corrupt"
        else:
            raw = os.read(fd, cap + 1)
            if len(raw) > cap:
                problem = "corrupt"
    except OSError:
        return None
    finally:
        os.close(fd)
    data: object = None
    if problem is None:
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError, RecursionError):
            problem = "corrupt"
    if problem is None:
        found = data.get("version") if isinstance(data, dict) else None
        if not isinstance(data, dict):
            problem = "corrupt"
        elif isinstance(found, bool) or found not in versions:
            problem = f"v{found}" if isinstance(found, int) and not isinstance(found, bool) and found >= 0 else "corrupt"
    if problem is not None:
        if set_aside:
            _set_aside(path, info, problem)
        return None
    return data  # type: ignore[return-value]


@contextlib.contextmanager
def file_lock(path: Path):
    """An exclusive flock on <path>.lock (0600) for writers in several processes."""
    path = Path(path)
    fd = os.open(path.with_name(path.name + ".lock"), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def append_capped_line(path: Path, line: str, max_bytes: int, keep_lines: int) -> None:
    """Append one line; above max_bytes keep the newest keep_lines. Both under one lock.

    Several processes write these logs (serve and a chat process). Without the lock a line appended
    between reading and replacing would be lost, and two trims would share one temp file.
    Append errors propagate; a failed trim only logs (the line itself is written).
    """
    path = Path(path)
    with file_lock(path):
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            f.write(line + "\n")
        tmp: str | None = None
        try:
            if path.stat().st_size <= max_bytes:
                return
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[-keep_lines:]
            fd, tmp = tempfile.mkstemp(dir=path.parent, prefix="." + path.name + "-", suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                os.fchmod(f.fileno(), 0o600)
                f.write("\n".join(lines) + "\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
            tmp = None
        except OSError as exc:
            log.warning("could not trim %s: %s", path.name, type(exc).__name__)
        finally:
            if tmp is not None:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass


def stat_key(directory: Path, name: str) -> tuple[int, int, int] | None:
    """(mtime_ns, size, inode) of directory/<name> without following a link; None when missing.

    Caches of files that other processes write compare this key and re-read on a change.
    """
    try:
        info = os.stat(Path(directory) / name, follow_symlinks=False)
    except OSError:
        return None
    return info.st_mtime_ns, info.st_size, info.st_ino


def remove_private(directory: Path, name: str) -> None:
    try:
        os.unlink(Path(directory) / name)
    except FileNotFoundError:
        pass
    except OSError as exc:
        log.warning("could not remove %s: %s", name, type(exc).__name__)
