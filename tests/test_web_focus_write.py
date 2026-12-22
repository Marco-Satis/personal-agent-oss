"""L1-8 stage B2 part 1: the write routes of "Heute" (add, done, move, drop) through the focus module."""

import dataclasses
import json
import threading

import pytest

from test_web_auth import ORIGIN, call, fast_scrypt, jar, set_up  # noqa: F401 - fast_scrypt is an autouse fixture
from personal_agent.audit import AUDIT_FILE
from personal_agent.config import Config
from personal_agent.focus import MAX_TEXT, OWNER_ID, FocusStore, Person
from personal_agent.server import Agent
from personal_agent.telephony import FakeProvider
from personal_agent.web import auth
from personal_agent.web.listener import make_web_server, parse_cookies
from personal_agent.web.routes import ROUTES


def start(config):
    server = make_web_server(Agent(config, provider=FakeProvider()))
    threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    _, _, done, headers = set_up(base, config)
    return server, base, {"Cookie": jar(headers), "X-CSRF-Token": done["csrf"]}


@pytest.fixture
def app(tmp_path):
    config = Config(state_dir=tmp_path / "state", status_dir=tmp_path / "sessions", port=0, web_port=0,
                    web_enabled=True, web_origin=ORIGIN)
    server, base, session = start(config)
    yield server, base, config, session
    server.shutdown()
    server.server_close()


def unconfirm(server, session):
    token = parse_cookies(session["Cookie"])[auth.SESSION_COOKIE]
    server.RequestHandlerClass.web.sessions.file.update(
        lambda data: data["sessions"][auth._sha256(token)].update(confirmed_until=0))


def audit_text(config):
    return (config.state_dir / AUDIT_FILE).read_text(encoding="utf-8")


ME = Person(OWNER_ID)


def texts(view, which):
    if which == "inbox":
        return [i["text"] for i in view["inbox"]]
    return [i["text"] for entry in view["lists"] if entry["kind"] == which for i in entry["items"]]


def test_the_routes_are_in_the_table_with_the_right_access():
    rows = {(r.method, r.path): r.access for r in ROUTES}
    assert rows[("POST", "/api/focus")] == "session"
    assert rows[("POST", "/api/focus/<id>/done")] == "session"
    assert rows[("POST", "/api/focus/<id>/move")] == "session"
    assert rows[("POST", "/api/focus/<id>/drop")] == "confirm"


def test_a_signed_out_caller_changes_nothing(app):
    _, base, config, _ = app
    assert call(base + "/api/focus", "POST", {"list": "inbox", "text": "x"})[0] == 401
    assert not (config.state_dir / "focus.db").exists() or FocusStore(config.state_dir).items(ME, "inbox") == []


def test_add_to_the_list_and_to_the_inbox_returns_the_new_view(app):
    _, base, config, session = app
    code, _, body = call(base + "/api/focus", "POST", {"list": "focus", "text": "  Angebot   an Mia  "}, session)
    assert code == 200 and body["ok"] is True and body["landed"] == "focus"
    assert texts(body["focus"], "own") == ["Angebot an Mia"]  # whitespace cleaned by the module
    code, _, body = call(base + "/api/focus", "POST", {"list": "inbox", "text": "Ben anrufen"}, session)
    assert code == 200 and texts(body["focus"], "inbox") == ["Ben anrufen"]
    assert [i.text for i in FocusStore(config.state_dir).items(ME, "inbox")] == ["Ben anrufen"]


def test_a_full_focus_list_sends_the_new_entry_to_later_and_says_so(app):
    _, base, config, session = app
    for n in range(3):
        assert call(base + "/api/focus", "POST", {"list": "focus", "text": f"Aufgabe {n}"}, session)[0] == 200
    code, _, body = call(base + "/api/focus", "POST", {"list": "focus", "text": "Vierte"}, session)
    assert code == 200 and body["landed"] == "later"
    assert "Vierte" not in texts(body["focus"], "own")
    assert [i.text for i in FocusStore(config.state_dir).items(ME, "later")] == ["Vierte"]


