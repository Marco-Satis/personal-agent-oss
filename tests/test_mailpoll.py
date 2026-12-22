"""Mail-Hub stage 3: the mail check on a timer in serve, the push about new important mail and paused accounts."""

import json
import os
import threading
import time

import pytest

from personal_agent.config import Config, ConfigError
from personal_agent.mail import MailCache, MailService
from personal_agent.mailpoll import POLL_STATE, MailPoller, _poll_loop, start_mail_poll_thread
from personal_agent.notify import resolve_route

NOW = time.mktime((2026, 12, 4, 9, 0, 0, 0, 0, -1))
OWNER = "owner@example.net"


def rec(uid, subject, seen=False, lst=False, sender="bill@shop.example"):
    return {"uid": uid, "date": NOW - 60, "flags": {"seen": seen, "answered": False}, "size": 100,
            "from_name": "Shop", "from_addr": sender, "subject": subject, "list": lst, "auto": False}


def scan(records, uidnext, uidvalidity=7, error=None):
    folder = {"uidvalidity": uidvalidity, "uidnext": uidnext, "messages": len(records), "unseen": len(records),
              "records": records}
    return {"ok": True, "errors": [], "accounts": [{"name": "work", "error": error, "folders": {"INBOX": folder}}]}


class Worker:
    def __init__(self, answer, address=OWNER):
        self.answer, self.address = answer, address
        self.calls = []

    def call(self, command, payload, timeout_s=None):
        self.calls.append(command)
        if command == "describe":
            return {"accounts": [{"name": "work", "address": self.address}]}
        if command == "scan":
            return self.answer
        raise AssertionError(command)


class Target:
    name = "ntfy"

    @staticmethod
    def inert(text, limit=160):
        return str(text)[:limit]


class Notifier:
    def __init__(self, ok=True):
        self.ok, self.sent, self.strict_seen = ok, [], []

    def send_now(self, kind, build, *, key=None, exclude=(), need_all=True, strict=False):
        self.sent.append((kind, build(Target())))
        self.strict_seen.append(strict)
        return self.ok


@pytest.fixture
def config(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PA_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("PA_VAULT_DIR", str(tmp_path / "vault"))
    conn = tmp_path / "secret" / "mail.json"
    conn.parent.mkdir()
    conn.write_text("{}")
    os.chmod(conn, 0o600)
    monkeypatch.setenv("PA_MAIL_CONFIG", str(conn))
    monkeypatch.setenv("PA_MAIL_POLL_MIN", "5")
    for name in ("PA_LANGUAGE", "PA_MODULES", "PA_MAIL_PUSH"):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "state").mkdir()
    (tmp_path / "vault").mkdir()
    return Config.from_env()


class Clock:
    def __init__(self):
        self.now = NOW

    def __call__(self):
        return self.now


def poller(config, worker, notifier, clock):
    svc = MailService(config, worker, MailCache(config.state_dir, clock=clock), clock=clock, since=lambda: NOW)
    return MailPoller(config, svc, notifier, clock=clock)


def step(clock, p):
    clock.now += 300
    p.tick()


def test_switches_are_off_by_default_and_checked(tmp_path, monkeypatch, config):
    assert config.mail_poll_min == 5 and config.mail_push == "count"
    monkeypatch.delenv("PA_MAIL_POLL_MIN")
    assert Config.from_env().mail_poll_min == 0
    assert start_mail_poll_thread(Config.from_env(), threading.Event(), Notifier()) is None
    for name, value in (("PA_MAIL_POLL_MIN", "3"), ("PA_MAIL_POLL_MIN", "61"), ("PA_MAIL_PUSH", "all")):
        monkeypatch.setenv(name, value)
        with pytest.raises(ConfigError):
            Config.from_env()
        monkeypatch.delenv(name)
    assert resolve_route(config, "mail", False) == ()  # no ntfy server: no push at all
    monkeypatch.setenv("PA_NTFY_URL", "https://ntfy.example.org/topic")
    assert resolve_route(Config.from_env(), "mail", False) == ("ntfy",)


