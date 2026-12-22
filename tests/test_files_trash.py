"""D5: the trash of the file root (move in, list, restore, delete for good, clean-up after 30 days, undo).

Core tests use FileService + Organizer in a temp home; route tests run the real web listener with the
helpers of test_web_files. Everything happens below pytest's `tmp_path`; nothing touches a real home
folder, the network or a real account. Process-wide state (monkeypatched switches) is restored by
`monkeypatch`.
"""

import ast
import errno
import hashlib
import inspect
import json
import os
import time
from pathlib import Path

import pytest
from test_files_organize import (consistent, disk_tree, find, home, listing, org, put, rec, state,  # noqa: F401
                                 svc, tag, tree, web_files)
from test_web_approvals import unconfirm
from test_web_auth import call, fast_scrypt  # noqa: F401 - fast_scrypt is an autouse fixture
from test_web_files import app, clean_env  # noqa: F401 - fixtures

import personal_agent
from personal_agent import fdtree, fileorganize, filetrash, files
from personal_agent.audit import AUDIT_FILE, read_audit
from personal_agent.filejournal import open_journal
from personal_agent.files import (Conflict, FilesError, InvalidName, LimitError, NotFound, NotUndoable, OpError,
                                  QuotaError, RootError, StaleError)
from personal_agent.web import auth
from personal_agent.web.auth import RateLimit

DAY = 86_400
EVERY = range(1, 100_000)  # purge_expired has no "everything due" mode any more


# --- helpers -----------------------------------------------------------------------------------------


def trash_root(rec):
    return os.path.join(rec.root.path, files.APP_DIR, "trash")


def trash_days(rec):
    path = trash_root(rec)
    return sorted(os.listdir(path)) if os.path.isdir(path) else []


def in_trash(rec):
    """Every object name below the trash folder (day/name), sorted."""
    out = []
    for day in trash_days(rec):
        out.extend(f"{day}/{n}" for n in os.listdir(os.path.join(trash_root(rec), day)))
    return sorted(out)


def names(svc, rec, parent=""):
    return sorted(e["name"] for e in svc.list_dir(rec, parent)["entries"])


def age(rec, number, seconds):
    """Make one trash entry look `seconds` older (the index holds the deletion time)."""
    with open_journal(rec.root) as journal:
        data = filetrash._read_index(journal.app_fd)
        for item in data["items"]:
            if item["n"] == number:
                item["ts"] -= int(seconds)
        filetrash._write_index(journal.app_fd, data)


def index_items(rec):
    with open_journal(rec.root) as journal:
        return filetrash.Store(rec.root, journal).items()


def kept_rows(svc):
    with svc.catalog._db() as conn:
        return conn.execute("SELECT COUNT(*) FROM trashed").fetchone()[0]


def sha_tree(path):
    """(relative name, sha256 or link target) of everything below `path`, for before/after comparisons."""
    out = []
    for base, dirs, items in os.walk(path):
        for name in dirs + items:
            full = os.path.join(base, name)
            rel = os.path.relpath(full, path)
            if os.path.islink(full):
                out.append((rel, "->" + os.readlink(full)))
            elif os.path.isfile(full):
                out.append((rel, hashlib.sha256(Path(full).read_bytes()).hexdigest()))
            else:
                out.append((rel, "dir"))
    return sorted(out)


# --- into the trash and back ---------------------------------------------------------------------------


def test_trashing_moves_the_entry_into_the_trash_and_hides_it(svc, rec, org, tree):
    item = find(svc, rec, "a.txt")
    view = org.trash(rec, item["id"], item["etag"], "marco")
    assert view["nr"] == 1 and view["name"] == "a.txt" and view["by"] == "person" and view["days_left"] == 30
    assert view["kind"] == "file" and view["size"] == 5 and view["journaled"] and view["origin"] == item["id"]
    assert not os.path.exists(os.path.join(rec.root.path, "a.txt"))
    days = trash_days(rec)
    assert len(days) == 1 and filetrash.day_of(time.time() - 5) in (days[0], filetrash.day_of(time.time() + 5))
    assert os.listdir(os.path.join(trash_root(rec), days[0])) == [item["id"]]
    assert Path(trash_root(rec), days[0], item["id"]).read_bytes() == b"alpha"
    for path in (trash_root(rec), os.path.join(trash_root(rec), days[0])):
        assert (os.stat(path).st_mode & 0o777) == 0o700 and os.stat(path).st_uid == os.geteuid()
    assert "a.txt" not in names(svc, rec) and svc.search(rec, text="a.txt")["entries"] == []
    shown = org.trash_list(rec)
    assert shown["total"] == 1 and shown["bytes"] == 5 and shown["keep_days"] == 30
    assert shown["entries"][0] == {"nr": 1, "id": item["id"], "name": "a.txt", "kind": "file", "size": 5, "files": 1,
                                   "deleted": shown["entries"][0]["deleted"], "days_left": 30, "by": "person"}
    consistent(svc, rec)
    line = [e for e in org.journal(rec) if e["op"] == "trash"][0]
    assert line["undoable"] is False and line["name"] == "a.txt"


def test_a_folder_goes_in_whole_and_comes_back_with_its_subtree(svc, rec, org, tree):
    folder = find(svc, rec, "Berichte")
    view = org.trash(rec, folder["id"], folder["etag"], "marco")
    assert view["kind"] == "dir" and view["files"] == 2 and view["size"] == 5
    assert "Berichte" not in names(svc, rec) and not os.path.exists(os.path.join(rec.root.path, "Berichte"))
    consistent(svc, rec)
    back = org.restore(rec, view["nr"], "marco")
    assert back["name"] == "Berichte" and back["nr"] == view["nr"] and back["journaled"]
    assert find(svc, rec, "Berichte/Alt/old.txt")["name"] == "old.txt"
    assert Path(rec.root.path, "Berichte", "q1.txt").read_bytes() == b"q1"
    assert org.trash_list(rec)["total"] == 0 and trash_days(rec) == []
    consistent(svc, rec)


def test_restore_puts_a_file_back_under_its_old_name_and_content(svc, rec, org, tree):
    item = find(svc, rec, "Berichte/q1.txt")
    view = org.trash(rec, item["id"], item["etag"], "marco")
    assert names(svc, rec, find(svc, rec, "Berichte")["id"]) == ["Alt"]
    back = org.restore(rec, view["nr"], "marco")
    assert back["name"] == "q1.txt"
    assert Path(rec.root.path, "Berichte", "q1.txt").read_bytes() == b"q1"
    assert org.trash_list(rec)["entries"] == [] and in_trash(rec) == []
    consistent(svc, rec)
    ops = [e["op"] for e in org.journal(rec)]
    assert ops[:2] == ["restore", "trash"]


@pytest.mark.parametrize("scan_between", [False, True])
def test_ids_and_labels_survive_the_trash(svc, rec, org, tree, scan_between):
    paths = ("a.txt", "Berichte", "Berichte/Alt/old.txt")
    before = {}
    for i, path in enumerate(paths):
        before[path] = find(svc, rec, path)["id"]
        svc.set_labels(rec, before[path], [f"marke{i}"])
    numbers = []
    for path in ("a.txt", "Berichte"):
        item = find(svc, rec, path)
        numbers.append(org.trash(rec, item["id"], item["etag"], "marco")["nr"])
    assert svc.search(rec, label="marke2")["entries"] == []          # out of sight while it is in the trash
    if scan_between:
        svc.scan(rec)
    for number in numbers:
        org.restore(rec, number, "marco")
    for i, path in enumerate(paths):
        now = find(svc, rec, path)
        assert (now["id"], now["labels"]) == (before[path], [f"marke{i}"])
        assert [e["id"] for e in svc.search(rec, label=f"marke{i}")["entries"]] == [before[path]]
    consistent(svc, rec)
    assert kept_rows(svc) == 0


def test_a_catalog_that_is_busy_once_still_saves_ids_and_labels(svc, rec, org, tree, monkeypatch):
    item = find(svc, rec, "a.txt")
    svc.set_labels(rec, item["id"], ["wichtig"])
    real, calls = svc.catalog.stash, []

    def busy_once(*args):
        calls.append(1)
        if len(calls) == 1:
            raise RootError("the catalog is not available")
        return real(*args)

    monkeypatch.setattr(svc.catalog, "stash", busy_once)
    number = org.trash(rec, find(svc, rec, "a.txt")["id"], find(svc, rec, "a.txt")["etag"], "marco")["nr"]
    assert len(calls) == 2 and "a.txt" not in names(svc, rec)
    org.restore(rec, number, "marco")
    now = find(svc, rec, "a.txt")
    assert (now["id"], now["labels"]) == (item["id"], ["wichtig"])
    consistent(svc, rec)


def test_a_catalog_that_stays_busy_loses_the_labels_but_never_the_file(svc, rec, org, tree, monkeypatch):
    item = find(svc, rec, "a.txt")

    def busy(*args):
        raise RootError("the catalog is not available")

    monkeypatch.setattr(svc.catalog, "stash", busy)
    number = org.trash(rec, item["id"], item["etag"], "marco")["nr"]
    assert "a.txt" not in names(svc, rec)
    org.restore(rec, number, "marco")
    assert Path(rec.root.path, "a.txt").read_bytes() == b"alpha"
    consistent(svc, rec)


