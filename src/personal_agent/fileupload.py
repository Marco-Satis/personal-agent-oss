"""Upload into the file root (package D4 of the file management, design MB622 stage 3).

The body of an upload is one raw stream (no multipart, no parser that interprets parts). It is first
written to `<root>/.nightporch/incoming/` (same file system, only through checked descriptors, created
with O_EXCL and O_NOFOLLOW, mode 0600, random temporary name, folder 0700 and ours), judged there, and
only then given its final name in one step that never replaces anything (files._rename_noreplace).

Rules the code enforces (not a prompt):

* The bytes that actually arrive are counted, not the announced length. More than the limit stops the
  stream at once; fewer than announced (the connection ended) removes the temporary file again; bytes
  that already wait behind the announced length are a refusal (`extra_waiting`).
* Name rules are those of every new name (files.check_name); the extension and the first bytes must
  agree for the known types (`magic`, supplied by the web layer so this module imports nothing from it).
* Quota per root and free space on the disk (never below RESERVE_FREE_BYTES) are judged before the first
  byte is read and again before the file gets its name.
* A taken name, also a look-alike (case, Unicode form), is a Conflict with a free suggestion; a name that
  appears in the last instant is a Conflict as well, never an overwrite.
* The only thing this module ever removes is an unfinished temporary file of its own in `incoming/`,
  found by its inode (own discard after a failed upload, and the sweep of leftovers older than an hour).
* A copy inside the root (`copy_file`) takes the same way: a crash leaves a leftover in `incoming/`, never
  half a file under the final name.
"""

from __future__ import annotations

import logging
import os
import secrets
import stat
import time
from typing import Callable

from . import fdtree, files
from .filejournal import _open_app_dir
from .files import (Conflict, FilesError, InvalidName, LimitError, NotFound, OpError, QuotaError, Root, RootError,
                    StaleError)

log = logging.getLogger(__name__)

MAX_UPLOAD_BYTES = files.MAX_COPY_BYTES      # 25 MB per file (= delivery cap); a copy of the file must always be possible
UPLOAD_CEILING_BYTES = 500 * 1024 * 1024     # design 3.5: the largest value the limit could ever be raised to
INCOMING_DIR = "incoming"
TEMP_PREFIX = "up-"
TEMP_MAX_AGE_S = 3600                        # an unfinished temporary file older than this is a leftover
SWEEP_LOOK_AT = 200                          # names looked at per sweep
CHUNK = 64 * 1024
COPY_CHUNK = 256 * 1024
HEAD_BYTES = 8192                            # the start of the file the type check looks at
MAX_SECONDS = 900                            # one upload may take this long, whatever the speed
MIN_RATE_BYTES_S = 10 * 1024                 # slower than this over a whole window is a stalled sender (it holds a slot)
MIN_RATE_WINDOW_S = 60


class TooLarge(FilesError):
    code = "too_large"


class BadLength(FilesError):
    """The announced length is not usable or the stream does not match it."""

    code = "bad_length"


class TypeMismatch(FilesError):
    """The first bytes do not fit the extension of the name."""

    code = "type_mismatch"


class Aborted(FilesError):
    """The sender stopped, was too slow or the connection broke."""

    code = "aborted"


class TooSlow(Aborted):
    """The sender delivered less than MIN_RATE_BYTES_S over a window of MIN_RATE_WINDOW_S seconds."""

    code = "too_slow"


MagicCheck = Callable[[str, bytes, bool], bool]


# --- the incoming folder ---------------------------------------------------------------------


def _open_incoming(root: Root, root_fd: int) -> int:
    """A descriptor for `.nightporch/incoming` (created 0700); RootError for anything unsafe."""
    app = _open_app_dir(root_fd, root)
    try:
        try:
            os.mkdir(INCOMING_DIR, 0o700, dir_fd=app)
        except FileExistsError:
            pass
        except OSError:
            raise RootError("the upload folder cannot be created") from None
        try:
            fd = os.open(INCOMING_DIR, fdtree.DIR_FLAGS, dir_fd=app)
        except OSError:
            raise RootError("the upload folder is not usable") from None
    finally:
        os.close(app)
    info = os.fstat(fd)
    if info.st_dev != root.dev or info.st_uid != os.geteuid() or info.st_mode & 0o022:
        os.close(fd)
        raise RootError("the upload folder is not usable")
    return fd


