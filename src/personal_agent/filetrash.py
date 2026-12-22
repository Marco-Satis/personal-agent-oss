"""Trash of the file root (package D5 of the file management): the one place that deletes user data.

Putting something "into the trash" is a rename into `<root>/.nightporch/trash/<YYYY-MM-DD>/<name>`
(same file system, never overwriting). Permanent deletion of the person's files exists only here, only
below that folder, and only for entries the trash index knows. (Other modules unlink only what they
created themselves: their own temporary and partial files under `.nightporch/`, never the person's data;
the pin test in `tests/test_files_trash.py` holds the allowed sites.) Nothing outside `.nightporch/trash/`
is ever unlinked or removed by this module: every function takes a checked descriptor (or the registered
Root, from which the root descriptor is opened and verified by device and inode) plus a bare name,
never a path.

Rules the code enforces (not a prompt):

* The trash folder and the day folders are created 0700, must belong to this account, lie on the
  root's device and must not be writable by others; a symlink at any of those places is refused
  (O_NOFOLLOW on every open).
* The authoritative list of what is in the trash is `<root>/.nightporch/trash.json` (number, origin,
  name, size, deletion time, trigger). The change journal trims itself after a few hundred lines, so
  it cannot hold the 30-day clock; the index can. It is read through a descriptor with O_NOFOLLOW,
  size-capped and rewritten by writing `trash.tmp` and renaming it over the index. Every change to
  it happens while the journal's flock is held (callers use `filejournal.open_journal`).
* Permanent deletion of a folder is iterative (an explicit stack), bounded in depth and count, never
  follows a symlink (a symlink inside is removed as a name, its target is not touched), and refuses
  to cross onto another device. Each unlink/rmdir re-checks the entry (inode and type) right before.
* An entry whose object was lost from the trash folder is simply gone. An object in a day folder that the
  index does not know is adopted by `Store.reconcile` and then follows the same 30-day clock, so a file
  put there by hand can be deleted too; only one that cannot be adopted (odd name, special file, over a
  limit) is left alone.
* The module imports no web, network or subprocess code and no `shutil`; the pin test in
  `tests/test_files_trash.py` holds the list of allowed delete sites.
"""

from __future__ import annotations

import errno
import json
import logging
import math
import os
import re
import stat
import time
from typing import Iterable

from . import audit, fdtree, files
from .filecatalog import Catalog
from .filejournal import JournalFile, _open_regular, open_journal
from .files import (Conflict, FilesError, InvalidName, LimitError, NotFound, NotUndoable, OpError, Root,
                    RootError, StaleError)

log = logging.getLogger(__name__)

TRASH_DIR = "trash"
INDEX_FILE = "trash.json"
INDEX_TMP = "trash.tmp"
TRASH_DAYS = 30                     # fixed in code: an entry older than this is removed by `purge_expired`
PURGE_BATCH = 500                   # `purge_expired` removes at most this many entries per run
MAX_ITEMS = 5000                    # entries the trash holds; more is "the trash is full"
MAX_INDEX_BYTES = 8 * 1024 * 1024
MAX_TREE_ENTRIES = 20_000           # entries one measure or one deletion looks at
MAX_TREE_DEPTH = 40
MAX_PERMANENT_FILES = 20            # more files than this need the exact number confirmed by the person
DAY_SECONDS = 86_400

_DAY_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_NAME_RE = re.compile(r"[A-Za-z0-9_-]{1,40}")
_KINDS = ("file", "dir")
_ACTORS = ("person", "assistant")


class OriginMissing(FilesError):
    """The folder an entry came from is not there any more (restore needs an explicit folder)."""

    code = "origin_missing"


class TooMany(FilesError):
    """More files than one permanent delete removes without the person naming their exact number."""

    code = "too_many"

    def __init__(self, message: str = "too many files", count: int = 0) -> None:
        super().__init__(message)
        self.count = count


# --- small helpers ---------------------------------------------------------------------------