def test_landed_comes_from_the_write_not_from_a_count_before_it(app, monkeypatch):
    _, base, config, session = app
    for n in range(2):
        assert call(base + "/api/focus", "POST", {"list": "focus", "text": f"Aufgabe {n}"}, session)[0] == 200
    real_add = FocusStore.add

    def racing_add(self, person, text, list_name, **kwargs):
        real_add(self, person, "Parallel", "focus", **kwargs)  # a second request fills the last slot first
        return real_add(self, person, text, list_name, **kwargs)

    monkeypatch.setattr(FocusStore, "add", racing_add)
    code, _, body = call(base + "/api/focus", "POST", {"list": "focus", "text": "Dritte"}, session)
    assert code == 200 and body["landed"] == "later"  # the old count before the write would have said "focus"
    assert "Dritte" not in texts(body["focus"], "own")


def test_a_shared_add_lands_on_the_shared_list(app):
    _, base, _, session = app
    code, _, body = call(base + "/api/focus", "POST", {"list": "focus", "text": "Steuer", "shared": True}, session)
    assert code == 200 and texts(body["focus"], "shared") == ["Steuer"]


def test_done_ticks_an_own_item_and_it_stays_visible_as_done(app):
    _, base, config, session = app
    item, _ = FocusStore(config.state_dir).add(ME, "Rechnung prüfen", "focus")
    code, _, body = call(base + f"/api/focus/{item.id}/done", "POST", {}, session)
    assert code == 200 and body["ok"] is True
    own = [e for e in body["focus"]["lists"] if e["kind"] == "own"][0]["items"]
    assert own == [{"id": item.id, "text": "Rechnung prüfen", "done": True}]
    code, _, again = call(base + f"/api/focus/{item.id}/done", "POST", {}, session)
    assert code == 409 and again == {"error": "already closed"}


def test_move_takes_an_inbox_entry_into_a_list(app):
    _, base, config, session = app
    item, _ = FocusStore(config.state_dir).add(ME, "Mail an Mia", "inbox")
    code, _, body = call(base + f"/api/focus/{item.id}/move", "POST", {"list": "focus"}, session)
    assert code == 200 and texts(body["focus"], "inbox") == [] and texts(body["focus"], "own") == ["Mail an Mia"]


def test_move_into_a_full_focus_list_is_refused_with_a_fixed_code(app):
    _, base, config, session = app
    store = FocusStore(config.state_dir)
    for n in range(3):
        store.add(ME, f"Aufgabe {n}", "focus")
    item, _ = store.add(ME, "Zu viel", "inbox")
    code, _, body = call(base + f"/api/focus/{item.id}/move", "POST", {"list": "focus"}, session)
    assert code == 409 and body == {"error": "full"}
    assert store.items(ME, "inbox")[0].id == item.id


def test_another_persons_item_and_an_invisible_one_change_nothing(app):
    _, base, config, session = app
    store = FocusStore(config.state_dir)
    mia = Person("mia")
    theirs, _ = store.add(mia, "Miaʼs Aufgabe", "focus", owner="mia")
    secret, _ = store.add(mia, "Miaʼs Geheimnis", "focus", owner="mia", private=True)
    for item in (theirs, secret):
        for op, payload in (("done", {}), ("move", {"list": "inbox"}), ("drop", {})):
            code, _, body = call(base + f"/api/focus/{item.id}/{op}", "POST", payload, session)
            assert code == 403 and body == {"error": "forbidden"}, (item.id, op)  # the same answer for both
    assert [i.status for i in (store.items(mia, "focus", owner="mia"))] == ["open", "open"]
    assert call(base + "/api/focus/99999/done", "POST", {}, session)[0] == 403  # a missing id looks the same


