"""Proactive agent P0b: `personal-agent proactive status` and `status_summary` only read, and show no notice text."""

import hashlib
import json
import os
import stat
from datetime import datetime, timedelta

import pytest

from personal_agent import cli, proactive
from personal_agent.config import Config
from personal_agent.proactive import Decision, ProactiveConfig
from personal_agent.statefiles import write_private_json

NOW = datetime(2026, 12, 19, 12, 0, 0).astimezone()
TEXT = "4 mails wait since 2 days"


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    for name in ("PA_PROACTIVE", "PA_PROACTIVE_DAILY_LIMIT", "PA_PROACTIVE_QUIET"):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def _journal(tmp_path, when, decision="sent", reason="ok", rule="mail.waiting", key="a"):
    proactive.append_journal(tmp_path, when, Decision(rule, "M", decision, reason, key))


def _run(tmp_path, *argv):
    config = Config(state_dir=tmp_path, status_dir=tmp_path / "s")
    args = cli.build_parser().parse_args(["proactive", "status", *argv])
    return cli._cmd_proactive(config, args)


def _snapshot(directory):
    out = {}
    for name in sorted(os.listdir(directory)):
        path = directory / name
        if path.is_file():
            out[name] = (path.stat().st_mtime_ns, hashlib.sha256(path.read_bytes()).hexdigest())
    return out


# --- status_summary ------------------------------------------------------------------------------------------------

def test_an_empty_state_gives_the_defaults(tmp_path):
    summary = proactive.status_summary(tmp_path, NOW)
    assert summary == {"mode": "idle (PA_PROACTIVE not set)", "daily_limit": 5, "quiet": "23-07", "sent_today": {"dry": 0, "on": 0},
                       "last_24h": {}, "journal_lines": 0, "paused": [], "held_back_waiting": 0, "newest": []}


def test_the_given_config_wins_and_quiet_off_is_none(tmp_path):
    summary = proactive.status_summary(tmp_path, NOW, ProactiveConfig("on", 3, None))
    assert (summary["mode"], summary["daily_limit"], summary["quiet"]) == ("on", 3, None)


def test_the_environment_sets_the_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("PA_PROACTIVE", "on")
    monkeypatch.setenv("PA_PROACTIVE_DAILY_LIMIT", "7")
    summary = proactive.status_summary(tmp_path, NOW)
    assert (summary["mode"], summary["daily_limit"]) == ("on", 7)


@pytest.mark.parametrize("value,mode", [
    ("dry", "dry"), ("OFF", "off"), ("on", "on"), ("", "idle (PA_PROACTIVE not set)"),
    ("yes", "idle (PA_PROACTIVE is not off, dry or on)")])
def test_the_mode_says_what_the_clock_does(tmp_path, monkeypatch, value, mode):
    monkeypatch.setenv("PA_PROACTIVE", value)
    assert proactive.status_summary(tmp_path, NOW)["mode"] == mode


def test_the_tally_counts_only_the_last_24_hours(tmp_path):
    _journal(tmp_path, NOW - timedelta(hours=2), "sent")
    _journal(tmp_path, NOW - timedelta(hours=3), "sent", key="b")
    _journal(tmp_path, NOW - timedelta(hours=5), "collected", "daily_limit", key="c")
    _journal(tmp_path, NOW - timedelta(hours=30), "sent", key="old")
    summary = proactive.status_summary(tmp_path, NOW)
    assert summary["last_24h"] == {"sent": 2, "collected": 1}
    assert summary["journal_lines"] == 4


def test_the_newest_lines_are_capped_and_hold_no_content(tmp_path):
    for i in range(30):
        _journal(tmp_path, NOW - timedelta(minutes=30 - i), key=f"k{i}")
    summary = proactive.status_summary(tmp_path, NOW, last=5)
    assert [row["key"] for row in summary["newest"]] == ["k25", "k26", "k27", "k28", "k29"]
    assert set(summary["newest"][0]) == {"t", "rule", "class", "decision", "reason", "key"}
    assert len(proactive.status_summary(tmp_path, NOW, last=10_000)["newest"]) == 30
    assert len(proactive.status_summary(tmp_path, NOW, last=0)["newest"]) == 1


def test_sent_today_comes_from_the_state_of_today_only(tmp_path):
    write_private_json(tmp_path, proactive.STATE_FILE, {
        "version": 1, "day": NOW.date().isoformat(),
        "modes": {"dry": {"sent": 2}, "on": {"sent": 4}}})
    assert proactive.status_summary(tmp_path, NOW)["sent_today"] == {"dry": 2, "on": 4}
    write_private_json(tmp_path, proactive.STATE_FILE, {
        "version": 1, "day": (NOW - timedelta(days=1)).date().isoformat(),
        "modes": {"dry": {"sent": 2}, "on": {"sent": 4}}})
    assert proactive.status_summary(tmp_path, NOW)["sent_today"] == {"dry": 0, "on": 0}