def test_labels_of_a_trashed_entry_are_gone_once_it_is_deleted_for_good(svc, rec, org, tree):
    for path in ("a.txt", "Berichte"):
        item = find(svc, rec, path)
        org.trash(rec, item["id"], item["etag"], "marco")
    assert kept_rows(svc) == 5
    org.purge(rec, 1, "marco")
    assert kept_rows(svc) == 4
    org.empty_trash(rec, "marco")
    assert kept_rows(svc) == 0


def test_restore_follows_a_renamed_or_moved_origin_folder(svc, rec, org, tree):
    item = find(svc, rec, "Berichte/q1.txt")
    view = org.trash(rec, item["id"], item["etag"], "marco")
    folder = find(svc, rec, "Berichte")
    org.rename(rec, folder["id"], "Archiv", folder["etag"], "marco")
    org.restore(rec, view["nr"], "marco")
    assert Path(rec.root.path, "Archiv", "q1.txt").read_bytes() == b"q1"
    consistent(svc, rec)


def test_a_taken_name_is_a_conflict_with_a_free_suggestion_and_nothing_is_overwritten(svc, rec, org, tree):
    item = find(svc, rec, "a.txt")
    view = org.trash(rec, item["id"], item["etag"], "marco")
    put(rec, "a.txt", b"newer")
    svc.scan(rec)
    with pytest.raises(Conflict) as err:
        org.restore(rec, view["nr"], "marco")
    assert err.value.suggestion == "a (2).txt"
    assert Path(rec.root.path, "a.txt").read_bytes() == b"newer" and org.trash_list(rec)["total"] == 1
    back = org.restore(rec, view["nr"], "marco", name="a (2).txt")
    assert back["name"] == "a (2).txt" and Path(rec.root.path, "a (2).txt").read_bytes() == b"alpha"
    assert Path(rec.root.path, "a.txt").read_bytes() == b"newer"
    consistent(svc, rec)


def test_a_look_alike_name_is_taken_too(svc, rec, org, tree):
    item = find(svc, rec, "a.txt")
    view = org.trash(rec, item["id"], item["etag"], "marco")
    put(rec, "A.TXT", b"upper")
    svc.scan(rec)
    with pytest.raises(Conflict):
        org.restore(rec, view["nr"], "marco")
    assert Path(rec.root.path, "A.TXT").read_bytes() == b"upper" and org.trash_list(rec)["total"] == 1


def test_a_missing_origin_folder_needs_an_explicit_folder(svc, rec, org, tree):
    item = find(svc, rec, "Berichte/q1.txt")
    first = org.trash(rec, item["id"], item["etag"], "marco")
    folder = find(svc, rec, "Berichte")
    org.trash(rec, folder["id"], folder["etag"], "marco")
    with pytest.raises(filetrash.OriginMissing):
        org.restore(rec, first["nr"], "marco")
    assert org.trash_list(rec)["total"] == 2
    back = org.restore(rec, first["nr"], "marco", parent="")
    assert back["name"] == "q1.txt" and Path(rec.root.path, "q1.txt").read_bytes() == b"q1"
    consistent(svc, rec)


def test_an_explicit_folder_with_a_taken_name_is_a_conflict_with_a_suggestion(svc, rec, org, tree):
    item = find(svc, rec, "Berichte/q1.txt")
    view = org.trash(rec, item["id"], item["etag"], "marco")
    leer = find(svc, rec, "Leer")
    put(rec, "Leer/q1.txt", b"other")
    svc.scan(rec)
    with pytest.raises(Conflict) as err:
        org.restore(rec, view["nr"], "marco", parent=leer["id"])
    assert err.value.suggestion == "q1 (2).txt"
    assert Path(rec.root.path, "Leer", "q1.txt").read_bytes() == b"other"
    with pytest.raises(NotFound):
        org.restore(rec, view["nr"], "marco", parent="f_nonexistent00000")
    assert org.trash_list(rec)["total"] == 1


def test_a_restored_folder_never_puts_its_files_below_the_depth_limit(svc, rec, org, tree):
    deepest = "/".join(["t"] * (files.MAX_DEPTH - 1))              # a folder here fits, a file inside it does not
    put(rec, "Voll/x.txt", b"x")
    os.makedirs(os.path.join(rec.root.path, deepest))
    os.mkdir(os.path.join(rec.root.path, "Blank"))
    svc.scan(rec)
    full, blank = find(svc, rec, "Voll"), find(svc, rec, "Blank")
    first = org.trash(rec, full["id"], full["etag"], "marco")
    second = org.trash(rec, blank["id"], blank["etag"], "marco")
    target = find(svc, rec, deepest)["id"]
    with pytest.raises(LimitError):
        org.restore(rec, first["nr"], "marco", parent=target)
    assert org.trash_list(rec)["total"] == 2
    assert org.restore(rec, second["nr"], "marco", parent=target)["name"] == "Blank"
    back = org.restore(rec, first["nr"], "marco")
    assert back["name"] == "Voll" and find(svc, rec, "Voll/x.txt")["size"] == 1


def test_an_older_entry_whose_index_line_lacks_a_level_is_judged_by_the_folder_itself(svc, rec, org, tree):
    deepest = "/".join(["t"] * (files.MAX_DEPTH - 1))
    put(rec, "Voll/x.txt", b"x")
    os.makedirs(os.path.join(rec.root.path, deepest))
    svc.scan(rec)
    full = find(svc, rec, "Voll")
    number = org.trash(rec, full["id"], full["etag"], "marco")["nr"]
    with open_journal(rec.root) as journal:                        # the index used to count folders only
        data = filetrash._read_index(journal.app_fd)
        assert data["items"][0]["height"] == 1
        data["items"][0]["height"] = 0
        filetrash._write_index(journal.app_fd, data)
    with pytest.raises(LimitError):
        org.restore(rec, number, "marco", parent=find(svc, rec, deepest)["id"])
    assert org.trash_list(rec)["total"] == 1 and len(in_trash(rec)) == 1
    assert org.restore(rec, number, "marco")["name"] == "Voll"
    consistent(svc, rec)


@pytest.mark.parametrize("code, error", [(errno.ENOSPC, QuotaError), (errno.EDQUOT, QuotaError), (errno.EIO, OpError)])
def test_an_index_that_cannot_be_written_is_a_clear_refusal_and_nothing_moves(svc, rec, org, tree, monkeypatch, code,
                                                                              error):
    item = find(svc, rec, "a.txt")

    def full(fd, data):
        raise OSError(code, os.strerror(code))

    with monkeypatch.context() as mp:
        mp.setattr(filetrash.fdtree, "write_all", full)
        with pytest.raises(error):
            org.trash(rec, item["id"], item["etag"], "marco")
    assert Path(rec.root.path, "a.txt").read_bytes() == b"alpha" and index_items(rec) == []


def test_a_restore_counts_even_when_the_index_cannot_be_written(svc, rec, org, tree, monkeypatch):
    item = find(svc, rec, "a.txt")
    view = org.trash(rec, item["id"], item["etag"], "marco")

    def full(app_fd, data):
        raise QuotaError("not enough free space on the disk")

    with monkeypatch.context() as mp:
        mp.setattr(filetrash, "_write_index", full)
        back = org.restore(rec, view["nr"], "marco")
    assert (back["name"], back["id"]) == ("a.txt", item["id"])
    assert Path(rec.root.path, "a.txt").read_bytes() == b"alpha"
    assert org.trash_list(rec)["total"] == 0                       # the leftover index line is dropped
    consistent(svc, rec)


def test_a_permanent_delete_counts_even_when_the_index_cannot_be_written(svc, rec, org, tree, monkeypatch):
    item = find(svc, rec, "a.txt")
    view = org.trash(rec, item["id"], item["etag"], "marco")

    def full(app_fd, data):
        raise QuotaError("not enough free space on the disk")

    with monkeypatch.context() as mp:
        mp.setattr(filetrash, "_write_index", full)
        out = org.purge(rec, view["nr"], "marco")
    assert out["removed"] == 1 and out["journaled"] is True        # the file is gone, so the journal says so
    assert in_trash(rec) == [] and org.trash_list(rec)["total"] == 0


def test_restore_of_an_unknown_number_or_a_bad_name_changes_nothing(svc, rec, org, tree):
    item = find(svc, rec, "a.txt")
    view = org.trash(rec, item["id"], item["etag"], "marco")
    for bad in (999, 0, -1, True, "1", None):
        with pytest.raises(NotFound):
            org.restore(rec, bad, "marco")
    for bad_name in ("../x", ".env", "a/b"):
        with pytest.raises(InvalidName):
            org.restore(rec, view["nr"], "marco", name=bad_name)
    with pytest.raises(InvalidName):
        org.restore(rec, view["nr"], "marco", name=7)
    assert org.trash_list(rec)["total"] == 1 and in_trash(rec) != []


@pytest.mark.parametrize("fallback", [False, True])
def test_a_name_taken_in_the_last_instant_is_never_overwritten_when_restoring(svc, rec, org, tree, monkeypatch,
                                                                              fallback):
    monkeypatch.setattr(files, "_force_fallback", fallback)
    item = find(svc, rec, "a.txt")
    view = org.trash(rec, item["id"], item["etag"], "marco")
    target = os.path.join(rec.root.path, "a.txt")

    def hook(stage, name):
        if stage == "restore" and name == "a.txt":
            Path(target).write_bytes(b"theirs")

    monkeypatch.setattr(files, "_race_hook", hook)
    with pytest.raises(Conflict):
        org.restore(rec, view["nr"], "marco")
    assert Path(target).read_bytes() == b"theirs"
    assert org.trash_list(rec)["total"] == 1 and len(in_trash(rec)) == 1