def day_of(ts: float) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(ts))


def _lstat(dir_fd: int, name: str) -> os.stat_result | None:
    """lstat of a name below a descriptor (a test may replace this to simulate another device)."""
    return files._lstat_at(dir_fd, name)


def _names_at(fd: int) -> list[str]:
    return os.listdir(fd)


def _open_sub(parent_fd: int, name: str, root: Root, *, create: bool) -> int:
    """A checked descriptor for a folder of the trash tree (-1 when it is missing and `create` is off)."""
    if not (name == TRASH_DIR or _DAY_RE.fullmatch(name)):
        raise InvalidName("the trash folder name is not valid")
    if create:
        try:
            os.mkdir(name, 0o700, dir_fd=parent_fd)
        except FileExistsError:
            pass
        except OSError:
            raise RootError("the trash folder cannot be created") from None
    try:
        fd = os.open(name, fdtree.DIR_FLAGS, dir_fd=parent_fd)
    except FileNotFoundError:
        return -1
    except OSError:
        raise RootError("the trash folder is not usable") from None
    info = os.fstat(fd)
    if info.st_dev != root.dev or info.st_uid != os.geteuid() or info.st_mode & 0o022:
        os.close(fd)
        raise RootError("the trash folder is not usable")
    return fd


def _unlink_checked(dir_fd: int, name: str, seen: os.stat_result) -> bool:
    """Remove one non-folder name (a file, a link as a name, a special file) that is still what was seen."""
    now = _lstat(dir_fd, name)
    if now is None:
        return False
    if (now.st_dev, now.st_ino) != (seen.st_dev, seen.st_ino) or stat.S_ISDIR(now.st_mode):
        raise StaleError("the entry changed")
    try:
        os.unlink(name, dir_fd=dir_fd)
    except FileNotFoundError:
        return False
    except OSError:
        raise OpError("the file system refused the change") from None
    return True


def _rmdir_checked(dir_fd: int, name: str, seen: os.stat_result) -> bool:
    """Remove one empty folder that is still what was seen."""
    now = _lstat(dir_fd, name)
    if now is None:
        return False
    if (now.st_dev, now.st_ino) != (seen.st_dev, seen.st_ino) or not stat.S_ISDIR(now.st_mode):
        raise StaleError("the entry changed")
    try:
        os.rmdir(name, dir_fd=dir_fd)
    except FileNotFoundError:
        return False
    except OSError:
        raise OpError("the file system refused the change") from None
    return True


def _open_dir_checked(parent_fd: int, name: str, seen: os.stat_result, dev: int) -> int:
    """Descriptor of a folder that is still the one lstat saw, on the expected device (never through a link)."""
    try:
        fd = os.open(name, fdtree.DIR_FLAGS, dir_fd=parent_fd)
    except OSError:
        raise StaleError("the entry changed") from None
    info = os.fstat(fd)
    if (info.st_dev, info.st_ino) != (seen.st_dev, seen.st_ino) or info.st_dev != dev:
        os.close(fd)
        raise StaleError("the entry changed")
    return fd


class _Frame:
    __slots__ = ("fd", "name", "parent_fd", "seen", "names", "depth")

    def __init__(self, fd: int, name: str, parent_fd: int, seen: os.stat_result, depth: int) -> None:
        self.fd, self.name, self.parent_fd, self.seen, self.depth = fd, name, parent_fd, seen, depth
        self.names = os.listdir(fd)


