"""L1-5: approvals, today and system in the signed-in app (roles, fresh factor, four-eyes, audit)."""

import threading

import pytest

from test_web_auth import ORIGIN, call, fast_scrypt, jar, set_up  # noqa: F401 - fast_scrypt is an autouse fixture
from personal_agent.audit import read_audit
from personal_agent.config import Config
from personal_agent.remote import ApprovalInbox
from personal_agent.server import Agent
from personal_agent.telephony import FakeProvider
from personal_agent.web import auth
from personal_agent.web.listener import make_web_server, parse_cookies


class FakeNotifier:
    def post(self, text):
        return True


@pytest.fixture
def app(tmp_path):
    config = Config(state_dir=tmp_path / "state", status_dir=tmp_path / "sessions", port=0, web_port=0,
                    web_enabled=True, web_origin=ORIGIN)
    inbox = ApprovalInbox(FakeNotifier(), "https://agent.tailnet.example", pin="731946")
    server = make_web_server(Agent(config, provider=FakeProvider(), approvals=inbox))
    threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    _, _, done, headers = set_up(base, config)
    session = {"Cookie": jar(headers), "X-CSRF-Token": done["csrf"]}
    yield server, base, config, inbox, session
    server.shutdown()
    server.server_close()


def unconfirm(server, session):
    token = parse_cookies(session["Cookie"])[auth.SESSION_COOKIE]
    server.RequestHandlerClass.web.sessions.file.update(
        lambda data: data["sessions"][auth._sha256(token)].update(confirmed_until=0))


def test_list_and_decide_a_level_2_request_with_an_audit_line_naming_the_person(app):
    _, base, config, inbox, session = app
    entry = inbox.register("Write", 2, 'file notes/a.md <script>', 300)
    code, _, body = call(base + "/api/approvals", headers=session)
    assert code == 200 and [a["id"] for a in body["approvals"]] == [entry.id]
    assert body["approvals"][0]["summary"] == 'file notes/a.md <script>'  # plain text; the app never renders HTML
    assert call(base + "/api/today", headers=session)[2]["approvals_pending"] == 1
    assert call(base + f"/api/approvals/{entry.id}", "POST", {"decision": "allow"}, session)[2] == {"ok": True}
    assert entry.state == "allowed" and entry.decided_by == "marco"
    line = [e for e in read_audit(config.state_dir) if e.get("channel") == "web"][0]
    assert line["person"] == "marco" and line["decision"] == "allow" and line["tool"] == "Write"
    assert call(base + f"/api/approvals/{entry.id}", "POST", {"decision": "allow"}, session)[0] == 404


def test_level_3_needs_a_fresh_factor(app):
    server, base, _, inbox, session = app
    entry = inbox.register("Bash", 3, "rm -rf build/", 300)
    unconfirm(server, session)
    code, _, body = call(base + f"/api/approvals/{entry.id}", "POST", {"decision": "allow"}, session)
    assert code == 403 and body == {"error": "confirm required"} and entry.state == "pending"
    assert call(base + f"/api/approvals/{entry.id}", "POST", {"decision": "deny"}, session)[0] == 200  # deny: always
    assert entry.state == "denied"


def test_level_3_stays_locked_in_the_app_after_too_many_wrong_entries(app, monkeypatch):
    _, base, _, inbox, session = app
    entry = inbox.register("Bash", 3, "deploy", 300)
    monkeypatch.setattr(inbox.lockout, "disabled", lambda: True)  # locked while the request was already waiting
    code, _, body = call(base + f"/api/approvals/{entry.id}", "POST", {"decision": "allow"}, session)
    assert code == 403 and body == {"error": "level-3 approvals are locked"}  # the app compares this text
    assert entry.state == "denied"
    plain = inbox.register("Write", 2, "x", 300)
    assert call(base + f"/api/approvals/{plain.id}", "POST", {"decision": "allow"}, session)[0] == 200  # level 2 goes on


def test_a_single_owner_approves_level_3_right_after_signing_in(app):
    _, base, _, inbox, session = app
    entry = inbox.register("Bash", 3, "deploy", 300)
    assert call(base + f"/api/approvals/{entry.id}", "POST", {"decision": "allow"}, session)[0] == 200  # MB334 (a)


