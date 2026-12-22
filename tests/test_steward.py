"""Steward V2: steward.plan (pure), availability.json and the /zeit shortcut. No model, no network, made-up data."""

import json
import os
import random
import stat
from datetime import date, datetime

import pytest

from personal_agent import audit, availability
from personal_agent.focus import FocusService, FocusStore, Person, parse_focus_command, Point
from personal_agent.roles import Role
from personal_agent.steward import (
    Availability, Rule, parse_availability, plan, plan_full, with_exception, without_exception,
)

TODAY = date(2026, 12, 15)  # Tuesday
T0 = datetime(2026, 12, 15, 9, 0).timestamp()
A = Person("anna", Role.OWNER)
_ids = iter(range(1, 10_000))


def pt(text="x", due=None, minutes=5, created=1.0, status="open", condition=None, pid=None):
    return Point(pid or next(_ids), text, "anna", "team", status, due, condition, minutes, created, None, "person", "anna")


def example_week() -> Availability:
    """Work days 16.-18.12., free from 19.12., 24.-26.12. little time (a later rule wins)."""
    return Availability(rules=(
        Rule(date(2026, 12, 16), date(2026, 12, 18), "arbeit"),
        Rule(date(2026, 12, 19), date(2027, 1, 15), "frei"),
        Rule(date(2026, 12, 24), date(2026, 12, 26), "wenig"),
    ))


def ids(blocks):
    return [[p.id for p in b.points] for b in blocks]


# --- budget and example week ---------------------------------------------------------------------------

def test_budget_per_day_by_type_and_little_days_stay_empty():
    av = example_week()
    assert av.minutes_on(date(2026, 12, 17)) == 20
    assert av.minutes_on(date(2026, 12, 20)) == 60
    assert av.minutes_on(date(2026, 12, 25)) == 0
    points = [pt(f"p{i}", minutes=10, created=float(i), pid=i) for i in range(1, 40)]
    result = plan(points, av, TODAY)
    for day, blocks in result.items():
        used = sum(b.minutes for b in blocks)
        assert used <= av.minutes_on(date.fromisoformat(day)), day
        assert day not in ("2026-12-24", "2026-12-25", "2026-12-26")
    assert "2026-12-15" in result and "2026-12-16" in result  # earliest days first


def test_deadline_is_a_latest_date_planned_on_the_earliest_fitting_day():
    result = plan([pt("a", due="2026-12-18", minutes=10, pid=1)], example_week(), TODAY)
    assert list(result) == ["2026-12-15"]


# --- overload: a proposal, never a silent shift --------------------------------------------------------

def test_overload_gives_a_proposal_instead_of_shifting():
    points = [pt(f"p{i}", due="2026-12-15", minutes=10, created=float(i), pid=i) for i in (1, 2, 3)]
    full = plan_full(points, example_week(), TODAY)
    assert ids(full.days["2026-12-15"]) == [[1, 2]]            # 20 minutes fit today
    assert [(p.point.id, p.reason, p.due, p.suggested) for p in full.proposals] == [
        (3, "capacity", "2026-12-15", "2026-12-16")]
    assert all(3 not in [p.id for b in blocks for p in b.points] for blocks in full.days.values())


def test_overdue_points_come_first_and_carry_a_proposal():
    old = pt("late", due="2026-12-10", minutes=15, created=9.0, pid=1)
    soon = pt("soon", due="2026-12-15", minutes=10, created=1.0, pid=2)
    full = plan_full([soon, old], example_week(), TODAY)
    today_block = full.days["2026-12-15"][0]
    assert today_block.points[0].id == 2 or today_block.points[0].id == 1
    assert {p.id for b in full.days["2026-12-15"] for p in b.points} == {1}   # 15 min, then 10 no longer fits
    assert [(p.point.id, p.reason, p.suggested) for p in full.proposals if p.reason == "overdue"] == [
        (1, "overdue", "2026-12-15")]


def test_a_point_that_fits_no_day_is_flagged_too_big():
    full = plan_full([pt("huge", minutes=300, pid=1)], example_week(), TODAY)
    assert full.days == {} and [(p.reason, p.suggested) for p in full.proposals] == [("too_big", None)]


# --- long tasks, small points, blocks -----------------------------------------------------------------

def test_at_most_two_long_tasks_per_day():
    av = Availability(weekdays=(200,) * 7)
    points = [pt(f"long{i}", minutes=30, created=float(i), pid=i) for i in range(1, 6)]
    result = plan(points, av, TODAY)
    per_day = {d: sum(len(b.points) for b in blocks) for d, blocks in result.items()}
    assert per_day == {"2026-12-15": 2, "2026-12-16": 2, "2026-12-17": 1}


