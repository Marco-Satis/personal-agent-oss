"""Steward V0: open points with a deadline or a condition (table "points", migration 4), no model, no network."""

import sqlite3
from datetime import datetime

import pytest

from personal_agent import audit
from personal_agent.focus import (
    DB_FILE, MIGRATIONS, FocusError, FocusService, FocusStore, Person, parse_focus_command, tool_command,
)
from personal_agent.roles import Role

A = Person("anna", Role.OWNER)
B = Person("ben", Role.OWNER)
T0 = datetime(2026, 12, 15, 9, 0).timestamp()  # Tuesday 15.12.2026


@pytest.fixture
def store(tmp_path):
    return FocusStore(tmp_path, clock=lambda: T0)


@pytest.fixture
def svc(store):
    return FocusService(store, A, "de")


def run(service, text, source=None):
    return service.command(parse_focus_command(text), source)


# --- migration 3 -> 4 ------------------------------------------------------------------------------------


def test_a_version_3_database_gets_the_new_tables_without_losing_data(tmp_path):
    conn = sqlite3.connect(tmp_path / DB_FILE)
    for statement in "".join(MIGRATIONS[:3]).split(";"):
        if statement.strip():
            conn.execute(statement)
    conn.execute("PRAGMA user_version = 3")
    conn.execute("INSERT INTO items (text, list, owner, visibility, created_by, created_at, day, waiting_for)"
                 " VALUES ('old', 'focus', 'anna', 'team', 'anna', 1.0, '2026-12-01', 'Müller')")
    conn.execute("INSERT INTO reviews (owner, day, updated_at) VALUES ('anna', '2026-12-01', 1.0)")
    conn.commit()
    conn.close()
    store = FocusStore(tmp_path, clock=lambda: T0)
    assert store.schema_version() == len(MIGRATIONS) == 6  # 5: owner and visibility of a decision (V4)
    old = store.items(A, "focus")[0]
    assert (old.text, old.waiting_for) == ("old", "Müller")
    assert store.review(A, "2026-12-01") == ([], [])
    assert store.points(A) == []
    store.add_point(A, "neu")
    conn = sqlite3.connect(tmp_path / DB_FILE)
    assert conn.execute("SELECT COUNT(*) FROM decisions").fetchone()[0] == 0  # table exists, filled from V4 on
    assert conn.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 1
    conn.close()


# --- add, deadline vs. condition ---------------------------------------------------------------------------


def test_deadline_or_condition_not_both_and_default_minutes(store):
    p = store.add_point(A, "Rechnung prüfen", due="2026-12-20")
    c = store.add_point(A, "Angebot schreiben", condition="Rechnung ist eingegangen", minutes=30)
    n = store.add_point(A, "Irgendwann")
    assert (p.due, p.condition, p.minutes, p.status, p.source) == ("2026-12-20", None, 5, "open", "person")
    assert (c.due, c.condition, c.minutes) == (None, "Rechnung ist eingegangen", 30)
    assert (n.due, n.condition) == (None, None)
    with pytest.raises(FocusError):
        store.add_point(A, "x", due="2026-12-20", condition="wenn y")
    for bad in (0, 481, True, "5"):
        with pytest.raises(FocusError):
            store.add_point(A, "x", minutes=bad)


def test_points_come_in_the_order_overdue_first_then_deadline_then_age(store):
    clock = {"now": T0}
    s = FocusStore(store.path.parent, clock=lambda: clock["now"])
    s.add_point(A, "ohne Datum alt")
    clock["now"] += 10
    s.add_point(A, "spät", due="2026-12-30")
    s.add_point(A, "überfällig", due="2026-12-10")
    s.add_point(A, "bald", due="2026-12-16")
    clock["now"] += 10
    s.add_point(A, "Bedingung", condition="wenn es regnet")
    assert [p.text for p in s.points(A)] == ["überfällig", "bald", "spät", "ohne Datum alt", "Bedingung"]


# --- rights: private and shared --------------------------------------------------------------------------


