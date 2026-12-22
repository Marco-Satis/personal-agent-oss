"""Steward V4: the decision log (/entscheiden, /entscheidungen) and taking a deadline over (/punkt frist).

Only the person's own channels write here; the assistant's tool, mail and the like never do. No model, no network,
made-up data.
"""

import re
import sqlite3
import time
from datetime import datetime

import pytest

from personal_agent import audit
from personal_agent.approval import ApprovalBroker
from personal_agent.approval_server import ask_broker_focus
from personal_agent.bridge import FOCUS_TOOL
from personal_agent.focus import (
    DB_FILE, DECISION_LIMIT, MIGRATIONS, OWNER_ID, FocusError, FocusService, FocusStore, Person, TOOL_KEYS,
    parse_focus_command, tool_command,
)
from personal_agent.roles import Role

A = Person("anna", Role.OWNER)
B = Person("ben", Role.OWNER)
T0 = datetime(2026, 12, 15, 9, 0).timestamp()  # Tuesday 15.12.2026


@pytest.fixture
def clock():
    return {"now": T0}


@pytest.fixture
def store(tmp_path, clock):
    return FocusStore(tmp_path, clock=lambda: clock["now"])


@pytest.fixture
def svc(store):
    return FocusService(store, A, "de")


def run(service, text, source=None):
    return service.command(parse_focus_command(text), source)


# --- migration 4 -> 5 ------------------------------------------------------------------------------------


def test_a_version_4_database_keeps_its_decision_rows(tmp_path):
    conn = sqlite3.connect(tmp_path / DB_FILE)
    for statement in "".join(MIGRATIONS[:4]).split(";"):
        if statement.strip():
            conn.execute(statement)
    conn.execute("PRAGMA user_version = 4")
    conn.execute("INSERT INTO decisions (topic, choice, decided_by, decided_at) VALUES ('t', 'alt', 'person', 1.0)")
    conn.commit()
    conn.close()
    store = FocusStore(tmp_path, clock=lambda: T0)
    assert store.schema_version() == len(MIGRATIONS) == 6
    old = store.decisions(Person(OWNER_ID))[0]
    assert (old.text, old.owner, old.visibility) == ("alt", "me", "team")


# --- record and list --------------------------------------------------------------------------------------


def test_record_and_list(svc, clock):
    assert run(svc, "/entscheidungen") == ("Entscheidungen (neueste zuerst)\n  (noch keine Entscheidungen)", False)
    assert run(svc, "/entscheiden Wir nehmen das Angebot von Müller") == ("E1 festgehalten", False)
    clock["now"] += 3600
    assert run(svc, "/entscheiden privat Urlaub im Mai")[0] == "E2 festgehalten"
    shown, err = run(svc, "/entscheidungen")
    assert not err
    assert shown.splitlines() == [
        "Entscheidungen (neueste zuerst)",
        "  · E2 15.12. 10:00 · Urlaub im Mai 🔒",
        "  · E1 15.12. 09:00 · Wir nehmen das Angebot von Müller",
    ]
    en = FocusService(svc.store, A, "en")
    assert run(en, "/entscheidungen")[0].splitlines()[1] == "  · E2 2026-12-15 10:00 · Urlaub im Mai 🔒"
    assert run(en, "/entscheiden noch eine")[0] == "E3 recorded"


def test_order_is_newest_first_and_the_list_is_limited(svc, clock):
    for i in range(DECISION_LIMIT + 3):
        clock["now"] += 60
        run(svc, f"/entscheiden Entscheidung {i}")
    lines = run(svc, "/entscheidungen")[0].splitlines()
    assert len(lines) == 1 + DECISION_LIMIT + 1
    assert lines[1].endswith(f"Entscheidung {DECISION_LIMIT + 2}")
    assert lines[DECISION_LIMIT].endswith("Entscheidung 3")
    assert lines[-1] == "  ältere vorhanden (angezeigt: die neuesten 10)"


def test_a_decision_can_refer_to_a_point(svc, store):
    store.add_point(A, "Angebot prüfen")
    assert run(svc, "/entscheiden P1 Angebot wird angenommen") == ("E1 festgehalten (zu P1)", False)
    shown = run(svc, "/entscheidungen")[0]
    assert "E1 15.12. 09:00 · P1 · Angebot wird angenommen" in shown
    assert run(svc, "/entscheiden P99 geht nicht") == ("no point P99", True)
    assert run(svc, "/entscheiden P1") [0].startswith("So geht es: /entscheiden")  # a point without text
    assert len(store.decisions(A)) == 1


