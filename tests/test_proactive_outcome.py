"""Proactive agent P1c-1: acceptance measurement and automatic pause (no network, no model, time injected)."""

import json
import logging
from datetime import datetime, timedelta

import pytest

from personal_agent import proactive, proactive_outcome, proactive_tick
from personal_agent.config import Config
from personal_agent.focus import OWNER_ID, FocusStore, Person
from personal_agent.proactive_tick import ProactiveScheduler, wait_overdue_outcome
from personal_agent.statefiles import write_private_json

DAY = 86400
T0 = datetime(2026, 12, 18, 9, 0, 0).timestamp()  # Friday, after RUN_AFTER and outside the quiet hours
ME = Person(OWNER_ID)
RULE = proactive_tick.RULE_WAIT_OVERDUE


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
        self.sent.append((kind, build(Target()), key))

    def send_now(self, kind, build, *, key=None, **_):
        self.send(kind, build, key=key)
        return True


class Clock:
    def __init__(self, now=T0):
        self.now = now

    def __call__(self):
        return self.now


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for name in ("PA_PROACTIVE", "PA_PROACTIVE_DAILY_LIMIT", "PA_PROACTIVE_QUIET"):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


@pytest.fixture
def config(tmp_path):
    return Config(state_dir=tmp_path / "state", status_dir=tmp_path / "sessions", modules=("focus",), language="de")


def seed_sent(config, key, ts, rule=RULE, decision="sent"):
    """One journal line as `proactive.evaluate` writes it."""
    config.state_dir.mkdir(parents=True, exist_ok=True)
    proactive.append_journal(config.state_dir, datetime.fromtimestamp(ts),
                             proactive.Decision(rule, "V", decision, "ok", key))


def seed_outcomes(config, rows):
    """Verdicts straight into the state file: rows of (rule, send time, result)."""
    config.state_dir.mkdir(parents=True, exist_ok=True)
    outcomes = {f"{rule}|item{n}|{int(sent)}": {"rule": rule, "sent": sent, "result": result}
                for n, (rule, sent, result) in enumerate(rows)}
    assert write_private_json(config.state_dir, proactive_outcome.OUTCOME_FILE,
                              {"version": 1, "outcomes": outcomes}, prefix=".t-")


def spread(results, *, rule=RULE, first_days=14, step=2, now=T0):
    """Verdict rows from `first_days` ago on, one every `step` days."""
    return [(rule, now - (first_days - i * step) * DAY, result) for i, result in enumerate(results)]


def add_waiting(config, until, now=T0):
    config.state_dir.mkdir(parents=True, exist_ok=True)
    store = FocusStore(config.state_dir, clock=lambda: now)
    item, landed = store.add(ME, "Angebot", "focus")
    assert landed == "focus"
    store.set_waiting(ME, item.id, "Amt", until)
    return item.id, store


def paused(config):
    return proactive.read_paused(config.state_dir)


# --- verdicts ---------------------------------------------------------------------------------------------

def test_every_sent_line_gets_its_verdict_once_and_the_undecided_stay_open(config):
    for n in (1, 2, 3):
        seed_sent(config, f"item{n}", T0 - 5 * DAY)
    verdicts = {"item1": "accepted", "item2": "ignored"}
    calls = []

    def checker(cfg, key, sent_ts, now_ts):
        calls.append(key)
        return verdicts.get(key)

    first = proactive_outcome.update_outcomes(config, T0, {RULE: checker})
    assert first == {"accepted": 1, "ignored": 1}
    again = proactive_outcome.update_outcomes(config, T0 + DAY, {RULE: checker})
    assert again == {"accepted": 0, "ignored": 0}
    assert calls.count("item1") == 1 and calls.count("item2") == 1 and calls.count("item3") == 2  # open one is asked again
    verdicts["item3"] = "ignored"
    assert proactive_outcome.update_outcomes(config, T0 + 2 * DAY, {RULE: checker}) == {"accepted": 0, "ignored": 1}
    stored = proactive_outcome._load(config.state_dir)
    assert sorted(v["result"] for v in stored.values()) == ["accepted", "ignored", "ignored"]


