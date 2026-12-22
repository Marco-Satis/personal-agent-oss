"""1b (MB356): "waiting for ... until ..." on focus items (J3) and the evening carry-over with a day note (J5)."""

import sqlite3
from datetime import date, datetime

import pytest

from personal_agent.config import Config
from personal_agent.focus import (
    DB_FILE, MAX_FOCUS, MIGRATIONS, SHARED, FocusCommand, FocusError, FocusService, FocusStore, Person,
    parse_focus_command, parse_until,
)
from personal_agent.roles import Role

A = Person("anna", Role.OWNER)
B = Person("ben", Role.OWNER)
EMP = Person("emil", Role.EMPLOYEE)
T0 = datetime(2026, 12, 15, 9, 0).timestamp()  # Tuesday 15.12.2026


@pytest.fixture
def store(tmp_path):
    clock = {"now": T0}
    s = FocusStore(tmp_path, clock=lambda: clock["now"])
    s.clock_box = clock
    return s


def run(svc, text):
    return svc.command(parse_focus_command(text))


# --- schema ---------------------------------------------------------------------------------------------


def test_an_old_database_is_taken_forward_to_the_new_schema(tmp_path):
    conn = sqlite3.connect(tmp_path / DB_FILE)
    for statement in "".join(MIGRATIONS[:2]).split(";"):
        if statement.strip():
            conn.execute(statement)
    conn.execute("PRAGMA user_version = 2")
    conn.execute("INSERT INTO items (text, list, owner, visibility, created_by, created_at, day)"
                 " VALUES ('old', 'focus', 'anna', 'team', 'anna', 1.0, '2026-12-01')")
    conn.commit()
    conn.close()
    store = FocusStore(tmp_path, clock=lambda: T0)
    assert store.schema_version() == len(MIGRATIONS) >= 3
    old = store.items(A, "focus")[0]
    assert old.text == "old" and old.waiting_for is None and old.waiting_until is None


# --- dates -----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("raw,expected", [
    ("2026-12-20", "2026-12-20"), ("20.12.", "2026-12-20"), ("5.1.", "2027-01-05"), ("5.1.2028", "2028-01-05"),
    ("10.12.", "2026-12-10"),   # a few days back: this year, shown as overdue
    ("01.12.2026", "2026-12-01"),
])
def test_parse_until(raw, expected):
    assert parse_until(raw, date(2026, 12, 15)) == expected


@pytest.mark.parametrize("raw", ["", "morgen", "31.02.", "2026-13-01", "2026-12-1", "20.12", "20-12-2026", "99.99.",
                                 "20.12.26", "2026-12-20 12:00"])
def test_parse_until_refuses_everything_else(raw):
    with pytest.raises(FocusError, match="date"):
        parse_until(raw, date(2026, 12, 15))


# --- commands ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("text,expected", [
    ("/wartet 3 auf Rückruf Müller bis 20.12.", FocusCommand("wait", arg="Rückruf Müller", item_id=3, until="20.12.")),
    ("/wartet #3 auf Angebot", FocusCommand("wait", arg="Angebot", item_id=3)),
    ("/WARTET 3 AUF Angebot BIS 2026-12-24", FocusCommand("wait", arg="Angebot", item_id=3, until="2026-12-24")),
    ("/waiting 3 for supplier until 2026-12-24", FocusCommand("wait", arg="supplier", item_id=3, until="2026-12-24")),
    ("/wartet 3 aus", FocusCommand("wait_clear", item_id=3)),
    ("/wartet 3", FocusCommand("wait_usage")),
    ("/wartet", FocusCommand("wait_usage")),
    ("/wartet 3 auf", FocusCommand("wait_usage")),
    ("/wartet 3 auf X bis", FocusCommand("wait_usage")),
    ("/wartet 3 auf bis 20.12.", FocusCommand("wait_usage")),
    ("/wartet 3 auf X bis 1.1. bis 2.1.", FocusCommand("wait_usage")),
    ("/wartet drei auf X", FocusCommand("wait_usage")),
    ("/übertrag", FocusCommand("carry")), ("/uebertrag", FocusCommand("carry")),
    ("/übertrag heute", FocusCommand("carry_usage")),
])
def test_parse_waiting_and_carry(text, expected):
    assert parse_focus_command(text) == expected


