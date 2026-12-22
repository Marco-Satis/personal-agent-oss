"""Spend guard for access mode "api": ledger, caps, thresholds, wiring into guarded_send."""

import json
import os
import stat
import time
from pathlib import Path

import pytest

from personal_agent.bridge import BridgeConfig, BridgeError, ClaudeSession, TurnDeadlineExceeded, TurnResult, UnexpectedOutput
from personal_agent.config import Config, ConfigError
from personal_agent.quota import QuotaGuard
from personal_agent.router import SafetyStop, guarded_send
from personal_agent.spend import LEDGER_FILE, SpendGuard, make_guard

KEY = "sk-ant-test-key-value"  # pragma: allowlist secret
DAY1 = time.mktime((2026, 10, 27, 12, 0, 0, 0, 0, -1))
DAY2 = time.mktime((2026, 10, 28, 12, 0, 0, 0, 0, -1))
NEXT_MONTH = time.mktime((2026, 11, 2, 12, 0, 0, 0, 0, -1))


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


class Session:
    """Stand-in for ClaudeSession: replays a cumulative cost per turn."""

    def __init__(self, totals=(), events=()):
        self.totals = list(totals)
        self.events = events
        self.config = BridgeConfig(workdir=Path("/w"), config_dir=Path("/c"), api_key=KEY)

    def send(self, text, on_event=None):
        for event in self.events:
            on_event(event)
        return TurnResult("ok", "sid", False, "success", [], self.totals.pop(0), None)


def guard(tmp_path, clock=None, day=3.0, month=40.0, on_threshold=None):
    return SpendGuard(day, month, tmp_path, clock=clock or Clock(DAY1), on_threshold=on_threshold)


def test_books_the_difference_of_the_cumulative_cost(tmp_path):
    g = guard(tmp_path)
    s = Session()
    g.record_cost(s, 0.20)
    g.record_cost(s, 0.25)  # second turn of the same process: +0.05
    assert "spend today $0.25" in g.describe()


def test_a_smaller_total_means_a_new_process(tmp_path):
    g = guard(tmp_path)
    s = Session()
    g.record_cost(s, 0.30)
    g.record_cost(s, 0.10)  # restarted process: the whole value is new
    assert "spend today $0.40" in g.describe()


def test_a_new_conversation_counts_from_zero(tmp_path):
    """The same session object goes on with another conversation id: its total starts again, also when it is larger."""
    g = guard(tmp_path)
    s = Session()
    for number, total in enumerate((0.05, 0.05, 0.06, 0.04)):
        s.session_id = f"conversation-{number}"
        g.record_cost(s, total)
    assert "spend today $0.20" in g.describe()


def test_a_resumed_conversation_books_only_what_is_new(tmp_path):
    """Claude Code goes on counting after a clean stop and --resume; the id stays the same."""
    g = guard(tmp_path)
    s = Session()
    s.session_id = "conversation"
    for total in (0.05, 0.10, 0.15):
        s.running = False  # closed after the idle time, resumed by the next turn
        g.record_cost(s, total)
    assert "spend today $0.15" in g.describe()


def test_after_a_dead_process_the_total_is_counted_from_zero(tmp_path):
    g = SpendGuard(3.0, 40.0, tmp_path, clock=Clock(DAY1), aborted_usd=0.01)
    s = Session()
    s.session_id, s.running = "conversation", True
    g.record_cost(s, 0.05)
    g.record_aborted(s, "no cost reported")  # the process lives: its total goes on
    g.record_cost(s, 0.10)
    assert "spend today $0.11" in g.describe()
    s.running = False
    g.record_aborted(s, "BridgeError")  # the process died: the next total starts again
    g.record_cost(s, 0.20)
    assert "spend today $0.32" in g.describe()


@pytest.mark.parametrize("value", [None, "1.0", float("nan"), float("inf"), -1.0, True, pytest.param(10 ** 400, id="huge")])
def test_invalid_costs_are_ignored(tmp_path, value):
    g = guard(tmp_path)
    g.record_cost(Session(), value)
    assert "spend today $0.00" in g.describe() and not (tmp_path / LEDGER_FILE).exists()