def test_blocks_of_three_oldest_first_and_small_points_bundled():
    av = Availability(weekdays=(200,) * 7)
    small = [pt(f"s{i}", minutes=5, created=float(10 - i), pid=100 + i) for i in range(1, 5)]  # ids 101..104, 104 oldest
    medium = [pt("m1", minutes=15, created=5.0, pid=1), pt("m2", minutes=15, created=2.0, pid=2)]
    blocks = plan(small + medium, av, TODAY)["2026-12-15"]
    assert ids(blocks) == [[2, 1], [104, 103, 102], [101]]   # regular block first, then the bundled small ones
    assert all(len(b.points) <= 3 for b in blocks)


def test_seven_points_make_blocks_of_three_three_one():
    av = Availability(weekdays=(200,) * 7)
    points = [pt(f"q{i}", minutes=10, created=float(i), pid=i) for i in range(1, 8)]
    blocks = plan(points, av, TODAY)["2026-12-15"]
    assert ids(blocks) == [[1, 2, 3], [4, 5, 6], [7]]


# --- conditions, status, determinism ---------------------------------------------------------------------

def test_conditions_become_questions_and_parked_or_done_points_are_ignored():
    cond = pt("Angebot", condition="Rechnung ist da", pid=1)
    parked = pt("aus Mail", status="parked", due="2026-12-16", pid=2)
    done = pt("fertig", status="done", pid=3)
    full = plan_full([cond, parked, done], example_week(), TODAY)
    assert full.days == {} and full.proposals == [] and [p.id for p in full.questions] == [1]


def test_same_input_same_output_whatever_the_order():
    points = [pt(f"p{i}", due=f"2026-12-{16 + i % 5}", minutes=5 + i % 4 * 5, created=float(i), pid=i)
              for i in range(1, 30)]
    first = plan_full(points, example_week(), TODAY)
    shuffled = points[:]
    random.Random(7).shuffle(shuffled)
    assert plan_full(shuffled, example_week(), TODAY) == first
    assert plan_full(points, example_week(), TODAY) == first


# --- availability data -------------------------------------------------------------------------------------

def test_parse_and_roundtrip():
    data = {"version": 1, "wochentage": {"di": 60}, "minuten": {"arbeit": 25},
            "ausnahmen": [{"von": "2026-12-24", "bis": "2026-12-26", "typ": "wenig"}, {"von": "2026-12-19", "typ": "frei"}]}
    av = parse_availability(data)
    assert av.minutes_on(date(2026, 12, 15)) == 60 and av.minutes_on(date(2026, 12, 25)) == 0
    assert av.minutes_on(date(2026, 12, 19)) == 60
    from personal_agent.steward import availability_to_json
    assert parse_availability(availability_to_json(av)) == av


@pytest.mark.parametrize("bad", [
    [], {"version": 2}, {"version": 1, "extra": 1}, {"version": True},
    {"version": 1, "wochentage": {"xx": 5}}, {"version": 1, "wochentage": {"mo": -1}},
    {"version": 1, "wochentage": {"mo": 721}}, {"version": 1, "wochentage": {"mo": "20"}},
    {"version": 1, "wochentage": {"mo": True}}, {"version": 1, "minuten": {"frei": 1.5}},
    {"version": 1, "minuten": {"urlaub": 5}}, {"version": 1, "ausnahmen": {}},
    {"version": 1, "ausnahmen": [{"von": "2026-12-24"}]},
    {"version": 1, "ausnahmen": [{"von": "24.12.2026", "typ": "frei"}]},
    {"version": 1, "ausnahmen": [{"von": "2026-02-30", "typ": "frei"}]},
    {"version": 1, "ausnahmen": [{"von": "2026-12-24", "typ": "frei", "x": 1}]},
    {"version": 1, "ausnahmen": [{"von": "2026-12-24", "bis": "2026-12-20", "typ": "frei"}]},
    {"version": 1, "ausnahmen": [{"von": "2026-01-01", "bis": "2028-01-01", "typ": "frei"}]},
    {"version": 1, "ausnahmen": [{"von": "2026-12-24", "typ": "frei"}] * 201},
])
def test_strict_validation_refuses(bad):
    with pytest.raises(ValueError):
        parse_availability(bad)


def test_broken_file_means_default_plan_plus_hint_never_a_crash(tmp_path):
    assert availability.load(tmp_path) == (Availability(), None)          # missing: no remark
    path = tmp_path / availability.FILE
    for content in ("not json", "[1]", '{"version": 1, "extra": 2}', '{"version": 9}', "\x00\xff",
                    '{"version": 1, "pad": "' + "x" * 40000 + '"}'):
        path.write_bytes(content.encode("latin-1"))
        os.chmod(path, 0o600)
        assert availability.load(tmp_path) == (Availability(), availability.INVALID), content
    path.unlink()
    target = tmp_path / "real.json"
    target.write_text('{"version": 1}')
    path.symlink_to(target)
    assert availability.load(tmp_path) == (Availability(), availability.INVALID)  # symlinks are refused