def test_with_a_second_owner_the_own_level_3_request_needs_the_other(app, monkeypatch):
    monkeypatch.setattr(auth, "SECOND_OWNER_READY", True)  # the sign-up block is not the subject here
    _, base, config, inbox, session = app
    accounts = auth.Accounts(config.state_dir)
    token = accounts.start_setup("anna")
    entry = inbox.register("Bash", 3, "deploy", 300)
    entry.initiator = "marco"
    assert call(base + f"/api/approvals/{entry.id}", "POST", {"decision": "allow"}, session)[0] == 200  # anna not set up
    import time

    secret = auth.new_totp_secret()
    accounts.finish_setup(token, "another long password", secret, auth.totp_code(secret, auth.totp_step(time.time())))
    entry = inbox.register("Bash", 3, "deploy", 300)
    entry.initiator = "marco"
    code, _, body = call(base + f"/api/approvals/{entry.id}", "POST", {"decision": "allow"}, session)
    assert code == 403 and "another owner" in body["error"] and entry.state == "pending"


def test_bad_decisions_and_csrf(app):
    _, base, _, inbox, session = app
    entry = inbox.register("Write", 2, "x", 300)
    assert call(base + f"/api/approvals/{entry.id}", "POST", {"decision": "maybe"}, session)[0] == 400
    assert call(base + f"/api/approvals/{entry.id}", "POST", {"decision": "allow"},
                {"Cookie": session["Cookie"]})[0] == 403  # no CSRF token
    assert call(base + "/api/approvals/" + "x" * 32, "POST", {"decision": "allow"}, session)[0] == 404


def test_a_device_account_sees_no_approvals(app, monkeypatch):
    monkeypatch.setattr(auth, "SECOND_OWNER_READY", True)  # set_up() makes the tablet an owner first
    _, base, config, inbox, _ = app
    inbox.register("Write", 2, "x", 300)
    _, _, done, headers = set_up(base, config, user="tablet")
    auth.Accounts(config.state_dir).file.update(lambda data: data["users"]["tablet"].update(role="device"))
    device = {"Cookie": jar(headers), "X-CSRF-Token": done["csrf"]}
    assert call(base + "/api/approvals", headers=device)[0] == 403
    assert call(base + "/api/today", headers=device)[2]["approvals_pending"] == 0


def test_system_names_states_never_secrets(app):
    _, base, _, _, session = app
    code, _, body = call(base + "/api/system", headers=session)
    assert code == 200 and body["approvals"] is True and body["telegram"] is False
    assert "token" not in str(body).lower().replace("telegram", "")


def test_a_second_session_of_the_same_person_is_still_the_same_person(app, monkeypatch):
    """Four-eyes is bound to the login id, not to the session: signing in again does not help."""
    import time

    monkeypatch.setattr(auth, "SECOND_OWNER_READY", True)

    _, base, config, inbox, _ = app
    accounts = auth.Accounts(config.state_dir)
    secret = auth.new_totp_secret()
    accounts.finish_setup(accounts.start_setup("anna"), "another long password", secret,
                          auth.totp_code(secret, auth.totp_step(time.time())))
    entry = inbox.register("Bash", 3, "deploy", 300)
    entry.initiator = "marco"
    _, h, _ = call(base + "/api/login/password", "POST", {"user": "marco", "password": "correct horse battery"})
    users = auth.Accounts(config.state_dir).get("marco")
    code = auth.totp_code(users["totp"]["secret"], auth.totp_step(time.time()) + 1)
    _, h2, body = call(base + "/api/login/totp", "POST", {"code": code}, {"Cookie": jar(h)})
    second = {"Cookie": jar(h2), "X-CSRF-Token": body["csrf"]}
    assert call(base + f"/api/approvals/{entry.id}", "POST", {"decision": "allow"}, second)[0] == 403
    assert entry.state == "pending"


def test_the_list_marks_requests_that_only_the_one_time_link_may_allow(app):
    """A mail-send request travels through the one-time page (send code), not through the app (Stufe B1)."""
    _, base, _, inbox, session = app
    plain = inbox.register("Write", 2, "x", 300)
    link = inbox.register("mail_send", 3, "send a draft", 300)
    link.send_pin = True
    rows = {a["id"]: a for a in call(base + "/api/approvals", headers=session)[2]["approvals"]}
    assert rows[plain.id]["link_only"] is False and rows[link.id]["link_only"] is True
    assert call(base + f"/api/approvals/{link.id}", "POST", {"decision": "allow"}, session)[0] == 400
    assert call(base + f"/api/approvals/{link.id}", "POST", {"decision": "deny"}, session)[0] == 200


def test_system_reports_service_and_backup_state_without_paths(app):
    import time

    from personal_agent import watch
    from personal_agent.backup import record_probe

    _, base, config, _, session = app
    health = call(base + "/api/system", headers=session)[2]["health"]
    assert health["agent"]["state"] == "never" and health["backup"]["state"] == "none"
    assert health["probe"]["state"] == "none"
    watch.beat(config.state_dir)
    health = call(base + "/api/system", headers=session)[2]["health"]
    assert health["agent"]["state"] == "ok" and isinstance(health["agent"]["time"], int)
    assert str(config.state_dir) not in str(health)
