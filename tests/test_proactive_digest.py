"""Proactive agent P1b: the digest line for notices held back by the daily limit (journal count, brief, evening)."""

import dataclasses
import json
import os
from datetime import datetime, timedelta

import pytest

from personal_agent import brief as brief_mod
from personal_agent import proactive
from personal_agent.brief import collect_brief, render_discord, render_markdown, render_plain, run_brief
from personal_agent.config import Config
from personal_agent.proactive import Decision, append_journal, collected_count, digest_line
from personal_agent.quota import QuotaGuard
from personal_agent.rhythm import RhythmScheduler, Snapshot, take_snapshot
from personal_agent.vault import Vault

NOW = datetime(2026, 12, 18, 21, 30, 0)  # Friday evening
HOUR = timedelta(hours=1)


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    for name in ("PA_PROACTIVE", "PA_PROACTIVE_DAILY_LIMIT", "PA_PROACTIVE_QUIET", "PA_RHYTHM_MIDDAY",
                 "PA_RHYTHM_EVENING", "PA_RHYTHM_WEEKLY", "PA_MODULES", "PA_BRIEF_TIME", "PA_MAIL_CONFIG"):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def put(state_dir, at, decision="collected", rule="wait.overdue", reason="daily_limit", key="k"):
    state_dir.mkdir(parents=True, exist_ok=True)
    append_journal(state_dir, at, Decision(rule, "V", decision, reason, key))


# --- the count ---------------------------------------------------------------------------------------------------

def test_only_collected_entries_inside_the_window_count(tmp_path):
    put(tmp_path, NOW - HOUR)                                   # counts
    put(tmp_path, NOW - 23 * HOUR)                              # counts (still inside 24 h)
    put(tmp_path, NOW - 25 * HOUR)                              # too old
    put(tmp_path, NOW + HOUR)                                   # in the future: a clock jump must not inflate it
    put(tmp_path, NOW - HOUR, decision="sent", reason="ok")     # delivered: not held back
    put(tmp_path, NOW - HOUR, decision="suppressed", reason="quiet_hours")
    put(tmp_path, NOW - HOUR, decision="dry", reason="daily_limit")  # dry run: nothing was really held back
    assert collected_count(tmp_path, NOW) == 2


def test_no_journal_or_a_broken_one_counts_zero(tmp_path):
    assert collected_count(tmp_path / "missing", NOW) == 0
    (tmp_path / proactive.JOURNAL_FILE).write_text(
        "not json\n[1]\n"
        + json.dumps({"decision": "collected", "t": "yesterday-ish"}) + "\n"
        + json.dumps({"decision": "collected"}) + "\n"
        + json.dumps({"decision": "collected", "t": ["x"]}) + "\n")
    assert collected_count(tmp_path, NOW) == 0
    assert digest_line(tmp_path, NOW, "de") == ""


def test_the_line_is_one_number_and_nothing_else(tmp_path):
    for _ in range(3):
        put(tmp_path, NOW - HOUR, key="SECRET-ITEM-TEXT")
    de = digest_line(tmp_path, NOW, "de")
    en = digest_line(tmp_path, NOW, "en")
    assert de == "Wegen Tageslimit zurückgehalten: 3 Hinweise, die der Agent von sich aus gesendet hätte (letzte 24 Stunden)"
    assert en.startswith("Held back by the daily limit: 3 notices")
    assert "SECRET" not in de + en and "wait.overdue" not in de + en  # no rule ids, no keys, no content
    assert digest_line(tmp_path, NOW, "fr") == en                   # unknown language falls back to English


def test_an_empty_count_gives_no_line(tmp_path):
    put(tmp_path, NOW - HOUR, decision="sent", reason="ok")
    assert digest_line(tmp_path, NOW, "de") == ""


