"""Approval channel policy: what each channel allows at level 2 and level 3, pinned as a table.

Every row calls the real enforcement point of one channel with fake inputs and compares the answer with
the table. A changed behaviour (or a channel that is added without a row) turns this test red, so the
rules per channel cannot drift apart unnoticed.

The table records what the code does today. It does not say that every cell is how it should be: the
terminal, the one-time page and Telegram know neither a person nor the four-eyes rule (only the app does),
and the tests below make that visible instead of fixing it. A change to that behaviour belongs to its own
commit and updates the table in the same step.

Level 2 is "write with approval", level 3 is "send, delete, pay". `owners` is the number of owners of the
installation; only the app takes it as an input (see `test_only_the_app_knows_the_person`).
"""
from __future__ import annotations

import ast
import inspect
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable

import pytest

import personal_agent
from personal_agent import approval as approval_mod
from personal_agent import remote
from personal_agent.approval import ApprovalRequest, ConsoleChannel, Level
from personal_agent.devchat import DenyingDeviceChannel
from personal_agent.ntfy_inbox import DenyingChannel
from personal_agent.remote import ApprovalInbox

PUBLIC = "https://agent.tailnet.example"
PIN = "731946"      # the fixed approval PIN of the inbox
CODE = "246813"     # authenticator code (page) and send code (mail)
CHAT = 4242         # the fake Telegram chat of the owner
OWNERS = (0, 1, 2)  # no owner known, one owner, two owners


class _Notifier:
    def post(self, text: str) -> bool:
        return True


class _Sender:
    """Telegram delivery stand-in: returns (chat_id, message_id) like the real sender."""

    def __init__(self) -> None:
        self.sent: list[Any] = []

    def send(self, entry: Any) -> tuple[int, int]:
        self.sent.append(entry)
        return CHAT, 1000 + len(self.sent)


class _Clock:
    now = 1_795_500_000.0

    def __call__(self) -> float:
        return self.now


def page_inbox(**kw: Any) -> ApprovalInbox:
    kw.setdefault("pin", PIN)
    return ApprovalInbox(_Notifier(), PUBLIC, clock=_Clock(), **kw)


def telegram_inbox() -> ApprovalInbox:
    return ApprovalInbox(None, None, pin=PIN, clock=_Clock(), telegram=_Sender())


def _code_check(code: str) -> str:
    return "ok" if code == CODE else "pin_wrong"


# --- probes: one call of the real enforcement point each ----------------------------------------
# A probe takes (monkeypatch, owners) and returns the answer as a string.

Probe = Callable[[pytest.MonkeyPatch, int], str]


def terminal(level: int, lines: list[str], tty: bool = True) -> Probe:
    def probe(mp: pytest.MonkeyPatch, owners: int) -> str:
        mp.setattr(approval_mod, "stdin_is_tty", lambda: tty)
        mp.setattr(approval_mod, "discard_typeahead", lambda: True)
        feed = list(lines)
        channel = ConsoleChannel(threading.Lock(), read_line=lambda timeout: feed.pop(0) if feed else "",
                                 write=lambda text: None)
        request = ApprovalRequest(tool_name="Write", level=Level(level), summary="s", tool_use_id=None)
        return "allowed" if channel.ask(request, time.monotonic() + 5) else "denied"
    return probe


def app(level: int, *, role: str = "owner", person: str = "anna", acting_for: str | None = None,
        confirmed: bool = False, decision: str = "allow", send_pin: bool = False) -> Probe:
    def probe(mp: pytest.MonkeyPatch, owners: int) -> str:
        inbox = page_inbox()
        extra = {"origin": "mail", "send_pin": True} if send_pin else {}
        entry = inbox.register("Write", level, "s", 300, via="discord", **extra)
        assert entry is not None
        return inbox.decide(entry.id, decision, person=person, role=role, owners=owners, confirmed=confirmed,
                            acting_for=acting_for)
    return probe


def page(level: int, *, decision: str = "allow", confirm: str = "", pin: str = "", send_pin: str = "",
         csrf_ok: bool = True, code_check: bool = False, mail_send: bool = False) -> Probe:
    def probe(mp: pytest.MonkeyPatch, owners: int) -> str:
        inbox = page_inbox(code_check=_code_check if code_check else None)
        extra = {"origin": "mail", "send_pin": True} if mail_send else {}
        entry = inbox.register("mail_send" if mail_send else "Write", level, "s", 300, via="discord", **extra)
        assert entry is not None
        return inbox.resolve(entry.id, entry.csrf if csrf_ok else "wrong", decision, confirm, pin, send_pin)
    return probe


