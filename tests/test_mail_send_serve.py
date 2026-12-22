"""Sending through serve: the one-time page asks for the send code, serve hands it to the mail worker.

The send code must never leave serve except on the worker's stdin: not to the app, not to Telegram,
not to /internal/approvals, not to the process that runs `mail send`.
"""
import dataclasses
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.client import BadStatusLine, IncompleteRead
from types import SimpleNamespace

import pytest

from personal_agent.audit import read_audit
from personal_agent.config import Config
from personal_agent.remote import ApprovalInbox, render_page
from personal_agent.server import Agent, make_server
from personal_agent.telephony import FakeProvider

TOKEN = "t" * 32
APIN = "731946"
SPIN = "246813"
PUBLIC = "https://agent.tailnet.example"
SUMMARY = "send one mail from work@example.org to alice@example.org\nsubject: Re: x\n\nHallo Alice"


class FakeNotifier:
    def __init__(self, ok=True):
        self.ok = ok
        self.posts = []
        self.posted = threading.Event()

    def post(self, text):
        self.posts.append(text)
        self.posted.set()
        return self.ok


class Clock:
    def __init__(self, now=1_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


def make_inbox(**kw):
    notifier = FakeNotifier()
    clock = Clock()
    return ApprovalInbox(notifier, PUBLIC, pin=APIN, clock=clock, **kw), notifier, clock


def in_thread(fn):
    box = {}
    thread = threading.Thread(target=lambda: box.update(result=fn()), daemon=True)
    thread.start()
    return thread, box


# --- inbox ---------------------------------------------------------------------------------------


def test_send_pin_entries_need_level3_and_the_one_time_page():
    inbox, notifier, _ = make_inbox()
    assert inbox.register("mail_send", 2, SUMMARY, 120, send_pin=True) is None
    assert inbox.register("mail_send", 3, SUMMARY, 120, via="telegram", send_pin=True) is None
    routed, routed_notifier, _ = make_inbox(route=lambda: "telegram")
    assert routed.register("mail_send", 3, SUMMARY, 120, send_pin=True) is None
    assert notifier.posts == [] and routed_notifier.posts == []
    entry = inbox.register("mail_send", 3, SUMMARY, 120, send_pin=True)
    assert entry is not None and entry.send_pin and entry.secret is None


def test_a_send_needs_the_send_code_only_and_keeps_it_once():
    inbox, _, _ = make_inbox()
    entry = inbox.register("mail_send", 3, SUMMARY, 120, send_pin=True)
    assert inbox.resolve(entry.id, entry.csrf, "allow", "confirm", APIN) == "need_send_pin"
    assert inbox.resolve(entry.id, entry.csrf, "allow", "confirm", APIN, "12ab56") == "need_send_pin"
    assert inbox.resolve(entry.id, entry.csrf, "allow", "confirm", APIN, "12345") == "need_send_pin"
    assert inbox.resolve(entry.id, entry.csrf, "allow", "confirm", APIN, "24681357") == "need_send_pin"
    assert entry.state == "pending" and entry.secret is None
    # no approval PIN (MB554): the mail worker checks the send code itself
    assert inbox.resolve(entry.id, entry.csrf, "allow", "confirm", "", f" {SPIN} ") == "ok"
    assert entry.state == "allowed"
    assert SPIN not in repr(entry)
    assert inbox.take_secret(entry) == SPIN
    assert inbox.take_secret(entry) is None and entry.secret is None  # handed out once


def test_a_denied_send_hands_out_no_pin():
    inbox, _, _ = make_inbox()
    entry = inbox.register("mail_send", 3, SUMMARY, 120, send_pin=True)
    assert inbox.resolve(entry.id, entry.csrf, "deny", send_pin=SPIN) == "ok"
    assert entry.state == "denied" and inbox.take_secret(entry) is None


def test_the_app_cannot_approve_a_send_but_can_deny_it():
    inbox, _, _ = make_inbox()
    entry = inbox.register("mail_send", 3, SUMMARY, 120, send_pin=True)
    assert inbox.decide(entry.id, "allow", person="marco", role="owner", owners=1, confirmed=True) == "bad_request"
    assert entry.state == "pending"
    assert inbox.decide(entry.id, "deny", person="marco", role="owner", owners=1) == "ok"
    assert entry.state == "denied"


def test_ask_send_pin_returns_the_pin_typed_on_the_page():
    inbox, notifier, _ = make_inbox()
    thread, box = in_thread(lambda: inbox.ask_send_pin("mail_send", SUMMARY, 60))
    assert notifier.posted.wait(5)
    [entry] = inbox.pending()
    assert entry.send_pin and entry.level == 3
    assert inbox.resolve(entry.id, entry.csrf, "allow", "confirm", APIN, SPIN) == "ok"
    thread.join(5)
    assert box["result"] == SPIN and entry.secret is None


@pytest.mark.parametrize("ending", ["deny", "expire"])
def test_ask_send_pin_gives_nothing_for_a_denial_or_expiry(ending):
    inbox, notifier, clock = make_inbox()
    thread, box = in_thread(lambda: inbox.ask_send_pin("mail_send", SUMMARY, 60))
    assert notifier.posted.wait(5)
    [entry] = inbox.pending()
    if ending == "deny":
        assert inbox.resolve(entry.id, entry.csrf, "deny") == "ok"
    else:
        clock.now += 3600
    thread.join(5)
    assert not thread.is_alive()
    assert box["result"] is None and entry.secret is None and entry.state in ("denied", "expired")


def test_ask_send_pin_without_a_channel_is_none():
    inbox = ApprovalInbox(None, PUBLIC, pin=APIN, clock=Clock())
    assert inbox.ask_send_pin("mail_send", SUMMARY, 60) is None


def test_the_send_pin_field_is_only_on_send_pages():
    inbox, _, _ = make_inbox()
    send = inbox.register("mail_send", 3, SUMMARY, 120, send_pin=True)
    page = render_page(send, "de")
    assert 'name="send_pin"' in page and "Sende-Code" in page and 'type="password"' in page
    other = inbox.register("mail_send", 3, SUMMARY, 120)
    assert 'name="send_pin"' not in render_page(other, "en")


# --- serve: POST /internal/mail-send ---------------------------------------------------------------


NO_PROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))
FORM = {"Content-Type": "application/x-www-form-urlencoded"}


