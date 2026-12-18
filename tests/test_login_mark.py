"""O-02: a refused Claude login of a background turn becomes a mark the watcher turns into one notice."""

import json
import os
import stat
import time
from pathlib import Path

import pytest

from personal_agent import quota, watch
from personal_agent.bridge import BridgeConfig, TurnResult
from personal_agent.config import Config
from personal_agent.quota import QuotaGuard, is_auth_failure, note_login, read_login
from personal_agent.router import guarded_send
from personal_agent.spend import SpendGuard
from personal_agent.watch import beat, findings, run_check

NOW = time.mktime((2026, 12, 18, 9, 0, 0, 0, 0, -1))
REFUSED = "Not logged in · Please run /login"


@pytest.fixture(autouse=True)
def no_leaks(monkeypatch):
    monkeypatch.setattr(watch, "HEALTH_RETRY_S", 0)
    monkeypatch.setattr(watch, "_TICKS", {})


class Clock:
    def __init__(self, now=NOW):
        self.now = now

    def __call__(self):
        return self.now


class Session:
    """Stand-in for ClaudeSession: replays one result after the other."""

    def __init__(self, *results):
        self.results = list(results)
        self.config = BridgeConfig(workdir=Path("/w"), config_dir=Path("/c"))

    def send(self, text, on_event=None):
        item = self.results.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def turn(text="ok", *, error=False, subtype="success", cost=0.0):
    return TurnResult(text, "sid", error, subtype, [], cost, None)


def refused(text=REFUSED):
    return turn(text, error=True, subtype="error_during_execution")


def mark_path(state):
    return state / "run" / quota.LOGIN_FILE


def quota_guard(state, clock):
    state.mkdir(parents=True, exist_ok=True)
    return QuotaGuard(0.9, state / "quota.json", clock=clock)


# --- the classification -------------------------------------------------------------------------------------------

@pytest.mark.parametrize("text", [
    "Not logged in · Please run /login",
    "Invalid API key · Please run /login",
    "OAuth token has expired. Please obtain a new token or refresh your existing token.",
    "API Error: 401 {\"type\":\"error\",\"error\":{\"type\":\"authentication_error\"}}",
    "Failed to authenticate. API Error: 401",
])
def test_the_known_login_failures_are_recognised(text):
    assert is_auth_failure(text)


@pytest.mark.parametrize("text", [
    "", None, 5, "Reached max turns (40)", "You've hit your limit · resets 5pm", "tool failed: permission denied",
    "the user asked how to log in to the shop",  # no marker of its own
])
def test_other_text_is_no_login_failure(text):
    assert not is_auth_failure(text)


# --- the mark -----------------------------------------------------------------------------------------------------

def test_a_refused_login_writes_a_private_mark_and_keeps_since_on_repeat(tmp_path):
    state, clock = tmp_path / "state", Clock()
    guard = quota_guard(state, clock)
    assert guarded_send(Session(refused(), refused()), "hi", guard).is_error
    assert stat.S_IMODE(os.stat(mark_path(state)).st_mode) == 0o600
    assert read_login(state) == {"since": NOW, "last": NOW}
    clock.now = NOW + 7200
    guarded_send(Session(refused()), "hi", guard)
    assert read_login(state) == {"since": NOW, "last": NOW + 7200}  # since stays, last moves


def test_the_next_turn_that_goes_through_removes_the_mark(tmp_path):
    state, clock = tmp_path / "state", Clock()
    guard = quota_guard(state, clock)
    guarded_send(Session(refused(), turn()), "hi", guard)
    assert read_login(state) is not None
    guarded_send(Session(turn()), "hi", guard)
    assert read_login(state) is None and not os.path.lexists(mark_path(state))


@pytest.mark.parametrize("result", [
    turn("Reached max turns (40)", error=True, subtype="error_max_turns"),
    turn("You've hit your limit · resets 5pm", error=True, subtype="error_during_execution"),
    turn("something else broke", error=True, subtype="error_during_execution"),
])
def test_other_errors_neither_set_nor_clear_the_mark(tmp_path, result):
    state, clock = tmp_path / "state", Clock()
    guard = quota_guard(state, clock)
    guarded_send(Session(refused()), "hi", guard)
    before = read_login(state)
    guarded_send(Session(result), "hi", guard)
    assert read_login(state) == before  # an error that says nothing about the login proves nothing either way
    other = tmp_path / "other"
    guarded_send(Session(result), "hi", quota_guard(other, clock))
    assert read_login(other) is None