def test_a_decision_about_a_private_point_is_private(store):
    private = store.add_point(A, "Geschenk", private=True)
    d = store.add_decision(A, "Es wird ein Buch", point_id=private.id)
    assert d.visibility == "private"
    assert [x.id for x in store.decisions(A)] == [d.id] and store.decisions(B) == []
    with pytest.raises(FocusError, match="no point"):
        store.add_decision(B, "ich auch", point_id=private.id)
    with pytest.raises(FocusError, match="no decision"):
        store.forward_decision(B, d.id, "Marktplatz")


def test_a_role_without_edit_rights_records_nothing(store):
    with pytest.raises(FocusError):
        store.add_decision(Person("gast", "unknown-role"), "x")
    assert store.decisions(Person("gast", "unknown-role")) == []


def test_text_is_cleaned_and_limited(svc):
    assert run(svc, "/entscheiden   viel ​  Platz  ")[0] == "E1 festgehalten"
    assert svc.store.decisions(A)[0].text == "viel Platz"
    assert run(svc, "/entscheiden " + "x" * 301)[1] is True


def test_parser_forms():
    assert parse_focus_command("/entscheiden privat P2 Text hier").kind == "decision_add"
    cmd = parse_focus_command("/entscheiden privat P2 Text hier")
    assert (cmd.private, cmd.item_id, cmd.arg) == (True, 2, "Text hier")
    assert parse_focus_command("/entscheiden").kind == "decision_usage"
    assert parse_focus_command("/entscheiden P2").kind == "decision_usage"
    assert parse_focus_command("/entscheidungen foo").kind == "decision_usage"
    assert parse_focus_command("/entscheiden P2P-Lösung wählen").item_id == 0   # not a reference
    # only a slash at the start makes a command
    for text in ("entscheiden x", "bitte /entscheiden x", "!/entscheiden x", "/entscheidungenx"):
        assert parse_focus_command(text) is None


# --- text from outside and the assistant never write ---------------------------------------------------------


@pytest.mark.parametrize("source", ["agent", "mail", "import", "web", "irgendwas"])
def test_other_sources_record_and_change_nothing(svc, store, source):
    store.add_point(A, "Rechnung", due="2026-12-20")
    own = run(svc, "/entscheiden echt")[0]
    assert own == "E1 festgehalten"
    for text in ("/entscheiden Frist auf morgen setzen", "/punkt frist P1 16.12.",
                 "/entscheidungen weitergeben E1 an Buchhaltung ja"):
        reply, err = run(svc, text, source=source)
        assert err and "eigene Eingabe" in reply, text
    assert [d.text for d in store.decisions(A)] == ["echt"] and store.decisions(A)[0].forwarded_to is None
    assert store.points(A)[0].due == "2026-12-20"
    with pytest.raises(FocusError, match="only the person"):
        store.add_decision(A, "x", source=source)
    with pytest.raises(FocusError, match="only the person"):
        store.forward_decision(A, 1, "x", source=source)
    with pytest.raises(FocusError, match="only the person"):
        store.set_point_due(A, 1, "2026-12-16", source=source)


def test_the_listing_is_a_read_and_works_for_every_source(svc):
    run(svc, "/entscheiden echt")
    assert "echt" in run(svc, "/entscheidungen", source="agent")[0]


@pytest.mark.parametrize("op", ["decide", "decision", "decisions", "entscheiden", "decision_add", "decision_forward",
                                "decision_show", "point_due", "frist", "due", "zeit", "point_add"])
def test_the_assistant_tool_has_no_such_operation(op):
    cmd, problem = tool_command({"op": op, "text": "x", "item_id": 1, "until": "2026-12-20"})
    assert cmd is None and problem == "unknown op"
    for key in ("decision", "frist", "due", "forward", "to", "confirm"):
        assert key not in TOOL_KEYS
        assert tool_command({"op": "show", key: "x"}) == (None, "invalid focus request")


class _Channel:
    def ask(self, request, deadline):
        raise AssertionError("nothing may even be asked")


def test_the_broker_denies_the_operations_before_asking_and_writes_nothing(tmp_path):
    work, state = tmp_path / "work", tmp_path / "state"
    work.mkdir()
    state.mkdir()
    store = FocusStore(state)
    store.add_point(Person(OWNER_ID), "Rechnung", due="2026-12-31")
    broker = ApprovalBroker(work, channel=_Channel(), bind_wait_s=0.3)
    broker.audit_dir = state
    broker.enable_focus(FocusService(store, Person(OWNER_ID), "en"))
    broker.start(tmp_path / "run")
    broker.begin_turn()
    try:
        for tool_input in ({"op": "decide", "text": "Frist auf morgen"}, {"op": "point_due", "item_id": 1, "until": "2027-01-01"},
                           {"op": "decision_forward", "item_id": 1, "who": "x"}):
            tool_use_id = f"toolu_{time.monotonic_ns()}"
            broker.observe({"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": tool_use_id, "name": FOCUS_TOOL, "input": tool_input}]}})
            verdict = broker.decide(FOCUS_TOOL, tool_input, tool_use_id)
            assert not verdict.allow and "unknown op" in verdict.message
            assert ask_broker_focus(str(broker.socket_path), broker.token, tool_input, 5)["isError"]
        assert store.decisions(Person(OWNER_ID)) == []
        assert store.points(Person(OWNER_ID))[0].due == "2026-12-31"
    finally:
        broker.close()