@pytest.mark.parametrize("fallback", [False, True])
def test_an_entry_swapped_in_the_last_instant_is_not_trashed_and_the_index_stays_clean(svc, rec, org, tree,
                                                                                       monkeypatch, fallback):
    monkeypatch.setattr(files, "_force_fallback", fallback)
    item = find(svc, rec, "a.txt")
    target = os.path.join(rec.root.path, "a.txt")

    def hook(stage, name):
        if stage == "trash" and name == "a.txt":
            Path(target + ".swap").write_bytes(b"other file")
            os.replace(target + ".swap", target)

    monkeypatch.setattr(files, "_race_hook", hook)
    with pytest.raises(StaleError):
        org.trash(rec, item["id"], item["etag"], "marco")
    assert Path(target).read_bytes() == b"other file"
    assert index_items(rec) == [] and in_trash(rec) == []


@pytest.mark.parametrize("fallback", [False, True])
def test_an_entry_swapped_in_the_trash_in_the_last_instant_is_not_restored(svc, rec, org, tree, monkeypatch, fallback):
    item = find(svc, rec, "a.txt")
    view = org.trash(rec, item["id"], item["etag"], "marco")
    stored = os.path.join(trash_root(rec), in_trash(rec)[0])
    monkeypatch.setattr(files, "_force_fallback", fallback)

    def hook(stage, _name):
        if stage == "restore":
            Path(stored + ".swap").write_bytes(b"other file")
            os.replace(stored + ".swap", stored)

    monkeypatch.setattr(files, "_race_hook", hook)
    with pytest.raises(StaleError):
        org.restore(rec, view["nr"], "marco")
    assert Path(stored).read_bytes() == b"other file" and len(in_trash(rec)) == 1
    assert not os.path.exists(os.path.join(rec.root.path, "a.txt"))
    assert [i["n"] for i in index_items(rec)] == [view["nr"]]


def test_a_second_trashing_of_the_same_object_is_refused(svc, rec, org, tree):
    item = find(svc, rec, "a.txt")
    other = find(svc, rec, "Berichte/q1.txt")
    org.trash(rec, item["id"], item["etag"], "marco")
    seen = index_items(rec)[0]
    with open_journal(rec.root) as journal:
        store = filetrash.Store(rec.root, journal)
        with pytest.raises(Conflict):
            store.put(("Berichte", "q1.txt"), (seen["dev"], seen["ino"]), {"id": other["id"], "by": "person"},
                      time.time())
    assert Path(rec.root.path, "Berichte", "q1.txt").read_bytes() == b"q1" and len(index_items(rec)) == 1
    with pytest.raises(NotFound):
        org.trash(rec, item["id"], item["etag"], "marco")        # no longer in the catalog


def test_the_app_folder_and_the_root_cannot_be_trashed(svc, rec, org, tree):
    with open_journal(rec.root) as journal:
        store = filetrash.Store(rec.root, journal)
        info = os.stat(os.path.join(rec.root.path, files.APP_DIR))
        for parts in ((files.APP_DIR,), (files.APP_DIR, "trash"), ()):
            with pytest.raises((InvalidName, NotFound)):
                store.put(parts, (info.st_dev, info.st_ino), {"id": "f_aaaaaaaaaaaaaaaa", "by": "person"},
                          time.time())
    assert os.path.isdir(os.path.join(rec.root.path, files.APP_DIR))


def test_the_trigger_is_recorded_and_checked(svc, rec, org, tree):
    item = find(svc, rec, "a.txt")
    other = find(svc, rec, "Berichte/q1.txt")
    with pytest.raises(InvalidName):
        org.trash(rec, item["id"], item["etag"], "marco", by="root")
    view = org.trash(rec, item["id"], item["etag"], "marco", by="assistant")
    assert view["by"] == "assistant" and org.trash_list(rec)["entries"][0]["by"] == "assistant"
    org.trash(rec, other["id"], other["etag"], "marco")
    assert [e["by"] for e in org.trash_list(rec)["entries"]] == ["person", "assistant"]    # newest first
    line = next(e for e in org.journal(rec) if e["op"] == "trash" and e["name"] == "a.txt")
    assert line["id"] == item["id"]


def test_a_stale_etag_is_refused_before_anything_moves(svc, rec, org, tree):
    item = find(svc, rec, "a.txt")
    Path(rec.root.path, "a.txt").write_bytes(b"alpha, changed")
    with pytest.raises(files.Precondition):
        org.trash(rec, item["id"], item["etag"], "marco")
    assert Path(rec.root.path, "a.txt").read_bytes() == b"alpha, changed" and in_trash(rec) == []


# --- the trash counts toward the quota -------------------------------------------------------------------


def test_the_trash_counts_toward_the_quota_until_it_is_emptied(svc, rec, org, tree, monkeypatch):
    put(rec, "big.bin", b"x" * 60)
    put(rec, "big2.bin", b"y" * 60)
    svc.scan(rec)
    monkeypatch.setattr(files, "ROOT_QUOTA_BYTES", 150)
    big, big2 = find(svc, rec, "big.bin"), find(svc, rec, "big2.bin")
    view = org.trash(rec, big["id"], big["etag"], "marco")
    assert org.trash_list(rec)["bytes"] == 60
    with pytest.raises(QuotaError):
        org.copy(rec, big2["id"], "", "kopie.bin", big2["etag"], "marco")
    with pytest.raises(QuotaError):
        org.upload_check(rec, "", "neu.bin", 60)
    assert not os.path.exists(os.path.join(rec.root.path, "kopie.bin"))
    org.purge(rec, view["nr"], "marco")
    assert org.trash_list(rec)["bytes"] == 0
    assert org.copy(rec, big2["id"], "", "kopie.bin", big2["etag"], "marco")["name"] == "kopie.bin"
    assert org.upload_check(rec, "", "neu.bin", 10) == "neu.bin"


# --- permanent delete ---------------------------------------------------------------------------------------


def test_permanent_delete_of_one_entry_removes_exactly_that_object(svc, rec, org, tree):
    a, q1 = find(svc, rec, "a.txt"), find(svc, rec, "Berichte/q1.txt")
    first = org.trash(rec, a["id"], a["etag"], "marco")
    second = org.trash(rec, q1["id"], q1["etag"], "marco")
    out = org.purge(rec, first["nr"], "marco")
    assert out["removed"] == 1 and out["journaled"]
    assert [e["nr"] for e in org.trash_list(rec)["entries"]] == [second["nr"]]
    assert len(in_trash(rec)) == 1 and in_trash(rec)[0].endswith(q1["id"])
    with pytest.raises(NotFound):
        org.purge(rec, first["nr"], "marco")
    for bad in (None, "1", True, 0):
        with pytest.raises(NotFound):
            org.purge(rec, bad, "marco")
    assert Path(rec.root.path, "Berichte", "Alt", "old.txt").read_bytes() == b"old"
    line = org.journal(rec)[0]
    assert line["op"] == "purge" and line["name"] == "" and line["undoable"] is False


def test_permanent_delete_of_a_folder_removes_its_subtree_and_the_empty_day_folder(svc, rec, org, tree):
    folder = find(svc, rec, "Berichte")
    view = org.trash(rec, folder["id"], folder["etag"], "marco")
    assert org.purge(rec, view["nr"], "marco")["removed"] == 1     # one entry; the folder tree below it goes with it
    assert in_trash(rec) == [] and trash_days(rec) == [] and org.trash_list(rec)["total"] == 0
    assert disk_tree(rec) == ["Leer", "a.txt"]
    consistent(svc, rec)


def test_emptying_the_trash_removes_everything_in_it_and_nothing_else(svc, rec, org, tree):
    for path in ("a.txt", "Berichte/Alt", "Leer"):
        entry = find(svc, rec, path)
        org.trash(rec, entry["id"], entry["etag"], "marco")
    keep = Path(rec.root.path, files.APP_DIR, "keep.txt")
    keep.write_bytes(b"app file")
    out = org.empty_trash(rec, "marco")
    assert out["removed"] == 3 and out["failed"] == 0 and in_trash(rec) == []
    assert keep.read_bytes() == b"app file" and disk_tree(rec) == ["Berichte", "Berichte/q1.txt"]
    assert org.empty_trash(rec, "marco")["removed"] == 0
    assert org.journal(rec)[0]["op"] == "purge"
    consistent(svc, rec)


def test_a_symlink_inside_a_trashed_folder_is_removed_as_a_name_and_never_followed(svc, rec, org, tmp_path):
    outside = tmp_path / "outside"
    (outside / "sub").mkdir(parents=True)
    (outside / "sub" / "precious.txt").write_bytes(b"keep me")
    (outside / "file.txt").write_bytes(b"keep me too")
    put(rec, "Pack/inner.txt", b"inner")
    os.symlink(outside / "sub", os.path.join(rec.root.path, "Pack", "dirlink"))
    os.symlink(outside / "file.txt", os.path.join(rec.root.path, "Pack", "filelink"))
    svc.scan(rec)
    before = sha_tree(outside)
    pack = find(svc, rec, "Pack")
    view = org.trash(rec, pack["id"], pack["etag"], "marco")
    assert os.path.islink(os.path.join(trash_root(rec), trash_days(rec)[0], pack["id"], "dirlink"))
    assert org.purge(rec, view["nr"], "marco")["removed"] == 1
    assert in_trash(rec) == [] and sha_tree(outside) == before