def test_only_sent_lines_of_measured_rules_count(config):
    seed_sent(config, "item1", T0 - DAY, decision="dry")
    seed_sent(config, "item2", T0 - DAY, decision="suppressed")
    seed_sent(config, "item3", T0 - DAY, rule="other.rule")
    seed_sent(config, "item4", T0 - 70 * DAY)  # older than the keeping time

    def checker(*_):
        raise AssertionError("nothing to decide")

    assert proactive_outcome.update_outcomes(config, T0, {RULE: checker}) == {"accepted": 0, "ignored": 0}
    assert proactive_outcome.update_outcomes(config, T0, {}) == {"accepted": 0, "ignored": 0}
    assert not (config.state_dir / proactive_outcome.OUTCOME_FILE).exists()


def test_a_failing_checker_leaves_the_suggestion_open_and_logs_only_the_type(config, caplog):
    seed_sent(config, "item1", T0 - DAY)
    seed_sent(config, "item2", T0 - DAY)

    def checker(cfg, key, sent_ts, now_ts):
        if key == "item1":
            raise ValueError("geheimer Text")
        return "accepted"

    with caplog.at_level(logging.WARNING):
        counts = proactive_outcome.update_outcomes(config, T0, {RULE: checker})
    assert counts == {"accepted": 1, "ignored": 0}
    assert "ValueError" in caplog.text and "geheimer" not in caplog.text


def test_state_files_hold_ids_and_numbers_only(config):
    seed_sent(config, "item7", T0 - 5 * DAY)
    proactive_outcome.update_outcomes(config, T0, {RULE: lambda *_: "ignored"})
    raw = (config.state_dir / proactive_outcome.OUTCOME_FILE).read_text(encoding="utf-8")
    assert set(json.loads(raw)["outcomes"][next(iter(json.loads(raw)["outcomes"]))]) == {"rule", "sent", "result"}
    assert (config.state_dir / proactive_outcome.OUTCOME_FILE).stat().st_mode & 0o777 == 0o600


# --- the checker of "waiting overdue" ----------------------------------------------------------------------

def test_checker_taken_up_when_the_item_is_closed_dropped_or_re_dated(config):
    done_id, store = add_waiting(config, "2026-12-10")
    dropped_id, _ = add_waiting(config, "2026-12-10")
    dated_id, _ = add_waiting(config, "2026-12-10")
    store.complete(ME, done_id)
    store.drop(ME, dropped_id)
    store.set_waiting(ME, dated_id, "Amt", "2026-12-30")
    for item_id in (done_id, dropped_id, dated_id):
        assert wait_overdue_outcome(config, f"item{item_id}", T0 - DAY, T0) == "accepted"


def test_checker_ignored_only_after_three_days_still_overdue(config):
    item_id, _ = add_waiting(config, "2026-12-10")
    key = f"item{item_id}"
    assert wait_overdue_outcome(config, key, T0 - 2 * DAY, T0) is None
    assert wait_overdue_outcome(config, key, T0 - 3 * DAY, T0) == "ignored"


def test_checker_cannot_decide_without_data(config, tmp_path):
    assert wait_overdue_outcome(config, "item1", T0 - 5 * DAY, T0) is None            # no database yet
    add_waiting(config, "2026-12-10")
    assert wait_overdue_outcome(config, "garbage", T0 - 5 * DAY, T0) is None          # key of another shape
    no_focus = Config(state_dir=config.state_dir, status_dir=tmp_path / "s", modules=(), language="de")
    assert wait_overdue_outcome(no_focus, "item1", T0 - 5 * DAY, T0) is None          # module off


# --- the pause --------------------------------------------------------------------------------------------

def test_a_rule_taken_up_too_rarely_is_paused_for_thirty_days(config):
    seed_outcomes(config, spread(["accepted"] + ["ignored"] * 5))  # 1 of 6 = 17 %
    new = proactive_outcome.review(config.state_dir, T0)
    assert new == [{"rule": RULE, "accepted": 1, "ignored": 5}]
    entry = paused(config)[RULE]
    assert entry["since"] == T0 and entry["until"] == T0 + 30 * DAY and entry["reported"] is False
    assert proactive.is_paused(config.state_dir, RULE, T0 + 29 * DAY)
    assert not proactive.is_paused(config.state_dir, RULE, T0 + 30 * DAY)
    assert proactive_outcome.review(config.state_dir, T0 + DAY) == []  # a running pause is left alone


