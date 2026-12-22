"""Backups of the state directory and the vault: one .tar.gz per run, checked, rotated.

`create_backup` packs the state directory and the vault (if it lives elsewhere) into
<backup dir>/pa-backup-YYYYmmdd-HHMMSS.tar.gz, written 0600 through a temporary file and
os.replace, then checks it. Only a complete archive that passes the check removes older ones
(the newest `keep` of its own name pattern stay, nothing else is touched); the outcome goes to
<backup dir>/created.json for the watcher, so a broken or incomplete archive never pushes good
ones out and never counts as a fresh backup (Tiefen-Audit T-22).

Left out on purpose:
- the backup directory itself (no backup inside the next backup),
- the Claude Code config directory: it holds the CLI login (an OAuth token) and caches;
  after a restore you log in again with `claude setup-token`,
- runtime files of the state directory: `run/` (sockets, worker pipes), `*.lock`, `*.tmp`. In the
  vault such names are the user's own files and are packed, wherever the vault lives,
- sockets, symlinks and the side files of SQLite databases (`-journal`, `-wal`, `-shm`).

SQLite databases (`*.db`, `*.sqlite`, e.g. focus.db) are not copied byte by byte: a write in progress
could leave a torn copy. They go through sqlite3's online backup into a temporary file first. The
databases directly in the state directory are the agent's own and must be readable; anywhere else a
file with such a name that is not SQLite is packed like every other file.

The archive still holds private data (notes, mail metadata, approvals, the Telegram pairing),
so it stays 0600 in a 0700 folder. A copy on the same disk does not protect against losing
the disk: copy the archives off the machine yourself.

`verify_backup` opens an archive and reads it to the end, including the gzip checksum: only regular
files and folders, only relative names under state/ or vault/, nothing outside. `restore_backup` turns an archive into the state folder of an instance.

`probe_backup` is the regular restore test: it unpacks an archive into a fresh folder next to it,
checks what came back (file count, 0600, every SQLite database, every JSON file of the state, no
Claude login) and always removes the folder again. `record_probe` keeps the last outcome in
<backup dir>/probe.json for the watcher; it never holds file contents.
"""

from __future__ import annotations

import gzip
import json
import os
import re
import shutil
import sqlite3
import stat
import tempfile
import tarfile
import time
import zlib
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath

from .statefiles import file_lock

BACKUP_DIR_NAME = "backups"
DEFAULT_KEEP = 7
MAX_KEEP = 90
MAX_BAD = 3  # incomplete archives kept while no good run comes (review 02.12.2026)
NAME_RE = re.compile(r"pa-backup-\d{8}-\d{6}\.tar\.gz")
SKIP_DIRS = frozenset({"run", BACKUP_DIR_NAME})
SKIP_SUFFIXES = (".lock", ".tmp")
DB_SUFFIXES = (".db", ".sqlite")
DB_SIDE_SUFFIXES = tuple(suffix + side for suffix in DB_SUFFIXES for side in ("-journal", "-wal", "-shm"))
SQLITE_MAGIC = b"SQLite format 3\0"
STALE_TMP_S = 3600  # an unfinished archive nobody has written to for this long belongs to a dead run
ROOTS = ("state", "vault")
MAX_FILES = 200_000  # limits of an unpack: a damaged or hostile archive must not fill the disk
MAX_BYTES = 16 << 30


class BackupError(Exception):
    pass


@dataclass(frozen=True)
class BackupResult:
    path: Path
    files: int
    size: int
    removed: tuple[str, ...]
    unreadable: int = 0  # files or folders that could not be read and are NOT in the archive
    check: "VerifyResult | None" = None  # the check of the new archive; older ones are removed only if it passed
    recorded: bool = True  # created.json was written (the watcher reads it)

    @property
    def ok(self) -> bool:
        return self.check is not None and self.check.ok and not self.unreadable and self.recorded


@dataclass(frozen=True)
class VerifyResult:
    files: int
    roots: tuple[str, ...]
    problems: tuple[str, ...]

    @property
    def ok(self) -> bool:
        return not self.problems and "state" in self.roots


