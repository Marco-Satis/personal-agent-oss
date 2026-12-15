"""L1-6 part 2: the connections page. States and times only; no password path exists in the web listener."""

import threading
from pathlib import Path

import pytest

from test_web_approvals import FakeNotifier, unconfirm  # noqa: F401
from test_web_auth import ORIGIN, call, fast_scrypt, jar, set_up  # noqa: F401 - fast_scrypt is an autouse fixture

from personal_agent.config import Config
from personal_agent.mail import MailCache, MailService, config_stamp
from personal_agent.remote import ApprovalInbox
from personal_agent.server import Agent
from personal_agent.telephony import FakeProvider
from personal_agent.web import auth
from personal_agent.web.listener import make_web_server

MAILBOX_SUBJECT = "Invoice <script>alert(1)</script> for user@example.invalid"


class FakeWorker:
    """Answers `describe` like the real worker; never sees a password."""

    def __init__(self, names):
        self.names = names

    def call(self, command, payload, timeout_s=None):
        assert command == "describe"
        return {"accounts": [{"name": n, "address": f"{n}@example.invalid"} for n in self.names], "calendars": []}


def scan(name, error=None, folder_error=None):
    folder = {"uidvalidity": 7, "uidnext": 3, "messages": 2, "unseen": 1,
              "records": [{"uid": 1, "date": 1.0, "from_name": "Mia", "from_addr": "mia@example.invalid",
                           "subject": MAILBOX_SUBJECT, "flags": {"seen": False}, "size": 10}]}
    if folder_error:
        folder = {"error": folder_error}
    return {"name": name, "error": error, "folders": {"INBOX": folder}}


def make_app(tmp_path, modules, role=None):
    mail_file = tmp_path / "mail.json"
    mail_file.write_text("{}")  # an empty stand-in: nothing here is ever read, only lstat'ed
    mail_file.chmod(0o600)
    config = Config(state_dir=tmp_path / "state", status_dir=tmp_path / "sessions", port=0, web_port=0,
                    web_enabled=True, web_origin=ORIGIN, modules=modules,
                    mail_config=mail_file if "mail" in modules else None)
    inbox = ApprovalInbox(FakeNotifier(), "https://agent.tailnet.example", pin="731946")
    server = make_web_server(Agent(config, provider=FakeProvider(), approvals=inbox))
    threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    _, _, done, headers = set_up(base, config)
    if role:
        auth.Accounts(config.state_dir).file.update(lambda data: data["users"]["marco"].update(role=role))
    session = {"Cookie": jar(headers), "X-CSRF-Token": done["csrf"]}
    return server, base, config, session


@pytest.fixture
def app(tmp_path):
    server, base, config, session = make_app(tmp_path, ("brief", "mail"))
    web = server.RequestHandlerClass.web
    worker = FakeWorker(["alpha", "beta", "gamma", "delta", "eps"])
    web._mail = MailService(config, worker, MailCache(config.state_dir), problem=None)
    yield server, base, config, session
    server.shutdown()
    server.server_close()


def test_states_are_fixed_words_and_no_mailbox_text_leaks(app):
    _, base, config, session = app
    cache = MailCache(config.state_dir)
    cache.merge_scan({"accounts": [scan("alpha"), scan("beta", error="auth"), scan("delta", error="timeout"),
                                   scan("eps", folder_error="folder_missing")]})
    code, _, body = call(base + "/api/mail/accounts", headers=session)
    assert code == 200 and body["configured"] and body["available"] and body["poll"] is False
    states = {a["name"]: a for a in body["accounts"]}
    assert [a["name"] for a in body["accounts"]] == ["alpha", "beta", "gamma", "delta", "eps"]
    assert states["alpha"]["state"] == "ok" and isinstance(states["alpha"]["checked_at"], float)
    assert states["beta"]["state"] == "refused"
    assert states["gamma"] == {"name": "gamma", "state": "never", "checked_at": None}
    assert states["delta"]["state"] == "error" and states["delta"]["code"] == "timeout"
    assert states["eps"]["state"] == "error" and states["eps"]["code"] == "folder_missing"
    text = str(body)
    for needle in ("example.invalid", "script", "Invoice", "Mia", "password", "INBOX"):
        assert needle not in text