def _unlink_own(inc_fd: int, name: str, ident: tuple[int, int]) -> bool:
    """Remove the temporary file `name` only if it still is the inode `ident` (our own, unfinished one)."""
    seen = files._lstat_at(inc_fd, name)
    if seen is None or (seen.st_dev, seen.st_ino) != ident or not stat.S_ISREG(seen.st_mode):
        return False
    try:
        os.unlink(name, dir_fd=inc_fd)
    except OSError:
        log.warning("could not remove an unfinished upload")
        return False
    return True


def sweep_incoming(inc_fd: int, now: float) -> int:
    """Remove leftover temporary files (our prefix, a regular file of ours, older than TEMP_MAX_AGE_S)."""
    try:
        names = os.listdir(inc_fd)
    except OSError:
        return 0
    removed = 0
    for name in names[:SWEEP_LOOK_AT]:
        if not name.startswith(TEMP_PREFIX):
            continue
        info = files._lstat_at(inc_fd, name)
        if info is None or not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() \
                or now - info.st_mtime < TEMP_MAX_AGE_S:
            continue
        if _unlink_own(inc_fd, name, (info.st_dev, info.st_ino)):
            removed += 1
    return removed


def leftover_bytes(root: Root, now: float | None = None) -> int:
    """Bytes of unfinished temporary files in `incoming/` that no running upload can still own.

    An upload is over after MAX_SECONDS at the latest (and every write moves the modification time), so a
    temporary file of ours whose last change is older than that is a leftover (a crash, a killed
    process). It still fills the disk, so the quota counts it until the sweep removes it. The sweep runs
    here first: leftovers that fill the quota would otherwise block the very upload that sweeps them.
    Files that are younger count as zero: a running upload is judged against the quota by its announced length.
    """
    moment = time.time() if now is None else now
    try:
        root_fd = files.open_root(root)
    except FilesError:
        return 0
    try:
        inc_fd = _open_incoming(root, root_fd)
    except FilesError:
        return 0
    finally:
        os.close(root_fd)
    try:
        sweep_incoming(inc_fd, moment)
        total = 0
        try:
            names = os.listdir(inc_fd)
        except OSError:
            return 0
        for name in names[:SWEEP_LOOK_AT]:
            if not name.startswith(TEMP_PREFIX):
                continue
            info = files._lstat_at(inc_fd, name)
            if info is None or not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() \
                    or moment - info.st_mtime <= MAX_SECONDS:
                continue
            total += info.st_size
        return total
    finally:
        os.close(inc_fd)


class Incoming:
    """A received, still unnamed file. `close()` discards it unless it was committed (use it in `finally`)."""

    def __init__(self, inc_fd: int, tmp_name: str, fd: int, ident: tuple[int, int]) -> None:
        self.inc_fd, self.tmp_name, self.fd, self.ident = inc_fd, tmp_name, fd, ident
        self.size = 0
        self.committed = False
        self._closed = False

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            os.close(self.fd)
        except OSError:
            pass
        try:
            if not self.committed:
                _unlink_own(self.inc_fd, self.tmp_name, self.ident)
        finally:
            os.close(self.inc_fd)


# --- before the first byte ---------------------------------------------------------------------


def _open_target(root: Root, parent_parts: tuple[str, ...], name: str, size: int, room: int | None, *,
                 disk: int | None = None) -> tuple[int, str]:
    """(descriptor of the target folder, the checked name) after the limits and the name were judged.

    `disk` is what still has to be written (default: the whole size). The caller closes the descriptor.
    QuotaError: the quota or the free space of the disk is used up; Conflict: the name is taken (also by a look-alike) and `suggestion` names a free one.
    """
    name = files.check_name(name)
    parent_parts = files.safe_parts(parent_parts)
    if len(parent_parts) + 1 > files.MAX_DEPTH:
        raise LimitError("folders are nested too deep")
    if room is not None and size > room:
        raise QuotaError("the file area is full")
    root_fd = files.open_root(root)
    try:
        dst = files._open_dir_parts(root_fd, root, parent_parts)
    finally:
        os.close(root_fd)
    try:
        vfs = os.fstatvfs(dst)
        if vfs.f_bavail * vfs.f_frsize - (size if disk is None else disk) < files.RESERVE_FREE_BYTES:
            raise QuotaError("not enough free space on the disk")
        files._guard_free(dst, name, files._names(dst), is_dir=False)
    except BaseException:
        os.close(dst)
        raise
    return dst, name