def telegram_tap(level: int, *, button: str = "approve", chat: int = CHAT, message_shift: int = 0) -> Probe:
    def probe(mp: pytest.MonkeyPatch, owners: int) -> str:
        inbox = telegram_inbox()
        entry = inbox.register("Write", level, "s", 300, via="telegram")
        assert entry is not None
        token = entry.approve_token if button == "approve" else entry.deny_token
        return inbox.press(token, chat, entry.message_id + message_shift)
    return probe


def telegram_pin(pin: str, *, tap_first: bool = True) -> Probe:
    def probe(mp: pytest.MonkeyPatch, owners: int) -> str:
        inbox = telegram_inbox()
        entry = inbox.register("Write", 3, "s", 300, via="telegram")
        assert entry is not None
        if tap_first:
            assert inbox.press(entry.approve_token, CHAT, entry.message_id) == "need_pin"
        return inbox.submit_pin(entry.id, pin)
    return probe


def denying(channel_class: type, level: int) -> Probe:
    def probe(mp: pytest.MonkeyPatch, owners: int) -> str:
        said: list[str] = []
        channel = channel_class(said.append)
        request = ApprovalRequest(tool_name="Write", level=Level(level), summary="s", tool_use_id=None)
        answer = channel.ask(request, time.monotonic() + 5)
        assert said and all(text for text in said), "the person must be told that nothing was approved"
        return "allowed" if answer else "denied"
    return probe


def register_gate(level: int, *, pin: str | None = PIN, via: str = "discord", send_pin: bool = False,
                  wrong_pins: int = 0) -> Probe:
    def probe(mp: pytest.MonkeyPatch, owners: int) -> str:
        inbox = page_inbox(pin=pin)
        for _ in range(wrong_pins):
            inbox.lockout.record_wrong()
        entry = inbox.register("Write", level, "s", 300, via=via, send_pin=send_pin)
        return "none" if entry is None else "entry"
    return probe


# --- the table ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Row:
    channel: str
    level: int
    attempt: str
    expected: Any   # a string, or {owners: string} where the answer depends on the number of owners
    probe: Probe


def every(value: str) -> dict[int, str]:
    return {owners: value for owners in OWNERS}


def four_eyes_from_two(value: str = "ok") -> dict[int, str]:
    """Allowed with no or one owner, refused for the initiator themself once two owners exist."""
    return {0: value, 1: value, 2: "four_eyes"}