@pytest.mark.parametrize("results, why", [
    (["ignored"] * 4, "fewer than five decided"),
    (["accepted", "accepted", "ignored", "ignored", "ignored"], "40 % is enough"),
    (["accepted"] * 3 + ["ignored"] * 7, "30 % is enough"),
])
def test_no_pause_without_enough_data_or_with_enough_acceptance(config, results, why):
    seed_outcomes(config, spread(results, step=1))
    assert proactive_outcome.review(config.state_dir, T0) == [], why
    assert paused(config) == {}


def test_no_pause_before_fourteen_days_of_measuring(config):
    seed_outcomes(config, spread(["ignored"] * 6, first_days=10, step=1))
    assert proactive_outcome.review(config.state_dir, T0) == []


def test_old_verdicts_outside_the_window_do_not_count(config):
    rows = [(RULE, T0 - 40 * DAY, "ignored")] * 6          # old failures only
    rows = [(r, s - i, v) for i, (r, s, v) in enumerate(rows)]
    rows += spread(["accepted"] * 5, first_days=8, step=1)  # recent successes
    seed_outcomes(config, rows)
    assert proactive_outcome.review(config.state_dir, T0) == []


def test_after_a_pause_the_rule_is_measured_anew(config):
    seed_outcomes(config, spread(["ignored"] * 6))
    assert proactive_outcome.review(config.state_dir, T0)
    later = T0 + 31 * DAY                                   # pause over; the old verdicts lie before `since`
    assert proactive_outcome.review(config.state_dir, later) == []
    assert RULE in paused(config)                           # kept as the start of the new measuring
    rows = [(RULE, s, v) for (_, s, v) in spread(["ignored"] * 6)]
    rows += [(RULE, later - (13 - i) * DAY, "ignored") for i in range(6)]
    seed_outcomes(config, rows)                             # six new failures, but only 13 days of new data
    assert proactive_outcome.review(config.state_dir, later) == []
    much_later = later + 2 * DAY                            # now the new measuring is 15 days old
    # the sixth failure now lies outside the 14-day window, five remain
    assert proactive_outcome.review(config.state_dir, much_later) == [{"rule": RULE, "accepted": 0, "ignored": 5}]


def test_a_finished_pause_is_dropped_after_a_month_more(config):
    seed_outcomes(config, spread(["ignored"] * 6))
    proactive_outcome.review(config.state_dir, T0)
    seed_outcomes(config, [])
    proactive_outcome.review(config.state_dir, T0 + 62 * DAY)  # nothing stored: early exit keeps the table
    assert RULE in paused(config)
    seed_outcomes(config, [(RULE, T0 + 61 * DAY, "accepted")])
    proactive_outcome.review(config.state_dir, T0 + 62 * DAY)
    assert paused(config) == {}


def test_evaluate_honours_the_pause_in_every_mode(config):
    seed_outcomes(config, spread(["ignored"] * 6))
    proactive_outcome.review(config.state_dir, T0)
    registry = proactive_tick.build_registry("de")
    local = datetime.fromtimestamp(T0 + DAY)
    delivered = []

    def deliver(rule, text, key):
        delivered.append(key)

    for mode, expected in (("on", "suppressed"), ("dry", "dry")):
        pconfig = proactive.ProactiveConfig(mode=mode)
        decision = proactive.evaluate(registry, RULE, {"item": 3, "days": 2}, key=f"item{3}", state_dir=config.state_dir,
                                      config=pconfig, now=local, deliver=deliver)
        assert (decision.decision, decision.reason) == (expected, "rule_paused")
    assert delivered == []
    after = datetime.fromtimestamp(T0 + 31 * DAY)
    decision = proactive.evaluate(registry, RULE, {"item": 3, "days": 2}, key="item3", state_dir=config.state_dir,
                                  config=proactive.ProactiveConfig(mode="on"), now=after, deliver=deliver)
    assert decision.decision == "sent" and delivered == ["item3"]