def test_the_digest_never_raises(tmp_path, monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("journal exploded")

    monkeypatch.setattr(proactive, "collected_count", boom)
    assert digest_line(tmp_path, NOW, "de") == ""


def test_a_real_daily_limit_run_produces_the_count(tmp_path, monkeypatch):
    """End to end through evaluate(): mode on, limit 1, three triggers -> one sent, two collected."""
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setenv("PA_PROACTIVE", "on")
    monkeypatch.setenv("PA_PROACTIVE_DAILY_LIMIT", "1")
    from personal_agent import proactive_tick
    from personal_agent.focus import OWNER_ID, FocusStore, Person

    config = Config(state_dir=state, status_dir=tmp_path / "sessions", modules=("focus",), language="de")
    store = FocusStore(state, clock=lambda: (NOW - timedelta(days=9)).timestamp())
    me = Person(OWNER_ID)
    for text in ("Angebot", "Vertrag", "Rechnung"):
        item, landed = store.add(me, text, "focus")
        assert landed == "focus"
        store.set_waiting(me, item.id, "Amt", "2026-12-10")

    class Target:
        name = "ntfy"

        @staticmethod
        def inert(text, limit=160):
            return str(text)[:limit]

    class Notifier:
        def __init__(self):
            self.sent = []

        def targets_for(self, kind, exclude=()):
            return [Target()]

        def send(self, kind, build, *, key=None, **_):
            self.sent.append(build(Target()))

        def send_now(self, kind, build, *, key=None, **_):
            self.send(kind, build, key=key)
            return True

    notifier = Notifier()
    when = datetime(2026, 12, 18, 9, 0, 0)
    proactive_tick.ProactiveScheduler(config, notifier=notifier, clock=lambda: when.timestamp()).tick()
    assert len(notifier.sent) == 1
    assert collected_count(state, when + 2 * HOUR) == 2
    assert "2 Hinweise" in digest_line(state, when + 2 * HOUR, "de")


# --- morning brief -----------------------------------------------------------------------------------------------

def _data(tmp_path, proactive_line=""):
    vault = Vault(tmp_path / "vault")
    vault.init()
    guard = QuotaGuard(0.9, None, clock=lambda: NOW.timestamp())
    data = collect_brief(vault, guard, [], NOW, (NOW - timedelta(hours=3)).timestamp(), "de")
    return dataclasses.replace(data, proactive=proactive_line) if proactive_line else data


LINE = "Wegen Tageslimit zurückgehalten: 2 Hinweise, die der Agent von sich aus gesendet hätte (letzte 24 Stunden)"


def test_every_renderer_shows_the_line_only_when_there_is_one(tmp_path):
    plain_data = _data(tmp_path)
    data = _data(tmp_path, LINE)
    for render in (lambda d: render_markdown(d, "de"),
                   lambda d: render_discord(d, "de", "full", "outputs/b.md"),
                   lambda d: render_discord(d, "de", "counts", "outputs/b.md"),
                   lambda d: render_plain(d, "de", "full", "outputs/b.md"),
                   lambda d: render_plain(d, "de", "counts", "outputs/b.md")):
        with_line, without = render(data), render(plain_data)
        assert "Von sich aus" in with_line and "2 Hinweise" in with_line
        assert "Von sich aus" not in without and "Tageslimit" not in without


def test_every_held_back_notice_keeps_its_own_line_on_a_channel(tmp_path):
    texts = [f"- notice {i} " + "x" * 80 for i in range(12)]
    data = _data(tmp_path, "\n".join(["Zurückgehalten: 12 Hinweise", *texts]))
    for render in (render_discord, render_plain):
        for mode in ("counts", "full"):
            assert set(texts) <= set(render(data, "de", mode, "").splitlines())


def test_a_long_block_says_how_many_notices_it_leaves_out(tmp_path):
    data = _data(tmp_path, "\n".join(["Zurückgehalten: 20 Hinweise", *(f"- notice {i}" for i in range(20))]))
    for render in (render_discord, render_plain):
        for mode in ("counts", "full"):
            text = render(data, "de", mode, "")
            assert "- notice 14\n+5 weitere\n" in text and "notice 15" not in text
    assert "- notice 19" in render_markdown(data, "de")       # the file holds all of them


def test_the_english_heading(tmp_path):
    data = _data(tmp_path, "Held back by the daily limit: 2 notices")
    assert "## On its own" in render_markdown(data, "en")


def test_the_brief_run_reads_the_journal_and_stays_silent_without_it(tmp_path):
    from tests.test_brief import fill_vault, make_config  # same fixtures as the other brief tests

    config = make_config(tmp_path, language="de")
    fill_vault(config.vault_path)
    put(config.state_dir, NOW - HOUR)
    put(config.state_dir, NOW - 2 * HOUR)
    texts: list[str] = []
    assert run_brief(config, False, False, now=NOW, out=texts.append, note=lambda s: None) == 0
    assert "## Von sich aus" in texts[0] and "2 Hinweise" in texts[0]

    clean = make_config(tmp_path / "other", language="de")
    fill_vault(clean.vault_path)
    texts.clear()
    assert run_brief(clean, False, False, now=NOW, out=texts.append, note=lambda s: None) == 0
    assert "Von sich aus" not in texts[0]


def test_a_failing_digest_does_not_break_the_brief(tmp_path, monkeypatch):
    from tests.test_brief import fill_vault, make_config

    def boom(*_a, **_k):
        raise RuntimeError("no journal")

    monkeypatch.setattr(proactive, "collected_count", boom)
    config = make_config(tmp_path, language="de")
    fill_vault(config.vault_path)
    texts: list[str] = []
    assert run_brief(config, False, False, now=NOW, out=texts.append, note=lambda s: None) == 0
    assert "Von sich aus" not in texts[0]


# --- evening update ----------------------------------------------------------------------------------------------

class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


class FakeNotifier:
    def __init__(self):
        self.sent = []

    def send_now(self, kind, build, key=None, exclude=(), need_all=True, strict=False):
        self.sent.append((kind, build(None), key))
        return True


def _scheduler(env, clock, snap, **settings):
    for key, value in settings.items():
        env.setenv(key, value)
    notifier = FakeNotifier()
    return RhythmScheduler(Config.from_env(), notifier=notifier, clock=clock, snapshot=lambda c, n: snap), notifier


def test_the_evening_update_carries_the_line_and_midday_does_not(_env, tmp_path):
    _env.setenv("PA_STATE_DIR", str(tmp_path / "state"))
    snap = Snapshot([], [], {}, "Held back by the daily limit: 2 notices")
    midday_at = datetime(2026, 12, 18, 12, 30).timestamp()
    sched, notifier = _scheduler(_env, Clock(midday_at), snap, PA_RHYTHM_MIDDAY="12:30", PA_RHYTHM_EVENING="18:00")
    assert sched.tick() == ["midday"]
    assert "Held back" not in notifier.sent[-1][1]
    sched.clock.now = datetime(2026, 12, 18, 18, 5).timestamp()
    assert sched.tick() == ["evening"]
    assert "Held back by the daily limit: 2 notices" in notifier.sent[-1][1]


def test_the_evening_update_without_held_back_notices_has_no_extra_line(_env, tmp_path):
    _env.setenv("PA_STATE_DIR", str(tmp_path / "state"))
    snap = Snapshot([], [], {})  # the default: proactive == ""
    sched, notifier = _scheduler(_env, Clock(datetime(2026, 12, 18, 18, 5).timestamp()), snap,
                                 PA_RHYTHM_EVENING="18:00")
    assert sched.tick() == ["evening"]
    assert "Held back" not in notifier.sent[-1][1] and "zurückgehalten" not in notifier.sent[-1][1]


def test_take_snapshot_reads_the_journal(_env, tmp_path):
    _env.setenv("PA_STATE_DIR", str(tmp_path / "state"))
    config = Config.from_env()
    put(config.state_dir, NOW - HOUR)
    snap = take_snapshot(config, NOW.timestamp())
    assert "1 notices" in snap.proactive or "1 Hinweise" in snap.proactive
    assert take_snapshot(Config.from_env(), (NOW + 3 * 24 * HOUR).timestamp()).proactive == ""  # window passed
