"""AOS-PA-06: sign of life from serve and the outside watcher (watch.py, `personal-agent watch check`)."""

import json
import os
import socket
import stat
import threading
import time

import pytest

from personal_agent import watch
from personal_agent.backup import create_backup, list_backups, record_created, record_probe
from personal_agent.cli import main
from personal_agent.config import Config
from personal_agent.statefiles import read_private_json
from personal_agent.watch import beat, findings, read_alive, run_check

NOW = time.mktime((2026, 12, 1, 9, 0, 0, 0, 0, -1))


@pytest.fixture(autouse=True)
def no_health_retry(monkeypatch, tmp_path):
    monkeypatch.setattr(watch, "HEALTH_RETRY_S", 0)  # the tests decide about retries themselves
    monkeypatch.setattr(watch, "_TICKS", {})  # the thread marks live in the process: no leak between tests
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "runtime"))  # never the real one; missing unless a test makes it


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


def test_a_sent_notice_leaves_one_observed_journal_line_and_none_for_the_roadmap(tmp_path, monkeypatch):
    # P0b: the watcher is journaled once when its notice went out; the roadmap has no timer of its own
    from personal_agent import proactive

    monkeypatch.delenv("PA_PROACTIVE", raising=False)
    config = make_config(tmp_path)
    healthy(tmp_path, config)
    notifier = FakeNotifier()
    code, text = run_check(config, now=NOW, notifier=notifier, fetch=lambda url: False)
    assert code == 0 and text and len(notifier.sent) == 1
    lines = proactive.read_journal(config.state_dir)
    assert [(x["rule"], x["decision"]) for x in lines] == [("existing.watch", "observed")]
    assert "existing.roadmap" not in json.dumps(lines)
    assert run_check(config, now=NOW + 60, notifier=notifier, fetch=lambda url: False) == (0, None)  # same state: quiet
    assert len(proactive.read_journal(config.state_dir)) == 1


def test_a_failed_notice_and_the_off_mode_leave_no_observed_line(tmp_path, monkeypatch):
    from personal_agent import proactive

    config = make_config(tmp_path)
    healthy(tmp_path, config)
    monkeypatch.delenv("PA_PROACTIVE", raising=False)
    assert run_check(config, now=NOW, notifier=FakeNotifier(deliver=False), fetch=lambda url: False)[0] == 2
    assert proactive.read_journal(config.state_dir) == []  # nothing went out: nothing observed
    monkeypatch.setenv("PA_PROACTIVE", "off")
    assert run_check(config, now=NOW, notifier=FakeNotifier(), fetch=lambda url: False)[0] == 0
    assert proactive.read_journal(config.state_dir) == []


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


# --- C4-16: jobs that silently stopped (brief, rhythm updates, daily metrics line) ---------------------------------


def mark_brief(config, at):
    from personal_agent.brief import save_state

    config.state_dir.mkdir(parents=True, exist_ok=True)
    assert save_state(config, {"date": "2026-11-30", "status": "sent", "attempts": 1, "last_attempt_at": at,
                               "last_brief_at": at, "sent_by": "schedule"})


def mark_rhythm(config, **slots):
    from personal_agent.statefiles import write_private_json

    config.state_dir.mkdir(parents=True, exist_ok=True)
    sent = {slot: {"key": f"{slot}:2026-11-30", "at": at} for slot, at in slots.items()}
    assert write_private_json(config.state_dir, "rhythm.json", {"version": 1, "sent": sent}, prefix=".rhythm-")


def mark_metrics(config, at):
    config.state_dir.mkdir(parents=True, exist_ok=True)
    line = json.dumps({"ts": int(at), "day": "2026-11-29", "instance": "default"})
    (config.state_dir / "metrics.jsonl").write_text(line + "\n")


def keys(config, now=NOW):
    return [f.key for f in findings(config, now=now, fetch=lambda url: True)]


def test_a_brief_that_stopped_is_named_once_it_has_run(tmp_path):
    config = make_config(tmp_path, brief_time=(7, 45))
    healthy(tmp_path, config)
    assert keys(config) == []  # switched on, but no brief yet: a fresh install is no trouble
    mark_brief(config, NOW - 20 * 3600)
    assert keys(config) == []
    mark_brief(config, NOW - 40 * 3600)
    found = findings(config, now=NOW, fetch=lambda url: True)
    assert [(f.key, f.text) for f in found] == [("brief", "last brief is 40 h old")]
    mark_brief(config, NOW - 5 * 86400)
    assert findings(config, now=NOW, fetch=lambda url: True)[0].text == "last brief is 5 days old"