def backup_dir(state_dir: Path, override: Path | None = None) -> Path:
    return Path(override) if override else Path(state_dir) / BACKUP_DIR_NAME


def _inside(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
    except ValueError:
        return False
    return True


def _walk(root: Path, skip: list[Path], unreadable: list[str] | None = None, vault: Path | None = None):
    """(path, relative name) of every regular file and folder under root; no symlinks, no skipped trees.

    Folders that cannot be listed are noted in `unreadable` (audit F03): they are missing from the archive.
    Inside `vault` the files are the user's own: names of runtime files (run/, *.lock, *.tmp) mean nothing there.
    """
    def onerror(exc: OSError) -> None:
        if unreadable is not None and not isinstance(exc, FileNotFoundError):
            unreadable.append(str(exc.filename or "?"))

    for current, dirs, files in os.walk(root, followlinks=False, onerror=onerror):
        here = Path(current)
        runtime = vault is None or not _inside(here, vault)
        keep = []
        for name in sorted(dirs):
            sub = here / name
            if sub.is_symlink() or (runtime and here == root and name in SKIP_DIRS) or any(_inside(sub, s) for s in skip):
                continue
            keep.append(name)
            yield sub, sub.relative_to(root)
        dirs[:] = keep
        for name in sorted(files):
            path = here / name
            if name.endswith(DB_SIDE_SUFFIXES) or (runtime and name.endswith(SKIP_SUFFIXES)):
                continue
            try:
                mode = os.lstat(path).st_mode
            except FileNotFoundError:
                continue  # gone meanwhile
            except OSError:
                if unreadable is not None:
                    unreadable.append(str(path))  # counted, not silently left out (T-22)
                continue
            if stat.S_ISREG(mode):
                yield path, path.relative_to(root)


def _filtered(info: tarfile.TarInfo) -> tarfile.TarInfo:
    info.uid = info.gid = 0
    info.uname = info.gname = ""
    return info


def _is_sqlite(path: Path) -> bool:
    """The file starts like a SQLite database (an empty one does not and needs no special care)."""
    with open(path, "rb") as handle:
        return handle.read(len(SQLITE_MAGIC)) == SQLITE_MAGIC


def _add_sqlite(tar: tarfile.TarFile, path: Path, arcname: str) -> None:
    """A consistent copy of a SQLite database, made with the online backup API."""
    with tempfile.TemporaryDirectory(prefix="pa-backup-") as tmp:
        copy = Path(tmp) / "copy.db"
        # Read-write on purpose: a hot journal left by a crash must be rolled back first,
        # which a read-only connection refuses. The backup itself only reads.
        source = sqlite3.connect(path, timeout=5)
        try:
            target = sqlite3.connect(copy)
            try:
                source.backup(target)
            finally:
                target.close()
        finally:
            source.close()
        os.chmod(copy, 0o600)
        tar.add(copy, arcname=arcname, recursive=False, filter=_filtered)


def create_backup(state_dir: Path, vault_dir: Path, *, claude_config_dir: Path | None = None,
                  dest: Path | None = None, keep: int = DEFAULT_KEEP, now: float | None = None) -> BackupResult:
    state_dir, vault_dir = Path(state_dir), Path(vault_dir)
    if not state_dir.is_dir():
        raise BackupError("the state directory does not exist")
    keep = max(1, min(int(keep), MAX_KEEP))
    target_dir = backup_dir(state_dir, dest)
    # judged before the folder is touched: it is made private below, and it is left out of the archive
    if _inside(state_dir, target_dir) or _inside(vault_dir, target_dir):
        raise BackupError("the backup folder must not be or contain the state folder or the vault")
    target_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(target_dir, 0o700)
    # the state folder's own login stays out even when another Claude config directory is in use
    skip = [target_dir, state_dir / "claude-config"] + ([Path(claude_config_dir)] if claude_config_dir else [])
    with file_lock(target_dir / ".create"):  # one run at a time: rotation and created.json belong to it
        return _create_locked(state_dir, vault_dir, target_dir, skip, keep, now)


def _drop_stale_tmp(target_dir: Path) -> None:
    """Remove unfinished archives of a run that was killed; they hold private data and fill the disk."""
    for stale in target_dir.glob(".pa-backup-*.tar.gz.tmp"):
        try:
            if NAME_RE.fullmatch(stale.name[1:-len(".tmp")]) and time.time() - os.lstat(stale).st_mtime > STALE_TMP_S:
                stale.unlink()
        except OSError:
            pass


def _create_locked(state_dir: Path, vault_dir: Path, target_dir: Path, skip: list[Path], keep: int,
                   now: float | None) -> BackupResult:
    _drop_stale_tmp(target_dir)
    # a folder reached through a link is packed as what it points to; the link itself would make verify refuse the archive
    state_dir, vault_dir = state_dir.resolve(), vault_dir.resolve()
    inner = _inside(vault_dir, state_dir)
    sources = [("state", state_dir, vault_dir if inner and not _inside(state_dir, vault_dir) else None)]
    if vault_dir.is_dir() and not inner:
        sources.append(("vault", vault_dir, vault_dir))
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(time.time() if now is None else now))
    final = target_dir / f"pa-backup-{stamp}.tar.gz"
    if final.exists():
        raise BackupError(f"{final.name} exists already; try again in a second")
    tmp = target_dir / f".{final.name}.tmp"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except OSError as exc:
        _record_failure(target_dir, exc, 0, now)
        raise
    files = 0
    unreadable: list[str] = []
    try:
        with os.fdopen(fd, "wb") as raw, tarfile.open(fileobj=raw, mode="w:gz") as tar:
            for root_name, root, user_tree in sources:
                tar.add(root, arcname=root_name, recursive=False, filter=_filtered)
                for path, rel in _walk(root, skip, unreadable, user_tree):
                    arcname = f"{root_name}/{rel.as_posix()}"
                    own = root_name == "state" and path.parent == root
                    tar.inodes.clear()  # else the second of two hard-linked files becomes a link, which verify refuses
                    try:
                        folder = path.is_dir()
                        if not folder and path.suffix in DB_SUFFIXES and path.is_file() and (own or _is_sqlite(path)):
                            _add_sqlite(tar, path, arcname)
                        else:
                            tar.add(path, arcname=arcname, recursive=False, filter=_filtered)
                    except sqlite3.Error as exc:
                        if not own:
                            unreadable.append(arcname)  # a damaged database among the notes: no reason to have no backup
                            continue
                        raise BackupError(f"could not copy the database {rel.as_posix()}: {exc}") from None
                    except FileNotFoundError:
                        continue  # vanished while packing: normal for temp files
                    except OSError:
                        unreadable.append(arcname)  # e.g. no read permission: missing from the archive
                        continue
                    files += not folder
            raw.flush()
            os.fsync(raw.fileno())
        # checked before it gets its final name, so the watcher never sees a newest archive without its
        # record while the check runs (review 2, A5)
        check = verify_backup(tmp)
        if check.ok and check.files != files:
            check = replace(check, problems=(f"the archive holds {check.files} files, {files} were packed",))
        os.replace(tmp, final)
    except BaseException as exc:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        _record_failure(target_dir, exc, len(unreadable), now)
        raise
    good = check.ok and not unreadable
    bad = incomplete_names(target_dir)
    if not good:
        bad.add(final.name)
    removed = _rotate(target_dir, keep, bad, good)
    bad = {n for n in bad if n not in removed and (target_dir / n).exists()}
    recorded = record_created(target_dir, final.name, good, len(unreadable), check.problems, now=now, bad=bad)
    return BackupResult(final, files, final.stat().st_size, removed, len(unreadable), check, recorded)