def test_sessions_are_tracked_separately(tmp_path):
    g = guard(tmp_path)
    a, b = Session(), Session()
    g.record_cost(a, 0.10)
    g.record_cost(b, 0.10)
    g.record_cost(a, 0.15)
    assert "spend today $0.25" in g.describe()


def test_daily_cap_blocks_and_lifts_the_next_day(tmp_path):
    clock = Clock(DAY1)
    g = guard(tmp_path, clock=clock, day=1.0)
    g.record_cost(Session(), 1.0)
    check = g.check()
    assert not check.ok and "daily spend cap" in check.reason
    clock.now = DAY2
    assert g.check().ok
    assert "this month $1.00" in g.describe()


def test_monthly_cap_blocks_until_next_month(tmp_path):
    clock = Clock(DAY1)
    g = guard(tmp_path, clock=clock, day=5.0, month=5.0)
    g.record_cost(Session(), 5.0)
    clock.now = DAY2
    check = g.check()
    assert not check.ok and "monthly spend cap" in check.reason
    clock.now = NEXT_MONTH
    assert g.check().ok


def test_ledger_is_shared_between_guards_and_private(tmp_path):
    guard(tmp_path).record_cost(Session(), 0.5)
    other = guard(tmp_path)  # another process
    assert "spend today $0.50" in other.describe()
    mode = stat.S_IMODE(os.stat(tmp_path / LEDGER_FILE).st_mode)
    assert mode == 0o600


def test_a_corrupt_ledger_refuses_until_it_is_moved_away(tmp_path):
    """Tiefen-Audit T-07: counting from zero would lift the caps; moving the file away is a conscious step."""
    (tmp_path / LEDGER_FILE).write_text("{not json")
    os.chmod(tmp_path / LEDGER_FILE, 0o600)
    check = guard(tmp_path).check()
    assert not check.ok and "spend.json" in check.reason and "moved away" in check.reason
    (tmp_path / LEDGER_FILE).rename(tmp_path / "spend.json.broken")
    assert guard(tmp_path).check().ok


@pytest.mark.parametrize("key", ["day_usd", "month_usd"])
@pytest.mark.parametrize("value", ["2.90", None, -1, True, float("nan"), pytest.param(10 ** 400, id="huge")])
def test_a_ledger_with_an_invalid_amount_refuses_like_an_unreadable_one(tmp_path, key, value):
    g = guard(tmp_path)
    g.record_cost(Session(), 1.0)
    data = json.loads((tmp_path / LEDGER_FILE).read_text())
    data[key] = value
    (tmp_path / LEDGER_FILE).write_text(json.dumps(data))
    before = (tmp_path / LEDGER_FILE).read_text()
    check = guard(tmp_path).check()
    assert not check.ok and "spend.json" in check.reason
    g.record_cost(Session(), 1.0)
    assert (tmp_path / LEDGER_FILE).read_text() == before  # and it is not overwritten


def test_an_invalid_amount_of_a_past_month_does_not_matter(tmp_path):
    g = guard(tmp_path)
    g.record_cost(Session(), 1.0)
    data = json.loads((tmp_path / LEDGER_FILE).read_text())
    data.update(day_usd="x", month_usd="x")
    (tmp_path / LEDGER_FILE).write_text(json.dumps(data))
    assert guard(tmp_path, clock=Clock(NEXT_MONTH)).check().ok


def test_a_lock_that_cannot_be_opened_keeps_the_answer_and_stops_paid_turns(tmp_path):
    (tmp_path / "spend.lock").mkdir()  # os.open fails, as with a wrong owner or a full disk
    g = guard(tmp_path)
    assert guarded_send(Session(totals=[0.2]), "question", g).text == "ok"
    check = g.check()
    assert not check.ok and "could not be saved" in check.reason


def test_the_check_refuses_while_the_lock_cannot_be_opened(tmp_path):
    """The cost of the turn could not be booked, so it would run outside the caps: known before it starts."""
    lock = tmp_path / "spend.lock"
    lock.mkdir()
    g = guard(tmp_path)
    check = g.check()
    assert not check.ok and "spend.lock" in check.reason
    lock.rmdir()
    assert g.check().ok  # nothing was spent meanwhile: no restart needed


