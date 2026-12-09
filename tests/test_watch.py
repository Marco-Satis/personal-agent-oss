"""AOS-PA-06: sign of life from serve and the outside watcher (watch.py, `personal-agent watch check`)."""

import json
import os
import stat
import threading
import time

import pytest

from personal_agent import watch
from personal_agent.backup import create_backup, record_probe
from personal_agent.cli import main
from personal_agent.config import Config
from personal_agent.watch import beat, findings, read_alive, run_check

NOW = time.mktime((2026, 12, 1, 9, 0, 0, 0, 0, -1))


@pytest.fixture(autouse=True)
def no_health_retry(monkeypatch):
    monkeypatch.setattr(watch, "HEALTH_RETRY_S", 0)  # the tests decide about retries themselves


def make_config(tmp_path, **kw):
    kw.setdefault("port", 8787)
    return Config(state_dir=tmp_path / "state", status_dir=tmp_path / "sessions", **kw)


class FakeNotifier:
    def __init__(self, ready=True, deliver=True):
        self.ready, self.deliver, self.sent = ready, deliver, []

    def targets_for(self, kind):
        return ["ntfy"] if self.ready else []

    def send_now(self, kind, build):
        self.sent.append((kind, build("target")))
        return self.deliver


def healthy(tmp_path, config, now=NOW):
    config.state_dir.mkdir(parents=True, exist_ok=True)
    (config.state_dir / "escalation.json").write_text("{}")
    create_backup(config.state_dir, tmp_path / "no-vault", now=now - 3600)
    beat(config.state_dir, now=now - 30)


def test_beat_is_private_and_readable(tmp_path):
    assert beat(tmp_path / "state", now=NOW)
    path = tmp_path / "state" / "run" / "alive.json"
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    alive = read_alive(tmp_path / "state")
    assert alive["time"] == round(NOW) and alive["pid"] == os.getpid()
    path.write_text("{broken")
    assert read_alive(tmp_path / "state") is None


def test_everything_fine_means_no_findings_and_no_notice(tmp_path):
    config = make_config(tmp_path)
    healthy(tmp_path, config)
    urls = []
    assert findings(config, now=NOW, fetch=lambda url: urls.append(url) or True) == []
    assert urls == ["http://127.0.0.1:8787/healthz"]
    notifier = FakeNotifier()
    assert run_check(config, now=NOW, notifier=notifier, fetch=lambda url: True) == (0, None)
    assert notifier.sent == []


def test_each_problem_is_named_without_paths(tmp_path):
    config = make_config(tmp_path, web_enabled=True, web_port=8788)
    healthy(tmp_path, config, now=NOW - 40 * 3600)  # backup 41 h, sign of life 40 h old
    record_probe(config.state_dir / "backups", None, now=NOW, reason="no backup found")
    found = findings(config, now=NOW, fetch=lambda url: False)
    assert [f.key for f in found] == ["health", "web", "alive", "backup", "probe"]
    text = " ".join(f.text for f in found)
    assert "2400 min" in text and "41 h old" in text and str(tmp_path) not in text


def test_a_fresh_install_without_backups_or_beat(tmp_path):
    config = make_config(tmp_path)
    found = findings(config, now=NOW, fetch=lambda url: True)
    assert [(f.key, f.text) for f in found] == [("alive", "no sign of life yet")]  # no backup job: no backup alarm


def test_notices_only_on_change_with_a_reminder_every_six_hours(tmp_path):
    config = make_config(tmp_path)
    healthy(tmp_path, config)
    notifier = FakeNotifier()
    down = lambda url: False  # noqa: E731
    code, text = run_check(config, now=NOW, notifier=notifier, fetch=down)
    assert code == 0 and text == "Personal agent needs a look: not answering on its local port"
    beat(config.state_dir, now=NOW + 270)  # the loop still beats; only the port is down
    assert run_check(config, now=NOW + 300, notifier=notifier, fetch=down) == (0, None)
    assert len(notifier.sent) == 1 and notifier.sent[0][0] == "alert"
    later = NOW + 6 * 3600
    beat(config.state_dir, now=later - 30)
    code, text = run_check(config, now=later, notifier=notifier, fetch=down)
    assert text == "Personal agent, still: not answering on its local port (for 360 min)"
    code, text = run_check(config, now=later + 60, notifier=notifier, fetch=lambda url: True)
    assert text == "Personal agent is fine again (was: local port; 361 min)"
    assert run_check(config, now=later + 120, notifier=notifier, fetch=lambda url: True) == (0, None)
    assert len(notifier.sent) == 3
    saved = json.loads((config.state_dir / "watch.json").read_text())
    assert saved["bad"] == [] and stat.S_IMODE(os.stat(config.state_dir / "watch.json").st_mode) == 0o600