def test_a_successful_turn_whose_text_mentions_a_login_sets_nothing(tmp_path):
    state = tmp_path / "state"
    guarded_send(Session(turn("Not logged in · Please run /login")), "hi", quota_guard(state, Clock()))
    assert read_login(state) is None  # only an error result counts


def test_an_aborted_turn_leaves_the_mark_alone(tmp_path):
    state, clock = tmp_path / "state", Clock()
    guard = quota_guard(state, clock)
    guarded_send(Session(refused()), "hi", guard)
    with pytest.raises(RuntimeError):
        guarded_send(Session(RuntimeError("boom")), "hi", guard)
    assert read_login(state) == {"since": NOW, "last": NOW}


def test_the_spend_guard_of_the_api_mode_marks_too(tmp_path):
    state, clock = tmp_path / "state", Clock()
    state.mkdir()
    guard = SpendGuard(3.0, 40.0, state, clock=clock)
    session = Session(refused(), turn(cost=0.01))
    session.config = BridgeConfig(workdir=Path("/w"), config_dir=Path("/c"), api_key="k")
    guarded_send(session, "hi", guard)
    assert read_login(state)["since"] == NOW
    guarded_send(session, "hi", guard)
    assert read_login(state) is None


QUOTA_INFO = {"status": "allowed", "unifiedWindows": {"five_hour": {"utilization": 0.4}}}


def test_quota_json_is_written_private_flushed_and_without_a_fixed_temp_name(tmp_path, monkeypatch):
    """O-16: a power cut must not leave an empty quota.json (it reads as "no data" = allowed)."""
    synced = []
    real_fsync = os.fsync
    monkeypatch.setattr(os, "fsync", lambda fd: (synced.append(fd), real_fsync(fd))[1])
    state = tmp_path / "state"
    guard = quota_guard(state, Clock())
    guard.observe(QUOTA_INFO)
    path = state / "quota.json"
    assert len(synced) == 1
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert sorted(p.name for p in state.iterdir()) == ["quota.json"]
    assert json.loads(path.read_text(encoding="utf-8"))["observed_at"] == NOW
    reread = QuotaGuard(0.9, path, clock=Clock())  # a second process reads it back
    assert reread._data["windows"]["five_hour"]["utilization"] == 0.4