def measure(parent_fd: int, name: str, seen: os.stat_result, dev: int) -> tuple[int, int, int]:
    """(bytes of regular files, number of non-folder entries, levels below the entry, files too) of one object.

    Iterative, never follows a link, refuses another device and trees beyond the limits (LimitError).
    """
    if not stat.S_ISDIR(seen.st_mode):
        return (seen.st_size if stat.S_ISREG(seen.st_mode) else 0), 1, 0
    total = count = visited = height = 0
    stack: list[_Frame] = []
    try:
        stack.append(_Frame(_open_dir_checked(parent_fd, name, seen, dev), name, parent_fd, seen, 0))
        while stack:
            frame = stack[-1]
            if not frame.names:
                stack.pop()
                os.close(frame.fd)
                continue
            child = frame.names.pop()
            visited += 1
            if visited > MAX_TREE_ENTRIES:
                raise LimitError("the folder is too large for the trash")
            info = _lstat(frame.fd, child)
            if info is None:
                continue
            if info.st_dev != dev:
                raise LimitError("the folder contains another file system")
            height = max(height, frame.depth + 1)
            if stat.S_ISDIR(info.st_mode):
                if frame.depth + 1 > MAX_TREE_DEPTH:
                    raise LimitError("the folder is nested too deep")
                stack.append(_Frame(_open_dir_checked(frame.fd, child, info, dev), child, frame.fd, info,
                                    frame.depth + 1))
            else:
                count += 1
                if stat.S_ISREG(info.st_mode):
                    total += info.st_size
    finally:
        for frame in stack:
            os.close(frame.fd)
    return total, count, height


def delete_object(parent_fd: int, name: str, dev: int, expect: tuple[int, int] | None) -> int:
    """Permanently remove one entry of a trash day folder (and, for a folder, everything below it).

    `parent_fd` must be a checked day-folder descriptor, `name` a bare name from the trash index.
    Returns the number of names removed (0 when the entry was already gone). `expect` is the
    (device, inode) the index recorded; a different object there is StaleError and nothing is removed.
    Never follows a link, never leaves device `dev`, bounded in depth and count (LimitError).
    """
    if not _NAME_RE.fullmatch(name):
        raise InvalidName("the trash entry name is not valid")
    top = _lstat(parent_fd, name)
    if top is None:
        return 0
    if top.st_dev != dev:
        raise LimitError("the entry is on another file system")
    if expect is not None and (top.st_dev, top.st_ino) != tuple(expect):
        raise StaleError("the entry changed")
    if not stat.S_ISDIR(top.st_mode):
        return 1 if _unlink_checked(parent_fd, name, top) else 0
    removed = visited = 0
    stack: list[_Frame] = []
    try:
        stack.append(_Frame(_open_dir_checked(parent_fd, name, top, dev), name, parent_fd, top, 0))
        while stack:
            frame = stack[-1]
            if frame.names:
                child = frame.names.pop()
                visited += 1
                if visited > MAX_TREE_ENTRIES:
                    raise LimitError("the folder is too large to delete in one step")
                info = _lstat(frame.fd, child)
                if info is None:
                    continue
                if info.st_dev != dev:
                    raise LimitError("the folder contains another file system")
                if stat.S_ISDIR(info.st_mode):
                    if frame.depth + 1 > MAX_TREE_DEPTH:
                        raise LimitError("the folder is nested too deep")
                    stack.append(_Frame(_open_dir_checked(frame.fd, child, info, dev), child, frame.fd, info,
                                        frame.depth + 1))
                elif _unlink_checked(frame.fd, child, info):
                    removed += 1
                continue
            stack.pop()
            os.close(frame.fd)
            if _rmdir_checked(frame.parent_fd, frame.name, frame.seen):
                removed += 1
    finally:
        for frame in stack:
            os.close(frame.fd)
    return removed


# --- the index -----------------------------------------------------------------------------------


def _valid_item(item: object) -> bool:
    if not isinstance(item, dict):
        return False
    ints = ("n", "ts", "size", "files", "height", "dev", "ino", "mtime_ns", "pdev", "pino")
    strs = ("id", "day", "kind", "name", "parent", "by", "person")
    if any(not isinstance(item.get(k), int) or isinstance(item.get(k), bool) for k in ints):
        return False
    if any(not isinstance(item.get(k), str) for k in strs):
        return False
    return bool(_NAME_RE.fullmatch(item["id"]) and _DAY_RE.fullmatch(item["day"]) and item["kind"] in _KINDS
                and item["by"] in _ACTORS and item["n"] > 0)


