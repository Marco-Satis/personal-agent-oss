"""Level-3 approvals with the authenticator code (MB554): checked by the mail worker, never by serve."""
from __future__ import annotations

import time

import pytest

from personal_agent.config import Config
from personal_agent.mail_worker import CODE_PERIOD_S, MAX_CODE_FAILS, SendCode, handle, make_code_record, totp
from personal_agent.mailconfig import SYSTEM_CONFIG
from personal_agent.remote import ApprovalInbox, render_page
from personal_agent.server import _code_check

from test_mail_send_serve import APIN, PUBLIC, SUMMARY, Clock, FakeNotifier

CODE = "246813"
SECRET = b"12345678901234567890"


def inbox_with(check, pin=APIN):
    return ApprovalInbox(FakeNotifier(), PUBLIC, pin=pin, clock=Clock(), code_check=check)


def test_level3_asks_for_the_code_instead_of_the_pin():
    seen = []
    inbox = inbox_with(lambda code: seen.append(code) or "ok")
    entry = inbox.register("mcp__mail__delete", 3, SUMMARY, 120)
    page = render_page(entry, "de")
    assert 'name="send_pin"' in page and "Authenticator" in page and 'name="pin"' not in page
    assert inbox.resolve(entry.id, entry.csrf, "allow", "confirm", APIN) == "need_code"
    assert inbox.resolve(entry.id, entry.csrf, "allow", "confirm", APIN, "12345") == "need_code"
    assert seen == [] and entry.state == "pending"
    assert inbox.resolve(entry.id, entry.csrf, "allow", "confirm", "", f" {CODE} ") == "ok"
    assert seen == [CODE] and entry.state == "allowed" and inbox.take_secret(entry) is None


def test_level3_without_a_code_check_still_asks_for_the_pin():
    inbox = inbox_with(None)
    entry = inbox.register("mcp__mail__delete", 3, SUMMARY, 120)
    assert 'name="pin"' in render_page(entry, "en") and not entry.code
    assert inbox.resolve(entry.id, entry.csrf, "allow", "confirm", "", CODE) == "bad_pin"
    assert inbox.resolve(entry.id, entry.csrf, "allow", "confirm", APIN) == "ok"


def test_level2_asks_for_neither():
    inbox = inbox_with(lambda code: pytest.fail("level 2 never checks a code"))
    entry = inbox.register("Write", 2, SUMMARY, 120)
    page = render_page(entry, "en")
    assert 'name="pin"' not in page and 'name="send_pin"' not in page
    assert inbox.resolve(entry.id, entry.csrf, "allow") == "ok"


def test_three_wrong_codes_deny_the_request():
    inbox = inbox_with(lambda code: "pin_wrong")
    entry = inbox.register("mcp__mail__delete", 3, SUMMARY, 120)
    answers = [inbox.resolve(entry.id, entry.csrf, "allow", "confirm", "", CODE) for _ in range(3)]
    assert answers == ["bad_code", "bad_code", "locked"] and entry.state == "denied"


@pytest.mark.parametrize("result,outcome,state", [
    ("pin_locked", "code_locked", "denied"),
    ("pin_required", "need_code", "pending"),
    ("pin_used", "used_code", "pending"),
    ("unavailable", "code_unavailable", "pending"),
    ("bad_request", "code_unavailable", "pending"),   # a worker older than the verify command
    ("send_disabled", "code_unavailable", "pending"),  # no code set up: never the PIN instead
])
def test_anything_but_ok_allows_nothing(result, outcome, state):
    inbox = inbox_with(lambda code: result)
    entry = inbox.register("mcp__mail__delete", 3, SUMMARY, 120)
    assert inbox.resolve(entry.id, entry.csrf, "allow", "confirm", APIN, CODE) == outcome
    assert entry.state == state and not entry.checking


def test_a_crashing_check_allows_nothing():
    def boom(code):
        raise OSError("socket gone")

    inbox = inbox_with(boom)
    entry = inbox.register("mcp__mail__delete", 3, SUMMARY, 120)
    assert inbox.resolve(entry.id, entry.csrf, "allow", "confirm", APIN, CODE) == "code_unavailable"
    assert entry.state == "pending" and not entry.checking


def test_a_second_tap_during_the_check_burns_no_second_try():
    calls, answers = [], []

    def check(code):
        calls.append(code)
        answers.append(inbox.resolve(entry.id, entry.csrf, "allow", "confirm", "", CODE))
        return "ok"

    inbox = inbox_with(check)
    entry = inbox.register("mcp__mail__delete", 3, SUMMARY, 120)
    assert inbox.resolve(entry.id, entry.csrf, "allow", "confirm", "", CODE) == "ok"
    assert answers == ["checking"] and calls == [CODE]


