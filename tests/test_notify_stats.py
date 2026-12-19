"""ML-C: delivery counters (notify_stats.json), their hint in the watcher line and their view in `metrics`."""

from __future__ import annotations

import json
import stat
import time
from pathlib import Path

import pytest

from personal_agent import cli, notify, notify_stats, watch
from personal_agent.config import Config
from personal_agent.escalation import Event
from personal_agent.notify import DiscordTarget, Notifier, alert_notice, info_notice
from personal_agent.notify_stats import NotifyStats, loss_counts

HOOK = "https://discord.com/api/webhooks/1/abcdef"
NOW = time.mktime((2026, 12, 18, 12, 0, 0, 0, 0, -1))
BUILD = lambda target: "text"  # noqa: E731 - the text is irrelevant here


class Hook:
    def __init__(self, ok=True):
        self.posts = []
        self.ok = ok

    def post(self, text):
        self.posts.append(text)
        return self.ok


class Clock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


def cfg(tmp_path, **overrides):
    values = dict(state_dir=tmp_path / "state", status_dir=tmp_path / "sessions", vault_dir=tmp_path / "vault",
                  router_small_model=None, claude_config_dir=tmp_path / "claude-config")
    values.update(overrides)
    return Config(**values)


def routes(**kinds):
    return tuple((kind, tuple(value.split(","))) for kind, value in kinds.items())


def notifier_for(tmp_path, hook=None, *, kinds=("alert", "info", "mail", "security"), run_thread=False, clock=None):
    config = cfg(tmp_path, discord_webhook=HOOK, notify_routes=routes(**{k: "discord" for k in kinds}))
    stats = NotifyStats(config.state_dir, clock=lambda: NOW)
    notifier = Notifier(config, {"discord": DiscordTarget(hook or Hook())}, clock=clock or Clock(),
                        run_thread=run_thread, stats=stats)
    return notifier, stats


def today(stats):
    return stats.today()


# --- the counter file ----------------------------------------------------------


def test_counts_add_up_per_day_and_kind_and_the_file_is_private(tmp_path):
    stats = NotifyStats(tmp_path / "state", clock=lambda: NOW)
    stats.count("alert", "sent")
    stats.count("alert", "sent", 2)
    stats.count("alert", "failed")
    stats.count("info", "deduped")
    assert stats.today() == {"alert": {"sent": 3, "failed": 1}, "info": {"deduped": 1}}
    path = tmp_path / "state" / notify_stats.STATS_FILE
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    stored = json.loads(path.read_text())
    assert set(stored) == {"version", "days"}  # numbers only
    assert not [p for p in path.parent.iterdir() if p.name.startswith(".notify-stats-")]  # no temp leftovers


def test_a_new_day_keeps_fourteen_days_and_drops_older_ones(tmp_path):
    state = tmp_path / "state"
    for back in (20, 15, 14, 3, 0):
        NotifyStats(state, clock=lambda back=back: NOW - back * 86400).count("alert", "sent")
    days = NotifyStats(state, clock=lambda: NOW).read()
    assert len(days) == 3  # today, 3 days ago, 14 days ago; the older ones were cut when today was written
    assert all(set(row) == {"alert"} for row in days.values())


def test_unknown_kinds_outcomes_and_amounts_are_ignored(tmp_path):
    stats = NotifyStats(tmp_path / "state", clock=lambda: NOW)
    stats.count("Alert", "sent")            # not lower case
    stats.count("alert; drop", "sent")      # not a plain kind name
    stats.count("alert", "delivered")       # not an outcome
    stats.count("alert", "sent", 0)
    stats.count("alert", "sent", -1)
    stats.count("alert", "sent", True)      # a bool is not a count
    stats.count("alert", "sent", "2")       # type: ignore[arg-type]
    stats.count(None, "sent")               # type: ignore[arg-type]
    assert stats.read() == {} and not (tmp_path / "state").exists()