def _read_index(app_fd: int) -> dict:
    try:
        fd = os.open(INDEX_FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=app_fd)
    except FileNotFoundError:
        return {"next": 1, "items": []}
    except OSError:
        raise RootError("the trash index is not usable") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid() \
                or info.st_size > MAX_INDEX_BYTES:
            raise RootError("the trash index is not usable")
        chunks = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
    finally:
        os.close(fd)
    try:
        data = json.loads(b"".join(chunks).decode("utf-8"))
    except ValueError:
        raise RootError("the trash index is not usable") from None
    if not isinstance(data, dict) or not isinstance(data.get("next"), int) or not isinstance(data.get("items"), list) \
            or not all(_valid_item(i) for i in data["items"]):
        raise RootError("the trash index is not usable")
    return {"next": data["next"], "items": data["items"]}


def _write_index(app_fd: int, data: dict) -> None:
    payload = json.dumps(data, separators=(",", ":"), ensure_ascii=True).encode("ascii")
    if len(payload) > MAX_INDEX_BYTES:
        raise LimitError("the trash is full")
    try:
        fd = _open_regular(app_fd, INDEX_TMP, os.O_RDWR)
        try:
            os.ftruncate(fd, 0)
            fdtree.write_all(fd, payload)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.rename(INDEX_TMP, INDEX_FILE, src_dir_fd=app_fd, dst_dir_fd=app_fd)
    except OSError as exc:
        raise files.write_error(exc) from None


def public_item(item: dict, now: float) -> dict:
    """What leaves the process about one entry: number, names, size, times; no inode, no folder path."""
    left = max(0, math.ceil((item["ts"] + TRASH_DAYS * DAY_SECONDS - now) / DAY_SECONDS))
    return {"nr": item["n"], "id": item["id"], "name": item["name"], "kind": item["kind"], "size": item["size"],
            "files": item["files"], "deleted": item["ts"], "days_left": left, "by": item["by"]}


# --- the store (always used inside `open_journal`) ----------------------------------------------