def _record_failure(target_dir: Path, exc: BaseException, unreadable: int, now: float | None) -> None:
    """A run that ended without an archive, for the watcher; the names of the incomplete archives stay known.
    Best effort: the reason for the failure is what the caller has to see."""
    try:
        bad = {n for n in incomplete_names(target_dir) if (target_dir / n).exists()}
        record_created(target_dir, "", False, unreadable, (type(exc).__name__,), now=now, bad=bad)
    except OSError:
        pass


def newest_complete(target_dir: Path) -> Path | None:
    """The newest archive not recorded as incomplete in created.json (review 2, A6): what verify, extract
    and probe take without an ARCHIVE."""
    bad = incomplete_names(target_dir)
    complete = [a for a in list_backups(target_dir) if a.name not in bad]
    return complete[-1] if complete else None


def incomplete_names(target_dir: Path) -> set[str]:
    """Archives recorded as incomplete in created.json."""
    bad = (read_created(target_dir) or {}).get("bad")
    return {n for n in bad if isinstance(n, str)} if isinstance(bad, list) else set()


def list_backups(target_dir: Path) -> list[Path]:
    """Archives of our own name pattern, oldest first."""
    try:
        return sorted(p for p in Path(target_dir).iterdir() if NAME_RE.fullmatch(p.name) and p.is_file())
    except OSError:
        return []