def test_a_used_code_burns_no_try_and_counts_nowhere():
    inbox = inbox_with(lambda code: "pin_used")
    entry = inbox.register("mcp__mail__delete", 3, SUMMARY, 120)
    for _ in range(10):
        assert inbox.resolve(entry.id, entry.csrf, "allow", "confirm", "", CODE) == "used_code"
    assert entry.state == "pending" and entry.pin_attempts == 0 and not inbox.lockout.disabled()


def test_a_link_alone_never_reaches_the_workers_limit():
    tried = []
    inbox = inbox_with(lambda code: tried.append(code) or "pin_wrong")
    for _ in range(5):
        entry = inbox.register("mcp__mail__delete", 3, SUMMARY, 120)
        if entry is None:
            break
        for _ in range(3):
            inbox.resolve(entry.id, entry.csrf, "allow", "confirm", "", CODE)
    assert len(tried) < MAX_CODE_FAILS  # serve's own lockout stops first


def test_deny_never_needs_a_code():
    inbox = inbox_with(lambda code: pytest.fail("deny checks nothing"))
    entry = inbox.register("mcp__mail__delete", 3, SUMMARY, 120)
    assert inbox.resolve(entry.id, entry.csrf, "deny") == "ok" and entry.state == "denied"


# --- the worker's verify command ------------------------------------------------------------------


def worker_codes(tmp_path, now):
    state = tmp_path / "state"
    state.mkdir()
    state.chmod(0o700)
    record = tmp_path / "send-code"
    record.write_text(make_code_record(SECRET) + "\n")
    record.chmod(0o600)
    return SendCode(record, state, clock=lambda: now)


def verify(codes, pin):
    config = None  # verify reads no config and opens no connection
    request = {"protocol": 1, "command": "verify", "deadline_s": 10, "pin": pin}
    response = handle(request, config, time.monotonic(), send_pin=codes)
    return "ok" if response["ok"] else response["errors"][0]["code"]


def test_verify_checks_counts_and_locks(tmp_path):
    now = 1_700_000_000.0
    codes = worker_codes(tmp_path, now)
    right = totp(SECRET, int(now) // CODE_PERIOD_S)
    wrong = "000000" if right != "000000" else "111111"
    assert verify(codes, "") == "pin_required"
    assert verify(codes, right) == "ok"
    assert verify(codes, right) == "pin_used"  # each time step counts once, and a repeat is no guess
    for _ in range(MAX_CODE_FAILS - 1):
        assert verify(codes, wrong) == "pin_wrong"
    assert verify(codes, wrong) == "pin_locked"


def test_verify_without_a_code_store_is_disabled():
    assert verify(None, CODE) == "send_disabled"


# --- config and serve -----------------------------------------------------------------------------


@pytest.fixture
def env(monkeypatch):
    for name in ("PA_MODULES", "PA_MAIL_CONFIG", "PA_MAIL_WORKER_SERVICE", "PA_APPROVAL_CODE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PA_MODULES", "mail")
    return monkeypatch


def test_the_code_replaces_the_pin_only_with_the_worker_service(env):
    assert Config.from_env().approval_code is False
    assert _code_check(Config.from_env()) is None
    env.setenv("PA_MAIL_WORKER_SERVICE", "on")
    config = Config.from_env()
    assert config.approval_code is True and config.mail_config == SYSTEM_CONFIG
    assert _code_check(config) is not None
    env.setenv("PA_APPROVAL_CODE", "off")
    assert Config.from_env().approval_code is False


@pytest.mark.parametrize("response,expected", [
    ({"ok": True, "errors": []}, "ok"),
    ({"ok": False, "errors": [{"code": "pin_wrong"}]}, "pin_wrong"),
    ({"ok": False, "errors": [{"code": "Not A Code!"}]}, "protocol"),
    ({"ok": False, "errors": []}, "protocol"),
])
def test_serve_maps_the_worker_answer(env, monkeypatch, response, expected):
    env.setenv("PA_MAIL_WORKER_SERVICE", "on")
    calls = []

    class Client:
        def call(self, command, payload, timeout_s=None):
            calls.append((command, payload))
            return response

    monkeypatch.setattr("personal_agent.mail.worker_client", lambda config: Client())
    assert _code_check(Config.from_env())(CODE) == expected
    assert calls == [("verify", {"pin": CODE})]


def test_serve_maps_an_unreachable_worker(env, monkeypatch):
    from personal_agent.mail import WorkerError

    env.setenv("PA_MAIL_WORKER_SERVICE", "on")

    class Client:
        def call(self, command, payload, timeout_s=None):
            raise WorkerError("unavailable")

    monkeypatch.setattr("personal_agent.mail.worker_client", lambda config: Client())
    assert _code_check(Config.from_env())(CODE) == "unavailable"