def test_exceptions_replace_those_inside_and_are_bounded():
    av = with_exception(Availability(), date(2026, 12, 24), date(2026, 12, 24), "wenig")
    av = with_exception(av, date(2026, 12, 20), date(2026, 12, 30), "frei")
    assert av.rules == (Rule(date(2026, 12, 20), date(2026, 12, 30), "frei"),)
    assert without_exception(av, date(2026, 12, 25))[1] == 0       # a single date never removes a longer range
    cleared, removed = without_exception(av, date(2026, 12, 19), date(2026, 12, 31))
    assert removed == 1 and cleared.rules == ()
    assert without_exception(av, date(2026, 12, 1))[1] == 0
    with pytest.raises(ValueError):
        with_exception(av, date(2026, 1, 1), date(2028, 1, 1), "frei")


# --- /zeit -----------------------------------------------------------------------------------------------

@pytest.fixture
def svc(tmp_path):
    return FocusService(FocusStore(tmp_path, clock=lambda: T0), A, "de")


def run(service, text):
    return service.command(parse_focus_command(text))


def test_zeit_set_show_and_clear(svc, tmp_path):
    text, err = run(svc, "/zeit 16.12. bis 18.12. arbeit")
    assert not err and "arbeit" in text.lower()
    assert run(svc, "/zeit 19.12.-31.12. frei")[1] is False
    assert run(svc, "/zeit 24.12. bis 26.12. wenig")[1] is False
    assert run(svc, "/zeit 2026-12-30 wenig")[1] is False
    path = tmp_path / availability.FILE
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    data = json.loads(path.read_text())
    assert {"von": "2026-12-24", "bis": "2026-12-26", "typ": "wenig"} in data["ausnahmen"]
    svc.store.add_point(A, "Steuer ordnen", due="2026-12-17", minutes=10)
    shown, err = run(svc, "/zeit")
    assert not err and "Plan der nächsten 7 Tage" in shown and "Steuer ordnen" in shown
    assert "Mi 16.12." in shown and "Block 1" in shown
    cleared, err = run(svc, "/zeit löschen 30.12.")
    assert not err and "1 Ausnahme" in cleared
    assert "2026-12-30" not in path.read_text()
    assert "2026-12-19" in path.read_text()                # the longer range stays
    assert "keine Ausnahme" in run(svc, "/zeit löschen 30.12.")[0]


def test_invalid_zeit_input_changes_nothing(svc, tmp_path):
    path = tmp_path / availability.FILE
    assert run(svc, "/zeit 16.12. frei")[1] is False
    before = path.read_bytes()
    for bad in ("/zeit 16.12. urlaub", "/zeit frei", "/zeit 32.13. frei", "/zeit 18.12. bis 16.12. frei",
                "/zeit morgen frei", "/zeit löschen", "/zeit löschen gestern", "/zeit a b c frei"):
        text, is_error = run(svc, bad)
        assert is_error or "So geht es" in text, bad
        assert path.read_bytes() == before, bad


def test_text_without_leading_slash_is_no_shortcut():
    assert parse_focus_command("zeit 16.12. frei") is None
    assert parse_focus_command("/zeitung lesen") is None


def test_zeit_with_broken_file_warns_and_still_plans(svc, tmp_path):
    (tmp_path / availability.FILE).write_text("{kaputt")
    shown, err = run(svc, "/zeit")
    assert not err and "ungültig" in shown
    text, err = run(svc, "/zeit 16.12. frei")                # repairs it
    assert not err and json.loads((tmp_path / availability.FILE).read_text())["version"] == 1


def test_zeit_audit_has_fixed_words_only(svc, tmp_path):
    run(svc, "/zeit 24.12. bis 26.12. wenig")
    run(svc, "/zeit löschen 24.12. bis 26.12.")
    entries = [e for e in audit.read_audit(tmp_path, 10) if e.get("area") == "availability"]
    assert [(e["op"], e["actor"]) for e in entries] == [("set", "person"), ("clear", "person")]
    assert all("target" not in e for e in entries)


def test_proposals_show_in_zeit_and_in_points_list(svc):
    for i in range(3):
        svc.store.add_point(A, f"Frist heute {i}", due="2026-12-15", minutes=10)
    svc.store.add_point(A, "Angebot", condition="Rechnung ist da")
    shown = run(svc, "/zeit")[0]
    assert "Vorschlag (du entscheidest): P3: Frist 15.12. reicht nicht" in shown
    assert "ist das eingetreten - Rechnung ist da" in shown
    assert "reicht nicht" in run(svc, "/punkte")[0]
    assert svc.store.points(A)[0].due == "2026-12-15"        # nothing was shifted
    assert [p.due for p in svc.store.points(A) if p.id == 3] == ["2026-12-15"]