ROWS: list[Row] = [
    # Terminal (ConsoleChannel): y/N, level 3 needs the word "confirm" on top. No factor, no person.
    Row("terminal", 2, "yes", "allowed", terminal(2, ["y"])),
    Row("terminal", 2, "no", "denied", terminal(2, ["n"])),
    Row("terminal", 2, "empty_answer", "denied", terminal(2, [""])),
    Row("terminal", 2, "no_tty", "denied", terminal(2, ["y"], tty=False)),
    Row("terminal", 3, "yes_only", "denied", terminal(3, ["y", ""])),
    Row("terminal", 3, "yes_wrong_word", "denied", terminal(3, ["y", "yes"])),
    Row("terminal", 3, "yes_confirm", "allowed", terminal(3, ["y", "confirm"])),
    Row("terminal", 3, "no", "denied", terminal(3, ["n"])),
    Row("terminal", 3, "no_tty", "denied", terminal(3, ["y", "confirm"], tty=False)),

    # App (ApprovalInbox.decide): role, person and number of owners count; level 3 needs the owner role,
    # a fresh second factor (confirmed) and, from two owners on, a person other than the initiator.
    Row("app", 2, "owner", every("ok"), app(2)),
    Row("app", 2, "owner_own_request", every("ok"), app(2, acting_for="anna")),
    Row("app", 2, "office", every("ok"), app(2, role="office")),
    Row("app", 2, "employee_own_request", every("ok"), app(2, role="employee", acting_for="anna")),
    Row("app", 2, "employee_other_request", every("forbidden"), app(2, role="employee", acting_for="ben")),
    Row("app", 2, "employee_unknown_initiator", every("forbidden"), app(2, role="employee")),
    Row("app", 2, "employee_deny_other", every("forbidden"), app(2, role="employee", acting_for="ben",
                                                                   decision="deny")),
    Row("app", 2, "device", every("forbidden"), app(2, role="device")),
    Row("app", 2, "device_deny", every("forbidden"), app(2, role="device", decision="deny")),
    Row("app", 2, "unknown_decision", every("bad_request"), app(2, decision="maybe")),
    Row("app", 3, "owner_without_factor", every("need_confirm"), app(3)),
    Row("app", 3, "owner_with_factor_other_initiator", every("ok"), app(3, confirmed=True, acting_for="ben")),
    Row("app", 3, "owner_with_factor_own_request", four_eyes_from_two(),
        app(3, confirmed=True, acting_for="anna")),
    Row("app", 3, "owner_with_factor_unknown_initiator", four_eyes_from_two(), app(3, confirmed=True)),
    Row("app", 3, "owner_deny", every("ok"), app(3, decision="deny", acting_for="anna")),
    Row("app", 3, "office_with_factor", every("forbidden"), app(3, role="office", confirmed=True,
                                                               acting_for="ben")),
    Row("app", 3, "employee_with_factor", every("forbidden"), app(3, role="employee", confirmed=True,
                                                                 acting_for="anna")),
    Row("app", 3, "device_with_factor", every("forbidden"), app(3, role="device", confirmed=True,
                                                               acting_for="ben")),

    # One-time page with the fixed PIN (ApprovalInbox.resolve): CSRF and a click at level 2; level 3 needs the
    # word "confirm" and the PIN. No person, no owners, no four-eyes rule.
    Row("page_pin", 2, "click", "ok", page(2)),
    Row("page_pin", 2, "deny", "ok", page(2, decision="deny")),
    Row("page_pin", 2, "bad_csrf", "bad_csrf", page(2, csrf_ok=False)),
    Row("page_pin", 2, "unknown_decision", "bad_request", page(2, decision="maybe")),
    Row("page_pin", 3, "click_without_word", "need_confirm", page(3)),
    Row("page_pin", 3, "word_without_pin", "bad_pin", page(3, confirm="confirm")),
    Row("page_pin", 3, "word_wrong_pin", "bad_pin", page(3, confirm="confirm", pin="000000")),
    Row("page_pin", 3, "word_and_pin", "ok", page(3, confirm="confirm", pin=PIN)),
    Row("page_pin", 3, "deny_without_word", "ok", page(3, decision="deny")),
    Row("page_pin", 3, "bad_csrf", "bad_csrf", page(3, csrf_ok=False, confirm="confirm", pin=PIN)),

    # One-time page with the authenticator code (MB554): the code replaces the PIN, never both.
    Row("page_code", 2, "click", "ok", page(2, code_check=True)),
    Row("page_code", 3, "click_without_word", "need_confirm", page(3, code_check=True)),
    Row("page_code", 3, "word_without_code", "need_code", page(3, code_check=True, confirm="confirm")),
    Row("page_code", 3, "word_and_pin_instead", "need_code", page(3, code_check=True, confirm="confirm",
                                                                  pin=PIN)),
    Row("page_code", 3, "word_short_code", "need_code", page(3, code_check=True, confirm="confirm",
                                                              send_pin="12345")),
    Row("page_code", 3, "word_wrong_code", "bad_code", page(3, code_check=True, confirm="confirm",
                                                             send_pin="000000")),
    Row("page_code", 3, "word_and_code", "ok", page(3, code_check=True, confirm="confirm", send_pin=CODE)),

    # Telegram (frozen): level 2 is one tap, level 3 is a tap that opens the PIN window and then the PIN
    # in the chat. No word "confirm", no person, no four-eyes rule.
    Row("telegram", 2, "tap_approve", "allowed", telegram_tap(2)),
    Row("telegram", 2, "tap_deny", "denied", telegram_tap(2, button="deny")),
    Row("telegram", 2, "wrong_chat", "invalid", telegram_tap(2, chat=CHAT + 1)),
    Row("telegram", 2, "wrong_message", "invalid", telegram_tap(2, message_shift=1)),
    Row("telegram", 3, "tap_approve", "need_pin", telegram_tap(3)),
    Row("telegram", 3, "tap_deny", "denied", telegram_tap(3, button="deny")),
    Row("telegram", 3, "wrong_chat", "invalid", telegram_tap(3, chat=CHAT + 1)),
    Row("telegram", 3, "pin_right", "ok", telegram_pin(PIN)),
    Row("telegram", 3, "pin_wrong", "bad_pin", telegram_pin("000000")),
    Row("telegram", 3, "pin_without_tap", "invalid", telegram_pin(PIN, tap_first=False)),

    # ntfy reply inbox and device chat: they only say that approving is not possible there.
    Row("ntfy_inbox", 2, "any", "denied", denying(DenyingChannel, 2)),
    Row("ntfy_inbox", 3, "any", "denied", denying(DenyingChannel, 3)),
    Row("device_chat", 2, "any", "denied", denying(DenyingDeviceChannel, 2)),
    Row("device_chat", 3, "any", "denied", denying(DenyingDeviceChannel, 3)),

    # Sending mail: only the one-time page asks, with the word "confirm" and the 6-digit send code; the app
    # shows the link but never decides (bad_request), Telegram never carries a send code.
    Row("mail_send", 3, "click_without_word", "need_confirm", page(3, mail_send=True)),
    Row("mail_send", 3, "word_without_code", "need_send_pin", page(3, mail_send=True, confirm="confirm")),
    Row("mail_send", 3, "word_short_code", "need_send_pin", page(3, mail_send=True, confirm="confirm",
                                                                 send_pin="12345")),
    Row("mail_send", 3, "word_and_code", "ok", page(3, mail_send=True, confirm="confirm", send_pin=CODE)),
    Row("mail_send", 3, "deny", "ok", page(3, mail_send=True, decision="deny")),
    Row("mail_send", 3, "app_allow", every("bad_request"), app(3, send_pin=True, confirmed=True,
                                                               acting_for="ben")),
    Row("mail_send", 3, "app_deny", every("ok"), app(3, send_pin=True, decision="deny")),

    # The gate in front of every channel: no request is created without a way to approve it.
    Row("register", 1, "level_1_needs_no_approval", "none", register_gate(1)),
    Row("register", 2, "level_2", "entry", register_gate(2)),
    Row("register", 2, "level_2_without_pin", "entry", register_gate(2, pin=None)),
    Row("register", 3, "level_3_with_pin", "entry", register_gate(3)),
    Row("register", 3, "level_3_without_pin", "none", register_gate(3, pin=None)),
    Row("register", 3, "level_3_send_code_without_pin", "entry", register_gate(3, pin=None, send_pin=True)),
    Row("register", 3, "level_3_send_code_via_telegram", "none", register_gate(3, via="telegram",
                                                                               send_pin=True)),
    Row("register", 3, "level_3_after_wrong_pins", "none",
        register_gate(3, wrong_pins=remote.MAX_WRONG_PINS_PER_DAY)),
    Row("register", 2, "level_2_after_wrong_pins", "entry",
        register_gate(2, wrong_pins=remote.MAX_WRONG_PINS_PER_DAY)),
    Row("register", 4, "level_4", "none", register_gate(4)),
]