def preflight(root: Root, parent_parts: tuple[str, ...], name: str, size: int, *, room: int | None) -> str:
    """Judge folder, name, quota and disk before anything is read; returns the checked name."""
    dst, name = _open_target(root, parent_parts, name, size, room)
    os.close(dst)
    return name


# --- receiving ------------------------------------------------------------------------------


def _new_incoming(root: Root, now: float) -> Incoming:
    """A new empty temporary file in `incoming/` (leftovers are swept first); the caller closes it."""
    root_fd = files.open_root(root)
    try:
        inc_fd = _open_incoming(root, root_fd)
    finally:
        os.close(root_fd)
    try:
        sweep_incoming(inc_fd, now)
        tmp_name = TEMP_PREFIX + secrets.token_hex(16)
        try:
            fd = os.open(tmp_name, fdtree.CREATE_FLAGS, 0o600, dir_fd=inc_fd)
        except OSError as exc:
            raise files.write_error(exc) from None
        try:
            mine = os.fstat(fd)
        except BaseException:
            os.close(fd)                                      # no leaked descriptor when fstat fails
            raise
    except BaseException:
        os.close(inc_fd)
        raise
    return Incoming(inc_fd, tmp_name, fd, (mine.st_dev, mine.st_ino))


def receive(root: Root, read: Callable[[int], bytes], length: int, name: str, *, magic: MagicCheck,
            limit: int | None = None, extra_waiting: Callable[[], bool] | None = None,
            clock: Callable[[], float] = time.monotonic, now: Callable[[], float] = time.time) -> Incoming:
    """Read exactly `length` bytes from `read` into a new temporary file in `incoming/`.

    Raises TooLarge (over the limit), BadLength (more bytes than announced, or a size that does not
    add up), TypeMismatch (first bytes against the extension) and Aborted (sender gone or too slow);
    in every failure the temporary file is gone again. The returned Incoming is the caller's to close.
    """
    cap = min(MAX_UPLOAD_BYTES if limit is None else int(limit), UPLOAD_CEILING_BYTES)
    if not isinstance(length, int) or isinstance(length, bool) or length < 0:
        raise BadLength("the length is not valid")
    if length > cap:
        raise TooLarge("the file is larger than the allowed size")
    name = files.check_name(name)
    incoming = _new_incoming(root, now())
    try:
        _stream(incoming, read, length, name, cap, magic, extra_waiting, clock)
        return incoming
    except BaseException:
        incoming.close()
        raise


def _stream(incoming: Incoming, read: Callable[[int], bytes], length: int, name: str, cap: int,
            magic: MagicCheck, extra_waiting: Callable[[], bool] | None, clock: Callable[[], float]) -> None:
    if length == 0 and not magic(name, b"", True):
        raise TypeMismatch("the content does not fit the file type")
    got, head, checked = 0, bytearray(), length == 0
    window_start, window_got = clock(), 0
    deadline = window_start + MAX_SECONDS
    while got < length:
        moment = clock()
        if moment > deadline:
            raise Aborted("the upload took too long")
        if moment - window_start >= MIN_RATE_WINDOW_S:
            if got - window_got < MIN_RATE_BYTES_S * MIN_RATE_WINDOW_S:
                raise TooSlow("the upload is too slow")      # frees the transfer slot for others
            window_start, window_got = moment, got
        try:
            chunk = read(min(CHUNK, length - got))
        except (OSError, ValueError):
            raise Aborted("the connection broke") from None
        if not chunk:
            raise Aborted("the connection ended before the announced length")
        if len(chunk) > length - got:
            raise BadLength("more bytes than announced")
        got += len(chunk)
        if got > cap:
            raise TooLarge("the file is larger than the allowed size")
        if not checked:
            head += chunk[:HEAD_BYTES - len(head)]
            if len(head) >= min(HEAD_BYTES, length):
                checked = True
                if not magic(name, bytes(head), length <= HEAD_BYTES):
                    raise TypeMismatch("the content does not fit the file type")
        try:
            fdtree.write_all(incoming.fd, chunk)
        except OSError as exc:
            raise files.write_error(exc) from None
    if extra_waiting is not None and extra_waiting():
        raise BadLength("more bytes than announced")
    try:
        os.fsync(incoming.fd)
    except OSError as exc:
        raise files.write_error(exc) from None
    if os.fstat(incoming.fd).st_size != length:
        raise BadLength("the stored size does not match")
    incoming.size = length