def test_broken_state_files_never_crash_the_measurement(config):
    config.state_dir.mkdir(parents=True)
    for name in (proactive_outcome.OUTCOME_FILE, proactive.PAUSED_FILE):
        path = config.state_dir / name
        path.write_text("{not json", encoding="utf-8")
        path.chmod(0o600)
    seed_sent(config, "item1", T0 - 5 * DAY)
    assert proactive_outcome.review(config.state_dir, T0) == []
    assert proactive_outcome.pending_reports(config.state_dir, T0) == []
    assert not proactive.is_paused(config.state_dir, RULE, T0)
    assert proactive_outcome.update_outcomes(config, T0, {RULE: lambda *_: "ignored"}) == {"accepted": 0, "ignored": 1}


def test_a_missing_state_directory_is_not_an_error(tmp_path):
    missing = tmp_path / "nowhere"
    assert proactive_outcome.review(missing, T0) == []
    assert proactive_outcome.pending_reports(missing, T0) == []
    proactive_outcome.mark_reported(missing, RULE)


def test_the_notice_is_pending_until_marked_reported(config):
    seed_outcomes(config, spread(["ignored"] * 6))
    proactive_outcome.review(config.state_dir, T0)
    assert proactive_outcome.pending_reports(config.state_dir, T0) == [{"rule": RULE, "accepted": 0, "ignored": 6}]
    proactive_outcome.mark_reported(config.state_dir, RULE)
    proactive_outcome.mark_reported(config.state_dir, RULE)  # twice is the same
    proactive_outcome.mark_reported(config.state_dir, "unknown.rule")
    assert proactive_outcome.pending_reports(config.state_dir, T0) == []
    assert proactive_outcome.pending_reports(config.state_dir, T0 + 40 * DAY) == []


# --- the notice text --------------------------------------------------------------------------------------

def test_the_notice_is_a_fixed_template_with_numbers_and_the_rule_id():
    facts = proactive_outcome.pause_facts({"rule": RULE, "accepted": 1, "ignored": 5})
    assert facts == {"rule": RULE, "percent": 17, "accepted": 1, "total": 6}
    de = proactive.render(proactive_outcome.pause_rule("de"), facts)
    en = proactive.render(proactive_outcome.pause_rule("fr"), facts)  # unknown language: English
    assert RULE in de and "17 %" in de and "1 von 6" in de
    assert "taken up" in en and "1 of 6" in en
    assert proactive_outcome.pause_facts({"rule": RULE})["percent"] == 0


# --- in the daily run -------------------------------------------------------------------------------------

def run_scheduler(config, clock, notifier, checkers=None):
    sched = ProactiveScheduler(config, notifier=notifier, clock=clock,
                               checkers={RULE: lambda *_: "ignored"} if checkers is None else checkers)
    sched.tick()
    return sched


def test_the_daily_run_pauses_reports_once_and_holds_the_suggestions_back(config, _env):
    _env.setenv("PA_PROACTIVE", "on")
    for i in range(6):
        seed_sent(config, f"item{100 + i}", T0 - (14 - 2 * i) * DAY)
    item_id, _ = add_waiting(config, "2026-12-10")
    notifier, clock = Notifier(), Clock()
    run_scheduler(config, clock, notifier)
    kinds = [(kind, key) for kind, _, key in notifier.sent]
    assert kinds == [("info", f"proactive_{proactive_outcome.RULE_PAUSE}_{RULE}")]  # the notice, not the suggestion
    assert "pausiert" in notifier.sent[0][1] and RULE in notifier.sent[0][1]
    lines = {(e["rule"], e["decision"], e["reason"]) for e in proactive.read_journal(config.state_dir)}
    assert (RULE, "suppressed", "rule_paused") in lines
    assert (proactive_outcome.RULE_PAUSE, "sent", "ok") in lines
    assert paused(config)[RULE]["reported"] is True
    clock.now = T0 + DAY
    run_scheduler(config, clock, notifier)
    assert len(notifier.sent) == 1                       # reported once; the suggestion stays paused
    clock.now = T0 + 31 * DAY
    run_scheduler(config, clock, notifier)
    assert [k for _, _, k in notifier.sent][-1] == f"proactive_{RULE}_item{item_id}"  # the pause is over