def test_quota_save_creates_the_folder_and_a_failed_write_keeps_the_memory_state(tmp_path, monkeypatch, caplog):
    path = tmp_path / "new" / "state" / "quota.json"
    guard = QuotaGuard(0.9, path, clock=Clock())
    guard.observe(QUOTA_INFO)
    assert path.exists()
    before = path.read_text(encoding="utf-8")

    def broken(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(os, "fsync", broken)
    guard.observe({"status": "allowed", "unifiedWindows": {"five_hour": {"utilization": 0.8}}})
    assert path.read_text(encoding="utf-8") == before  # the old file stays whole
    assert sorted(p.name for p in path.parent.iterdir()) == ["quota.json"]
    assert "quota usage is memory-only" in caplog.text
    assert guard._data["windows"]["five_hour"]["utilization"] == 0.8  # memory has the newer reading


def test_a_guard_without_a_state_file_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    guard = QuotaGuard(0.9, None, clock=Clock())
    assert guarded_send(Session(refused()), "hi", guard).is_error
    assert list(tmp_path.iterdir()) == []


def test_note_login_without_a_directory_or_with_a_broken_one_never_raises(tmp_path):
    note_login(None, refused())
    blocker = tmp_path / "state"
    blocker.write_text("a file where the directory should be")
    note_login(blocker, refused(), NOW)  # run/ cannot be created: logged, not raised
    assert read_login(blocker) is None


@pytest.mark.parametrize("content", [
    "{broken", "[]", json.dumps({"version": 2, "state": "expired", "since": NOW}),
    json.dumps({"version": 1, "state": "fine", "since": NOW}),
    json.dumps({"version": 1, "state": "expired", "since": "yesterday"}),
    json.dumps({"version": 1, "state": "expired", "since": -5}),
])
def test_a_broken_or_foreign_mark_is_no_mark(tmp_path, content):
    (tmp_path / "run").mkdir()
    mark_path(tmp_path).write_text(content)
    assert read_login(tmp_path) is None


# --- the watcher --------------------------------------------------------------------------------------------------

def make_config(tmp_path, **kw):
    return Config(state_dir=tmp_path / "state", status_dir=tmp_path / "sessions", port=8787, **kw)


class Notifier:
    def __init__(self):
        self.sent = []

    def targets_for(self, kind):
        return ["ntfy"]

    def send_now(self, kind, build):
        self.sent.append((kind, build("target")))
        return True


def healthy(tmp_path, config, now=NOW):
    from personal_agent.backup import create_backup

    config.state_dir.mkdir(parents=True, exist_ok=True)
    (config.state_dir / "escalation.json").write_text("{}")
    create_backup(config.state_dir, tmp_path / "no-vault", now=now - 3600)
    beat(config.state_dir, now=now - 30)


def mark_login(config, since, last=None):
    note = refused()
    note_login(config.state_dir, note, since)
    if last is not None:
        note_login(config.state_dir, note, last)


def test_without_a_mark_the_watcher_names_no_login_trouble(tmp_path):
    config = make_config(tmp_path)
    healthy(tmp_path, config)
    assert [f.key for f in findings(config, now=NOW, fetch=lambda url: True)] == []


def test_a_mark_is_one_finding_with_a_fixed_text_and_an_age(tmp_path):
    config = make_config(tmp_path)
    healthy(tmp_path, config)
    mark_login(config, NOW - 90 * 60)
    found = findings(config, now=NOW, fetch=lambda url: True)
    assert [f.key for f in found] == ["login"] and "login" in watch.ORDER
    assert found[0].text == ("Claude login refused for 90 min: background tasks, briefs and chat fail until it is "
                             "renewed")
    mark_path(config.state_dir).unlink()  # a repeat keeps the first `since`, so start over for the longer age
    mark_login(config, NOW - 5 * 3600)
    assert "refused for 5 h:" in findings(config, now=NOW, fetch=lambda url: True)[0].text


def test_the_text_never_carries_the_error_text_or_a_path(tmp_path):
    config = make_config(tmp_path, language="de")
    healthy(tmp_path, config)
    note_login(config.state_dir, refused(f"Not logged in · see {tmp_path}/secret/token"), NOW - 600)
    text = findings(config, now=NOW, fetch=lambda url: True)[0].text
    assert text.startswith("Claude-Login seit 10 min abgelehnt") and str(tmp_path) not in text
    assert "secret" not in text and "Please run" not in text


def test_the_finding_sorts_after_the_beat_and_before_the_backup(tmp_path):
    config = make_config(tmp_path)
    healthy(tmp_path, config, now=NOW - 40 * 3600)
    mark_login(config, NOW - 3600)
    found = findings(config, now=NOW, fetch=lambda url: True)
    assert [f.key for f in found] == ["alive", "login", "backup"]


def test_one_notice_a_reminder_and_the_return_is_announced(tmp_path):
    config = make_config(tmp_path)
    healthy(tmp_path, config)
    mark_login(config, NOW - 600)
    notifier = Notifier()
    code, text = run_check(config, now=NOW, notifier=notifier, fetch=lambda url: True)
    assert code == 0 and text.startswith("Personal agent needs a look: Claude login refused for 10 min")
    beat(config.state_dir, now=NOW + 290)
    assert run_check(config, now=NOW + 300, notifier=notifier, fetch=lambda url: True) == (0, None)
    assert len(notifier.sent) == 1 and notifier.sent[0][0] == "alert"
    # the login is renewed: the next turn that goes through removes the mark
    note_login(config.state_dir, turn(), NOW + 600)
    beat(config.state_dir, now=NOW + 3570)
    code, text = run_check(config, now=NOW + 3600, notifier=notifier, fetch=lambda url: True)
    assert text == "Personal agent is fine again (was: Claude login; 60 min)"
    assert len(notifier.sent) == 2
