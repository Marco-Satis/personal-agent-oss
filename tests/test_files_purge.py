"""MB666: the daily trash clock (filepurge.py) runs as a dry run until Marco switches it on; scan_expired is read-only."""

import ast
import json
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from test_files_organize import find, home, org, put, rec, state, svc, tree  # noqa: F401 - fixtures
from test_files_trash import DAY, EVERY, in_trash, sha_tree, trash_days, trashed

import personal_agent
from personal_agent import filepurge, filetrash, files, settings
from personal_agent.audit import read_audit
from personal_agent.config import Config
from personal_agent.filejournal import open_journal


class Target:
    name = "ntfy"

    @staticmethod
    def inert(text, limit=160):
        return str(text)[:limit]


class Notifier:
    def __init__(self):
        self.sent = []

    def send(self, kind, build, *, key=None, **_):
        self.sent.append((kind, build(Target()), key))


class Clock:
    """A fixed local time: today 05:00, moved by whole days."""

    def __init__(self):
        self.base = datetime.fromtimestamp(time.time()).replace(hour=5, minute=0, second=0, microsecond=0).timestamp()
        self.now = self.base

    def __call__(self):
        return self.now

    def next_day(self):
        # the next calendar day at 05:00, also when the clocks change in between
        self.base = (datetime.fromtimestamp(self.base) + timedelta(days=1)).timestamp()
        self.now = self.base


def set_age(rec, clock, number, days):
    """The entry was trashed `days` days before the clock's `base` (absolute, independent of the real time)."""
    with open_journal(rec.root) as journal:
        data = filetrash._read_index(journal.app_fd)
        for item in data["items"]:
            if item["n"] == number:
                item["ts"] = int(clock.base - days * DAY)
        filetrash._write_index(journal.app_fd, data)


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def config(tmp_path, state):
    return Config(state_dir=state, status_dir=tmp_path / "sessions", modules=("files",), language="de")


@pytest.fixture
def env(monkeypatch, rec):
    monkeypatch.setenv("PA_FILES_ROOT", rec.root.path)
    monkeypatch.delenv("PA_FILES_PURGE", raising=False)
    return monkeypatch


@pytest.fixture
def sched(config, clock, svc, rec, env):
    notifier = Notifier()
    return filepurge.TrashScheduler(config, clock=clock, notifier=notifier, service=svc), notifier


def state_file(state):
    return json.loads((state / filepurge.STATE_FILE).read_text())


# --- scan_expired is a pure look ------------------------------------------------------------------------------


def test_scan_expired_counts_the_overdue_and_the_ones_due_by_tomorrow_and_changes_nothing(svc, rec, org, tree, clock):
    old = trashed(svc, rec, org, "a.txt")
    tomorrow = trashed(svc, rec, org, "Berichte/q1.txt")
    young = trashed(svc, rec, org, "Berichte/Alt/old.txt")
    set_age(rec, clock, old["nr"], 31)
    set_age(rec, clock, tomorrow["nr"], 29.5)
    set_age(rec, clock, young["nr"], 5)
    before = sha_tree(rec.root.path)
    scan = filetrash.scan_expired(rec.root, now=clock.base)
    assert scan["due"] == 1 and scan["batch"] == 1 and scan["soon"] == 1 and scan["files"] == 1
    assert scan["batch_numbers"] == [old["nr"]] and scan["soon_numbers"] == [tomorrow["nr"]]
    assert scan["names"] == ["a.txt"]
    assert sha_tree(rec.root.path) == before                       # not even the journal or the index moved
    assert len(in_trash(rec)) == 3


def test_scan_expired_cuts_the_batch_and_the_name_list(svc, rec, org, clock, monkeypatch):
    for i in range(5):
        put(rec, f"n{i}.txt", b"x")
    svc.scan(rec)
    numbers = [trashed(svc, rec, org, f"n{i}.txt")["nr"] for i in range(5)]
    for position, number in enumerate(numbers):
        set_age(rec, clock, number, 40 + position)
    monkeypatch.setattr(filetrash, "PURGE_BATCH", 3)
    monkeypatch.setattr(filetrash, "REPORT_NAMES", 2)
    scan = filetrash.scan_expired(rec.root, now=clock.base)
    assert scan["due"] == 5 and scan["batch"] == 3 and scan["batch_numbers"] == [numbers[4], numbers[3], numbers[2]]
    assert scan["names"] == ["n4.txt", "n3.txt"]


def test_names_in_a_report_are_made_inert_and_short():
    text = filetrash._inert_name("a\x1b[31m‮b\nc d.txt" + "x" * 100)
    assert "\x1b" not in text and "‮" not in text and "\n" not in text and " " not in text
    assert len(text) <= filetrash.REPORT_NAME_CHARS


