"""K1: one snapshot of numbers a day per instance (metrics.py, `personal-agent metrics`)."""

import json
import os
import stat
import subprocess
import sys
import time

import pytest

from personal_agent import metrics
from personal_agent.cli import main
from personal_agent.config import Config
from personal_agent.metrics import read_metrics, record_daily, snapshot

NOON = time.mktime((2026, 12, 15, 13, 0, 0, 0, 0, -1))
DAY = 86400


@pytest.fixture(autouse=True)
def fresh_cache():
    metrics._last_day.clear()


def make_config(tmp_path, **kw):
    return Config(state_dir=tmp_path / "state", status_dir=tmp_path / "sessions", **kw)


def test_reads_only_status_and_stat_of_a_process(monkeypatch):
    opened = []
    real = metrics.Path.read_text

    def spy(self, *a, **k):
        opened.append(str(self))
        return real(self, *a, **k)

    monkeypatch.setattr(metrics.Path, "read_text", spy)
    assert metrics.process_rss_kb(os.getpid()) > 0
    assert metrics.process_cpu_s(os.getpid()) >= 0
    assert sorted(opened) == sorted([f"/proc/{os.getpid()}/status", f"/proc/{os.getpid()}/stat"])
    assert not any("environ" in p or "cmdline" in p for p in opened)


def test_cpu_parsing_survives_a_name_with_brackets_and_spaces(monkeypatch):
    line = "123 (my (odd) name) S " + " ".join(["1"] * 10) + " 250 150 " + " ".join(["0"] * 20)
    monkeypatch.setattr(metrics.Path, "read_text", lambda self, *a, **k: line)
    monkeypatch.setattr(metrics.os, "sysconf", lambda name: 100)
    assert metrics.process_cpu_s(123) == 4.0  # (250 + 150) ticks / 100


def test_dead_pid_gives_none():
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    assert metrics.process_rss_kb(child.pid) is None
    assert metrics.process_cpu_s(child.pid) is None


def test_snapshot_holds_numbers_and_never_contents(tmp_path):
    config = make_config(tmp_path, instance="studio")
    state = config.state_dir
    state.mkdir()
    (state / "notes.txt").write_bytes(b"x" * 1500)
    (state / "sub").mkdir()
    (state / "sub" / "a.bin").write_bytes(b"y" * 500)
    (state / "spend.json").write_text(json.dumps({"version": 1, "day": time.strftime("%Y-%m-%d", time.localtime(NOON)),
                                                  "day_usd": 1.25, "month": time.strftime("%Y-%m", time.localtime(NOON)),
                                                  "month_usd": 9.5, "warned": []}))
    os.chmod(state / "spend.json", 0o600)
    (state / "mail-poll.json").write_text(json.dumps({"version": 1, "inbox": {"a": {"uidvalidity": 1, "uidnext": 2}},
                                                      "paused": {"b": "stamp"}}))
    os.chmod(state / "mail-poll.json", 0o600)
    snap = snapshot(config, now=NOON)
    assert snap["instance"] == "studio" and snap["day"] == "2026-12-15"
    assert snap["state_bytes"] >= 2000
    assert snap["cost_day_usd"] == 1.25 and snap["cost_month_usd"] == 9.5
    assert snap["mail_accounts"] == 1 and snap["mail_paused"] == 1
    assert snap["serve_rss_kb"] > 0 and snap["mail_worker_rss_kb"] is None
    assert all(isinstance(v, (int, float, str)) or v is None for v in snap.values())
    assert "xxx" not in json.dumps(snap) and "stamp" not in json.dumps(snap)


def test_spend_of_an_old_day_counts_as_zero_and_no_ledger_as_none(tmp_path):
    config = make_config(tmp_path)
    config.state_dir.mkdir()
    assert snapshot(config, now=NOON)["cost_day_usd"] is None
    (config.state_dir / "spend.json").write_text(json.dumps({"version": 1, "day": "2020-01-01", "day_usd": 3.0,
                                                             "month": "2020-01", "month_usd": 7.0}))
    os.chmod(config.state_dir / "spend.json", 0o600)
    snap = snapshot(config, now=NOON)
    assert snap["cost_day_usd"] == 0.0 and snap["cost_month_usd"] == 0.0


def test_symlinks_are_not_followed_when_counting(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "big").write_bytes(b"z" * 100000)
    os.symlink(outside, state / "link")
    os.symlink(outside / "big", state / "flink")
    (state / "own").write_bytes(b"1" * 10)
    assert metrics.tree_bytes(state) == 10
    assert metrics.tree_bytes(tmp_path / "missing") is None