def test_a_paused_account_after_a_refused_login_is_shown_as_refused(app):
    _, base, config, session = app
    cache = MailCache(config.state_dir)
    stamp = config_stamp(config.mail_config)
    cache.merge_scan({"accounts": [scan("alpha")]})
    cache.record_logins({"accounts": [{"name": "alpha", "error": "auth"}]}, stamp)
    states = {a["name"]: a["state"] for a in call(base + "/api/mail/accounts", headers=session)[2]["accounts"]}
    assert states["alpha"] == "refused"
    cache.record_logins({"accounts": [{"name": "alpha", "error": None}]}, stamp)  # a good scan lifts the pause
    states = {a["name"]: a["state"] for a in call(base + "/api/mail/accounts", headers=session)[2]["accounts"]}
    assert states["alpha"] == "ok"


def test_without_the_worker_the_cache_alone_names_the_accounts(app):
    server, base, config, session = app
    web = server.RequestHandlerClass.web
    web._mail = MailService(config, None, MailCache(config.state_dir), problem="the mail worker service is not installed")
    MailCache(config.state_dir).merge_scan({"accounts": [scan("alpha")]})
    code, _, body = call(base + "/api/mail/accounts", headers=session)
    assert code == 200 and body["available"] is False and [a["name"] for a in body["accounts"]] == ["alpha"]
    assert "installed" not in str(body)  # the reason is a fixed word for the app, never the server's text


def test_the_system_page_carries_the_same_view(app):
    _, base, config, session = app
    MailCache(config.state_dir).merge_scan({"accounts": [scan("alpha")]})
    mail = call(base + "/api/system", headers=session)[2]["mail"]
    assert mail["configured"] and mail["accounts"][0]["name"] == "alpha"


def test_mail_off_says_not_configured(tmp_path):
    server, base, _, session = make_app(tmp_path, ("brief",))
    try:
        assert call(base + "/api/mail/accounts", headers=session)[2] == {
            "configured": False, "available": False, "poll": False, "accounts": []}
    finally:
        server.shutdown()
        server.server_close()


def test_a_role_without_mail_sees_nothing(tmp_path):
    server, base, _, session = make_app(tmp_path, ("brief", "mail"), role="device")
    try:
        assert call(base + "/api/mail/accounts", headers=session)[0] == 403
        assert call(base + "/api/system", headers=session)[2]["mail"] is None
    finally:
        server.shutdown()
        server.server_close()


def test_the_page_needs_a_session(app):
    _, base, _, _ = app
    assert call(base + "/api/mail/accounts")[0] == 401


@pytest.mark.parametrize("method,path", [("PUT", "/api/mail/accounts"), ("DELETE", "/api/mail/accounts"),
                                         ("PUT", "/api/secrets/mail_password"), ("DELETE", "/api/secrets/x"),
                                         ("POST", "/api/mail/test"), ("POST", "/api/mail/test-draft")])
def test_no_route_takes_a_mail_password(app, method, path):
    """The web listener has no handler that could receive or store a password: the answer is 501 and nothing
    lands in the state folder (the password belongs to the mail worker alone)."""
    _, base, config, session = app
    payload = {"name": "alpha", "host": "imap.example.invalid", "user": "u", "password": "never-stored-pw-123"}  # pragma: allowlist secret
    code, _, _ = call(base + path, method, payload, session)
    assert code == 501
    stored = "".join(p.read_text(errors="ignore") for p in Path(config.state_dir).rglob("*") if p.is_file())
    assert "never-stored-pw-123" not in stored