def test_at_most_sixteen_kinds_a_day(tmp_path):
    stats = NotifyStats(tmp_path / "state", clock=lambda: NOW)
    for i in range(notify_stats.MAX_KINDS_PER_DAY + 4):
        stats.count(f"kind_{chr(97 + i)}", "sent")
    stats.count("kind_a", "sent")  # an existing kind still counts
    row = stats.today()
    assert len(row) == notify_stats.MAX_KINDS_PER_DAY and row["kind_a"]["sent"] == 2


def test_a_broken_or_tampered_file_is_set_aside_or_cleaned_and_never_raises(tmp_path):
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    (state / notify_stats.STATS_FILE).write_text("{not json")
    stats = NotifyStats(state, clock=lambda: NOW)
    assert stats.read() == {}
    stats.count("alert", "sent")  # starts over instead of failing
    assert stats.today() == {"alert": {"sent": 1}}
    tampered = {"version": notify_stats.STATS_VERSION, "days": {
        "2026-12-18": {"alert": {"sent": 5, "evil": 9, "failed": -3, "no_route": True, "limited": "x"},
                       "BAD KIND": {"sent": 1}, "info": "nope"},
        "yesterday": {"alert": {"sent": 1}},
        "2026-12-17": ["x"]}}
    (state / notify_stats.STATS_FILE).write_text(json.dumps(tampered))
    assert stats.read() == {"2026-12-18": {"alert": {"sent": 5}}}