# --- giving the file its name --------------------------------------------------------------------


def commit(root: Root, incoming: Incoming, parent_parts: tuple[str, ...], name: str, *,
           room: int | None) -> tuple[os.stat_result, str]:
    """Give the received file its final name below a folder; returns (its stat, the name used).

    The limits and the name are judged again now (time has passed); the bytes are on the disk already, so
    its free space is not charged with them a second time. The name is taken by
    renameat2(RENAME_NOREPLACE) or its portable fallback, so a name that appeared in the last
    instant is a Conflict, never an overwrite. The file ends up 0640 without any execute bit.
    """
    dst, name = _open_target(root, parent_parts, name, incoming.size, room, disk=0)
    try:
        os.fchmod(incoming.fd, 0o640)
        files._hook("upload", name)
        try:
            files._rename_noreplace(incoming.inc_fd, incoming.tmp_name, dst, name, is_dir=False,
                                    expect=incoming.ident)
        except FileExistsError:
            raise Conflict("name taken", files.suggest_name(name, files._names(dst))) from None
        except StaleError:
            raise
        except OSError:
            raise OpError("the file system refused the change") from None
        incoming.committed = True                  # the temporary name is gone: nothing left to discard
        after = files._lstat_at(dst, name)
        if after is None or (after.st_dev, after.st_ino) != incoming.ident:
            raise StaleError("the file changed while it was stored")
        return after, name
    finally:
        os.close(dst)


# --- a copy inside the root ------------------------------------------------------------------------


def copy_file(root: Root, src_parts: tuple[str, ...], dst_parent_parts: tuple[str, ...], name: str,
              expect: tuple[int, int], *, room: int | None = None) -> tuple[os.stat_result, str]:
    """Copy a regular file into a folder of the same root under a free name; returns (the copy's stat, the name used).

    The bytes are written and synced in `incoming/` and get their name by `commit`, so neither a failure
    nor a crash leaves half a copy under the final name. `expect` is the (device, inode) the caller
    believes lives at src_parts; a source that changes while it is read is StaleError. `room` is the
    free quota in bytes (None = unchecked).
    """
    name = files.check_name(name)
    src_parts = files.safe_parts(src_parts)
    if not src_parts:
        raise NotFound()
    src, st = files._open_checked(root, src_parts, files.MAX_COPY_BYTES)
    try:
        if not stat.S_ISREG(st.st_mode):
            raise InvalidName("only files can be copied")
        if (st.st_dev, st.st_ino) != tuple(expect):
            raise StaleError("the file changed or is gone")
        name = preflight(root, dst_parent_parts, name, st.st_size, room=room)
        incoming = _new_incoming(root, time.time())
        try:
            copied = 0
            try:
                while copied < st.st_size:        # never more than the size seen at the start: a growing file ends here
                    chunk = os.read(src, min(COPY_CHUNK, st.st_size - copied))
                    if not chunk:
                        break
                    copied += len(chunk)
                    fdtree.write_all(incoming.fd, chunk)
                os.fsync(incoming.fd)
            except OSError as exc:
                raise files.write_error(exc) from None
            again = os.fstat(src)
            if (again.st_size, again.st_mtime_ns) != (st.st_size, st.st_mtime_ns) or copied != st.st_size:
                raise StaleError("the file changed while it was copied")
            incoming.size = copied
            return commit(root, incoming, dst_parent_parts, name, room=room)
        finally:
            incoming.close()
    finally:
        os.close(src)