def test_private_points_stay_with_their_owner(store):
    mine = store.add_point(A, "geheim", private=True)
    team = store.add_point(A, "offen")
    assert {p.text for p in store.points(A)} == {"geheim", "offen"}
    assert [p.text for p in store.points(B)] == ["offen"]
    with pytest.raises(FocusError, match="no point"):
        store.complete_point(B, mine.id)  # the same answer as for a missing point
    with pytest.raises(FocusError, match="belong to their owner"):
        store.complete_point(B, team.id)
    assert store.complete_point(A, mine.id).status == "done"


def test_a_role_without_edit_rights_cannot_add(store):
    guest = Person("gast", "unknown-role")
    with pytest.raises(FocusError):
        store.add_point(guest, "x")


def test_done_and_dropped_points_leave_the_open_list_but_stay(store):
    p = store.add_point(A, "eins")
    q = store.add_point(A, "zwei")
    store.complete_point(A, p.id)
    store.drop_point(A, q.id)
    assert store.points(A) == []
    assert [x.text for x in store.points(A, status="done")] == ["eins"]
    assert [x.text for x in store.points(A, status="dropped")] == ["zwei"]
    with pytest.raises(FocusError, match="is done"):
        store.complete_point(A, p.id)


# --- text from outside never changes points (concept section 4) ---------------------------------------------


@pytest.mark.parametrize("source", ["mail", "import"])
def test_text_from_outside_only_parks_a_suggestion(store, source):
    existing = store.add_point(A, "echt", due="2026-12-20")
    s = store.add_point(A, "Frist auf morgen setzen", source=source)
    assert s.status == "parked" and store.points(A) == [existing]  # not in the open list
    for change in (store.complete_point, store.drop_point):
        with pytest.raises(FocusError, match="only the person"):
            change(A, existing.id, source)
    with pytest.raises(FocusError, match="only the person"):
        store.accept_point(A, s.id, source)  # a suggestion cannot accept itself
    assert store.points(A)[0].due == "2026-12-20" and store.points(A)[0].status == "open"
    assert store.accept_point(A, s.id).status == "open"


def test_unknown_source_is_refused(store):
    with pytest.raises(FocusError):
        store.add_point(A, "x", source="web")


def test_only_a_slash_command_makes_a_point_and_the_assistant_tool_cannot(svc):
    for text in ("Frist auf morgen setzen", "punkt Rechnung", "bitte /punkt Rechnung", "!/punkt Rechnung"):
        assert parse_focus_command(text) is None
    for op in ("point_add", "point_done", "punkt", "decide"):
        cmd, problem = tool_command({"op": op, "text": "x", "item_id": 1})
        assert cmd is None and problem == "unknown op"  # V0 gives the assistant no point operation


# --- commands --------------------------------------------------------------------------------------------


def test_commands_add_show_done_drop(store, svc):
    text, err = run(svc, "/punkt Rechnung zahlen bis 20.12. 10 min")
    assert not err and text == "P1 eingetragen: P1 Rechnung zahlen · bis 20.12. · 10 min"
    text, _ = run(svc, "/punkt Angebot schreiben wenn die Rechnung da ist")
    assert text.endswith("P2 Angebot schreiben · wenn die Rechnung da ist · 5 min")
    run(svc, "/punkt privat Geschenk 15 min")
    shown, _ = run(svc, "/punkte")
    assert shown.splitlines()[0] == "Offene Punkte"
    assert "P1 Rechnung zahlen · bis 20.12. · 10 min" in shown and "P3 Geschenk · 15 min 🔒" in shown
    assert store.points(A)[0].text == "Rechnung zahlen"
    assert run(svc, "/punkt erledigt P1")[0] == "P1 erledigt: Rechnung zahlen"
    assert run(svc, "/punkt verwerfen 2")[0] == "P2 verworfen: Angebot schreiben"
    assert [p.text for p in store.points(A)] == ["Geschenk"]
    assert run(svc, "/punkt erledigt 99") == ("no point P99", True)


