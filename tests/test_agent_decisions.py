"""The assistant's decision journal: what it suggested or did on its own, and why. No model, no network, made-up data."""

import sqlite3
import time
from datetime import datetime

import pytest

from personal_agent import agent_decisions, focus, positive, watch
from personal_agent.agent_decisions import STUCK_AFTER_S, AgentDecisions, Draft, JournalError
from personal_agent.config import Config
from personal_agent.focus import DB_FILE, MIGRATIONS, FocusService, FocusStore, Person, parse_focus_command
from personal_agent.roles import Role

A = Person("anna", Role.OWNER)
B = Person("ben", Role.OWNER)
T0 = datetime(2026, 12, 15, 9, 0).timestamp()  # Tuesday 15.12.2026
DAY = 86400


@pytest.fixture
def clock():
    return {"now": T0}


@pytest.fixture
def store(tmp_path, clock):
    return FocusStore(tmp_path, clock=lambda: clock["now"])


@pytest.fixture
def svc(store):
    return FocusService(store, A, "de")


@pytest.fixture
def allowed(monkeypatch):
    monkeypatch.setattr(positive, "AREAS", frozenset({"point_due"}))


def draft(**kw):
    values = {"topic": "point 1", "chosen": "move the deadline to 2026-12-18", "reason": "The deadline has passed.",
              "area": "point_due"}
    return Draft(**{**values, **kw})


def run(service, text):
    return service.command(parse_focus_command(text), None)


def rows(tmp_path, sql, *args):
    conn = sqlite3.connect(tmp_path / DB_FILE)
    try:
        return conn.execute(sql, args).fetchall()
    finally:
        conn.close()


# --- the positive list -----------------------------------------------------------------------------------

def test_nothing_is_released_for_the_assistant_to_decide(store):
    assert positive.AREAS == frozenset()
    with pytest.raises(JournalError, match="may not decide on its own"):
        store.journal.begin("anna", draft())
    assert store.journal.entries("anna") == []


def test_only_the_listed_area_is_released(store, allowed):
    store.journal.begin("anna", draft())
    with pytest.raises(JournalError, match="may not decide on its own"):
        store.journal.begin("anna", draft(area="mail_send"))
    assert [e.area for e in store.journal.entries("anna")] == ["point_due"]


# --- planned -> action -> effective or failed ------------------------------------------------------------

@pytest.mark.parametrize("ok, status", [(True, "effective"), (False, "failed")])
def test_a_decision_is_closed_with_the_outcome(store, clock, allowed, ok, status):
    number = store.journal.begin("anna", draft(undo="set the old deadline", undo_state="2026-12-14"))
    entry, = store.journal.entries("anna")
    assert (entry.id, entry.status, entry.closed_at) == (number, "planned", None)
    clock["now"] = T0 + 5
    store.journal.finish("anna", number, ok)
    entry, = store.journal.entries("anna")
    assert (entry.status, entry.closed_at) == (status, T0 + 5)
    assert (entry.undo, entry.undo_state) == ("set the old deadline", "2026-12-14")


def test_a_decision_is_closed_once_and_only_by_its_person(store, allowed):
    number = store.journal.begin("anna", draft())
    with pytest.raises(JournalError):
        store.journal.finish("ben", number, True)
    assert store.journal.entries("anna")[0].status == "planned"
    store.journal.finish("anna", number, True)
    with pytest.raises(JournalError):
        store.journal.finish("anna", number, False)
    assert store.journal.entries("anna")[0].status == "effective"


def test_a_suggestion_is_not_closed_as_an_action(store):
    store.journal.propose("anna", [draft()])
    with pytest.raises(JournalError):
        store.journal.finish("anna", store.journal.entries("anna")[0].id, True)


def test_the_same_decision_does_not_begin_twice(store, allowed):
    store.journal.begin("anna", draft(dedupe_key="k"))
    with pytest.raises(JournalError, match="already in the journal"):
        store.journal.begin("anna", draft(dedupe_key="k"))
    assert len(store.journal.entries("anna")) == 1


