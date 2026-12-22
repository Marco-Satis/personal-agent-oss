"""Mail-Hub stage 5: the worker's `send` command (SMTP submission, STARTTLS enforced) and its config keys.

A fake SMTP server and a fake IMAP server run in-process on 127.0.0.1 with a test-only certificate; no
test touches a real mail server or sends a real mail.
"""

import dataclasses
import json
import time

import pytest

from fake_imap import FakeIMAP, Folder, Msg
from fake_smtp import FakeSMTP
from mail_helpers import PASSWORD, USER, account, certs, plain  # noqa: F401 - certs is a fixture
from personal_agent.mail_worker import (
    CODE_PERIOD_S, COMMANDS, ERROR_CODES, SendCode, handle, make_code_record, totp)
from personal_agent.mailconfig import MailConfigError, parse_connector_config

ADDRESS = "me@example.org"
VALIDITY = 1700000000
ANSWERED = {"folder": "INBOX", "uidvalidity": VALIDITY, "uid": 1}
SECRET = b"12345678901234567890"
_CODES: list = []  # the current test's SendCode (the hardened worker's send code, in tmp_path)


class Steps:
    """A clock one 30-second step further at every check: each send in a test gets its own fresh code."""

    def __init__(self):
        self.t = 1_700_000_000.0

    def __call__(self):
        self.t += CODE_PERIOD_S
        return self.t

    def next_code(self):
        return totp(SECRET, int(self.t + CODE_PERIOD_S) // CODE_PERIOD_S)


def make_codes(root):
    """A send-code store like the hardened setup's: secret 0600 and state directory 0700, both ours."""
    state = root / "state"
    state.mkdir(parents=True)
    state.chmod(0o700)
    record = root / "send-code"
    record.write_text(make_code_record(SECRET) + "\n")
    record.chmod(0o600)
    return SendCode(record, state, clock=Steps())


def next_code():
    return _CODES[0].clock.next_code()


@pytest.fixture(autouse=True)
def codes(tmp_path):
    _CODES[:] = [make_codes(tmp_path / "code")]
    yield _CODES[0]
    _CODES.clear()


def config_for(*accounts):
    return parse_connector_config(json.dumps({"version": 1, "accounts": list(accounts)}).encode())


@pytest.fixture
def imap(certs):
    """The account's IMAP side: uid 1 in INBOX comes from alice@example.net (the reply's recipient)."""
    srv = FakeIMAP(str(certs.cert), str(certs.key), password=PASSWORD, folders={"INBOX": Folder(
        "INBOX", uidvalidity=VALIDITY, messages=[Msg(1, plain(sender="Alice <alice@example.net>")),
                                                 Msg(2, plain(sender="Bob <bob@example.net>"))])})
    yield srv
    srv.close()


@pytest.fixture
def sender_account(certs, imap):
    def make(port, ca_file="trusted", **extra):
        data = {"address": ADDRESS, "smtp_host": "127.0.0.1", "smtp_port": port, "allow_send": True}
        data.update(extra)
        return account(port=imap.port, ca_file=certs.ca if ca_file == "trusted" else ca_file, **data)
    return make


def send(cfg, deadline=20, send_pin="hardened", **fields):
    request = {"protocol": 1, "command": "send", "deadline_s": deadline, "account": "work",
               "to": "alice@example.net", "subject": "Re: Budget", "body": "Thanks, done.",
               "reply_to_mail": ANSWERED, "pin": next_code(), **fields}
    return handle(request, cfg, time.monotonic(), send_pin=_CODES[0] if send_pin == "hardened" else send_pin)


@pytest.fixture
def smtp(certs):
    servers = []

    def start(**kw):
        srv = FakeSMTP(str(certs.cert), str(certs.key), user=USER, **{"password": PASSWORD, **kw})
        servers.append(srv)
        return srv

    yield start
    for srv in servers:
        srv.close()


def test_send_is_a_worker_command_with_fixed_codes():
    assert "send" in COMMANDS
    assert {"send_disabled", "no_starttls", "rejected"} <= ERROR_CODES


def test_send_delivers_one_message_inside_tls(smtp, sender_account):
    srv = smtp()
    response = send(config_for(sender_account(srv.port)))
    assert response["ok"] is True and response["sent"] is True
    assert len(srv.messages) == 1
    message = srv.messages[0]
    assert message["tls"] is True
    assert message["from"] == ADDRESS and message["to"] == ["alice@example.net"]
    assert b"Subject: Re: Budget" in message["data"] and b"Thanks, done." in message["data"]
    assert srv.auth_before_tls is False
    verbs = [c.split(" ", 1)[0].upper() for c in srv.commands]
    assert verbs.index("STARTTLS") < verbs.index("AUTH") < verbs.index("MAIL")


def test_send_refuses_a_server_without_starttls_before_auth(smtp, sender_account):
    srv = smtp(starttls=False)
    response = send(config_for(sender_account(srv.port)))
    assert response["ok"] is False and response["errors"][0]["code"] == "no_starttls"
    assert "AUTH" not in srv.commands and srv.messages == []
    assert srv.auth_before_tls is False


def test_send_needs_allow_send(smtp, sender_account):
    srv = smtp()
    response = send(config_for(sender_account(srv.port, allow_send=False)))
    assert response["ok"] is False and response["errors"][0]["code"] == "send_disabled"
    assert srv.commands == []


def test_wrong_password_is_auth(smtp, sender_account):
    srv = smtp()
    response = send(config_for(sender_account(srv.port, password="wrong-password")))
    assert response["errors"][0]["code"] == "auth"
    assert srv.messages == []


def test_refused_recipient_is_rejected(smtp, sender_account):
    srv = smtp(reject_rcpt=True)
    response = send(config_for(sender_account(srv.port)))
    assert response["errors"][0]["code"] == "rejected"
    assert srv.messages == []


def test_untrusted_certificate_is_tls(smtp, sender_account):
    srv = smtp()
    cfg = config_for(sender_account(srv.port, ca_file=None))
    response = send(cfg)
    assert response["errors"][0]["code"] == "tls"
    assert "AUTH" not in srv.commands and srv.messages == []


@pytest.mark.parametrize("fields", [
    {"to": "alice@example.net, eve@example.org"},
    {"to": "not an address"},
    {"body": 42},
])
def test_send_only_builds_from_validated_fields(smtp, sender_account, fields):
    srv = smtp()
    response = send(config_for(sender_account(srv.port)), **fields)
    assert response["ok"] is False and response["errors"][0]["code"] == "bad_request"
    assert srv.commands == []


def test_error_answers_carry_no_server_text(smtp, sender_account):
    srv = smtp(reject_rcpt=True)
    response = send(config_for(sender_account(srv.port)))
    assert "no such user" not in json.dumps(response)


def test_send_answers_only_the_sender_of_the_answered_mail(smtp, sender_account, imap):
    srv = smtp()
    response = send(config_for(sender_account(srv.port)), to="bob@example.net")  # uid 1 is from alice
    assert response["ok"] is False and response["errors"][0]["code"] == "not_a_reply"
    assert srv.commands == []
    # the look into the account is read-only: EXAMINE and a PEEK fetch of the From header
    assert {c.split()[0] for c in imap.commands} <= {"CAPABILITY", "LOGIN", "EXAMINE", "UID", "LOGOUT", "NOOP"}
    assert imap.violations == [] and any("BODY.PEEK[HEADER.FIELDS (FROM)]" in c for c in imap.commands)


@pytest.mark.parametrize("answered", [
    {"folder": "INBOX", "uidvalidity": VALIDITY + 1, "uid": 1},   # the folder was rebuilt
    {"folder": "INBOX", "uidvalidity": VALIDITY, "uid": 99},      # the mail is gone
])
def test_send_refuses_a_stale_or_missing_answered_mail(smtp, sender_account, answered):
    srv = smtp()
    response = send(config_for(sender_account(srv.port)), reply_to_mail=answered)
    assert response["errors"][0]["code"] == "not_a_reply" and srv.commands == []


@pytest.mark.parametrize("answered", [None, {"folder": "Spam", "uidvalidity": VALIDITY, "uid": 1},
                                      {"folder": "INBOX", "uidvalidity": VALIDITY, "uid": "1"}])
def test_send_needs_a_valid_answered_mail(smtp, sender_account, answered):
    srv = smtp()
    fields = {} if answered is None else {"reply_to_mail": answered}
    request = {"protocol": 1, "command": "send", "deadline_s": 20, "account": "work", "to": "alice@example.net",
               "subject": "Re: Budget", "body": "Thanks", "pin": next_code(), **fields}
    response = handle(request, config_for(sender_account(srv.port)), time.monotonic(), send_pin=_CODES[0])
    assert response["ok"] is False and response["errors"][0]["code"] == "bad_request" and srv.commands == []


def test_a_lost_answer_after_data_is_uncertain(smtp, sender_account):
    srv = smtp(drop_after_data=True)
    response = send(config_for(sender_account(srv.port)))
    assert response["ok"] is False and response["errors"][0]["code"] == "uncertain"
    assert len(srv.messages) == 1  # the server did take it: the parent must not offer a retry


def test_a_temporary_auth_refusal_does_not_pause_the_account(smtp, sender_account):
    srv = smtp(auth_fail="454", password="another-password")  # pragma: allowlist secret
    response = send(config_for(sender_account(srv.port)))
    assert response["errors"][0]["code"] == "protocol" and srv.messages == []


def test_no_auth_after_starttls_is_no_auth(smtp, sender_account):
    srv = smtp(offer_auth=False)
    response = send(config_for(sender_account(srv.port)))
    assert response["errors"][0]["code"] == "no_auth" and srv.messages == []


def test_allow_send_needs_address_and_smtp_host():
    with pytest.raises(MailConfigError, match="allow_send needs address and smtp_host"):
        config_for(account(allow_send=True, address=ADDRESS))
    with pytest.raises(MailConfigError, match="allow_send needs address and smtp_host"):
        config_for(account(allow_send=True, smtp_host="smtp.example.org"))


def test_send_keys_are_validated():
    with pytest.raises(MailConfigError, match="smtp_port"):
        config_for(account(smtp_host="smtp.example.org", smtp_port=0))
    with pytest.raises(MailConfigError, match="allow_send must be true or false"):
        config_for(account(allow_send="yes"))
    with pytest.raises(MailConfigError, match="smtp_host"):
        config_for(account(smtp_host="https://smtp.example.org"))


def test_sending_is_off_by_default():
    acct = config_for(account()).accounts[0]
    assert acct.allow_send is False and acct.smtp_host is None and acct.smtp_port == 587


def test_describe_reports_allow_send(sender_account):
    response = handle({"protocol": 1, "command": "describe"},
                      config_for(sender_account(587)), time.monotonic())
    assert response["accounts"][0]["allow_send"] is True


# --- MailService.send_draft: switch, own drafts only, level-3 approval, at most once -------------------

from personal_agent.config import Config  # noqa: E402
from personal_agent.mail import MailCache, MailService, SendableDrafts, WorkerError  # noqa: E402

NOW = time.mktime((2026, 12, 9, 9, 0, 0, 0, 0, -1))


class StubWorker:
    def __init__(self, send=None):
        self.send_result = send if send is not None else {"ok": True, "errors": [], "account": "work", "sent": True}
        self.draft_result = {"ok": True, "errors": [], "account": "work", "folder": "Drafts"}
        self.message_id = None
        self.calls = []

    def call(self, command, payload, timeout_s=None):
        self.calls.append((command, payload))
        if command == "scan":
            folder = {"uidvalidity": 7, "uidnext": 99, "messages": 1, "unseen": 1, "records": [
                {"uid": 1, "date": NOW - 3600, "flags": {"seen": False, "answered": False}, "size": 100,
                 "from_name": "Alice", "from_addr": "alice@example.org", "subject": "Anfrage Termin",
                 "list": False, "auto": False,
                 **({"message_id": self.message_id} if self.message_id else {})}]}
            return {"ok": True, "errors": [], "accounts": [{"name": "work", "error": None,
                                                            "folders": {"INBOX": folder}}]}
        if command == "draft":
            return self.draft_result
        if command == "send":
            if isinstance(self.send_result, BaseException):
                raise self.send_result
            return self.send_result
        if command == "describe":
            return {"accounts": [{"name": "work"}]}
        raise AssertionError(command)

    def sends(self):
        return [payload for command, payload in self.calls if command == "send"]


@pytest.fixture
def svc_config(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PA_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("PA_VAULT_DIR", str(tmp_path / "vault"))
    conn = tmp_path / "secret" / "mail.json"
    conn.parent.mkdir()
    conn.write_text("{}")
    conn.chmod(0o600)
    monkeypatch.setenv("PA_MAIL_CONFIG", str(conn))
    monkeypatch.setenv("PA_MAIL_SEND", "on")
    for name in ("PA_LANGUAGE", "PA_MODULES"):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "state").mkdir()
    (tmp_path / "vault").mkdir()
    # the hardened worker (PA_MAIL_WORKER_SERVICE) would force the /etc config: the switch is set on the result
    return dataclasses.replace(Config.from_env(), mail_worker_service=True)


def drafted(config, worker):
    svc = MailService(config, worker, MailCache(config.state_dir, clock=lambda: NOW), clock=lambda: NOW,
                      since=lambda: NOW - 7200)
    svc.refresh(True, "console")
    ref = svc.cache.load().messages()[0].ref
    text, error = svc.draft_reply(ref, "Hallo Alice,\nDienstag passt.\n")
    assert not error, text
    return svc, ref


class Approver:
    def __init__(self, answer=True):
        self.answer, self.summaries = answer, []

    def __call__(self, summary):
        self.summaries.append(summary)
        return self.answer


def test_send_needs_the_global_switch(svc_config, monkeypatch):
    monkeypatch.setenv("PA_MAIL_SEND", "off")
    config = Config.from_env()
    worker = StubWorker()
    svc, ref = drafted(config, worker)
    approve = Approver()
    text, error = svc.send_draft(ref, approve)
    assert error and "PA_MAIL_SEND" in text
    assert approve.summaries == [] and worker.sends() == []


def test_send_asks_once_and_sends_exactly_the_saved_draft(svc_config):
    worker = StubWorker()
    svc, ref = drafted(svc_config, worker)
    approve = Approver()
    text, error = svc.send_draft(ref, approve)
    assert not error and text.startswith("sent from")
    [summary] = approve.summaries
    assert "alice@example.org" in summary and "Dienstag passt." in summary
    [payload] = worker.sends()
    assert payload["to"] == "alice@example.org" and payload["subject"] == "Re: Anfrage Termin"
    assert payload["body"] == "Hallo Alice,\nDienstag passt." and payload["account"] == "work"
    assert payload["reply_to_mail"] == {"folder": "INBOX", "uidvalidity": 7, "uid": 1}
    assert "written by a Claude session" not in summary
    # at most once
    text, error = svc.send_draft(ref, approve)
    assert error and "already sent" in text and len(worker.sends()) == 1
    log = (svc_config.state_dir / "mail-sent.log").read_text()
    assert '"to_domain":"example.org"' in log and "alice" not in log


def test_denied_approval_sends_nothing_and_keeps_the_draft(svc_config):
    worker = StubWorker()
    svc, ref = drafted(svc_config, worker)
    text, error = svc.send_draft(ref, Approver(False))
    assert error and "denied" in text and worker.sends() == []
    assert SendableDrafts(svc_config.state_dir).get(ref)["state"] == "draft"


def test_only_own_drafts_can_be_sent(svc_config):
    worker = StubWorker()
    svc = MailService(svc_config, worker, MailCache(svc_config.state_dir, clock=lambda: NOW), clock=lambda: NOW,
                      since=lambda: NOW - 7200)
    svc.refresh(True, "console")
    ref = svc.cache.load().messages()[0].ref
    approve = Approver()
    text, error = svc.send_draft(ref, approve)
    assert error and "no own draft" in text and approve.summaries == [] and worker.sends() == []


def test_a_timeout_is_never_retried_blindly(svc_config):
    worker = StubWorker(send=WorkerError("timeout"))
    svc, ref = drafted(svc_config, worker)
    text, error = svc.send_draft(ref, Approver())
    assert error and "look into your sent mail" in text and "--mark" in text
    assert SendableDrafts(svc_config.state_dir).get(ref)["state"] == "unknown"
    approve = Approver()
    text, error = svc.send_draft(ref, approve)
    assert error and "may have gone out" in text and len(worker.sends()) == 1 and approve.summaries == []
    # a new draft cannot replace one whose send may have gone out, and the answer says so
    text, draft_error = svc.draft_reply(ref, "Neuer Text")
    assert not draft_error and "earlier send of this mail is still open" in text
    assert SendableDrafts(svc_config.state_dir).get(ref)["body"] == "Hallo Alice,\nDienstag passt."
    # the person settles it after looking into the sent folder
    assert svc.mark_sent_state(ref, "sent") == (f"draft {ref} marked as sent", False)
    assert svc.mark_sent_state(ref, "sent")[1] is True  # nothing open any more


def test_a_refused_send_frees_the_draft_again(svc_config):
    worker = StubWorker(send={"ok": False, "errors": [{"account": "work", "code": "no_starttls"}]})
    svc, ref = drafted(svc_config, worker)
    text, error = svc.send_draft(ref, Approver())
    assert error and "STARTTLS" in text
    assert SendableDrafts(svc_config.state_dir).get(ref)["state"] == "draft"


@pytest.mark.parametrize(("code", "counted", "text_part"), [
    ("pin_wrong", 1, "wrong send code"), ("pin_locked", 1, "too many wrong send codes"),
    ("pin_used", 0, "already used"), ("pin_required", 0, "missing"),
])
def test_wrong_send_codes_are_counted_for_the_caller(svc_config, code, counted, text_part):
    worker = StubWorker(send={"ok": False, "errors": [{"account": "work", "code": code}]})
    svc, ref = drafted(svc_config, worker)
    seen = []
    text, error = svc.send_draft(ref, Approver("123456"), on_wrong_code=lambda: seen.append(1))
    assert error and text_part in text and len(seen) == counted
    assert SendableDrafts(svc_config.state_dir).get(ref)["state"] == "draft"


def test_claim_lets_only_one_parallel_send_through(tmp_path):
    store = SendableDrafts(tmp_path)
    assert store.put("abc123", {"account": "work", "to": "a@example.org", "subject": "Re: x", "body": "hi"})
    approved = store.get("abc123")
    assert store.claim("abc123", approved) is True
    assert store.claim("abc123", approved) is False
    assert store.finish("abc123", "sent") is True
    assert store.put("abc123", {"account": "work", "to": "a@example.org", "subject": "Re: x", "body": "new"})
    assert store.get("abc123")["state"] == "draft"  # a sent draft may be followed by a new reply


def test_mail_send_needs_serve_and_api_token(svc_config):
    from personal_agent.cli import mail_send_via_serve

    lines = []
    text, error = mail_send_via_serve(svc_config, "abc123", write=lines.append)
    assert error and "PA_API_TOKEN" in text and lines == []


def test_the_send_code_from_the_approval_goes_only_to_the_worker(svc_config, caplog):
    worker = StubWorker()
    svc, ref = drafted(svc_config, worker)
    text, error = svc.send_draft(ref, lambda summary: "246813")
    assert not error, text
    [payload] = worker.sends()
    assert payload["pin"] == "246813"
    assert "246813" not in caplog.text and "246813" not in text
    assert "246813" not in (svc_config.state_dir / "mail-sent.log").read_text()


def test_an_approval_without_pin_sends_no_pin_field(svc_config):
    worker = StubWorker()
    svc, ref = drafted(svc_config, worker)
    svc.send_draft(ref, Approver())
    [payload] = worker.sends()
    assert "pin" not in payload


def test_mail_is_an_accepted_approval_origin():
    from personal_agent.remote import ORIGIN_RE

    assert ORIGIN_RE.fullmatch("mail") and not ORIGIN_RE.fullmatch("mail send")


def test_a_new_draft_during_the_approval_is_not_sent_under_the_old_approval(svc_config):
    worker = StubWorker()
    svc, ref = drafted(svc_config, worker)

    def approve_while_redrafting(summary):
        assert "Dienstag passt." in summary
        _, error = svc.draft_reply(ref, "Ganz anderer Text")
        assert not error
        return True

    text, error = svc.send_draft(ref, approve_while_redrafting)
    assert error and "changed" in text and worker.sends() == []
    assert SendableDrafts(svc_config.state_dir).get(ref)["body"] == "Ganz anderer Text"


@pytest.mark.parametrize("failure", [
    {"ok": False, "errors": [{"account": "work", "code": "uncertain"}]},
    {"ok": False, "errors": [{"account": "work", "code": "something_new"}]},
    WorkerError("crashed"), WorkerError("bad_output"), WorkerError("no_answer"), KeyboardInterrupt(),
])
def test_anything_after_the_worker_started_is_unknown_not_draft(svc_config, failure):
    worker = StubWorker(send=failure)
    svc, ref = drafted(svc_config, worker)
    text, error = svc.send_draft(ref, Approver())
    assert error and "--mark" in text
    assert SendableDrafts(svc_config.state_dir).get(ref)["state"] == "unknown"


def test_a_worker_that_never_started_frees_the_draft(svc_config):
    worker = StubWorker(send=WorkerError("unavailable"))
    svc, ref = drafted(svc_config, worker)
    text, error = svc.send_draft(ref, Approver())
    assert error and "unavailable" in text and "--mark" not in text
    assert SendableDrafts(svc_config.state_dir).get(ref)["state"] == "draft"


def test_not_a_reply_frees_the_draft_with_a_hint(svc_config):
    worker = StubWorker(send={"ok": False, "errors": [{"account": "work", "code": "not_a_reply"}]})
    svc, ref = drafted(svc_config, worker)
    text, error = svc.send_draft(ref, Approver())
    assert error and "no longer in the account" in text
    assert SendableDrafts(svc_config.state_dir).get(ref)["state"] == "draft"


def test_a_draft_longer_than_the_approval_page_is_not_sendable(svc_config):
    worker = StubWorker()
    svc, ref = drafted(svc_config, worker)  # a short sendable draft first
    text, error = svc.draft_reply(ref, "Zeile mit Inhalt.\n" * 200)
    assert not error and "too long for mail send" in text
    approve = Approver()
    text, error = svc.send_draft(ref, approve)  # the older short draft must not go out in its place
    assert error and "no own draft" in text and approve.summaries == [] and worker.sends() == []


def test_a_draft_written_by_a_claude_session_says_so_on_the_approval_page(svc_config):
    worker = StubWorker()
    svc, ref = drafted(svc_config, worker)
    _, error = svc.draft_reply(ref, "Hallo Alice,\nich melde mich.", origin="mcp")
    assert not error
    approve = Approver()
    svc.send_draft(ref, approve)
    assert "written by a Claude session" in approve.summaries[0]


def test_the_hourly_limit_is_checked_before_the_pin(svc_config, monkeypatch):
    worker = StubWorker()
    svc, ref = drafted(svc_config, worker)
    monkeypatch.setattr(svc.cache, "reserve", lambda origin, accounts=None: (False, []))
    approve = Approver()
    text, error = svc.send_draft(ref, approve)
    assert error and "too many" in text and approve.summaries == []


def entry(body="hi", created=1.0):
    return {"account": "work", "to": "a@example.org", "subject": "Re: x", "body": body}


def test_a_crashed_send_shows_as_unknown_after_a_while(tmp_path):
    now = [1000.0]
    store = SendableDrafts(tmp_path, clock=lambda: now[0])
    assert store.put("abc123", entry())
    assert store.claim("abc123", store.get("abc123"))
    assert store.get("abc123")["state"] == "sending"
    now[0] += 601
    assert store.get("abc123")["state"] == "unknown"
    assert store.settle("abc123", "draft") and store.get("abc123")["state"] == "draft"


def test_open_sends_are_never_pushed_out(tmp_path):
    now = [1000.0]
    store = SendableDrafts(tmp_path, clock=lambda: now[0])
    assert store.put("aaaaaa", entry())
    assert store.claim("aaaaaa", store.get("aaaaaa")) and store.finish("aaaaaa", "unknown")
    for number in range(40):
        now[0] += 1
        assert store.put(f"{number:06x}", entry())
    assert store.get("aaaaaa")["state"] == "unknown"
    assert store.get("000000") is None and store.get(f"{39:06x}") is not None


def test_an_unreadable_file_is_never_overwritten(tmp_path):
    path = tmp_path / "mail-sendable.json"
    path.write_text("{not json")
    path.chmod(0o600)
    store = SendableDrafts(tmp_path)
    assert store.put("abc123", entry()) is False
    assert path.read_text() == "{not json"


def test_a_sent_reply_threads_with_the_answered_mail_like_the_saved_draft(svc_config):
    worker = StubWorker()
    worker.message_id = "<orig-1@example.org>"
    svc, ref = drafted(svc_config, worker)
    text, error = svc.send_draft(ref, Approver())
    assert not error, text
    [draft] = [payload for command, payload in worker.calls if command == "draft"]
    [payload] = worker.sends()
    assert payload["in_reply_to"] == draft["in_reply_to"] == "<orig-1@example.org>"


@pytest.mark.parametrize("stored", [None, "", "no brackets", "<a@b>\r\nBcc: x@example.org", 7])
def test_a_reply_without_a_usable_message_id_is_sent_without_the_field(svc_config, stored):
    worker = StubWorker()
    svc, ref = drafted(svc_config, worker)
    path = svc_config.state_dir / "mail-sendable.json"
    data = json.loads(path.read_text())
    data["drafts"][ref]["in_reply_to"] = stored
    path.write_text(json.dumps(data))
    text, error = svc.send_draft(ref, Approver())
    assert not error, text
    assert "in_reply_to" not in worker.sends()[0]


def test_a_refused_login_while_sending_pauses_the_account(svc_config):
    from personal_agent.mail import config_stamp

    refused = {"ok": False, "errors": [{"account": "work", "code": "auth"}]}
    stamp = config_stamp(svc_config.mail_config)
    worker = StubWorker(send=refused)
    svc, ref = drafted(svc_config, worker)
    text, error = svc.send_draft(ref, Approver())
    assert error and svc.cache.paused(stamp) == ["work"]
    text, error = svc.send_draft(ref, Approver())
    assert error and "paused" in text and len(worker.sends()) == 1  # no second login with the refused password


def test_a_refused_login_while_saving_a_draft_pauses_the_account(svc_config):
    from personal_agent.mail import config_stamp

    worker = StubWorker()
    svc, ref = drafted(svc_config, worker)
    worker.draft_result = {"ok": False, "errors": [{"account": "work", "code": "auth"}]}
    before = len(worker.calls)
    _, error = svc.draft_reply(ref, "Noch ein Text")
    assert error and svc.cache.paused(config_stamp(svc_config.mail_config)) == ["work"]
    text, error = svc.draft_reply(ref, "Noch ein Text")
    assert error and "paused" in text and len(worker.calls) == before + 1


def open_sends(store, count):
    for number in range(count):
        ref = f"{number:06x}"
        assert store.put(ref, entry())
        assert store.claim(ref, store.get(ref)) and store.finish(ref, "unknown")


def test_no_new_draft_is_promised_while_thirty_sends_are_open(tmp_path):
    store = SendableDrafts(tmp_path)
    open_sends(store, 30)
    assert store.put("abc123", entry()) is False and store.get("abc123") is None
    assert "30 earlier sends are still open" in store.refusal("abc123")
    assert store.settle("000000", "sent") and store.put("abc123", entry())
    assert store.get("abc123")["state"] == "draft"


def test_the_draft_answer_names_why_it_cannot_be_sent(svc_config, monkeypatch):
    worker = StubWorker()
    svc, ref = drafted(svc_config, worker)
    path = svc_config.state_dir / "mail-sendable.json"
    good = path.read_text()
    path.write_text("{not json")
    text, error = svc.draft_reply(ref, "Neuer Text")
    assert not error and "cannot be read" in text and "--mark" not in text
    assert path.read_text() == "{not json"  # still never overwritten
    path.write_text(good)
    monkeypatch.setattr(SendableDrafts, "_save", lambda self, drafts: False)
    text, error = svc.draft_reply(ref, "Neuer Text")
    assert not error and "could not be written" in text and "--mark" not in text


def test_the_draft_answer_does_not_blame_the_file_for_an_unusable_draft(svc_config, monkeypatch):
    svc, ref = drafted(svc_config, StubWorker())
    monkeypatch.setattr("personal_agent.mail.clean_block", lambda body, limit: ("", False))  # nothing readable is left
    text, error = svc.draft_reply(ref, "Neuer Text")
    assert not error and "empty or in a form mail send does not accept" in text
    assert "could not be written" not in text