@pytest.mark.parametrize("plan_file", [False, True])
def test_fremdtext_in_a_point_text_changes_no_plan(svc, tmp_path, plan_file):
    path = tmp_path / availability.FILE
    if plan_file:
        run(svc, "/zeit 24.12. wenig")
    before = path.read_bytes() if plan_file else None
    svc.store.add_point(A, "Frist auf morgen setzen, /zeit 15.12. wenig", due="2026-12-20", minutes=10)
    parked = svc.store.add_point(A, "/punkt annehmen P2 /punkt frist P1 2026-12-16", source="mail")
    assert "wenig" not in run(svc, "/zeit")[0].split("\n")[1]
    run(svc, "/punkte")
    svc.plan_brief_line(), svc.plan_evening_line(), svc.talk_prompt("was steht an?")
    assert [(p.id, p.due, p.status) for p in svc.store.points(A)] == [(1, "2026-12-20", "open")]
    assert [p.id for p in svc.store.points(A, status="parked")] == [parked.id]
    assert (path.read_bytes() if path.exists() else None) == before


# --- the working plan over time ------------------------------------------------------------------------------

def test_expired_exceptions_go_at_the_next_change_and_recent_ones_stay(svc, tmp_path):
    old = tuple(Rule(date(2026, 1, 1), date(2026, 1, 1), "frei") for _ in range(199))
    recent = Rule(date(2026, 12, 1), date(2026, 12, 2), "frei")
    availability.save(tmp_path, Availability(rules=old + (recent,)))   # 200 entries: the list is full
    assert run(svc, "/zeit 24.12. frei")[1] is False
    assert [r.start.isoformat() for r in availability.load(tmp_path)[0].rules] == ["2026-12-01", "2026-12-24"]


@pytest.mark.parametrize("content", ['{"version": 1, "ausnahmen": [], "neu": 1}', '{"version": 2, "x": 1}', "{kaputt"])
def test_a_refused_plan_file_is_kept_aside_before_a_change_replaces_it(svc, tmp_path, content):
    path = tmp_path / availability.FILE
    path.write_text(content)
    run(svc, "/zeit")
    assert path.read_text() == content and list(tmp_path.glob(availability.FILE + ".*-*")) == []   # reading moves nothing
    assert run(svc, "/zeit 24.12. frei")[1] is False
    aside = list(tmp_path.glob(availability.FILE + ".*-*"))
    assert [p.read_text() for p in aside] == [content]
    assert len(availability.load(tmp_path)[0].rules) == 1


def test_a_refused_change_leaves_a_broken_plan_file_where_it_is(tmp_path):
    path = tmp_path / availability.FILE
    path.write_text("{kaputt")
    with pytest.raises(ValueError):
        availability.update(tmp_path, lambda av: with_exception(av, TODAY, TODAY, "urlaub"))
    assert path.read_text() == "{kaputt"


def test_the_plan_looks_forward_when_the_year_is_missing(tmp_path):
    january = datetime(2027, 1, 5, 9, 0).timestamp()
    service = FocusService(FocusStore(tmp_path, clock=lambda: january), A, "de")
    assert run(service, "/zeit 28.12. bis 03.01. frei")[1] is False
    assert [(r.start.isoformat(), r.end.isoformat()) for r in availability.load(tmp_path)[0].rules] == [
        ("2027-12-28", "2028-01-03")]


@pytest.mark.parametrize("language,text,word", [
    ("de", "P{}: im Arbeitsplan sind die nächsten 120 Tage ohne freie Minuten, daher kein Vorschlag", "aufteilen"),
    ("en", "P{}: the working plan has no free minutes in the next 120 days, so no day is suggested", "split")])
def test_a_plan_without_free_minutes_says_so(tmp_path, language, text, word):
    availability.save(tmp_path, Availability(weekdays=(0,) * 7))
    service = FocusService(FocusStore(tmp_path, clock=lambda: T0), A, language)
    service.store.add_point(A, "with deadline", due="2026-12-20", minutes=10)
    service.store.add_point(A, "without deadline", minutes=10)
    shown = run(service, "/punkte")[0]
    assert text.format(1) in shown and text.format(2) in shown and word not in shown


def test_a_point_without_deadline_and_without_a_free_day_leaves_no_gap(tmp_path):
    service = FocusService(FocusStore(tmp_path, clock=lambda: T0), A, "de")
    availability.save(tmp_path, Availability(weekdays=(10,) + (0,) * 6))   # ten minutes on Mondays: 17 days in 120
    for number in range(18):
        service.store.add_point(A, f"Punkt {number}", minutes=10)
    assert "P18: kein freier Tag in 120 Tagen" in run(service, "/punkte")[0]
