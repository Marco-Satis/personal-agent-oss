"""Change journal of the file root (package D3 of the file management, design MB622).

One JSON line per change the app made in the file root, kept in `<root>/.nightporch/journal.jsonl`
(the app folder is invisible to every listing; its name is locked, see files.APP_DIR). The journal
is what makes "undo" possible: each line carries the identity (device, inode, size, mtime) of what
was changed, so an undo can check that the object is still exactly what was changed before it
touches anything.

The journal is opened only through descriptors, like every other file access: the root descriptor,
then `.nightporch` (created 0700, must be a folder of this account on the root's device, not
writable by others), then the files inside with O_NOFOLLOW and a regular-file, one-link check.
Writers hold an exclusive flock on `.nightporch/lock` (bounded wait, then LimitError), so two
processes never interleave. The file keeps at most TRIM_AT lines and shrinks to KEEP_LINES by
writing a temporary file and renaming it over the journal (the app's own file, never user data).

The journal contains names (it is the user's own folder, mode 0600); it is never copied into the
audit log, the audit only gets the operation word, the actor and the catalog id.
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import stat
import time
from contextlib import contextmanager
from typing import Iterator

from . import fdtree, files
from .files import Busy, Root, RootError

log = logging.getLogger(__name__)

JOURNAL_FILE = "journal.jsonl"
JOURNAL_TMP = "journal.tmp"
LOCK_FILE = "lock"
MAX_JOURNAL_BYTES = 8 * 1024 * 1024
TRIM_AT = 400
KEEP_LINES = 200
UNDO_WINDOW = 50               # the last 50 changes can be undone
LOCK_WAIT_S = 10.0
UNDOABLE = ("rename", "move", "label", "copy", "mkdir", "upload")   # copy, mkdir, upload go to the trash (D5)


class JournalFile:
    """An open, locked journal. Created by `open_journal`; not usable after its `with` block."""

    def __init__(self, app_fd: int, fd: int) -> None:
        self._app, self._fd = app_fd, fd

    @property
    def app_fd(self) -> int:
        """The checked descriptor of `.nightporch` (valid while the lock is held; the caller never closes it)."""
        return self._app

    def entries(self) -> list[dict]:
        """All readable lines (a damaged line is skipped, never fatal), oldest first."""
        size = os.fstat(self._fd).st_size
        if size > MAX_JOURNAL_BYTES:
            raise RootError("the journal is too large")
        os.lseek(self._fd, 0, os.SEEK_SET)
        chunks: list[bytes] = []
        while True:
            chunk = os.read(self._fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        out: list[dict] = []
        for line in b"".join(chunks).decode("utf-8", "replace").splitlines():
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if isinstance(item, dict) and isinstance(item.get("seq"), int) and isinstance(item.get("op"), str):
                out.append(item)
        return out

    def append(self, entry: dict) -> int:
        """Add one line (op, who, identity, old and new place); returns its sequence number."""
        items = self.entries()
        if len(items) >= TRIM_AT:
            items = items[-KEEP_LINES:]
            self._rewrite(items)
        seq = max((e["seq"] for e in items), default=0) + 1
        line = json.dumps({"seq": seq, "ts": int(time.time()), **entry}, separators=(",", ":"), ensure_ascii=True)
        end = os.lseek(self._fd, 0, os.SEEK_END)
        if end > 0 and os.pread(self._fd, 1, end - 1) != b"\n":
            line = "\n" + line                                # review B5: a torn last line must not swallow this one
        fdtree.write_all(self._fd, (line + "\n").encode("ascii"))
        os.fsync(self._fd)
        return seq

    def _rewrite(self, items: list[dict]) -> None:
        tmp = os.open(JOURNAL_TMP, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC,
                      0o600, dir_fd=self._app)
        try:
            for item in items:
                fdtree.write_all(tmp, (json.dumps(item, separators=(",", ":"), ensure_ascii=True) + "\n").encode("ascii"))
            os.fsync(tmp)
        finally:
            os.close(tmp)
        os.rename(JOURNAL_TMP, JOURNAL_FILE, src_dir_fd=self._app, dst_dir_fd=self._app)
        os.close(self._fd)
        self._fd = -1                                         # review B6: never close a stale number twice
        self._fd = _open_journal_file(self._app)

    def close(self) -> None:
        if self._fd >= 0:
            os.close(self._fd)
            self._fd = -1


def _open_app_dir(root_fd: int, root: Root) -> int:
    try:
        os.mkdir(files.APP_DIR, 0o700, dir_fd=root_fd)
    except FileExistsError:
        pass
    except OSError:
        raise RootError("the journal folder cannot be created") from None
    try:
        fd = os.open(files.APP_DIR, fdtree.DIR_FLAGS, dir_fd=root_fd)
    except OSError:
        raise RootError("the journal folder is not usable") from None
    info = os.fstat(fd)
    if info.st_dev != root.dev or info.st_uid != os.geteuid() or info.st_mode & 0o022:
        os.close(fd)
        raise RootError("the journal folder is not usable")
    return fd


def _open_regular(app_fd: int, name: str, flags: int) -> int:
    try:
        # O_NONBLOCK: a pipe planted under this name must fail the S_ISREG check below, never block the open (F-14)
        fd = os.open(name, flags | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, 0o600, dir_fd=app_fd)
    except OSError:
        raise RootError("the journal is not usable") from None
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid():
        os.close(fd)
        raise RootError("the journal is not usable")
    return fd


def _open_journal_file(app_fd: int) -> int:
    return _open_regular(app_fd, JOURNAL_FILE, os.O_RDWR)


@contextmanager
def open_journal(root: Root) -> Iterator[JournalFile]:
    """The journal of a root, exclusively locked while the block runs (LimitError when it stays busy)."""
    root_fd = files.open_root(root)
    app = lock = fd = -1
    try:
        app = _open_app_dir(root_fd, root)
        lock = _open_regular(app, LOCK_FILE, os.O_RDWR)
        deadline = time.monotonic() + LOCK_WAIT_S
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise Busy("the journal is busy") from None
                time.sleep(0.02)
        fd = _open_journal_file(app)
        handle = JournalFile(app, fd)
        try:
            yield handle
        finally:
            handle.close()
    finally:
        for item in (lock, app, root_fd):
            if item >= 0:
                os.close(item)