def test_a_brief_that_is_switched_off_or_unreadable_is_no_trouble(tmp_path):
    off = make_config(tmp_path)
    healthy(tmp_path, off)
    mark_brief(off, NOW - 10 * 86400)
    assert keys(off) == []  # no PA_BRIEF_TIME: the old mark does not matter
    on = make_config(tmp_path, brief_time=(7, 45))
    (on.state_dir / "brief.json").write_text("{broken")
    assert keys(on) == []  # a broken mark is the brief's own business, not an alarm here


def test_rhythm_updates_are_checked_per_switched_on_slot(tmp_path):
    config = make_config(tmp_path, rhythm_midday=(12, 0), rhythm_evening=(18, 0), rhythm_weekly=(4, 16, 30))
    healthy(tmp_path, config)
    assert keys(config) == []  # nothing sent yet
    mark_rhythm(config, midday=NOW - 40 * 3600, evening=NOW - 10 * 3600, weekly=NOW - 9 * 86400)
    found = findings(config, now=NOW, fetch=lambda url: True)
    assert [(f.key, f.text) for f in found] == [("rhythm", "rhythm updates stopped: midday 40 h, weekly 9 days")]
    mark_rhythm(config, midday=NOW - 20 * 3600, evening=NOW - 10 * 3600, weekly=NOW - 6 * 86400)
    assert keys(config) == []


def test_a_rhythm_slot_that_is_off_or_a_broken_mark_is_ignored(tmp_path):
    config = make_config(tmp_path, rhythm_evening=(18, 0))
    healthy(tmp_path, config)
    mark_rhythm(config, midday=NOW - 30 * 86400)  # midday is not switched on
    assert keys(config) == []
    (config.state_dir / "rhythm.json").write_text("{broken")
    assert keys(config) == []
    mark_rhythm(config, evening="yesterday")
    assert keys(config) == []


def test_a_stale_metrics_line_is_named_only_once_one_exists(tmp_path):
    config = make_config(tmp_path)
    healthy(tmp_path, config)
    assert keys(config) == []
    mark_metrics(config, NOW - 20 * 3600)
    assert keys(config) == []
    mark_metrics(config, NOW - 3 * 86400)
    found = findings(config, now=NOW, fetch=lambda url: True)
    assert [(f.key, f.text) for f in found] == [("metrics", "daily metrics line is 3 days old")]


def test_job_findings_come_last_in_a_fixed_order_without_paths(tmp_path):
    config = make_config(tmp_path, language="de", brief_time=(7, 45), rhythm_midday=(12, 0))
    healthy(tmp_path, config, now=NOW - 40 * 3600)
    mark_brief(config, NOW - 40 * 3600)
    mark_rhythm(config, midday=NOW - 40 * 3600)
    mark_metrics(config, NOW - 40 * 3600)
    found = findings(config, now=NOW, fetch=lambda url: False)
    assert [f.key for f in found] == ["health", "alive", "backup", "brief", "rhythm", "metrics"]
    assert all(key in watch.ORDER for key in (f.key for f in found))
    text = " ".join(f.text for f in found)
    assert "Mittag 40 h" in text and "letzter Brief ist 40 h alt" in text and str(tmp_path) not in text


def test_a_stopped_brief_is_one_notice_and_the_return_is_announced(tmp_path):
    config = make_config(tmp_path, brief_time=(7, 45))
    healthy(tmp_path, config)
    mark_brief(config, NOW - 40 * 3600)
    notifier = FakeNotifier()
    code, text = run_check(config, now=NOW, notifier=notifier, fetch=lambda url: True)
    assert code == 0 and text == "Personal agent needs a look: last brief is 40 h old"
    beat(config.state_dir, now=NOW + 290)
    assert run_check(config, now=NOW + 300, notifier=notifier, fetch=lambda url: True) == (0, None)
    mark_brief(config, NOW + 600)
    beat(config.state_dir, now=NOW + 3570)
    code, text = run_check(config, now=NOW + 3600, notifier=notifier, fetch=lambda url: True)
    assert text == "Personal agent is fine again (was: brief; 60 min)"
    assert len(notifier.sent) == 2


# --- O-07: the volume of the state folder is nearly full --------------------------------------------------------

def disk(monkeypatch, *, total_gb, free_mb):
    monkeypatch.setattr(watch, "_disk_usage", lambda path: (total_gb << 30, (total_gb << 30) - (free_mb << 20), free_mb << 20))


def test_a_nearly_full_disk_is_named_with_its_free_size_and_without_paths(tmp_path, monkeypatch):
    config = make_config(tmp_path)
    healthy(tmp_path, config)
    disk(monkeypatch, total_gb=1000, free_mb=800)  # below 1 GiB, far above 5 %
    found = findings(config, now=NOW, fetch=lambda url: True)
    assert [(f.key, f.text) for f in found] == [
        ("disk", "disk nearly full: only 800 MB free, saving state and backups will fail")]
    assert str(tmp_path) not in found[0].text and "disk" in watch.ORDER