@pytest.mark.parametrize("text", ["wartet 3 auf Müller", "!/wartet 3 auf Müller", "übertrag", "Ich wartet 3 auf x"])
def test_without_the_leading_slash_it_is_no_shortcut(text):
    assert parse_focus_command(text) is None


# --- waiting: rules, rights, views ------------------------------------------------------------------------------


def test_waiting_keeps_the_item_on_the_list_and_in_the_count(store):
    svc = FocusService(store, A, "de")
    for n in range(MAX_FOCUS):
        run(svc, f"/fokus Aufgabe {n}")
    assert run(svc, "/wartet 1 auf Müller bis 20.12.") == ("#1: wartet auf Müller bis 20.12.", False)
    item = store.items(A, "focus", owner="anna")[0]
    assert (item.waiting_for, item.waiting_until, item.list, item.status) == ("Müller", "2026-12-20", "focus", "open")
    # still three open: a fourth goes to later, as before
    assert store.add(A, "vierter", "focus")[1] == "later"
    assert run(svc, "/wartet 1 aus") == ("#1: wartet nicht mehr", False)
    cleared = store.items(A, "focus", owner="anna")[0]
    assert cleared.waiting_for is None and cleared.waiting_until is None


def test_waiting_text_is_cleaned_and_limited(store):
    svc = FocusService(store, A, "de")
    run(svc, "/fokus x")
    run(svc, "/wartet 1 auf   Herr​   Müller  ")
    assert store.items(A, "focus")[0].waiting_for == "Herr Müller"
    text, failed = run(svc, "/wartet 1 auf " + "x" * 101)
    assert failed and "longer than" in text
    assert run(svc, "/wartet 1 auf X bis 31.02.")[1]  # an impossible date changes nothing
    assert store.items(A, "focus")[0].waiting_for == "Herr Müller"


def test_only_open_focus_items_can_wait(store):
    svc = FocusService(store, A, "de")
    run(svc, "/fokus eins")
    run(svc, "/inbox Idee")
    done, _ = store.add(A, "fertig", "focus")
    store.complete(A, done.id)
    assert "only focus items" in run(svc, "/wartet 2 auf X")[0]
    assert "already done" in run(svc, f"/wartet {done.id} auf X")[0]
    assert run(svc, "/wartet 99 auf X")[1]


def test_waiting_follows_the_rights(store):
    item, _ = store.add(A, "annas", "focus")
    private, _ = store.add(A, "geheim", "focus", private=True)
    with pytest.raises(FocusError, match="role"):
        store.set_waiting(EMP, item.id, "X", None)
    with pytest.raises(FocusError, match="no item"):
        store.set_waiting(B, private.id, "X", None)  # a private item of someone else stays invisible
    # the assistant's own-list check: another person's item is not an own change, unknown ones neither
    svc_b = FocusService(store, B, "de")
    assert not svc_b.own_change(FocusCommand("wait", arg="X", item_id=item.id))
    assert not svc_b.own_change(FocusCommand("wait_clear", item_id=999))
    assert FocusService(store, A, "de").own_change(FocusCommand("wait", arg="X", item_id=item.id))