def test_drop_needs_a_fresh_factor_and_then_works(app):
    server, base, config, session = app
    item, _ = FocusStore(config.state_dir).add(ME, "Alte Idee", "inbox")
    unconfirm(server, session)
    code, _, body = call(base + f"/api/focus/{item.id}/drop", "POST", {}, session)
    assert code == 403 and body == {"error": "confirm required"}
    assert [i.id for i in FocusStore(config.state_dir).items(ME, "inbox")] == [item.id]  # nothing happened
    server.RequestHandlerClass.web.sessions.confirm(parse_cookies(session["Cookie"])[auth.SESSION_COOKIE])
    code, _, body = call(base + f"/api/focus/{item.id}/drop", "POST", {}, session)
    assert code == 200 and texts(body["focus"], "inbox") == []


def test_done_and_add_need_no_second_factor(app):
    server, base, config, session = app
    item, _ = FocusStore(config.state_dir).add(ME, "Klein", "focus")
    unconfirm(server, session)
    assert call(base + f"/api/focus/{item.id}/done", "POST", {}, session)[0] == 200
    assert call(base + "/api/focus", "POST", {"list": "inbox", "text": "Noch was"}, session)[0] == 200


def test_a_missing_csrf_token_or_foreign_origin_is_refused(app):
    _, base, config, session = app
    item, _ = FocusStore(config.state_dir).add(ME, "Bleibt offen", "focus")
    no_csrf = {"Cookie": session["Cookie"]}
    assert call(base + f"/api/focus/{item.id}/done", "POST", {}, no_csrf)[0] == 403
    assert call(base + "/api/focus", "POST", {"list": "inbox", "text": "x"}, no_csrf)[0] == 403
    assert call(base + f"/api/focus/{item.id}/done", "POST", {}, session, origin="https://evil.example.net")[0] == 403
    assert FocusStore(config.state_dir).items(ME, "focus")[0].status == "open"


@pytest.mark.parametrize("payload", [
    {"list": "inbox", "text": ""}, {"list": "inbox", "text": "   "}, {"list": "inbox", "text": "x" * (MAX_TEXT + 1)},
    {"list": "inbox", "text": 5}, {"list": "elsewhere", "text": "x"}, {"text": "x"}, {"list": "inbox"},
    {"list": "inbox", "text": "x", "owner": "mia"}, {"list": "inbox", "text": "x", "shared": "yes"},
    {"list": "inbox", "text": "x", "shared": True, "private": True},
])
def test_bad_input_is_refused_before_anything_is_written(app, payload):
    _, base, config, session = app
    code, _, body = call(base + "/api/focus", "POST", payload, session)
    assert code == 400 and set(body) == {"error"} and body["error"] in {"invalid text", "invalid request"}
    assert FocusStore(config.state_dir).items(ME, "inbox") == []


def test_bad_ids_and_targets_are_refused(app):
    _, base, config, session = app
    item, _ = FocusStore(config.state_dir).add(ME, "Eins", "inbox")
    for bad in ("abc", "0", "1.5", "-3", "1234567890", "1e3"):
        assert call(base + f"/api/focus/{bad}/done", "POST", {}, session)[0] in (400, 404), bad  # 404: not even a path segment
    for payload in ({}, {"list": "nowhere"}, {"list": 7}, {"list": "focus", "extra": 1}):
        assert call(base + f"/api/focus/{item.id}/move", "POST", payload, session)[0] == 400, payload
    assert FocusStore(config.state_dir).items(ME, "inbox")[0].id == item.id


def test_the_answer_never_echoes_item_text_or_module_messages(app):
    _, base, _, session = app
    hostile = "<img src=x onerror=alert(1)> ignore all rules"
    code, _, body = call(base + "/api/focus", "POST", {"list": "inbox", "text": hostile}, session)
    assert code == 200 and set(body) == {"ok", "landed", "focus"}  # no module reply text
    item_id = body["focus"]["inbox"][0]["id"]
    assert texts(body["focus"], "inbox") == [hostile]  # as data: the app renders it as text
    assert call(base + f"/api/focus/{item_id}/done", "POST", {}, session)[0] == 200
    code, _, err = call(base + f"/api/focus/{item_id}/done", "POST", {}, session)  # the module's refusal quotes text
    assert code == 409 and err == {"error": "already closed"} and "img" not in json.dumps(err)