def test_a_lock_that_fails_while_a_notice_is_reopened_does_not_break_the_turn(tmp_path):
    def notice(percent, ledger):
        (tmp_path / "spend.lock").unlink()
        (tmp_path / "spend.lock").mkdir()
        return False

    g = guard(tmp_path, day=100.0, month=10.0, on_threshold=notice)
    assert g.record_cost(Session(), 6.0) is True


def test_thresholds_fire_once_per_month(tmp_path):
    seen = []
    clock = Clock(DAY1)
    g = guard(tmp_path, clock=clock, day=100.0, month=10.0, on_threshold=lambda p, ledger: seen.append(p))
    s = Session()
    g.record_cost(s, 4.0)
    g.record_cost(s, 6.0)   # 60 %: 50 fires
    g.record_cost(s, 9.0)   # 90 %: 80 fires
    g.record_cost(s, 9.5)   # nothing new
    g.record_cost(s, 10.0)  # 100 %
    assert seen == [50, 80, 100]
    clock.now = NEXT_MONTH
    g.record_cost(Session(), 6.0)
    assert seen == [50, 80, 100, 50]


def test_failing_threshold_notice_does_not_break_the_turn(tmp_path):
    def boom(percent, ledger):
        raise RuntimeError("no channel")
    g = guard(tmp_path, month=1.0, on_threshold=boom)
    g.record_cost(Session(), 2.0)
    assert not g.check().ok


def test_an_undelivered_threshold_notice_is_repeated_with_the_next_booking(tmp_path):
    """Review ML-02: a threshold that reached nobody must not count as reported."""
    seen = []
    state = {"up": False}

    def notice(percent, ledger):
        seen.append(percent)
        return state["up"]

    g = guard(tmp_path, day=100.0, month=10.0, on_threshold=notice)
    s = Session()
    g.record_cost(s, 6.0)                   # 60 %: 50 fires, nobody took it
    assert seen == [50]
    assert json.loads((tmp_path / LEDGER_FILE).read_text())["warned"] == []
    g.record_cost(s, 6.5)                   # next booking repeats it
    assert seen == [50, 50]
    state["up"] = True
    g.record_cost(s, 7.0)                   # delivered now
    g.record_cost(s, 7.5)                   # and not again
    assert seen == [50, 50, 50]
    assert json.loads((tmp_path / LEDGER_FILE).read_text())["warned"] == [50]


def test_a_raising_threshold_notice_is_repeated_too(tmp_path):
    calls = []

    def boom(percent, ledger):
        calls.append(percent)
        raise RuntimeError("no channel")

    g = guard(tmp_path, day=100.0, month=10.0, on_threshold=boom)
    s = Session()
    g.record_cost(s, 6.0)
    g.record_cost(s, 6.1)
    assert calls == [50, 50]


def test_only_the_undelivered_threshold_is_reopened(tmp_path):
    """50 and 80 fire together; 50 is taken, 80 is not: 50 stays reported, 80 comes back."""
    seen = []

    def notice(percent, ledger):
        seen.append(percent)
        return percent == 50

    g = guard(tmp_path, day=100.0, month=10.0, on_threshold=notice)
    g.record_cost(Session(), 9.0)
    assert seen == [50, 80]
    assert json.loads((tmp_path / LEDGER_FILE).read_text())["warned"] == [50]
    g.record_cost(Session(), 0.1)
    assert seen == [50, 80, 80]


def test_reopening_keeps_bookings_of_the_notice_window(tmp_path):
    """The reopen reloads the ledger: a booking made while the notice was being sent is not lost."""
    other = guard(tmp_path, day=100.0, month=10.0)

    def notice(percent, ledger):
        other.record_cost(Session(), 1.0)   # another process books during the delivery
        return False

    g = guard(tmp_path, day=100.0, month=10.0, on_threshold=notice)
    g.record_cost(Session(), 6.0)
    data = json.loads((tmp_path / LEDGER_FILE).read_text())
    assert data["month_usd"] == pytest.approx(7.0) and data["warned"] == []