def _rotate(target_dir: Path, keep: int, bad: set[str] | None = None, good_run: bool = True) -> tuple[str, ...]:
    """keep counts complete archives only (review 02.12.2026 on T-22). A good run removes every incomplete
    archive and the complete ones beyond keep; a bad run removes no complete archive and keeps at most
    MAX_BAD incomplete ones, so a file that stays unreadable cannot fill the disk."""
    bad = bad or set()
    archives = list_backups(target_dir)
    complete = [a for a in archives if a.name not in bad]
    incomplete = [a for a in archives if a.name in bad]
    if good_run:
        doomed = complete[:-keep] + incomplete
    else:
        doomed = incomplete[:-MAX_BAD] if len(incomplete) > MAX_BAD else []
    removed = []
    for old in doomed:
        try:
            old.unlink()
            removed.append(old.name)
        except OSError:
            pass
    return tuple(removed)


def verify_backup(path: Path) -> VerifyResult:
    problems: list[str] = []
    roots: set[str] = set()
    files = 0
    try:
        with gzip.open(path, "rb") as stream, tarfile.open(fileobj=stream, mode="r:") as tar:
            for member in tar:
                name = PurePosixPath(member.name)
                if name.is_absolute() or ".." in name.parts or not name.parts or name.parts[0] not in ROOTS:
                    problems.append(f"unexpected path in archive: {member.name[:80]!r}")
                    continue
                roots.add(name.parts[0])
                if member.isdir():
                    continue
                if not member.isreg():
                    problems.append(f"not a regular file: {member.name[:80]!r}")
                    continue
                handle = tar.extractfile(member)
                if handle is None:
                    problems.append(f"unreadable: {member.name[:80]!r}")
                    continue
                while handle.read(1 << 16):
                    pass
                files += 1
            # tarfile takes a damaged header for the end of the archive. Only zeros may follow, and reading on to
            # the end of the stream makes gzip compare its checksum and length.
            rest = False
            while chunk := stream.read(1 << 16):
                rest = rest or bool(chunk.strip(b"\0"))
            if rest:
                problems.append("the archive breaks off before its end")
    except (OSError, tarfile.TarError, EOFError, zlib.error) as exc:
        problems.append(f"archive cannot be read ({type(exc).__name__})")
    if not problems and "state" not in roots:
        problems.append("the archive holds no state directory")
    return VerifyResult(files, tuple(sorted(roots)), tuple(problems))