def http(method, url, data=None, headers=None, timeout=10):
    request = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with NO_PROXY.open(request, timeout=timeout) as response:
            return response.status, response.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode()


def bearer(extra=None):
    return {"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json", **(extra or {})}


class FakeService:
    def __init__(self):
        self.granted = []

    def send_draft(self, ref, approve, origin="console", on_wrong_code=None):
        self.on_wrong_code = on_wrong_code
        granted = approve(SUMMARY)
        self.granted.append(granted)
        return ("sent from work@example.org", False) if granted else ("not sent: the approval was denied", True)


def server_config(tmp_path, **kw):
    return Config(state_dir=tmp_path / "state", status_dir=tmp_path / "sessions", port=0, api_token=TOKEN,
                  public_approval_url=PUBLIC, approval_timeout_s=60, **kw)


@pytest.fixture
def served(tmp_path, monkeypatch):
    from personal_agent import mail

    service = FakeService()
    monkeypatch.setattr(mail.MailService, "from_config", classmethod(lambda cls, config: service))
    notifier = FakeNotifier()
    clock = Clock(time.time())
    inbox = ApprovalInbox(notifier, PUBLIC, pin=APIN, clock=clock)
    agent = Agent(server_config(tmp_path), provider=FakeProvider(), approvals=inbox)
    server = make_server(agent)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    yield SimpleNamespace(agent=agent, inbox=inbox, notifier=notifier, base=base, service=service, clock=clock,
                          port=server.server_address[1])
    server.shutdown()
    server.server_close()


def approve_on_the_page(served, send_pin=SPIN, decision="allow"):
    assert served.notifier.posted.wait(5)
    approval_id = re.search(r"/approve/([A-Za-z0-9_-]{32})", served.notifier.posts[-1]).group(1)
    url = f"{served.base}/approve/{approval_id}"
    code, page = http("GET", url)
    assert code == 200 and 'name="send_pin"' in page and "[approval · mail]" in page
    assert "alice@example.org" in page
    csrf = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    fields = {"csrf": csrf, "decision": decision, "confirm": "confirm", "pin": APIN, "send_pin": send_pin}
    return http("POST", url, urllib.parse.urlencode(fields).encode(), FORM)