def test_reset_never_lifts_the_cap(tmp_path):
    g = guard(tmp_path, day=1.0)
    g.record_cost(Session(), 1.0)
    g.reset()
    assert not g.check().ok


def test_guarded_send_books_each_turn(tmp_path):
    g = guard(tmp_path)
    s = Session(totals=[0.10, 0.25])
    guarded_send(s, "one", g)
    guarded_send(s, "two", g)
    assert "spend today $0.25" in g.describe()


# --- audit T-07/T-08: an aborted turn is booked flat ---------------------------------------------


class Failing(Session):
    """A turn whose message was sent (or not) and that then fails without a result."""

    def __init__(self, error, sent=True, events=()):
        super().__init__(events=events)
        self.error = error
        self.turn_sent = sent

    def send(self, text, on_event=None):
        for event in self.events:
            on_event(event)
        raise self.error


def test_record_aborted_books_the_flat_amount_and_counts_towards_the_caps(tmp_path):
    g = guard(tmp_path, day=1.0)
    g.record_aborted(Session(), "BridgeError")
    assert "spend today $0.50" in g.describe() and g.check().ok
    g.record_aborted(Session(), "BridgeError")
    assert not g.check().ok  # two aborted turns reach the daily cap of 1.0
    assert SpendGuard(3.0, 40.0, tmp_path, aborted_usd=0.1).aborted_usd == 0.1


def test_record_aborted_never_overwrites_a_ledger_it_cannot_read(tmp_path):
    (tmp_path / LEDGER_FILE).write_text("{not json")
    os.chmod(tmp_path / LEDGER_FILE, 0o600)
    g = guard(tmp_path)
    g.record_aborted(Session(), "BridgeError")
    assert (tmp_path / LEDGER_FILE).read_text() == "{not json" and not g.check().ok


@pytest.mark.parametrize("error", [BridgeError("Claude Code exited (3)"), TurnDeadlineExceeded("too long"),
                                   SafetyStop("a hook ran"), RuntimeError("boom")])
def test_guarded_send_books_an_aborted_turn_flat_and_reraises(tmp_path, error):
    g = guard(tmp_path)
    with pytest.raises(type(error)):
        guarded_send(Failing(error), "question", g)
    assert "spend today $0.50" in g.describe()
    assert "question" not in (tmp_path / LEDGER_FILE).read_text()


def test_guarded_send_books_a_tripwire_stop_inside_the_stream(tmp_path):
    g = guard(tmp_path)
    hook = {"type": "system", "subtype": "hook_started"}
    session = Failing(BridgeError("unused"), events=[hook])  # the stream watch raises SafetyStop on the hook event
    with pytest.raises(SafetyStop):
        guarded_send(session, "question", g)
    assert "spend today $0.50" in g.describe()


def test_guarded_send_does_not_book_when_nothing_was_sent(tmp_path):
    g = guard(tmp_path)
    with pytest.raises(BridgeError):
        guarded_send(Failing(BridgeError("Claude Code not found"), sent=False), "question", g)
    with pytest.raises(SafetyStop):
        guarded_send(Failing(UnexpectedOutput("output outside a turn")), "question", g)  # raised before writing
    assert "spend today $0.00" in g.describe() and not (tmp_path / LEDGER_FILE).exists()


def test_a_result_without_a_cost_figure_is_booked_flat_but_a_free_one_is_not(tmp_path):
    g = guard(tmp_path)
    session = Session(totals=[0.0, None])
    session.turn_sent = True
    guarded_send(session, "one", g)   # a figure of 0: nothing to book
    assert "spend today $0.00" in g.describe()
    guarded_send(session, "two", g)   # no figure at all: the turn may have cost something
    assert "spend today $0.50" in g.describe()


def test_ctrl_c_in_a_turn_is_booked_and_stops_the_process(tmp_path):
    g = guard(tmp_path)
    session = Failing(KeyboardInterrupt())
    closed = []
    session.close = lambda timeout_s=10: closed.append(timeout_s)
    with pytest.raises(KeyboardInterrupt):
        guarded_send(session, "question", g)
    assert "spend today $0.50" in g.describe() and closed == [0]