def test_first_check_only_notes_where_inbox_stands(config):
    clock, worker, notifier = Clock(), Worker(scan([rec(5, "Ihre Rechnung Oktober")], uidnext=6)), Notifier()
    p = poller(config, worker, notifier, clock)
    step(clock, p)
    assert notifier.sent == [] and worker.calls == ["describe", "scan"]
    state = json.loads((config.state_dir / POLL_STATE).read_text())
    assert state["inbox"] == {"work": {"uidvalidity": 7, "uidnext": 6}}
    assert oct(os.stat(config.state_dir / POLL_STATE).st_mode)[-3:] == "600"


def test_new_important_unread_mail_is_pushed_once_with_the_address(config):
    clock, worker, notifier = Clock(), Worker(scan([rec(5, "Hallo")], uidnext=6)), Notifier()
    p = poller(config, worker, notifier, clock)
    step(clock, p)
    worker.answer = scan([rec(5, "Hallo"), rec(6, "Ihre Rechnung Oktober"), rec(7, "Newsletter", lst=True),
                          rec(8, "Mahnung 4711", seen=True), rec(9, "Ihr Sicherheitscode 123456")], uidnext=10)
    step(clock, p)
    assert len(notifier.sent) == 1
    kind, text = notifier.sent[0]
    assert kind == "mail" and text.splitlines()[0] == "New important mail"
    assert f"2 in {OWNER}" in text and "invoice/payment 1" in text
    assert "Rechnung" not in text and "shop.example" not in text  # count mode: no sender, no subject
    step(clock, p)
    assert len(notifier.sent) == 1  # nothing new: no second push
    assert worker.calls.count("describe") == 1  # the addresses are asked for once per config file


def test_an_automatic_acknowledgement_is_no_push_but_a_real_answer_is(config):
    clock, worker, notifier = Clock(), Worker(scan([rec(5, "Hallo")], uidnext=6)), Notifier()
    p = poller(config, worker, notifier, clock)
    step(clock, p)
    worker.answer = scan([rec(5, "Hallo"), rec(6, "Ihre Anfrage ist eingegangen"),
                          rec(7, "Eingangsbestätigung Ihrer Anfrage"),
                          rec(8, "Wir haben Ihre Anfrage erhalten (Ticket 48213)")], uidnext=9)
    step(clock, p)
    assert notifier.sent == []  # three acknowledgements: no push at all
    worker.answer = scan([rec(5, "Hallo"), rec(9, "Ihre Anfrage ist eingegangen"),
                          rec(10, "Ihre Anfrage wurde abgelehnt"), rec(11, "Eingangsbestätigung – Frist beachten")],
                         uidnext=12)
    step(clock, p)
    assert len(notifier.sent) == 1
    text = notifier.sent[0][1]
    assert f"2 in {OWNER}" in text and "request 1" in text and "deadline/legal 1" in text
    assert "acknowledgement" not in text  # the acknowledgement was not counted into the push


def test_detail_mode_names_sender_and_subject_with_codes_masked(config, monkeypatch):
    monkeypatch.setenv("PA_MAIL_PUSH", "detail")
    monkeypatch.setenv("PA_LANGUAGE", "de")
    config = Config.from_env()
    clock, worker, notifier = Clock(), Worker(scan([], uidnext=6)), Notifier()
    p = poller(config, worker, notifier, clock)
    step(clock, p)
    worker.answer = scan([rec(6, "Ihr Sicherheitscode 123456"), rec(7, "Rechnung 12")], uidnext=8)
    step(clock, p)
    text = notifier.sent[0][1]
    assert text.startswith("Neue wichtige Mail") and f"2 in {OWNER}" in text
    assert "– bill@shop[.]example: Rechnung 12" in text and "123456" not in text and "[code]" in text
    assert "shop.example" not in text  # no tappable domain from a stranger (review N3)


def test_a_push_that_reached_no_channel_is_tried_again(config):
    clock, worker, notifier = Clock(), Worker(scan([], uidnext=6)), Notifier(ok=False)
    p = poller(config, worker, notifier, clock)
    step(clock, p)
    worker.answer = scan([rec(6, "Rechnung 12")], uidnext=7)
    step(clock, p)
    step(clock, p)
    assert len(notifier.sent) == 2
    notifier.ok = True
    step(clock, p)
    step(clock, p)
    assert len(notifier.sent) == 3


