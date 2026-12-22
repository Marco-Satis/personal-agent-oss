"""Ordering the file root (package D3 of the file management).

Labels, rename, move, new folder, copy, a journal of these changes and "undo" for the reversible
ones. Everything here works on catalog ids; paths never come from a request, they are rebuilt from
the catalog row and then handed, as components, to the descriptor layer of `files.py`.

Rules:

* Nothing is deleted and nothing is overwritten. A taken name (also a look-alike) is a refusal
  with a free suggestion ("name (2).txt"). A copy is written in `incoming/` and named only when it is
  complete (fileupload.copy_file); all that is ever removed is that temporary file of its own.
* Every change on an existing entry carries the caller's ETag (`If-Match`). The entry is first
  judged on the disk (catalog.resolve); a different ETag, or a disk state that no longer matches
  the row, is a Precondition (HTTP 412) with the current ETag.
* All writers take one lock (thread lock plus the journal's flock), so two changes never run
  half-inside each other; of two renames to the same name exactly one wins, the other is refused.
* The journal line is written after the change succeeded. If writing it fails the change stays
  (never a silent revert of user data) and the answer says `journaled: false`.
* Undo is offered for rename, move, labels, copy, new folder and upload, for the newest UNDO_WINDOW
  changes, once each. It runs only when the object is still exactly what the journal recorded (place,
  inode, size, mtime) and the old name is free; otherwise it is refused and nothing is touched. Taking
  back a copy, a new folder (only while it is empty) or an upload moves the created object into the
  trash (D5); it is not deleted. For a label change only the labels must still be the recorded ones:
  the content may have changed since, because taking labels back touches nothing on the disk.
* Rows of the catalog are updated in place after a change, so ids survive a rename or move. The rows of a
  trashed entry are kept aside, so ids and labels also survive the way into the trash and back.
* The trash (D5): `trash` moves an entry below `.nightporch/trash/`, `restore` brings it back under
  its old name (never over another entry), `purge`/`empty_trash` delete for good (module `filetrash`,
  the only place that deletes; the trash counts toward the quota).
"""

from __future__ import annotations

import logging
import os
import threading
import time
from contextlib import contextmanager
from typing import Iterator

from . import filetrash, fileupload, files
from .filecatalog import FileService, RootRecord, _public, clean_labels
from .filejournal import UNDO_WINDOW, UNDOABLE, JournalFile, open_journal
from .files import (Busy, Conflict, FilesError, InvalidName, LimitError, NotFound, NotUndoable, OpError,
                    Precondition, QuotaError, StaleError)

log = logging.getLogger(__name__)

LOCK_WAIT_S = 10.0
ORIGIN = object()          # "the caller named no folder": restore goes back to where the entry came from


def _etag(row) -> str:  # noqa: ANN001
    return files.make_etag(row["id"], row["ino"], row["mtime"], row["size"])


def _counted(confirmed: object, count: int) -> bool:
    """The person named exactly the number of files that would go (a bool or another number does not count)."""
    return isinstance(confirmed, int) and not isinstance(confirmed, bool) and confirmed == count


def _labels(row) -> list[str]:  # noqa: ANN001
    return [x for x in row["labels"].split("\n") if x]