class Store:
    """The trash of one root, bound to an open (locked) journal; its descriptors are the journal's."""

    def __init__(self, root: Root, journal: JournalFile) -> None:
        self.root = root
        self._app = journal.app_fd

    # index
    def data(self) -> dict:
        return _read_index(self._app)

    def items(self) -> list[dict]:
        return self.data()["items"]

    def used_bytes(self) -> int:
        return sum(i["size"] for i in self.items())

    def _save(self, data: dict) -> None:
        _write_index(self._app, data)

    def _save_after(self, data: dict) -> None:
        """Save the index when the files already are where they belong: a failure must not turn a finished
        change into an error (or hide the first error). The next `reconcile` drops the ghost entry."""
        try:
            self._save(data)
        except FilesError as exc:
            log.warning("the trash index could not be saved (%s); the next look at the trash repairs it",
                        type(exc).__name__)

    def _trash_fd(self, *, create: bool) -> int:
        return _open_sub(self._app, TRASH_DIR, self.root, create=create)

    def reconcile(self, now: float | None = None) -> dict:
        """Bring the index and the trash folder in line after a crash; never deletes a file.

        An index entry whose object is not in its day folder is a ghost (the index is saved before the
        move into the trash and after the move out of it, so a crash between the two leaves one): it is
        dropped. An object in a day folder that the index does not list is adopted as an entry (deleted
        "now", by the person, origin the root) so that it shows up in the list and can be restored; one
        that cannot be adopted (odd name, special file, over a limit) is only counted. Returns
        {"ghosts": n, "adopted": n, "unlisted": n}.
        """
        result = {"ghosts": 0, "adopted": 0, "unlisted": 0}
        data = self.data()
        trash_fd = self._trash_fd(create=False)
        if trash_fd < 0:
            if data["items"]:
                result["ghosts"] = len(data["items"])
                self._save({"next": data["next"], "items": []})
            return result
        moment = int(time.time() if now is None else now)
        keep: list[dict] = []
        adopted: list[dict] = []
        present: dict[str, int] = {}
        try:
            for day in sorted(d for d in _names_at(trash_fd) if _DAY_RE.fullmatch(d)):
                present[day] = _open_sub(trash_fd, day, self.root, create=False)
            for item in data["items"]:
                fd = present.get(item["day"], -1)
                if fd >= 0 and _lstat(fd, item["id"]) is not None:
                    keep.append(item)
                else:
                    result["ghosts"] += 1
            known = {(i["day"], i["id"]) for i in keep}
            number = data["next"]
            for day, fd in present.items():
                if fd < 0:
                    continue
                for name in sorted(_names_at(fd)):
                    if (day, name) in known:
                        continue
                    info = _lstat(fd, name)
                    if info is None:
                        continue
                    try:
                        if not _NAME_RE.fullmatch(name) or not files._usable(info, self.root) \
                                or len(keep) + len(adopted) >= MAX_ITEMS:
                            raise LimitError("not adoptable")
                        size, count, height = measure(fd, name, info, self.root.dev)
                    except (FilesError, OSError):
                        result["unlisted"] += 1
                        continue
                    adopted.append({"n": number, "id": name, "day": day, "ts": moment,
                                    "kind": "dir" if stat.S_ISDIR(info.st_mode) else "file", "name": name,
                                    "parent": "", "pdev": 0, "pino": 0, "size": size, "files": count,
                                    "height": height, "by": "person", "person": "", "dev": info.st_dev,
                                    "ino": info.st_ino, "mtime_ns": info.st_mtime_ns})
                    number += 1
            result["adopted"] = len(adopted)
            if result["ghosts"] or adopted:
                self._save({"next": number, "items": [*keep, *adopted]})
        finally:
            for fd in present.values():
                if fd >= 0:
                    os.close(fd)
            os.close(trash_fd)
        if result["ghosts"] or result["adopted"] or result["unlisted"]:
            log.warning("the trash was reconciled: %d ghost entries dropped, %d unlisted objects adopted, %d left alone",
                        result["ghosts"], result["adopted"], result["unlisted"])
        return result

    # into the trash
    def put(self, parts: tuple[str, ...], expect: tuple[int, int], meta: dict, now: float) -> dict:
        """Move the entry at `parts` into today's trash folder and index it; returns the new index item.

        `meta` carries what the caller knows: id (catalog id, also the trash name), parent (catalog id of the
        origin folder, "" for the root), by ("person"/"assistant") and person. Nothing is deleted or overwritten.
        """
        parts = files.safe_parts(parts)
        if not parts or parts[0] == files.APP_DIR:
            raise InvalidName("this entry cannot go into the trash")
        by = meta.get("by")
        fid = str(meta.get("id", ""))
        if by not in _ACTORS or not _NAME_RE.fullmatch(fid):
            raise InvalidName("the trash entry is not valid")
        self.reconcile()
        data = self.data()
        if len(data["items"]) >= MAX_ITEMS:
            raise LimitError("the trash is full")
        if any((i["dev"], i["ino"]) == tuple(expect) for i in data["items"]):
            raise Conflict("already in the trash")
        root_fd = files.open_root(self.root)
        src = trash_fd = day_fd = -1
        try:
            src = files._open_dir_parts(root_fd, self.root, parts[:-1])
            name = parts[-1]
            before = _lstat(src, name)
            if before is None or not files._usable(before, self.root) or (before.st_dev, before.st_ino) != tuple(expect):
                raise StaleError("the entry changed or is gone")
            is_dir = stat.S_ISDIR(before.st_mode)
            size, count, height = measure(src, name, before, self.root.dev)
            if meta.get("only_empty") and (count or height):
                raise NotUndoable("the folder is not empty")
            parent_info = os.fstat(src)
            day = day_of(now)
            trash_fd = self._trash_fd(create=True)
            day_fd = _open_sub(trash_fd, day, self.root, create=True)
            target = next((c for c in (fid, *(f"{fid}-{k}" for k in range(2, 12))) if _lstat(day_fd, c) is None), None)
            if target is None:
                raise OpError("the trash folder has no free name")
            item = {"n": data["next"], "id": target, "day": day, "ts": int(now), "kind": "dir" if is_dir else "file",
                    "name": name, "parent": str(meta.get("parent", "")), "pdev": parent_info.st_dev,
                    "pino": parent_info.st_ino, "size": size, "files": count, "height": height, "by": by,
                    "person": str(meta.get("person", "")), "dev": before.st_dev, "ino": before.st_ino,
                    "mtime_ns": before.st_mtime_ns}
            self._save({"next": data["next"] + 1, "items": [*data["items"], item]})
            try:
                files._hook("trash", name)
                try:
                    files._rename_noreplace(src, name, day_fd, target, is_dir=is_dir, expect=tuple(expect))
                except FileExistsError:
                    raise OpError("the trash folder has no free name") from None
                except OSError:
                    raise OpError("the file system refused the change") from None
                after = _lstat(day_fd, target)
                if after is None or (after.st_dev, after.st_ino) != tuple(expect):
                    try:
                        files._rename_noreplace(day_fd, target, src, name, is_dir=is_dir,
                                                expect=(after.st_dev, after.st_ino) if after else tuple(expect))
                    except OSError:
                        log.warning("trash check failed and the entry could not be put back")
                    raise StaleError("the entry changed while it was moved")
            except BaseException:
                self._save_after(data)           # the index never lists something that did not move
                raise
            return item
        finally:
            for fd in (day_fd, trash_fd, src, root_fd):
                if fd >= 0:
                    os.close(fd)

    # back out of the trash
    def restore(self, number: int, parent_parts: tuple[str, ...], new_name: str | None) -> tuple[dict, os.stat_result, str]:
        """Move entry `number` to `parent_parts` under its old (or the given) name; never overwrites.

        Returns (index item, stat at the new place, the name used). NotFound for an unknown number or a lost
        object, Conflict (with a suggestion) for a taken name, LimitError when the folders would nest too deep.
        """
        data = self.data()
        item = next((i for i in data["items"] if i["n"] == number), None)
        if item is None:
            raise NotFound()
        parent_parts = files.safe_parts(parent_parts)
        if len(parent_parts) + 1 + item["height"] > files.MAX_DEPTH:
            raise LimitError("folders are nested too deep")
        if new_name is None or new_name == item["name"]:
            name = item["name"]
            if not files.is_visible_name(name) or len(name.encode("utf-8")) > files.MAX_NAME_BYTES or "/" in name:
                raise InvalidName("name not allowed")
        else:
            name = files.check_name(new_name)
        root_fd = files.open_root(self.root)
        trash_fd = day_fd = dst = -1
        try:
            trash_fd = self._trash_fd(create=False)
            day_fd = _open_sub(trash_fd, item["day"], self.root, create=False) if trash_fd >= 0 else -1
            if day_fd < 0:
                raise NotFound()
            here = _lstat(day_fd, item["id"])
            if here is None:
                raise NotFound()
            expect = (item["dev"], item["ino"])
            if (here.st_dev, here.st_ino) != expect or not files._usable(here, self.root):
                raise StaleError("the entry changed")
            is_dir = stat.S_ISDIR(here.st_mode)
            if is_dir:                      # an older index line can lack the level of the files: look at the folder
                height = measure(day_fd, item["id"], here, self.root.dev)[2]
                if len(parent_parts) + 1 + height > files.MAX_DEPTH:
                    raise LimitError("folders are nested too deep")
            dst = files._open_dir_parts(root_fd, self.root, parent_parts)
            names = files._names(dst)
            files._guard_free(dst, name, names, is_dir=is_dir)
            files._hook("restore", name)
            try:
                files._rename_noreplace(day_fd, item["id"], dst, name, is_dir=is_dir, expect=expect)
            except FileExistsError:
                raise Conflict("name taken", files.suggest_name(name, names, is_dir=is_dir)) from None
            except OSError as exc:
                if exc.errno == errno.EINVAL:
                    raise InvalidName("this move is not possible") from None
                raise OpError("the file system refused the change") from None
            after = _lstat(dst, name)
            if after is None or (after.st_dev, after.st_ino) != expect:
                try:
                    files._rename_noreplace(dst, name, day_fd, item["id"], is_dir=is_dir,
                                            expect=(after.st_dev, after.st_ino) if after else expect)
                except OSError:
                    log.warning("restore check failed and the entry could not be put back")
                raise StaleError("the entry changed while it was moved")
            self._save_after({"next": data["next"], "items": [i for i in data["items"] if i["n"] != number]})
            self._prune_days(trash_fd, {item["day"]})
            return item, after, name
        finally:
            for fd in (dst, day_fd, trash_fd, root_fd):
                if fd >= 0:
                    os.close(fd)

    # permanent removal
    def remove(self, numbers: Iterable[int]) -> tuple[int, int]:
        """Permanently delete the listed entries; returns (removed, failed). A failed one stays in the index."""
        wanted = set(numbers)
        data = self.data()
        keep: list[dict] = []
        removed = failed = 0
        days: set[str] = set()
        trash_fd = self._trash_fd(create=False)
        day_fds: dict[str, int] = {}
        try:
            for item in data["items"]:
                if item["n"] not in wanted:
                    keep.append(item)
                    continue
                try:
                    if trash_fd >= 0:
                        if item["day"] not in day_fds:
                            day_fds[item["day"]] = _open_sub(trash_fd, item["day"], self.root, create=False)
                        if day_fds[item["day"]] >= 0:
                            delete_object(day_fds[item["day"]], item["id"], self.root.dev,
                                          (item["dev"], item["ino"]))
                except (FilesError, OSError) as exc:
                    log.warning("a trash entry could not be removed (%s)", type(exc).__name__)
                    keep.append(item)
                    failed += 1
                    continue
                days.add(item["day"])
                removed += 1
            if removed:
                self._save_after({"next": data["next"], "items": keep})
        finally:
            for fd in day_fds.values():
                if fd >= 0:
                    os.close(fd)
            if trash_fd >= 0:
                try:
                    self._prune_days(trash_fd, days)
                finally:
                    os.close(trash_fd)
        return removed, failed

    def _prune_days(self, trash_fd: int, days: set[str]) -> None:
        """Remove day folders that became empty (only those names, only when empty)."""
        if trash_fd < 0:
            return
        for day in sorted(days):
            if not _DAY_RE.fullmatch(day):
                continue
            seen = _lstat(trash_fd, day)
            if seen is None or not stat.S_ISDIR(seen.st_mode):
                continue
            try:
                fd = _open_sub(trash_fd, day, self.root, create=False)
            except FilesError:
                continue
            try:
                empty = fd >= 0 and not os.listdir(fd)
            finally:
                if fd >= 0:
                    os.close(fd)
            if empty:
                try:
                    _rmdir_checked(trash_fd, day, seen)
                except FilesError:
                    pass