def test_a_state_that_cannot_be_saved_does_not_repeat_the_push(config, monkeypatch):
    import personal_agent.mailpoll as mailpoll_module

    clock, worker, notifier = Clock(), Worker(scan([], uidnext=6)), Notifier()
    p = poller(config, worker, notifier, clock)
    step(clock, p)
    real = mailpoll_module.write_private_json
    monkeypatch.setattr(mailpoll_module, "write_private_json", lambda *args, **kwargs: False)  # the disk is full
    worker.answer = scan([rec(6, "Rechnung 12")], uidnext=7)
    for _ in range(4):
        step(clock, p)
    assert len(notifier.sent) == 1
    assert json.loads((config.state_dir / POLL_STATE).read_text())["inbox"]["work"]["uidnext"] == 6
    monkeypatch.setattr(mailpoll_module, "write_private_json", real)  # room again: the next quiet check saves it
    step(clock, p)
    assert len(notifier.sent) == 1
    assert json.loads((config.state_dir / POLL_STATE).read_text())["inbox"]["work"]["uidnext"] == 7


def test_a_mail_that_arrives_during_the_check_is_pushed_once(config):
    clock, worker, notifier = Clock(), Worker(scan([], uidnext=6)), Notifier()
    p = poller(config, worker, notifier, clock)
    step(clock, p)
    worker.answer = scan([rec(6, "Rechnung 12"), rec(7, "Mahnung 13")], uidnext=7)  # 7 came after the status
    step(clock, p)
    worker.answer = scan([rec(6, "Rechnung 12"), rec(7, "Mahnung 13")], uidnext=8)
    step(clock, p)
    assert len(notifier.sent) == 1 and f"2 in {OWNER}" in notifier.sent[0][1]


def test_mail_pushes_ask_for_the_strict_verdict(config):
    """Review C2-01 (17.12.2026): the mark moves on True, so the poller must ask send_now for the strict
    verdict that reads False when the route names a channel that is not ready or the rate limit dropped it."""
    clock, worker, notifier = Clock(), Worker(scan([], uidnext=6)), Notifier()
    p = poller(config, worker, notifier, clock)
    step(clock, p)
    worker.answer = scan([rec(6, "Rechnung 12")], uidnext=7)
    step(clock, p)
    assert notifier.sent and notifier.strict_seen == [True] * len(notifier.sent)


def test_push_off_still_moves_the_mark_and_new_folder_ids_push_nothing(config, monkeypatch):
    monkeypatch.setenv("PA_MAIL_PUSH", "off")
    clock, worker, notifier = Clock(), Worker(scan([], uidnext=6)), Notifier()
    p = poller(Config.from_env(), worker, notifier, clock)
    step(clock, p)
    worker.answer = scan([rec(6, "Rechnung 12")], uidnext=7)
    step(clock, p)
    assert notifier.sent == []
    on = poller(config, worker, notifier, clock)
    worker.answer = scan([rec(1, "Rechnung 1")], uidnext=2, uidvalidity=8)  # the folder was rebuilt
    step(clock, on)
    assert notifier.sent == []
    assert json.loads((config.state_dir / POLL_STATE).read_text())["inbox"]["work"] == {"uidvalidity": 8,
                                                                                       "uidnext": 2}


def test_a_paused_account_is_pushed_once_and_again_after_renewal(config):
    clock, worker, notifier = Clock(), Worker(scan([], uidnext=6, error="auth")), Notifier()
    p = poller(config, worker, notifier, clock)
    step(clock, p)
    assert [k for k, _ in notifier.sent] == ["mail"]
    assert notifier.sent[0][1].startswith("Mail access expired") and OWNER in notifier.sent[0][1]
    assert "pa_mail.json" in notifier.sent[0][1]
    step(clock, p)
    assert len(notifier.sent) == 1 and worker.calls.count("scan") == 1  # paused: no login, no second push
    config.mail_config.write_text('{"renewed": 1}')  # the person renews the password
    worker.answer = scan([], uidnext=6)
    step(clock, p)
    assert len(notifier.sent) == 1 and worker.calls.count("scan") == 2
    assert json.loads((config.state_dir / POLL_STATE).read_text())["paused"] == {}
    worker.answer = scan([], uidnext=6, error="auth")
    step(clock, p)
    assert len(notifier.sent) == 2  # a new pause pushes again


