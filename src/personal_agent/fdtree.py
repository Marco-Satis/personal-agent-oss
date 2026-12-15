"""Shared building blocks for descriptor-relative file access (no policy, no state).

vault.py and files.py both walk directories through file descriptors and open every
component with O_NOFOLLOW, so a directory swapped for a symlink is refused instead of
followed. The flags and the small helpers live here once; the policy (what may be
opened, caps, locked names) stays with the callers.
"""

from __future__ import annotations

import errno
import os
from typing import Callable, Sequence

DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
CREATE_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
APPEND_FLAGS = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
# What open() reports for a symlink (ELOOP), a non-directory (ENOTDIR) or a FIFO without a reader (ENXIO).
UNSAFE_ERRNOS = (errno.ELOOP, errno.ENOTDIR, errno.ENXIO)


def unsafe_errno(exc: OSError) -> bool:
    return exc.errno in UNSAFE_ERRNOS


def write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        view = view[written:]


def open_chain(start_fd: int, parts: Sequence[str],
               check: Callable[[str, int], None] | None = None) -> int:
    """A new descriptor for start_fd/parts, every component opened with O_NOFOLLOW.

    start_fd stays open and belongs to the caller. check(part, fd) runs on each opened
    child (for example an st_dev comparison) and may raise; the descriptor is closed then.
    Raises OSError from open(); never returns a descriptor for a symlink.
    """
    fd = os.dup(start_fd)
    try:
        for part in parts:
            child = os.open(part, DIR_FLAGS, dir_fd=fd)
            try:
                if check is not None:
                    check(part, child)
            except BaseException:
                os.close(child)
                raise
            os.close(fd)
            fd = child
    except BaseException:
        os.close(fd)
        raise
    return fd