# --- automatic clean-up (run by `filepurge.TrashScheduler`; permanent only when `PA_FILES_PURGE` is on) --


_UNSAFE_NAME = re.compile(r"[\x00-\x1f\x7f-\x9f  ‪-‮⁦-⁩]")
REPORT_NAMES = 20                   # names a dry-run report lists at most
REPORT_NAME_CHARS = 60


def _inert_name(name: str) -> str:
    """A file name made safe for a log line or a report: no control or bidi characters, cut short."""
    return _UNSAFE_NAME.sub("?", name)[:REPORT_NAME_CHARS]


def scan_expired(root: Root, *, now: float | None = None) -> dict:
    """Read-only look at the trash clock: which entries are overdue, which fall due by the next run.

    Changes nothing, writes nothing. `due` counts every overdue entry, `batch` the part one run would
    take (PURGE_BATCH, oldest first), `soon` the entries that become overdue within the next day, so
    tomorrow's run takes them. `numbers` are the entry numbers of the batch and of the soon ones (the
    scheduler keeps them as the "announced" set), `names` the first few names of the batch, made inert.
    """
    moment = time.time() if now is None else now
    limit = moment - TRASH_DAYS * DAY_SECONDS
    tomorrow = moment - (TRASH_DAYS - 1) * DAY_SECONDS
    with open_journal(root) as journal:
        items = Store(root, journal).items()
    overdue = sorted((i for i in items if i["ts"] < limit), key=lambda i: (i["ts"], i["n"]))
    batch = overdue[:PURGE_BATCH]
    soon = [i for i in items if limit <= i["ts"] < tomorrow]
    return {"due": len(overdue), "batch": len(batch), "files": sum(max(1, i["files"]) for i in batch),
            "soon": len(soon), "names": [_inert_name(i["name"]) for i in batch[:REPORT_NAMES]],
            "batch_numbers": [i["n"] for i in batch], "soon_numbers": [i["n"] for i in soon]}