def test_serve_sends_after_the_page_with_the_send_pin(served):
    thread, box = in_thread(lambda: http("POST", f"{served.base}/internal/mail-send",
                                         json.dumps({"ref": "abc123"}).encode(), bearer(), timeout=30))
    code, page = approve_on_the_page(served)
    assert code == 200
    thread.join(10)
    code, body = box["result"]
    assert code == 200 and json.loads(body) == {"text": "sent from work@example.org", "error": False}
    assert served.service.granted == [SPIN]
    assert SPIN not in page  # the page never echoes it
    assert served.service.on_wrong_code == served.inbox.lockout.record_wrong  # wrong send codes count in serve


def ask_to_send(served):
    return in_thread(lambda: http("POST", f"{served.base}/internal/mail-send",
                                  json.dumps({"ref": "abc123"}).encode(), bearer(), timeout=30))


@pytest.mark.parametrize("ending", ["allow", "deny", "no channel"])
def test_every_asked_send_leaves_one_audit_line(served, ending):
    if ending == "no channel":
        served.notifier.ok = False
    thread, _ = ask_to_send(served)
    if ending != "no channel":
        assert approve_on_the_page(served, decision=ending)[0] == 200
    thread.join(10)
    [line] = read_audit(served.agent.config.state_dir)
    allow = ending == "allow"
    assert {k: line[k] for k in ("scope", "channel", "tool", "level", "decision")} == {
        "scope": "mail", "channel": "discord", "tool": "mail_send", "level": 3,
        "decision": "allow" if allow else "deny"}
    assert line["reason"] == ("approved on the one-time page" if allow
                              else "denied, expired or no approval page available")
    text = json.dumps(line)
    assert SPIN not in text and "example.org" not in text and "Hallo" not in text


def test_a_send_too_long_for_the_page_is_audited_as_not_asked(served, monkeypatch):
    monkeypatch.setattr(served.service, "send_draft",
                        lambda ref, approve, **kw: ("not sent", not approve("x" * 5000)))
    thread, _ = ask_to_send(served)
    thread.join(10)
    [line] = read_audit(served.agent.config.state_dir)
    assert line["decision"] == "deny" and line["reason"].startswith("not asked:") and served.notifier.posts == []


def test_a_failing_audit_log_does_not_stop_the_send(served, monkeypatch):
    def full(*args, **kw):
        raise OSError("disk full")

    monkeypatch.setattr("personal_agent.server.record_approval", full)
    thread, box = ask_to_send(served)
    assert approve_on_the_page(served)[0] == 200
    thread.join(10)
    assert json.loads(box["result"][1])["error"] is False


def test_the_page_without_a_send_pin_asks_again(served):
    thread, box = in_thread(lambda: http("POST", f"{served.base}/internal/mail-send",
                                         json.dumps({"ref": "abc123"}).encode(), bearer(), timeout=30))
    code, page = approve_on_the_page(served, send_pin="")
    assert code == 200 and "send code" in page and 'name="send_pin"' in page
    [entry] = served.inbox.pending()
    assert served.inbox.resolve(entry.id, entry.csrf, "deny") == "ok"
    thread.join(10)
    code, body = box["result"]
    assert code == 200 and json.loads(body)["error"] is True and served.service.granted == [False]


def test_the_internal_approvals_api_never_shows_the_send_pin(served):
    thread, box = in_thread(lambda: http("POST", f"{served.base}/internal/mail-send",
                                         json.dumps({"ref": "abc123"}).encode(), bearer(), timeout=30))
    assert served.notifier.posted.wait(5)
    [entry] = served.inbox.pending()
    assert served.inbox.resolve(entry.id, entry.csrf, "allow", "confirm", APIN, SPIN) == "ok"
    code, body = http("GET", f"{served.base}/internal/approvals/{entry.id}?wait=0", headers=bearer())
    thread.join(10)
    assert SPIN not in body and SPIN not in box["result"][1]


@pytest.mark.parametrize("payload", [{}, {"ref": "ABC123"}, {"ref": "abc12"}, {"ref": "abc123", "pin": SPIN},
                                     {"ref": 123}, []])