def test_views_show_who_and_when_and_mark_overdue(store):
    svc = FocusService(store, A, "de")
    run(svc, "/fokus Angebot")
    run(svc, "/fokus gemeinsam Steuer")
    run(svc, "/wartet 1 auf Müller bis 20.12.")
    run(svc, "/wartet 2 auf Amt bis 10.12.")  # before today: overdue
    counts, lines = svc.brief_view()
    assert lines[0] == "Fokus · du: #1 Angebot ⏳ wartet auf Müller bis 20.12."
    assert lines[1] == "Fokus · gemeinsam: #2 Steuer ⏳ wartet auf Amt bis 10.12. ⚠ überfällig"
    assert "wartet auf Müller bis 20.12." in svc.evening_lines()[1]
    assert "wartet auf Müller bis 20.12." in run(svc, "/fokus")[0]
    assert "überfällig" in run(svc, "/fokus")[0]
    en = FocusService(store, A, "en")
    assert en.brief_view()[1][0] == "Focus · you: #1 Angebot ⏳ waiting for Müller until 2026-12-20"
    assert en.brief_view()[1][1].endswith("until 2026-12-10 ⚠ overdue")
    # today itself is not overdue; a done item shows no waiting
    store.clock_box["now"] = datetime(2026, 12, 20, 9, 0).timestamp()
    assert "überfällig" not in svc.brief_view()[1][0]
    run(svc, "/erledigt 1")
    assert "wartet" not in run(svc, "/fokus")[0].splitlines()[1]


def test_the_waiting_text_never_reaches_the_audit_line(store, tmp_path):
    from personal_agent.audit import read_audit

    svc = FocusService(store, A, "de")
    run(svc, "/fokus x")
    run(svc, "/wartet 1 auf Geheimname bis 20.12.")
    run(svc, "/wartet 1 aus")
    lines = [(e["op"], e.get("target")) for e in read_audit(tmp_path, 50) if e["action"] == "change"]
    assert ("wait", "item:1") in lines and ("wait_clear", "item:1") in lines
    from personal_agent.audit import AUDIT_FILE

    assert "Geheimname" not in (tmp_path / AUDIT_FILE).read_text(encoding="utf-8")


# --- carry-over -----------------------------------------------------------------------------------------------


def test_carry_over_moves_only_open_focus_items_of_today_or_earlier(store):
    svc = FocusService(store, A, "de")
    run(svc, "/fokus eins")
    run(svc, "/fokus zwei")
    run(svc, "/fokus gemeinsam drei")
    run(svc, "/fokus privat vier")
    run(svc, "/inbox Idee")
    run(svc, "/erledigt 2")
    run(svc, "/wartet 1 auf X bis 20.12.")
    other, _ = store.add(B, "bens", "focus")           # another person's list is not touched
    old = store.add(A, "alt", "later")[0]              # not a focus item
    store.clock_box["now"] = T0 + 60
    reply, failed = run(svc, "/übertrag")
    assert not failed and reply.startswith("Auf morgen übertragen: #1 eins ⏳ wartet auf X bis 20.12.; #3 drei; #4 vier")
    days = {i.id: i.day for i in (store.items(A, "focus", owner="anna") + store.items(A, "focus", owner=SHARED))}
    assert days == {1: "2026-12-16", 3: "2026-12-16", 4: "2026-12-16"}
    assert store.items(B, "focus", owner="ben")[0].day == "2026-12-15" == other.day
    assert store.items(A, "later")[0].day == old.day == "2026-12-15"
    # nothing deleted: the done item is still there, the waiting mark survived
    done = store.items(A, "focus", owner="anna", include_done_since=T0 - 1)
    assert [(i.id, i.status) for i in done] == [(1, "open"), (4, "open"), (2, "done")]
    assert done[0].waiting_for == "X"
    # the second run on the same day carries nothing
    assert run(svc, "/übertrag") == ("Nichts zu übertragen", False)


def test_carry_over_picks_up_items_of_earlier_days_and_without_a_day(store):
    svc = FocusService(store, A, "de")
    run(svc, "/fokus eins")
    run(svc, "/fokus zwei")
    conn = sqlite3.connect(store.path)
    conn.execute("UPDATE items SET day = '2026-12-01' WHERE id = 1")
    conn.execute("UPDATE items SET day = NULL WHERE id = 2")
    conn.commit()
    conn.close()
    assert [i.id for i in store.carry_over(A)] == [1, 2]
    assert {i.day for i in store.items(A, "focus")} == {"2026-12-16"}
    store.clock_box["now"] = datetime(2026, 12, 16, 20, 0).timestamp()  # the next evening: carried once more
    assert [i.id for i in store.carry_over(A)] == [1, 2]
    assert {i.day for i in store.items(A, "focus")} == {"2026-12-17"}


