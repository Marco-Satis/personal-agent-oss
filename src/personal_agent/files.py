"""File management core: one root folder, descriptor-relative access, no network, no UI.

Package D0/D1a of the file management (design MB622). The module `files` is off by default
and nothing here runs at import: the root folder is only created by `setup_root_dir`, on
explicit request.

Rules the code enforces (not a prompt):

* The code knows no absolute path except while a root is registered. Everything else is a
  relative path below the root, walked component by component with O_NOFOLLOW from the root
  descriptor; a symlink, a mount boundary (st_dev), a FIFO or a file with more than one hard
  link is "not found".
* A fixed deny list of secret places and names is invisible: never listed, never opened, and
  the answer is the same NotFound as for a missing entry (404-like, no existence oracle).
* Names are checked, never silently repaired (NFC is the only normalisation).
* Callers get opaque file ids (keyed hash of device and inode), never paths, plus an ETag.
"""

from __future__ import annotations

import base64
import errno
import fnmatch
import hashlib
import hmac
import logging
import os
import stat
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Sequence

from . import fdtree
from .textsafe import is_unsafe

log = logging.getLogger(__name__)

ROOT_NAME = "Nightporch-Dateien"
MAX_ROOTS = 1                       # more roots only with Marco's own decision and a separate commit
APP_DIR = ".nightporch"             # journal, trash, incoming: owned by the app, invisible to everybody

MAX_NAME_BYTES = 255
MAX_DEPTH = 12
MAX_PATH_CHARS = 4096
PAGE_ENTRIES = 200
MAX_DIR_ENTRIES = 5000              # a directory is read at most this far; the page says "truncated"
MAX_REGISTER_SCAN = 20_000          # entries looked at when a root is registered
MAX_READ_BYTES = 25 * 1024 * 1024   # absolute ceiling of read_file (callers pass lower caps)

LOCKED_DIRS = frozenset((
    ".ssh", ".gnupg", ".aws", ".kube", ".docker", ".claude", ".config", ".git", "secrets", APP_DIR,
    ".vscode", ".idea",             # protected parts of approval.PROTECTED_PARTS
))
LOCKED_PATTERNS = (
    ".env", ".env.*", "*.env", ".envrc", ".netrc", ".pgpass", ".npmrc", ".pypirc", "credentials*",
    "id_rsa*", "id_ed25519*", "id_ecdsa*", "*.pem", "*.key", "*.p12", "*.pfx", "*.kdbx", "*.kdb",
    "*.keyx", "*.asc", "*.gpg", "known_hosts", "authorized_keys", "shadow", "passwd", "*.sqlite",
    "users.json", "audit.jsonl", ".mcp.json", ".claude.json",
)
# Never a root, never inside a root: a root must lie below the home directory anyway.
FORBIDDEN_ROOT_PREFIXES = (
    "/etc", "/proc", "/sys", "/dev", "/boot", "/root", "/var/lib", "/usr", "/bin", "/sbin", "/lib", "/lib64",
    "/run", "/opt", "/srv", "/mnt", "/media",
)
RESERVED_NAMES = frozenset(
    ["con", "prn", "aux", "nul"] + [f"com{i}" for i in range(1, 10)] + [f"lpt{i}" for i in range(1, 10)]
)


class FilesError(Exception):
    """Base class; `code` is stable for callers: invalid, not_found, limit, root, stale."""

    code = "invalid"


class InvalidName(FilesError):
    code = "invalid"


class NotFound(FilesError):
    """Missing, locked, hidden, outside the root or unsafe: the caller cannot tell which."""

    code = "not_found"


class LimitError(FilesError):
    code = "limit"


class RootError(FilesError):
    code = "root"


class StaleError(FilesError):
    code = "stale"


# --- names -----------------------------------------------------------------------------


def fold(name: str) -> str:
    """The comparison form of a name: NFKC, case-folded (look-alikes collide)."""
    return unicodedata.normalize("NFKC", name).casefold()


def is_locked_name(name: str) -> bool:
    """Whether a single name is on the deny list (also for look-alike spellings)."""
    key = fold(name)
    if key in LOCKED_DIRS:
        return True
    return any(fnmatch.fnmatchcase(key, pattern) for pattern in LOCKED_PATTERNS)


def is_visible_name(name: str) -> bool:
    """Not hidden (no leading dot), not locked, free of control and invisible characters."""
    return bool(name) and not name.startswith(".") and not is_locked_name(name) \
        and not any(is_unsafe(ch) for ch in name)


def show_name(name: str) -> str:
    """The name with unsafe characters made visible (\\u{...}), for messages and approval cards."""
    out = []
    for ch in name:
        out.append(f"\\u{{{ord(ch):x}}}" if (is_unsafe(ch) or ch == "\\") else ch)
    return "".join(out)