def test_mail_send_validates_the_request(served, payload):
    code, _ = http("POST", f"{served.base}/internal/mail-send", json.dumps(payload).encode(), bearer())
    assert code == 400 and served.notifier.posts == []


def test_mail_send_needs_the_token_and_loopback(served):
    url = f"{served.base}/internal/mail-send"
    data = json.dumps({"ref": "abc123"}).encode()
    assert http("POST", url, data, {"Content-Type": "application/json"})[0] == 401
    assert http("POST", url, data, bearer({"X-Forwarded-For": "203.0.113.7"}))[0] == 404
    assert served.notifier.posts == []


def test_mail_send_without_mail_config_is_503(served, monkeypatch):
    from personal_agent import mail

    monkeypatch.setattr(mail.MailService, "from_config", classmethod(lambda cls, config: None))
    code, body = http("POST", f"{served.base}/internal/mail-send", json.dumps({"ref": "abc123"}).encode(), bearer())
    assert code == 503 and "mail" in body


def test_mail_send_without_remote_approvals_is_503(tmp_path):
    agent = Agent(Config(state_dir=tmp_path / "state", status_dir=tmp_path / "s", port=0, api_token=TOKEN),
                  provider=FakeProvider())
    server = make_server(agent)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    try:
        code, _ = http("POST", f"http://127.0.0.1:{server.server_address[1]}/internal/mail-send",
                       json.dumps({"ref": "abc123"}).encode(), bearer())
        assert code == 503
    finally:
        server.shutdown()
        server.server_close()


def test_only_one_send_waits_at_a_time(served):
    assert served.agent.mail_send_lock.acquire(blocking=False)
    try:
        code, _ = http("POST", f"{served.base}/internal/mail-send", json.dumps({"ref": "abc123"}).encode(), bearer())
        assert code == 429 and served.notifier.posts == []
    finally:
        served.agent.mail_send_lock.release()


# --- `mail send` asks serve ------------------------------------------------------------------------


def test_mail_send_via_serve_without_token_sends_nothing(tmp_path):
    from personal_agent.cli import mail_send_via_serve

    calls = []
    config = Config(state_dir=tmp_path, status_dir=tmp_path, api_token=None)
    text, error = mail_send_via_serve(config, "abc123", write=calls.append, opener=lambda *a, **k: calls.append(a))
    assert error and "PA_API_TOKEN" in text and calls == []


def test_mail_send_via_serve_end_to_end(served):
    from personal_agent.cli import mail_send_via_serve

    config = dataclasses.replace(served.agent.config, port=served.port, bind_host="127.0.0.1")
    lines = []
    thread, box = in_thread(lambda: mail_send_via_serve(config, "abc123", write=lines.append))
    code, _ = approve_on_the_page(served)
    assert code == 200
    thread.join(10)
    assert box["result"] == ("sent from work@example.org", False)
    assert lines and "send code" in lines[0] and SPIN not in " ".join(lines)
    assert "confirmation word" in lines[0] and "PIN" not in lines[0]


@pytest.mark.parametrize("status,needle", [(401, "PA_API_TOKEN"), (429, "another send"), (503, "approval page"),
                                           (500, "HTTP 500")])
def test_mail_send_via_serve_explains_http_errors(tmp_path, status, needle):
    from personal_agent.cli import mail_send_via_serve

    def opener(request, timeout):
        raise urllib.error.HTTPError(request.full_url, status, "x", {}, None)

    config = Config(state_dir=tmp_path, status_dir=tmp_path, api_token=TOKEN)
    text, error = mail_send_via_serve(config, "abc123", write=lambda line: None, opener=opener)
    assert error and needle in text


@pytest.mark.parametrize("failure", [ConnectionRefusedError(), IncompleteRead(b"{"), BadStatusLine("garbage")])
def test_mail_send_via_serve_without_answer_points_to_the_sent_folder(tmp_path, failure):
    from personal_agent.cli import mail_send_via_serve

    def opener(request, timeout):
        assert timeout > 300  # longer than the approval plus one worker call
        raise failure

    config = Config(state_dir=tmp_path, status_dir=tmp_path, api_token=TOKEN)
    text, error = mail_send_via_serve(config, "abc123", write=lambda line: None, opener=opener)
    assert error and "sent mail" in text