def test_carry_over_needs_the_right_to_edit_and_leaves_audit_lines_without_text(store, tmp_path):
    with pytest.raises(FocusError, match="role"):
        store.carry_over(Person("tablet", Role.DEVICE))
    from personal_agent.audit import read_audit

    svc = FocusService(store, A, "de")
    run(svc, "/fokus Vertrauliches")
    run(svc, "/fokus Zweites")
    run(svc, "/übertrag")
    lines = [(e["op"], e.get("target")) for e in read_audit(tmp_path, 50) if e["action"] == "change"]
    assert lines.count(("carry", "item:1")) == 1 and ("carry", "item:2") in lines
    assert run(svc, "/übertrag")[0] == "Nichts zu übertragen"
    assert [l for l in lines if l[0] == "carry"] == [("carry", "item:1"), ("carry", "item:2")]
    assert svc.own_change(FocusCommand("carry"))


# --- evening update and day note ------------------------------------------------------------------------------


def test_the_evening_update_carries_over_and_writes_the_day_note(tmp_path):
    from personal_agent.focus import OWNER_ID
    from personal_agent.rhythm import focus_evening_lines
    from personal_agent.vault import Vault

    config = Config(state_dir=tmp_path / "state", status_dir=tmp_path / "s", language="de",
                    vault_dir=tmp_path / "vault")
    assert config.vault_path == tmp_path / "vault"
    vault = Vault(config.vault_path, "de")
    vault.init()
    config.state_dir.mkdir(exist_ok=True)
    store = FocusStore(config.state_dir, clock=lambda: T0)
    me = Person(OWNER_ID)
    store.add(me, "Angebot", "focus")
    store.add(me, "Steuer", "focus")
    store.add(me, "Geheim", "focus", private=True)
    store.set_waiting(me, 2, "Amt", "2026-12-10")
    store.complete(me, 1)
    store.add_highlight(me, "Sonne am Mittag")
    lines = focus_evening_lines(config, T0)
    assert lines[0] == "Heute erledigt: 1: Angebot"
    assert lines[1] == "Noch offen in deinem Fokus: #2 Steuer ⏳ wartet auf Amt bis 10.12. ⚠ überfällig; #3 Geheim"
    assert lines[2] == "Auf morgen übertragen: #2 Steuer ⏳ wartet auf Amt bis 10.12. ⚠ überfällig; #3 Geheim"
    assert lines[-1].startswith("Rückblick:")
    assert {i.day for i in store.items(me, "focus")} == {"2026-12-16"}
    note = vault.read_output("tag-2026-12-15.md")
    assert note == ("# Tagesnotiz 2026-12-15\n\n## Erledigt\n- #1 Angebot\n\n## Highlights\n- Sonne am Mittag\n\n"
                    "## Auf morgen übertragen\n- #2 Steuer ⏳ wartet auf Amt bis 10.12. ⚠ überfällig\n"
                    "- (+1 privat, nicht aufgeführt)\n")
    assert "Geheim" not in note
    # a repeat (its delivery failed) carries nothing again and still names what was moved
    again = focus_evening_lines(config, T0 + 30)
    assert again[2] == lines[2] and {i.day for i in store.items(me, "focus")} == {"2026-12-16"}
    assert vault.read_output("tag-2026-12-15.md") == note


def test_the_day_note_is_only_written_into_an_existing_vault(tmp_path):
    from personal_agent.focus import OWNER_ID
    from personal_agent.rhythm import focus_evening_lines

    config = Config(state_dir=tmp_path / "state", status_dir=tmp_path / "s", language="en",
                    vault_dir=tmp_path / "novault")
    config.state_dir.mkdir(exist_ok=True)
    FocusStore(config.state_dir, clock=lambda: T0).add(Person(OWNER_ID), "Offer", "focus")
    lines = focus_evening_lines(config, T0)
    assert lines[1] == "Still open in your focus: #1 Offer" and lines[2] == "Carried to tomorrow: #1 Offer"
    assert not (tmp_path / "novault").exists()  # no vault, no note, nothing created