def test_the_german_text_uses_a_decimal_comma_above_one_gigabyte(tmp_path, monkeypatch):
    config = make_config(tmp_path, language="de")
    healthy(tmp_path, config)
    disk(monkeypatch, total_gb=40, free_mb=1536)  # 1,5 GB of 40 GB is 3.75 %: under 5 %
    found = findings(config, now=NOW, fetch=lambda url: True)
    assert [(f.key, f.text) for f in found] == [
        ("disk", "Festplatte fast voll: nur noch 1,5 GB frei, Speichern und Sicherungen scheitern")]


@pytest.mark.parametrize(("total_gb", "free_mb", "named"), [
    (1000, 1023, True),     # just under 1 GiB
    (1000, 1024 + 50 * 1024, False),  # 51 GiB of 1000 GiB is 5.1 %: fine
    (1000, 1024 * 50 - 1, True),   # 50 GiB - 1 MiB of 1000 GiB is just under 5 %
    (1000, 1024 * 100, False),     # 10 %
    (10, 1024, False),  # exactly 1 GiB of 10 GiB is 10 %: neither rule fires
    (10, 1023, True),   # a small volume: one MiB under 1 GiB
])
def test_the_limits_are_one_gibibyte_or_five_percent(tmp_path, monkeypatch, total_gb, free_mb, named):
    config = make_config(tmp_path)
    healthy(tmp_path, config)
    disk(monkeypatch, total_gb=total_gb, free_mb=free_mb)
    assert (keys(config) == ["disk"]) is named


def test_a_disk_that_cannot_be_measured_is_no_trouble(tmp_path, monkeypatch):
    config = make_config(tmp_path)
    healthy(tmp_path, config)

    def broken(path):
        raise OSError("no such device")

    monkeypatch.setattr(watch, "_disk_usage", broken)
    assert keys(config) == []
    for bad in ((0, 0, 0), ("x", 1, 1), (100, 1, -5), (None, None, None)):
        monkeypatch.setattr(watch, "_disk_usage", lambda path, bad=bad: bad)
        assert keys(config) == []


def test_a_state_folder_that_does_not_exist_yet_is_measured_through_its_parent(tmp_path, monkeypatch):
    config = make_config(tmp_path)  # tmp_path / "state" is not created
    seen = []
    monkeypatch.setattr(watch, "_disk_usage", lambda path: seen.append(path) or (1000 << 30, 0, 900 << 30))
    assert watch._disk_findings(config, watch.TEXTS["en"]) == []
    assert seen == [tmp_path]


def test_the_disk_notice_goes_out_once_and_its_end_is_announced(tmp_path, monkeypatch):
    config = make_config(tmp_path)
    healthy(tmp_path, config)
    disk(monkeypatch, total_gb=1000, free_mb=300)
    notifier = FakeNotifier()
    code, text = run_check(config, now=NOW, notifier=notifier, fetch=lambda url: True)
    assert code == 0 and text == "Personal agent needs a look: disk nearly full: only 300 MB free, saving state and backups will fail"
    beat(config.state_dir, now=NOW + 290)
    assert run_check(config, now=NOW + 300, notifier=notifier, fetch=lambda url: True) == (0, None)
    disk(monkeypatch, total_gb=1000, free_mb=500 * 1024)
    beat(config.state_dir, now=NOW + 3570)
    code, text = run_check(config, now=NOW + 3600, notifier=notifier, fetch=lambda url: True)
    assert text == "Personal agent is fine again (was: disk space; 60 min)"
    assert len(notifier.sent) == 2


# --- O-06b: state files that were set aside as unusable ----------------------------------------------------------

def aside(config, name, at, kind="corrupt"):
    config.state_dir.mkdir(parents=True, exist_ok=True)
    (config.state_dir / f"{name}.{kind}-{int(at)}").write_text("{broken")


def test_a_set_aside_state_file_is_named_without_paths(tmp_path):
    config = make_config(tmp_path)
    healthy(tmp_path, config)
    aside(config, "proactive.json", NOW - 5400)
    found = findings(config, now=NOW, fetch=lambda url: True)
    assert [(f.key, f.text) for f in found] == [("aside", (
        "state file set aside as unusable: proactive.json (latest 90 min ago); its content is kept next to it, "
        "look at it before it is cleaned up"))]
    assert str(tmp_path) not in found[0].text and "aside" in watch.ORDER