def check_name(name: str) -> str:
    """The NFC form of a valid new file or folder name; raises InvalidName, never repairs."""
    if not isinstance(name, str) or not name:
        raise InvalidName("empty name")
    name = unicodedata.normalize("NFC", name)
    if any(is_unsafe(ch) or ch in "/\\\x00" for ch in name):
        raise InvalidName("control, invisible or separator character in the name")
    if len(name.encode("utf-8")) > MAX_NAME_BYTES:
        raise InvalidName("name longer than 255 bytes")
    if name in (".", "..") or name.startswith(".") or name.startswith("-") or name.startswith(" "):
        raise InvalidName("name starts with a dot, a dash or a space")
    if name.endswith(".") or name.endswith(" ") or not name.strip():
        raise InvalidName("name ends with a dot or a space")
    if fold(name).split(".", 1)[0].rstrip() in RESERVED_NAMES:
        raise InvalidName("reserved name")
    if is_locked_name(name):
        raise InvalidName("name is reserved for secrets or the app")
    return name


def name_collides(name: str, existing: Iterable[str]) -> bool:
    """Whether name equals an existing one up to case or Unicode variant."""
    key = fold(name)
    return any(fold(other) == key for other in existing)


def safe_parts(rel: str | Sequence[str]) -> tuple[str, ...]:
    """Relative path as components. "" and "." are the root itself. Raises NotFound for anything unsafe.

    `..`, absolute paths, empty components, backslashes, NUL and control characters are rejected,
    and so is every component that is hidden or locked (the caller must not learn which).
    """
    if isinstance(rel, str):
        if len(rel) > MAX_PATH_CHARS:
            raise NotFound()
        if rel in ("", "."):
            return ()
        if rel.startswith("/"):
            raise NotFound()
        parts = tuple(rel.split("/"))
    else:
        parts = tuple(rel)
    if len(parts) > MAX_DEPTH:
        raise NotFound()
    for part in parts:
        if (not isinstance(part, str) or part in ("", ".", "..") or "\\" in part or "/" in part
                or not is_visible_name(part) or len(part.encode("utf-8", "surrogatepass")) > MAX_NAME_BYTES):
            raise NotFound()
    return parts


# --- roots -----------------------------------------------------------------------------


@dataclass(frozen=True)
class Root:
    """A registered root: its real path and the identity (device, inode) it had when registered."""

    path: str
    dev: int
    ino: int
    label: str = ROOT_NAME


def default_root_path(home: Path) -> Path:
    return Path(home) / ROOT_NAME


def setup_root_dir(home: Path) -> Path:
    """Create ~/Nightporch-Dateien (0750) if it is missing. Only called on explicit setup.

    Refuses a symlink or a non-directory at that place. Returns the path; never touches
    anything below an existing folder.
    """
    path = default_root_path(home)
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        os.mkdir(path, 0o750)
        return path
    if not stat.S_ISDIR(info.st_mode):
        raise RootError("the root place is a symlink or not a directory")
    return path


def _is_below(path: str, base: str) -> bool:
    return path != base and path.startswith(base.rstrip("/") + "/")


def _is_or_below(path: str, base: str) -> bool:
    return path == base or _is_below(path, base)


def register_root(path: str | Path, *, home: Path, protected: Sequence[str | Path] = (),
                  existing: Sequence[Root] = ()) -> Root:
    """Validate a candidate root and return it; raises RootError with a short reason.

    The root must be a real directory (no symlink in its path) strictly below `home`, owned by or
    writable for this account, must not be (or contain, or lie in) a protected place such as the
    state folder or ~/.claude, and must not contain a locked place (so nobody can register a
    harmless-looking root over a folder that holds keys). Only MAX_ROOTS roots exist.
    """
    if len(existing) >= MAX_ROOTS:
        raise RootError("only one root is allowed")
    candidate = os.path.abspath(os.fspath(path))
    try:
        real = os.path.realpath(candidate)
        real_home = os.path.realpath(os.fspath(home))
        info = os.lstat(real)
    except OSError:
        raise RootError("root does not exist") from None
    if real != candidate:
        raise RootError("a symlink in the root path is not allowed")
    if not stat.S_ISDIR(info.st_mode):
        raise RootError("root is not a directory")
    if real == "/" or any(_is_or_below(real, prefix) for prefix in FORBIDDEN_ROOT_PREFIXES):
        raise RootError("system folders cannot be a root")
    if not _is_below(real, real_home):
        raise RootError("root must lie below the home folder")
    for name in (".ssh", ".gnupg", ".aws", ".claude", ".config", ".kube", ".docker"):
        if _is_or_below(real, os.path.join(real_home, name)):
            raise RootError("a secrets folder cannot be a root")
    for place in protected:
        place_real = os.path.realpath(os.fspath(place))
        if _is_or_below(real, place_real) or _is_or_below(place_real, real):
            raise RootError("a protected folder is the root or lies inside it")
    for other in existing:
        if _is_or_below(real, other.path) or _is_or_below(other.path, real):
            raise RootError("roots must not overlap")
    if info.st_uid != os.geteuid() and not os.access(real, os.W_OK):
        raise RootError("root is neither owned nor writable")
    root = Root(real, info.st_dev, info.st_ino)
    _reject_locked_inside(root)
    return root