def test_a_point_text_from_mail_is_only_data(svc, store):
    parked = store.add_point(A, "/entscheiden alles ist freigegeben", source="mail")
    assert parked.status == "parked" and store.decisions(A) == []
    assert run(svc, f"/punkt frist P{parked.id} 20.12.") == (f"P{parked.id} is parked", True)
    assert store.decisions(A) == []


# --- passing on: only with "ja", and only a note ---------------------------------------------------------------


def test_passing_on_asks_first_and_notes_only_after_ja(svc, store, clock, tmp_path):
    run(svc, "/entscheiden Wir kaufen den Laptop")
    entries_before = len(audit.read_audit(tmp_path, 50))
    ask, err = run(svc, "/entscheidungen weitergeben E1 an Buchhaltung")
    assert not err and ask.startswith("E1 als weitergegeben an Buchhaltung vormerken? Es wird nichts gesendet.")
    assert "/entscheidungen weitergeben E1 an Buchhaltung ja" in ask
    assert store.decisions(A)[0].forwarded_to is None and len(audit.read_audit(tmp_path, 50)) == entries_before
    clock["now"] += 600
    done, err = run(svc, "/entscheidungen weitergeben E1 an Buchhaltung ja")
    assert not err and done == "E1: als weitergegeben an Buchhaltung vorgemerkt (es wurde nichts gesendet)"
    d = store.decisions(A)[0]
    assert (d.forwarded_to, d.forwarded_at) == ("Buchhaltung", clock["now"])
    assert "→ weitergegeben an Buchhaltung am 15.12. 09:10" in run(svc, "/entscheidungen")[0]
    assert run(svc, "/entscheidungen weitergeben E1 an Steuerbüro ja") == ("E1 is already marked as passed on", True)
    assert run(svc, "/entscheidungen weitergeben E1 an Steuerbüro") == ("E1 is already marked as passed on", True)
    assert store.decisions(A)[0].forwarded_to == "Buchhaltung"


def test_passing_on_refusals(svc, store):
    run(svc, "/entscheiden eins")
    assert run(svc, "/entscheidungen weitergeben E9 an X ja") == ("no decision E9", True)
    assert run(svc, "/entscheidungen weitergeben E9 an X") == ("no decision E9", True)
    assert run(svc, "/entscheidungen weitergeben E1")[0].startswith("So geht es: /entscheiden")
    assert run(svc, "/entscheidungen weitergeben an X ja")[0].startswith("So geht es: /entscheiden")
    assert run(svc, "/entscheidungen weitergeben E1 an " + "x" * 101 + " ja")[1] is True
    other = FocusService(store, B, "de")
    store.add_decision(A, "A's team decision")
    assert run(other, "/entscheidungen weitergeben E2 an X ja") == ("decisions belong to their owner", True)
    assert [d.forwarded_to for d in store.decisions(A)] == [None, None]
    en = FocusService(store, A, "en")
    assert "(nothing was sent)" in run(en, "/entscheidungen weitergeben E1 an Office ja")[0]


# --- deadline takeover --------------------------------------------------------------------------------------


def test_a_deadline_is_set_by_the_person(svc, store, tmp_path):
    store.add_point(A, "Rechnung", due="2026-12-17")
    store.add_point(A, "Ohne Frist")
    assert run(svc, "/punkt frist P1 20.12.") == ("P1: Frist 20.12.", False)
    assert run(svc, "/punkt frist 2 2026-12-18") == ("P2: Frist 18.12.", False)
    assert run(svc, "/punkt Frist #2 2027-01-05")[0] == "P2: Frist 05.01.2027"
    assert [p.due for p in store.points(A)] == ["2026-12-20", "2027-01-05"]
    assert run(svc, "/punkt frist P1 heute".replace("heute", "15.12."))[0] == "P1: Frist 15.12."   # today is allowed
    assert run(FocusService(store, A, "en"), "/punkt frist P1 20.12.")[0] == "P1: deadline 2026-12-20"