def test_the_german_text_names_the_task_board_and_a_too_new_file(tmp_path):
    config = make_config(tmp_path, language="de")
    healthy(tmp_path, config)
    aside(config, "tasks.json", NOW - 3 * 3600)  # the task board renames its own file this way
    aside(config, "settings.json", NOW - 4 * 3600, kind="v2")  # written by a newer version
    found = findings(config, now=NOW, fetch=lambda url: True)
    assert [(f.key, f.text) for f in found] == [("aside", (
        "Zustandsdatei als unbrauchbar beiseitegelegt: settings.json, tasks.json (zuletzt vor 3 h); "
        "der Inhalt liegt daneben, vor dem Aufräumen ansehen"))]


@pytest.mark.parametrize(("age_s", "named"), [
    (0, True),
    (-600, True),  # a stamp from the future (clock step) counts as new
    (7 * 86400 - 1, True),
    (7 * 86400, True),  # the window is "longer than seven days"
    (7 * 86400 + 1, False),
    (30 * 86400, False),
])
def test_only_a_week_of_set_aside_files_counts_as_news(tmp_path, age_s, named):
    config = make_config(tmp_path)
    healthy(tmp_path, config)
    aside(config, "proactive.json", NOW - age_s)
    assert (keys(config) == ["aside"]) is named


def test_many_files_are_counted_once_per_name_and_the_list_is_short(tmp_path):
    config = make_config(tmp_path)
    healthy(tmp_path, config)
    for name in ("a.json", "b.json", "c.json", "d.json", "e.json", "f.json"):
        aside(config, name, NOW - 7200)
    aside(config, "a.json", NOW - 3 * 86400)  # a second set-aside of the same file adds no name
    found = findings(config, now=NOW, fetch=lambda url: True)
    assert [f.key for f in found] == ["aside"]
    assert found[0].text.startswith("state file set aside as unusable: a.json, b.json, c.json, d.json +2 (latest 2 h ago)")


def test_a_name_outside_the_state_file_pattern_is_shown_as_a_question_mark(tmp_path):
    config = make_config(tmp_path)
    healthy(tmp_path, config)
    aside(config, "bad name; rm -rf.json", NOW - 600)
    found = findings(config, now=NOW, fetch=lambda url: True)
    assert found[0].text.startswith("state file set aside as unusable: ? (latest 10 min ago)")


def test_other_files_and_a_missing_folder_are_no_trouble(tmp_path):
    config = make_config(tmp_path)
    assert watch._aside_findings(config, NOW, watch.TEXTS["en"]) == []  # the state folder does not exist yet
    healthy(tmp_path, config)
    for name in ("alive.json.corrupt", "x.corrupt-abc", "y.v2", "z.bak.corrupt-1"):
        (config.state_dir / name).write_text("x")
    sub = config.state_dir / "backups"
    sub.mkdir(exist_ok=True)
    (sub / f"nested.json.corrupt-{int(NOW)}").write_text("x")  # only the state folder itself is listed
    assert keys(config) == []


def test_a_file_set_aside_by_the_reader_is_found(tmp_path):
    config = make_config(tmp_path)
    now = time.time()
    healthy(tmp_path, config, now=now)
    (config.state_dir / "proactive.json").write_text("{broken")
    assert read_private_json(config.state_dir, "proactive.json", 1024, 1, set_aside=True) is None
    found = findings(config, now=now + 5, fetch=lambda url: True)
    assert [f.key for f in found] == ["aside"] and "proactive.json" in found[0].text


def test_the_aside_notice_goes_out_once_and_its_end_is_announced(tmp_path):
    config = make_config(tmp_path)
    healthy(tmp_path, config)
    aside(config, "proactive.json", NOW - 7 * 86400 + 1800)  # leaves the window half an hour after NOW
    notifier = FakeNotifier()
    code, text = run_check(config, now=NOW, notifier=notifier, fetch=lambda url: True)
    assert code == 0 and text.startswith("Personal agent needs a look: state file set aside as unusable: proactive.json (latest 6 days ago)")
    beat(config.state_dir, now=NOW + 290)
    assert run_check(config, now=NOW + 300, notifier=notifier, fetch=lambda url: True) == (0, None)
    beat(config.state_dir, now=NOW + 3570)
    code, text = run_check(config, now=NOW + 3600, notifier=notifier, fetch=lambda url: True)
    assert text == "Personal agent is fine again (was: set-aside state files; 60 min)"
    assert len(notifier.sent) == 2


# --- O-01: background threads of serve that stopped coming round --------------------------------------------------

