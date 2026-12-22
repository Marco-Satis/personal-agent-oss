"""One process per state folder (MB630, finding S1).

`serve` takes an exclusive, non-blocking flock on <state dir>/run/instance.lock and keeps the file open until it
ends. A second `serve` on the same folder would share accounts, sessions and settings with the first, so it stops
with a clear message instead. The lock falls away by itself when the process dies. The file holds no data.
`is_locked` holds the lock for a moment while it looks, so `acquire` asks a few times before it gives up.
"""

from __future__ import annotations

import fcntl
import os
import stat
import time
from pathlib import Path

from .config import ConfigError

LOCK_DIR = "run"
LOCK_FILE = "instance.lock"
ATTEMPTS = 3
RETRY_S = 0.05
_FLAGS = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


class InstanceLock:
    def __init__(self, state_dir: Path) -> None:
        self.state_dir = Path(state_dir)
        self._fd: int | None = None

    def acquire(self) -> None:
        """Take the lock or raise ConfigError (message names the folder, never its path)."""
        from .plugins import prepare_state_dir

        problem = prepare_state_dir(self.state_dir)
        if problem:
            raise ConfigError(f"the state folder {self.state_dir.name!r} {problem}")
        run = self.state_dir / LOCK_DIR
        try:
            os.mkdir(run, 0o700)
        except FileExistsError:
            pass
        except OSError as exc:
            raise ConfigError(f"the state folder {self.state_dir.name!r}: cannot create run/ ({type(exc).__name__})") from None
        try:
            fd = os.open(run / LOCK_FILE, _FLAGS, 0o600)
        except OSError as exc:
            raise ConfigError(f"the state folder {self.state_dir.name!r}: cannot open the lock file "
                              f"({type(exc).__name__})") from None
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ConfigError(f"the state folder {self.state_dir.name!r}: the lock file is not a regular file")
            os.fchmod(fd, 0o600)
            for attempt in range(ATTEMPTS):
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:  # another instance, or only a look by is_locked()
                    if attempt == ATTEMPTS - 1:
                        raise
                    time.sleep(RETRY_S)
        except BlockingIOError:
            os.close(fd)
            raise ConfigError(f"the state folder {self.state_dir.name!r} is already used by another instance; "
                              "give every instance its own PA_STATE_DIR") from None
        except BaseException:
            os.close(fd)
            raise
        self._fd = fd

    def release(self) -> None:
        if self._fd is not None:
            os.close(self._fd)  # closing drops the flock
            self._fd = None


def is_locked(state_dir: Path) -> bool:
    """True if a running instance holds the lock of this folder. Creates nothing."""
    try:
        fd = os.open(Path(state_dir) / LOCK_DIR / LOCK_FILE, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        return False
    finally:
        os.close(fd)  # also drops a lock taken just now
    return False


__all__ = ["InstanceLock", "is_locked", "LOCK_DIR", "LOCK_FILE"]