def test_a_symlink_as_the_trash_object_itself_is_removed_as_a_name_only(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_bytes(b"x")
    day = tmp_path / "day"
    day.mkdir()
    os.symlink(outside, day / "f_link")
    before = sha_tree(outside)
    dir_fd = os.open(day, fdtree.DIR_FLAGS)
    try:
        assert filetrash.delete_object(dir_fd, "f_link", os.fstat(dir_fd).st_dev, None) == 1
    finally:
        os.close(dir_fd)
    assert not os.path.lexists(day / "f_link") and sha_tree(outside) == before


def test_delete_object_refuses_odd_names_and_a_changed_object(tmp_path):
    day = tmp_path / "day"
    (day / "f_one").mkdir(parents=True)
    (day / "f_one" / "x.txt").write_bytes(b"x")
    (day / "f_two").write_bytes(b"two")
    dir_fd = os.open(day, fdtree.DIR_FLAGS)
    dev = os.fstat(dir_fd).st_dev
    try:
        for bad in ("", ".", "..", "a/b", "../day", "f_one/x.txt", "x" * 41, "a b", "f_\n", "ä"):
            with pytest.raises(InvalidName):
                filetrash.delete_object(dir_fd, bad, dev, None)
        info = os.stat(day / "f_two")
        with pytest.raises(StaleError):
            filetrash.delete_object(dir_fd, "f_two", dev, (info.st_dev, info.st_ino + 12345))
        with pytest.raises(StaleError):
            filetrash.delete_object(dir_fd, "f_one", dev, (dev, 1))
        assert filetrash.delete_object(dir_fd, "f_missing", dev, None) == 0
    finally:
        os.close(dir_fd)
    assert (day / "f_one" / "x.txt").exists() and (day / "f_two").read_bytes() == b"two"


def test_another_file_system_inside_the_folder_stops_the_deletion(svc, rec, org, tree, monkeypatch):
    put(rec, "Mix/foreign/x.txt", b"mount point stand-in")
    put(rec, "Mix/plain.txt", b"plain")
    svc.scan(rec)
    mix = find(svc, rec, "Mix")
    view = org.trash(rec, mix["id"], mix["etag"], "marco")
    real = filetrash._lstat

    def other_device(dir_fd, name):
        info = real(dir_fd, name)
        if info is not None and name == "foreign":
            fields = list(info)
            fields[2] = info.st_dev + 1
            return os.stat_result(fields)
        return info

    monkeypatch.setattr(filetrash, "_lstat", other_device)
    with pytest.raises(OpError):
        org.purge(rec, view["nr"], "marco")
    stored = Path(trash_root(rec), trash_days(rec)[0], mix["id"])
    assert (stored / "foreign" / "x.txt").read_bytes() == b"mount point stand-in"
    assert org.trash_list(rec)["total"] == 1                       # still listed: it was not removed


def test_a_folder_with_another_file_system_inside_cannot_go_into_the_trash(svc, rec, org, tree, monkeypatch):
    put(rec, "Mix/foreign/x.txt", b"x")
    svc.scan(rec)
    real = filetrash._lstat

    def other_device(dir_fd, name):
        info = real(dir_fd, name)
        if info is not None and name == "foreign":
            fields = list(info)
            fields[2] = info.st_dev + 1
            return os.stat_result(fields)
        return info

    monkeypatch.setattr(filetrash, "_lstat", other_device)
    mix = find(svc, rec, "Mix")
    with pytest.raises(LimitError):
        org.trash(rec, mix["id"], mix["etag"], "marco")
    assert Path(rec.root.path, "Mix", "foreign", "x.txt").exists() and in_trash(rec) == []


def test_tree_limits_apply_to_trashing_and_deleting(svc, rec, org, tree, monkeypatch):
    for i in range(10):
        put(rec, f"Viele/f{i}.txt", b"x")
    put(rec, "Tief/a/b/c/d/e.txt", b"x")
    svc.scan(rec)
    viele, tief = find(svc, rec, "Viele"), find(svc, rec, "Tief")
    monkeypatch.setattr(filetrash, "MAX_TREE_ENTRIES", 5)
    with pytest.raises(LimitError):
        org.trash(rec, viele["id"], viele["etag"], "marco")
    monkeypatch.setattr(filetrash, "MAX_TREE_ENTRIES", 20_000)
    monkeypatch.setattr(filetrash, "MAX_TREE_DEPTH", 2)
    with pytest.raises(LimitError):
        org.trash(rec, tief["id"], tief["etag"], "marco")
    assert in_trash(rec) == [] and Path(rec.root.path, "Tief", "a", "b", "c", "d", "e.txt").exists()
    monkeypatch.setattr(filetrash, "MAX_TREE_DEPTH", 40)
    view = org.trash(rec, viele["id"], viele["etag"], "marco")
    monkeypatch.setattr(filetrash, "MAX_TREE_ENTRIES", 5)
    with pytest.raises(OpError):
        org.purge(rec, view["nr"], "marco")
    assert org.trash_list(rec)["total"] == 1


def test_more_than_twenty_files_need_the_send_code_and_are_refused_untouched(svc, rec, org, tree):
    for i in range(21):
        put(rec, f"Viele/f{i}.txt", b"x")
    for i in range(20):
        put(rec, f"Zwanzig/f{i}.txt", b"y")
    svc.scan(rec)
    viele, zwanzig = find(svc, rec, "Viele"), find(svc, rec, "Zwanzig")
    v = org.trash(rec, viele["id"], viele["etag"], "marco")
    z = org.trash(rec, zwanzig["id"], zwanzig["etag"], "marco")
    before = sha_tree(trash_root(rec))
    with pytest.raises(filetrash.TooMany) as err:
        org.purge(rec, v["nr"], "marco")
    assert err.value.count == 21 and sha_tree(trash_root(rec)) == before
    with pytest.raises(filetrash.TooMany) as err:
        org.empty_trash(rec, "marco")
    assert err.value.count == 41 and sha_tree(trash_root(rec)) == before
    assert org.purge(rec, z["nr"], "marco")["removed"] == 1        # exactly 20 files: allowed
    assert [e["nr"] for e in org.trash_list(rec)["entries"]] == [v["nr"]]


def test_a_big_entry_goes_only_when_the_exact_count_is_named(svc, rec, org, tree):
    """F-04: more than twenty files can be deleted by hand once the person names the number that would go."""
    for i in range(21):
        put(rec, f"Viele/f{i}.txt", b"x")
    svc.scan(rec)
    viele = find(svc, rec, "Viele")
    v = org.trash(rec, viele["id"], viele["etag"], "marco")
    before = sha_tree(trash_root(rec))
    for wrong in (20, 22, 0, -21, True, "21", 21.0, None, [21]):
        with pytest.raises(filetrash.TooMany) as err:
            org.purge(rec, v["nr"], "marco", confirmed_files=wrong)
        assert err.value.count == 21, wrong
    assert sha_tree(trash_root(rec)) == before
    assert org.purge(rec, v["nr"], "marco", confirmed_files=21)["removed"] == 1
    assert org.trash_list(rec)["total"] == 0


def test_the_whole_trash_goes_over_the_limit_only_with_the_exact_total(svc, rec, org, tree):
    for i in range(12):
        put(rec, f"Eins/f{i}.txt", b"x")
    for i in range(13):
        put(rec, f"Zwei/f{i}.txt", b"y")
    svc.scan(rec)
    for name in ("Eins", "Zwei"):
        item = find(svc, rec, name)
        org.trash(rec, item["id"], item["etag"], "marco")
    before = sha_tree(trash_root(rec))
    for wrong in (None, 20, 24, 26, True, "25"):
        with pytest.raises(filetrash.TooMany) as err:
            org.empty_trash(rec, "marco", confirmed_files=wrong)
        assert err.value.count == 25, wrong
    assert sha_tree(trash_root(rec)) == before
    assert org.empty_trash(rec, "marco", confirmed_files=25)["removed"] == 2
    assert org.trash_list(rec)["total"] == 0


def test_a_confirmed_count_changes_nothing_below_the_limit(svc, rec, org, tree):
    """The count is only a key for the big case: a small entry goes the same way with or without it."""
    item = find(svc, rec, "a.txt")
    view = org.trash(rec, item["id"], item["etag"], "marco")
    assert org.purge(rec, view["nr"], "marco", confirmed_files=999)["removed"] == 1


def test_a_day_folder_that_is_a_symlink_is_never_followed(svc, rec, org, tree, tmp_path):
    item = find(svc, rec, "a.txt")
    view = org.trash(rec, item["id"], item["etag"], "marco")
    day = trash_days(rec)[0]
    outside = tmp_path / "outside"
    os.rename(os.path.join(trash_root(rec), day), outside)
    os.symlink(outside, os.path.join(trash_root(rec), day))
    before = sha_tree(outside)
    with pytest.raises(OpError):
        org.purge(rec, view["nr"], "marco")
    with pytest.raises(FilesError):
        org.restore(rec, view["nr"], "marco")
    assert sha_tree(outside) == before and (outside / item["id"]).read_bytes() == b"alpha"
    assert not os.path.exists(os.path.join(rec.root.path, "a.txt"))


def test_a_symlinked_or_damaged_index_is_not_used(svc, rec, org, tree, tmp_path):
    item = find(svc, rec, "a.txt")
    org.trash(rec, item["id"], item["etag"], "marco")
    index = Path(rec.root.path, files.APP_DIR, filetrash.INDEX_FILE)
    decoy = tmp_path / "decoy.json"
    decoy.write_text(index.read_text())
    index.unlink()
    os.symlink(decoy, index)
    before = decoy.read_text()
    with pytest.raises(RootError):
        org.trash_list(rec)
    with pytest.raises(RootError):
        org.empty_trash(rec, "marco")
    assert decoy.read_text() == before
    index.unlink()
    index.write_text('{"next": 2, "items": [{"n": 1, "id": "../../x"}]}')
    with pytest.raises(RootError):
        org.trash_list(rec)
    index.write_text("not json")
    with pytest.raises(RootError):
        org.trash_list(rec)


# --- automatic clean-up ---------------------------------------------------------------------------------------


def trashed(svc, rec, org, path):
    entry = find(svc, rec, path)
    return org.trash(rec, entry["id"], entry["etag"], "marco")


def test_the_retention_and_the_batch_size_are_fixed_in_code():
    assert filetrash.TRASH_DAYS == 30 and filetrash.PURGE_BATCH == 500 and filetrash.MAX_PERMANENT_FILES == 20


def test_purge_expired_removes_only_entries_older_than_thirty_days(svc, rec, org, tree, state):
    old = trashed(svc, rec, org, "a.txt")
    young = trashed(svc, rec, org, "Berichte/q1.txt")
    edge = trashed(svc, rec, org, "Berichte/Alt/old.txt")
    age(rec, old["nr"], 30 * DAY + 60)
    age(rec, young["nr"], 29 * DAY)
    age(rec, edge["nr"], 30 * DAY - 120)
    assert filetrash.purge_expired(rec.root, rec.root_id, state, only=EVERY) == 1
    assert [e["nr"] for e in sorted(org.trash_list(rec)["entries"], key=lambda e: e["nr"])] == [young["nr"], edge["nr"]]
    assert len(in_trash(rec)) == 2 and not any(p.endswith(old["id"]) for p in in_trash(rec))
    assert filetrash.purge_expired(rec.root, rec.root_id, state, only=EVERY) == 0
    age(rec, edge["nr"], 600)
    assert filetrash.purge_expired(rec.root, rec.root_id, state, only=EVERY) == 1
    last = read_audit(state, 5)[-1]
    assert (last["area"], last["op"], last["actor"], last["person"]) == ("files", "purge_expired", "system", "system")
    assert last["target"] == f"root:{rec.root_id}" and last["count"] == 1
    raw = (state / AUDIT_FILE).read_text()
    assert "a.txt" not in raw and "q1" not in raw and "old.txt" not in raw and ".txt" not in raw
    assert sum(1 for r in read_audit(state, 20) if r.get("op") == "purge_expired") == 2


def test_purge_expired_drops_the_catalog_rows_of_what_it_deleted_and_no_others(svc, rec, org, tree, state):
    old = trashed(svc, rec, org, "a.txt")
    trashed(svc, rec, org, "Berichte")
    before = kept_rows(svc)
    assert before == 5
    age(rec, old["nr"], 40 * DAY)
    assert filetrash.purge_expired(rec.root, rec.root_id, state, only=[]) == 0 and kept_rows(svc) == before
    assert filetrash.purge_expired(rec.root, rec.root_id, state, only=EVERY) == 1
    with svc.catalog._db() as conn:
        assert {r["nr"] for r in conn.execute("SELECT nr FROM trashed")} == {2}
    assert kept_rows(svc) == before - 1
    org.restore(rec, 2, "marco")                               # the entry that stayed still has its rows
    assert find(svc, rec, "Berichte/q1.txt")["name"] == "q1.txt"
    consistent(svc, rec)


def test_purge_expired_keeps_the_rows_when_nothing_went_or_the_catalog_is_another_roots(svc, rec, org, tree, state,
                                                                                        monkeypatch):
    first, second = trashed(svc, rec, org, "a.txt"), trashed(svc, rec, org, "Berichte/q1.txt")
    age(rec, first["nr"], 40 * DAY)

    def refused(*args):
        raise StaleError("the entry changed")

    with monkeypatch.context() as mp:
        mp.setattr(filetrash, "delete_object", refused)
        assert filetrash.purge_expired(rec.root, rec.root_id, state, only=EVERY) == 0
    assert kept_rows(svc) == 2 and len(in_trash(rec)) == 2     # the file is still there, so are its rows
    assert filetrash.purge_expired(rec.root, "r_another0", state, only=EVERY) == 1
    assert kept_rows(svc) == 2
    age(rec, second["nr"], 40 * DAY)

    def broken(*args):
        raise RootError("the catalog is not available")

    with monkeypatch.context() as mp:
        mp.setattr(filetrash.Catalog, "prune_trashed", broken)
        assert filetrash.purge_expired(rec.root, rec.root_id, state, only=EVERY) == 1  # deleted all the same
    assert kept_rows(svc) == 2 and org.trash_list(rec)["total"] == 0 and kept_rows(svc) == 0


def test_purge_expired_touches_nothing_outside_the_trash_and_nothing_unlisted(svc, rec, org, tree, state):
    old = trashed(svc, rec, org, "a.txt")
    age(rec, old["nr"], 40 * DAY)
    day = trash_days(rec)[0]
    stray = Path(trash_root(rec), day, "f_unlisted0000000")
    stray.write_bytes(b"not in the index")
    app_file = Path(rec.root.path, files.APP_DIR, "keep.txt")
    app_file.write_bytes(b"app")
    same_name = Path(rec.root.path, old["id"])
    same_name.write_bytes(b"a visible file that happens to carry the trash name")
    before_root = sha_tree(rec.root.path)
    before_state = sha_tree(state)
    assert filetrash.purge_expired(rec.root, rec.root_id, state, only=EVERY) == 1
    after_root = sha_tree(rec.root.path)
    gone = sorted({x[0] for x in before_root} - {x[0] for x in after_root})
    assert gone == [os.path.join(files.APP_DIR, "trash", day, old["id"])]
    changed = sorted(x[0] for x in after_root if x[0] in {y[0] for y in before_root} and x not in before_root)
    assert changed == [os.path.join(files.APP_DIR, "journal.jsonl"), os.path.join(files.APP_DIR, "trash.json")]
    assert stray.read_bytes() == b"not in the index" and app_file.read_bytes() == b"app"
    assert same_name.exists() and Path(rec.root.path, "Berichte", "q1.txt").exists()
    assert all(x[0].startswith(("audit", "files.sqlite")) for x in sha_tree(state) if x not in before_state)


def test_purge_expired_takes_at_most_a_batch_oldest_first(svc, rec, org, state, monkeypatch):
    for i in range(5):
        put(rec, f"n{i}.txt", b"x")
    svc.scan(rec)
    numbers = [trashed(svc, rec, org, f"n{i}.txt")["nr"] for i in range(5)]
    for position, number in enumerate(numbers):
        age(rec, number, (60 + position) * DAY)               # n4 is the oldest
    monkeypatch.setattr(filetrash, "PURGE_BATCH", 3)
    assert filetrash.purge_expired(rec.root, rec.root_id, state, only=EVERY) == 3
    assert sorted(e["nr"] for e in org.trash_list(rec)["entries"]) == numbers[:2]
    assert filetrash.purge_expired(rec.root, rec.root_id, state, only=EVERY) == 2
    assert org.trash_list(rec)["total"] == 0 and trash_days(rec) == []
    assert [r["count"] for r in read_audit(state, 10) if r.get("op") == "purge_expired"] == [3, 2]


def test_purge_expired_does_nothing_when_the_root_check_fails(svc, rec, org, tree, state):
    old = trashed(svc, rec, org, "a.txt")
    age(rec, old["nr"], 90 * DAY)
    root = rec.root.path
    os.rename(root, root + ".moved")
    os.mkdir(root)                                              # same path, other inode
    try:
        assert filetrash.purge_expired(rec.root, rec.root_id, state, only=EVERY) == 0
    finally:
        os.rmdir(root)
        os.rename(root + ".moved", root)
    assert len(in_trash(rec)) == 1 and read_audit(state, 5) == []


def test_purge_expired_ignores_an_index_it_cannot_trust(svc, rec, org, tree, state):
    old = trashed(svc, rec, org, "a.txt")
    index = Path(rec.root.path, files.APP_DIR, filetrash.INDEX_FILE)
    data = json.loads(index.read_text())
    data["items"][0]["id"] = "../../Berichte"
    data["items"][0]["ts"] = 1
    index.write_text(json.dumps(data))
    assert filetrash.purge_expired(rec.root, rec.root_id, state, only=EVERY) == 0
    assert Path(rec.root.path, "Berichte", "q1.txt").read_bytes() == b"q1" and old["nr"] == 1


def test_purge_expired_cannot_be_called_without_naming_the_entries(rec, state):
    with pytest.raises(TypeError):
        filetrash.purge_expired(rec.root, rec.root_id, state)  # type: ignore[call-arg]


def test_purge_expired_is_called_only_by_the_trash_clock():
    package = Path(personal_agent.__file__).parent
    users = [str(p.relative_to(package)) for p in package.rglob("*.py")
             if "purge_expired" in p.read_text() and p.name != "filetrash.py"]
    assert users == ["filepurge.py"]


# --- undo of copy, new folder and upload goes through the trash -----------------------------------------------


def test_undoing_a_copy_moves_it_into_the_trash_only_while_it_is_unchanged(svc, rec, org, tree):
    a = find(svc, rec, "a.txt")
    leer = find(svc, rec, "Leer")
    org.copy(rec, a["id"], leer["id"], "kopie.txt", a["etag"], "marco")
    seq = org.journal(rec)[0]["seq"]
    Path(rec.root.path, "Leer", "kopie.txt").write_bytes(b"alpha, edited")
    with pytest.raises(NotUndoable):
        org.undo(rec, seq, "marco")
    assert Path(rec.root.path, "Leer", "kopie.txt").read_bytes() == b"alpha, edited" and in_trash(rec) == []
    Path(rec.root.path, "Leer", "kopie.txt").write_bytes(b"alpha")      # same size, but a newer mtime
    os.utime(os.path.join(rec.root.path, "Leer", "kopie.txt"), ns=(1, 1))
    with pytest.raises(NotUndoable):
        org.undo(rec, seq, "marco")
    assert in_trash(rec) == []


def test_undoing_a_fresh_copy_puts_it_into_the_trash_and_the_original_stays(svc, rec, org, tree):
    a = find(svc, rec, "a.txt")
    org.copy(rec, a["id"], "", "kopie.txt", a["etag"], "marco")
    seq = org.journal(rec)[0]["seq"]
    out = org.undo(rec, seq, "marco")
    assert out["name"] == "kopie.txt" and out["undone_seq"] == seq
    assert not os.path.exists(os.path.join(rec.root.path, "kopie.txt"))
    assert Path(rec.root.path, "a.txt").read_bytes() == b"alpha" and len(in_trash(rec)) == 1
    assert [e["name"] for e in org.trash_list(rec)["entries"]] == ["kopie.txt"]
    with pytest.raises(NotUndoable):
        org.undo(rec, seq, "marco")
    consistent(svc, rec)


def test_undoing_a_new_folder_only_works_while_it_is_empty(svc, rec, org, tree):
    org.mkdir(rec, "", "Neu", "marco")
    seq = org.journal(rec)[0]["seq"]
    neu = find(svc, rec, "Neu")
    put(rec, "Neu/inhalt.txt", b"mine")
    svc.scan(rec)
    with pytest.raises(NotUndoable):
        org.undo(rec, seq, "marco")
    assert Path(rec.root.path, "Neu", "inhalt.txt").read_bytes() == b"mine" and in_trash(rec) == []
    entry = find(svc, rec, "Neu/inhalt.txt")
    org.trash(rec, entry["id"], entry["etag"], "marco")
    out = org.undo(rec, seq, "marco")
    assert out["name"] == "Neu" and not os.path.exists(os.path.join(rec.root.path, "Neu"))
    assert neu["id"] == out["origin"] and len(in_trash(rec)) == 2
    consistent(svc, rec)


def test_undoing_a_moved_or_replaced_created_entry_is_refused(svc, rec, org, tree):
    a = find(svc, rec, "a.txt")
    org.copy(rec, a["id"], "", "kopie.txt", a["etag"], "marco")
    seq = org.journal(rec)[0]["seq"]
    kopie = find(svc, rec, "kopie.txt")
    org.rename(rec, kopie["id"], "umbenannt.txt", kopie["etag"], "marco")
    with pytest.raises(NotUndoable):
        org.undo(rec, seq, "marco")
    assert Path(rec.root.path, "umbenannt.txt").read_bytes() == b"alpha" and in_trash(rec) == []


def test_rename_move_and_label_are_undone_as_before(svc, rec, org, tree):
    a = find(svc, rec, "a.txt")
    out = org.rename(rec, a["id"], "b.txt", a["etag"], "marco")
    seq = org.journal(rec)[0]["seq"]
    assert org.undo(rec, seq, "marco")["name"] == "a.txt" and in_trash(rec) == []
    assert out["id"] == a["id"] and os.path.exists(os.path.join(rec.root.path, "a.txt"))


# --- the delete sites are pinned -------------------------------------------------------------------------------


def _source(module):
    return inspect.getsource(module)


def _calls(module):
    """(dotted name, node) of every call in a module's source."""
    return [(ast.unparse(n.func), n) for n in ast.walk(ast.parse(_source(module))) if isinstance(n, ast.Call)]


def test_filetrash_is_the_only_module_that_deletes():
    names_ = [name for name, _ in _calls(filetrash)]
    assert names_.count("os.unlink") == 1 and names_.count("os.rmdir") == 1
    for name in names_:
        assert not name.startswith(("shutil.", "pathlib.", "subprocess.", "glob.")), name
        assert name not in ("os.remove", "os.removedirs", "os.system", "os.popen", "os.truncate", "os.walk",
                            "os.scandir", "os.chdir", "open", "os.replace", "os.lstat", "os.symlink", "os.link",
                            "os.chmod", "os.chown", "os.utime", "os.fchmod"), name
        assert "rmtree" not in name and not name.endswith((".unlink", ".rmdir")) or name in ("os.unlink", "os.rmdir"), name
    package = Path(personal_agent.__file__).parent
    callers = [str(p.relative_to(package)) for p in package.rglob("*.py")
               if p.name != "filetrash.py" and ("delete_object" in p.read_text() or "_rmdir_checked" in p.read_text()
                                                or "_unlink_checked" in p.read_text())]
    assert callers == []
    removers = sorted(str(p.relative_to(package)) for p in package.rglob("*.py")
                      if p.name != "filetrash.py" and "filetrash.Store" in p.read_text())
    assert removers == ["fileorganize.py"]


def test_filetrash_imports_no_web_network_process_or_copy_code():
    imported = set()
    for node in ast.walk(ast.parse(_source(filetrash))):
        if isinstance(node, ast.Import):
            imported.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(("." * node.level) + (node.module or ""))
    flat = " ".join(sorted(imported))
    assert not imported & {"socket", "http", "urllib", "ssl", "subprocess", "requests", "sqlite3", "shutil",
                           "pathlib", "glob", "ctypes", "threading"}, imported
    assert ".web" not in flat and ".bridge" not in flat and ".approval" not in flat


def test_each_delete_site_sits_in_a_checked_helper_with_a_descriptor_and_a_bare_name():
    tree_ = ast.parse(_source(filetrash))
    sites = {}
    for fn in [n for n in ast.walk(tree_) if isinstance(n, ast.FunctionDef)]:
        for call_ in [n for n in ast.walk(fn) if isinstance(n, ast.Call)]:
            target = ast.unparse(call_.func)
            if target in ("os.unlink", "os.rmdir"):
                sites[target] = (fn, call_)
                assert {k.arg for k in call_.keywords} == {"dir_fd"}, target       # relative to a descriptor, always
                assert len(call_.args) == 1 and isinstance(call_.args[0], ast.Name) and call_.args[0].id == "name"
    assert set(sites) == {"os.unlink", "os.rmdir"}
    for target, (fn, call_) in sites.items():
        assert [a.arg for a in fn.args.args] == ["dir_fd", "name", "seen"]
        before = [n for n in ast.walk(fn) if isinstance(n, ast.Call) and ast.unparse(n.func) == "_lstat"
                  and n.lineno < call_.lineno]
        assert len(before) == 1                                            # the entry is looked at right before
        body = ast.unparse(fn)
        assert "st_ino" in body and "st_dev" in body and "S_ISDIR" in body and "StaleError" in body
    assert sites["os.unlink"][0].name == "_unlink_checked" and sites["os.rmdir"][0].name == "_rmdir_checked"


def test_no_function_that_deletes_or_measures_takes_a_path_from_outside():
    tree_ = ast.parse(_source(filetrash))
    wanted = {"delete_object": ["parent_fd", "name", "dev", "expect"], "_unlink_checked": ["dir_fd", "name", "seen"],
              "_rmdir_checked": ["dir_fd", "name", "seen"], "measure": ["parent_fd", "name", "seen", "dev"]}
    found = {n.name: [a.arg for a in n.args.args] for n in ast.walk(tree_) if isinstance(n, ast.FunctionDef)}
    for name, params in wanted.items():
        assert found[name] == params, name
    for name, params in found.items():
        if name in ("purge_expired",):
            continue
        assert not {"path", "rel", "relpath", "directory", "folder", "filename"} & set(params), name


def test_the_trash_module_works_only_relative_to_descriptors():
    for name, call_ in _calls(filetrash):
        assert not name.startswith("os.path."), name
        if name in ("os.stat", "os.mkdir", "os.open", "os.unlink", "os.rmdir"):
            assert any(k.arg == "dir_fd" for k in call_.keywords), ast.unparse(call_)
        if name == "os.rename":
            assert {k.arg for k in call_.keywords} == {"src_dir_fd", "dst_dir_fd"}
        if name == "os.listdir":
            assert [ast.unparse(a) for a in call_.args] == ["fd"]


def test_other_modules_keep_their_delete_counts():
    assert _source(files).count("os.unlink(") == 2 and "rmdir(" not in _source(files)
    for module in (fileorganize,):
        text = _source(module)
        assert "unlink(" not in text and "os.remove(" not in text and "rmtree" not in text and "rmdir(" not in text


# --- the routes --------------------------------------------------------------------------------------------------


def trash_url(base, suffix=""):
    return base + "/api/files/trash" + suffix


def web_trash(base, session, entry):
    return call(base + f"/api/files/{entry['id']}/trash", "POST", {}, {**session, **tag(entry)})


def test_trash_restore_and_permanent_delete_over_the_web(app):
    server, base, config, home, session = app
    folder = web_files(base, session, home)
    (folder / "geheim-vertrag.txt").write_text("secret contract")
    entry = listing(base, session)["geheim-vertrag.txt"]
    code, _, body = web_trash(base, session, entry)
    assert code == 200 and body["entry"]["nr"] == 1 and body["entry"]["name"] == "geheim-vertrag.txt"
    assert body["entry"]["by"] == "person" and body["entry"]["days_left"] == 30
    assert not (folder / "geheim-vertrag.txt").exists() and "geheim-vertrag.txt" not in listing(base, session)
    code, _, shown = call(trash_url(base), headers=session)
    assert code == 200 and shown["total"] == 1 and shown["bytes"] == 15 and shown["keep_days"] == 30
    assert sorted(shown["entries"][0]) == ["by", "days_left", "deleted", "files", "id", "kind", "name", "nr", "size"]
    assert str(home) not in json.dumps(shown)
    code, _, back = call(trash_url(base, "/1/restore"), "POST", {}, session)
    assert code == 200 and back["entry"]["name"] == "geheim-vertrag.txt" and back["entry"]["nr"] == 1
    assert (folder / "geheim-vertrag.txt").read_text() == "secret contract"
    code, _, again = web_trash(base, session, listing(base, session)["geheim-vertrag.txt"])
    assert code == 200 and again["entry"]["nr"] == 2
    assert call(trash_url(base, "/1/restore"), "POST", {}, session)[0] == 404
    code, _, gone = call(trash_url(base, "/2"), "DELETE", None, session)
    assert code == 200 and gone["entry"]["removed"] == 1 and gone["entry"]["files"] == 1
    assert call(trash_url(base), headers=session)[2]["entries"] == []
    assert call(trash_url(base, "/2"), "DELETE", None, session)[0] == 404
    ops = [(r["op"], r.get("target"), r.get("count")) for r in read_audit(config.state_dir, 30)
           if r.get("area") == "files"]
    assert ops[0][0] == "trash" and ops[1][0] == "restore" and ops[2][0] == "trash"
    assert ops[3] == ("purge", "trash:2", 1)
    raw = (config.state_dir / AUDIT_FILE).read_text()
    assert "geheim" not in raw and "vertrag" not in raw and ".txt" not in raw and str(home) not in raw


def test_empty_the_trash_over_the_web_audits_only_count_and_root(app):
    server, base, config, home, session = app
    folder = web_files(base, session, home)
    for n in ("eins-privat.txt", "zwei-privat.txt"):
        (folder / n).write_text("x")
    shown = listing(base, session)
    for n in ("eins-privat.txt", "zwei-privat.txt"):
        assert web_trash(base, session, shown[n])[0] == 200
    code, _, out = call(trash_url(base), "DELETE", None, session)
    assert code == 200 and out["entry"]["removed"] == 2 and out["entry"]["failed"] == 0
    assert call(trash_url(base), headers=session)[2]["entries"] == []
    last = [r for r in read_audit(config.state_dir, 30) if r.get("op") == "empty"][-1]
    assert last["count"] == 2 and last["target"].startswith("root:") and last["actor"] == "person"
    raw = (config.state_dir / AUDIT_FILE).read_text()
    assert "privat" not in raw and ".txt" not in raw
    assert os.listdir(folder / ".nightporch" / "trash") == []


def test_trash_routes_check_the_preconditions_like_the_other_writes(app):
    server, base, config, home, session = app
    folder = web_files(base, session, home)
    (folder / "a.txt").write_text("alpha")
    entry = listing(base, session)["a.txt"]
    url = base + f"/api/files/{entry['id']}/trash"
    assert call(url, "POST", {}, session)[0] == 428
    assert call(url, "POST", {}, {**session, "If-Match": "*"})[0] == 400
    (folder / "a.txt").write_text("alpha, changed")
    code, headers, body = call(url, "POST", {}, {**session, **tag(entry)})
    assert code == 412 and body["etag"] and headers["ETag"] == f'"{body["etag"]}"'
    assert (folder / "a.txt").exists()
    assert call(base + "/api/files/f_nonexistent00000/trash", "POST", {}, {**session, **tag(entry)})[0] == 404
    assert call(url, "POST", "not an object", {**session, **tag(entry)})[0] == 400
    assert call(trash_url(base, "/abc/restore"), "POST", {}, session)[0] == 404
    assert call(trash_url(base, "/1/restore"), "POST", {"parent": 5}, session)[0] in (400, 404)
    code, _, ok = call(url, "POST", {}, {**session, "If-Match": f'"{body["etag"]}"'})
    assert code == 200 and ok["entry"]["nr"] == 1
    assert call(url, "POST", {}, {**session, "If-Match": f'"{body["etag"]}"'})[0] == 404


def test_restore_over_the_web_reports_a_taken_name_and_a_missing_origin(app):
    server, base, config, home, session = app
    folder = web_files(base, session, home)
    (folder / "Ordner").mkdir()
    (folder / "Ordner" / "a.txt").write_text("alpha")
    shown = listing(base, session)
    code, _, sub = call(base + f"/api/files?parent={shown['Ordner']['id']}", headers=session)
    inner = sub["entries"][0]
    assert web_trash(base, session, inner)[0] == 200
    (folder / "Ordner" / "a.txt").write_text("newer")
    call(base + f"/api/files?parent={shown['Ordner']['id']}", headers=session)
    code, _, body = call(trash_url(base, "/1/restore"), "POST", {}, session)
    assert code == 409 and body == {"error": "name taken", "suggestion": "a (2).txt"}
    assert (folder / "Ordner" / "a.txt").read_text() == "newer"
    code, _, body = call(trash_url(base, "/1/restore"), "POST", {"name": "b.txt"}, session)
    assert code == 200 and (folder / "Ordner" / "b.txt").read_text() == "alpha"
    # a second entry whose origin folder then goes into the trash itself
    code, _, sub = call(base + f"/api/files?parent={shown['Ordner']['id']}", headers=session)
    entries = {e["name"]: e for e in sub["entries"]}
    assert web_trash(base, session, entries["b.txt"])[0] == 200
    assert web_trash(base, session, listing(base, session)["Ordner"])[0] == 200
    code, _, body = call(trash_url(base, "/2/restore"), "POST", {}, session)
    assert code == 409 and body == {"error": "origin folder missing"}
    code, _, body = call(trash_url(base, "/2/restore"), "POST", {"parent": ""}, session)
    assert code == 200 and (folder / "b.txt").read_text() == "alpha"
    assert call(trash_url(base, "/2/restore"), "POST", {"parent": ""}, session)[0] == 404


def test_permanent_delete_needs_the_fresh_factor(app):
    server, base, config, home, session = app
    folder = web_files(base, session, home)
    for n in ("a.txt", "b.txt"):
        (folder / n).write_text(n)
    shown = listing(base, session)
    for n in ("a.txt", "b.txt"):
        assert web_trash(base, session, shown[n])[0] == 200
    before = sha_tree(folder / ".nightporch" / "trash")
    unconfirm(server, session)
    for path, method in (("/1", "DELETE"), ("", "DELETE")):
        code, _, body = call(trash_url(base, path), method, None, session)
        assert (code, body) == (403, {"error": "confirm required"}), path
    assert sha_tree(folder / ".nightporch" / "trash") == before
    # the harmless trash routes do not need it
    assert call(trash_url(base), headers=session)[0] == 200
    assert call(trash_url(base, "/1/restore"), "POST", {}, session)[0] == 200
    assert [r for r in read_audit(config.state_dir, 30) if r.get("op") in ("purge", "empty")] == []


def test_more_than_twenty_files_are_refused_over_the_web(app):
    server, base, config, home, session = app
    folder = web_files(base, session, home)
    (folder / "Viele").mkdir()
    for i in range(21):
        (folder / "Viele" / f"f{i}.txt").write_text("x")
    entry = listing(base, session)["Viele"]
    assert web_trash(base, session, entry)[0] == 200
    before = sha_tree(folder / ".nightporch" / "trash")
    for method, path in (("DELETE", "/1"), ("DELETE", "")):
        code, _, body = call(trash_url(base, path), method, None, session)
        assert code == 409 and body["error"] == "too many files" and body["files"] == 21 and body["limit"] == 20
        assert "Viele" not in json.dumps(body) and ".txt" not in json.dumps(body)
    assert sha_tree(folder / ".nightporch" / "trash") == before
    assert [r for r in read_audit(config.state_dir, 30) if r.get("op") in ("purge", "empty")] == []


def test_more_than_twenty_files_go_over_the_web_only_with_the_exact_count(app):
    """F-04: the 409 names the number, the same call with `files` set to it deletes, a wrong number touches nothing."""
    server, base, config, home, session = app
    folder = web_files(base, session, home)
    (folder / "Viele").mkdir()
    for i in range(21):
        (folder / "Viele" / f"f{i}.txt").write_text("x")
    entry = listing(base, session)["Viele"]
    assert web_trash(base, session, entry)[0] == 200
    trash = folder / ".nightporch" / "trash"
    before = sha_tree(trash)
    # few calls only: the write rate limit of the session (MB621) counts them; the organizer test covers the odd values
    for path, wrong in (("/1", 20), ("/1", True), ("", 22)):
        code, _, body = call(trash_url(base, path), "DELETE", {"files": wrong}, session)
        assert code == 409 and body["error"] == "too many files" and body["files"] == 21, (path, wrong)
    assert sha_tree(trash) == before
    assert [r for r in read_audit(config.state_dir, 30) if r.get("op") in ("purge", "empty")] == []
    code, _, body = call(trash_url(base, "/1"), "DELETE", {"files": 21}, session)
    assert code == 200 and body["entry"]["removed"] == 1
    purged = [r for r in read_audit(config.state_dir, 30) if r.get("op") == "purge"]
    assert len(purged) == 1 and "Viele" not in json.dumps(purged)


def test_the_whole_trash_goes_over_the_web_with_the_exact_total(app):
    server, base, config, home, session = app
    folder = web_files(base, session, home)
    for name, n in (("Eins", 12), ("Zwei", 13)):
        (folder / name).mkdir()
        for i in range(n):
            (folder / name / f"f{i}.txt").write_text("x")
    shown = listing(base, session)
    for name in ("Eins", "Zwei"):
        assert web_trash(base, session, shown[name])[0] == 200
    trash = folder / ".nightporch" / "trash"
    before = sha_tree(trash)
    code, _, body = call(trash_url(base), "DELETE", {"files": 20}, session)
    assert code == 409 and body["files"] == 25 and sha_tree(trash) == before
    code, _, body = call(trash_url(base), "DELETE", {"files": 25}, session)
    assert code == 200 and body["entry"]["removed"] == 2
    assert not (folder / ".nightporch" / "trash").exists() or call(trash_url(base), headers=session)[2]["total"] == 0


def test_trash_routes_refuse_without_session_csrf_origin_or_role(app):
    server, base, config, home, session = app
    folder = web_files(base, session, home)
    (folder / "a.txt").write_text("alpha")
    entry = listing(base, session)["a.txt"]
    assert web_trash(base, session, entry)[0] == 200
    routes = (("POST", f"/api/files/{entry['id']}/trash", {}), ("GET", "/api/files/trash", None),
              ("POST", "/api/files/trash/1/restore", {}), ("DELETE", "/api/files/trash/1", None),
              ("DELETE", "/api/files/trash", None))
    for method, path, payload in routes:
        assert call(base + path, method, payload, tag(entry))[0] == 401, path
    for method, path, payload in routes[:1] + routes[2:]:
        no_csrf = {"Cookie": session["Cookie"], **tag(entry)}
        assert call(base + path, method, payload, no_csrf)[0] == 403, path
        wrong = {**session, **tag(entry), "X-CSRF-Token": "wrong"}
        assert call(base + path, method, payload, wrong)[0] == 403, path
        assert call(base + path, method, payload, {**session, **tag(entry)}, origin="https://evil.example")[0] == 403
    assert len(os.listdir(folder / ".nightporch" / "trash" / os.listdir(folder / ".nightporch" / "trash")[0])) == 1
    auth.Accounts(config.state_dir).file.update(lambda data: data["users"]["marco"].update(role="office"))
    for method, path, payload in routes:
        assert call(base + path, method, payload, {**session, **tag(entry)})[0] == 403, path
    assert len(os.listdir(folder / ".nightporch" / "trash" / os.listdir(folder / ".nightporch" / "trash")[0])) == 1


def test_trash_routes_are_not_found_with_the_module_off(tmp_path):
    from test_web_files import build

    server, base, config, home, session = build(tmp_path, ())
    try:
        assert call(base + "/api/files/trash", headers=session)[0] == 404
        assert call(base + "/api/files/trash/1/restore", "POST", {}, session)[0] == 404
        assert call(base + "/api/files/trash/1", "DELETE", None, session)[0] == 404
        assert call(base + "/api/files/trash", "DELETE", None, session)[0] == 404
        assert call(base + "/api/files/f_aaaaaaaaaaaaaaaa/trash", "POST", {},
                    {**session, "If-Match": '"' + "0" * 16 + '"'})[0] == 404
    finally:
        server.shutdown()
        server.server_close()


def test_the_trash_list_without_a_root_is_empty(app):
    server, base, config, home, session = app
    code, _, body = call(trash_url(base), headers=session)
    assert code == 200 and body["entries"] == [] and body["root"] is None
    assert call(trash_url(base, "/1/restore"), "POST", {}, session)[0] == 404
    assert call(trash_url(base, "/1"), "DELETE", None, session)[0] == 404


def test_the_write_rate_limit_applies_to_the_trash_routes(app):
    server, base, config, home, session = app
    folder = web_files(base, session, home)
    for i in range(5):
        (folder / f"f{i}.txt").write_text("x")
    shown = listing(base, session)
    server.RequestHandlerClass.web.rate = RateLimit(general=3, sensitive=2)
    codes = [web_trash(base, session, shown[f"f{i}.txt"])[0] for i in range(5)]
    assert codes == [200, 200, 200, 429, 429]
    assert len(os.listdir(folder / ".nightporch" / "trash" / os.listdir(folder / ".nightporch" / "trash")[0])) == 3


def test_the_permanent_delete_routes_use_the_narrow_bucket(app):
    server, base, config, home, session = app
    folder = web_files(base, session, home)
    for i in range(4):
        (folder / f"f{i}.txt").write_text("x")
    shown = listing(base, session)
    for i in range(4):
        assert web_trash(base, session, shown[f"f{i}.txt"])[0] == 200
    server.RequestHandlerClass.web.rate = RateLimit(general=10, sensitive=2)
    codes = [call(trash_url(base, f"/{n}"), "DELETE", None, session)[0] for n in (1, 2, 3, 4)]
    assert codes == [200, 200, 429, 429]
    assert [e["nr"] for e in call(trash_url(base), headers=session)[2]["entries"]] == [4, 3]


def test_an_upload_and_a_copy_are_undone_into_the_trash_over_the_web(app):
    server, base, config, home, session = app
    folder = web_files(base, session, home)
    (folder / "a.txt").write_text("alpha")
    entry = listing(base, session)["a.txt"]
    code, _, _ = call(base + f"/api/files/{entry['id']}/copy", "POST", {"name": "kopie.txt"},
                      {**session, **tag(entry)})
    assert code == 200
    code, _, journal = call(base + "/api/files/journal", headers=session)
    top = journal["entries"][0]
    assert top["op"] == "copy" and top["undoable"] is True
    code, _, body = call(base + f"/api/files/journal/{top['seq']}/undo", "POST", {}, session)
    assert code == 200 and not (folder / "kopie.txt").exists()
    code, _, shown = call(trash_url(base), headers=session)
    assert [e["name"] for e in shown["entries"]] == ["kopie.txt"]
    (folder / "x.txt").write_text("x")
    entry2 = listing(base, session)["x.txt"]
    code, _, _ = call(base + f"/api/files/{entry2['id']}/copy", "POST", {"name": "y.txt"}, {**session, **tag(entry2)})
    (folder / "y.txt").write_text("changed")
    top = call(base + "/api/files/journal", headers=session)[2]["entries"][0]
    code, _, body = call(base + f"/api/files/journal/{top['seq']}/undo", "POST", {}, session)
    assert code == 409 and body["error"] == "cannot be undone" and (folder / "y.txt").read_text() == "changed"


# --- crash reconciliation (F-11) ---------------------------------------------------------------------------


def test_a_crash_between_index_save_and_move_leaves_no_ghost(svc, rec, org, tree):
    """put saves the index first: a crash before the rename leaves an entry whose object never moved."""
    item = find(svc, rec, "a.txt")
    with open_journal(rec.root) as journal:
        store = filetrash.Store(rec.root, journal)
        data = store.data()
        stat_ = os.stat(os.path.join(rec.root.path, "a.txt"))
        ghost = {"n": data["next"], "id": item["id"], "day": filetrash.day_of(time.time()), "ts": int(time.time()),
                 "kind": "file", "name": "a.txt", "parent": "", "pdev": 0, "pino": 0, "size": 5, "files": 1,
                 "height": 0, "by": "person", "person": "marco", "dev": stat_.st_dev, "ino": stat_.st_ino,
                 "mtime_ns": stat_.st_mtime_ns}
        store._save({"next": data["next"] + 1, "items": [ghost]})
    assert len(index_items(rec)) == 1
    shown = org.trash_list(rec)
    assert shown["total"] == 0 and shown["bytes"] == 0
    assert Path(rec.root.path, "a.txt").read_bytes() == b"alpha" and index_items(rec) == []


def test_a_crash_between_move_out_and_index_save_leaves_no_ghost_for_restore(svc, rec, org, tree):
    item = find(svc, rec, "a.txt")
    view = org.trash(rec, item["id"], item["etag"], "marco")
    entry = index_items(rec)[0]
    # simulate: the object was moved back, the process died before the index was rewritten
    os.rename(os.path.join(trash_root(rec), entry["day"], entry["id"]), os.path.join(rec.root.path, "a.txt"))
    assert len(index_items(rec)) == 1
    assert org.trash_list(rec)["total"] == 0
    assert Path(rec.root.path, "a.txt").read_bytes() == b"alpha"
    with pytest.raises(NotFound):
        org.restore(rec, view["nr"], "marco")


def test_an_unlisted_object_in_the_trash_is_adopted_and_never_deleted(svc, rec, org, tree):
    item = find(svc, rec, "a.txt")
    org.trash(rec, item["id"], item["etag"], "marco")
    day = trash_days(rec)[0]
    lost = Path(trash_root(rec), day, "lostfile")
    lost.write_bytes(b"orphan")
    odd = Path(trash_root(rec), day, "odd name!")
    odd.write_bytes(b"x")
    shown = org.trash_list(rec)
    assert shown["total"] == 2                                   # the entry and the adopted object
    assert lost.read_bytes() == b"orphan" and odd.read_bytes() == b"x"  # nothing was removed
    adopted = [e for e in shown["entries"] if e["id"] == "lostfile"][0]
    assert adopted["size"] == 6 and adopted["name"] == "lostfile"
    back = org.restore(rec, adopted["nr"], "marco")
    assert back["name"] == "lostfile" and Path(rec.root.path, "lostfile").read_bytes() == b"orphan"