def extract_backup(path: Path, dest: Path) -> int:
    """Unpack a checked archive into an empty or new folder; returns the number of files.

    Never writes over live data: `dest` must not exist or be empty. Only regular files and folders
    are written (0600/0700), names were checked by verify_backup first. Switching the agent to the
    restored copy (PA_STATE_DIR) stays a manual step.
    """
    check = verify_backup(path)
    if not check.ok:
        raise BackupError("the archive did not pass the check: " + "; ".join(check.problems))
    dest = Path(dest)
    if dest.exists() and (not dest.is_dir() or any(dest.iterdir())):
        raise BackupError("the target folder must be new or empty")
    dest.mkdir(parents=True, exist_ok=True, mode=0o700)
    root = dest.resolve()
    files = total = 0
    with tarfile.open(path, mode="r:gz") as tar:
        for member in tar:
            total += max(0, member.size)
            if total > MAX_BYTES or files >= MAX_FILES:
                raise BackupError("the archive is larger than the limits of an unpack")
            target = (root / member.name).resolve()
            if root not in target.parents and target != root:
                raise BackupError("unexpected path in archive")  # verify_backup should have caught it
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True, mode=0o700)
                continue
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            handle = tar.extractfile(member)
            if handle is None:
                raise BackupError("unreadable member")
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "wb") as out:
                while chunk := handle.read(1 << 16):
                    out.write(chunk)
            os.utime(target, (member.mtime, member.mtime))
            files += 1
    return files


def _check_private(root: Path) -> None:
    """Every restored folder is 0700 and every file 0600, all owned by this user; then `root` itself is 0700."""
    me = os.getuid()
    for current, dirs, names in os.walk(root):
        for name in dirs:
            info = os.lstat(Path(current, name))
            if info.st_uid != me or stat.S_IMODE(info.st_mode) != 0o700:
                raise BackupError("a restored folder is not private and owned by this user")
        for name in names:
            info = os.lstat(Path(current, name))
            if info.st_uid != me or stat.S_IMODE(info.st_mode) != 0o600:
                raise BackupError("a restored file is not private and owned by this user")
    os.chmod(root, 0o700)


def _device_of(path: Path) -> int:
    """st_dev of the nearest existing folder at or above `path` (the disk a new folder would land on)."""
    probe = path
    while not probe.exists():
        if probe.parent == probe:
            break
        probe = probe.parent
    return os.stat(probe).st_dev


def _check_vault_target(vault_dest: Path, dest: Path) -> Path:
    """The vault target is judged before anything is unpacked: new or empty, private, apart from `dest`, same disk."""
    vault_dest = Path(vault_dest).absolute()
    if vault_dest.is_symlink() or (vault_dest.exists() and (not vault_dest.is_dir() or any(vault_dest.iterdir()))):
        raise BackupError("the vault target folder must be new or empty")
    if vault_dest.exists() and vault_dest.stat().st_uid != os.getuid():
        raise BackupError("the vault target folder belongs to another user")
    here, there = vault_dest.resolve(), dest.resolve()
    if here == there or there in here.parents or here in there.parents:
        raise BackupError("the vault target folder must lie apart from the state folder (neither inside the other)")
    if _device_of(vault_dest) != _device_of(dest.parent):  # the work folder lies next to `dest`
        raise BackupError("the vault target folder must be on the same disk as the state folder "
                          "(the restore is a rename, so it stays atomic)")
    return vault_dest