class Organizer:
    """The write side of the file area; one instance per FileService."""

    def __init__(self, service: FileService) -> None:
        self.service = service
        self.catalog = service.catalog
        self._lock = threading.Lock()

    # --- plumbing ---

    @contextmanager
    def _exclusive(self, rec: RootRecord) -> Iterator[JournalFile]:
        if not self._lock.acquire(timeout=LOCK_WAIT_S):
            raise Busy("the file area is busy")
        try:
            with open_journal(rec.root) as journal:
                yield journal
        finally:
            self._lock.release()

    def _object(self, rec: RootRecord, fid: str, if_match: str | None):  # noqa: ANN202
        """(row, parts) of an entry whose disk state and ETag match; Precondition otherwise."""
        try:
            self.service.resolve(rec, fid)
        except StaleError:
            found = self.catalog.row(rec, fid)
            raise Precondition("the entry changed", _etag(found[0]) if found else None) from None
        found = self.catalog.row(rec, fid)
        if found is None:
            raise NotFound()
        row, parts = found
        if if_match is not None and if_match != _etag(row):
            raise Precondition("the entry changed", _etag(row))
        return row, parts

    def _folder(self, rec: RootRecord, fid: object) -> tuple[str, tuple[str, ...]]:
        """(catalog id, parts) of a destination folder; "" or None is the root."""
        if fid in ("", None):
            return "", ()
        if not isinstance(fid, str):
            raise InvalidName("the target folder is not valid")
        row, parts = self._object(rec, fid, None)
        if row["kind"] != "dir":
            raise InvalidName("the target is not a folder")
        return fid, parts

    def _room(self, rec: RootRecord, journal: JournalFile | None = None) -> int:
        """Free quota in bytes: the root's quota minus the visible files minus what the trash still holds."""
        if journal is None:
            with self._exclusive(rec) as own:
                return self._room(rec, own)
        self._refresh_for_quota(rec)
        trash = filetrash.Store(rec.root, journal).used_bytes()
        # leftovers of broken uploads in incoming/ still fill the disk, so they count until the sweep removes them
        return files.ROOT_QUOTA_BYTES - self.catalog.used_bytes(rec) - trash - fileupload.leftover_bytes(rec.root)

    def _refresh_for_quota(self, rec: RootRecord) -> None:
        """Refresh a stale catalog before a quota decision, but only when the last full scan finished in budget.

        A scan that already ran into its time or entry limit would run into it again on every upload, so
        it is not repeated here; the quota is then judged on the last known state.
        """
        svc = self.service
        try:
            complete, at = svc.catalog.scan_state()
            if complete and at and svc.wall() - at > svc.rescan_after_s:
                svc._scan(rec)
        except FilesError:
            pass

    def _view(self, rec: RootRecord, fid: str, **extra: object) -> dict:
        found = self.catalog.row(rec, fid)
        if found is None:
            raise NotFound()
        return _public(found[0]) | {"parent": found[0]["parent"]} | extra

    def _record(self, journal: JournalFile, entry: dict) -> int | None:
        try:
            return journal.append(entry)
        except (OSError, FilesError):
            log.warning("a change was made but the journal line could not be written")
            return None

    def _sync(self, rec: RootRecord, *parents: str) -> None:
        for parent in parents:
            self.service._refresh_parent(rec, parent)

    @staticmethod
    def _base(op: str, person: str, row, st, name: str, by: str = "person", **extra: object) -> dict:  # noqa: ANN001
        return {"op": op, "actor": by, "person": person, "id": row["id"], "kind": row["kind"],
                "dev": st.st_dev, "ino": st.st_ino, "size": 0 if row["kind"] == "dir" else st.st_size,
                "mtime_ns": st.st_mtime_ns, "name": name, **extra}

    # --- labels ---

    def label(self, rec: RootRecord, fid: str, labels: object, if_match: str, person: str,
              by: str = "person") -> dict:
        clean = clean_labels(labels)
        _check_by(by)
        with self._exclusive(rec) as journal:
            row, parts = self._object(rec, fid, if_match)
            old = _labels(row)
            self.catalog.set_labels(rec, fid, clean)
            entry = files.info(rec.root, parts, rec.key)
            seq = self._record(journal, self._base("label", person, row, _St(entry), row["name"], by,
                                                   labels_old=old, labels_new=clean))
        return self._view(rec, fid, seq=seq, journaled=seq is not None)

    # --- rename and move ---

    def rename(self, rec: RootRecord, fid: str, name: object, if_match: str, person: str,
               by: str = "person") -> dict:
        if not isinstance(name, str):
            raise InvalidName("the name must be text")
        _check_by(by)
        with self._exclusive(rec) as journal:
            row, parts = self._object(rec, fid, if_match)
            return self._relocate(rec, journal, "rename", row, parts, row["parent"], parts[:-1], name, person, by)

    def move(self, rec: RootRecord, fid: str, parent: object, if_match: str, person: str,
             by: str = "person") -> dict:
        _check_by(by)
        with self._exclusive(rec) as journal:
            row, parts = self._object(rec, fid, if_match)
            parent_id, parent_parts = self._folder(rec, parent)
            if parent_id == row["parent"]:
                raise InvalidName("the entry is already in this folder")
            return self._relocate(rec, journal, "move", row, parts, parent_id, parent_parts, row["name"], person, by)

    def _relocate(self, rec: RootRecord, journal: JournalFile, op: str, row, parts: tuple[str, ...],  # noqa: ANN001
                  new_parent: str, new_parent_parts: tuple[str, ...], new_name: str, person: str,
                  by: str = "person") -> dict:
        fid = row["id"]
        old_parent = files.info(rec.root, parts[:-1], rec.key)
        rows = self.catalog.subtree_rows(rec, fid)
        height = self.catalog.subtree_height(rec, fid) if row["kind"] == "dir" else 0
        st, final = files.rename_entry(rec.root, parts, new_parent_parts, new_name, (row["dev"], row["ino"]),
                                       subtree_depth=height)
        self._follow(rec, row, rows, new_parent, final)
        seq = self._record(journal, self._base(
            op, person, row, st, final, by, old=list(parts), new=list(new_parent_parts) + [final],
            old_parent=[old_parent.dev, old_parent.ino], frm=parts[-1]))
        return self._view(rec, fid, seq=seq, journaled=seq is not None)

    def _follow(self, rec: RootRecord, row, rows: list[dict], parent: str, name: str) -> None:  # noqa: ANN001
        """Let the catalog follow a rename that already happened on the disk."""
        for _ in range(2):                       # a scan of another process can hold the catalog for a few seconds
            try:
                return self.catalog.relocate(rec, row["id"], parent, name, rows)
            except FilesError:
                continue
        log.warning("the catalog could not follow a change; the next scan repairs it")
        self._sync(rec, parent, row["parent"])   # the new folder first: its scan finds the row by inode and keeps it

    # --- new folder and copy ---

    def mkdir(self, rec: RootRecord, parent: object, name: object, person: str, by: str = "person") -> dict:
        if not isinstance(name, str):
            raise InvalidName("the name must be text")
        _check_by(by)
        with self._exclusive(rec) as journal:
            parent_id, parent_parts = self._folder(rec, parent)
            st, shown = files.make_dir(rec.root, parent_parts, name)
            fid = self._register(rec, parent_id, shown, st)
            found = self.catalog.row(rec, fid)
            seq = self._record(journal, self._base("mkdir", person, found[0], st, shown, by, created=True,
                                                   new=list(parent_parts) + [shown]))
        return self._view(rec, fid, seq=seq, journaled=seq is not None)

    def copy(self, rec: RootRecord, fid: str, parent: object, name: object, if_match: str, person: str) -> dict:
        with self._exclusive(rec) as journal:
            row, parts = self._object(rec, fid, if_match)
            if row["kind"] != "file":
                raise InvalidName("only files can be copied")
            parent_id, parent_parts = self._folder(rec, parent)
            target = row["name"] if name in (None, "") else name
            if not isinstance(target, str):
                raise InvalidName("the name must be text")
            room = self._room(rec, journal)
            st, shown = fileupload.copy_file(rec.root, parts, parent_parts, target, (row["dev"], row["ino"]), room=room)
            new_id = self._register(rec, parent_id, shown, st)
            found = self.catalog.row(rec, new_id)
            seq = self._record(journal, self._base("copy", person, found[0], st, shown, created=True,
                                                   source=fid, new=list(parent_parts) + [shown]))
        return self._view(rec, new_id, seq=seq, journaled=seq is not None)

    # --- upload (package D4) ---

    def upload_check(self, rec: RootRecord, parent: object, name: object, length: int,
                     limit: int | None = None) -> str:
        """Judge folder, name, size, quota and disk before the first byte is read; returns the checked name.

        Raises InvalidName, TooLarge, NotFound, Conflict (with a suggestion) or QuotaError.
        """
        if not isinstance(name, str):
            raise InvalidName("the name must be text")
        checked = files.check_name(name)
        cap = min(fileupload.MAX_UPLOAD_BYTES if limit is None else limit, fileupload.UPLOAD_CEILING_BYTES)
        if length > cap:
            raise fileupload.TooLarge("the file is larger than the allowed size")
        _, parent_parts = self._folder(rec, parent)
        room = self._room(rec)
        return fileupload.preflight(rec.root, parent_parts, checked, length, room=room)

    def upload(self, rec: RootRecord, parent: object, name: object, length: int, read, person: str, *,  # noqa: ANN001
               magic, limit: int | None = None, extra_waiting=None, by: str = "person") -> dict:  # noqa: ANN001
        """Store one received stream as a new file below a folder; returns the new entry (no overwrite, ever).

        The slow part (reading the body) runs outside the lock, so ordering is not blocked; the folder
        and the limits are judged again inside the lock before the file gets its name. The journal line
        `upload` can be undone: that moves the new file into the trash.
        """
        _check_by(by)
        checked = self.upload_check(rec, parent, name, length, limit)
        incoming = fileupload.receive(rec.root, read, length, checked, magic=magic, limit=limit,
                                      extra_waiting=extra_waiting)
        try:
            with self._exclusive(rec) as journal:
                parent_id, parent_parts = self._folder(rec, parent)
                room = self._room(rec, journal)
                st, shown = fileupload.commit(rec.root, incoming, parent_parts, checked, room=room)
                fid = self._register(rec, parent_id, shown, st)
                found = self.catalog.row(rec, fid)
                seq = self._record(journal, self._base("upload", person, found[0], st, shown, by, created=True,
                                                       new=list(parent_parts) + [shown]))
        finally:
            incoming.close()
        return self._view(rec, fid, seq=seq, journaled=seq is not None)

    def _register(self, rec: RootRecord, parent_id: str, name: str, st) -> str:  # noqa: ANN001
        try:
            return self.catalog.add_entry(rec, parent_id, name, st)
        except FilesError:
            log.warning("the catalog could not follow a change; the next scan repairs it")
            self._sync(rec, parent_id)
            found = self.catalog.id_by_inode(rec, st.st_dev, st.st_ino)
            if found is None:
                raise
            return found

    # --- the trash (package D5) ---

    def _to_trash(self, rec: RootRecord, journal: JournalFile, row, parts: tuple[str, ...], person: str,  # noqa: ANN001
                  by: str, *, only_empty: bool = False) -> dict:
        """Move a judged entry into the trash, put its catalog rows aside; returns the public trash view."""
        now = time.time()
        rows = self.catalog.subtree_rows(rec, row["id"])
        item = filetrash.Store(rec.root, journal).put(
            parts, (row["dev"], row["ino"]),
            {"id": row["id"], "parent": row["parent"], "by": by, "person": person, "only_empty": only_empty}, now)
        for _ in range(2):                       # a second try, as in `_follow`: only here are ids and labels saved
            try:
                self.catalog.stash(rec, row["id"], item["n"], rows)
                break
            except FilesError:
                continue
        else:
            log.warning("the catalog could not follow a change; the next scan repairs it")
            self._sync(rec, row["parent"])
        return filetrash.public_item(item, now) | {"origin": row["id"]}

    def trash(self, rec: RootRecord, fid: str, if_match: str, person: str, by: str = "person") -> dict:
        """Put one file or folder into the trash (a move, not a delete). `by` is the trigger: person or assistant."""
        if by not in ("person", "assistant"):
            raise InvalidName("the trigger is not valid")
        with self._exclusive(rec) as journal:
            row, parts = self._object(rec, fid, if_match)
            view = self._to_trash(rec, journal, row, parts, person, by)
            seq = self._record(journal, {"op": "trash", "actor": by, "person": person, "id": row["id"],
                                         "kind": row["kind"], "name": row["name"], "trash": view["nr"],
                                         "size": view["size"], "parent": row["parent"]})
        return view | {"seq": seq, "journaled": seq is not None}

    def trash_list(self, rec: RootRecord) -> dict:
        """What the trash holds (newest first) and how many bytes it counts toward the quota."""
        now = time.time()
        with self._exclusive(rec) as journal:
            store = filetrash.Store(rec.root, journal)
            store.reconcile()                    # drop ghost entries and adopt unlisted objects after a crash
            items = store.items()
            self._prune(rec, store)
        shown = [filetrash.public_item(i, now) for i in sorted(items, key=lambda i: (i["ts"], i["n"]), reverse=True)]
        return {"entries": shown, "total": len(shown), "bytes": sum(i["size"] for i in items),
                "keep_days": filetrash.TRASH_DAYS}

    def _prune(self, rec: RootRecord, store: filetrash.Store) -> None:
        """Drop the rows kept aside for trash entries that are gone for good."""
        try:
            self.catalog.prune_trashed(rec, [i["n"] for i in store.items()])
        except FilesError:
            log.warning("the catalog could not drop the rows of deleted trash entries")

    def _origin(self, rec: RootRecord, item: dict) -> tuple[str, tuple[str, ...]]:
        """(catalog id, parts) of the folder an entry came from; OriginMissing when it is gone."""
        if item["parent"] == "":
            return "", ()
        pid = self.catalog.id_by_inode(rec, item["pdev"], item["pino"])
        if pid is None:
            try:
                self.service._scan(rec)
            except FilesError:
                pass
            pid = self.catalog.id_by_inode(rec, item["pdev"], item["pino"])
        if pid is None:
            raise filetrash.OriginMissing("the origin folder is gone")
        try:
            row, parts = self._object(rec, pid, None)
        except (NotFound, Precondition):
            raise filetrash.OriginMissing("the origin folder is gone") from None
        if row["kind"] != "dir":
            raise filetrash.OriginMissing("the origin folder is gone")
        return pid, parts

    def origin_folder(self, rec: RootRecord, number: int) -> tuple[str, ...]:
        """Where a restore without a target puts trash entry `number` right now: the folder's parts, () for the root."""
        with self._exclusive(rec) as journal:
            item = next((i for i in filetrash.Store(rec.root, journal).items() if i["n"] == number), None)
            if item is None:
                raise NotFound()
            return self._origin(rec, item)[1]

    def count_files(self, rec: RootRecord, parts: tuple[str, ...]) -> int | None:
        """How many files lie below a folder, counted on the disk; None when there are too many to count."""
        root_fd = files.open_root(rec.root)
        above = -1
        try:
            above = files._open_dir_parts(root_fd, rec.root, parts[:-1])
            info = files._lstat_at(above, parts[-1])
            if info is None:
                raise NotFound()
            return filetrash.measure(above, parts[-1], info, rec.root.dev)[1]
        except LimitError:
            return None
        finally:
            for fd in (above, root_fd):
                if fd >= 0:
                    os.close(fd)

    def _adopt(self, rec: RootRecord, fid: str) -> None:
        """Read a restored folder tree into the catalog, folder by folder (a recursive scan below one folder
        would also sweep the rows of everything else)."""
        queue, seen = [fid], 0
        while queue and seen < filetrash.MAX_TREE_ENTRIES:
            pid = queue.pop()
            self.service._scan(rec, pid, recursive=False)
            offset = 0
            while True:
                rows, total = self.catalog.children(rec, pid, offset, 500)
                seen += len(rows)
                queue.extend(r["id"] for r in rows if r["kind"] == "dir")
                offset += len(rows)
                if not rows or offset >= total:
                    break

    def restore(self, rec: RootRecord, number: object, person: str, parent: object = ORIGIN,
                name: object = None, by: str = "person") -> dict:
        """Bring a trash entry back (never over another entry).

        Without `parent` it goes to its origin folder (OriginMissing when that is gone); with `parent`
        ("" is the root) to that folder. `name` may choose another name; a taken name is a Conflict with
        a free suggestion.
        """
        if not isinstance(number, int) or isinstance(number, bool):
            raise NotFound()
        if name is not None and not isinstance(name, str):
            raise InvalidName("the name must be text")
        _check_by(by)
        with self._exclusive(rec) as journal:
            store = filetrash.Store(rec.root, journal)
            item = next((i for i in store.items() if i["n"] == number), None)
            if item is None:
                raise NotFound()
            parent_id, parent_parts = self._origin(rec, item) if parent is ORIGIN else self._folder(rec, parent)
            done, st, shown = store.restore(number, parent_parts, name or None)
            try:
                self.catalog.unstash(rec, number, st, parent_id, shown)
            except FilesError:
                log.warning("the ids and labels of a restored entry could not be put back")
            new_id = self._register(rec, parent_id, shown, st)
            if done["kind"] == "dir":
                try:
                    self._adopt(rec, new_id)
                except FilesError:
                    log.warning("the catalog could not read a restored folder; the next scan repairs it")
            found = self.catalog.row(rec, new_id)
            seq = self._record(journal, {"op": "restore", "actor": by, "person": person, "id": new_id,
                                         "kind": done["kind"], "name": shown, "trash": number,
                                         "parent": found[0]["parent"] if found else parent_id})
        return self._view(rec, new_id, seq=seq, journaled=seq is not None, nr=number)

    def purge(self, rec: RootRecord, number: object, person: str, *, max_files: int = filetrash.MAX_PERMANENT_FILES,
              confirmed_files: object = None) -> dict:
        """Delete one trash entry for good.

        More than `max_files` files in it is TooMany (nothing touched) unless the caller names exactly that
        number (`confirmed_files`): the person saw "N files will be gone" and says N. A different
        number (the entry changed meanwhile) is TooMany again with the current one.
        """
        if not isinstance(number, int) or isinstance(number, bool):
            raise NotFound()
        with self._exclusive(rec) as journal:
            store = filetrash.Store(rec.root, journal)
            item = next((i for i in store.items() if i["n"] == number), None)
            if item is None:
                raise NotFound()
            count = max(1, item["files"])
            if count > max_files and not _counted(confirmed_files, count):
                raise filetrash.TooMany("too many files", count)
            removed, failed = store.remove([number])
            self._prune(rec, store)
            if failed:
                raise OpError("the entry could not be removed")
            seq = self._record(journal, {"op": "purge", "actor": "person", "person": person, "count": removed})
        return {"removed": removed, "files": count, "seq": seq, "journaled": seq is not None}

    def empty_trash(self, rec: RootRecord, person: str, *, max_files: int = filetrash.MAX_PERMANENT_FILES,
                    confirmed_files: object = None) -> dict:
        """Delete everything in the trash for good. More than `max_files` files in total is TooMany unless
        the caller names exactly that total (`confirmed_files`); a changed total is TooMany again."""
        with self._exclusive(rec) as journal:
            store = filetrash.Store(rec.root, journal)
            items = store.items()
            total = sum(max(1, i["files"]) for i in items)
            if total > max_files and not _counted(confirmed_files, total):
                raise filetrash.TooMany("too many files", total)
            removed, failed = store.remove([i["n"] for i in items])
            self._prune(rec, store)
            seq = self._record(journal, {"op": "purge", "actor": "person", "person": person, "count": removed}) \
                if removed else None
        return {"removed": removed, "failed": failed, "files": total, "seq": seq, "journaled": seq is not None}

    # --- journal and undo ---

    def journal(self, rec: RootRecord) -> list[dict]:
        """The newest changes (newest first) with `undone` and `undoable`; names, no paths."""
        with self._exclusive(rec) as journal:
            items = journal.entries()
        done = {e.get("of") for e in items if e["op"] == "undo"}
        window = [e for e in items if e["op"] != "undo"][-UNDO_WINDOW:]
        out = []
        for e in reversed(window):
            out.append({"seq": e["seq"], "ts": e.get("ts", 0), "op": e["op"], "kind": e.get("kind", ""),
                        "id": e.get("id", ""), "name": e.get("name", ""), "from": e.get("frm"),
                        "undone": e["seq"] in done,
                        "undoable": e["op"] in UNDOABLE and e["seq"] not in done})
        return out

    def undo(self, rec: RootRecord, seq: object, person: str) -> dict:
        if not isinstance(seq, int) or isinstance(seq, bool):
            raise NotFound()
        with self._exclusive(rec) as journal:
            items = journal.entries()
            window = [e for e in items if e["op"] != "undo"][-UNDO_WINDOW:]
            target = next((e for e in window if e["seq"] == seq), None)
            if target is None:
                raise NotFound()
            if any(e["op"] == "undo" and e.get("of") == seq for e in items):
                raise NotUndoable("already undone")
            if target["op"] not in UNDOABLE:
                raise NotUndoable("this change cannot be undone")
            try:
                if target["op"] == "label":
                    view = self._undo_label(rec, target)
                elif target["op"] in ("copy", "mkdir", "upload"):
                    view = self._undo_created(rec, journal, target, person)
                else:
                    view = self._undo_move(rec, target)
            except (KeyError, TypeError, ValueError):
                raise NotUndoable("the journal entry is damaged") from None
            line = {"op": "undo", "actor": "person", "person": person, "of": seq, "id": target.get("id", ""),
                    "kind": target.get("kind", ""), "name": view.get("name", ""), "undid": target["op"]}
            new_seq = self._record(journal, line)
        return view | {"seq": new_seq, "journaled": new_seq is not None, "undone_seq": seq}

    def _undo_created(self, rec: RootRecord, journal: JournalFile, target: dict, person: str) -> dict:
        """Take back a copy, a new folder or an upload: the object goes into the trash, nothing is deleted.

        Only when it is still exactly what the journal recorded (place, inode, and for a file size and
        mtime); a folder only while it is empty.
        """
        fid = str(target["id"])
        dev, ino = int(target["dev"]), int(target["ino"])
        new = [str(x) for x in target["new"]]
        try:
            row, parts = self._object(rec, fid, None)
        except (NotFound, Precondition):
            raise NotUndoable("the entry changed since") from None
        if list(parts) != new or (row["dev"], row["ino"]) != (dev, ino):
            raise NotUndoable("the entry was changed or moved since")
        now = files.info(rec.root, parts, rec.key)
        if (now.dev, now.ino) != (dev, ino) or (
                row["kind"] == "file" and (now.size, now.mtime_ns) != (int(target["size"]), int(target["mtime_ns"]))):
            raise NotUndoable("the entry was changed since")
        return self._to_trash(rec, journal, row, parts, person, "person", only_empty=row["kind"] == "dir")

    def _undo_label(self, rec: RootRecord, target: dict) -> dict:
        fid = str(target["id"])
        try:
            row, _ = self._object(rec, fid, None)
        except (NotFound, Precondition):
            raise NotUndoable("the entry changed since") from None
        if _labels(row) != list(target["labels_new"]):
            raise NotUndoable("the labels changed since")
        self.catalog.set_labels(rec, fid, clean_labels(list(target["labels_old"])))
        return self._view(rec, fid)

    def _undo_move(self, rec: RootRecord, target: dict) -> dict:
        fid = str(target["id"])
        dev, ino = int(target["dev"]), int(target["ino"])
        old, new = [str(x) for x in target["old"]], [str(x) for x in target["new"]]
        try:
            row, parts = self._object(rec, fid, None)
        except (NotFound, Precondition):
            raise NotUndoable("the entry changed since") from None
        if list(parts) != new or (row["dev"], row["ino"]) != (dev, ino):
            raise NotUndoable("the entry was changed or moved since")
        now = files.info(rec.root, parts, rec.key)
        if (now.dev, now.ino) != (dev, ino) or (
                row["kind"] == "file" and (now.size, now.mtime_ns) != (int(target["size"]), int(target["mtime_ns"]))):
            raise NotUndoable("the entry was changed since")
        old_parent_parts = tuple(old[:-1])
        try:
            parent = files.info(rec.root, old_parent_parts, rec.key)
        except NotFound:
            raise NotUndoable("the old folder is gone") from None
        if parent.kind != "dir" or [parent.dev, parent.ino] != [int(x) for x in target["old_parent"]]:
            raise NotUndoable("the old folder is not the same any more")
        parent_id = "" if not old_parent_parts else self.catalog.id_by_inode(rec, parent.dev, parent.ino)
        if parent_id is None:  # the folder is there, only its row is missing: read the tree once and ask again
            try:
                self.service._scan(rec)
            except FilesError:
                pass
            parent_id = self.catalog.id_by_inode(rec, parent.dev, parent.ino)
        if parent_id is None:  # decided before the rename, so no entry moves without a catalog row to follow
            self._sync(rec, row["parent"])
            raise StaleError("the old folder is not in the catalog")
        height = self.catalog.subtree_height(rec, fid) if row["kind"] == "dir" else 0
        rows = self.catalog.subtree_rows(rec, fid)
        try:
            files.rename_entry(rec.root, parts, old_parent_parts, old[-1], (dev, ino),
                               subtree_depth=height, restore=True)
        except InvalidName as exc:
            raise NotUndoable(str(exc)) from None
        self._follow(rec, row, rows, parent_id, old[-1])
        return self._view(rec, fid)


def _check_by(by: str) -> None:
    """Who triggered a change: the person, or the assistant acting for them (journal and audit say so)."""
    if by not in ("person", "assistant"):
        raise InvalidName("the trigger is not valid")


class _St:
    """The few stat fields `_base` reads, taken from an Entry."""

    def __init__(self, entry: files.Entry) -> None:
        self.st_dev, self.st_ino, self.st_size, self.st_mtime_ns = entry.dev, entry.ino, entry.size, entry.mtime_ns


__all__ = ["Organizer", "Conflict", "QuotaError"]
