"""L1-5: live updates over server-sent events (design gate G3)."""

import http.client
import threading
import time

import pytest

from test_web_approvals import app  # noqa: F401 - fixture
from test_web_auth import call, fast_scrypt, jar, set_up  # noqa: F401 - fixtures

from personal_agent.web import auth
from personal_agent.web import events as live
from personal_agent.web.events import EventHub
from personal_agent.web.listener import parse_cookies


def test_ring_buffer_replays_and_signals_a_gap():
    hub = EventHub(ring=3)
    assert hub.since(0) == [] and hub.wait(0, 0.01) == []
    for i in range(5):
        hub.publish("approval.new", {"id": f"a{i}"})
    assert [e[0] for e in hub.since(3)] == [4, 5]
    assert hub.since(1) is None  # events 2 left the buffer: the app reloads
    assert hub.since(5) == [] and hub.last_id == 5


def test_waiting_wakes_up_on_a_new_event():
    hub = EventHub()
    threading.Timer(0.05, hub.publish, args=("approval.resolved", {"id": "x", "state": "allowed"})).start()
    started = time.monotonic()
    assert hub.wait(0, 2)[0][1] == "approval.resolved" and time.monotonic() - started < 1


def test_streams_are_limited():
    hub = EventHub(max_streams=1)
    assert hub.open_stream() and not hub.open_stream()
    hub.close_stream()
    assert hub.open_stream()


def test_one_person_has_a_limit_and_the_others_keep_their_slots():
    """C3-02: the app shares one stream per tab, so a person may hold a few, but never every slot."""
    hub = EventHub()
    for _ in range(live.MAX_STREAMS_PER_PERSON):
        assert hub.open_stream("marco")
    assert not hub.open_stream("marco")  # the person's own limit, long before MAX_STREAMS
    assert hub.open_stream("studio")  # another person is not locked out
    hub.close_stream("marco")
    assert hub.open_stream("marco")  # a closed stream frees a slot at once


def test_a_person_may_hold_more_than_two_streams():
    """C3-02: a second tab plus a screen whose old stream is still closing must not meet a 503."""
    assert live.MAX_STREAMS_PER_PERSON >= 3
    assert live.MAX_STREAMS_PER_PERSON < live.MAX_STREAMS  # one person can never take every slot


def _stream(base, session, last_id=None):
    host, port = base[len("http://"):].split(":")
    conn = http.client.HTTPConnection(host, int(port), timeout=5)
    headers = {"Cookie": session["Cookie"]}
    if last_id is not None:
        headers["Last-Event-ID"] = str(last_id)
    conn.request("GET", "/api/events", headers=headers)
    return conn, conn.getresponse()


def _read_until(response, marker, limit=60):
    seen = []
    for _ in range(limit):
        line = response.fp.readline().decode()
        seen.append(line)
        if marker in line:
            return seen
    raise AssertionError(f"{marker!r} not seen in {seen!r}")


def test_a_new_approval_arrives_live_without_its_text(app, monkeypatch):
    server, base, _, inbox, session = app
    monkeypatch.setattr(live, "HEARTBEAT_S", 0.2)
    conn, response = _stream(base, session)
    try:
        assert response.status == 200 and response.getheader("Content-Type").startswith("text/event-stream")
        assert response.getheader("Cache-Control") == "no-store"
        _read_until(response, ": ping")  # heartbeat while nothing happens
        entry = inbox.register("Write", 2, "secret summary text", 300)
        lines = _read_until(response, "data:")
        assert "event: approval.new\n" in lines and entry.id in lines[-1] and "secret" not in "".join(lines)
        inbox.decide(entry.id, "deny", person="marco", role="owner", owners=1)
        lines = _read_until(response, "data:")
        assert "event: approval.resolved\n" in lines and '"state": "denied"' in lines[-1]
    finally:
        conn.close()


def test_reconnect_with_last_event_id_replays_what_was_missed(app):
    server, base, _, _, session = app
    hub = server.RequestHandlerClass.web.events
    first = hub.publish("approval.new", {"id": "a"})
    hub.publish("approval.new", {"id": "b"})
    conn, response = _stream(base, session, last_id=f"{hub.boot}-{first}")
    try:
        lines = _read_until(response, "data:")
        assert f"id: {hub.boot}-{first + 1}\n" in lines and '"b"' in lines[-1]
    finally:
        conn.close()


def test_events_need_a_session_and_have_a_limit(app):
    server, base, _, _, session = app
    assert call(base + "/api/events")[0] == 401
    server.RequestHandlerClass.web.events = EventHub(max_streams=0)
    code, headers, _ = call(base + "/api/events", headers={"Cookie": session["Cookie"]})
    assert code == 503 and headers["Retry-After"] == "30"


def test_a_stream_ends_after_its_maximum_time(app, monkeypatch):
    _, base, _, _, session = app
    monkeypatch.setattr(live, "HEARTBEAT_S", 0.05)
    monkeypatch.setattr(live, "MAX_STREAM_S", 0.3)
    conn, response = _stream(base, session)
    try:
        started = time.monotonic()
        while response.fp.readline():
            assert time.monotonic() - started < 3
    finally:
        conn.close()


