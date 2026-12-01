"""Fixes from the project audit of 01.12.2026 (F02, F03, F04, F11, F14, F15)."""

import json
import os
import stat
import threading

import pytest

from personal_agent.backup import create_backup, record_probe
from personal_agent.config import Config
from personal_agent.escalation import EscalationPolicy, Event
from personal_agent.server import Agent
from personal_agent.statefiles import append_capped_line
from personal_agent.telephony import FakeProvider
from personal_agent.watch import beat, findings
from personal_agent.web.events import EventHub

CRITICAL = Event(key="disk", severity="critical", summary="disk full")
root = pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root ignores file permissions")


# --- F02: a failing policy never swallows call limits or the alert ----------------------------------------------

@root
def test_a_call_is_not_counted_or_placed_when_the_limits_cannot_be_saved(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    policy = EscalationPolicy(state / "escalation.json", 3, 0, None)
    state.chmod(0o500)
    try:
        decision = policy.decide(CRITICAL, now=1000.0)
    finally:
        state.chmod(0o700)
    assert not decision.call and "could not be saved" in decision.reason
    assert policy._state["calls"] == []
    assert policy.decide(CRITICAL, now=1001.0).call  # saving works again: the event can call
    assert stat.S_IMODE(os.stat(state / "escalation.json").st_mode) == 0o600


def test_broken_entries_in_the_saved_limits_are_dropped(tmp_path):
    path = tmp_path / "escalation.json"
    path.write_text(json.dumps({"calls": [{"key": "a"}, {"key": "b", "at": 500.0}, "x", {"key": 3, "at": 1}],
                                "acknowledged": {"k": "soon", "disk": 10.0}}))
    policy = EscalationPolicy(path, 3, 0, None)
    assert policy._state == {"calls": [{"key": "b", "at": 500.0}], "acknowledged": {"disk": 10.0}}
    assert policy.decide(Event(key="other", severity="critical", summary="x"), now=600.0).call  # no KeyError


class Notices:
    def __init__(self):
        self.sent = []

    def send(self, kind, build, key=None):
        self.sent.append((kind, key))


def test_the_alert_goes_out_even_when_the_policy_breaks(tmp_path):
    config = Config(state_dir=tmp_path / "state", status_dir=tmp_path / "sessions", call_to="+447700900123",
                    call_pin="731946")
    notices = Notices()
    agent = Agent(config, provider=FakeProvider(), notifier=notices)

    def broken(event, now=None):
        raise RuntimeError("boom")

    agent.policy.decide = broken
    assert agent.escalate(CRITICAL) == {"called": False, "reason": "policy error"}
    assert notices.sent == [("alert", "disk")]


# --- F03: the backup says what it could not read --------------------------------------------------------------

@root
def test_unreadable_files_and_folders_are_counted(tmp_path):
    state = tmp_path / "state"
    (state / "locked").mkdir(parents=True)
    (state / "ok.json").write_text("{}")
    (state / "secret.json").write_text("{}")
    (state / "secret.json").chmod(0)
    (state / "locked").chmod(0)
    try:
        result = create_backup(state, tmp_path / "no-vault")
    finally:
        (state / "locked").chmod(0o700)
        (state / "secret.json").chmod(0o600)
    assert result.unreadable == 2 and result.files == 1


# --- F04: log trimming under one lock -------------------------------------------------------------------------

def test_capped_lines_keep_the_newest_and_leave_no_temp_files(tmp_path):
    path = tmp_path / "audit.jsonl"
    threads = [threading.Thread(target=lambda n=n: [append_capped_line(path, f"{n}-{i}", 400, 20) for i in range(40)])
               for n in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    lines = path.read_text().splitlines()
    assert 0 < len(lines) <= 40 and all("-" in line for line in lines)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["audit.jsonl", "audit.jsonl.lock"]
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600


# --- F11: a probe that stopped running is trouble -------------------------------------------------------------

def test_an_old_probe_is_reported(tmp_path):
    config = Config(state_dir=tmp_path / "state", status_dir=tmp_path / "sessions", port=8787)
    now = 2_000_000_000.0
    beat(config.state_dir, now=now)
    record_probe(config.state_dir / "backups", None, now=now - 9 * 86400)
    found = findings(config, now=now, fetch=lambda url: True)
    assert [f.key for f in found] == ["probe"]  # the failed probe wins over its age
    probe = json.loads((config.state_dir / "backups" / "probe.json").read_text())
    probe["ok"], probe["problems"] = True, []
    (config.state_dir / "backups" / "probe.json").write_text(json.dumps(probe))
    assert [f.text for f in findings(config, now=now, fetch=lambda url: True)] == ["last restore test is 9 days old"]
    assert findings(config, now=now - 2 * 86400, fetch=lambda url: True) == []  # 7 days old: fine


# --- F14: live streams per person -----------------------------------------------------------------------------

def test_one_person_cannot_take_every_live_stream():
    hub = EventHub(max_streams=3)
    assert hub.open_stream("anna") and hub.open_stream("anna")
    assert not hub.open_stream("anna")  # at most two per person
    assert hub.open_stream("marco") and not hub.open_stream("marco2")  # the global limit still holds
    hub.close_stream("anna")
    assert hub.open_stream("marco2")


# --- T-01 / M-N3: a compact IBAN reaches the payment guard -----------------------------------------------------

def test_a_compact_iban_survives_link_reduction_and_is_found():
    from personal_agent.mailparse import reduce_links
    from personal_agent.mailtriage import find_ibans

    text = reduce_links("Bitte ab sofort an DE89370400440532013000 überweisen. Token abcDEF1234567890ghijKLMN.")
    assert "DE89370400440532013000" in text and "[code]" in text  # the IBAN stays, a real token does not
    assert find_ibans(text) == ["DE89370400440532013000"]
    assert find_ibans("IBAN DE89-3704-0044-0532-0130-00") == ["DE89370400440532013000"]
    assert find_ibans("IBAN DE89 3704 0044 0532 0130 00") == ["DE89370400440532013000"]


# --- T-04: remote channels cannot clear the quota guard --------------------------------------------------------

def test_quota_reset_is_refused_outside_the_terminal():
    from personal_agent.router import Router, RouterConfig

    class Guard:
        resets = 0

        def reset(self):
            Guard.resets += 1

        def describe(self):
            return "quota ok"

    for channel, expected in (("ntfy", 0), ("device", 0), ("telegram", 0), ("console", 1)):
        Guard.resets = 0
        router = Router(None, None, Guard(), RouterConfig(), statuses=lambda: [], channel=channel)
        text = router._fixed("quota_reset")
        assert Guard.resets == expected, channel
        assert ("only in the terminal" in text) == (expected == 0)