def ticked(config, marks, *, now=NOW):
    """Mark threads as (age in seconds, interval) and write the beat, so alive.json carries the marks."""
    for name, (age_s, every_s) in marks.items():
        watch.tick_mark(name, every_s, now=now - age_s)
    config.state_dir.mkdir(parents=True, exist_ok=True)
    assert beat(config.state_dir, now=now - 30)


def test_beat_carries_the_thread_marks_and_an_empty_process_writes_none(tmp_path):
    state = tmp_path / "state"
    assert beat(state, now=NOW) and "ticks" not in read_alive(state)
    watch.tick_mark("morning-brief", 30, now=NOW - 60)
    watch.tick_mark("mail-poll", 300, now=NOW - 10)
    assert beat(state, now=NOW)
    assert read_alive(state)["ticks"] == {"morning-brief": {"time": round(NOW - 60), "every": 30},
                                          "mail-poll": {"time": round(NOW - 10), "every": 300}}


def test_a_thread_that_stopped_is_named_with_its_age_and_without_paths(tmp_path):
    config = make_config(tmp_path)
    healthy(tmp_path, config)
    ticked(config, {"rhythm-clock": (3 * 3600, 30), "morning-brief": (20, 30)})
    found = findings(config, now=NOW, fetch=lambda url: True)
    assert [(f.key, f.text) for f in found] == [
        ("ticks", "background jobs stopped coming round: rhythm-clock 3 h")]
    assert str(tmp_path) not in found[0].text


def test_the_german_text_and_a_minute_age_under_two_hours(tmp_path):
    config = make_config(tmp_path, language="de")
    healthy(tmp_path, config)
    ticked(config, {"mail-poll": (45 * 60, 300)})
    found = findings(config, now=NOW, fetch=lambda url: True)
    assert [(f.key, f.text) for f in found] == [
        ("ticks", "Hintergrund-Aufgaben melden sich nicht mehr: mail-poll 45 min")]


def test_the_limit_is_thirty_minutes_or_three_intervals_whichever_is_longer(tmp_path):
    config = make_config(tmp_path)
    healthy(tmp_path, config)
    ticked(config, {"short": (1790, 30), "long-a": (2690, 900), "long-b": (2710, 900)})
    found = findings(config, now=NOW, fetch=lambda url: True)
    assert [f.text for f in found] == ["background jobs stopped coming round: long-b 45 min"]
    ticked(config, {"short": (1810, 30)})
    found = findings(config, now=NOW, fetch=lambda url: True)
    assert "short 30 min" in found[0].text and "long-a" not in found[0].text


def test_one_notice_for_several_threads_in_a_fixed_order(tmp_path):
    config = make_config(tmp_path)
    healthy(tmp_path, config)
    ticked(config, {"trash-clock": (3 * 3600, 30), "morning-brief": (5 * 3600, 30)})
    found = findings(config, now=NOW, fetch=lambda url: True)
    assert [f.key for f in found] == ["ticks"]
    assert found[0].text == "background jobs stopped coming round: morning-brief 5 h, trash-clock 3 h"


def test_an_alive_file_from_an_older_build_without_ticks_is_no_trouble(tmp_path):
    config = make_config(tmp_path)
    healthy(tmp_path, config)
    assert "ticks" not in read_alive(config.state_dir)
    assert keys(config) == []


def test_an_alive_time_beyond_every_date_counts_as_no_mark(tmp_path):
    config = make_config(tmp_path)
    healthy(tmp_path, config)
    alive = config.state_dir / "run" / watch.ALIVE_FILE
    alive.write_text(json.dumps({**json.loads(alive.read_text()), "time": 10**400}))
    assert read_alive(config.state_dir) is None
    assert keys(config)


@pytest.mark.parametrize("ticks", [
    "text", ["a"], 7, None,  # the whole entry is not a table
    {"Bad Name": {"time": 1, "every": 30}},  # a name outside the fixed pattern never reaches the message
    {"x" * 40: {"time": 1, "every": 30}},
    {"../etc": {"time": 1, "every": 30}},
    {"rhythm-clock": "old"}, {"rhythm-clock": {}}, {"rhythm-clock": {"time": "1", "every": 30}},
    {"rhythm-clock": {"time": -5, "every": 30}}, {"rhythm-clock": {"time": 1}},
    {"rhythm-clock": {"time": True, "every": 30}}, {"rhythm-clock": {"time": 1, "every": 0}},
    pytest.param({"rhythm-clock": {"time": 10 ** 400, "every": 30}}, id="time-huge"),
    pytest.param({"rhythm-clock": {"time": 1, "every": 10 ** 400}}, id="every-huge"),
])
def test_broken_tick_entries_are_ignored_not_an_alarm(tmp_path, ticks):
    config = make_config(tmp_path)
    healthy(tmp_path, config)
    path = config.state_dir / "run" / "alive.json"
    data = json.loads(path.read_text())
    data["ticks"] = ticks
    path.write_text(json.dumps(data))
    assert keys(config) == []