def test_purge_expired_with_only_takes_just_the_listed_entries(svc, rec, org, tree, state, clock):
    first = trashed(svc, rec, org, "a.txt")
    second = trashed(svc, rec, org, "Berichte/q1.txt")
    set_age(rec, clock, first["nr"], 40)
    set_age(rec, clock, second["nr"], 40)
    assert filetrash.purge_expired(rec.root, rec.root_id, state, now=clock.base, only=[second["nr"]]) == 1
    assert [e["nr"] for e in org.trash_list(rec)["entries"]] == [first["nr"]]
    assert filetrash.purge_expired(rec.root, rec.root_id, state, now=clock.base, only=[]) == 0
    assert filetrash.purge_expired(rec.root, rec.root_id, state, now=clock.base, only=[second["nr"]]) == 0
    assert filetrash.purge_expired(rec.root, rec.root_id, state, now=clock.base, only=EVERY) == 1


def test_only_never_takes_an_entry_that_is_not_overdue(svc, rec, org, tree, state, clock):
    young = trashed(svc, rec, org, "a.txt")
    set_age(rec, clock, young["nr"], 3)
    assert filetrash.purge_expired(rec.root, rec.root_id, state, now=clock.base, only=[young["nr"]]) == 0
    assert len(in_trash(rec)) == 1


# --- the mode -----------------------------------------------------------------------------------------------


def test_only_the_exact_words_on_and_off_change_the_mode():
    assert filepurge.mode_from({}) == "dry"
    for value in ("", " ", "dry", "yes", "1", "true", "ON!", "onn", None):
        assert filepurge.mode_from({"PA_FILES_PURGE": value}) == "dry", value
    assert filepurge.mode_from({"PA_FILES_PURGE": "on"}) == "on"
    assert filepurge.mode_from({"PA_FILES_PURGE": " On "}) == "on"
    assert filepurge.mode_from({"PA_FILES_PURGE": "off"}) == "off"


def test_the_mode_is_a_setting_that_needs_the_fresh_second_factor():
    assert "PA_FILES_PURGE" in settings.EDITABLE
    group = [g for g in settings.GROUPS if "PA_FILES_PURGE" in g[1]][0]
    assert group[0] == "roots" and group[2] is True


# --- the daily run ---------------------------------------------------------------------------------------------


def test_the_default_is_a_dry_run_that_deletes_nothing_and_reports_numbers_only(sched, svc, rec, org, tree, state, clock):
    scheduler, notifier = sched
    old = trashed(svc, rec, org, "a.txt")
    soon = trashed(svc, rec, org, "Berichte/q1.txt")
    set_age(rec, clock, old["nr"], 45)
    set_age(rec, clock, soon["nr"], 29.4)
    before = sha_tree(rec.root.path)
    scheduler.tick()
    assert len(in_trash(rec)) == 2
    assert sha_tree(rec.root.path) == before
    saved = state_file(state)
    assert saved["mode"] == "dry" and saved["due"] == 1 and saved["soon"] == 1 and saved["removed"] == 0
    assert saved["names"] == ["a.txt"] and saved["announced"] == sorted([old["nr"], soon["nr"]])
    assert oct((state / filepurge.STATE_FILE).stat().st_mode & 0o777) == "0o600"
    assert len(notifier.sent) == 1
    kind, text, key = notifier.sent[0]
    assert kind == "info" and key == "files_purge" and "Probelauf" in text and "nichts gelöscht" in text.lower()
    assert "a.txt" not in text and "q1" not in text and "1 Eintrag" in text
    ops = [(r["op"], r["count"]) for r in read_audit(state, 10) if r["area"] == "files"]
    assert ops == [("purge_dry_run", 1)]
    assert "a.txt" not in (state / "audit.jsonl").read_text() if (state / "audit.jsonl").exists() else True


def test_a_day_runs_once_and_a_restart_the_same_day_does_not_repeat_it(sched, config, svc, rec, org, tree, clock):
    scheduler, notifier = sched
    item = trashed(svc, rec, org, "a.txt")
    set_age(rec, clock, item["nr"], 45)
    scheduler.tick()
    scheduler.tick()
    clock.now += 3600
    scheduler.tick()
    assert len(notifier.sent) == 1
    again = filepurge.TrashScheduler(config, clock=clock, notifier=notifier, service=svc)
    again.tick()
    assert len(notifier.sent) == 1                                 # the state file says today is done
    clock.next_day()
    set_age(rec, clock, item["nr"], 46)
    scheduler.tick()
    assert len(notifier.sent) == 2