# --- "/übertrag" writes the day note too (Marco 15.12.2026 18:58, 1b-3) ---------------------------------------------


def _carry_setup(tmp_path):
    from personal_agent.focus import OWNER_ID, FocusService
    from personal_agent.rhythm import _write_day_note
    from personal_agent.vault import Vault

    config = Config(state_dir=tmp_path / "state", status_dir=tmp_path / "s", language="de", vault_dir=tmp_path / "vault")
    vault = Vault(config.vault_path, "de")
    vault.init()
    config.state_dir.mkdir(exist_ok=True)
    store = FocusStore(config.state_dir, clock=lambda: T0)
    service = FocusService(store, Person(OWNER_ID), "de")
    service.after_carry = lambda carried: _write_day_note(config, service, carried)
    store.add(Person(OWNER_ID), "Angebot", "focus")
    store.add(Person(OWNER_ID), "Geheim", "focus", private=True)
    return config, vault, store, service


def test_the_carry_command_writes_the_day_note(tmp_path):
    config, vault, store, service = _carry_setup(tmp_path)
    reply, _ = service.command(parse_focus_command("/übertrag"))
    assert reply.startswith("Auf morgen übertragen: #1 Angebot")
    note = vault.read_output("tag-2026-12-15.md")
    assert "## Auf morgen übertragen\n- #1 Angebot\n- (+1 privat, nicht aufgeführt)\n" in note
    assert "Geheim" not in note


def test_the_evening_note_keeps_what_the_carry_command_moved_earlier(tmp_path):
    from personal_agent.rhythm import focus_evening_lines

    config, vault, store, service = _carry_setup(tmp_path)
    service.command(parse_focus_command("/übertrag"))
    focus_evening_lines(config, T0 + 60)  # nothing left to carry: the list must not vanish from the note
    assert "- #1 Angebot" in vault.read_output("tag-2026-12-15.md").split("## Auf morgen übertragen")[1]


def test_an_item_added_after_the_carry_does_not_hide_what_was_moved_before(tmp_path):
    from personal_agent.focus import OWNER_ID
    from personal_agent.rhythm import focus_evening_lines

    config, vault, store, service = _carry_setup(tmp_path)

    def noted():
        return vault.read_output("tag-2026-12-15.md").split("## Auf morgen übertragen")[1]

    service.command(parse_focus_command("/übertrag"))
    store.add(Person(OWNER_ID), "Steuer", "focus")
    service.command(parse_focus_command("/übertrag"))          # moves only the new one, the note keeps both
    assert "- #1 Angebot" in noted() and "- #3 Steuer" in noted()
    store.complete(Person(OWNER_ID), 3)
    store.add(Person(OWNER_ID), "Anruf", "focus")
    lines = focus_evening_lines(config, T0 + 60)
    assert "Auf morgen übertragen: #1 Angebot; #2 Geheim; #4 Anruf" in lines
    assert "- #1 Angebot" in noted() and "- #4 Anruf" in noted()


def test_a_failing_day_note_never_fails_the_carry_command(tmp_path):
    config, vault, store, service = _carry_setup(tmp_path)

    def boom(_carried):
        raise RuntimeError("vault gone")

    service.after_carry = boom
    reply, _ = service.command(parse_focus_command("/übertrag"))
    assert reply.startswith("Auf morgen übertragen")


@pytest.mark.parametrize("raw,today,expected", [
    ("28.12.", date(2027, 1, 5), "2026-12-28"),    # a week ago: overdue, not eleven months ahead
    ("05.01.", date(2026, 12, 28), "2027-01-05"),
    ("29.02.", date(2026, 12, 15), "2028-02-29"),  # the next one that exists
    ("29.02.", date(2028, 3, 1), "2028-02-29"),
    ("29.02.", date(2097, 1, 1), "2104-02-29"),    # 2100 is no leap year
])
def test_a_date_without_a_year_takes_the_nearest_fitting_one(raw, today, expected):
    assert parse_until(raw, today) == expected