def test_only_active_pauses_are_listed(tmp_path):
    ts = NOW.timestamp()
    assert write_private_json(tmp_path, proactive.PAUSED_FILE, {"version": 1, "rules": {
        "mail.waiting": {"since": ts - 86400, "until": ts + 3600, "accepted": 1, "ignored": 6},
        "focus.overdue": {"since": ts - 90000, "until": ts - 10, "accepted": 0, "ignored": 5},
        "broken": {"until": "tomorrow"},
        "flag": {"until": True}}})
    paused = proactive.status_summary(tmp_path, NOW)["paused"]
    assert [item["rule"] for item in paused] == ["mail.waiting"]
    assert (paused[0]["accepted"], paused[0]["ignored"]) == (1, 6)
    assert datetime.fromisoformat(paused[0]["until"]).timestamp() == pytest.approx(ts + 3600, abs=1)


def test_held_back_texts_are_counted_never_shown(tmp_path):
    assert proactive.collect_text(tmp_path, NOW.timestamp() - 60, "mail.waiting", "a", "daily_limit", TEXT)
    summary = proactive.status_summary(tmp_path, NOW)
    assert summary["held_back_waiting"] == 1
    assert TEXT not in json.dumps(summary)


def test_the_view_writes_nothing_and_sets_nothing_aside(tmp_path):
    _journal(tmp_path, NOW - timedelta(hours=1))
    proactive.collect_text(tmp_path, NOW.timestamp() - 60, "mail.waiting", "a", "daily_limit", TEXT)
    (tmp_path / proactive.STATE_FILE).write_text("{not json", encoding="utf-8")
    (tmp_path / proactive.PAUSED_FILE).write_text("[1, 2", encoding="utf-8")
    before = _snapshot(tmp_path)
    summary = proactive.status_summary(tmp_path, NOW)
    assert _snapshot(tmp_path) == before
    assert (summary["sent_today"], summary["paused"], summary["held_back_waiting"]) == ({"dry": 0, "on": 0}, [], 1)


def test_an_unreadable_collected_file_is_not_set_aside_by_the_view(tmp_path):
    (tmp_path / proactive.COLLECTED_FILE).write_text("{not json", encoding="utf-8")
    before = _snapshot(tmp_path)
    assert proactive.status_summary(tmp_path, NOW)["held_back_waiting"] == 0
    assert _snapshot(tmp_path) == before
    assert sorted(os.listdir(tmp_path)) == [proactive.COLLECTED_FILE]


# --- the command ---------------------------------------------------------------------------------------------------

def test_the_command_prints_the_overview(tmp_path, capsys):
    _journal(tmp_path, datetime.now().astimezone() - timedelta(hours=1), "collected", "daily_limit", key="z9")
    assert _run(tmp_path) == 0
    out = capsys.readouterr().out
    assert "mode: idle (PA_PROACTIVE not set)  daily limit: 5  quiet hours: 23-07" in out
    assert "counted today: dry 0, on 0" in out
    assert "last 24 h: collected 1" in out
    assert "held back for the next brief: 0" in out
    assert "mail.waiting  M  collected  daily_limit  z9" in out


def test_the_command_says_nothing_when_nothing_happened(tmp_path, capsys):
    assert _run(tmp_path) == 0
    out = capsys.readouterr().out
    assert "last 24 h: nothing" in out and "journal lines: 0" in out


def test_the_json_output_is_the_summary(tmp_path, capsys):
    _journal(tmp_path, datetime.now().astimezone() - timedelta(minutes=5))
    assert _run(tmp_path, "--json", "--last", "3") == 0
    data = json.loads(capsys.readouterr().out)
    assert data["mode"] == "idle (PA_PROACTIVE not set)" and data["journal_lines"] == 1 and len(data["newest"]) == 1


def test_no_file_is_created_or_changed_by_the_command(tmp_path, capsys):
    _journal(tmp_path, datetime.now().astimezone() - timedelta(minutes=5))
    before = _snapshot(tmp_path)
    assert _run(tmp_path) == 0 and _run(tmp_path, "--json") == 0
    capsys.readouterr()
    assert _snapshot(tmp_path) == before


def test_the_journal_stays_private(tmp_path):
    _journal(tmp_path, NOW)
    assert stat.S_IMODE((tmp_path / proactive.JOURNAL_FILE).stat().st_mode) == 0o600
    proactive.status_summary(tmp_path, NOW)
    assert stat.S_IMODE((tmp_path / proactive.JOURNAL_FILE).stat().st_mode) == 0o600