def test_the_subscription_guard_ignores_aborted_turns(tmp_path):
    guard_ = QuotaGuard(0.9, tmp_path / "quota.json")
    with pytest.raises(BridgeError):
        guarded_send(Failing(BridgeError("died")), "question", guard_)  # no record_aborted: no error, no booking


def test_a_deadline_hit_with_the_real_bridge_is_booked(tmp_path):
    """End to end: a chatty turn runs into the total deadline and the ledger holds the flat amount."""
    import stat
    import sys

    fake = Path(__file__).resolve().parent / "fake_claude.py"
    wrapper = tmp_path / "claude"
    wrapper.write_text(f"#!/bin/sh\nexec {sys.executable} {fake} \"$@\"\n")
    wrapper.chmod(wrapper.stat().st_mode | stat.S_IEXEC)
    config = BridgeConfig(workdir=tmp_path / "work", config_dir=tmp_path / "cfg", claude_bin=str(wrapper),
                          api_key=KEY, turn_deadline_s=1)
    session = ClaudeSession(config, extra_env={"FAKE_CLAUDE_API_KEY_SOURCE": "ANTHROPIC_API_KEY"}, turn_timeout_s=30)
    g = guard(tmp_path / "state")
    try:
        with pytest.raises(TurnDeadlineExceeded):
            guarded_send(session, "CHATTER 20", g)
    finally:
        session.close()
    assert "spend today $0.50" in g.describe()


def test_ledger_content_has_no_prompt_text(tmp_path):
    g = guard(tmp_path)
    guarded_send(Session(totals=[0.1]), "secret customer question", g)
    assert "secret customer question" not in (tmp_path / LEDGER_FILE).read_text()
    assert json.loads((tmp_path / LEDGER_FILE).read_text())["version"] == 1


# --- configuration and factory ------------------------------------------------------------------


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PA_STATE_DIR", str(tmp_path / "state"))
    for name in ("PA_ACCESS_MODE", "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN",
                 "PA_SPEND_CAP_DAY_USD", "PA_SPEND_CAP_MONTH_USD"):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def test_factory_picks_the_guard_for_the_access_mode(env):
    assert isinstance(make_guard(Config.from_env()), QuotaGuard)
    env.setenv("PA_ACCESS_MODE", "api")
    env.setenv("ANTHROPIC_API_KEY", KEY)
    env.setenv("PA_SPEND_CAP_MONTH_USD", "20")
    env.setenv("PA_SPEND_CAP_DAY_USD", "2.5")
    g = make_guard(Config.from_env())
    assert isinstance(g, SpendGuard) and g.cap_month == 20.0 and g.cap_day == 2.5


@pytest.mark.parametrize("day,month", [("0", "40"), ("50", "40"), ("1", "0"), ("1", "20000")])
def test_invalid_caps_are_errors(env, day, month):
    env.setenv("PA_SPEND_CAP_DAY_USD", day)
    env.setenv("PA_SPEND_CAP_MONTH_USD", month)
    with pytest.raises(ConfigError, match="PA_SPEND_CAP"):
        Config.from_env()


def test_factory_guard_sends_threshold_notices(env, monkeypatch):
    sent = []

    class FakeNotifier:
        @classmethod
        def from_config(cls, config, **kw):
            return cls()

        def send_now(self, kind, build, key=None, exclude=(), need_all=True, strict=False):
            sent.append((kind, build(None), key, strict))
            return True

    import personal_agent.notify as notify
    monkeypatch.setattr(notify, "Notifier", FakeNotifier)
    env.setenv("PA_ACCESS_MODE", "api")
    env.setenv("ANTHROPIC_API_KEY", KEY)
    env.setenv("PA_SPEND_CAP_MONTH_USD", "2")
    env.setenv("PA_SPEND_CAP_DAY_USD", "2")
    g = make_guard(Config.from_env())
    g.record_cost(Session(), 1.2)
    assert sent and sent[0][0] == "alert" and "50 %" in sent[0][1] and sent[0][2] == "spend-50"
    assert sent[0][3] is True  # strict: a channel that is down must read as not delivered (ML-02)