def test_dry_mode_pauses_but_keeps_the_notice_for_when_it_goes_live(config, _env):
    _env.setenv("PA_PROACTIVE", "dry")
    for i in range(6):
        seed_sent(config, f"item{100 + i}", T0 - (14 - 2 * i) * DAY)
    notifier, clock = Notifier(), Clock()
    run_scheduler(config, clock, notifier)
    assert notifier.sent == []
    assert paused(config)[RULE]["reported"] is False
    _env.setenv("PA_PROACTIVE", "on")
    clock.now = T0 + DAY
    run_scheduler(config, clock, notifier)
    assert [k for _, _, k in notifier.sent] == [f"proactive_{proactive_outcome.RULE_PAUSE}_{RULE}"]


def test_a_notice_that_waits_for_the_next_brief_is_not_sent_again(config, _env):
    _env.setenv("PA_PROACTIVE", "on")
    _env.setenv("PA_PROACTIVE_QUIET", "9-8")  # 09:00 lies inside
    for i in range(6):
        seed_sent(config, f"item{100 + i}", T0 - (14 - 2 * i) * DAY)
    notifier, clock = Notifier(), Clock()
    run_scheduler(config, clock, notifier)
    assert notifier.sent == [] and paused(config)[RULE]["reported"] is True
    assert "pausiert" in proactive.collected_lines(config.state_dir, datetime.fromtimestamp(T0 + 60))[0]
    _env.delenv("PA_PROACTIVE_QUIET")
    clock.now = T0 + DAY
    run_scheduler(config, clock, notifier)
    assert notifier.sent == []


def test_a_notice_that_could_not_be_kept_is_tried_again_the_next_day(config, _env):
    _env.setenv("PA_PROACTIVE", "on")
    _env.setenv("PA_PROACTIVE_QUIET", "9-8")
    for i in range(6):
        seed_sent(config, f"item{100 + i}", T0 - (14 - 2 * i) * DAY)
    notifier, clock = Notifier(), Clock()
    with _env.context() as broken:
        broken.setattr(proactive, "_store_collected", lambda *_a: False)
        run_scheduler(config, clock, notifier)
    assert notifier.sent == [] and paused(config)[RULE]["reported"] is False
    _env.delenv("PA_PROACTIVE_QUIET")
    clock.now = T0 + DAY
    run_scheduler(config, clock, notifier)
    assert len(notifier.sent) == 1 and paused(config)[RULE]["reported"] is True


def test_a_failing_measurement_never_stops_the_suggestions(config, _env, monkeypatch, caplog):
    _env.setenv("PA_PROACTIVE", "on")
    item_id, _ = add_waiting(config, "2026-12-10")

    def boom(*_):
        raise RuntimeError("geheimer Text")

    monkeypatch.setattr(proactive_outcome, "update_outcomes", boom)
    notifier = Notifier()
    with caplog.at_level(logging.WARNING):
        sched = run_scheduler(config, Clock(), notifier)
    assert [k for _, _, k in notifier.sent] == [f"proactive_{RULE}_item{item_id}"]
    assert "RuntimeError" in caplog.text and "geheimer" not in caplog.text
    state = proactive_tick.read_private_json(config.state_dir, proactive_tick.STATE_FILE, 4096, 1)
    assert state["counts"].get("measure_failed") == 1 and sched is not None


def test_a_real_suggestion_is_measured_through_the_whole_chain(config, _env):
    _env.setenv("PA_PROACTIVE", "on")
    item_id, store = add_waiting(config, "2026-12-10")
    notifier, clock = Notifier(), Clock()
    sched = ProactiveScheduler(config, notifier=notifier, clock=clock)  # the real checkers
    sched.tick()
    assert len(notifier.sent) == 1
    store.complete(ME, item_id)                           # Marco took it up
    clock.now = T0 + DAY
    sched.tick()
    stored = proactive_outcome._load(config.state_dir)
    assert [v["result"] for v in stored.values()] == ["accepted"]
    assert datetime.fromtimestamp(clock.now) - datetime.fromtimestamp(T0) == timedelta(days=1)