# Only the app has a person and an owner count as input; the other channels are probed once.
OWNERS_FOR = {"app": OWNERS}


def check(row: Row, monkeypatch: pytest.MonkeyPatch) -> None:
    for owners in OWNERS_FOR.get(row.channel, (1,)):
        want = row.expected[owners] if isinstance(row.expected, dict) else row.expected
        got = row.probe(monkeypatch, owners)
        assert got == want, (f"{row.channel} level {row.level} {row.attempt} (owners={owners}): "
                             f"the code answers {got!r}, the table says {want!r}")


@pytest.mark.parametrize("row", ROWS, ids=lambda row: f"{row.channel}-L{row.level}-{row.attempt}")
def test_channel_policy(row: Row, monkeypatch: pytest.MonkeyPatch) -> None:
    check(row, monkeypatch)


# --- the table is kept honest ------------------------------------------------------------------


def test_the_check_notices_a_wrong_cell(monkeypatch: pytest.MonkeyPatch) -> None:
    """A table cell that is set wrong must turn the test red; otherwise the table pins nothing."""
    terminal_row = next(r for r in ROWS if (r.channel, r.level, r.attempt) == ("terminal", 3, "yes_only"))
    with pytest.raises(AssertionError, match="terminal level 3 yes_only"):
        check(replace(terminal_row, expected="allowed"), monkeypatch)
    app_row = next(r for r in ROWS if r.attempt == "owner_with_factor_own_request")
    with pytest.raises(AssertionError, match="owners=2"):
        check(replace(app_row, expected=every("ok")), monkeypatch)


