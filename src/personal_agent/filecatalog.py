"""Catalog of the file root (package D1b of the file management, design MB622).

The catalog is a small SQLite file in the state folder (0600). It gives every file and folder
of the root an opaque catalog id (`f_` + 16 base32 characters, random) that survives renames
the agent sees, and it answers listings and searches without touching the disk for each row.

It is derived data: the disk is the truth. If the file is deleted, the next request registers the
root again and scans it anew (the ids change then). Every access to the disk still goes through
the descriptor-based functions of `files.py` (O_NOFOLLOW, fstat, one hard link, same device);
this module never builds a path string for an open(), it only hands relative components over.
If the disk no longer matches the catalog row (inode, size or mtime), the answer is StaleError
(409) and the row is refreshed, instead of guessing.

Limits: at most MAX_SCAN_ENTRIES entries and SCAN_BUDGET_S seconds per scan; after that the
scan reports a partial state and deletes nothing (rows not seen yet stay).

Names are foreign text: they are stored and returned as they are (already checked visible by
files.py) and never used for anything but display and matching. Callers outside this module
get ids and names, never paths, device or inode numbers.
"""

from __future__ import annotations

import base64
import logging
import os
import re
import sqlite3
import threading
import time
import unicodedata
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator, Sequence

from . import files
from .files import Busy, FilesError, InvalidName, NotFound, Root, RootError, StaleError
from .textsafe import is_unsafe

log = logging.getLogger(__name__)