def test_a_crash_between_plan_and_outcome_is_noticed(tmp_path, store, clock, allowed):
    store.journal.begin("anna", draft())                      # the process dies here: nobody calls finish()
    again = FocusStore(tmp_path, clock=lambda: clock["now"])
    path = tmp_path / DB_FILE
    assert agent_decisions.stuck(path, T0 + STUCK_AFTER_S - 1) == 0
    assert agent_decisions.stuck(path, T0 + STUCK_AFTER_S + 1) == 1
    again.journal.finish("anna", again.journal.entries("anna")[0].id, False)
    assert agent_decisions.stuck(path, T0 + DAY) == 0


def test_a_suggestion_is_never_stuck(tmp_path, store):
    store.journal.propose("anna", [draft()])
    assert agent_decisions.stuck(tmp_path / DB_FILE, T0 + 30 * DAY) == 0


def test_looking_for_stuck_entries_creates_nothing(tmp_path):
    path = tmp_path / DB_FILE
    assert agent_decisions.stuck(path, T0) == 0
    assert not path.exists()
    sqlite3.connect(path).close()
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE other (id INTEGER)")
    conn.commit()
    conn.close()
    assert agent_decisions.stuck(path, T0) == 0               # a database from before the journal


# --- suggestions -----------------------------------------------------------------------------------------

def test_each_person_has_an_own_journal(store):
    assert store.journal.propose("anna", [draft(dedupe_key="k")]) == 1
    assert store.journal.propose("ben", [draft(dedupe_key="k", reason="Ben's reason.")]) == 1
    assert [e.reason for e in store.journal.entries("anna")] == ["The deadline has passed."]
    assert [e.reason for e in store.journal.entries("ben")] == ["Ben's reason."]


def test_a_known_suggestion_is_written_once(store):
    first, second = draft(dedupe_key="a"), draft(dedupe_key="b", topic="point 2")
    assert store.journal.propose("anna", [first]) == 1
    assert store.journal.propose("anna", [first]) == 0
    assert store.journal.propose("anna", [first, second]) == 1
    assert [e.topic for e in store.journal.entries("anna")] == ["point 2", "point 1"]   # newest first
    assert len(store.journal.entries("anna", limit=1)) == 1


def test_a_known_suggestion_needs_no_write_lock(tmp_path, store):
    store.journal.propose("anna", [draft(dedupe_key="a")])
    writer = sqlite3.connect(tmp_path / DB_FILE, isolation_level=None)
    writer.execute("BEGIN IMMEDIATE")
    try:
        started = time.monotonic()
        assert store.journal.propose("anna", [draft(dedupe_key="a")]) == 0
        assert time.monotonic() - started < 1
    finally:
        writer.execute("ROLLBACK")
        writer.close()


def test_old_suggestions_go_and_actions_stay(store, clock, allowed):
    store.journal.propose("anna", [draft(topic="old suggestion", dedupe_key="old")])
    store.journal.finish("anna", store.journal.begin("anna", draft(topic="old action")), True)
    clock["now"] = T0 + (agent_decisions.KEEP_PROPOSED_DAYS + 1) * DAY
    store.journal.propose("anna", [draft(topic="new suggestion", dedupe_key="new")])
    assert [e.topic for e in store.journal.entries("anna")] == ["new suggestion", "old action"]


def test_an_impossible_confidence_is_refused_and_leaves_nothing(store):
    with pytest.raises(sqlite3.IntegrityError):
        store.journal.propose("anna", [draft(dedupe_key="good"), draft(dedupe_key="bad", confidence=1.5)])
    assert store.journal.entries("anna") == []


# --- what the steward shows ------------------------------------------------------------------------------

def test_a_shown_suggestion_lands_in_the_journal_once(svc, store, clock):
    store.add_point(A, "Rechnung Muster GmbH", due="2026-12-16", minutes=10)
    clock["now"] = T0 + 2 * DAY                               # the deadline has passed
    assert "Vorschlag" in run(svc, "/punkte")[0]
    entry, = store.journal.entries("anna")
    assert (entry.topic, entry.area, entry.status) == ("point 1", "point_due", "proposed")
    assert entry.reason == "The deadline has passed."
    assert entry.chosen.startswith("move the deadline to 2026-12-")
    run(svc, "/punkte")
    run(svc, "/zeit")
    svc.plan_brief_line()
    assert len(store.journal.entries("anna")) == 1
    assert store.points(A)[0].due == "2026-12-16"             # a suggestion changes nothing