def test_one_line_a_day_private_and_not_before_midday(tmp_path):
    config = make_config(tmp_path)
    morning = NOON - 4 * 3600
    assert record_daily(config, now=morning) is False
    assert read_metrics(config.state_dir) == []
    assert record_daily(config, now=NOON) is True
    assert record_daily(config, now=NOON + 600) is False  # same day, from memory
    metrics._last_day.clear()
    assert record_daily(config, now=NOON + 900) is False  # same day, from the file (a restart)
    assert len(read_metrics(config.state_dir)) == 1
    assert record_daily(config, now=NOON + DAY) is True
    path = config.state_dir / "metrics.jsonl"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert len(path.read_text().splitlines()) == 2


def test_the_file_keeps_only_the_newest_400_lines(tmp_path):
    config = make_config(tmp_path)
    for i in range(405):
        assert record_daily(config, now=NOON + i * DAY)
    entries = read_metrics(config.state_dir)
    assert len(entries) == 400
    assert len((config.state_dir / "metrics.jsonl").read_text().splitlines()) == 400
    assert entries[-1]["ts"] == round(NOON + 404 * DAY)


def test_broken_and_foreign_lines_are_skipped_and_cleaned(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    good = {"ts": 100, "day": "2026-12-01", "instance": "a", "serve_rss_kb": 5, "evil": "<script>", "state_bytes": True}
    lines = ["not json", json.dumps({"no": "ts"}), json.dumps([1]), "x" * 5000, json.dumps(good),
             json.dumps({"ts": 200, "day": "<b>", "instance": "../etc"})]
    (state / "metrics.jsonl").write_text("\n".join(lines) + "\n")
    entries = read_metrics(state)
    assert [e["ts"] for e in entries] == [100, 200]
    assert "evil" not in entries[0] and entries[0]["state_bytes"] is None  # a bool is no number
    assert entries[1]["day"] == "" and entries[1]["instance"] == ""


def test_a_non_finite_timestamp_line_is_skipped_not_fatal(tmp_path):
    """K-06 (19.12.2026): json.loads accepts Infinity and NaN; int(inf) raised OverflowError out of read_metrics."""
    state = tmp_path / "state"
    state.mkdir()
    lines = ['{"ts": Infinity}', '{"ts": -Infinity}', '{"ts": NaN}', '{"ts": 1e300}', json.dumps({"ts": 300})]
    (state / "metrics.jsonl").write_text("\n".join(lines) + "\n")
    assert [e["ts"] for e in read_metrics(state)] == [300]


def test_a_failing_snapshot_never_raises(tmp_path, monkeypatch):
    config = make_config(tmp_path)
    monkeypatch.setattr(metrics, "snapshot", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    assert record_daily(config, now=NOON) is False


def test_cli_metrics_text_and_json(tmp_path, monkeypatch, capsys):
    config = make_config(tmp_path, instance="studio")
    state = config.state_dir
    monkeypatch.setenv("PA_STATE_DIR", str(state))
    monkeypatch.setenv("PA_INSTANCE", "studio")
    assert main(["metrics"]) == 0
    assert "no measurements yet" in capsys.readouterr().out
    record_daily(config, now=NOON)
    record_daily(config, now=NOON + DAY)
    assert main(["metrics"]) == 0
    out = capsys.readouterr().out
    assert "latest:" in out and "history" in out and "[studio]" in out and "serve_rss_kb=" in out
    assert main(["metrics", "--json", "--last", "1"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert len(data["history"]) == 1 and data["latest"]["instance"] == "studio"


def test_the_session_watch_loop_takes_the_snapshot(tmp_path, monkeypatch):
    import threading

    from personal_agent import server

    config = make_config(tmp_path)
    monkeypatch.setattr(metrics, "SNAPSHOT_HOUR", 0)  # any time of day counts

    class Agent:
        def __init__(self, config):
            self.config, self.notes = config, []

        def check_waiting_sessions(self):
            pass

    stop = threading.Event()
    thread = threading.Thread(target=server._watch_loop, args=(Agent(config), stop, 0.05), daemon=True)
    thread.start()
    deadline = time.time() + 5
    while not read_metrics(config.state_dir) and time.time() < deadline:
        time.sleep(0.05)
    stop.set()
    thread.join(5)
    assert len(read_metrics(config.state_dir)) == 1