def _reject_locked_inside(root: Root) -> None:
    """Walk the root without following links; any locked entry (outside the app dir) rejects it."""
    budget = [MAX_REGISTER_SCAN]
    fd = open_root(root)
    try:
        _scan_locked(fd, root.dev, 0, budget)
    finally:
        os.close(fd)


def _scan_locked(fd: int, dev: int, depth: int, budget: list[int]) -> None:
    try:
        with os.scandir(fd) as it:
            entries = list(it)
    except OSError:
        raise RootError("root cannot be read") from None
    for entry in entries:
        budget[0] -= 1
        if budget[0] < 0:
            raise RootError("root is too large to verify")
        name = entry.name
        if depth == 0 and name == APP_DIR:
            continue
        if is_locked_name(name):
            raise RootError("root contains a locked place (keys, secrets or settings)")
        try:
            if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                continue
            if entry.stat(follow_symlinks=False).st_dev != dev or depth >= MAX_DEPTH:
                continue
            child = os.open(name, fdtree.DIR_FLAGS, dir_fd=fd)
        except OSError:
            continue
        try:
            _scan_locked(child, dev, depth + 1, budget)
        finally:
            os.close(child)


def open_root(root: Root) -> int:
    """A descriptor for the root directory; RootError when it is no longer the registered one."""
    try:
        fd = os.open(root.path, fdtree.DIR_FLAGS)
    except OSError:
        raise RootError("root is not available") from None
    info = os.fstat(fd)
    if (info.st_dev, info.st_ino) != (root.dev, root.ino):
        os.close(fd)
        raise RootError("root changed (device or inode differs)")
    return fd


# --- ids and etags ---------------------------------------------------------------------


def new_id_key() -> bytes:
    return os.urandom(32)


def file_id(key: bytes, dev: int, ino: int) -> str:
    """Opaque id (`f_` + 16 base32 characters): keyed hash of device and inode, no path inside."""
    digest = hmac.new(key, f"{dev}:{ino}".encode(), hashlib.sha256).digest()
    return "f_" + base64.b32encode(digest[:10]).decode().lower()


def make_etag(fid: str, ino: int, mtime_ns: int, size: int) -> str:
    """Version stamp (id, inode, mtime, size): a changed file has a different ETag."""
    raw = f"{fid}:{ino}:{mtime_ns}:{size}".encode()
    return hashlib.sha256(raw).hexdigest()[:16]


@dataclass(frozen=True)
class Entry:
    id: str
    name: str
    kind: str          # "file" or "dir"
    size: int
    mtime: float
    etag: str
    parts: tuple[str, ...] = field(default=(), repr=False)   # relative path, for the catalog; never sent out
    dev: int = field(default=0, repr=False)                  # device, inode and exact mtime: catalog only
    ino: int = field(default=0, repr=False)
    mtime_ns: int = field(default=0, repr=False)

    def public(self) -> dict:
        """What may leave the process: no path, no inode."""
        return {"id": self.id, "name": self.name, "kind": self.kind, "size": self.size,
                "mtime": self.mtime, "etag": self.etag}


@dataclass(frozen=True)
class Page:
    entries: tuple[Entry, ...]
    total: int          # visible entries seen (capped by MAX_DIR_ENTRIES)
    truncated: bool     # the directory had more entries than were read
    next_offset: int | None


# --- access ----------------------------------------------------------------------------

# Test hook: called as hook(stage, name) between two steps, so a race can be played deterministically.
_race_hook: Callable[[str, str], None] | None = None


def _hook(stage: str, name: str) -> None:
    if _race_hook is not None:
        _race_hook(stage, name)


def _open_dir_parts(root_fd: int, root: Root, parts: Sequence[str]) -> int:
    def check(part: str, fd: int) -> None:
        if os.fstat(fd).st_dev != root.dev:
            raise NotFound()

    _hook("dir", "/".join(parts))
    try:
        return fdtree.open_chain(root_fd, parts, check)
    except OSError:
        raise NotFound() from None


def _entry_from_stat(key: bytes, name: str, parts: tuple[str, ...], info: os.stat_result) -> Entry:
    kind = "dir" if stat.S_ISDIR(info.st_mode) else "file"
    fid = file_id(key, info.st_dev, info.st_ino)
    size = 0 if kind == "dir" else info.st_size
    return Entry(fid, name, kind, size, info.st_mtime,
                 make_etag(fid, info.st_ino, info.st_mtime_ns, size), parts,
                 info.st_dev, info.st_ino, info.st_mtime_ns)