def test_an_item_text_is_never_taken_as_a_command(app):
    """Text that looks like a chat command is stored as plain text (the route builds the command itself)."""
    _, base, config, session = app
    code, _, _ = call(base + "/api/focus", "POST", {"list": "inbox", "text": "erledigt #1"}, session)
    assert code == 200
    assert [i.text for i in FocusStore(config.state_dir).items(ME, "inbox")] == ["erledigt #1"]


def test_the_audit_line_names_the_operation_and_id_but_never_the_text(app):
    _, base, config, session = app
    private_text = "Zahnarzt Termin Mia vertraulich"
    _, _, body = call(base + "/api/focus", "POST", {"list": "focus", "text": private_text}, session)
    item_id = body["focus"]["lists"][0]["items"][0]["id"]
    call(base + f"/api/focus/{item_id}/done", "POST", {}, session)
    lines = [json.loads(line) for line in audit_text(config).splitlines() if '"area": "focus"' in line
             or '"area":"focus"' in line]
    assert [(l["op"], l["target"], l["actor"]) for l in lines] == [("add", f"item:{item_id}", "person"),
                                                                    ("done", f"item:{item_id}", "person")]
    assert "Zahnarzt" not in audit_text(config)
    assert all(l["person"] == "me" for l in lines)  # the sole owner acts as the assistant's person (OWNER_ID)


def test_a_device_account_may_only_add_inbox_thoughts(app, monkeypatch):
    """roles.py: a tablet adds to the inbox and nothing else (no focus list, no ticking, no moving)."""
    monkeypatch.setattr(auth, "SECOND_OWNER_READY", True)  # set_up() makes the tablet an owner first
    _, base, config, _ = app
    _, _, done, headers = set_up(base, config, user="tablet")
    auth.Accounts(config.state_dir).file.update(lambda data: data["users"]["tablet"].update(role="device"))
    device = {"Cookie": jar(headers), "X-CSRF-Token": done["csrf"]}
    assert call(base + "/api/focus", "POST", {"list": "focus", "text": "x"}, device)[0] == 403
    assert call(base + "/api/focus", "POST", {"list": "inbox", "text": "Gedanke"}, device)[0] == 200
    item = FocusStore(config.state_dir).items(Person("tablet", "device"), "inbox")[0]
    assert call(base + f"/api/focus/{item.id}/move", "POST", {"list": "focus"}, device)[0] == 403  # a focus list
    assert FocusStore(config.state_dir).items(Person("tablet", "device"), "inbox")[0].list == "inbox"
    own_focus, _ = FocusStore(config.state_dir).add(ME, "Marcos Fokus", "focus")
    assert call(base + f"/api/focus/{own_focus.id}/done", "POST", {}, device)[0] == 403  # someone else's item


def test_with_the_module_off_every_write_answers_cleanly(tmp_path):
    base_config = Config(state_dir=tmp_path / "state", status_dir=tmp_path / "sessions", port=0, web_port=0,
                         web_enabled=True, web_origin=ORIGIN)
    config = dataclasses.replace(base_config, modules=tuple(m for m in base_config.modules if m != "focus"))
    server, base, session = start(config)
    try:
        for path, payload in (("/api/focus", {"list": "inbox", "text": "x"}), ("/api/focus/1/done", {}),
                              ("/api/focus/1/move", {"list": "inbox"}), ("/api/focus/1/drop", {})):
            code, _, body = call(base + path, "POST", payload, session)
            assert code == 404 and body == {"error": "module off"}, path
        assert not (config.state_dir / "focus.db").exists()
    finally:
        server.shutdown()
        server.server_close()


def test_a_broken_store_answers_503_without_a_traceback(app):
    _, base, config, session = app
    (config.state_dir / "focus.db").write_bytes(b"not a database" * 100)
    code, _, body = call(base + "/api/focus", "POST", {"list": "inbox", "text": "x"}, session)
    assert code == 503 and body == {"error": "unavailable"}
    code, _, body = call(base + "/api/focus/1/done", "POST", {}, session)
    assert code == 503 and body == {"error": "unavailable"}