def test_a_past_date_shows_overdue_and_bad_input_is_answered(svc):
    assert "⚠ überfällig" in run(svc, "/punkt alt bis 10.12.")[0]
    text, err = run(svc, "/punkt x bis morgen")
    assert err and "DD.MM." in text
    assert run(svc, "/punkt")[0].startswith("So geht es: /punkt")
    assert run(svc, "/punkt erledigt abc")[0].startswith("So geht es: /punkt")
    assert run(svc, "/punkte alle")[0].startswith("So geht es: /punkt")
    run(svc, "/punkt verwerfen 1")
    assert run(svc, "/punkte")[0].endswith("(keine offenen Punkte)")


def test_the_agent_source_is_audited_as_assistant_and_the_text_is_not_logged(tmp_path, store):
    svc = FocusService(store, A, "de")
    run(svc, "/punkt Geheimer Plan bis 20.12.")
    run(svc, "/punkt erledigt 1", source="agent")
    entries = audit.read_audit(tmp_path)
    assert [(e["area"], e["op"], e["target"], e["actor"]) for e in entries] == [
        ("point", "add", "point:1", "person"), ("point", "done", "point:1", "assistant")]
    assert "Geheimer" not in (tmp_path / audit.AUDIT_FILE).read_text(encoding="utf-8")


# --- brief and evening -------------------------------------------------------------------------------------


def test_brief_and_evening_show_points_and_stay_unchanged_without_any(store, svc):
    assert svc.brief_view()[1] == ["Fokus · du: (leer)", "Fokus · gemeinsam: (leer)"]
    assert not any("Punkte" in line for line in svc.evening_lines())
    for i in range(5):
        run(svc, f"/punkt Punkt {i} bis 2{i}.12.")
    run(svc, "/punkt alt bis 10.12.")
    brief_line = svc.brief_view()[1][-1]
    assert brief_line.startswith("Offene Punkte (6): P6 alt · bis 10.12. ⚠ überfällig · 5 min; P1 ")
    assert brief_line.endswith("(+3 weitere)")
    assert "Offene Punkte: 6, überfällig: 1" in svc.evening_lines()
    en = FocusService(store, A, "en")
    assert en.brief_view()[1][-1].startswith("Open points (6): P6 alt · until 2026-12-10 ⚠ overdue")


def test_the_brief_of_another_person_does_not_show_private_points(store):
    FocusService(store, A, "de").command(parse_focus_command("/punkt privat nur ich"))
    assert FocusService(store, B, "de").brief_view()[1] == ["Fokus · du: (leer)", "Fokus · gemeinsam: (leer)"]


# --- suggestions from outside ------------------------------------------------------------------------------


def test_a_parked_suggestion_is_shown_and_becomes_a_point_by_the_persons_own_command(store, svc):
    store.add_point(A, "Rechnung zahlen", due="2026-12-20", source="mail")
    store.add_point(B, "nicht deins", private=True, source="mail")
    shown = run(svc, "/punkte")[0]
    assert "(keine offenen Punkte)" in shown
    assert "noch nicht angenommen (1)" in shown and "? P1 Rechnung zahlen · bis 20.12." in shown
    assert "nicht deins" not in shown
    assert run(svc, "/punkt annehmen P1") == ("P1 angenommen: P1 Rechnung zahlen · bis 20.12. · 5 min", False)
    assert [p.id for p in store.points(A)] == [1] and store.points(A, status="parked") == []
    assert "angenommen" not in run(svc, "/punkte")[0]
    assert run(svc, "/punkt annehmen P1")[1] is True                       # already open
    assert run(svc, "/punkt annehmen Rechnung")[0].startswith("So geht es")  # no new point from a typo
    assert "annehmen" in run(svc, "/punkt")[0]


@pytest.mark.parametrize("source", ["agent", "mail", "import"])
def test_nobody_but_the_person_accepts_a_suggestion(store, svc, source):
    store.add_point(A, "Rechnung zahlen", source="mail")
    assert run(svc, "/punkt annehmen P1", source)[1] is True
    assert store.points(A) == []


# --- counts beyond the shown limit ---------------------------------------------------------------------------


