"""O-06: an unusable state file is set aside on request (set_aside=True), so fresh state cannot overwrite it.

The default leaves the file in place: fail-closed callers (spend ledger, accounts, send logs) rely on that.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

import pytest

from personal_agent import proactive, statefiles, watch
from personal_agent.config import Config
from personal_agent.statefiles import KEEP_ASIDE, aside_files, write_private_json
from personal_agent.statefiles import read_private_json as _read_private_json

NAME = "thing.json"
CAP = 4096


def read_private_json(directory, name, cap, version):
    """The opt-in read: an unusable file is set aside."""
    return _read_private_json(directory, name, cap, version, set_aside=True)


def _write(directory: Path, text: str, name: str = NAME) -> Path:
    path = directory / name
    path.write_text(text, encoding="utf-8")
    path.chmod(0o600)
    return path


def _aside(directory: Path, kind: str, name: str = NAME) -> list[Path]:
    return sorted(p for p in directory.iterdir() if p.name.startswith(f"{name}.{kind}-"))


def test_good_file_is_read_and_left_alone(tmp_path):
    _write(tmp_path, json.dumps({"version": 1, "x": 1}))
    assert read_private_json(tmp_path, NAME, CAP, 1) == {"version": 1, "x": 1}
    assert [p.name for p in tmp_path.iterdir()] == [NAME]


@pytest.mark.parametrize("text", ["{not json", "", "[1, 2]", json.dumps({"version": 2}), json.dumps({"x": 1})])
def test_default_read_leaves_an_unusable_file_where_it_is(tmp_path, text):
    path = _write(tmp_path, text)
    assert _read_private_json(tmp_path, NAME, CAP, 1) is None
    assert path.read_text(encoding="utf-8") == text
    assert [p.name for p in tmp_path.iterdir()] == [NAME]


def test_default_read_leaves_an_oversize_file_where_it_is(tmp_path):
    path = _write(tmp_path, json.dumps({"version": 1, "pad": "x" * 200}))
    assert _read_private_json(tmp_path, NAME, 64, 1) is None
    assert path.exists() and aside_files(tmp_path) == []


def test_missing_file_is_none_and_creates_nothing(tmp_path):
    assert read_private_json(tmp_path, NAME, CAP, 1) is None
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("text", ["{not json", "", "\x00\x01", "[1, 2]", '"text"', "null", "42"])
def test_broken_json_is_set_aside_with_its_content(tmp_path, text):
    _write(tmp_path, text)
    assert read_private_json(tmp_path, NAME, CAP, 1) is None
    assert not (tmp_path / NAME).exists()
    [kept] = _aside(tmp_path, "corrupt")
    assert kept.read_text(encoding="utf-8") == text


def test_invalid_utf8_is_set_aside(tmp_path):
    (tmp_path / NAME).write_bytes(b'{"version": 1, "x": "\xff\xfe"}')
    assert read_private_json(tmp_path, NAME, CAP, 1) is None
    assert len(_aside(tmp_path, "corrupt")) == 1


def test_newer_version_is_kept_as_v_file_and_a_fresh_write_does_not_destroy_it(tmp_path):
    original = json.dumps({"version": 2, "newer": "data"})
    _write(tmp_path, original)
    assert read_private_json(tmp_path, NAME, CAP, 1) is None
    [kept] = _aside(tmp_path, "v2")
    assert json.loads(kept.read_text(encoding="utf-8")) == {"version": 2, "newer": "data"}
    # what a caller does next after "missing": it starts fresh and writes
    assert write_private_json(tmp_path, NAME, {"version": 1, "fresh": True})
    assert read_private_json(tmp_path, NAME, CAP, 1) == {"version": 1, "fresh": True}
    assert kept.read_text(encoding="utf-8") == original


@pytest.mark.parametrize("version", [True, False, "1", None, 1.5, [1], {"a": 1}, -1])
def test_odd_version_values_count_as_corrupt(tmp_path, version):
    _write(tmp_path, json.dumps({"version": version}))
    assert read_private_json(tmp_path, NAME, CAP, 1) is None
    assert len(_aside(tmp_path, "corrupt")) == 1
    assert _aside(tmp_path, "v") == []


def test_missing_version_key_is_corrupt(tmp_path):
    _write(tmp_path, json.dumps({"x": 1}))
    assert read_private_json(tmp_path, NAME, CAP, 1) is None
    assert len(_aside(tmp_path, "corrupt")) == 1


def test_version_tuple_accepts_each_listed_version(tmp_path):
    _write(tmp_path, json.dumps({"version": 3}))
    assert read_private_json(tmp_path, NAME, CAP, (1, 3)) == {"version": 3}
    assert [p.name for p in tmp_path.iterdir()] == [NAME]


def test_oversize_file_is_set_aside(tmp_path):
    _write(tmp_path, json.dumps({"version": 1, "pad": "x" * 200}))
    assert read_private_json(tmp_path, NAME, 64, 1) is None
    assert len(_aside(tmp_path, "corrupt")) == 1
    assert not (tmp_path / NAME).exists()


def test_symlink_is_ignored_not_moved(tmp_path):
    target = _write(tmp_path, json.dumps({"version": 1}), "real.json")
    link = tmp_path / NAME
    link.symlink_to(target)
    assert read_private_json(tmp_path, NAME, CAP, 1) is None
    assert link.is_symlink() and target.exists()
    assert aside_files(tmp_path) == []


def test_file_of_another_owner_is_ignored_not_moved(tmp_path, monkeypatch):
    _write(tmp_path, "{broken")
    monkeypatch.setattr(os, "getuid", lambda: os.stat(tmp_path / NAME).st_uid + 1)
    assert read_private_json(tmp_path, NAME, CAP, 1) is None
    assert (tmp_path / NAME).exists()
    assert aside_files(tmp_path) == []


def test_directory_in_place_of_the_file_is_ignored(tmp_path):
    (tmp_path / NAME).mkdir()
    assert read_private_json(tmp_path, NAME, CAP, 1) is None
    assert (tmp_path / NAME).is_dir()


def test_a_file_replaced_since_the_read_is_not_moved(tmp_path):
    path = _write(tmp_path, "{broken")
    seen = os.lstat(path)
    os.replace(_write(tmp_path, json.dumps({"version": 1}), "next.json"), path)
    statefiles._set_aside(path, seen, "corrupt")
    assert json.loads(path.read_text(encoding="utf-8")) == {"version": 1}
    assert aside_files(tmp_path) == []


def test_warning_names_file_and_kind_but_no_content(tmp_path, caplog):
    _write(tmp_path, '{"version": 9, "secret": "do-not-log-me"}')  # pragma: allowlist secret
    with caplog.at_level(logging.WARNING, logger=statefiles.log.name):
        assert read_private_json(tmp_path, NAME, CAP, 1) is None
    text = " ".join(r.getMessage() for r in caplog.records)
    assert NAME in text and "v9" in text and "set aside" in text
    assert "do-not-log-me" not in text


def test_failed_rename_is_logged_and_never_raises(tmp_path, monkeypatch, caplog):
    path = _write(tmp_path, "{broken")

    def refuse(*_args, **_kwargs):
        raise PermissionError("no")

    monkeypatch.setattr(os, "rename", refuse)
    with caplog.at_level(logging.WARNING, logger=statefiles.log.name):
        assert read_private_json(tmp_path, NAME, CAP, 1) is None
    assert path.exists()
    assert any("could not be set aside" in r.getMessage() for r in caplog.records)


def test_two_set_asides_in_the_same_second_get_different_names(tmp_path, monkeypatch):
    monkeypatch.setattr(statefiles.time, "time", lambda: 1_800_000_000.0)
    _write(tmp_path, "{first")
    assert read_private_json(tmp_path, NAME, CAP, 1) is None
    _write(tmp_path, "{second")
    assert read_private_json(tmp_path, NAME, CAP, 1) is None
    texts = sorted(p.read_text(encoding="utf-8") for p in _aside(tmp_path, "corrupt"))
    assert texts == ["{first", "{second"]


def test_only_the_newest_set_aside_files_are_kept(tmp_path, monkeypatch):
    clock = {"now": 1_800_000_000.0}
    monkeypatch.setattr(statefiles.time, "time", lambda: clock["now"])
    for n in range(KEEP_ASIDE + 3):
        clock["now"] += 100
        _write(tmp_path, f"{{broken {n}")
        assert read_private_json(tmp_path, NAME, CAP, 1) is None
    kept = aside_files(tmp_path, NAME)
    assert len(kept) == KEEP_ASIDE
    assert [p.read_text(encoding="utf-8") for _stamp, p in kept] == [f"{{broken {n}" for n in range(3, KEEP_ASIDE + 3)]


def test_pruning_touches_only_the_same_state_file(tmp_path, monkeypatch):
    clock = {"now": 1_800_000_000.0}
    monkeypatch.setattr(statefiles.time, "time", lambda: clock["now"])
    for n in range(KEEP_ASIDE + 2):
        clock["now"] += 10
        _write(tmp_path, f"{{other {n}", "other.json")
        assert read_private_json(tmp_path, "other.json", CAP, 1) is None
    clock["now"] += 10
    _write(tmp_path, "{mine")
    assert read_private_json(tmp_path, NAME, CAP, 1) is None
    assert len(aside_files(tmp_path, "other.json")) == KEEP_ASIDE
    assert len(aside_files(tmp_path, NAME)) == 1


def test_aside_files_lists_every_kind_oldest_first_and_skips_other_names(tmp_path):
    for name in ("a.json.corrupt-30", "a.json.v2-10", "b.json.corrupt-20", "a.json.bak.1", "a.json.corrupt-x", "a.json"):
        (tmp_path / name).write_text("{}", encoding="utf-8")
    assert [(s, p.name) for s, p in aside_files(tmp_path)] == [
        (10, "a.json.v2-10"), (20, "b.json.corrupt-20"), (30, "a.json.corrupt-30")]
    assert [p.name for _s, p in aside_files(tmp_path, "a.json")] == ["a.json.v2-10", "a.json.corrupt-30"]


def test_aside_files_of_a_missing_directory_is_empty(tmp_path):
    assert aside_files(tmp_path / "nope") == []


# --- the callers that opt in: fresh state starts, the damaged file stays as evidence --------------------------

def test_proactive_state_of_another_version_is_kept_beside_the_fresh_state(tmp_path):
    original = json.dumps({"version": 2, "modes": {}, "day": "2026-12-18"})
    _write(tmp_path, original, proactive.STATE_FILE)
    state = proactive._load_state(tmp_path, "2026-12-18")
    assert state["version"] == 1 and state["modes"][proactive.MODE_ON]["sent"] == 0
    [kept] = _aside(tmp_path, "v2", proactive.STATE_FILE)
    assert kept.read_text(encoding="utf-8") == original


def test_proactive_tick_scheduler_sets_a_broken_state_aside(tmp_path):
    from personal_agent import proactive_tick
    config = Config(state_dir=tmp_path, status_dir=tmp_path / "sessions", language="de")
    _write(tmp_path, "{broken", proactive_tick.STATE_FILE)
    assert proactive_tick.ProactiveScheduler(config)._read() == {}
    [kept] = _aside(tmp_path, "corrupt", proactive_tick.STATE_FILE)
    assert kept.read_text(encoding="utf-8") == "{broken"


def test_trash_scheduler_sets_a_broken_state_aside(tmp_path):
    from personal_agent import filepurge
    config = Config(state_dir=tmp_path, status_dir=tmp_path / "sessions", language="de")
    _write(tmp_path, json.dumps({"version": 7}), filepurge.STATE_FILE)
    assert filepurge.TrashScheduler(config)._read() == {}
    assert len(_aside(tmp_path, "v7", filepurge.STATE_FILE)) == 1


def test_watch_sets_a_broken_marker_aside_and_goes_on(tmp_path):
    config = Config(state_dir=tmp_path / "state", status_dir=tmp_path / "sessions", port=8787)
    config.state_dir.mkdir()
    _write(config.state_dir, "{broken", watch.WATCH_FILE)

    class Notifier:
        def targets_for(self, kind):
            return ["ntfy"]

        def send_now(self, kind, build):
            return True

    watch.run_check(config, now=1_800_000_000, notifier=Notifier(), fetch=lambda url: True)
    [kept] = _aside(config.state_dir, "corrupt", watch.WATCH_FILE)
    assert kept.read_text(encoding="utf-8") == "{broken"