def restore_backup(path: Path, dest: Path, vault_dest: Path | None = None) -> tuple[int, bool]:
    """Restore an archive as the state folder `dest` (the future PA_STATE_DIR): (files, a vault was left behind).

    `dest` must be missing or empty and no running instance may hold it (S1 lock). The archive is unpacked
    into a hidden folder next to `dest` first, checked (owner, 0700/0600), then renamed onto `dest` in one
    step, so a failed restore leaves no half-filled state folder. Nothing is ever overwritten.

    An archive can hold a vault kept apart from the state folder. Without `vault_dest` it is not restored
    (the second value tells so; `extract_backup` can fetch it). With `vault_dest` (missing or empty, apart
    from `dest`, same disk) it is restored the same way, after the state folder; the target is judged before
    anything is unpacked. If only the vault step fails, the state folder is already in place: the error says so.
    """
    from .instance_lock import is_locked

    dest = Path(dest).absolute()
    if is_locked(dest):
        raise BackupError("the target folder is in use by a running instance")
    if dest.is_symlink() or (dest.exists() and (not dest.is_dir() or any(dest.iterdir()))):
        raise BackupError("the target folder must be new or empty")
    if dest.exists() and dest.stat().st_uid != os.getuid():
        raise BackupError("the target folder belongs to another user")
    if vault_dest is not None:
        vault_dest = _check_vault_target(vault_dest, dest)
        if "vault" not in verify_backup(path).roots:
            raise BackupError("the archive holds no separate vault folder (it lives inside the state folder or is absent)")
    dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    work = Path(tempfile.mkdtemp(prefix=".restore-", dir=dest.parent))  # 0700, same disk: the rename is atomic
    try:
        extract_backup(path, work)
        state, vault = work / "state", work / "vault"
        if not state.is_dir():
            raise BackupError("the archive holds no state directory")
        _check_private(state)
        if vault_dest is not None and vault.is_dir():
            _check_private(vault)  # also before the state folder moves: a bad vault must not leave a half restore
        os.replace(state, dest)  # onto a missing or empty folder; fails if an instance filled it meanwhile
        left_behind = vault.exists()
        if vault_dest is not None and vault.is_dir():
            try:
                vault_dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                os.replace(vault, vault_dest)
            except OSError as exc:
                raise BackupError("the state folder is restored, but the vault could not be put in place "
                                  f"({type(exc).__name__}); fetch it with `backup extract`") from exc
            left_behind = False
        count = sum(1 for p in dest.rglob("*") if p.is_file())
        if vault_dest is not None and not left_behind:
            count += sum(1 for p in vault_dest.rglob("*") if p.is_file())
        return count, left_behind
    finally:
        shutil.rmtree(work, ignore_errors=True)


PROBE_FILE = "probe.json"
CREATED_FILE = "created.json"  # outcome of the last backup run (T-22)
DEFAULT_MAX_AGE_H = 30.0
JSON_DIRS = ("state", "state/web")  # the state files the agent reads on start


@dataclass(frozen=True)
class ProbeResult:
    archive: str
    age_h: float | None
    files: int
    databases: int
    json_files: int
    problems: tuple[str, ...]

    @property
    def ok(self) -> bool:
        return not self.problems


def archive_time(path: Path) -> float:
    """When an archive was made: from its own name (pa-backup-YYYYmmdd-HHMMSS), else its mtime."""
    path = Path(path)
    if NAME_RE.fullmatch(path.name):
        try:
            return time.mktime(time.strptime(path.name[len("pa-backup-"):-len(".tar.gz")], "%Y%m%d-%H%M%S"))
        except ValueError:
            pass
    return path.stat().st_mtime


def _short(name: str) -> str:
    return name[:80]