def test_a_write_error_is_swallowed(tmp_path, monkeypatch, caplog):
    stats = NotifyStats(tmp_path / "state", clock=lambda: NOW)

    def boom(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(notify_stats, "persist_or_warn", boom)
    stats.count("alert", "sent")  # must not raise
    assert "disk full" not in caplog.text  # the log names the exception type only


def test_a_newer_file_version_is_not_overwritten_blindly(tmp_path):
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    path = state / notify_stats.STATS_FILE
    path.write_text(json.dumps({"version": 99, "days": {"2026-12-18": {"alert": {"sent": 7}}}}))
    stats = NotifyStats(state, clock=lambda: NOW)
    assert stats.read() == {}
    stats.count("alert", "sent")
    assert stats.today() == {"alert": {"sent": 1}}
    assert any(p.name != notify_stats.STATS_FILE for p in state.iterdir())  # the newer file was kept aside


def test_loss_counts_separates_lost_from_unrouted():
    row = {"alert": {"sent": 4, "dropped_rate": 1, "failed": 2, "no_route": 3},
           "security": {"no_route": 1}, "mail": {"failed": 1}, "info": {"failed": 9, "no_route": 9}}
    lost, unrouted = loss_counts(row)
    assert lost == {"alert": 3, "mail": 1}  # info is never a loss; security has none
    assert unrouted == {"alert": 3, "security": 1}  # mail without a channel is allowed
    assert loss_counts({}) == ({}, {})


def test_recent_days_and_text_lines():
    days = {"2026-12-16": {"alert": {"sent": 1}}, "2026-12-17": {"info": {"deduped": 2, "sent": 1}},
            "2026-12-18": {"alert": {"failed": 1, "sent": 3}}}
    assert list(notify_stats.recent_days(days, 2)) == ["2026-12-17", "2026-12-18"]
    assert list(notify_stats.recent_days(days, 0)) == ["2026-12-18"]  # at least one day
    assert notify_stats.format_lines(days) == [
        "2026-12-16 alert: sent 1", "2026-12-17 info: sent 1, deduped 2", "2026-12-18 alert: sent 3, failed 1"]


# --- the notifier counts every verdict -----------------------------------------


def test_sent_and_deduped_and_dropped_by_rate(tmp_path):
    notifier, stats = notifier_for(tmp_path)
    event = Event("waiting:s1", "critical", "shop waits")
    for _ in range(3):
        notifier.send("alert", alert_notice(event, "calling you now"), key=event.key)
    assert today(stats)["alert"] == {"sent": 1, "deduped": 2}
    for i in range(12):
        notifier.send("alert", alert_notice(Event(f"k{i}", "warning", "x"), "no call"), key=f"k{i}")
    row = today(stats)["alert"]
    assert row["sent"] == notify.RATE_LIMIT and row["dropped_rate"] == 3 and row["deduped"] == 2


def test_send_now_counts_for_every_limited_and_unlimited_kind(tmp_path):
    notifier, stats = notifier_for(tmp_path, kinds=("mail", "brief"))
    assert notifier.send_now("mail", BUILD, key="a") is True
    assert notifier.send_now("mail", BUILD, key="a") is True   # same key: deduped
    assert notifier.send_now("brief", BUILD) is True           # not limited, still counted as sent
    assert today(stats) == {"mail": {"sent": 1, "deduped": 1}, "brief": {"sent": 1}}


def test_a_channel_that_refuses_counts_as_failed_and_a_partial_delivery_as_both(tmp_path):
    notifier, stats = notifier_for(tmp_path, Hook(ok=False))
    assert notifier.send_now("alert", BUILD, key="x") is False
    assert today(stats)["alert"] == {"failed": 1}

    good, bad = Hook(), Hook(ok=False)
    config = cfg(tmp_path / "two", discord_webhook=HOOK, ntfy_url="https://ntfy.example/t",
                 notify_routes=routes(alert="discord,ntfy"))
    stats2 = NotifyStats(config.state_dir, clock=lambda: NOW)
    two = Notifier(config, {"discord": DiscordTarget(good), "ntfy": notify.NtfyTarget(bad)}, clock=Clock(),
                   run_thread=False, stats=stats2)
    assert two.send_now("alert", BUILD, key="y") is False  # one channel took it, one did not
    assert stats2.today()["alert"] == {"sent": 1, "failed": 1}


def test_a_render_error_counts_as_failed(tmp_path):
    notifier, stats = notifier_for(tmp_path)

    def broken(target):
        raise ValueError("no")

    assert notifier.send_now("alert", broken, key="z") is False
    assert today(stats)["alert"] == {"failed": 1}


def test_no_channel_for_a_kind_counts_as_no_route_and_sends_nothing(tmp_path):
    hook = Hook()
    notifier, stats = notifier_for(tmp_path, hook, kinds=("info",))
    notifier.send("alert", info_notice("brief_gave_up"))
    assert notifier.send_now("alert", BUILD) is True  # non-strict: nothing owed
    assert today(stats) == {"alert": {"no_route": 2}} and hook.posts == []
    assert notifier._thread is None


def test_a_closing_notifier_counts_the_dropped_notice_as_failed(tmp_path):
    notifier, stats = notifier_for(tmp_path, run_thread=True)
    notifier.close()
    notifier.send("info", info_notice("brief_gave_up"), key="late")
    assert today(stats)["info"] == {"failed": 1}


def test_a_full_queue_counts_dropped_rate_and_the_queue_still_delivers(tmp_path):
    import threading

    release = threading.Event()

    class Slow(Hook):
        def post(self, text):
            release.wait(10)
            return super().post(text)

    hook = Slow()
    config = cfg(tmp_path, discord_webhook=HOOK, task_discord="counts", notify_routes=routes(task_done="discord"))
    stats = NotifyStats(config.state_dir, clock=lambda: NOW)
    notifier = Notifier(config, {"discord": DiscordTarget(hook)}, stats=stats)
    build = notify.task_counts_notice(1, 0, 0, 0, 0)
    notifier.send("task_done", build)
    deadline = time.monotonic() + 5
    while not notifier._queue.empty() and time.monotonic() < deadline:  # the thread took the first one
        time.sleep(0.01)
    for _ in range(notify.QUEUE_SIZE + 3):
        notifier.send("task_done", build)
    release.set()
    notifier.close(5.0)
    row = stats.today()["task_done"]
    assert row["dropped_rate"] == 3 and row["sent"] == 1 + notify.QUEUE_SIZE


def test_without_stats_nothing_is_counted_and_nothing_breaks(tmp_path):
    config = cfg(tmp_path, discord_webhook=HOOK, notify_routes=routes(alert="discord"))
    notifier = Notifier(config, {"discord": DiscordTarget(Hook())}, clock=Clock(), run_thread=False)
    notifier.note("alert", "sent")
    assert notifier.send_now("alert", BUILD, key="k") is True
    assert not (tmp_path / "state").exists()


def test_from_config_attaches_the_counter_to_the_state_folder(tmp_path):
    config = cfg(tmp_path, discord_webhook=HOOK, notify_routes=routes(alert="discord"))
    notifier = Notifier.from_config(config, run_thread=False)
    assert isinstance(notifier.stats, NotifyStats) and notifier.stats.state_dir == config.state_dir
    explicit = Notifier.from_config(config, run_thread=False, stats=None)
    assert explicit.stats is None  # a caller can switch the counter off


def test_counting_never_runs_under_the_limiter_lock(tmp_path):
    """No file I/O while `Notifier._lock` is held: a slow disk must not stall every sender."""
    notifier, stats = notifier_for(tmp_path)
    held = []
    real = stats.count

    def spy(kind, what, n=1):
        held.append(notifier._lock.locked())
        return real(kind, what, n)

    stats.count = spy  # type: ignore[method-assign]
    notifier.send_now("alert", BUILD, key="a")
    notifier.send_now("alert", BUILD, key="a")
    assert held and not any(held)


# --- the watcher hint ----------------------------------------------------------


class FakeWatchNotifier:
    """Like the one in test_watch: no `note`, so the watcher must not require it."""

    def __init__(self, ready=True, deliver=True):
        self.ready, self.deliver, self.sent = ready, deliver, []

    def targets_for(self, kind):
        return ["discord"] if self.ready else []

    def send_now(self, kind, build):
        self.sent.append(build("discord"))
        return self.deliver


def broken_config(tmp_path, **kw):
    """A config whose backup state is bad, so the watcher has something to say."""
    return cfg(tmp_path, **kw)


@pytest.fixture
def trouble(monkeypatch):
    monkeypatch.setattr(watch, "findings", lambda *a, **k: [watch.Finding("agent", "the agent is silent")])


def test_the_hint_names_only_lost_and_unrouted_notices(tmp_path):
    config = cfg(tmp_path, language="en")
    stats = NotifyStats(config.state_dir, clock=lambda: NOW)
    t = watch.TEXTS["en"]
    assert watch.notice_hint(config, NOW, t) is None
    stats.count("alert", "sent", 5)
    stats.count("info", "failed", 3)  # info is no loss
    assert watch.notice_hint(config, NOW, t) is None
    stats.count("alert", "dropped_rate", 2)
    stats.count("mail", "failed")
    stats.count("security", "no_route")
    assert watch.notice_hint(config, NOW, t) == (
        "Delivery today: 2 alert not delivered, 1 mail not delivered, 1 security without any channel")
    de = watch.notice_hint(cfg(tmp_path, language="de"), NOW, watch.TEXTS["de"])
    assert de == "Zustellung heute: 2 alert nicht zugestellt, 1 mail nicht zugestellt, 1 security ohne Kanal"
    assert watch.notice_hint(config, NOW + 86400, t) is None  # tomorrow starts clean


def test_the_hint_is_attached_to_a_line_that_goes_out_anyway(tmp_path, trouble):
    config = cfg(tmp_path, language="en")
    NotifyStats(config.state_dir, clock=lambda: NOW).count("alert", "failed", 2)
    notifier = FakeWatchNotifier()
    code, text = watch.run_check(config, now=NOW, notifier=notifier)
    assert code == 0 and notifier.sent == [text]
    assert text.endswith("[Delivery today: 2 alert not delivered]") and "the agent is silent" in text


def test_a_clean_day_leaves_the_line_unchanged_and_the_status_untouched(tmp_path, trouble):
    config = cfg(tmp_path, language="en")
    notifier = FakeWatchNotifier()
    code, text = watch.run_check(config, now=NOW, notifier=notifier)
    assert code == 0 and "Delivery today" not in text
    NotifyStats(config.state_dir, clock=lambda: NOW).count("alert", "failed", 2)
    before = watch.status(config, now=NOW)
    assert "delivery" not in json.dumps(before).lower()  # the health view the web app serves is unchanged


def test_the_hint_alone_never_raises_an_alarm(tmp_path, monkeypatch):
    monkeypatch.setattr(watch, "findings", lambda *a, **k: [])
    config = cfg(tmp_path, language="en")
    NotifyStats(config.state_dir, clock=lambda: NOW).count("alert", "failed", 9)
    notifier = FakeWatchNotifier()
    assert watch.run_check(config, now=NOW, notifier=notifier) == (0, None) and notifier.sent == []


def test_no_channel_for_alert_counts_no_route_and_a_fake_without_note_still_works(tmp_path, trouble):
    config = cfg(tmp_path, language="en")
    assert watch.run_check(config, now=NOW, notifier=FakeWatchNotifier(ready=False))[0] == 2  # no `note`: fine
    notifier, stats = notifier_for(tmp_path, kinds=("info",))  # alert has no channel here
    code, text = watch.run_check(config, now=NOW, notifier=notifier)
    assert code == 2 and "the agent is silent" in text
    assert stats.today()["alert"]["no_route"] == 1


def test_the_hint_survives_the_500_character_cut(tmp_path, trouble):
    """watch_notice cuts at 500 characters; the hint is short and the main text is shorter than the cut."""
    config = cfg(tmp_path, language="en")
    NotifyStats(config.state_dir, clock=lambda: NOW).count("security", "no_route")
    notifier = FakeWatchNotifier()
    watch.run_check(config, now=NOW, notifier=notifier)
    assert notifier.sent and notifier.sent[0].endswith("[Delivery today: 1 security without any channel]")


# --- `personal-agent metrics` --------------------------------------------------


def run_metrics(config, capsys, *argv):
    args = cli.build_parser().parse_args(["metrics", *argv])
    code = cli._cmd_metrics(config, args)
    return code, capsys.readouterr().out


def test_metrics_shows_the_counters_even_without_measurements(tmp_path, capsys):
    config = cfg(tmp_path)
    code, out = run_metrics(config, capsys)
    assert code == 0 and "no measurements yet" in out and "delivery" not in out
    stats = NotifyStats(config.state_dir)
    stats.count("alert", "sent", 3)
    stats.count("alert", "failed")
    code, out = run_metrics(config, capsys)
    assert code == 0 and "no measurements yet" in out
    today_ = time.strftime("%Y-%m-%d")
    assert "delivery per day and kind (oldest first):" in out and f"{today_} alert: sent 3, failed 1" in out


def test_metrics_json_carries_the_counters_next_to_the_old_keys(tmp_path, capsys):
    config = cfg(tmp_path)
    NotifyStats(config.state_dir).count("info", "deduped", 2)
    code, out = run_metrics(config, capsys, "--json")
    data = json.loads(out)
    assert code == 0 and set(data) == {"latest", "history", "delivery"}
    assert data["latest"] is None and data["history"] == []
    assert list(data["delivery"].values()) == [{"info": {"deduped": 2}}]


def test_metrics_json_without_any_counter_has_an_empty_delivery(tmp_path, capsys):
    config = cfg(tmp_path)
    code, out = run_metrics(config, capsys, "--json")
    assert code == 0 and json.loads(out)["delivery"] == {}