CATALOG_FILE = "files.sqlite"
ID_RE = re.compile(r"f_[a-z2-7]{16}")
MAX_SCAN_ENTRIES = 20_000
SCAN_BUDGET_S = 5.0
RESCAN_AFTER_S = 30.0
MAX_LABELS = 20
MAX_LABEL_CHARS = 40
MAX_QUERY_CHARS = 100
MAX_PAGE = 200
MAX_OFFSET = 1_000_000

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS files (
    id TEXT PRIMARY KEY,
    root TEXT NOT NULL,
    parent TEXT NOT NULL,
    name TEXT NOT NULL,
    fold TEXT NOT NULL,
    kind TEXT NOT NULL,
    dev INTEGER NOT NULL,
    ino INTEGER NOT NULL,
    size INTEGER NOT NULL,
    mtime INTEGER NOT NULL,
    mime TEXT NOT NULL DEFAULT '',
    hash TEXT NOT NULL DEFAULT '',
    labels TEXT NOT NULL DEFAULT '',
    seen INTEGER NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS files_place ON files (root, parent, name);
CREATE UNIQUE INDEX IF NOT EXISTS files_inode ON files (root, dev, ino);
CREATE INDEX IF NOT EXISTS files_fold ON files (root, fold);
CREATE TABLE IF NOT EXISTS trashed (
    root TEXT NOT NULL,
    nr INTEGER NOT NULL,
    pos INTEGER NOT NULL,
    id TEXT NOT NULL,
    parent TEXT NOT NULL,
    name TEXT NOT NULL,
    fold TEXT NOT NULL,
    kind TEXT NOT NULL,
    dev INTEGER NOT NULL,
    ino INTEGER NOT NULL,
    size INTEGER NOT NULL,
    mtime INTEGER NOT NULL,
    mime TEXT NOT NULL,
    hash TEXT NOT NULL,
    labels TEXT NOT NULL,
    PRIMARY KEY (root, nr, pos)
);
"""
COLUMNS = "id, parent, name, fold, kind, dev, ino, size, mtime, mime, hash, labels"   # what `files` and `trashed` share


def new_id() -> str:
    """A random catalog id: `f_` + 16 base32 characters (80 bits), fits one route segment."""
    return "f_" + base64.b32encode(os.urandom(10)).decode().lower()


@dataclass(frozen=True)
class RootRecord:
    """The registered root with the id the outside world uses and the key of the core's own fingerprints."""

    root: Root
    root_id: str
    key: bytes


@dataclass(frozen=True)
class ScanResult:
    entries: int          # entries looked at
    complete: bool        # the whole tree (or folder) was read and the sweep ran
    limited: str          # "", "entries", "time", "dir" (more than MAX_DIR_ENTRIES in a folder) or "unreadable"


def clean_labels(raw: object) -> list[str]:
    """Labels as stored: NFKC, case-folded, unique; raises InvalidName (never repairs)."""
    if not isinstance(raw, (list, tuple)):
        raise InvalidName("labels must be a list")
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            raise InvalidName("a label must be text")
        label = files.fold(unicodedata.normalize("NFC", item)).strip()
        if not label or len(label) > MAX_LABEL_CHARS:
            raise InvalidName("a label is empty or longer than 40 characters")
        if any(is_unsafe(ch) or ch in "\n\r" for ch in label):
            raise InvalidName("a label has a control or invisible character")
        if label not in out:
            out.append(label)
    if len(out) > MAX_LABELS:
        raise InvalidName("more than 20 labels")
    return out


def _like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _public(row: sqlite3.Row) -> dict:
    """What may leave the process: no path, no device, no inode."""
    return {"id": row["id"], "name": row["name"], "kind": row["kind"], "size": row["size"],
            "mtime": row["mtime"] / 1e9, "labels": [x for x in row["labels"].split("\n") if x],
            "etag": files.make_etag(row["id"], row["ino"], row["mtime"], row["size"])}


class Catalog:
    """The SQLite side: storage and scanning, no policy about who may ask."""

    def __init__(self, state_dir: Path, *, clock: Callable[[], float] = time.monotonic,
                 wall: Callable[[], float] = time.time, max_entries: int = MAX_SCAN_ENTRIES,
                 budget_s: float = SCAN_BUDGET_S) -> None:
        self.dir = Path(state_dir)
        self.path = self.dir / CATALOG_FILE
        self.clock, self.wall = clock, wall
        self.max_entries, self.budget_s = max_entries, budget_s
        self._root_lock = threading.Lock()  # set_root reads, decides and writes: two first requests must not both register

    # --- storage ---

    def _ensure_file(self) -> None:
        try:
            self.dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            try:
                os.fchmod(fd, 0o600)
            finally:
                os.close(fd)
        except OSError:
            raise RootError("the catalog is not available") from None

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        self._ensure_file()  # a deleted catalog is simply created again, empty
        conn = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.executescript(SCHEMA)
            yield conn
        except sqlite3.Error:
            raise RootError("the catalog is not available") from None
        finally:
            conn.close()

    @staticmethod
    def _rollback(conn: sqlite3.Connection) -> None:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass

    @staticmethod
    def _meta(conn: sqlite3.Connection, key: str, default: str = "") -> str:
        row = conn.execute("SELECT v FROM meta WHERE k=?", (key,)).fetchone()
        return row["v"] if row else default

    @staticmethod
    def _set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
        conn.execute("INSERT INTO meta (k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (key, value))

    def get_root(self) -> RootRecord | None:
        with self._db() as conn:
            meta = {r["k"]: r["v"] for r in conn.execute("SELECT k, v FROM meta")}
        try:
            root = Root(meta["root_path"], int(meta["root_dev"]), int(meta["root_ino"]))
            return RootRecord(root, meta["root_id"], bytes.fromhex(meta["idkey"]))
        except (KeyError, ValueError):
            return None

    def set_root(self, root: Root) -> RootRecord:
        """Store the root. The same root keeps its ids; a different one starts an empty catalog."""
        with self._root_lock:  # a root set in the environment is registered on the first request: two at once must agree
            return self._set_root(root)

    def _set_root(self, root: Root) -> RootRecord:
        current = self.get_root()
        if current is not None and current.root == root:
            return current
        record = RootRecord(root, "r_" + base64.b32encode(os.urandom(5)).decode().lower(), os.urandom(32))
        with self._db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute("DELETE FROM files")
                conn.execute("DELETE FROM trashed")
                for key, value in (("root_path", root.path), ("root_dev", str(root.dev)), ("root_ino", str(root.ino)),
                                   ("root_id", record.root_id), ("idkey", record.key.hex()), ("gen", "0"),
                                   ("scan_complete", "0"), ("scan_at", "0")):
                    self._set_meta(conn, key, value)
                conn.execute("COMMIT")
            except BaseException:
                self._rollback(conn)
                raise
        return record

    def scan_state(self) -> tuple[bool, float]:
        """(last full scan was complete, wall time the last full scan ended; 0 = never scanned)."""
        with self._db() as conn:
            return self._meta(conn, "scan_complete", "0") == "1", float(self._meta(conn, "scan_at", "0") or 0)

    # --- rows ---

    @staticmethod
    def _chain(conn: sqlite3.Connection, root_id: str, fid: str) -> list[tuple[str, str]] | None:
        """(id, name) from the top level down to `fid`; None when the chain is broken."""
        chain: list[tuple[str, str]] = []
        seen: set[str] = set()
        current = fid
        while current:
            if current in seen or len(chain) >= files.MAX_DEPTH:
                return None
            seen.add(current)
            row = conn.execute("SELECT parent, name FROM files WHERE id=? AND root=?", (current, root_id)).fetchone()
            if row is None:
                return None
            chain.append((current, row["name"]))
            current = row["parent"]
        return chain[::-1]

    @classmethod
    def _parts_of(cls, conn: sqlite3.Connection, root_id: str, fid: str) -> tuple[str, ...] | None:
        chain = cls._chain(conn, root_id, fid)
        return None if chain is None else tuple(name for _, name in chain)

    def trail(self, rec: RootRecord, fid: str) -> list[dict]:
        """The folders from the top level down to `fid`, for the path line; empty for the root."""
        if not fid:
            return []
        with self._db() as conn:
            return [{"id": i, "name": name} for i, name in self._chain(conn, rec.root_id, fid) or ()]

    def row(self, rec: RootRecord, fid: str) -> tuple[sqlite3.Row, tuple[str, ...]] | None:
        """(row, relative parts) of a catalog id; None for a malformed or unknown id."""
        if not isinstance(fid, str) or not ID_RE.fullmatch(fid):
            return None
        with self._db() as conn:
            row = conn.execute("SELECT * FROM files WHERE id=? AND root=?", (fid, rec.root_id)).fetchone()
            parts = self._parts_of(conn, rec.root_id, fid) if row else None
        return (row, parts) if row is not None and parts is not None else None

    def _drop(self, conn: sqlite3.Connection, root_id: str, where: str, args: Sequence) -> None:
        """Delete the rows matching `where` and everything below them."""
        conn.execute(
            "WITH RECURSIVE sub(id) AS (SELECT id FROM files WHERE root=? AND (" + where + ") "
            "UNION SELECT f.id FROM files f JOIN sub ON f.parent = sub.id) "
            "DELETE FROM files WHERE id IN (SELECT id FROM sub)", (root_id, *args))

    def _keep(self, conn: sqlite3.Connection, root_id: str, fid: str, gen: int) -> None:
        """Count everything below a folder as seen in this scan."""
        conn.execute(
            "WITH RECURSIVE sub(id) AS (SELECT id FROM files WHERE root=? AND parent=? "
            "UNION SELECT f.id FROM files f JOIN sub ON f.parent = sub.id) "
            "UPDATE files SET seen=? WHERE id IN (SELECT id FROM sub)", (root_id, fid, gen))

    def _upsert(self, conn: sqlite3.Connection, root_id: str, parent: str, entry: files.Entry, gen: int) -> str:
        # free the name: a different inode at the same place means the old entry is gone
        self._drop(conn, root_id, "parent=? AND name=? AND NOT (dev=? AND ino=?)",
                   (parent, entry.name, entry.dev, entry.ino))
        row = conn.execute("SELECT id FROM files WHERE root=? AND dev=? AND ino=?",
                           (root_id, entry.dev, entry.ino)).fetchone()
        fold = files.fold(entry.name)
        if row is not None:
            conn.execute("UPDATE files SET parent=?, name=?, fold=?, kind=?, size=?, mtime=?, seen=? WHERE id=?",
                         (parent, entry.name, fold, entry.kind, entry.size, entry.mtime_ns, gen, row["id"]))
            return row["id"]
        for _ in range(5):
            fid = new_id()
            try:
                conn.execute("INSERT INTO files (id, root, parent, name, fold, kind, dev, ino, size, mtime, seen) "
                             "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                             (fid, root_id, parent, entry.name, fold, entry.kind, entry.dev, entry.ino, entry.size,
                              entry.mtime_ns, gen))
                return fid
            except sqlite3.IntegrityError:
                if conn.execute("SELECT 1 FROM files WHERE id=?", (fid,)).fetchone() is None:
                    raise
        raise RootError("the catalog is not available")

    # --- scanning ---

    def scan(self, rec: RootRecord, parent: str = "", *, recursive: bool = True) -> ScanResult:
        """Read the root (or one folder) into the catalog within the limits.

        The disk is read inside the write transaction (bounded by the budget, 5 s): moving the reading out
        of it would need a two-phase scan; until then a search rescan can make other writers wait (audit F-15).

        A complete full scan removes rows that were not seen. A folder refresh removes the missing
        children of that folder. A scan cut short removes nothing. A folder that is there but could not be
        read makes the scan partial too, but only the rows below it are kept: one that stays locked for good
        must not keep deleted files elsewhere in the catalog. RootError when the root changed.
        """
        deadline = self.clock() + self.budget_s
        count, complete, limited = 0, True, ""
        with self._db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                gen = int(self._meta(conn, "gen", "0") or 0) + 1
                self._set_meta(conn, "gen", str(gen))
                start = self._parts_of(conn, rec.root_id, parent) if parent else ()
                if start is None:
                    raise NotFound()
                queue: deque[tuple[tuple[str, ...], str]] = deque([(start, parent)])
                stop = False
                while queue and not stop:
                    parts, pid = queue.popleft()
                    if self.clock() > deadline:
                        complete, limited, stop = False, "time", True
                        break
                    try:
                        entries, truncated = files.read_dir(rec.root, parts, rec.key)
                    except files.Unreadable:  # still there: its rows (ids, labels) must survive this scan
                        complete, limited = False, limited or "unreadable"
                        self._keep(conn, rec.root_id, pid, gen)
                        continue
                    except NotFound:
                        continue  # vanished or locked: its rows go in the final sweep
                    if truncated:
                        complete, limited = False, "dir"  # more than "unreadable": rows may be missing here
                    done = True
                    for entry in entries:
                        if count >= self.max_entries:
                            complete, limited, stop, done = False, "entries", True, False
                            break
                        if count % 256 == 255 and self.clock() > deadline:
                            complete, limited, stop, done = False, "time", True, False
                            break
                        count += 1
                        fid = self._upsert(conn, rec.root_id, pid, entry, gen)
                        if recursive and entry.kind == "dir":
                            queue.append((entry.parts, fid))
                    if done and not truncated and not recursive:
                        self._drop(conn, rec.root_id, "parent=? AND seen<?", (pid, gen))
                if recursive and limited in ("", "unreadable"):
                    self._drop(conn, rec.root_id, "seen<?", (gen,))
                if recursive and not parent:
                    self._set_meta(conn, "scan_complete", "1" if complete else "0")
                    self._set_meta(conn, "scan_at", str(self.wall()))
                conn.execute("COMMIT")
            except BaseException:
                self._rollback(conn)
                raise
        return ScanResult(count, complete, limited)

    # --- queries ---

    def children(self, rec: RootRecord, parent: str, offset: int, limit: int) -> tuple[list[dict], int]:
        with self._db() as conn:
            total = conn.execute("SELECT COUNT(*) AS n FROM files WHERE root=? AND parent=?",
                                 (rec.root_id, parent)).fetchone()["n"]
            rows = conn.execute("SELECT * FROM files WHERE root=? AND parent=? "
                                "ORDER BY kind != 'dir', fold, name LIMIT ? OFFSET ?",
                                (rec.root_id, parent, limit, offset)).fetchall()
        return [_public(r) | {"parent": parent} for r in rows], total

    def search(self, rec: RootRecord, text: str, label: str, offset: int, limit: int) -> tuple[list[dict], int]:
        where, args = ["root=?"], [rec.root_id]
        if text:
            where.append("fold LIKE ? ESCAPE '\\'")
            args.append("%" + _like(files.fold(text)) + "%")
        if label:
            where.append("labels LIKE ? ESCAPE '\\'")
            args.append("%\n" + _like(label) + "\n%")
        clause = " AND ".join(where)
        with self._db() as conn:
            total = conn.execute("SELECT COUNT(*) AS n FROM files WHERE " + clause, args).fetchone()["n"]
            rows = conn.execute("SELECT * FROM files WHERE " + clause + " ORDER BY kind != 'dir', fold, name "
                                "LIMIT ? OFFSET ?", (*args, limit, offset)).fetchall()
        return [_public(r) | {"parent": r["parent"]} for r in rows], total

    def set_labels(self, rec: RootRecord, fid: str, labels: list[str]) -> None:
        text = "\n" + "\n".join(labels) + "\n" if labels else ""
        with self._db() as conn:
            conn.execute("UPDATE files SET labels=? WHERE id=? AND root=?", (text, fid, rec.root_id))

    def set_mime(self, rec: RootRecord, fid: str, mime: str) -> None:
        with self._db() as conn:
            conn.execute("UPDATE files SET mime=? WHERE id=? AND root=?", (mime, fid, rec.root_id))

    # --- changes made by the app itself (D3): rows are updated in place so the ids stay ---

    def subtree_rows(self, rec: RootRecord, fid: str) -> list[dict]:
        """The rows of an entry and of everything below it, the entry first and parents before children."""
        with self._db() as conn:
            rows = conn.execute(
                "WITH RECURSIVE sub(id, d) AS (SELECT id, 0 FROM files WHERE id=? AND root=? "
                "UNION ALL SELECT f.id, sub.d + 1 FROM files f JOIN sub ON f.parent = sub.id WHERE sub.d < 40) "
                "SELECT files.* FROM files JOIN sub ON files.id = sub.id ORDER BY sub.d", (fid, rec.root_id)).fetchall()
        return [dict(r) for r in rows]

    def _put_back(self, conn: sqlite3.Connection, root_id: str, rows: Sequence, parent: str, name: str) -> None:
        """Insert those of `rows` (from subtree_rows) that are gone, with their old ids and labels.

        The first one belongs at (parent, name). An entry that was found meanwhile under a new id gives
        way to its old one; a place that another entry took stays with that entry.
        """
        gen = int(self._meta(conn, "gen", "0") or 0)
        there: set[str] = set()
        for pos, row in enumerate(rows):
            if conn.execute("SELECT 1 FROM files WHERE id=? AND root=?", (row["id"], root_id)).fetchone() is None:
                place = (parent, name, files.fold(name)) if pos == 0 else (row["parent"], row["name"], row["fold"])
                if pos and place[0] not in there:
                    continue
                self._drop(conn, root_id, "dev=? AND ino=?", (row["dev"], row["ino"]))
                made = conn.execute(
                    f"INSERT OR IGNORE INTO files (root, seen, {COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (root_id, gen, row["id"], *place, row["kind"], row["dev"], row["ino"], row["size"], row["mtime"],
                     row["mime"], row["hash"], row["labels"]))
                if not made.rowcount:
                    continue
            there.add(row["id"])

    def relocate(self, rec: RootRecord, fid: str, parent: str, name: str, rows: Sequence = ()) -> None:
        """The entry now lives at (parent, name): same id, same inode. Stale rows at that place go.

        `rows` is what subtree_rows gave before the change on the disk: a scan of another process that ran
        in between saw the entry at neither place and swept its rows, so the missing ones come back.
        """
        with self._db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                self._drop(conn, rec.root_id, "parent=? AND name=? AND id!=?", (parent, name, fid))
                conn.execute("UPDATE files SET parent=?, name=?, fold=? WHERE id=? AND root=?",
                             (parent, name, files.fold(name), fid, rec.root_id))
                self._put_back(conn, rec.root_id, rows, parent, name)
                conn.execute("COMMIT")
            except BaseException:
                self._rollback(conn)
                raise

    def stash(self, rec: RootRecord, fid: str, nr: int, rows: Sequence) -> None:
        """The entry (and everything below it) went into the trash as number `nr`: its rows leave the visible
        tree and wait in `trashed`, so ids and labels are still there when it is restored."""
        with self._db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute("DELETE FROM trashed WHERE root=? AND nr=?", (rec.root_id, nr))
                conn.executemany(
                    f"INSERT INTO trashed (root, nr, pos, {COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [(rec.root_id, nr, pos, *(row[c] for c in COLUMNS.split(", "))) for pos, row in enumerate(rows)])
                self._drop(conn, rec.root_id, "id=?", (fid,))
                conn.execute("COMMIT")
            except BaseException:
                self._rollback(conn)
                raise

    def unstash(self, rec: RootRecord, nr: int, info: os.stat_result, parent: str, name: str) -> None:
        """Trash entry `nr` is back at (parent, name): put its rows back, if they belong to this very inode."""
        with self._db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                rows = conn.execute("SELECT * FROM trashed WHERE root=? AND nr=? ORDER BY pos",
                                    (rec.root_id, nr)).fetchall()
                if rows and (rows[0]["dev"], rows[0]["ino"]) == (info.st_dev, info.st_ino):
                    self._drop(conn, rec.root_id, "parent=? AND name=? AND id!=?", (parent, name, rows[0]["id"]))
                    self._put_back(conn, rec.root_id, rows, parent, name)
                conn.execute("DELETE FROM trashed WHERE root=? AND nr=?", (rec.root_id, nr))
                conn.execute("COMMIT")
            except BaseException:
                self._rollback(conn)
                raise

    def prune_trashed(self, rec: RootRecord, keep: Sequence[int]) -> None:
        """Forget the rows of trash entries that no longer exist (deleted for good); `keep` are the numbers left."""
        with self._db() as conn:
            known = [r["nr"] for r in conn.execute("SELECT DISTINCT nr FROM trashed WHERE root=?", (rec.root_id,))]
            for nr in set(known) - set(keep):
                conn.execute("DELETE FROM trashed WHERE root=? AND nr=?", (rec.root_id, nr))

    def add_entry(self, rec: RootRecord, parent: str, name: str, info: os.stat_result) -> str:
        """Register a file or folder the app just created; returns its catalog id."""
        parts = self._parts_or_empty(rec, parent) + (name,)
        entry = files._entry_from_stat(rec.key, name, parts, info)
        with self._db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                gen = int(self._meta(conn, "gen", "0") or 0)
                fid = self._upsert(conn, rec.root_id, parent, entry, gen)
                conn.execute("COMMIT")
                return fid
            except BaseException:
                self._rollback(conn)
                raise

    def _parts_or_empty(self, rec: RootRecord, parent: str) -> tuple[str, ...]:
        if not parent:
            return ()
        found = self.row(rec, parent)
        if found is None:
            raise NotFound()
        return found[1]

    def id_by_inode(self, rec: RootRecord, dev: int, ino: int) -> str | None:
        with self._db() as conn:
            row = conn.execute("SELECT id FROM files WHERE root=? AND dev=? AND ino=?",
                               (rec.root_id, dev, ino)).fetchone()
        return row["id"] if row else None

    def subtree_height(self, rec: RootRecord, fid: str) -> int:
        """Levels below an entry as far as the catalog knows them (0 for a file or an empty folder)."""
        with self._db() as conn:
            row = conn.execute(
                "WITH RECURSIVE sub(id, d) AS (SELECT id, 0 FROM files WHERE id=? AND root=? "
                "UNION ALL SELECT f.id, sub.d + 1 FROM files f JOIN sub ON f.parent = sub.id WHERE sub.d < 40) "
                "SELECT MAX(d) AS h FROM sub", (fid, rec.root_id)).fetchone()
        return int(row["h"] or 0)

    def used_bytes(self, rec: RootRecord) -> int:
        with self._db() as conn:
            row = conn.execute("SELECT COALESCE(SUM(size), 0) AS n FROM files WHERE root=? AND kind='file'",
                               (rec.root_id,)).fetchone()
        return int(row["n"])

    def update_from(self, rec: RootRecord, fid: str, entry: files.Entry) -> None:
        with self._db() as conn:
            conn.execute("UPDATE files SET size=?, mtime=? WHERE id=? AND root=?",
                         (entry.size, entry.mtime_ns, fid, rec.root_id))


class FileService:
    """Policy on top of the catalog: one root, setup rules, fresh listings, stale detection."""

    def __init__(self, state_dir: Path, home: Path, *, protected: Sequence[str | Path] = (),
                 clock: Callable[[], float] = time.monotonic, wall: Callable[[], float] = time.time,
                 rescan_after_s: float = RESCAN_AFTER_S, max_entries: int = MAX_SCAN_ENTRIES,
                 budget_s: float = SCAN_BUDGET_S) -> None:
        self.home = Path(home)
        self.protected = tuple(protected) + (Path(state_dir),)
        self.catalog = Catalog(state_dir, clock=clock, wall=wall, max_entries=max_entries, budget_s=budget_s)
        self.wall, self.rescan_after_s = wall, rescan_after_s
        self._lock = threading.Lock()
        self._fault = ""            # why the root is refused, as last logged

    # --- the root ---

    def validate_root(self, value: object, existing: Sequence[Root] = ()) -> Root:
        """The root for a path from the settings, or RootError (fixed, safe messages).

        Only the folder `Nightporch-Dateien` below the home folder is accepted as the first root
        (decision a of 15.12.2026); the folder is created on this explicit request. All other
        checks (system folders, secrets, state folder, overlap, one root) are those of
        files.register_root.
        """
        if not isinstance(value, str) or not value.strip() or len(value) > 200 or "\x00" in value:
            raise RootError("invalid root path")
        if not os.path.isabs(value):
            raise RootError("the root path must be absolute")
        candidate = os.path.abspath(value)
        if existing and os.path.realpath(candidate) == existing[0].path:
            return existing[0]
        default = files.default_root_path(self.home)
        if candidate == os.fspath(default):
            files.setup_root_dir(self.home)
        root = files.register_root(candidate, home=self.home, protected=self.protected, existing=existing)
        if root.path != os.path.realpath(os.fspath(default)):
            raise RootError("only the folder Nightporch-Dateien may be the first root")
        return root

    def commit_root(self, root: Root) -> RootRecord:
        return self.catalog.set_root(root)

    def active(self, value: str | None) -> RootRecord | None:
        """The registered root for the configured path, or None.

        When the catalog has none (deleted, or the operator set the path in the environment), the
        path is validated now and registered; a path that fails validation gives None, and the reason
        (a fixed text without a path) goes to the log once.
        """
        if not value:
            return None
        try:
            rec = self.catalog.get_root()
            if rec is None or rec.root.path != os.path.realpath(os.path.abspath(value)):
                rec = self.catalog.set_root(self.validate_root(value))
            for place in self.protected:  # the state or the notes may have moved into the area since it was registered
                real = os.path.realpath(place)
                if files._is_or_below(rec.root.path, real) or files._is_or_below(real, rec.root.path):
                    raise RootError("a protected folder is the root or lies inside it")
            self._fault = ""
            return rec
        except RootError as exc:
            if str(exc) != self._fault:
                self._fault = str(exc)
                log.warning("the file area is not available: %s", exc)
            return None

    @staticmethod
    def public_root(rec: RootRecord) -> dict:
        return {"id": rec.root_id, "label": rec.root.label}

    # --- scanning on demand ---

    def _scan(self, rec: RootRecord, parent: str = "", recursive: bool = True) -> ScanResult:
        if not self._lock.acquire(timeout=10):
            raise Busy("the catalog is busy")
        try:
            return self.catalog.scan(rec, parent, recursive=recursive)
        finally:
            self._lock.release()

    def _fresh(self, rec: RootRecord) -> bool:
        """Make sure a full scan exists and is not older than rescan_after_s; whether the last one is complete."""
        complete, at = self.catalog.scan_state()
        if at == 0 or self.wall() - at > self.rescan_after_s:
            return self._scan(rec).complete
        return complete

    def scan(self, rec: RootRecord) -> ScanResult:
        return self._scan(rec)

    # --- reads ---

    @staticmethod
    def _page(offset: object, limit: object) -> tuple[int, int]:
        try:
            offset, limit = int(offset), int(limit)
        except (TypeError, ValueError):
            raise InvalidName("offset and limit must be numbers") from None
        return max(0, min(offset, MAX_OFFSET)), max(1, min(limit, MAX_PAGE))

    def list_dir(self, rec: RootRecord, parent: str = "", offset: object = 0, limit: object = MAX_PAGE) -> dict:
        """One page of a folder ("" = the root), refreshed from disk first."""
        offset, limit = self._page(offset, limit)
        complete, at = self.catalog.scan_state()
        if at == 0:  # never scanned: one full pass first, afterwards only the folder itself is refreshed
            complete = self._scan(rec).complete
        if parent:
            found = self.catalog.row(rec, parent)
            if found is None or found[0]["kind"] != "dir":
                raise NotFound()
            try:
                files.info(rec.root, found[1], rec.key)
            except NotFound:
                self._refresh_parent(rec, found[0]["parent"])
                raise
        result = self._scan(rec, parent, recursive=False)
        entries, total = self.catalog.children(rec, parent, offset, limit)
        more = offset + limit < total
        return {"entries": entries, "total": total, "next_offset": offset + limit if more else None,
                "truncated": result.limited == "dir", "complete": complete, "path": self.catalog.trail(rec, parent)}

    def search(self, rec: RootRecord, text: object = "", label: object = "", offset: object = 0,
               limit: object = MAX_PAGE) -> dict:
        """Entries by name (substring) and/or label (exact), both case-insensitive."""
        offset, limit = self._page(offset, limit)
        if not isinstance(text, str) or not isinstance(label, str) or len(text) > MAX_QUERY_CHARS \
                or len(label) > MAX_QUERY_CHARS:
            raise InvalidName("invalid search")
        text = text.strip()
        wanted = clean_labels([label])[0] if label.strip() else ""
        if not text and not wanted:
            raise InvalidName("give a name or a label to search for")
        os.close(files.open_root(rec.root))  # RootError when the root is not the registered one
        complete = self._fresh(rec)
        entries, total = self.catalog.search(rec, text, wanted, offset, limit)
        more = offset + limit < total
        return {"entries": entries, "total": total, "next_offset": offset + limit if more else None,
                "complete": complete}

    def resolve(self, rec: RootRecord, fid: str) -> dict:
        """Metadata of one id, judged on the disk (fstat). NotFound, or StaleError after refreshing the row."""
        found = self.catalog.row(rec, fid)
        if found is None:
            raise NotFound()
        row, parts = found
        try:
            entry = files.info(rec.root, parts, rec.key)
        except NotFound:
            self._refresh_parent(rec, row["parent"])
            raise
        moved = (entry.dev, entry.ino) != (row["dev"], row["ino"])
        changed = row["kind"] == "file" and (entry.size, entry.mtime_ns) != (row["size"], row["mtime"])  # a folder's mtime moves with its content
        if moved or changed:
            self._refresh_parent(rec, row["parent"])
            raise StaleError("the file changed")
        return _public(row) | {"parent": row["parent"]}

    def read(self, rec: RootRecord, fid: str, cap: int = files.MAX_READ_BYTES) -> tuple[bytes, dict]:
        """(content, metadata) of one file id for delivery (D2), read through the checked descriptor.

        NotFound for an unknown id, a folder, a locked or vanished file; LimitError over `cap`;
        StaleError (after refreshing the row) when inode, size or mtime differ from the catalog row,
        also when the size moved while reading.
        """
        found = self.catalog.row(rec, fid)
        if found is None or found[0]["kind"] != "file":
            raise NotFound()
        row, parts = found
        try:
            data, entry = files.read_file(rec.root, parts, rec.key, cap)
        except NotFound:
            self._refresh_parent(rec, row["parent"])
            raise
        if (entry.dev, entry.ino) != (row["dev"], row["ino"]) \
                or (entry.size, entry.mtime_ns) != (row["size"], row["mtime"]) or len(data) != entry.size:
            self._refresh_parent(rec, row["parent"])
            raise StaleError("the file changed")
        return data, _public(row) | {"parent": row["parent"]}

    def note_mime(self, rec: RootRecord, fid: str, mime: str) -> None:
        """Remember the type the delivery decided on (derived data; never trusted for a later decision)."""
        try:
            self.catalog.set_mime(rec, fid, mime)
        except FilesError:
            pass

    def _refresh_parent(self, rec: RootRecord, parent: str) -> None:
        try:
            self._scan(rec, parent, recursive=False)
        except FilesError:
            pass

    def set_labels(self, rec: RootRecord, fid: str, labels: object) -> list[str]:
        clean = clean_labels(labels)
        self.resolve(rec, fid)
        self.catalog.set_labels(rec, fid, clean)
        return clean
