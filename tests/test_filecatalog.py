"""File catalog (MB627 D1b): ids, scanning with limits, search, stale detection, rebuild after deletion.

Everything happens below tmp_path with invented names (Mia, Ben); no real user data.
"""

import ast
import inspect
import os
import re
import stat
import threading

import pytest

from personal_agent import filecatalog, files
from personal_agent.filecatalog import ID_RE, Catalog, FileService, clean_labels, new_id
from personal_agent.files import InvalidName, NotFound, RootError, StaleError


class Clock:
    """A clock that moves a little on every call, so a time budget can be exhausted deterministically."""

    def __init__(self, step=0.0):
        self.now, self.step = 1000.0, step

    def __call__(self):
        self.now += self.step
        return self.now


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


def test_two_first_requests_on_an_environment_root_agree_on_one_root(tmp_path):
    # The root set in the environment is registered by the first request that sees it. Two requests at once
    # (the file screen asks for the folder and the trash together) must end with ONE root id, or the ids the
    # first answer handed out would be unknown a moment later (404 on a folder that is there).
    for round_ in range(12):
        home, state = tmp_path / f"h{round_}", tmp_path / f"s{round_}"
        home.mkdir()
        state.mkdir()
        service = FileService(state, home)
        path = str(home / "Nightporch-Dateien")
        gate, got = threading.Barrier(6), []

        def ask():
            gate.wait()
            got.append(service.active(path).root_id)

        threads = [threading.Thread(target=ask) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert len(got) == 6 and len(set(got)) == 1


def put(rec, rel, data=b"x"):
    path = os.path.join(rec.root.path, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(data)
    return path


def names(page):
    return [e["name"] for e in page["entries"]]


def by_name(page, name):
    return next(e for e in page["entries"] if e["name"] == name)


# --- ids ---------------------------------------------------------------------------------------


def test_ids_are_random_16_base32_and_fit_the_route_segment():
    ids = {new_id() for _ in range(200)}
    assert len(ids) == 200 and all(ID_RE.fullmatch(i) and len(i) == 18 for i in ids)
    assert re.fullmatch(r"[A-Za-z0-9_-]{1,64}", next(iter(ids)))  # routes.py segment rule


def test_listing_gives_catalog_ids_not_the_core_fingerprint(svc, rec):
    put(rec, "Mia.txt")
    entry = svc.list_dir(rec)["entries"][0]
    assert ID_RE.fullmatch(entry["id"])
    core = files.list_dir(rec.root, "", rec.key).entries[0]
    assert core.id != entry["id"]


def test_a_folder_listing_names_the_way_down_from_the_root(svc, rec):
    put(rec, "Mia/Belege/a.txt")
    top = svc.list_dir(rec)
    assert top["path"] == []
    mia = by_name(top, "Mia")["id"]
    belege = by_name(svc.list_dir(rec, mia), "Belege")["id"]
    assert svc.list_dir(rec, mia)["path"] == [{"id": mia, "name": "Mia"}]
    assert svc.list_dir(rec, belege)["path"] == [{"id": mia, "name": "Mia"}, {"id": belege, "name": "Belege"}]


def test_ids_are_stable_between_listings_and_scans(svc, rec):
    put(rec, "Mia.txt")
    put(rec, "Ordner/Ben.txt")
    first = svc.list_dir(rec)
    again = svc.list_dir(rec)
    svc.scan(rec)
    third = svc.list_dir(rec)
    assert [e["id"] for e in first["entries"]] == [e["id"] for e in again["entries"]] == [e["id"] for e in third["entries"]]
    sub = by_name(first, "Ordner")["id"]
    assert svc.list_dir(rec, sub)["entries"][0]["name"] == "Ben.txt"


def test_a_rename_outside_the_app_keeps_the_id(svc, rec):
    path = put(rec, "Mia.txt")
    old = by_name(svc.list_dir(rec), "Mia.txt")["id"]
    os.rename(path, os.path.join(rec.root.path, "Mia neu.txt"))
    page = svc.list_dir(rec)
    assert names(page) == ["Mia neu.txt"] and page["entries"][0]["id"] == old


def swap(path, data):
    """Replace a file by a new inode (the new file exists before the old one goes, so no inode reuse)."""
    tmp = str(path) + ".new"
    with open(tmp, "wb") as fh:
        fh.write(data)
    os.replace(tmp, path)


def test_a_replaced_file_gets_a_new_id_and_the_old_one_is_gone(svc, rec):
    path = put(rec, "Mia.txt", b"one")
    old = by_name(svc.list_dir(rec), "Mia.txt")["id"]
    swap(path, b"two")
    new = by_name(svc.list_dir(rec), "Mia.txt")["id"]
    assert new != old
    with pytest.raises(NotFound):
        svc.resolve(rec, old)


# --- the catalog is derived data ---------------------------------------------------------------


def test_catalog_file_is_private_and_in_the_state_folder(svc, rec, state):
    put(rec, "Mia.txt")
    svc.list_dir(rec)
    path = state / "files.sqlite"
    assert path.exists() and stat.S_IMODE(path.stat().st_mode) == 0o600


def test_catalog_is_rebuilt_after_deleting_it(svc, rec, state, home):
    put(rec, "Mia.txt")
    put(rec, "Ordner/Ben.txt")
    before = svc.list_dir(rec)
    for suffix in ("", "-journal", "-wal", "-shm"):
        try:
            os.unlink(state / ("files.sqlite" + suffix))
        except FileNotFoundError:
            pass
    # the next request registers the root again from the configured path and scans anew
    again = svc.active(str(home / "Nightporch-Dateien"))
    assert again is not None
    page = svc.list_dir(again)
    assert names(page) == names(before) == ["Ordner", "Mia.txt"]
    assert {e["id"] for e in page["entries"]} != {e["id"] for e in before["entries"]}  # ids change, as designed
    assert (state / "files.sqlite").exists()


def test_a_second_service_object_reads_the_same_catalog(svc, rec, home, state):
    put(rec, "Mia.txt")
    ids = [e["id"] for e in svc.list_dir(rec)["entries"]]
    other = FileService(state, home)
    again = other.active(str(home / "Nightporch-Dateien"))
    assert [e["id"] for e in other.list_dir(again)["entries"]] == ids


# --- hidden, locked, linked and foreign entries never enter the catalog ------------------------


def test_symlink_hardlink_hidden_and_locked_are_not_in_the_catalog(svc, rec, tmp_path):
    put(rec, "Mia.txt")
    outside = tmp_path / "secret.txt"
    outside.write_text("nope")
    os.symlink(outside, os.path.join(rec.root.path, "link.txt"))
    os.link(outside, os.path.join(rec.root.path, "hard.txt"))
    put(rec, ".hidden")
    put(rec, "id_rsa")
    put(rec, "Ben.env")
    svc.scan(rec)
    with svc.catalog._db() as conn:
        stored = sorted(r["name"] for r in conn.execute("SELECT name FROM files"))
    assert stored == ["Mia.txt"]
    assert names(svc.search(rec, "txt")) == ["Mia.txt"]


def test_a_file_that_became_a_hardlink_is_not_readable_by_id(svc, rec, tmp_path):
    path = put(rec, "Mia.txt")
    fid = by_name(svc.list_dir(rec), "Mia.txt")["id"]
    os.link(path, tmp_path / "second-name")  # nlink 2 now
    with pytest.raises(NotFound):
        svc.resolve(rec, fid)
    os.unlink(tmp_path / "second-name")
    with pytest.raises(NotFound):  # the refresh dropped the row; the id does not come back
        svc.resolve(rec, fid)


def test_a_file_that_became_a_symlink_is_not_readable_by_id(svc, rec, tmp_path):
    path = put(rec, "Mia.txt")
    fid = by_name(svc.list_dir(rec), "Mia.txt")["id"]
    os.unlink(path)
    os.symlink(tmp_path / "elsewhere", path)
    with pytest.raises(NotFound):
        svc.resolve(rec, fid)


def test_a_folder_swapped_for_a_symlink_hides_everything_below(svc, rec, tmp_path):
    put(rec, "Ordner/Mia.txt")
    folder = by_name(svc.list_dir(rec), "Ordner")["id"]
    child = svc.list_dir(rec, folder)["entries"][0]["id"]
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "Mia.txt").write_text("x")
    import shutil

    shutil.rmtree(os.path.join(rec.root.path, "Ordner"))
    os.symlink(outside, os.path.join(rec.root.path, "Ordner"))
    with pytest.raises(NotFound):
        svc.resolve(rec, child)
    with pytest.raises(NotFound):
        svc.list_dir(rec, folder)


def test_a_different_device_is_not_usable(rec):
    class Other:
        def __init__(self, st):
            self._st = st
            self.st_dev = st.st_dev + 1

        def __getattr__(self, item):
            return getattr(self._st, item)

    path = put(rec, "Mia.txt")
    info = os.lstat(path)
    assert files._usable(info, rec.root) is True
    assert files._usable(Other(info), rec.root) is False


# --- 409 on a changed file ---------------------------------------------------------------------


def test_stale_when_the_file_changed_then_the_next_call_works(svc, rec):
    path = put(rec, "Mia.txt", b"one")
    fid = by_name(svc.list_dir(rec), "Mia.txt")["id"]
    assert svc.resolve(rec, fid)["size"] == 3
    with open(path, "ab") as fh:
        fh.write(b"more")
    with pytest.raises(StaleError):
        svc.resolve(rec, fid)  # a changed file: refresh instead of guessing
    assert svc.resolve(rec, fid)["size"] == 7  # row refreshed, same id


def test_stale_when_the_inode_was_swapped_under_the_same_name(svc, rec):
    path = put(rec, "Mia.txt", b"one")
    fid = by_name(svc.list_dir(rec), "Mia.txt")["id"]
    swap(path, b"one")  # same name and size, new inode
    with pytest.raises(StaleError):
        svc.resolve(rec, fid)
    with pytest.raises(NotFound):
        svc.resolve(rec, fid)  # the refresh dropped the old row: no guessing, the old id is dead


def test_unknown_malformed_and_outside_ids_are_not_found(svc, rec):
    put(rec, "Mia.txt")
    svc.list_dir(rec)
    for bad in ("", "f_", "../etc", "f_0000000000000000", "f_aaaaaaaaaaaaaaaa", "F_AAAAAAAAAAAAAAAA", None, 5):
        with pytest.raises(NotFound):
            svc.resolve(rec, bad)
    with pytest.raises(NotFound):
        svc.list_dir(rec, "f_aaaaaaaaaaaaaaaa")


def test_list_of_a_file_id_is_not_found(svc, rec):
    put(rec, "Mia.txt")
    fid = by_name(svc.list_dir(rec), "Mia.txt")["id"]
    with pytest.raises(NotFound):
        svc.list_dir(rec, fid)


def test_a_changed_root_blocks_the_request(svc, rec):
    put(rec, "Mia.txt")
    svc.list_dir(rec)
    os.rename(rec.root.path, rec.root.path + ".old")
    os.mkdir(rec.root.path)  # same path, other inode
    with pytest.raises(RootError):
        svc.list_dir(rec)
    with pytest.raises(RootError):
        svc.search(rec, "Mia")


# --- limits: entries and time, partial state ---------------------------------------------------


def test_entry_limit_gives_a_partial_state_and_deletes_nothing(home, state):
    service = FileService(state, home, max_entries=5)
    record = service.commit_root(service.validate_root(str(home / "Nightporch-Dateien")))
    for i in range(4):
        put(record, f"a{i}.txt")
    assert service.scan(record).complete  # 4 entries fit
    for i in range(10):
        put(record, f"b{i}.txt")
    os.unlink(os.path.join(record.root.path, "a0.txt"))
    result = service.scan(record)
    assert not result.complete and result.limited == "entries" and result.entries == 5
    assert service.catalog.scan_state()[0] is False
    # partial: the vanished a0 is not swept away yet, its row stays until a complete scan
    assert names(service.search(record, "a0")) == ["a0.txt"]
    assert service.list_dir(record)["complete"] is False


def test_time_budget_gives_a_partial_state(home, state):
    clock = Clock(step=10.0)  # every look at the clock costs 10 s
    service = FileService(state, home, clock=clock, budget_s=5.0)
    record = service.commit_root(service.validate_root(str(home / "Nightporch-Dateien")))
    for i in range(3):
        put(record, f"Ordner{i}/Mia.txt")
    result = service.scan(record)
    assert not result.complete and result.limited == "time"


def test_a_complete_scan_removes_vanished_entries_and_their_subtree(svc, rec):
    put(rec, "Ordner/tief/Mia.txt")
    put(rec, "Ben.txt")
    svc.scan(rec)
    with svc.catalog._db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 4
    import shutil

    shutil.rmtree(os.path.join(rec.root.path, "Ordner"))
    assert svc.scan(rec).complete
    with svc.catalog._db() as conn:
        assert [r["name"] for r in conn.execute("SELECT name FROM files")] == ["Ben.txt"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads every folder")
def test_a_folder_that_cannot_be_read_for_a_moment_keeps_its_ids_and_labels(svc, rec):
    put(rec, "a/b/deep.txt")
    svc.scan(rec)
    folder = by_name(svc.list_dir(rec, ""), "a")
    sub = by_name(svc.list_dir(rec, folder["id"]), "b")
    deep = by_name(svc.list_dir(rec, sub["id"]), "deep.txt")
    svc.set_labels(rec, deep["id"], ["wichtig"])
    path = os.path.join(rec.root.path, "a", "b")
    os.chmod(path, 0)
    try:
        result = svc.scan(rec)
        assert (result.complete, result.limited) == (False, "unreadable")
    finally:
        os.chmod(path, 0o700)
    assert svc.scan(rec).complete is True
    again = by_name(svc.list_dir(rec, sub["id"]), "deep.txt")
    assert (again["id"], again["labels"]) == (deep["id"], ["wichtig"])


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads every folder")
def test_a_folder_that_stays_unreadable_does_not_keep_deleted_files_elsewhere_alive(svc, rec):
    put(rec, "locked/kept.txt")
    put(rec, "locked/deep/kept2.txt")
    put(rec, "gone/away.txt")
    svc.scan(rec)
    os.unlink(os.path.join(rec.root.path, "gone", "away.txt"))
    os.rmdir(os.path.join(rec.root.path, "gone"))
    path = os.path.join(rec.root.path, "locked")
    os.chmod(path, 0)
    try:
        result = svc.scan(rec)
        assert (result.complete, result.limited) == (False, "unreadable")
        assert names(svc.search(rec, "away")) == [] and names(svc.search(rec, "gone")) == []
        assert sorted(names(svc.search(rec, "kept"))) == ["kept.txt", "kept2.txt"]
    finally:
        os.chmod(path, 0o700)


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads every folder")
def test_a_cut_folder_next_to_an_unreadable_one_still_loses_no_rows(svc, rec, monkeypatch):
    put(rec, "a-locked/x.txt")
    for i in range(8):
        put(rec, f"b/f{i}.txt")
    svc.scan(rec)
    monkeypatch.setattr(files, "MAX_DIR_ENTRIES", 5)
    path = os.path.join(rec.root.path, "a-locked")
    os.chmod(path, 0)
    try:
        assert svc.scan(rec).limited == "dir"
    finally:
        os.chmod(path, 0o700)
    with svc.catalog._db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM files WHERE kind='file'").fetchone()[0] == 9


def test_a_huge_folder_is_cut_and_says_so(svc, rec, monkeypatch):
    monkeypatch.setattr(files, "MAX_DIR_ENTRIES", 5)
    for i in range(8):
        put(rec, f"f{i}.txt")
    page = svc.list_dir(rec)
    assert page["truncated"] is True and page["total"] <= 5


def test_paging(svc, rec):
    for i in range(7):
        put(rec, f"f{i}.txt")
    page = svc.list_dir(rec, "", 0, 3)
    assert len(page["entries"]) == 3 and page["total"] == 7 and page["next_offset"] == 3
    last = svc.list_dir(rec, "", 6, 3)
    assert len(last["entries"]) == 1 and last["next_offset"] is None
    with pytest.raises(InvalidName):
        svc.list_dir(rec, "", "x", 3)


# --- search ------------------------------------------------------------------------------------


def test_search_by_name_is_case_insensitive_substring(svc, rec):
    put(rec, "Urlaub/Strand Mia.jpg")
    put(rec, "Urlaub/Berge.jpg")
    put(rec, "Rechnung Ben.pdf")
    assert names(svc.search(rec, "mia")) == ["Strand Mia.jpg"]
    assert sorted(names(svc.search(rec, "JPG"))) == ["Berge.jpg", "Strand Mia.jpg"]
    assert names(svc.search(rec, "urlaub")) == ["Urlaub"]
    assert svc.search(rec, "gibt es nicht")["total"] == 0


def test_search_does_not_treat_percent_underscore_as_wildcards(svc, rec):
    put(rec, "a_b.txt")
    put(rec, "axb.txt")
    put(rec, "100%.txt")
    assert names(svc.search(rec, "a_b")) == ["a_b.txt"]
    assert names(svc.search(rec, "%")) == ["100%.txt"]


def test_search_results_carry_ids_and_the_parent_id_never_a_path(svc, rec):
    put(rec, "Ordner/Mia.txt")
    hit = svc.search(rec, "Mia")["entries"][0]
    parent = by_name(svc.list_dir(rec), "Ordner")["id"]
    assert hit["parent"] == parent and ID_RE.fullmatch(hit["id"])
    blob = repr(svc.search(rec, "Mia")) + repr(svc.list_dir(rec))
    assert rec.root.path not in blob and "dev" not in hit and "ino" not in hit


def test_labels_set_search_and_limits(svc, rec):
    put(rec, "Mia.txt")
    put(rec, "Ben.txt")
    fid = by_name(svc.list_dir(rec), "Mia.txt")["id"]
    assert svc.set_labels(rec, fid, ["Urlaub", "urlaub", "Steuer 2026"]) == ["urlaub", "steuer 2026"]  # folded, unique
    assert names(svc.search(rec, label="URLAUB")) == ["Mia.txt"]
    assert names(svc.search(rec, text="mia", label="steuer 2026")) == ["Mia.txt"]
    assert svc.search(rec, text="ben", label="urlaub")["total"] == 0
    assert by_name(svc.list_dir(rec), "Mia.txt")["labels"] == ["urlaub", "steuer 2026"]
    assert svc.set_labels(rec, fid, []) == [] and svc.search(rec, label="urlaub")["total"] == 0


def test_label_rules():
    assert clean_labels(["a" * 40]) == ["a" * 40]
    for bad in (["a" * 41], [str(i) for i in range(21)], [""], ["  "], ["x\ny"], ["a‮b"], ["x\x00"], [5], "text"):
        with pytest.raises(InvalidName):
            clean_labels(bad)
    assert len(clean_labels([str(i) for i in range(20)])) == 20


def test_label_survives_a_rename_and_a_rescan(svc, rec):
    path = put(rec, "Mia.txt")
    fid = by_name(svc.list_dir(rec), "Mia.txt")["id"]
    svc.set_labels(rec, fid, ["wichtig"])
    os.rename(path, os.path.join(rec.root.path, "Mia 2.txt"))
    svc.scan(rec)
    assert names(svc.search(rec, label="wichtig")) == ["Mia 2.txt"]


def test_search_needs_a_query_and_rejects_oversize(svc, rec):
    for kwargs in ({}, {"text": " "}, {"text": "x" * 101}, {"label": "y" * 101}, {"text": 5}):
        with pytest.raises(InvalidName):
            svc.search(rec, **kwargs)


# --- the root: decision a, system folders, one root --------------------------------------------


def test_only_the_new_folder_is_accepted_as_the_first_root(svc, home):
    other = home / "Bilder"
    other.mkdir()
    with pytest.raises(RootError):
        svc.validate_root(str(other))
    root = svc.validate_root(str(home / "Nightporch-Dateien"))  # created on this explicit request
    assert os.path.isdir(root.path) and root.label == "Nightporch-Dateien"


@pytest.mark.parametrize("path", ["/", "/etc", "/var/lib", "/proc", "/usr/bin", "relative/dir", "", "   ", "a\x00b"])
def test_system_and_invalid_paths_are_rejected(svc, path):
    with pytest.raises(RootError):
        svc.validate_root(path)


def test_a_system_folder_under_the_home_name_games_is_rejected(svc, home):
    (home / ".ssh").mkdir()
    (home / ".claude").mkdir()
    for place in (home, home / ".ssh", home / ".claude"):
        with pytest.raises(RootError):
            svc.validate_root(str(place))


def test_the_state_folder_is_never_a_root(home, tmp_path):
    state = home / "Nightporch-Dateien"  # a hostile layout: the state folder is the default root
    state.mkdir()
    service = FileService(state, home)
    with pytest.raises(RootError):
        service.validate_root(str(state))


def test_a_second_root_is_rejected_and_the_same_root_is_idempotent(svc, home):
    first = svc.validate_root(str(home / "Nightporch-Dateien"))
    other = home / "Zweite"
    other.mkdir()
    with pytest.raises(RootError, match="only one root"):
        svc.validate_root(str(other), [first])
    assert svc.validate_root(str(home / "Nightporch-Dateien"), [first]) == first
    with pytest.raises(RootError):
        files.register_root(other, home=home, existing=[first])  # the core refuses, too (MAX_ROOTS)


def test_a_symlinked_root_path_is_rejected(svc, home, tmp_path):
    target = tmp_path / "elsewhere"
    target.mkdir()
    os.symlink(target, home / "Nightporch-Dateien")
    with pytest.raises(RootError):
        svc.validate_root(str(home / "Nightporch-Dateien"))


def test_a_new_root_starts_an_empty_catalog(svc, rec, home):
    put(rec, "Mia.txt")
    svc.list_dir(rec)
    os.rename(rec.root.path, str(home / "Alt"))
    os.mkdir(rec.root.path)  # a different folder at the same path = a different root
    fresh = svc.commit_root(svc.validate_root(rec.root.path))
    assert fresh.root_id != rec.root_id
    assert svc.list_dir(fresh)["total"] == 0


def test_active_ignores_unvalidated_paths(svc, home):
    assert svc.active(None) is None and svc.active("") is None
    assert svc.active("/etc") is None
    assert svc.active(str(home / "Nightporch-Dateien")) is not None  # operator path, validated on the spot


def test_a_protected_folder_that_comes_to_lie_in_the_root_closes_the_area(svc, rec, home, state, caplog):
    value = rec.root.path
    notes = home / "notes"
    notes.mkdir()
    guarded = FileService(state, home, protected=[notes])
    assert guarded.active(value).root_id == rec.root_id  # next to the area: fine
    notes.rename(home / "Nightporch-Dateien" / "notes")
    notes.symlink_to(home / "Nightporch-Dateien" / "notes")  # the notes moved in, a link leads to them
    with caplog.at_level("WARNING"):
        assert guarded.active(value) is None
    assert "a protected folder is the root or lies inside it" in caplog.text
    inside = FileService(state, home, protected=[home / "Nightporch-Dateien" / "notes"])  # or the setting names the new place
    assert inside.active(value) is None
    assert svc.active(value) is not None  # the registration itself is untouched


# --- the core stays free of the catalog's imports ----------------------------------------------


def test_a_refused_root_is_named_in_the_log_once_and_without_a_path(svc, rec, tmp_path, caplog):
    bad = str(tmp_path / "elsewhere" / "private-name")
    with caplog.at_level("WARNING"):
        assert svc.active(bad) is None and svc.active(bad) is None
        lines = [r.getMessage() for r in caplog.records if "file area" in r.getMessage()]
        assert len(lines) == 1 and "private-name" not in lines[0] and str(tmp_path) not in lines[0]
        assert svc.active(rec.root.path) is not None      # fine again: the next refusal is news
        assert svc.active(bad) is None
    assert len([r for r in caplog.records if "file area" in r.getMessage()]) == 2


def test_files_py_still_imports_no_sqlite_or_network():
    tree = ast.parse(inspect.getsource(files))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
    assert not imported & {"sqlite3", "socket", "http", "urllib", "ssl", "subprocess"}


def test_catalog_module_imports_no_network_web_or_bridge():
    tree = ast.parse(inspect.getsource(filecatalog))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(("." * node.level) + (node.module or ""))
    flat = " ".join(sorted(imported))
    for banned in ("web", "bridge", "socket", "http", "urllib", "ssl", "subprocess", "requests"):
        assert banned not in flat.replace("textsafe", ""), banned


def test_catalog_class_alone_needs_a_registered_root(state):
    assert Catalog(state).get_root() is None