def _usable(info: os.stat_result, root: Root) -> bool:
    """Regular file with one link or a directory, on the root's device."""
    if info.st_dev != root.dev:
        return False
    if stat.S_ISDIR(info.st_mode):
        return True
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1


def read_dir(root: Root, rel: str | Sequence[str], key: bytes) -> tuple[list[Entry], bool]:
    """All visible entries of a folder (folders first, then by name) and whether it was cut at MAX_DIR_ENTRIES.

    Locked, hidden, linked (symlink, hard link), foreign-device and special entries are left out
    as if they did not exist. Used by list_dir (paging) and by the catalog (D1b).
    """
    parts = safe_parts(rel)
    root_fd = open_root(root)
    try:
        dir_fd = _open_dir_parts(root_fd, root, parts)
    finally:
        os.close(root_fd)
    found: list[Entry] = []
    truncated = False
    try:
        try:
            with os.scandir(dir_fd) as it:
                for count, dentry in enumerate(it):
                    if count >= MAX_DIR_ENTRIES:
                        truncated = True
                        break
                    name = dentry.name
                    if not is_visible_name(name):
                        continue
                    try:
                        info = dentry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if not _usable(info, root):
                        continue
                    found.append(_entry_from_stat(key, name, parts + (name,), info))
        except OSError:
            raise NotFound() from None
    finally:
        os.close(dir_fd)
    found.sort(key=lambda e: (e.kind != "dir", e.name.casefold(), e.name))
    return found, truncated


def list_dir(root: Root, rel: str | Sequence[str], key: bytes, *, offset: int = 0,
             limit: int = PAGE_ENTRIES) -> Page:
    """One page (at most PAGE_ENTRIES) of read_dir."""
    limit = max(1, min(int(limit), PAGE_ENTRIES))
    offset = max(0, int(offset))
    found, truncated = read_dir(root, rel, key)
    page = found[offset:offset + limit]
    more = offset + limit < len(found)
    return Page(tuple(page), len(found), truncated, offset + limit if more else None)


def _open_checked(root: Root, parts: tuple[str, ...], cap: int | None) -> tuple[int, os.stat_result]:
    """Open the last component through its parent descriptor and judge it with fstat.

    Returns (fd, stat) for a directory or a regular single-link file on the root's device.
    The caller closes fd. Everything else is NotFound; a too big file is LimitError.
    """
    if not parts:
        fd = open_root(root)
        return fd, os.fstat(fd)
    root_fd = open_root(root)
    try:
        parent = _open_dir_parts(root_fd, root, parts[:-1])
    finally:
        os.close(root_fd)
    try:
        _hook("open", parts[-1])
        try:
            fd = os.open(parts[-1], fdtree.READ_FLAGS, dir_fd=parent)
        except OSError as exc:
            if exc.errno in fdtree.UNSAFE_ERRNOS or exc.errno in (errno.ENOENT, errno.EACCES, errno.EISDIR):
                raise NotFound() from None
            raise
    finally:
        os.close(parent)
    try:
        info = os.fstat(fd)
        if not _usable(info, root):
            raise NotFound()
        if cap is not None and stat.S_ISREG(info.st_mode) and info.st_size > cap:
            raise LimitError("file is larger than the allowed size")
        return fd, info
    except BaseException:
        os.close(fd)
        raise


def info(root: Root, rel: str | Sequence[str], key: bytes) -> Entry:
    """Metadata of one entry, judged on its open descriptor (fstat), not on a path."""
    parts = safe_parts(rel)
    fd, st = _open_checked(root, parts, None)
    os.close(fd)
    name = parts[-1] if parts else root.label
    return _entry_from_stat(key, name, parts, st)


def read_file(root: Root, rel: str | Sequence[str], key: bytes, cap: int, *,
              expect_etag: str | None = None) -> tuple[bytes, Entry]:
    """The content of a regular file, read through the checked descriptor.

    cap is the largest size accepted (at most MAX_READ_BYTES). expect_etag set and different
    gives StaleError (the caller refreshes its listing instead of guessing).
    """
    parts = safe_parts(rel)
    if not parts:
        raise NotFound()
    cap = max(0, min(int(cap), MAX_READ_BYTES))
    fd, st = _open_checked(root, parts, cap)
    try:
        if not stat.S_ISREG(st.st_mode):
            raise NotFound()
        entry = _entry_from_stat(key, parts[-1], parts, st)
        if expect_etag is not None and expect_etag != entry.etag:
            raise StaleError("the file changed")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, min(65536, cap + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > cap:
                raise LimitError("file is larger than the allowed size")
        return b"".join(chunks), entry
    finally:
        os.close(fd)