def test_a_device_stream_gets_no_approval_events(app, monkeypatch):
    """Tiefen-Audit T-02: approval ids open /approve/<id>, so only roles that may decide see them."""
    server, base, config, inbox, owner = app
    monkeypatch.setattr(live, "HEARTBEAT_S", 0.2)
    monkeypatch.setattr(auth, "SECOND_OWNER_READY", True)  # set_up creates an owner first, the role changes after
    _, _, _, headers = set_up(base, config, user="tablet")
    auth.Accounts(config.state_dir).file.update(lambda data: data["users"]["tablet"].update(role="device"))
    device_conn, device = _stream(base, {"Cookie": jar(headers)})
    owner_conn, owners = _stream(base, owner)
    try:
        _read_until(device, ": ping")
        _read_until(owners, ": ping")  # both streams run before anything is published
        entry = inbox.register("Write", 2, "x", 300)
        server.RequestHandlerClass.web.events.publish("settings.changed", {"revision": 1, "keys": []})
        lines = _read_until(device, "data:")
        assert "event: settings.changed\n" in lines and "approval" not in "".join(lines) and entry.id not in "".join(lines)
        lines = _read_until(owners, "data:")
        assert "event: approval.new\n" in lines and entry.id in lines[-1]
    finally:
        device_conn.close()
        owner_conn.close()


def test_an_event_id_with_odd_digits_is_a_reset_not_an_error():
    hub = EventHub()
    for number in ("\u00b2", "\u0663", "1\u00b2"):  # str.isdigit() accepts these, int() refuses some of them
        assert hub.parse_last_id(f"{hub.boot}-{number}") == -1


def test_an_open_live_stream_is_no_activity_for_the_idle_limit(app):
    server, base, _, _, session = app
    sessions = server.RequestHandlerClass.web.sessions
    key = auth._sha256(parse_cookies(session["Cookie"])[auth.SESSION_COOKIE])
    old = time.time() - auth.SESSION_TOUCH_S - 60
    sessions.file.update(lambda data: data["sessions"][key].update(seen=old))
    conn, response = _stream(base, session)  # the browser reconnects this way for as long as a tab is open
    try:
        assert response.status == 200
        _read_until(response, "retry:")
        assert sessions.file.read()["sessions"][key]["seen"] == old
    finally:
        conn.close()
    assert call(base + "/api/today", headers=session)[0] == 200  # a request of the app still counts
    assert sessions.file.read()["sessions"][key]["seen"] > old
    sessions.file.update(lambda data: data["sessions"][key].update(seen=time.time() - auth.SESSION_IDLE_S - 1))
    assert call(base + "/api/events", headers=session)[0] == 401


@pytest.mark.parametrize("path", ["/api/today", "/api/session"])
def test_background_polls_do_not_keep_a_session_alive(app, monkeypatch, path):
    server, base, _, _, session = app
    sessions = server.RequestHandlerClass.web.sessions
    start, now = time.time(), [0.0]
    monkeypatch.setattr(sessions, "clock", lambda: start + now[0])
    poll = {**session, "X-Background": "1"}

    def signed_in(headers):
        code, _, body = call(base + path, headers=headers)
        return code == 200 and body.get("authenticated", True)

    hour = 3600
    for _ in range(3):  # requests of the person extend it, well past the idle limit
        now[0] += auth.SESSION_IDLE_S - hour
        assert signed_in(session)
    now[0] += auth.SESSION_IDLE_S - hour
    assert signed_in(poll)  # the poll itself is answered as usual
    now[0] += 2 * hour
    assert not signed_in(poll) and not signed_in(session)


@pytest.mark.parametrize("value", ["0", "", "true"])
def test_only_the_exact_background_header_counts(app, monkeypatch, value):
    server, base, _, _, session = app
    sessions = server.RequestHandlerClass.web.sessions
    start, now = time.time(), [auth.SESSION_IDLE_S - 60.0]
    monkeypatch.setattr(sessions, "clock", lambda: start + now[0])
    assert call(base + "/api/today", headers={**session, "X-Background": value})[0] == 200
    now[0] += 3600
    assert call(base + "/api/today", headers=session)[0] == 200


def test_a_change_with_the_background_header_still_counts_as_activity(app, monkeypatch):
    server, base, _, _, session = app
    sessions = server.RequestHandlerClass.web.sessions
    start, now = time.time(), [auth.SESSION_IDLE_S - 60.0]
    monkeypatch.setattr(sessions, "clock", lambda: start + now[0])
    change = {"revision": 0, "changes": {"PA_LANGUAGE": "de"}}
    assert call(base + "/api/settings", "PUT", change, {**session, "X-Background": "1"})[0] == 200
    now[0] += 3600
    assert call(base + "/api/today", headers=session)[0] == 200