def probe_backup(path: Path, *, now: float | None = None, max_age_h: float = DEFAULT_MAX_AGE_H) -> ProbeResult:
    """Restore an archive into a scratch folder beside it, check the result, remove the folder.

    Problems name files, never their contents. The live state is never touched.
    """
    path = Path(path)
    now = time.time() if now is None else now
    problems: list[str] = []
    try:
        age_h: float | None = max(0.0, (now - archive_time(path)) / 3600)
    except OSError:
        return ProbeResult(path.name, None, 0, 0, 0, ("the archive cannot be read",))
    if age_h > max_age_h:
        problems.append(f"the archive is {age_h:.0f} h old (limit {max_age_h:.0f} h)")
    check = verify_backup(path)
    if not check.ok:
        return ProbeResult(path.name, age_h, check.files, 0, 0, tuple(problems) + check.problems)
    for stale in path.parent.glob(".probe-*"):  # left by a probe that was killed; holds private data
        try:
            if stale.is_dir() and not stale.is_symlink() and now - stale.stat().st_mtime > 3600:
                shutil.rmtree(stale, ignore_errors=True)
        except OSError:
            pass
    work = Path(tempfile.mkdtemp(prefix=".probe-", dir=path.parent))  # 0700, same disk: no copy in /tmp
    databases = json_files = 0
    try:
        try:
            files = extract_backup(path, work)
        except (BackupError, OSError) as exc:
            return ProbeResult(path.name, age_h, 0, 0, 0, tuple(problems) + (f"extract failed: {exc}",))
        restored = [p for p in work.rglob("*") if p.is_file()]
        if files != check.files or len(restored) != check.files:
            problems.append(f"{len(restored)} files came back, the archive lists {check.files}")
        loose = [p for p in restored if stat.S_IMODE(p.stat().st_mode) != 0o600]
        if loose:
            problems.append(f"{len(loose)} restored files are not 0600")
        if (work / "state" / "claude-config").exists():
            problems.append("the archive holds the Claude Code login (claude-config/)")
        for db in sorted(p for p in restored if p.suffix in DB_SUFFIXES
                         and (p.parent == work / "state" or _is_sqlite(p))):  # the same distinction as when packing
            databases += 1
            name = _short(db.relative_to(work).as_posix())
            try:
                # immutable: nobody else uses the scratch copy, and a database in WAL mode needs no side files then
                conn = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro&immutable=1", uri=True)
                try:
                    verdict = conn.execute("PRAGMA integrity_check").fetchone()
                finally:
                    conn.close()
            except sqlite3.Error:
                verdict = None
            if not verdict or verdict[0] != "ok":
                problems.append(f"database damaged: {name}")
        for folder in JSON_DIRS:
            for item in sorted((work / folder).glob("*.json")):
                json_files += 1
                try:
                    json.loads(item.read_text(encoding="utf-8"))
                except (OSError, UnicodeDecodeError, ValueError):
                    problems.append(f"not readable as JSON: {_short(item.relative_to(work).as_posix())}")
        return ProbeResult(path.name, age_h, files, databases, json_files, tuple(problems))
    finally:
        shutil.rmtree(work, ignore_errors=True)


def record_probe(target_dir: Path, result: ProbeResult | None, *, now: float | None = None,
                 reason: str | None = None) -> bool:
    """Keep the last probe outcome for the watcher (0600, atomic, flushed to disk). None: no archive
    to probe. False if it could not be written (like record_created); the watcher then keeps the
    older record and reports a probe that is overdue."""
    from .statefiles import write_private_json

    target_dir = Path(target_dir)
    try:
        target_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError:
        return False
    data = {"version": 1, "time": round(time.time() if now is None else now),
            "archive": result.archive if result else None, "ok": bool(result and result.ok),
            "problems": list(result.problems if result else (reason or "no backup found",))[:10]}
    return write_private_json(target_dir, PROBE_FILE, data)


def record_created(target_dir: Path, archive: str, ok: bool, unreadable: int, problems: tuple[str, ...], *,
                   now: float | None = None, bad: set[str] | None = None) -> bool:
    """Keep the outcome of the last backup run for the watcher (0600, atomic), with the names of the
    incomplete archives still on disk (the rotation counts them apart). False if not written."""
    from .statefiles import write_private_json

    data = {"version": 1, "time": round(time.time() if now is None else now), "archive": archive, "ok": bool(ok),
            "unreadable": int(unreadable), "problems": list(problems)[:10], "bad": sorted(bad or ())[:MAX_BAD + 1]}
    return write_private_json(Path(target_dir), CREATED_FILE, data)


def _timed(data: object) -> bool:
    """A record with a usable time; a broken number beyond every float would raise in the watcher's arithmetic."""
    return isinstance(data, dict) and isinstance(data.get("time"), int) and 0 < data["time"] < 2**53


def read_created(target_dir: Path) -> dict | None:
    """The last recorded backup run, or None."""
    try:
        data = json.loads((Path(target_dir) / CREATED_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if _timed(data) else None


def read_probe(target_dir: Path) -> dict | None:
    """The last recorded probe, or None if there is none or it cannot be read."""
    try:
        data = json.loads((Path(target_dir) / PROBE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if _timed(data) else None


__all__ = ["BackupError", "BackupResult", "ProbeResult", "VerifyResult", "archive_time", "backup_dir",
           "create_backup", "extract_backup", "restore_backup", "list_backups", "probe_backup", "read_created", "read_probe",
           "incomplete_names", "newest_complete", "record_created", "record_probe", "verify_backup"]