def test_the_text_of_a_point_stays_out_of_the_journal(tmp_path, svc, store, clock):
    store.add_point(A, "Geschenk Musterfrau", due="2026-12-16", minutes=10, private=True)
    clock["now"] = T0 + 2 * DAY
    run(svc, "/punkte")
    stored, = rows(tmp_path, "SELECT * FROM agent_decisions")
    assert "Geschenk" not in repr(stored) and "Musterfrau" not in repr(stored)
    assert store.journal.entries("anna")[0].private is True
    assert store.journal.entries("ben") == []


@pytest.mark.parametrize("show", [
    lambda svc: run(svc, "/punkte")[0], lambda svc: run(svc, "/zeit")[0],
    lambda svc: svc.plan_brief_line(), lambda svc: svc.talk_prompt("Was steht an?")])
def test_a_broken_journal_does_not_stop_the_answer(svc, store, clock, monkeypatch, caplog, show):
    store.add_point(A, "Rechnung Muster GmbH", due="2026-12-16", minutes=10)
    clock["now"] = T0 + 2 * DAY

    def broken(*args, **kw):
        raise sqlite3.OperationalError("disk I/O error near Muster GmbH")

    monkeypatch.setattr(AgentDecisions, "propose", broken)
    assert "P1" in show(svc)
    assert "suggestions not written to the journal (OperationalError)" in caplog.text
    assert "Muster GmbH" not in caplog.text


# --- the watchdog ----------------------------------------------------------------------------------------

def journal_findings(tmp_path, now, lang="en"):
    config = Config(state_dir=tmp_path, status_dir=tmp_path / "sessions", language=lang)
    found = watch.findings(config, now=now, fetch=lambda url: True, sleep=lambda seconds: None)
    return [f.text for f in found if f.key == "journal"]


def test_the_watchdog_names_unfinished_actions(tmp_path, store, allowed):
    store.journal.begin("anna", draft(topic="Muster GmbH"))
    assert journal_findings(tmp_path, T0 + 60) == []
    text, = journal_findings(tmp_path, T0 + 3600)
    assert "1 own actions" in text and "Muster" not in text
    assert "nie abgeschlossen: 1" in journal_findings(tmp_path, T0 + 3600, "de")[0]


def test_the_watchdog_reports_an_unreadable_journal_but_not_a_busy_one(tmp_path, monkeypatch):
    (tmp_path / DB_FILE).write_bytes(b"this is not a database" * 100)
    assert len(journal_findings(tmp_path, T0)) == 1

    def busy(*args, **kw):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(agent_decisions, "stuck", busy)
    assert journal_findings(tmp_path, T0) == []


# --- migration 5 -> 6 ------------------------------------------------------------------------------------

def test_the_journal_is_added_to_an_existing_database(tmp_path, monkeypatch):
    with monkeypatch.context() as older:
        older.setattr(focus, "MIGRATIONS", MIGRATIONS[:5])
        old = FocusStore(tmp_path, clock=lambda: T0)
        old.add_point(A, "Rechnung", due="2026-12-20")
        assert old.schema_version() == 5
    tables = "SELECT name FROM sqlite_master WHERE type = 'table'"
    before = {name for name, in rows(tmp_path, tables)}
    assert "agent_decisions" not in before
    assert agent_decisions.stuck(tmp_path / DB_FILE, T0) == 0

    store = FocusStore(tmp_path, clock=lambda: T0)
    assert [(p.text, p.due) for p in store.points(A)] == [("Rechnung", "2026-12-20")]
    assert store.schema_version() == len(MIGRATIONS)
    assert {name for name, in rows(tmp_path, tables)} - before == {"agent_decisions"}
    assert store.journal.entries("anna") == []
