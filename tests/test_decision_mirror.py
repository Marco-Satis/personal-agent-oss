"""Copies of the decision journal in a local memory service. A made-up service, no network beyond loopback."""

import json
import threading
import urllib.error
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from personal_agent import decision_mirror, positive
from personal_agent.agent_decisions import Draft
from personal_agent.decision_mirror import MirrorError, Target, memory_text, mirror_pending, target_from_env
from personal_agent.focus import FocusStore

T0 = datetime(2026, 12, 15, 9, 0).timestamp()
TARGET = Target("http://127.0.0.1:9", "test-key", ("agent-decision",))
STORED = b'{"success": true, "message": "Memory stored successfully"}'


@pytest.fixture
def journal(tmp_path):
    return FocusStore(tmp_path, clock=lambda: T0).journal


def draft(number=1, **kw):
    values = {"topic": f"point {number}", "chosen": "move the deadline to 2026-12-18",
              "reason": "The deadline has passed.", "area": "point_due", "alternatives": ("keep the deadline",),
              "basis": ({"ref": f"point:{number}", "excerpt": "due 2026-12-14, 30 min"},)}
    return Draft(**{**values, **kw})


class Service:
    def __init__(self, *answers):
        self.answers, self.bodies = list(answers), []

    def __call__(self, target, body):
        self.bodies.append(json.loads(body))
        answer = self.answers.pop(0) if self.answers else STORED
        if isinstance(answer, Exception):
            raise answer
        return answer


# --- settings --------------------------------------------------------------------------------------------

def test_off_without_an_address():
    assert target_from_env({}) is None
    assert target_from_env({"PA_JOURNAL_MIRROR_URL": " ", "PA_JOURNAL_MIRROR_TOKEN": "x"}) is None


def test_only_a_service_on_this_machine():
    for url in ("http://10.0.0.5:8000", "https://memory.example", "http://127.0.0.1.example:8000",
                "http://127.0.0.1:8000/other"):
        with pytest.raises(ValueError, match="PA_JOURNAL_MIRROR_URL"):
            target_from_env({"PA_JOURNAL_MIRROR_URL": url, "PA_JOURNAL_MIRROR_TOKEN": "x"})


@pytest.mark.parametrize("token", ["", "two words", "line\r\nX-Other: 1", "schlüssel"])
def test_a_token_that_cannot_be_a_header_is_refused_without_repeating_it(token):
    with pytest.raises(ValueError) as error:
        target_from_env({"PA_JOURNAL_MIRROR_URL": "http://127.0.0.1:8000", "PA_JOURNAL_MIRROR_TOKEN": token})
    assert not token or token not in str(error.value)


def test_tags_and_a_token_that_never_shows():
    env = {"PA_JOURNAL_MIRROR_URL": "http://127.0.0.1:8000", "PA_JOURNAL_MIRROR_TOKEN": "test-key"}
    assert target_from_env(env).tags == ("agent-decision",)
    target = target_from_env({**env, "PA_JOURNAL_MIRROR_TAGS": "one, two,"})
    assert target.tags == ("one", "two")
    assert "test-key" not in repr(target)


# --- copying ---------------------------------------------------------------------------------------------

def test_an_entry_is_copied_once_with_decision_grounds_and_reason(journal):
    journal.propose("anna", [draft()])
    service = Service()
    assert mirror_pending(journal, "anna", TARGET, post=service) == 1
    assert mirror_pending(journal, "anna", TARGET, post=service) == 0
    (body,) = service.bodies
    assert body["content"] == (
        "Decision 1 of the assistant, 2026-12-15 09:00 (only suggested, nothing was changed).\n"
        "About: point 1. Decision: move the deadline to 2026-12-18.\n"
        "Instead of: keep the deadline.\n"
        "Based on: point:1 (due 2026-12-14, 30 min).\n"
        "Reason: The deadline has passed.")
    assert body["tags"] == ["agent-decision"] and body["memory_type"] == "decision"
    assert body["conversation_id"]   # otherwise the service drops entries that sound alike