def test_an_account_without_address_keeps_its_name_and_a_broken_state_starts_over(config):
    (config.state_dir / POLL_STATE).write_text("{broken")
    clock, worker, notifier = Clock(), Worker(scan([], uidnext=6), address=None), Notifier()
    p = poller(config, worker, notifier, clock)
    step(clock, p)
    worker.answer = scan([rec(6, "Rechnung 12")], uidnext=7)
    step(clock, p)
    assert "1 in work" in notifier.sent[0][1]


def test_the_loop_survives_a_failed_check_and_stops():
    stop, calls = threading.Event(), []

    class Broken:
        def tick(self):
            calls.append(1)
            if len(calls) == 2:
                stop.set()
            raise RuntimeError("boom")

    _poll_loop(Broken(), stop, 0.01, first_delay_s=0)
    assert len(calls) == 2


def test_a_named_loop_marks_before_the_delay_and_after_every_round_even_a_failed_one(monkeypatch):
    from personal_agent import watch

    monkeypatch.setattr(watch, "_TICKS", {})
    stop, seen = threading.Event(), []

    class Broken:
        def tick(self):
            seen.append(dict(watch._TICKS))
            if len(seen) == 2:
                stop.set()
            raise RuntimeError("boom")

    _poll_loop(Broken(), stop, 0.01, first_delay_s=0, name="mail-poll")
    assert len(seen) == 2 and seen[0]["mail-poll"][1] == 1  # marked before the first check (0.01 s -> 1 s)
    assert watch._TICKS["mail-poll"][0] >= seen[0]["mail-poll"][0]  # and again after the failed round


def test_a_named_loop_that_waits_for_its_first_round_is_not_silent(monkeypatch):
    from personal_agent import watch

    monkeypatch.setattr(watch, "_TICKS", {})
    stopped = threading.Event()
    stopped.set()  # stopped during the start delay: the check never runs
    _poll_loop(object(), stopped, 600, first_delay_s=5, name="mail-poll")
    assert watch._TICKS["mail-poll"][1] == 600


def test_a_loop_without_a_name_leaves_no_mark(monkeypatch):
    from personal_agent import watch

    monkeypatch.setattr(watch, "_TICKS", {})
    stop = threading.Event()

    class Once:
        def tick(self):
            stop.set()

    _poll_loop(Once(), stop, 0.01, first_delay_s=0)
    assert watch._TICKS == {}


def test_the_mail_thread_carries_its_name_for_the_sign_of_life(config, monkeypatch):
    from personal_agent import mailpoll

    seen = []
    monkeypatch.setattr(mailpoll, "_poll_loop", lambda *args, **kwargs: seen.append((args[2], kwargs)))
    stop = threading.Event()
    thread = start_mail_poll_thread(config, stop, Notifier())
    assert thread is not None and thread.name == "mail-poll"
    thread.join(timeout=5)
    assert seen == [(300.0, {"name": "mail-poll"})]


def test_describe_runs_once_per_config_state_and_the_check_has_its_own_share(config):
    clock, worker, notifier = Clock(), Worker(scan([], uidnext=6), address=None), Notifier()
    p = poller(config, worker, notifier, clock)
    for _ in range(3):
        step(clock, p)
    assert worker.calls.count("describe") == 1  # no address configured: still asked only once (review N5)
    spawns = p.service.cache._read()["limits"]["spawns"]
    assert spawns and {origin for _, origin in spawns} == {"poll"}


def test_one_channel_down_does_not_repeat_the_push_on_the_other(config):
    from personal_agent.notify import Notifier as RealNotifier

    class Channel:
        limit, max_chunks, measure = 4000, 3, len

        def __init__(self, name, ok):
            self.name, self.ok, self.posts = name, ok, []

        def inert(self, text, limit=160):
            return str(text)[:limit]

        def post(self, chunk):
            self.posts.append(chunk)
            return self.ok

    good, down = Channel("ntfy", True), Channel("discord", False)
    real = RealNotifier(config, run_thread=False)
    real.targets_for = lambda kind, exclude=(): [good, down]
    clock, worker = Clock(), Worker(scan([], uidnext=5))
    p = poller(config, worker, real, clock)
    step(clock, p)
    worker.answer = scan([rec(5, "Rechnung 12")], uidnext=6)
    for _ in range(3):
        step(clock, p)
    assert len(good.posts) == 1 and len(down.posts) == 1  # review N2: no push every 5 minutes