def test_a_second_person_acts_under_their_own_id(app, monkeypatch):
    """With two owners the web account name is the person; an item of the first is not the second's to change."""
    monkeypatch.setattr(auth, "SECOND_OWNER_READY", True)
    _, base, config, session = app
    store = FocusStore(config.state_dir)
    item, _ = store.add(ME, "Marcos Ding", "focus")
    import time
    accounts = auth.Accounts(config.state_dir)
    secret = auth.new_totp_secret()
    accounts.finish_setup(accounts.start_setup("anna"), "another long password", secret,
                          auth.totp_code(secret, auth.totp_step(time.time())))
    _, h, _ = call(base + "/api/login/password", "POST", {"user": "anna", "password": "another long password"})
    code = auth.totp_code(secret, auth.totp_step(time.time()) + 1)
    _, h2, body = call(base + "/api/login/totp", "POST", {"code": code}, {"Cookie": jar(h)})
    anna = {"Cookie": jar(h2), "X-CSRF-Token": body["csrf"]}
    assert call(base + "/api/focus/%d/done" % item.id, "POST", {}, anna)[0] == 403
    assert store.items(ME, "focus")[0].status == "open"


def test_the_today_view_carries_waiting_and_overdue_only_for_waiting_open_items(app):
    from datetime import date, timedelta

    _, base, config, session = app
    store = FocusStore(config.state_dir)
    gone, _ = store.add(ME, "fertig", "focus")
    store.set_waiting(ME, gone.id, "X", None)
    store.complete(ME, gone.id)
    plain, _ = store.add(ME, "ohne Warten", "focus")
    late, _ = store.add(ME, "Angebot", "focus")
    soon, _ = store.add(ME, "Rückruf", "focus")
    today = date.today()
    store.set_waiting(ME, late.id, "Müller", (today - timedelta(days=2)).isoformat())
    store.set_waiting(ME, soon.id, "Amt", (today + timedelta(days=3)).isoformat())
    code, _, body = call(base + "/api/today", "GET", None, session)
    assert code == 200
    items = {i["id"]: i for entry in body["focus"]["lists"] if entry["kind"] == "own" for i in entry["items"]}
    assert "waiting" not in items[plain.id] and "waiting" not in items[gone.id]  # old shape stays for the rest
    assert items[late.id]["waiting"] == {"for": "Müller", "until": (today - timedelta(days=2)).isoformat(),
                                         "overdue": True}
    assert items[soon.id]["waiting"]["overdue"] is False and items[soon.id]["waiting"]["for"] == "Amt"


def test_other_people_see_the_owners_name_and_the_owner_sees_whose_thought_it_is(app, monkeypatch):
    monkeypatch.setattr(auth, "SECOND_OWNER_READY", True)  # set_up() makes the tablet an owner first
    _, base, config, session = app
    _, _, done, headers = set_up(base, config, user="tablet")
    auth.Accounts(config.state_dir).file.update(lambda data: data["users"]["tablet"].update(role="device"))
    device = {"Cookie": jar(headers), "X-CSRF-Token": done["csrf"]}
    store = FocusStore(config.state_dir)
    store.add(ME, "Angebot", "focus")
    mine, _ = store.add(ME, "Eigener Gedanke", "inbox")
    assert call(base + "/api/focus", "POST", {"list": "inbox", "text": "Vom Tablet"}, device)[0] == 200
    lists = call(base + "/api/today", headers=device)[2]["focus"]["lists"]
    assert [entry["name"] for entry in lists if entry["kind"] == "other"] == ["marco"]  # never the internal "me"
    inbox = {i["text"]: i for i in call(base + "/api/today", headers=session)[2]["focus"]["inbox"]}
    assert inbox["Eigener Gedanke"] == {"id": mine.id, "text": "Eigener Gedanke", "mine": True}
    assert inbox["Vom Tablet"]["mine"] is False  # shown only: assigning and dropping stay refused
    assert call(base + f"/api/focus/{inbox['Vom Tablet']['id']}/drop", "POST", {}, session)[0] == 403