def test_a_stale_beat_is_one_alive_finding_without_the_thread_marks(tmp_path):
    config = make_config(tmp_path)
    healthy(tmp_path, config, now=NOW - 5 * 3600)
    ticked(config, {"rhythm-clock": (9 * 3600, 30)}, now=NOW - 5 * 3600)
    assert keys(config) == ["alive"]


def test_tick_mark_never_raises_and_keeps_its_name_table_small(tmp_path):
    watch.tick_mark("bad", "soon")
    watch.tick_mark("bad", None)
    watch.tick_mark("bad", float("inf"))
    watch.tick_mark("bad", 30, now="later")
    assert watch._TICKS == {}
    for number in range(40):
        watch.tick_mark(f"t{number}", 30, now=NOW)
    assert len(watch._TICKS) == watch._TICK_NAMES_MAX == 16
    watch.tick_mark("t0", 60, now=NOW + 1)  # a known name still updates when the table is full
    assert watch._TICKS["t0"] == (NOW + 1, 60)
    watch.tick_mark("t0", 0, now=NOW + 2)  # an interval of zero becomes one second, not a division by nothing
    assert watch._TICKS["t0"][1] == 1


def test_thread_marks_come_from_many_threads_without_loss(tmp_path):
    def mark(number):
        for _ in range(200):
            watch.tick_mark(f"w{number}", 30, now=NOW)
            beat(tmp_path / "state", now=NOW)  # a beat in the middle of other threads' marks must not break

    workers = [threading.Thread(target=mark, args=(n,)) for n in range(8)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()
    assert beat(tmp_path / "state", now=NOW)
    assert sorted(read_alive(tmp_path / "state")["ticks"]) == [f"w{n}" for n in range(8)]


def test_the_return_of_a_stopped_thread_is_announced_with_its_label(tmp_path):
    config = make_config(tmp_path)
    healthy(tmp_path, config)
    ticked(config, {"rhythm-clock": (3 * 3600, 30)})
    notifier = FakeNotifier()
    code, text = run_check(config, now=NOW, notifier=notifier, fetch=lambda url: True)
    assert code == 0 and text == "Personal agent needs a look: background jobs stopped coming round: rhythm-clock 3 h"
    watch.tick_mark("rhythm-clock", 30, now=NOW + 3500)
    beat(config.state_dir, now=NOW + 3570)
    code, text = run_check(config, now=NOW + 3600, notifier=notifier, fetch=lambda url: True)
    assert text == "Personal agent is fine again (was: background jobs; 60 min)"


# --- the backup judgement: one for the check and the System screen -------------------------------------------------

def backup_view(config, now=NOW):
    """(texts of the backup finding, state on the System screen)."""
    texts = [f.text for f in findings(config, now=now, fetch=lambda url: True) if f.key == "backup"]
    return texts, watch.status(config, now=now)["backup"]["state"]


def test_a_newest_archive_without_its_own_record_is_named_also_when_the_record_is_missing(tmp_path):
    config = make_config(tmp_path)
    healthy(tmp_path, config)
    assert backup_view(config) == ([], "ok")
    mark = config.state_dir / "backups" / "created.json"
    good = mark.read_text()
    mark.write_text(json.dumps({**json.loads(good), "archive": "another.tar.gz"}))
    assert backup_view(config) == (["newest backup has no recorded check"], "bad")
    mark.write_text("{broken")
    assert backup_view(config) == (["newest backup has no recorded check"], "bad")
    mark.unlink()
    assert backup_view(config) == (["newest backup has no recorded check"], "bad")
    mark.write_text(good)
    assert backup_view(config) == ([], "ok")


def test_lost_archives_are_named_although_no_backup_job_at_all_is_no_trouble(tmp_path):
    config = make_config(tmp_path)
    healthy(tmp_path, config)
    for archive in list_backups(config.state_dir / "backups"):
        archive.unlink()
    assert backup_view(config) == (["all backups are gone"], "bad")
    (config.state_dir / "backups" / "created.json").unlink()
    assert backup_view(config) == ([], "none")


def test_a_failed_run_is_named_also_when_it_left_no_archive(tmp_path):
    config = make_config(tmp_path)
    healthy(tmp_path, config)
    target = config.state_dir / "backups"
    record_created(target, "", False, 0, ("OSError",), now=NOW)  # the older, good archive is still there
    assert backup_view(config) == ([watch.TEXTS["en"]["backup_bad"]], "bad")
    for archive in list_backups(target):
        archive.unlink()
    assert backup_view(config) == ([watch.TEXTS["en"]["backup_bad"]], "bad")


# --- a state disk that takes nothing any more ----------------------------------------------------------------------

def full_state_disk(monkeypatch, config):
    from personal_agent import statefiles

    real = statefiles.write_private_json

    def write(folder, name, data, **kw):
        if folder == config.state_dir and name == watch.WATCH_FILE:
            return False  # what the writer answers to ENOSPC
        return real(folder, name, data, **kw)

    monkeypatch.setattr(watch, "write_private_json", write)


def test_a_full_state_disk_does_not_repeat_the_notice_every_round(tmp_path, monkeypatch):
    config = make_config(tmp_path)
    healthy(tmp_path, config)
    runtime = tmp_path / "runtime"
    runtime.mkdir(mode=0o700)
    notifier = FakeNotifier()
    down = lambda url: False  # noqa: E731
    with monkeypatch.context() as full:
        full_state_disk(full, config)
        assert run_check(config, now=NOW, notifier=notifier, fetch=down)[1]
        beat(config.state_dir, now=NOW + 270)
        assert run_check(config, now=NOW + 300, notifier=notifier, fetch=down) == (0, None)
        assert len(notifier.sent) == 1 and not (config.state_dir / "watch.json").exists()
        (mark,) = runtime.iterdir()
        assert stat.S_IMODE(mark.stat().st_mode) == 0o600
        other = make_config(tmp_path / "second")  # another instance of the same user has a mark of its own
        healthy(tmp_path / "second", other)
        assert run_check(other, now=NOW + 300, notifier=notifier, fetch=down)[1]
    beat(config.state_dir, now=NOW + 570)
    assert run_check(config, now=NOW + 600, notifier=notifier, fetch=lambda url: True)[1] == (
        "Personal agent is fine again (was: local port; 10 min)")
    assert (config.state_dir / "watch.json").exists() and not mark.exists()  # the regular file took over again


def test_a_runtime_folder_open_to_others_is_not_used_and_the_notice_still_goes_out(tmp_path, monkeypatch):
    config = make_config(tmp_path)
    healthy(tmp_path, config)
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    runtime.chmod(0o777)
    full_state_disk(monkeypatch, config)
    notifier = FakeNotifier()
    for second in (0, 60):
        assert run_check(config, now=NOW + second, notifier=notifier, fetch=lambda url: False)[1]
    assert len(notifier.sent) == 2 and list(runtime.iterdir()) == []


# --- something on the port that does not speak HTTP ----------------------------------------------------------------

def test_a_port_that_answers_garbage_is_silent_not_a_crash():
    with socket.create_server(("127.0.0.1", 0)) as server:
        def answer():
            peer, _ = server.accept()
            with peer:
                peer.recv(1024)
                peer.sendall(b"SSH-2.0-something\r\n")

        thread = threading.Thread(target=answer, daemon=True)
        thread.start()
        assert watch.http_ok(f"http://127.0.0.1:{server.getsockname()[1]}/healthz", timeout_s=5) is False
        thread.join(5)


# --- one more name of a known kind of trouble ----------------------------------------------------------------------

def test_a_further_stopped_thread_is_a_change_and_a_returned_one_is_not(tmp_path):
    config = make_config(tmp_path)
    healthy(tmp_path, config)
    ticked(config, {"rhythm-clock": (3 * 3600, 30), "mail-poll": (10, 300)})
    notifier = FakeNotifier()
    check = lambda now: run_check(config, now=now, notifier=notifier, fetch=lambda url: True)[1]  # noqa: E731
    assert check(NOW).endswith("rhythm-clock 3 h")
    ticked(config, {"mail-poll": (3 * 3600, 300)}, now=NOW + 300)
    assert check(NOW + 300) == "Personal agent needs a look: background jobs stopped coming round: mail-poll 3 h, rhythm-clock 3 h"
    assert check(NOW + 360) is None  # both are known now
    ticked(config, {"mail-poll": (10, 300)}, now=NOW + 600)
    assert check(NOW + 600) is None  # less trouble, still the same kind: the reminder covers it


def test_a_mark_from_an_older_build_without_names_does_not_repeat_the_notice(tmp_path):
    config = make_config(tmp_path)
    healthy(tmp_path, config)
    aside(config, "proactive.json", NOW - 600)
    (config.state_dir / "watch.json").write_text(
        json.dumps({"version": 1, "bad": ["aside"], "since": int(NOW - 300), "sent": int(NOW - 300)}))
    (config.state_dir / "watch.json").chmod(0o600)
    assert run_check(config, now=NOW, notifier=FakeNotifier(), fetch=lambda url: True) == (0, None)


def test_the_set_aside_settings_file_of_the_web_app_is_named(tmp_path):
    config = make_config(tmp_path)
    healthy(tmp_path, config)
    (config.state_dir / "web").mkdir()
    (config.state_dir / "web" / f"settings.json.corrupt-{int(NOW - 600)}").write_text("{broken")
    found = findings(config, now=NOW, fetch=lambda url: True)
    assert [f.key for f in found] == ["aside"] and "settings.json (latest 10 min ago)" in found[0].text


# --- saved settings that are not in use ----------------------------------------------------------------------------

def test_dropped_settings_are_named_by_key_in_the_notice_and_on_the_system_screen(tmp_path):
    config = make_config(tmp_path, settings_dropped=("PA_MAIL_DAYS", "PA_A", "PA_B", "PA_C", "PA_D"))
    healthy(tmp_path, config)
    notifier = FakeNotifier()
    _, text = run_check(config, now=NOW, notifier=notifier, fetch=lambda url: True)
    assert text == ("Personal agent needs a look: saved settings no longer pass the checks and are not in use: "
                    "PA_MAIL_DAYS, PA_A, PA_B, PA_C +1")
    assert watch.status(config, now=NOW)["settings"] == {
        "state": "dropped", "dropped": ["PA_MAIL_DAYS", "PA_A", "PA_B", "PA_C", "PA_D"]}
    fixed = make_config(tmp_path)
    beat(fixed.state_dir, now=NOW + 270)
    _, text = run_check(fixed, now=NOW + 300, notifier=notifier, fetch=lambda url: True)
    assert text == "Personal agent is fine again (was: saved settings; 5 min)"
    assert watch.status(fixed, now=NOW)["settings"] == {"state": "ok", "dropped": []}


# --- daily jobs that were off for a while --------------------------------------------------------------------------

def test_a_job_switched_on_again_gets_its_full_limit_instead_of_the_age_of_the_old_mark(tmp_path):
    off, on = make_config(tmp_path), make_config(tmp_path, brief_time=(7, 45), rhythm_midday=(12, 0))
    healthy(tmp_path, off)
    mark_brief(on, NOW - 10 * 86400)
    mark_rhythm(on, midday=NOW - 10 * 86400)
    ticked(off, {"trash-clock": (10, 30)})
    assert keys(off) == []
    assert keys(on) == []  # saved in the app, but serve has not been restarted: its threads do not run yet
    watch._TICKS.clear()  # serve starts again
    ticked(on, {"morning-brief": (10, 30), "rhythm": (10, 30)})
    assert keys(on) == []  # just switched on
    later = NOW + 40 * 3600
    create_backup(on.state_dir, tmp_path / "no-vault", now=later - 3600)
    ticked(on, {"morning-brief": (10, 30), "rhythm": (10, 30)}, now=later)
    assert keys(on, now=later) == ["brief", "rhythm"]  # and it never ran since


def test_a_job_that_stopped_before_the_record_existed_is_still_named(tmp_path):
    config = make_config(tmp_path, brief_time=(7, 45))
    healthy(tmp_path, config)
    mark_brief(config, NOW - 40 * 3600)
    ticked(config, {"morning-brief": (10, 30)})
    assert keys(config) == ["brief"] and keys(config) == ["brief"]


def test_the_first_minute_after_a_start_neither_alarms_nor_resets_a_job(tmp_path):
    off, on = make_config(tmp_path), make_config(tmp_path, brief_time=(7, 45), rhythm_midday=(12, 0))
    healthy(tmp_path, off)
    mark_brief(on, NOW - 40 * 3600)
    mark_rhythm(on, midday=NOW - 10 * 86400)
    ticked(off, {"trash-clock": (10, 30)})
    assert keys(off) == []
    watch._TICKS.clear()  # serve starts again with both jobs; its first sign of life comes before any thread mark
    assert beat(on.state_dir, now=NOW) and "ticks" not in read_alive(on.state_dir)
    assert keys(on) == []  # just switched on: the old marks do not count
    ticked(on, {"morning-brief": (10, 30), "rhythm": (10, 30)})
    assert keys(on) == []
    later = NOW + 40 * 3600
    create_backup(on.state_dir, tmp_path / "no-vault", now=later - 3600)
    for ticks in ({}, {"rhythm": (10, 30)}, {"morning-brief": (10, 30), "rhythm": (10, 30)}):
        watch._TICKS.clear()  # another start: the threads come up one after the other
        ticked(on, ticks, now=later)
        assert keys(on, now=later) == ["brief", "rhythm"]  # the running trouble does not end, no new limit starts
