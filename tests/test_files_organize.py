"""D3: ordering the file root (labels, rename, move, folders, copy, journal, undo) and its routes.

Core tests use FileService + Organizer in a temp home; route tests run the real web listener with the
helpers of test_web_files. Nothing here touches the real home folder, the network or a real account.
"""

import ast
import errno
import inspect
import json
import os
import threading
import time
import unicodedata

import pytest
from test_web_auth import call, fast_scrypt  # noqa: F401 - fast_scrypt is an autouse fixture
from test_web_files import app, clean_env, enter_root  # noqa: F401 - fixtures

from personal_agent import filejournal, fileorganize, files, fileupload
from personal_agent.audit import AUDIT_FILE, read_audit
from personal_agent.filecatalog import FileService
from personal_agent.fileorganize import Organizer
from personal_agent.files import (Conflict, InvalidName, LimitError, NotFound, NotUndoable, OpError,
                                  Precondition, QuotaError, RootError, StaleError)
from personal_agent.web import auth
from personal_agent.web.auth import RateLimit


@pytest.fixture
def home(tmp_path):
    h = tmp_path / "home"
    h.mkdir()
    return h


@pytest.fixture
def state(tmp_path):
    s = tmp_path / "state"
    s.mkdir()
    return s


@pytest.fixture
def svc(home, state):
    return FileService(state, home)


@pytest.fixture
def rec(svc, home):
    return svc.commit_root(svc.validate_root(str(home / "Nightporch-Dateien")))


@pytest.fixture
def org(svc):
    return Organizer(svc)