def test_private_entries_and_other_people_stay_out(journal):
    journal.propose("anna", [draft(1, private=True), draft(2)])
    journal.propose("ben", [draft(3)])
    service = Service()
    assert mirror_pending(journal, "anna", TARGET, post=service) == 1
    assert "point 2" in service.bodies[0]["content"]
    assert [e.topic for e in journal.unmirrored("ben")] == ["point 3"]


def test_an_action_is_copied_when_it_is_closed_and_says_how_it_ended(journal, monkeypatch):
    monkeypatch.setattr(positive, "AREAS", frozenset({"point_due"}))
    number = journal.begin("anna", draft(undo="/frist 1 2026-12-14", confidence=0.8))
    service = Service()
    assert mirror_pending(journal, "anna", TARGET, post=service) == 0
    journal.finish("anna", number, ok=False)
    assert mirror_pending(journal, "anna", TARGET, post=service) == 1
    text = service.bodies[0]["content"]
    assert "tried by the assistant, failed" in text and "Confidence: 0.80." in text
    assert text.endswith("To take it back: /frist 1 2026-12-14")


def test_already_there_counts_as_copied(journal):
    journal.propose("anna", [draft()])
    service = Service(b'{"success": false, "message": "Duplicate content detected (exact match)"}')
    assert mirror_pending(journal, "anna", TARGET, post=service) == 1
    assert journal.unmirrored("anna") == []


@pytest.mark.parametrize("answer", [
    urllib.error.URLError("refused"), urllib.error.HTTPError("http://127.0.0.1:9", 401, "no", None, None),
    TimeoutError(), b"<html>", b"[]", b'{"success": false, "message": "Storage full"}'])
def test_a_refusal_stops_the_run_and_loses_nothing(journal, answer):
    journal.propose("anna", [draft(1), draft(2), draft(3)])
    service = Service(STORED, answer)
    with pytest.raises(MirrorError) as error:
        mirror_pending(journal, "anna", TARGET, post=service)
    assert "test-key" not in str(error.value) and "deadline" not in str(error.value)
    assert len(service.bodies) == 2
    assert [e.topic for e in journal.unmirrored("anna")] == ["point 2", "point 3"]
    assert mirror_pending(journal, "anna", TARGET, post=Service()) == 2   # in the old order


def test_one_run_is_bounded(journal):
    journal.propose("anna", [draft(n) for n in range(1, 6)])
    assert mirror_pending(journal, "anna", TARGET, limit=2, post=Service()) == 2
    assert len(journal.unmirrored("anna")) == 3


def test_every_state_has_a_plain_text():
    from personal_agent.agent_decisions import STATES
    assert set(decision_mirror._STATUS) == set(STATES) - {"planned"}


# --- the request itself ----------------------------------------------------------------------------------

def test_the_request_carries_the_key_and_follows_no_redirect(journal):
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            body = self.rfile.read(int(self.headers["Content-Length"]))
            seen.append((self.path, self.headers["Authorization"], json.loads(body)["memory_type"]))
            if len(seen) == 1:
                self.send_response(200)
                self.end_headers()
                self.wfile.write(STORED)
            else:
                self.send_response(302)
                self.send_header("Location", "/elsewhere")
                self.end_headers()

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        journal.propose("anna", [draft(1), draft(2)])
        target = Target(f"http://127.0.0.1:{server.server_port}", "test-key")
        with pytest.raises(MirrorError, match="302"):
            mirror_pending(journal, "anna", target)
    finally:
        server.shutdown()
        server.server_close()
    assert seen == [("/api/memories", "Bearer test-key", "decision")] * 2
    assert len(journal.unmirrored("anna")) == 1


def test_the_text_of_an_entry_needs_no_optional_field(journal):
    journal.propose("anna", [draft(alternatives=(), basis=())])
    assert memory_text(journal.entries("anna")[0]).count("\n") == 2