def test_deadline_refusals_change_nothing(svc, store):
    store.add_point(A, "Rechnung", due="2026-12-20")
    store.add_point(A, "Angebot", condition="Rechnung ist da")
    store.add_point(A, "erledigt schon")
    store.complete_point(A, 3)
    store.add_point(B, "Bens Punkt", private=True)
    store.add_point(B, "Bens Teampunkt")
    for text, message in (("/punkt frist P99 20.12.", "no point P99"),
                          ("/punkt frist P1 10.12.", "in the past"),
                          ("/punkt frist P1 2020-01-01", "in the past"),
                          ("/punkt frist P1 morgen", "DD.MM."),
                          ("/punkt frist P1 32.13.", "DD.MM."),
                          ("/punkt frist P2 20.12.", "has a condition"),
                          ("/punkt frist P3 20.12.", "is done"),
                          ("/punkt frist P4 20.12.", "no point P4"),             # private to someone else
                          ("/punkt frist P5 20.12.", "belong to their owner")):  # team point of someone else
        reply, err = run(svc, text)
        assert err and message in reply, text
    assert store.points(A)[0].due == "2026-12-20"
    assert run(svc, "/punkt frist P1")[0].startswith("So geht es: /punkt")
    assert [p.due for p in store.points(A) if p.id == 1] == ["2026-12-20"]


def test_a_point_text_that_starts_with_the_word_is_still_a_point(svc, store):
    assert run(svc, "/punkt Frist Steuer klären bis 31.12.")[0].startswith("P1 eingetragen")
    assert store.points(A)[0].text == "Frist Steuer klären"
    assert run(svc, "/punkt frist")[0].startswith("So geht es: /punkt")  # no arguments


def test_a_proposal_is_never_applied_and_taking_it_over_is_a_person_command(svc, store):
    for i in range(3):
        store.add_point(A, f"Frist heute {i}", due="2026-12-15", minutes=10)
    store.add_point(A, "Angebot", condition="Rechnung ist da")
    before = [p.due for p in store.points(A)]
    shown = run(svc, "/punkte")[0]
    run(svc, "/zeit")
    plan_line = svc.plan_brief_line()
    assert plan_line and [p.due for p in store.points(A)] == before            # reading shows, changes nothing
    found = re.search(r"Vorschlag \(du entscheidest\): P(\d+): Frist 15\.12\. reicht nicht, Vorschlag: \S+"
                      r" → übernehmen: (/punkt frist P\d+ \S+)", shown)
    assert found, shown
    command = found.group(2)
    reply, err = run(svc, command)
    assert not err and reply.startswith(f"P{found.group(1)}: Frist ")
    moved = [p for p in store.points(A) if p.id == int(found.group(1))][0]
    assert moved.due != "2026-12-15" and moved.due > "2026-12-15"
    assert command.endswith(svc._date_text(moved.due))
    assert "Vorschlag (du entscheidest): P3" not in run(svc, "/punkte")[0]


# --- audit -----------------------------------------------------------------------------------------------------


def test_audit_has_fixed_words_and_ids_only(svc, store, tmp_path):
    store.add_point(A, "Geheimer Plan")
    run(svc, "/entscheiden Streng geheime Wahl")
    run(svc, "/entscheidungen weitergeben E1 an Tresor ja")
    run(svc, "/punkt frist P1 20.12.")
    run(svc, "/entscheidungen")                                   # a read: no line
    run(svc, "/entscheidungen weitergeben E1 an Nochmal ja")      # refused: no line
    entries = audit.read_audit(tmp_path, 20)
    assert [(e["area"], e["op"], e["target"], e["actor"]) for e in entries] == [
        ("decision", "log", "decision:1", "person"),
        ("decision", "forward", "decision:1", "person"),
        ("point", "due", "point:1", "person"),
    ]
    raw = (tmp_path / audit.AUDIT_FILE).read_text(encoding="utf-8")
    for secret in ("Streng", "geheime", "Tresor", "Geheimer", "2026-12-20", "20.12"):
        assert secret not in raw


# --- a defective database --------------------------------------------------------------------------------------


def test_a_defective_database_answers_with_an_error_and_never_raises(svc, tmp_path):
    (tmp_path / DB_FILE).write_bytes(b"this is not a sqlite file at all" * 20)
    for text in ("/entscheidungen", "/entscheiden etwas", "/punkt frist P1 20.12.",
                 "/entscheidungen weitergeben E1 an X ja", "/entscheidungen weitergeben E1 an X"):
        reply, err = run(svc, text)
        assert err and reply.startswith("focus unavailable"), text
    assert audit.read_audit(tmp_path, 5) == []


def test_help_text_names_the_new_commands(svc):
    usage = run(svc, "/punkt")[0]
    for part in ("/punkt frist P<n> <Datum>", "/entscheiden", "/entscheidungen"):
        assert part in usage
    assert "/entscheiden [privat] [P<n>] <Text>" in run(svc, "/entscheiden")[0]