def put(rec, rel, data=b"x"):
    path = os.path.join(rec.root.path, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(data)
    return path


def find(svc, rec, path):
    parent, entry = "", None
    for name in path.split("/"):
        entry = next(e for e in svc.list_dir(rec, parent)["entries"] if e["name"] == name)
        parent = entry["id"]
    return entry


def disk_tree(rec):
    out = []
    for base, dirs, names in os.walk(rec.root.path):
        dirs[:] = [d for d in dirs if d != files.APP_DIR]
        rel = os.path.relpath(base, rec.root.path)
        for name in dirs + names:
            out.append(name if rel == "." else f"{rel}/{name}")
    return sorted(out)


def catalog_tree(svc, rec):
    cat = svc.catalog
    with cat._db() as conn:
        ids = [r["id"] for r in conn.execute("SELECT id FROM files WHERE root=?", (rec.root_id,))]
        return sorted("/".join(cat._parts_of(conn, rec.root_id, i)) for i in ids)


def consistent(svc, rec):
    assert catalog_tree(svc, rec) == disk_tree(rec)


@pytest.fixture
def tree(svc, rec):
    put(rec, "a.txt", b"alpha")
    put(rec, "Berichte/q1.txt", b"q1")
    put(rec, "Berichte/Alt/old.txt", b"old")
    os.makedirs(os.path.join(rec.root.path, "Leer"))
    svc.scan(rec)
    return rec


# --- labels ---------------------------------------------------------------------------------------


def test_set_and_remove_labels_keeps_the_id_and_is_searchable(svc, rec, org, tree):
    item = find(svc, rec, "a.txt")
    out = org.label(rec, item["id"], ["Rechnung", " wichtig "], item["etag"], "marco")
    assert out["labels"] == ["rechnung", "wichtig"] and out["id"] == item["id"] and out["journaled"]
    assert [e["name"] for e in svc.search(rec, label="rechnung")["entries"]] == ["a.txt"]
    out = org.label(rec, item["id"], [], out["etag"], "marco")
    assert out["labels"] == [] and svc.search(rec, text="a.txt")["entries"][0]["labels"] == []
    consistent(svc, rec)


def test_bad_labels_are_refused_and_change_nothing(svc, rec, org, tree):
    item = find(svc, rec, "a.txt")
    for bad in ("text", [f"l{i}" for i in range(21)], [""], ["x" * 41], ["a\nb"], [1], ["a‮b"]):
        with pytest.raises(InvalidName):
            org.label(rec, item["id"], bad, item["etag"], "marco")
    assert svc.search(rec, text="a.txt")["entries"][0]["labels"] == []


# --- rename ---------------------------------------------------------------------------------------


def test_rename_a_file_keeps_id_and_content_and_updates_the_catalog(svc, rec, org, tree):
    item = find(svc, rec, "a.txt")
    out = org.rename(rec, item["id"], "Beta.txt", item["etag"], "marco")
    assert out["id"] == item["id"] and out["name"] == "Beta.txt" and out["etag"] == item["etag"]
    assert not os.path.exists(os.path.join(rec.root.path, "a.txt"))
    assert open(os.path.join(rec.root.path, "Beta.txt"), "rb").read() == b"alpha"
    consistent(svc, rec)
    assert find(svc, rec, "Beta.txt")["id"] == item["id"]


def test_rename_a_folder_moves_its_children_along(svc, rec, org, tree):
    item = find(svc, rec, "Berichte")
    org.rename(rec, item["id"], "Reports", item["etag"], "marco")
    assert open(os.path.join(rec.root.path, "Reports", "Alt", "old.txt"), "rb").read() == b"old"
    consistent(svc, rec)
    assert find(svc, rec, "Reports/q1.txt")["name"] == "q1.txt"


def test_rename_to_a_taken_name_is_refused_with_a_suggestion_and_overwrites_nothing(svc, rec, org, tree):
    put(rec, "b.txt", b"beta")
    svc.scan(rec)
    item = find(svc, rec, "a.txt")
    with pytest.raises(Conflict) as err:
        org.rename(rec, item["id"], "b.txt", item["etag"], "marco")
    assert err.value.suggestion == "b (2).txt"
    assert open(os.path.join(rec.root.path, "b.txt"), "rb").read() == b"beta"
    assert open(os.path.join(rec.root.path, "a.txt"), "rb").read() == b"alpha"
    consistent(svc, rec)


def test_look_alike_names_collide(svc, rec, org, tree):
    put(rec, "Bericht.TXT", b"upper")
    put(rec, unicodedata.normalize("NFC", "Käse.txt"), b"nfc")
    svc.scan(rec)
    item = find(svc, rec, "a.txt")
    with pytest.raises(Conflict):
        org.rename(rec, item["id"], "bericht.txt", item["etag"], "marco")
    with pytest.raises(Conflict):
        org.rename(rec, item["id"], unicodedata.normalize("NFD", "Käse.txt"), item["etag"], "marco")
    consistent(svc, rec)


def test_a_case_only_rename_works_and_the_same_name_is_refused(svc, rec, org, tree):
    item = find(svc, rec, "a.txt")
    out = org.rename(rec, item["id"], "A.txt", item["etag"], "marco")
    assert out["name"] == "A.txt" and "A.txt" in os.listdir(rec.root.path)
    with pytest.raises(InvalidName):
        org.rename(rec, item["id"], "A.txt", out["etag"], "marco")
    consistent(svc, rec)


@pytest.mark.parametrize("bad", ["", ".hidden", "..", "../x", "a/b", "a\\b", "con", "com1.txt", "x.", "x ", " x", "-x",
                                 ".env", "id_rsa", "key.pem", "secrets", ".nightporch", "a\x00b", "a\nb", "a‮b",
                                 "x" * 256, None, 5, ["a"]])
def test_name_rules_hold_for_rename(svc, rec, org, tree, bad):
    item = find(svc, rec, "a.txt")
    with pytest.raises(InvalidName):
        org.rename(rec, item["id"], bad, item["etag"], "marco")
    assert disk_tree(rec) == sorted(["a.txt", "Berichte", "Berichte/q1.txt", "Berichte/Alt", "Berichte/Alt/old.txt",
                                     "Leer"])


def test_a_name_is_made_nfc_never_silently_repaired(svc, rec, org, tree):
    item = find(svc, rec, "a.txt")
    out = org.rename(rec, item["id"], unicodedata.normalize("NFD", "Ärger.txt"), item["etag"], "marco")
    assert out["name"] == unicodedata.normalize("NFC", "Ärger.txt")
    assert unicodedata.normalize("NFC", "Ärger.txt") in os.listdir(rec.root.path)


def test_a_stale_etag_is_a_precondition_with_the_current_one(svc, rec, org, tree):
    item = find(svc, rec, "a.txt")
    with open(os.path.join(rec.root.path, "a.txt"), "ab") as fh:
        fh.write(b"more")
    with pytest.raises(Precondition) as err:
        org.rename(rec, item["id"], "b.txt", item["etag"], "marco")
    current = find(svc, rec, "a.txt")["etag"]
    assert err.value.current == current != item["etag"]
    with pytest.raises(Precondition):
        org.rename(rec, item["id"], "b.txt", "0" * 16, "marco")
    out = org.rename(rec, item["id"], "b.txt", current, "marco")
    assert out["name"] == "b.txt"


def test_ids_are_never_paths(svc, rec, org, tree):
    for bad in ("../../etc/passwd", "f_nonexistent00000", "", "/etc", "f_" + "a" * 16, None, 7):
        with pytest.raises(NotFound):
            org.rename(rec, bad, "x.txt", "0" * 16, "marco")


def test_two_renames_to_the_same_name_one_wins(svc, rec, org, tree):
    put(rec, "b.txt", b"beta")
    svc.scan(rec)
    first, second = find(svc, rec, "a.txt"), find(svc, rec, "b.txt")
    results, gate = [], threading.Barrier(2)

    def go(item):
        gate.wait()
        try:
            org.rename(rec, item["id"], "neu.txt", item["etag"], "marco")
            results.append("ok")
        except Conflict:
            results.append("conflict")

    threads = [threading.Thread(target=go, args=(i,)) for i in (first, second)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(results) == ["conflict", "ok"]
    assert sorted(n for n in os.listdir(rec.root.path) if n.endswith(".txt")) in (["b.txt", "neu.txt"], ["a.txt", "neu.txt"])
    consistent(svc, rec)


@pytest.mark.parametrize("fallback", [False, True])
def test_a_name_taken_in_the_last_instant_is_never_overwritten(svc, rec, org, tree, monkeypatch, fallback):
    monkeypatch.setattr(files, "_force_fallback", fallback)
    item = find(svc, rec, "a.txt")
    target = os.path.join(rec.root.path, "late.txt")

    def hook(stage, name):
        if stage == "rename" and name == "late.txt":
            with open(target, "wb") as fh:
                fh.write(b"theirs")

    monkeypatch.setattr(files, "_race_hook", hook)
    with pytest.raises(Conflict):
        org.rename(rec, item["id"], "late.txt", item["etag"], "marco")
    assert open(target, "rb").read() == b"theirs"
    assert open(os.path.join(rec.root.path, "a.txt"), "rb").read() == b"alpha"


@pytest.mark.parametrize("change", ["rename", "move"])
@pytest.mark.parametrize("fallback", [False, True])
def test_an_entry_swapped_in_the_last_instant_goes_back_to_its_old_name(svc, rec, org, tree, monkeypatch, fallback,
                                                                        change):
    monkeypatch.setattr(files, "_force_fallback", fallback)
    item, folder = find(svc, rec, "a.txt"), find(svc, rec, "Leer")
    source = os.path.join(rec.root.path, "a.txt")

    def hook(stage, _name):
        if stage == "rename":
            with open(source + ".swap", "wb") as fh:
                fh.write(b"other file")
            os.replace(source + ".swap", source)

    monkeypatch.setattr(files, "_race_hook", hook)
    with pytest.raises((StaleError, Precondition)):
        if change == "rename":
            org.rename(rec, item["id"], "neu.txt", item["etag"], "marco")
        else:
            org.move(rec, item["id"], folder["id"], item["etag"], "marco")
    with open(source, "rb") as fh:
        assert fh.read() == b"other file"
    assert not os.path.exists(os.path.join(rec.root.path, "neu.txt"))
    assert os.listdir(os.path.join(rec.root.path, "Leer")) == []


@pytest.mark.parametrize("fallback", [False, True])
def test_folders_and_files_move_with_either_rename_path(svc, rec, org, tree, monkeypatch, fallback):
    monkeypatch.setattr(files, "_force_fallback", fallback)
    folder, item = find(svc, rec, "Leer"), find(svc, rec, "a.txt")
    org.move(rec, item["id"], folder["id"], item["etag"], "marco")
    bericht = find(svc, rec, "Berichte")
    org.move(rec, bericht["id"], folder["id"], bericht["etag"], "marco")
    assert open(os.path.join(rec.root.path, "Leer", "a.txt"), "rb").read() == b"alpha"
    assert os.path.isfile(os.path.join(rec.root.path, "Leer", "Berichte", "Alt", "old.txt"))
    consistent(svc, rec)
    # the fallback for a file whose name is taken must refuse as well (folder name taken too)
    os.makedirs(os.path.join(rec.root.path, "Leer2", "Leer"))
    svc.scan(rec)
    again = find(svc, rec, "Leer")
    target = find(svc, rec, "Leer2")
    with pytest.raises(Conflict):
        org.move(rec, again["id"], target["id"], again["etag"], "marco")


# --- move -----------------------------------------------------------------------------------------


def test_move_into_a_folder_and_back_to_the_root(svc, rec, org, tree):
    item, folder = find(svc, rec, "a.txt"), find(svc, rec, "Berichte")
    out = org.move(rec, item["id"], folder["id"], item["etag"], "marco")
    assert out["parent"] == folder["id"] and out["id"] == item["id"]
    assert os.path.isfile(os.path.join(rec.root.path, "Berichte", "a.txt"))
    consistent(svc, rec)
    out = org.move(rec, item["id"], "", out["etag"], "marco")
    assert out["parent"] == "" and os.path.isfile(os.path.join(rec.root.path, "a.txt"))
    consistent(svc, rec)


def test_move_rules(svc, rec, org, tree):
    folder, sub, item = find(svc, rec, "Berichte"), find(svc, rec, "Berichte/Alt"), find(svc, rec, "a.txt")
    with pytest.raises(InvalidName):
        org.move(rec, folder["id"], folder["id"], folder["etag"], "marco")        # into itself
    with pytest.raises(InvalidName):
        org.move(rec, folder["id"], sub["id"], folder["etag"], "marco")           # below itself
    with pytest.raises(InvalidName):
        org.move(rec, item["id"], "", item["etag"], "marco")                      # already there
    with pytest.raises(InvalidName):
        org.move(rec, item["id"], item["id"], item["etag"], "marco")              # a file is no folder
    with pytest.raises(NotFound):
        org.move(rec, item["id"], "f_nonexistent00000", item["etag"], "marco")
    with pytest.raises(InvalidName):
        org.move(rec, item["id"], 5, item["etag"], "marco")
    put(rec, "Berichte/a.txt", b"other")
    svc.scan(rec)
    with pytest.raises(Conflict):
        org.move(rec, item["id"], folder["id"], find(svc, rec, "a.txt")["etag"], "marco")
    assert open(os.path.join(rec.root.path, "Berichte", "a.txt"), "rb").read() == b"other"
    consistent(svc, rec)


def test_a_move_cannot_push_a_subtree_below_the_depth_limit(svc, rec, org):
    deep = "/".join(f"d{i}" for i in range(1, 11))          # 10 levels
    os.makedirs(os.path.join(rec.root.path, deep))
    os.makedirs(os.path.join(rec.root.path, "S", "T", "U"))  # a subtree of height 2 (3 levels with S)
    svc.scan(rec)
    target = find(svc, rec, deep)
    moving = find(svc, rec, "S")
    with pytest.raises(LimitError):
        org.move(rec, moving["id"], target["id"], moving["etag"], "marco")
    assert os.path.isdir(os.path.join(rec.root.path, "S", "T", "U"))


# --- folders --------------------------------------------------------------------------------------


def test_make_a_folder_and_register_it(svc, rec, org, tree):
    parent = find(svc, rec, "Berichte")
    out = org.mkdir(rec, parent["id"], "Neu", "marco")
    assert out["kind"] == "dir" and out["parent"] == parent["id"] and out["journaled"]
    path = os.path.join(rec.root.path, "Berichte", "Neu")
    assert os.path.isdir(path) and os.stat(path).st_mode & 0o027 == 0
    assert out["id"] == find(svc, rec, "Berichte/Neu")["id"]
    out = org.mkdir(rec, "", "Oben", "marco")
    assert out["parent"] == "" and os.path.isdir(os.path.join(rec.root.path, "Oben"))
    consistent(svc, rec)


def test_make_folder_rules(svc, rec, org, tree):
    item = find(svc, rec, "a.txt")
    with pytest.raises(Conflict) as err:
        org.mkdir(rec, "", "berichte", "marco")
    assert err.value.suggestion == "berichte (2)"
    for bad in ("", ".x", "a/b", "con", ".nightporch", None, 3):
        with pytest.raises(InvalidName):
            org.mkdir(rec, "", bad, "marco")
    with pytest.raises(InvalidName):
        org.mkdir(rec, item["id"], "x", "marco")        # parent is a file
    with pytest.raises(NotFound):
        org.mkdir(rec, "f_nonexistent00000", "x", "marco")
    consistent(svc, rec)


def test_folders_cannot_nest_deeper_than_twelve_levels(svc, rec, org):
    deep = "/".join(f"d{i}" for i in range(1, 12))          # 11 levels
    os.makedirs(os.path.join(rec.root.path, deep))
    svc.scan(rec)
    parent = find(svc, rec, deep)
    twelfth = org.mkdir(rec, parent["id"], "d12", "marco")
    with pytest.raises(LimitError):
        org.mkdir(rec, twelfth["id"], "d13", "marco")


# --- copy -----------------------------------------------------------------------------------------


def test_copy_a_file(svc, rec, org, tree):
    item, folder = find(svc, rec, "a.txt"), find(svc, rec, "Leer")
    out = org.copy(rec, item["id"], folder["id"], None, item["etag"], "marco")
    assert out["id"] != item["id"] and out["name"] == "a.txt" and out["parent"] == folder["id"]
    copy_path = os.path.join(rec.root.path, "Leer", "a.txt")
    assert open(copy_path, "rb").read() == b"alpha" and open(os.path.join(rec.root.path, "a.txt"), "rb").read() == b"alpha"
    assert os.stat(copy_path).st_mode & 0o111 == 0 and os.stat(copy_path).st_nlink == 1
    out = org.copy(rec, item["id"], "", "Kopie.txt", item["etag"], "marco")
    assert out["name"] == "Kopie.txt"
    consistent(svc, rec)


def test_copy_never_overwrites_and_takes_only_files(svc, rec, org, tree):
    item, folder = find(svc, rec, "a.txt"), find(svc, rec, "Berichte")
    with pytest.raises(Conflict) as err:
        org.copy(rec, item["id"], "", None, item["etag"], "marco")                 # same name, same folder
    assert err.value.suggestion == "a (2).txt"
    put(rec, "Berichte/a.txt", b"theirs")
    svc.scan(rec)
    with pytest.raises(Conflict):
        org.copy(rec, item["id"], folder["id"], None, item["etag"], "marco")
    assert open(os.path.join(rec.root.path, "Berichte", "a.txt"), "rb").read() == b"theirs"
    folder = find(svc, rec, "Berichte")
    with pytest.raises(InvalidName):
        org.copy(rec, folder["id"], "", "X", folder["etag"], "marco")              # folders: not in D3
    with pytest.raises(InvalidName):
        org.copy(rec, item["id"], "", ".hidden", item["etag"], "marco")
    consistent(svc, rec)


def test_copy_limits_size_quota_and_free_space(svc, rec, org, tree, monkeypatch):
    item = find(svc, rec, "a.txt")
    monkeypatch.setattr(files, "MAX_COPY_BYTES", 3)
    with pytest.raises(LimitError):
        org.copy(rec, item["id"], "", "k.txt", item["etag"], "marco")
    monkeypatch.undo()
    monkeypatch.setattr(files, "ROOT_QUOTA_BYTES", 5)       # the tree already holds 5 + 2 + 3 bytes
    with pytest.raises(QuotaError):
        org.copy(rec, item["id"], "", "k.txt", item["etag"], "marco")
    monkeypatch.undo()
    monkeypatch.setattr(files, "RESERVE_FREE_BYTES", 1 << 62)
    with pytest.raises(QuotaError):
        org.copy(rec, item["id"], "", "k.txt", item["etag"], "marco")
    assert "k.txt" not in os.listdir(rec.root.path)


def test_a_copy_gets_its_name_only_when_it_is_complete(svc, rec, org, tree, monkeypatch):
    """A crash at any moment of the copy leaves nothing under the final name, only a leftover in incoming/."""
    item = find(svc, rec, "a.txt")
    inc = os.path.join(rec.root.path, files.APP_DIR, fileupload.INCOMING_DIR)
    real, seen = files.fdtree.write_all, []

    def crash(fd, data):
        real(fd, data)
        seen.append((os.path.exists(os.path.join(rec.root.path, "k.txt")), len(os.listdir(inc))))

    monkeypatch.setattr(files.fdtree, "write_all", crash)
    monkeypatch.setattr(fileupload, "commit", lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt()))
    monkeypatch.setattr(fileupload.Incoming, "close", lambda self: None)       # a killed process cleans nothing up
    with pytest.raises(KeyboardInterrupt):
        org.copy(rec, item["id"], "", "k.txt", item["etag"], "marco")
    assert seen and seen[0] == (False, 1)
    assert not os.path.exists(os.path.join(rec.root.path, "k.txt"))
    monkeypatch.undo()
    assert fileupload.leftover_bytes(rec.root, now=time.time() + fileupload.TEMP_MAX_AGE_S + 5) == 0
    assert os.listdir(inc) == []                                               # the leftover is swept later
    out = org.copy(rec, item["id"], "", "k.txt", item["etag"], "marco")
    assert out["name"] == "k.txt" and os.stat(os.path.join(rec.root.path, "k.txt")).st_mode & 0o777 == 0o640


@pytest.mark.parametrize("code, error", [(errno.ENOSPC, QuotaError), (errno.EDQUOT, QuotaError), (errno.EIO, OpError)])
def test_a_failed_write_of_a_copy_is_a_clear_refusal(svc, rec, org, tree, monkeypatch, code, error):
    item = find(svc, rec, "a.txt")

    def broken(fd, data):
        raise OSError(code, os.strerror(code))

    monkeypatch.setattr(files.fdtree, "write_all", broken)
    with pytest.raises(error):
        org.copy(rec, item["id"], "", "k.txt", item["etag"], "marco")
    monkeypatch.undo()
    assert not os.path.exists(os.path.join(rec.root.path, "k.txt"))
    assert os.listdir(os.path.join(rec.root.path, files.APP_DIR, fileupload.INCOMING_DIR)) == []


def test_a_source_that_changes_while_copying_leaves_no_half_copy(svc, rec, org, tree, monkeypatch):
    item = find(svc, rec, "a.txt")
    real = files.fdtree.write_all

    def spy(fd, data):
        real(fd, data)
        with open(os.path.join(rec.root.path, "a.txt"), "ab") as fh:
            fh.write(b"+")

    monkeypatch.setattr(files.fdtree, "write_all", spy)
    with pytest.raises(files.StaleError):
        org.copy(rec, item["id"], "", "k.txt", item["etag"], "marco")
    assert "k.txt" not in os.listdir(rec.root.path)
    assert open(os.path.join(rec.root.path, "a.txt"), "rb").read() == b"alpha+"


# --- path safety ----------------------------------------------------------------------------------


def test_a_symlinked_source_is_not_found_and_the_target_outside_stays_untouched(svc, rec, org, tree, tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("secret")
    first, second = find(svc, rec, "a.txt"), find(svc, rec, "Berichte/q1.txt")
    for rel in ("a.txt", "Berichte/q1.txt"):
        path = os.path.join(rec.root.path, rel)
        os.rename(path, path + ".moved")
        os.symlink(outside, path)
    with pytest.raises(NotFound):
        org.rename(rec, first["id"], "b.txt", first["etag"], "marco")
    with pytest.raises(NotFound):
        org.copy(rec, second["id"], "", "c.txt", second["etag"], "marco")
    assert outside.read_text() == "secret"
    assert not any(n in os.listdir(rec.root.path) for n in ("b.txt", "c.txt"))


def test_a_symlinked_destination_is_refused(svc, rec, org, tree, tmp_path):
    out_dir = tmp_path / "outdir"
    out_dir.mkdir()
    folder = find(svc, rec, "Leer")
    item = find(svc, rec, "a.txt")
    os.rmdir(os.path.join(rec.root.path, "Leer"))
    os.symlink(out_dir, os.path.join(rec.root.path, "Leer"))
    for call_ in (lambda: org.move(rec, item["id"], folder["id"], item["etag"], "marco"),
                  lambda: org.copy(rec, item["id"], folder["id"], None, item["etag"], "marco"),
                  lambda: org.mkdir(rec, folder["id"], "x", "marco")):
        with pytest.raises((NotFound, files.StaleError)):
            call_()
    assert os.listdir(out_dir) == []


def test_a_destination_swapped_for_a_symlink_in_the_last_instant_never_leaves_the_root(svc, rec, org, tree, tmp_path,
                                                                                      monkeypatch):
    out_dir = tmp_path / "outdir"
    out_dir.mkdir()
    folder, item = find(svc, rec, "Leer"), find(svc, rec, "a.txt")
    base = rec.root.path

    def hook(stage, name):
        if stage == "rename":
            os.rename(os.path.join(base, "Leer"), os.path.join(base, "Leer.old"))
            os.symlink(out_dir, os.path.join(base, "Leer"))

    monkeypatch.setattr(files, "_race_hook", hook)
    org.move(rec, item["id"], folder["id"], item["etag"], "marco")
    monkeypatch.setattr(files, "_race_hook", None)
    assert os.listdir(out_dir) == []                       # the open descriptor stayed on the real folder
    assert os.path.isfile(os.path.join(base, "Leer.old", "a.txt"))


def test_a_hard_linked_file_is_not_found(svc, rec, org, tree, tmp_path):
    os.link(os.path.join(rec.root.path, "a.txt"), tmp_path / "second-name")
    item_etag = "0" * 16
    with pytest.raises(NotFound):
        org.rename(rec, find_id(svc, rec), "b.txt", item_etag, "marco")


def find_id(svc, rec):
    with svc.catalog._db() as conn:
        return conn.execute("SELECT id FROM files WHERE name='a.txt'").fetchone()["id"]


# --- journal and undo -----------------------------------------------------------------------------


def test_undo_a_rename_and_a_move_and_labels(svc, rec, org, tree):
    item, folder = find(svc, rec, "a.txt"), find(svc, rec, "Berichte")
    renamed = org.rename(rec, item["id"], "b.txt", item["etag"], "marco")
    moved = org.move(rec, item["id"], folder["id"], renamed["etag"], "marco")
    labelled = org.label(rec, item["id"], ["x"], moved["etag"], "marco")
    entries = org.journal(rec)
    assert [e["op"] for e in entries] == ["label", "move", "rename"] and all(e["undoable"] for e in entries)
    org.undo(rec, labelled["seq"], "marco")
    assert svc.search(rec, text="b.txt")["entries"][0]["labels"] == []
    org.undo(rec, moved["seq"], "marco")
    assert os.path.isfile(os.path.join(rec.root.path, "b.txt"))
    consistent(svc, rec)
    back = org.undo(rec, renamed["seq"], "marco")
    assert back["name"] == "a.txt" and back["id"] == item["id"]
    assert open(os.path.join(rec.root.path, "a.txt"), "rb").read() == b"alpha"
    consistent(svc, rec)
    assert not any(e["undoable"] for e in org.journal(rec)) and all(e["undone"] for e in org.journal(rec))


def test_undo_twice_is_refused(svc, rec, org, tree):
    item = find(svc, rec, "a.txt")
    out = org.rename(rec, item["id"], "b.txt", item["etag"], "marco")
    org.undo(rec, out["seq"], "marco")
    with pytest.raises(NotUndoable):
        org.undo(rec, out["seq"], "marco")
    assert os.path.isfile(os.path.join(rec.root.path, "a.txt"))


def test_undo_after_a_change_by_someone_else_is_refused_and_destroys_nothing(svc, rec, org, tree):
    item = find(svc, rec, "a.txt")
    out = org.rename(rec, item["id"], "b.txt", item["etag"], "marco")
    path = os.path.join(rec.root.path, "b.txt")
    with open(path, "ab") as fh:                 # a third party edits the file
        fh.write(b"!")
    with pytest.raises(NotUndoable):
        org.undo(rec, out["seq"], "marco")
    assert open(path, "rb").read() == b"alpha!" and "a.txt" not in os.listdir(rec.root.path)
    # a third party renames it away: the object is no longer at the recorded place
    os.rename(path, os.path.join(rec.root.path, "c.txt"))
    with pytest.raises(NotUndoable):
        org.undo(rec, out["seq"], "marco")
    assert os.listdir(rec.root.path).count("c.txt") == 1


def test_undo_after_a_newer_change_of_the_same_object_is_refused(svc, rec, org, tree):
    item = find(svc, rec, "a.txt")
    first = org.rename(rec, item["id"], "b.txt", item["etag"], "marco")
    org.rename(rec, item["id"], "c.txt", first["etag"], "marco")
    with pytest.raises(NotUndoable):
        org.undo(rec, first["seq"], "marco")
    assert os.path.isfile(os.path.join(rec.root.path, "c.txt"))


def test_undo_with_the_old_name_taken_is_a_conflict_and_changes_nothing(svc, rec, org, tree):
    item = find(svc, rec, "a.txt")
    out = org.rename(rec, item["id"], "b.txt", item["etag"], "marco")
    put(rec, "a.txt", b"newcomer")
    with pytest.raises(Conflict):
        org.undo(rec, out["seq"], "marco")
    assert open(os.path.join(rec.root.path, "a.txt"), "rb").read() == b"newcomer"
    assert open(os.path.join(rec.root.path, "b.txt"), "rb").read() == b"alpha"


def test_undo_of_a_move_needs_the_old_folder_to_be_the_same(svc, rec, org, tree):
    item, folder = find(svc, rec, "Berichte/q1.txt"), find(svc, rec, "Leer")
    out = org.move(rec, item["id"], folder["id"], item["etag"], "marco")
    base = rec.root.path
    os.rename(os.path.join(base, "Berichte"), os.path.join(base, "Berichte.alt"))
    os.mkdir(os.path.join(base, "Berichte"))      # same name, other folder
    with pytest.raises(NotUndoable):
        org.undo(rec, out["seq"], "marco")
    assert os.path.isfile(os.path.join(base, "Leer", "q1.txt")) and os.listdir(os.path.join(base, "Berichte")) == []


def _forget_folder(svc, name_id):
    with svc.catalog._db() as conn:                         # the old folder vanishes from the catalog, not from the disk
        conn.execute("DELETE FROM files WHERE id=?", (name_id,))


def test_undo_of_a_move_reads_the_tree_again_when_the_old_folder_is_not_in_the_catalog(svc, rec, org, tree):
    item, folder = find(svc, rec, "Berichte/q1.txt"), find(svc, rec, "Leer")
    out = org.move(rec, item["id"], folder["id"], item["etag"], "marco")
    _forget_folder(svc, find(svc, rec, "Berichte")["id"])
    org.undo(rec, out["seq"], "marco")
    assert os.path.isfile(os.path.join(rec.root.path, "Berichte", "q1.txt"))
    assert find(svc, rec, "Berichte/q1.txt")["id"] == item["id"]
    consistent(svc, rec)


def test_undo_of_a_move_changes_nothing_when_the_old_folder_stays_unknown(svc, rec, org, tree, monkeypatch):
    item, folder = find(svc, rec, "Berichte/q1.txt"), find(svc, rec, "Leer")
    out = org.move(rec, item["id"], folder["id"], item["etag"], "marco")
    base = rec.root.path
    _forget_folder(svc, find(svc, rec, "Berichte")["id"])
    renames = []
    real = files.rename_entry
    monkeypatch.setattr(files, "rename_entry", lambda *a, **k: (renames.append(a), real(*a, **k))[1])

    def no_scan(*a, **k):
        raise files.OpError("busy")

    monkeypatch.setattr(svc, "_scan", no_scan)
    with pytest.raises(files.StaleError):
        org.undo(rec, out["seq"], "marco")
    assert renames == [] and os.path.isfile(os.path.join(base, "Leer", "q1.txt"))   # nothing was moved on disk


def _sweep_during_rename(svc, rec, monkeypatch, *paths):
    """Another process scans in the moment the entry is at neither place: the rows of `paths` go."""
    ids = [find(svc, rec, p)["id"] for p in paths]
    real = files.rename_entry

    def rename(*args, **kwargs):
        done = real(*args, **kwargs)
        with svc.catalog._db() as conn:
            for fid in ids:
                conn.execute("DELETE FROM files WHERE id=?", (fid,))
        return done

    monkeypatch.setattr(files, "rename_entry", rename)


@pytest.mark.parametrize("swept", [("Berichte", "Berichte/q1.txt", "Berichte/Alt", "Berichte/Alt/old.txt"),
                                   ("Berichte/q1.txt", "Berichte/Alt", "Berichte/Alt/old.txt")])
def test_a_scan_in_the_middle_of_a_move_costs_no_ids_and_no_labels(svc, rec, org, tree, monkeypatch, swept):
    folder, deep = find(svc, rec, "Berichte"), find(svc, rec, "Berichte/Alt/old.txt")
    svc.set_labels(rec, folder["id"], ["ordner"])
    svc.set_labels(rec, deep["id"], ["wichtig"])
    leer, etag = find(svc, rec, "Leer"), find(svc, rec, "Berichte")["etag"]
    with monkeypatch.context() as mp:
        _sweep_during_rename(svc, rec, mp, *swept)
        out = org.move(rec, folder["id"], leer["id"], etag, "marco")
    assert out["id"] == folder["id"] and out["journaled"]
    for path, old, label in (("Leer/Berichte", folder, "ordner"), ("Leer/Berichte/Alt/old.txt", deep, "wichtig")):
        now = find(svc, rec, path)
        assert (now["id"], now["labels"]) == (old["id"], [label])
    consistent(svc, rec)
    with monkeypatch.context() as mp:
        _sweep_during_rename(svc, rec, mp, "Leer/Berichte", "Leer/Berichte/Alt", "Leer/Berichte/Alt/old.txt")
        org.undo(rec, out["seq"], "marco")
    assert find(svc, rec, "Berichte/Alt/old.txt")["labels"] == ["wichtig"]
    consistent(svc, rec)


def test_rows_found_again_under_new_ids_give_way_to_the_old_ones(svc, rec, org, tree, monkeypatch):
    item, leer = find(svc, rec, "a.txt"), find(svc, rec, "Leer")
    svc.set_labels(rec, item["id"], ["wichtig"])
    real = files.rename_entry

    def rename(*args, **kwargs):
        done = real(*args, **kwargs)
        with svc.catalog._db() as conn:
            conn.execute("DELETE FROM files WHERE id=?", (item["id"],))
        svc._scan(rec)                                      # the other process finds the file at its new place
        return done

    monkeypatch.setattr(files, "rename_entry", rename)
    out = org.move(rec, item["id"], leer["id"], find(svc, rec, "a.txt")["etag"], "marco")
    assert out["id"] == item["id"] and find(svc, rec, "Leer/a.txt")["labels"] == ["wichtig"]
    consistent(svc, rec)


def test_a_catalog_that_cannot_follow_a_move_keeps_id_and_labels(svc, rec, org, tree, monkeypatch):
    item, leer = find(svc, rec, "a.txt"), find(svc, rec, "Leer")
    svc.set_labels(rec, item["id"], ["wichtig"])

    def busy(*args, **kwargs):
        raise files.OpError("the catalog is busy")

    monkeypatch.setattr(svc.catalog, "relocate", busy)
    out = org.move(rec, item["id"], leer["id"], find(svc, rec, "a.txt")["etag"], "marco")
    now = find(svc, rec, "Leer/a.txt")
    assert (now["id"], now["labels"]) == (item["id"], ["wichtig"])
    org.undo(rec, out["seq"], "marco")
    now = find(svc, rec, "a.txt")
    assert (now["id"], now["labels"]) == (item["id"], ["wichtig"])


def test_copy_and_folder_changes_are_undone_into_the_trash_not_deleted(svc, rec, org, tree):
    item = find(svc, rec, "a.txt")
    made = org.mkdir(rec, "", "Neu", "marco")
    copied = org.copy(rec, item["id"], "", "k.txt", item["etag"], "marco")
    ops = {e["op"]: e for e in org.journal(rec)}
    assert ops["mkdir"]["undoable"] is True and ops["copy"]["undoable"] is True
    org.undo(rec, copied["seq"], "marco")
    org.undo(rec, made["seq"], "marco")
    assert not os.path.exists(os.path.join(rec.root.path, "Neu")) and not os.path.exists(os.path.join(rec.root.path, "k.txt"))
    assert sorted(e["kind"] for e in org.trash_list(rec)["entries"]) == ["dir", "file"]   # moved, not deleted
    for seq in (made["seq"], copied["seq"]):
        with pytest.raises(NotUndoable):                    # once each
            org.undo(rec, seq, "marco")
    for seq in (9999, "x", None, True, -1):
        with pytest.raises(NotFound):
            org.undo(rec, seq, "marco")


def test_only_the_last_fifty_changes_can_be_undone(svc, rec, org, tree):
    item = find(svc, rec, "a.txt")
    etag, first = item["etag"], None
    for i in range(52):
        out = org.rename(rec, item["id"], f"n{i}.txt", etag, "marco")
        etag, first = out["etag"], first or out["seq"]
    assert len(org.journal(rec)) == 50
    with pytest.raises(NotFound):
        org.undo(rec, first, "marco")


def test_the_journal_lives_in_the_app_folder_which_no_listing_shows(svc, rec, org, tree):
    item = find(svc, rec, "a.txt")
    org.rename(rec, item["id"], "b.txt", item["etag"], "marco")
    app = os.path.join(rec.root.path, files.APP_DIR)
    assert os.stat(app).st_mode & 0o777 == 0o700
    assert os.stat(os.path.join(app, "journal.jsonl")).st_mode & 0o777 == 0o600
    assert files.APP_DIR not in [e["name"] for e in svc.list_dir(rec, "")["entries"]]
    line = json.loads(open(os.path.join(app, "journal.jsonl")).read().splitlines()[-1])
    assert line["op"] == "rename" and line["actor"] == "person" and line["seq"] == 1


def test_a_damaged_or_trimmed_journal_still_works(svc, rec, org, tree):
    item = find(svc, rec, "a.txt")
    org.rename(rec, item["id"], "b.txt", item["etag"], "marco")
    path = os.path.join(rec.root.path, files.APP_DIR, "journal.jsonl")
    with open(path, "ab") as fh:
        fh.write(b"not json\n{\"seq\":\"x\"}\n[1]\n")
    assert [e["op"] for e in org.journal(rec)] == ["rename"]
    with filejournal.open_journal(rec.root) as journal:
        for i in range(filejournal.TRIM_AT + 5):
            journal.append({"op": "label", "n": i})
        seqs = [e["seq"] for e in journal.entries()]
    assert seqs == sorted(seqs) and len(seqs) <= filejournal.TRIM_AT and seqs[-1] == filejournal.TRIM_AT + 5 + 1


def test_a_journal_line_cut_off_without_a_newline_does_not_swallow_the_next_entry(svc, rec, org, tree):
    item = find(svc, rec, "a.txt")
    org.rename(rec, item["id"], "b.txt", item["etag"], "marco")
    path = os.path.join(rec.root.path, files.APP_DIR, "journal.jsonl")
    with open(path, "ab") as fh:
        fh.write(b'{"seq": 99, "op": "ren')                 # a write that was cut off, no newline (review B5)
    with filejournal.open_journal(rec.root) as journal:
        journal.append({"op": "label", "n": 1})
        ops = [e["op"] for e in journal.entries()]
    assert ops == ["rename", "label"]                      # the new line stands on its own
    assert open(path, "rb").read().endswith(b"\n")


def test_a_journal_handle_can_be_closed_twice_and_after_a_rewrite(svc, rec, org, tree):
    with filejournal.open_journal(rec.root) as journal:
        for i in range(filejournal.TRIM_AT + 3):            # forces the rewrite (trim)
            journal.append({"op": "label", "n": i})
        assert journal._fd >= 0
        journal.close()
        assert journal._fd == -1
        journal.close()                                     # review B6: a second close touches no foreign descriptor
        assert journal._fd == -1


def test_the_busy_error_is_a_limit_error_with_its_own_class(svc, rec, org, tree):
    assert issubclass(files.Busy, LimitError) and issubclass(files.Busy, files.FilesError)
    assert files.Busy is not LimitError                    # review A7: the web layer tells it by class, not by text


def test_an_unsafe_journal_blocks_the_change_before_it_happens(svc, rec, org, tree, tmp_path):
    item = find(svc, rec, "a.txt")
    app = os.path.join(rec.root.path, files.APP_DIR)
    os.mkdir(app, 0o700)
    outside = tmp_path / "outside.jsonl"
    outside.write_text("")
    os.symlink(outside, os.path.join(app, "journal.jsonl"))
    with pytest.raises(RootError):
        org.rename(rec, item["id"], "b.txt", item["etag"], "marco")
    assert os.path.isfile(os.path.join(rec.root.path, "a.txt")) and outside.read_text() == ""
    os.unlink(os.path.join(app, "journal.jsonl"))
    os.link(outside, os.path.join(app, "journal.jsonl"))          # two links: refused as well
    with pytest.raises(RootError):
        org.rename(rec, item["id"], "b.txt", item["etag"], "marco")
    os.unlink(os.path.join(app, "journal.jsonl"))
    os.chmod(app, 0o777)
    with pytest.raises(RootError):
        org.rename(rec, item["id"], "b.txt", item["etag"], "marco")
    assert os.path.isfile(os.path.join(rec.root.path, "a.txt"))


def test_a_pipe_in_the_app_folder_is_refused_and_never_blocks_the_open(svc, rec, org, tree, tmp_path):
    item = find(svc, rec, "a.txt")  # F-14: O_NONBLOCK, the S_ISREG check refuses the pipe
    app = os.path.join(rec.root.path, files.APP_DIR)
    os.mkdir(app, 0o700)
    os.mkfifo(os.path.join(app, "journal.jsonl"))
    outcome = []

    def run():
        try:
            org.rename(rec, item["id"], "b.txt", item["etag"], "marco")
            outcome.append("renamed")
        except RootError:
            outcome.append("refused")

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(10)
    assert outcome == ["refused"] and os.path.isfile(os.path.join(rec.root.path, "a.txt"))
    app_fd = os.open(app, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.mkfifo(os.path.join(app, "reader.pipe"))
        probe = []
        thread = threading.Thread(target=lambda: probe.append(_refused(filejournal._open_regular, app_fd,
                                                                       "reader.pipe", os.O_RDONLY)), daemon=True)
        thread.start()
        thread.join(10)
        assert probe == [True]  # without O_NONBLOCK a read-only open of a pipe waits for a writer forever
    finally:
        os.close(app_fd)


def _refused(call, *args) -> bool:
    try:
        call(*args)
    except RootError:
        return True
    return False


def test_a_journal_that_cannot_be_written_does_not_undo_the_change(svc, rec, org, tree, monkeypatch):
    item = find(svc, rec, "a.txt")

    def broken(self, entry):
        raise OSError("disk full")

    monkeypatch.setattr(filejournal.JournalFile, "append", broken)
    out = org.rename(rec, item["id"], "b.txt", item["etag"], "marco")
    assert out["journaled"] is False and out["seq"] is None
    assert os.path.isfile(os.path.join(rec.root.path, "b.txt"))
    consistent(svc, rec)


def test_a_vanished_object_is_not_found_and_the_catalog_heals(svc, rec, org, tree):
    item = find(svc, rec, "a.txt")
    os.unlink(os.path.join(rec.root.path, "a.txt"))
    with pytest.raises(NotFound):
        org.rename(rec, item["id"], "b.txt", item["etag"], "marco")
    svc.list_dir(rec, "")
    consistent(svc, rec)


# --- the core stays free of web and network ---------------------------------------------------------


def test_the_new_modules_import_no_web_or_network():
    for module in (fileorganize, filejournal):
        imported = set()
        for node in ast.walk(ast.parse(inspect.getsource(module))):
            if isinstance(node, ast.Import):
                imported.update(a.name for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                imported.add(("." * node.level) + (node.module or ""))
        flat = " ".join(sorted(imported))
        assert not imported & {"socket", "http", "urllib", "ssl", "subprocess", "requests", "sqlite3"}, module
        assert ".web" not in flat and ".bridge" not in flat, module


def test_nothing_in_the_ordering_code_deletes_a_file():
    """The only unlink calls: the new name of a move that caught a foreign inode and the old name of a moved one."""
    source = inspect.getsource(files)
    assert source.count("os.unlink(") == 2 and "os.remove(" not in source and "rmdir(" not in source
    for module in (fileorganize, filejournal):
        text = inspect.getsource(module)
        assert "unlink(" not in text and "os.remove(" not in text and "rmtree" not in text


# --- the routes -----------------------------------------------------------------------------------


def web_files(base, session, home):
    code, _, body = enter_root(base, session, home)
    assert code == 200, body
    return home / "Nightporch-Dateien"


def listing(base, session, parent=""):
    code, _, body = call(base + ("/api/files?parent=" + parent if parent else "/api/files"), headers=session)
    assert code == 200
    return {e["name"]: e for e in body["entries"]}


def tag(entry):
    return {"If-Match": f'"{entry["etag"]}"'}


def test_rename_over_the_web_is_audited_without_the_name(app):
    server, base, config, home, session = app
    folder = web_files(base, session, home)
    (folder / "geheim-vertrag.txt").write_text("x")
    entry = listing(base, session)["geheim-vertrag.txt"]
    code, _, body = call(base + f"/api/files/{entry['id']}/rename", "POST", {"name": "ordentlich-neu.txt"},
                         {**session, **tag(entry)})
    assert code == 200 and body["entry"]["name"] == "ordentlich-neu.txt" and body["entry"]["id"] == entry["id"]
    assert (folder / "ordentlich-neu.txt").exists() and not (folder / "geheim-vertrag.txt").exists()
    last = read_audit(config.state_dir, 5)[-1]
    assert (last["area"], last["op"], last["actor"], last["target"]) == ("files", "rename", "person", f"file:{entry['id']}")
    raw = (config.state_dir / AUDIT_FILE).read_text()
    assert "geheim" not in raw and "ordentlich" not in raw and ".txt" not in raw


def test_every_ordering_route_over_the_web(app):
    server, base, config, home, session = app
    folder = web_files(base, session, home)
    (folder / "a.txt").write_text("alpha")
    entry = listing(base, session)["a.txt"]
    head = {**session, **tag(entry)}
    code, _, body = call(base + "/api/files/folders", "POST", {"parent": "", "name": "Ziel"}, session)
    assert code == 200 and body["entry"]["kind"] == "dir"
    target = body["entry"]
    code, _, body = call(base + f"/api/files/{entry['id']}/labels", "POST", {"labels": ["Wichtig"]}, head)
    assert code == 200 and body["entry"]["labels"] == ["wichtig"]
    code, _, body = call(base + f"/api/files/{entry['id']}/copy", "POST", {"parent": target["id"]}, head)
    assert code == 200 and (folder / "Ziel" / "a.txt").read_text() == "alpha"
    code, _, body = call(base + f"/api/files/{entry['id']}/move", "POST", {"parent": target["id"], "x": 1}, head)
    assert code == 409 and body["suggestion"] == "a (2).txt"       # the copy already holds the name
    code, _, moved = call(base + f"/api/files/{entry['id']}/rename", "POST", {"name": "b.txt"}, head)
    assert code == 200
    code, _, moved = call(base + f"/api/files/{entry['id']}/move", "POST", {"parent": target["id"]}, {**session, **tag(moved["entry"])})
    assert code == 200 and (folder / "Ziel" / "b.txt").exists()
    code, _, journal = call(base + "/api/files/journal", headers=session)
    assert code == 200 and [e["op"] for e in journal["entries"]] == ["move", "rename", "copy", "label", "mkdir"]
    assert "path" not in json.dumps(journal) and str(home) not in json.dumps(journal)
    code, _, undone = call(base + f"/api/files/journal/{journal['entries'][0]['seq']}/undo", "POST", {}, session)
    assert code == 200 and (folder / "b.txt").exists()
    code, _, again = call(base + f"/api/files/journal/{journal['entries'][0]['seq']}/undo", "POST", {}, session)
    assert code == 409 and again["error"] == "cannot be undone"
    assert call(base + "/api/files/journal/9999/undo", "POST", {}, session)[0] == 404
    assert call(base + "/api/files/journal/abc/undo", "POST", {}, session)[0] == 404
    ops = [r["op"] for r in read_audit(config.state_dir, 30) if r.get("area") == "files"]
    assert ops == ["mkdir", "label", "copy", "rename", "move", "undo"]


def test_if_match_is_required_strict_and_checked(app):
    server, base, config, home, session = app
    folder = web_files(base, session, home)
    (folder / "a.txt").write_text("alpha")
    entry = listing(base, session)["a.txt"]
    url = base + f"/api/files/{entry['id']}/rename"
    assert call(url, "POST", {"name": "b.txt"}, session)[0] == 428
    for bad in ("*", f'W/"{entry["etag"]}"', entry["etag"], f'"{entry["etag"]}", "{"0" * 16}"', '"short"', '""'):
        assert call(url, "POST", {"name": "b.txt"}, {**session, "If-Match": bad})[0] == 400, bad
    (folder / "a.txt").write_text("alpha, changed")
    code, headers, body = call(url, "POST", {"name": "b.txt"}, {**session, **tag(entry)})
    assert code == 412 and body["etag"] and headers["ETag"] == f'"{body["etag"]}"' and body["etag"] != entry["etag"]
    assert (folder / "a.txt").exists() and not (folder / "b.txt").exists()
    code, _, _ = call(url, "POST", {"name": "b.txt"}, {**session, "If-Match": f'"{body["etag"]}"'})
    assert code == 200 and (folder / "b.txt").exists()


def test_write_routes_refuse_without_csrf_session_role_or_module(app, tmp_path):
    server, base, config, home, session = app
    folder = web_files(base, session, home)
    (folder / "a.txt").write_text("alpha")
    entry = listing(base, session)["a.txt"]
    url = base + f"/api/files/{entry['id']}/rename"
    no_csrf = {"Cookie": session["Cookie"], **tag(entry)}
    assert call(url, "POST", {"name": "b.txt"}, no_csrf)[0] == 403
    wrong = {**session, **tag(entry), "X-CSRF-Token": "wrong"}
    assert call(url, "POST", {"name": "b.txt"}, wrong)[0] == 403
    assert call(url, "POST", {"name": "b.txt"}, tag(entry))[0] == 401
    assert call(base + "/api/files/folders", "POST", {"parent": "", "name": "X"})[0] == 401
    assert call(base + "/api/files/journal")[0] == 401
    assert call(base + "/api/files/journal/1/undo", "POST", {})[0] == 401
    assert call(url, "POST", {"name": "b.txt"}, {**session, **tag(entry)}, origin="https://evil.example")[0] == 403
    assert (folder / "a.txt").exists() and not (folder / "b.txt").exists()
    auth.Accounts(config.state_dir).file.update(lambda data: data["users"]["marco"].update(role="office"))
    for method, path, payload in (("POST", f"/api/files/{entry['id']}/rename", {"name": "b.txt"}),
                                  ("POST", "/api/files/folders", {"parent": "", "name": "X"}),
                                  ("GET", "/api/files/journal", None), ("POST", "/api/files/journal/1/undo", {})):
        assert call(base + path, method, payload, {**session, **tag(entry)})[0] == 403, path
    assert (folder / "a.txt").exists() and not (folder / "X").exists()


def test_write_routes_are_not_found_with_the_module_off(tmp_path):
    from test_web_files import build

    server, base, config, home, session = build(tmp_path, ())
    try:
        assert call(base + "/api/files/folders", "POST", {"parent": "", "name": "X"}, session)[0] == 404
        assert call(base + "/api/files/journal", headers=session)[0] == 404
        assert call(base + "/api/files/f_aaaaaaaaaaaaaaaa/rename", "POST", {"name": "x"},
                    {**session, "If-Match": '"' + "0" * 16 + '"'})[0] == 404
    finally:
        server.shutdown()
        server.server_close()


def test_write_routes_validate_the_request(app):
    server, base, config, home, session = app
    folder = web_files(base, session, home)
    (folder / "a.txt").write_text("alpha")
    entry = listing(base, session)["a.txt"]
    head = {**session, **tag(entry)}
    url = base + f"/api/files/{entry['id']}"
    assert call(url + "/rename", "POST", {"name": "../x"}, head)[0] == 400
    assert call(url + "/rename", "POST", {"name": ".env"}, head)[0] == 400
    assert call(url + "/rename", "POST", {}, head)[0] == 400
    assert call(url + "/labels", "POST", {"labels": "x"}, head)[0] == 400
    assert call(url + "/move", "POST", {"parent": "../.."}, head)[0] == 404
    assert call(url + "/move", "POST", {"parent": "f_nonexistent00000"}, head)[0] == 404
    assert call(base + "/api/files/f_nonexistent00000/rename", "POST", {"name": "x"}, head)[0] == 404
    assert call(base + "/api/files/..%2f..%2fetc/rename", "POST", {"name": "x"}, head)[0] in (400, 404)
    assert call(base + "/api/files/folders", "POST", {"parent": "", "name": "a.txt"}, session)[0] == 409
    assert call(base + "/api/files/folders", "POST", {"name": ""}, session)[0] == 400
    assert (folder / "a.txt").read_text() == "alpha" and sorted(os.listdir(folder)) == [".nightporch", "a.txt"]


def test_the_write_rate_limit_applies(app):
    server, base, config, home, session = app
    folder = web_files(base, session, home)
    server.RequestHandlerClass.web.rate = RateLimit(general=3, sensitive=2)
    codes = [call(base + "/api/files/folders", "POST", {"parent": "", "name": f"N{i}"}, session)[0] for i in range(5)]
    assert codes == [200, 200, 200, 429, 429]
    assert sorted(n for n in os.listdir(folder) if n.startswith("N")) == ["N0", "N1", "N2"]