def test_the_check_sorts_only_when_switched_on_and_logs_only_a_change(config, monkeypatch, caplog):
    import logging

    calls = []

    def fake_sort(force=False, origin="console"):
        calls.append((force, origin))
        return answers.pop(0)

    clock, worker, notifier = Clock(), Worker(scan([rec(5, "Hallo")], uidnext=6)), Notifier()
    p = poller(config, worker, notifier, clock)
    p.service.sort_apply = fake_sort
    step(clock, p)
    assert calls == []  # PA_MAIL_SORT off: the check never sorts

    monkeypatch.setenv("PA_MAIL_SORT", "on")
    p.config = Config.from_env()
    answers = [("Sort run a1b2c3 (09:05 · INBOX only)\nNothing to sort in the checked window.", False),
               ("Sort run d4e5f6 (09:10 · INBOX only)\nowner@example.net: flagged 1 · moved 2 to Später · "
                "skipped 0\nUndo: personal-agent mail undo d4e5f6", False)]
    with caplog.at_level(logging.INFO, logger="personal_agent.mailpoll"):
        step(clock, p)
        assert "mail sort" not in caplog.text  # a quiet run is not logged every 5 minutes
        step(clock, p)
    assert calls == [(False, "sort"), (False, "sort")]  # the fresh cache, the sort share
    assert "mail undo d4e5f6" in caplog.text


def test_a_failing_sort_does_not_stop_the_check(config, monkeypatch, caplog):
    monkeypatch.setenv("PA_MAIL_SORT", "on")
    clock, worker, notifier = Clock(), Worker(scan([rec(5, "Hallo")], uidnext=6)), Notifier()
    p = poller(Config.from_env(), worker, notifier, clock)

    def broken(force=False, origin="console"):
        raise OSError("disk")

    p.service.sort_apply = broken
    step(clock, p)
    worker.answer = scan([rec(5, "Hallo"), rec(6, "Ihre Rechnung Oktober")], uidnext=7)
    step(clock, p)
    assert len(notifier.sent) == 1 and "sorting failed: OSError" in caplog.text


def test_a_check_that_pushed_leaves_one_observed_journal_line_and_a_quiet_one_none(config, monkeypatch):
    from personal_agent import proactive
    monkeypatch.delenv("PA_PROACTIVE", raising=False)
    clock, worker, notifier = Clock(), Worker(scan([rec(5, "Hallo")], uidnext=6)), Notifier()
    p = poller(config, worker, notifier, clock)
    step(clock, p)  # first check: notes the inbox, saves the state, pushes nothing
    worker.answer = scan([rec(5, "Hallo"), rec(6, "Newsletter", lst=True)], uidnext=7)
    step(clock, p)  # new, but not important: the mark moves, no push
    assert notifier.sent == [] and proactive.read_journal(config.state_dir) == []
    worker.answer = scan([rec(5, "Hallo"), rec(7, "Ihre Rechnung Oktober")], uidnext=8)
    step(clock, p)  # a push
    assert len(notifier.sent) == 1
    lines = proactive.read_journal(config.state_dir)
    assert [(e["rule"], e["decision"], e["reason"]) for e in lines] == [("existing.mailpoll", "observed", "timer_ran")]
    step(clock, p)  # nothing new: no push, no line
    assert len(notifier.sent) == 1 and len(proactive.read_journal(config.state_dir)) == 1
    journal = (config.state_dir / "proactive.jsonl").read_text()
    assert "Rechnung" not in journal and "Hallo" not in journal  # only rule, decision and a safe key


def test_the_mail_check_is_unchanged_when_the_proactive_mode_is_off(config, monkeypatch):
    from personal_agent import proactive
    monkeypatch.setenv("PA_PROACTIVE", "off")
    clock, worker, notifier = Clock(), Worker(scan([rec(5, "Hallo")], uidnext=6)), Notifier()
    p = poller(config, worker, notifier, clock)
    step(clock, p)
    worker.answer = scan([rec(5, "Hallo"), rec(6, "Ihre Rechnung Oktober")], uidnext=7)
    step(clock, p)
    assert len(notifier.sent) == 1 and proactive.read_journal(config.state_dir) == []