def test_nothing_runs_before_half_past_four(sched, rec, svc, org, tree, state, clock):
    scheduler, notifier = sched
    item = trashed(svc, rec, org, "a.txt")
    set_age(rec, clock, item["nr"], 45)
    clock.now = clock.base - 31 * 60                               # 04:29
    scheduler.tick()
    assert not (state / filepurge.STATE_FILE).exists() and notifier.sent == []
    clock.now += 120                                               # 04:31
    scheduler.tick()
    assert (state / filepurge.STATE_FILE).exists()


def test_a_quiet_trash_writes_the_state_but_sends_no_notice(sched, svc, rec, org, tree, state, clock):
    scheduler, notifier = sched
    item = trashed(svc, rec, org, "a.txt")
    set_age(rec, clock, item["nr"], 2)
    scheduler.tick()
    assert state_file(state)["due"] == 0 and notifier.sent == []
    assert [r for r in read_audit(state, 10) if r["area"] == "files"] == []


def test_off_does_nothing_at_all(sched, env, svc, rec, org, tree, state, clock):
    scheduler, notifier = sched
    env.setenv("PA_FILES_PURGE", "off")
    item = trashed(svc, rec, org, "a.txt")
    set_age(rec, clock, item["nr"], 45)
    scheduler.tick()
    assert not (state / filepurge.STATE_FILE).exists() and notifier.sent == [] and len(in_trash(rec)) == 1


def test_on_deletes_only_what_was_announced_the_day_before(sched, env, svc, rec, org, tree, state, clock):
    scheduler, notifier = sched
    env.setenv("PA_FILES_PURGE", "on")
    first = trashed(svc, rec, org, "a.txt")
    second = trashed(svc, rec, org, "Berichte/q1.txt")
    set_age(rec, clock, first["nr"], 31)                           # overdue, but nobody has been warned yet
    set_age(rec, clock, second["nr"], 10)
    scheduler.tick()
    assert len(in_trash(rec)) == 2 and state_file(state)["removed"] == 0
    assert state_file(state)["announced"] == [first["nr"]]
    assert "Morgen werden 1 Eintrag endgültig gelöscht" in notifier.sent[-1][1]
    clock.next_day()
    set_age(rec, clock, first["nr"], 32)
    third = trashed(svc, rec, org, "Berichte/Alt/old.txt")
    set_age(rec, clock, third["nr"], 33)                           # newly overdue today, not announced
    scheduler.tick()
    assert [e["nr"] for e in sorted(org.trash_list(rec)["entries"], key=lambda e: e["nr"])] == [second["nr"], third["nr"]]
    assert state_file(state)["removed"] == 1 and state_file(state)["announced"] == [third["nr"]]
    assert "1 Eintrag endgültig gelöscht" in notifier.sent[-1][1] and "Morgen werden 1 Eintrag" in notifier.sent[-1][1]
    assert "a.txt" not in notifier.sent[-1][1]
    clock.next_day()
    set_age(rec, clock, third["nr"], 34)
    scheduler.tick()
    assert [e["nr"] for e in org.trash_list(rec)["entries"]] == [second["nr"]]
    ops = [r["op"] for r in read_audit(state, 20) if r["area"] == "files"]
    assert ops == ["purge_expired", "purge_expired"]


def test_switching_on_after_a_dry_run_week_needs_one_more_announcement_day(sched, env, svc, rec, org, tree, clock):
    scheduler, notifier = sched
    item = trashed(svc, rec, org, "a.txt")
    set_age(rec, clock, item["nr"], 31)
    scheduler.tick()                                               # dry: the entry is announced
    env.setenv("PA_FILES_PURGE", "on")
    clock.next_day()
    set_age(rec, clock, item["nr"], 32)
    scheduler.tick()
    assert org.trash_list(rec)["total"] == 0                       # it was announced in the dry run


def test_a_root_that_is_not_the_registered_one_is_left_alone(sched, env, svc, rec, org, tree, state, clock, tmp_path):
    scheduler, notifier = sched
    item = trashed(svc, rec, org, "a.txt")
    set_age(rec, clock, item["nr"], 45)
    env.setenv("PA_FILES_ROOT", str(tmp_path / "somewhere-else"))
    scheduler.tick()
    assert not (state / filepurge.STATE_FILE).exists() and notifier.sent == []
    env.delenv("PA_FILES_ROOT")
    clock.next_day()
    scheduler.tick()
    assert not (state / filepurge.STATE_FILE).exists()


def test_without_the_files_module_nothing_happens(env, rec, svc, state, tmp_path, clock):
    config = Config(state_dir=state, status_dir=tmp_path / "sessions", modules=(), language="de")
    notifier = Notifier()
    scheduler = filepurge.TrashScheduler(config, clock=clock, notifier=notifier, service=svc)
    scheduler.tick()
    assert not (state / filepurge.STATE_FILE).exists() and notifier.sent == []