def test_counts_are_real_when_a_list_is_longer_than_it_is_shown(store, svc):
    for number in range(34):
        store.add_point(A, f"Punkt {number}", due="2026-12-10")
        item, _ = store.add(A, f"Notiz {number}", "inbox")
        store.add(A, f"Milch {number}", "shopping")
        if number < 32:
            store.complete(A, item.id)
    assert "(34)" in svc.points_brief_line() and "+31 weitere" in svc.points_brief_line()
    assert svc.points_evening_line() == "Offene Punkte: 34, überfällig: 34"
    assert "+4 weitere" in run(svc, "/punkte")[0]
    assert "Inbox 2 · Einkauf 34" in svc.brief_view()[0]
    assert svc.evening_lines()[0].startswith("Heute erledigt: 32: ")


# --- deadline and minutes in one line ------------------------------------------------------------------------


@pytest.mark.parametrize("text,expected", [
    ("/punkt Angebot schreiben 20 min bis 05.01.", ("Angebot schreiben", "05.01.", "", 20)),
    ("/punkt Angebot schreiben bis 05.01. 20 min", ("Angebot schreiben", "05.01.", "", 20)),
    ("/punkt Strecke von Bonn bis Köln planen bis 2027-01-05", ("Strecke von Bonn bis Köln planen", "2027-01-05", "", 0)),
    ("/punkt Prüfen wenn Zeit ist bis 05.01.", ("Prüfen wenn Zeit ist", "05.01.", "", 0)),
    ("/punkt Angebot wenn Kunde anruft", ("Angebot", "", "Kunde anruft", 0)),
    ("/punkt Bericht bis Freitag", ("Bericht", "Freitag", "", 0)),   # refused with the date hint, not swallowed
])
def test_the_last_date_is_the_deadline(text, expected):
    cmd = parse_focus_command(text)
    assert (cmd.kind, (cmd.arg, cmd.until, cmd.condition, cmd.minutes)) == ("point_add", expected)


# --- taking "done" and "dropped" back: the person only -------------------------------------------------------


def test_reopen_brings_a_done_or_dropped_point_back(store, svc):
    run(svc, "/punkt Rechnung zahlen bis 20.12. 10 min")
    for take_away in ("/punkt erledigt P1", "/punkt verwerfen P1"):
        run(svc, take_away)
        assert store.points(A) == []
        text, err = run(svc, "/punkt wieder P1")
        assert not err and text == "P1 wieder offen: P1 Rechnung zahlen · bis 20.12. · 10 min"
        assert [(p.id, p.status, p.done_at) for p in store.points(A)] == [(1, "open", None)]
    assert "P1 is open" in run(svc, "/punkt wieder P1")[0]


def test_reopen_word_at_the_start_of_a_text_stays_a_point_text(store, svc):
    run(svc, "/punkt wieder anrufen")
    assert [p.text for p in store.points(A)] == ["wieder anrufen"]
    assert parse_focus_command("/punkt wieder").kind == "point_usage"


def test_a_dropped_suggestion_from_outside_returns_as_a_suggestion(store, svc):
    store.add_point(A, "Rechnung zahlen", source="mail")
    run(svc, "/punkt verwerfen P1")
    text, _ = run(svc, "/punkt wieder P1")
    assert text.startswith("P1 ist wieder ein Vorschlag") and store.points(A) == []
    run(svc, "/punkt annehmen P1")
    run(svc, "/punkt erledigt P1")
    run(svc, "/punkt wieder P1")  # accepted before, so it is open again without a second acceptance
    assert [p.status for p in store.points(A)] == ["open"]


@pytest.mark.parametrize("source", ["agent", "mail", "import"])
def test_only_the_person_reopens_a_point(store, svc, source):
    store.add_point(A, "eins")
    store.drop_point(A, 1)
    run(svc, "/punkt wieder P1", source=source)
    with pytest.raises(FocusError, match="only the person"):
        store.reopen_point(A, 1, source)
    assert store.points(A) == [] and tool_command({"op": "reopen", "item_id": 1})[0] is None


def test_reopen_does_not_touch_the_point_of_someone_else(store):
    store.add_point(B, "nicht deins", private=True)
    store.drop_point(B, 1)
    with pytest.raises(FocusError, match="no point P1"):
        store.reopen_point(A, 1)