def test_a_new_kind_of_trouble_is_a_change(tmp_path):
    config = make_config(tmp_path)
    healthy(tmp_path, config)
    notifier = FakeNotifier()
    run_check(config, now=NOW, notifier=notifier, fetch=lambda url: False)
    code, text = run_check(config, now=NOW + 600, notifier=notifier, fetch=lambda url: False)  # beat now 10 min old
    assert text == "Personal agent needs a look: not answering on its local port; no sign of life for 10 min"


def test_undelivered_notice_exits_2_and_is_retried(tmp_path):
    config = make_config(tmp_path)
    healthy(tmp_path, config)
    assert run_check(config, now=NOW, notifier=FakeNotifier(ready=False), fetch=lambda url: False)[0] == 2
    assert run_check(config, now=NOW, notifier=FakeNotifier(deliver=False), fetch=lambda url: False)[0] == 2
    assert not (config.state_dir / "watch.json").exists()
    notifier = FakeNotifier()
    assert run_check(config, now=NOW + 300, notifier=notifier, fetch=lambda url: False)[0] == 0
    assert len(notifier.sent) == 1


def test_german_texts(tmp_path):
    config = make_config(tmp_path, language="de")
    healthy(tmp_path, config)
    _, text = run_check(config, now=NOW, notifier=FakeNotifier(), fetch=lambda url: False)
    assert text == "Personal Agent braucht einen Blick: antwortet nicht auf seinem lokalen Port"


def test_the_session_watch_loop_beats(tmp_path):
    from personal_agent.server import _watch_loop

    config = make_config(tmp_path)

    class Agent:
        def __init__(self):
            self.config, self.rounds, self.notes = config, 0, ()

        def check_waiting_sessions(self):
            self.rounds += 1
            if self.rounds == 1:
                raise RuntimeError("one bad round")  # the beat still follows

    agent, stop = Agent(), threading.Event()
    thread = threading.Thread(target=_watch_loop, args=(agent, stop, 0.05), daemon=True)
    thread.start()
    deadline = time.monotonic() + 5
    while agent.rounds < 2 and time.monotonic() < deadline:
        time.sleep(0.02)
    stop.set()
    thread.join(2)
    assert agent.rounds >= 2 and read_alive(config.state_dir) is not None


def test_cli_watch_without_a_channel_says_so(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PA_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("PA_PORT", "9")  # nothing listens there
    for key in ("PA_NTFY_URL", "PA_NTFY_TOKEN", "PA_DISCORD_WEBHOOK", "PA_TELEGRAM_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    assert main(["watch", "check", "--alive-max-s", "60"]) == 2
    out = capsys.readouterr().out
    assert out.startswith("watch: notice NOT delivered") and "local port" in out


def test_a_port_that_answers_on_the_second_try_is_no_alarm(tmp_path, monkeypatch):
    """A restart of serve that falls on a watch round must not send "needs a look" (02.12.2026, 08:31)."""
    monkeypatch.setattr(watch, "HEALTH_RETRY_S", 10.0)
    config = make_config(tmp_path)
    beat(config.state_dir, now=NOW)
    answers, waits = iter([False, True]), []
    assert findings(config, now=NOW, fetch=lambda url: next(answers), sleep=waits.append) == []
    assert waits == [10.0]
    assert [f.key for f in findings(config, now=NOW, fetch=lambda url: False, sleep=waits.append)] == ["health"]


def test_two_silent_ports_share_one_wait(tmp_path, monkeypatch):
    """Review 02.12.2026: both ports first, one wait, then only the silent ones again (unit limit 60 s)."""
    monkeypatch.setattr(watch, "HEALTH_RETRY_S", 10.0)
    config = make_config(tmp_path, web_enabled=True, web_port=8788, web_origin="https://agent.example")
    beat(config.state_dir, now=NOW)
    asked, waits = [], []
    found = findings(config, now=NOW, fetch=lambda url: asked.append(url) or False, sleep=waits.append)
    assert waits == [10.0] and len(asked) == 4 and [f.key for f in found] == ["health", "web"]
    asked.clear()
    found = findings(config, now=NOW, fetch=lambda url: asked.append(url) or "8788" not in url, sleep=waits.append)
    assert [f.key for f in found] == ["web"] and len(asked) == 3  # the answering port is not asked again