def test_every_channel_covers_level_2_and_level_3() -> None:
    for channel in ("terminal", "app", "page_pin", "page_code", "telegram", "ntfy_inbox", "device_chat"):
        levels = {row.level for row in ROWS if row.channel == channel}
        assert {2, 3} <= levels, f"{channel}: the table has rows for levels {sorted(levels)}, needs 2 and 3"
    assert {row.level for row in ROWS if row.channel == "mail_send"} == {3}


# Every class with ask(self, request, deadline) is an approval channel. A new one needs a row above and a
# line here, so that its rules are decided on purpose and not by accident.
CHANNEL_CLASSES = {
    "ApprovalChannel": (),                                    # the protocol itself
    "ConsoleChannel": ("terminal",),
    "RemoteChannel": ("page_pin", "page_code", "mail_send", "register"),   # waits on the ApprovalInbox
    "TelegramChannel": ("telegram",),
    "DenyingChannel": ("ntfy_inbox",),
    "DenyingDeviceChannel": ("device_chat",),
}


def _classes_with_ask() -> set[str]:
    root = Path(personal_agent.__file__).parent
    found: set[str] = set()
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef):
                continue
            for item in node.body:
                if isinstance(item, ast.FunctionDef) and item.name == "ask" \
                        and [a.arg for a in item.args.args] == ["self", "request", "deadline"]:
                    found.add(node.name)
    return found


def test_every_approval_channel_class_has_table_rows() -> None:
    assert _classes_with_ask() == set(CHANNEL_CLASSES), (
        "a class with ask(self, request, deadline) was added or removed: add or drop its rows in ROWS and "
        "its line in CHANNEL_CLASSES")
    known = {row.channel for row in ROWS}
    for cls, channels in CHANNEL_CLASSES.items():
        for channel in channels:
            assert channel in known, f"{cls}: no rows for channel {channel!r}"


def test_only_the_app_knows_the_person() -> None:
    """The terminal, the one-time page, Telegram and the mail send know no person and no owner count.

    That is why only the app rows cross `owners`, and why four-eyes cannot happen there (MB352). When one
    of these gets a person input, this test turns red: extend the table with the owners cases first.
    """
    person_inputs = {"person", "role", "owners", "acting_for", "initiator"}
    for func in (ConsoleChannel.ask, DenyingChannel.ask, DenyingDeviceChannel.ask, ApprovalInbox.resolve,
                 ApprovalInbox.press, ApprovalInbox.submit_pin, ApprovalInbox.ask_send_pin,
                 ApprovalInbox.register):
        params = set(inspect.signature(func).parameters)
        assert not params & person_inputs, f"{func.__qualname__} now takes {sorted(params & person_inputs)}"
    assert {"person", "role", "owners", "acting_for"} <= set(inspect.signature(ApprovalInbox.decide).parameters)


def test_the_send_code_is_handed_out_once_and_only_after_an_approval() -> None:
    inbox = page_inbox()
    entry = inbox.register("mail_send", 3, "s", 300, via="discord", origin="mail", send_pin=True)
    assert entry is not None
    assert inbox.take_secret(entry) is None                     # still pending: nothing to hand out
    assert inbox.resolve(entry.id, entry.csrf, "allow", "confirm", "", CODE) == "ok"
    assert inbox.take_secret(entry) == CODE
    assert inbox.take_secret(entry) is None                     # wiped after the first read
    denied = inbox.register("mail_send", 3, "s", 300, via="discord", origin="mail", send_pin=True)
    assert denied is not None and inbox.resolve(denied.id, denied.csrf, "deny") == "ok"
    assert inbox.take_secret(denied) is None