def test_serve_says_in_the_journal_whether_the_trash_clock_runs(state, tmp_path, caplog):
    """A restart must show at once if the clock is off, so nobody takes a dry run for running (PA-001, 16.12.)."""
    import threading

    from personal_agent import server

    off = Config(state_dir=state, status_dir=tmp_path / "sessions", modules=(), language="de")
    with caplog.at_level("INFO", logger="personal_agent.server"):
        assert server.start_trash_thread(off, threading.Event()) is None
    assert "trash clock off" in caplog.text and "trash clock on" not in caplog.text


def test_a_failing_run_is_retried_a_few_times_with_a_pause_and_never_raises(sched, monkeypatch, clock):
    scheduler, _ = sched
    calls = []

    def boom(now, day):
        calls.append(now)
        raise OSError("disk")

    monkeypatch.setattr(scheduler, "run", boom)
    for _ in range(10):
        scheduler.tick()
        clock.now += 30
    assert len(calls) == 1                                         # the pause holds the retry back
    for _ in range(40):
        clock.now += 650
        scheduler.tick()
    assert len(calls) == filepurge.MAX_ATTEMPTS
    clock.next_day()
    scheduler.tick()
    assert len(calls) == filepurge.MAX_ATTEMPTS + 1


def test_a_failed_notice_does_not_fail_the_run(sched, svc, rec, org, tree, state, clock):
    scheduler, notifier = sched

    def broken(*args, **kwargs):
        raise RuntimeError("down")

    notifier.send = broken
    item = trashed(svc, rec, org, "a.txt")
    set_age(rec, clock, item["nr"], 45)
    scheduler.tick()
    assert state_file(state)["due"] == 1


def test_the_notice_texts_carry_numbers_and_no_names():
    text = filepurge.notice_text("dry", "de", due=2, soon=0, removed=0, tomorrow=0)
    assert "2 Einträge" in text and "0 Einträge weitere morgen" in text and "nichts gelöscht" in text.lower()
    assert filepurge.notice_text("dry", "en", due=1, soon=3, removed=0, tomorrow=0).startswith("Trash dry run: 1 entry")
    assert filepurge.notice_text("dry", "de", due=0, soon=0, removed=0, tomorrow=0) is None
    assert filepurge.notice_text("on", "de", due=0, soon=0, removed=0, tomorrow=0) is None
    assert filepurge.notice_text("on", "en", due=0, soon=0, removed=4, tomorrow=1) == (
        "Trash: 4 entries deleted for good. Tomorrow 1 entry will be deleted for good.")


# --- the module itself deletes nothing -------------------------------------------------------------------------


def test_the_trash_clock_has_no_delete_call_of_its_own():
    source = (Path(personal_agent.__file__).parent / "filepurge.py").read_text()
    names = [ast.unparse(n.func) for n in ast.walk(ast.parse(source)) if isinstance(n, ast.Call)]
    for name in names:
        assert not name.startswith(("shutil.", "subprocess.", "glob.")), name
        assert not name.endswith((".unlink", ".rmdir", ".remove", ".rmtree", ".truncate")), name
        assert name not in ("os.remove", "os.unlink", "os.rmdir", "os.removedirs", "os.system", "open"), name
    assert names.count("filetrash.purge_expired") == 1 and "delete_object" not in source


# --- P0b: the daily run leaves one observed journal line ----------------------------------------------------------


def test_the_daily_run_leaves_one_observed_journal_line_without_names(sched, svc, rec, org, tree, state, clock, monkeypatch):
    from personal_agent import proactive
    monkeypatch.delenv("PA_PROACTIVE", raising=False)
    scheduler, notifier = sched
    item = trashed(svc, rec, org, "a.txt")
    set_age(rec, clock, item["nr"], 45)
    scheduler.tick()
    scheduler.tick()  # the day is settled: no second line
    lines = proactive.read_journal(state)
    assert [(e["rule"], e["decision"], e["key"]) for e in lines] == [
        ("existing.trash", "observed", datetime.fromtimestamp(clock.now).date().isoformat())]
    assert "a.txt" not in (state / "proactive.jsonl").read_text()
    assert len(notifier.sent) == 1  # the notice itself is unchanged


def test_no_observed_line_when_the_trash_run_is_switched_off(sched, svc, rec, org, tree, state, clock, monkeypatch):
    from personal_agent import proactive
    scheduler, notifier = sched
    monkeypatch.setenv("PA_FILES_PURGE", "off")
    item = trashed(svc, rec, org, "a.txt")
    set_age(rec, clock, item["nr"], 45)
    scheduler.tick()
    assert notifier.sent == [] and proactive.read_journal(state) == []