def _forget_rows(store: Store, root_id: str, state_dir) -> None:
    """Drop the catalog rows (names, labels) kept for entries the trash no longer holds.

    Rows only, never a file, and only while the catalog still belongs to this very root. The caller holds the
    journal's lock, so no entry can come or go meanwhile. A busy catalog keeps its rows until the next look.
    """
    try:
        catalog = Catalog(state_dir)
        rec = catalog.get_root()
        if rec is not None and (rec.root, rec.root_id) == (store.root, root_id):
            catalog.prune_trashed(rec, [i["n"] for i in store.items()])
    except FilesError:
        log.warning("the catalog could not drop the rows of deleted trash entries")


def purge_expired(root: Root, root_id: str, state_dir, *, only: Iterable[int],
                  now: float | None = None) -> int:
    """Permanently remove trash entries deleted more than TRASH_DAYS days ago; returns how many went.

    A pure function of the registered root: no schedule, no thread (the scheduler lives in
    `filepurge`). It does nothing when the root check fails (device or inode differ), touches only
    index entries below `.nightporch/trash/`, at most PURGE_BATCH per run, oldest first, drops the
    catalog rows kept for them, and writes one audit line with the count and the root id (never a name)
    when it removed something. `only` is required: it names the entries that may go, the ones the
    scheduler announced the day before, so nothing dies without a warning and no caller can ask for
    "everything that is due".
    """
    moment = time.time() if now is None else now
    limit = moment - TRASH_DAYS * DAY_SECONDS
    allowed = set(only)
    try:
        with open_journal(root) as journal:
            store = Store(root, journal)
            due = sorted((i for i in store.items() if i["ts"] < limit and i["n"] in allowed),
                         key=lambda i: (i["ts"], i["n"]))[:PURGE_BATCH]
            if not due:
                return 0
            removed, _failed = store.remove(i["n"] for i in due)
            if removed:
                try:
                    journal.append({"op": "purge", "actor": "system", "person": "system", "count": removed})
                except (OSError, FilesError):
                    log.warning("the trash clean-up could not write its journal line")
                _forget_rows(store, root_id, state_dir)
    except RootError:
        log.warning("the trash clean-up did not run: the root is not usable")
        return 0
    if removed:
        audit.record_change(state_dir, person="system", actor="system", area="files", op="purge_expired",
                            target=f"root:{root_id}", count=removed, now=moment)
    return removed


__all__ = ["MAX_PERMANENT_FILES", "OriginMissing", "Store", "TRASH_DAYS", "TooMany", "delete_object", "measure",
           "public_item", "purge_expired", "scan_expired"]
