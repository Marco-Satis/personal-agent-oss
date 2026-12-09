"""Confidential notes: POST /internal/notes, the one-time page /note/<id> and the token file."""

import dataclasses
import ipaddress
import json
import logging
import os
import re
import stat
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from types import SimpleNamespace

import pytest

from personal_agent import confidential, remote
from personal_agent.confidential import (
    MAX_NOTE_BODY, MAX_NOTES, NOTE_ID_RE, NOTE_TOKEN_FILE, RATE_LIMIT, NoteStore, ensure_note_token,
)
from personal_agent.config import Config, ConfigError
from personal_agent.remote import ApprovalInbox
from personal_agent.server import PAGE_HEADERS, Agent, make_server
from personal_agent.telephony import FakeProvider

API_TOKEN = "t" * 32  # PA_API_TOKEN: must not open the notes API
APIN = "731946"
PUBLIC = "https://agent.tailnet.example"
TEXT = "Line one: the door code is 4711\nLine two"
FORM = {"Content-Type": "application/x-www-form-urlencoded"}
SAME_ORIGIN = {**FORM, "Origin": PUBLIC, "Sec-Fetch-Site": "same-origin"}
INVALID_EN = remote.TEXTS["en"]["invalid"]


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


NO_PROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def http(method, url, data=None, headers=None):
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with NO_PROXY.open(req, timeout=10) as r:
            return r.status, dict(r.headers), r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read().decode()


def form(**fields):
    return urllib.parse.urlencode(fields).encode()


def csrf_of(page):
    return re.search(r'name="csrf" value="([^"]+)"', page).group(1)


def make_config(tmp_path, **kw):
    values = dict(state_dir=tmp_path / "state", status_dir=tmp_path / "sessions", port=0, api_token=API_TOKEN,
                  public_approval_url=PUBLIC, approval_pin=APIN)
    values.update(kw)
    return Config(**values)


def start(agent, peer=None):
    server = make_server(agent)
    if peer is not None:
        bound = server.RequestHandlerClass

        class FromPeer(bound):  # BaseRequestHandler sets client_address before setup()
            def setup(self):
                super().setup()
                self.client_address = (peer, 40000)

        server.RequestHandlerClass = FromPeer
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def serve_agent(tmp_path, peer=None, **kw):
    (tmp_path / "state").mkdir(exist_ok=True)
    agent = Agent(make_config(tmp_path, **kw), provider=FakeProvider())
    clock = Clock(time.time())
    agent.notes.clock = clock
    agent.note_token = ensure_note_token(tmp_path / "state")
    server, base = start(agent, peer)
    return server, SimpleNamespace(agent=agent, base=base, clock=clock, token=agent.note_token)


@pytest.fixture
def served(tmp_path):
    server, ns = serve_agent(tmp_path)
    yield ns
    server.shutdown()
    server.server_close()


def note_body(**overrides):
    payload = {"title": "Bank call", "level": "sofort", "area": "finance", "text": TEXT}
    payload.update(overrides)
    return json.dumps(payload).encode()


def deliver(served, token=None, headers=None, **overrides):
    head = {"Authorization": f"Bearer {token or served.token}", "Content-Type": "application/json",
            **(headers or {})}
    return http("POST", f"{served.base}/internal/notes", note_body(**overrides), head)


def deliver_ok(served, **overrides):
    code, _, body = deliver(served, **overrides)
    assert code == 201, body
    return json.loads(body)


# --- A: deliver ------------------------------------------------------------------


def test_deliver_with_the_note_token_returns_201_and_a_link(served):
    reply = deliver_ok(served)
    assert set(reply) == {"id", "link", "expires"}
    assert NOTE_ID_RE.fullmatch(reply["id"])
    assert reply["link"] == f"{PUBLIC}/note/{reply['id']}"
    assert reply["expires"] == int(served.clock.now + 720 * 60)
    assert deliver_ok(served, ttl_min=10)["expires"] == int(served.clock.now + 600)


def test_wrong_token_is_401_without_a_body(served):
    for token in ("wrong", API_TOKEN, served.token + "x"):
        code, _, body = deliver(served, token=token)
        assert code == 401 and body == ""
    code, _, body = http("POST", f"{served.base}/internal/notes", note_body(), {"Content-Type": "application/json"})
    assert code == 401 and body == ""
    assert len(served.agent.notes) == 0


@pytest.mark.parametrize("header", ["X-Forwarded-For", "Forwarded", "X-Real-IP", "Tailscale-User-Login",
                                    "X-Forwarded-Host", "X-Forwarded-Proto"])
def test_forwarding_header_is_404_like_an_unknown_route(served, header):
    code, _, body = deliver(served, headers={header: "203.0.113.9"})
    unknown = http("POST", f"{served.base}/internal/nothing", b"{}", {"Content-Type": "application/json"})
    assert code == 404 and (code, body) == (unknown[0], unknown[2])
    assert len(served.agent.notes) == 0


def test_not_loopback_is_404_unless_in_trusted_clients(tmp_path):
    server, ns = serve_agent(tmp_path, peer="10.1.2.3")
    try:
        code, _, body = deliver(ns)
        assert code == 404 and json.loads(body) == {"error": "not found"}
    finally:
        server.shutdown()
        server.server_close()
    trusted = (ipaddress.ip_network("10.0.0.0/8"),)
    server, ns = serve_agent(tmp_path, peer="10.1.2.3", trusted_clients=trusted)
    try:
        assert deliver(ns)[0] == 201  # the same check as /internal/approvals, PA_TRUSTED_CLIENTS included
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("overrides", [
    {"level": "urgent"},
    {"level": "Sofort"},
    {"text": "x" * 8001},
    {"text": ""},
    {"title": "t" * 121},
    {"title": ""},
    {"area": "a" * 31},
    {"area": 5},
    {"ttl_min": 9},
    {"ttl_min": 1441},
    {"ttl_min": "60"},
    {"ttl_min": True},
    {"ttl_min": 60.0},
    {"extra": "no"},
])
def test_invalid_fields_are_400(served, overrides):
    code, _, body = deliver(served, **overrides)
    assert code == 400 and body == ""
    assert len(served.agent.notes) == 0


@pytest.mark.parametrize("raw", [b"not json", b"[]", b'{"title": "a", "level": "info", "area": "x"}',
                                 b'{"title": "\\ud800", "level": "info", "area": "x", "text": "y"}',
                                 b"\xff\xfe", b"[" * 5000])
def test_broken_bodies_are_400(served, raw):
    head = {"Authorization": f"Bearer {served.token}", "Content-Type": "application/json"}
    assert http("POST", f"{served.base}/internal/notes", raw, head)[0] == 400


def test_a_full_length_text_fits_and_a_bigger_body_is_413(served):
    assert len(note_body(text="ä" * 8000)) > 8 * 1024  # the generic 8 KiB cap would refuse it
    assert deliver(served, text="ä" * 8000)[0] == 201
    assert deliver(served, text="\U0001F600" * 8000)[0] == 201  # 12 bytes per character, still valid
    head = {"Authorization": f"Bearer {served.token}", "Content-Type": "application/json"}
    code, _, body = http("POST", f"{served.base}/internal/notes", b" " * (MAX_NOTE_BODY + 1), head)
    assert code == 413 and body == ""


def test_more_than_30_per_rolling_hour_is_429(served):
    for _ in range(RATE_LIMIT):
        deliver_ok(served)
    code, _, body = deliver(served)
    assert code == 429 and body == ""
    served.clock.now += 3599
    assert deliver(served)[0] == 429
    served.clock.now += 1
    assert deliver(served)[0] == 201  # the first ones left the window


def test_a_full_store_refuses_new_notes_and_keeps_the_unread_ones(served):
    ids = [deliver_ok(served)["id"] for _ in range(RATE_LIMIT)]
    served.clock.now += 3600
    ids += [deliver_ok(served)["id"] for _ in range(MAX_NOTES - RATE_LIMIT)]
    assert len(ids) == MAX_NOTES and len(served.agent.notes) == MAX_NOTES
    code, _, body = deliver(served)
    assert code == 429 and body == ""  # no unread note is pushed out silently
    assert http("GET", f"{served.base}/note/{ids[0]}")[0] == 200
    assert http("GET", f"{served.base}/note/{ids[-1]}")[0] == 200


def test_a_second_serve_starting_at_once_keeps_the_first_token(tmp_path, monkeypatch):
    from pathlib import Path

    from personal_agent import confidential

    real_link = confidential.os.link
    first = {}

    def racing_link(src, dst):
        # the other serve wins the race between lstat and link
        if not first:
            first["token"] = "w" * 43
            Path(dst).write_text(first["token"])
            Path(dst).chmod(0o600)
        return real_link(src, dst)

    monkeypatch.setattr(confidential.os, "link", racing_link)
    assert ensure_note_token(tmp_path) == first["token"]
    assert (tmp_path / NOTE_TOKEN_FILE).read_text() == first["token"]
    assert [p.name for p in tmp_path.iterdir()] == [NOTE_TOKEN_FILE]  # no temp file left


def test_503_without_public_base_or_pin(tmp_path):
    for overrides in ({"public_approval_url": None}, {"approval_pin": None}):
        server, ns = serve_agent(tmp_path, **overrides)
        try:
            code, _, body = deliver(ns)
            assert code == 503 and body == ""
            assert deliver(ns, token="wrong")[0] == 401  # the token is checked first
        finally:
            server.shutdown()
            server.server_close()


def test_without_a_token_the_endpoint_is_off(served):
    served.agent.note_token = None
    assert deliver(served, token="anything")[0] == 503
    assert deliver(served, token="anything", headers={"X-Forwarded-For": "1.2.3.4"})[0] == 404


# --- B: the page -----------------------------------------------------------------


def test_get_shows_level_area_title_but_never_the_text(served):
    note_id = deliver_ok(served)["id"]
    code, headers, page = http("GET", f"{served.base}/note/{note_id}")
    assert code == 200
    for name, value in PAGE_HEADERS.items():
        assert headers[name] == value
    assert headers["Content-Type"] == "text/html; charset=utf-8"
    assert "Bank call" in page and "finance" in page and "now" in page  # level "sofort" in English
    assert 'type="hidden" name="csrf"' in page and 'name="pin"' in page and 'type="password"' in page
    assert "door code" not in page and "4711" not in page and "Line two" not in page
    assert "<script" not in page.lower() and 'method="post"' in page
    assert http("GET", f"{served.base}/note/{note_id}")[0] == 200  # GET never uses the note up


def test_post_with_pin_and_csrf_shows_the_text_exactly_once(served):
    note_id = deliver_ok(served)["id"]
    url = f"{served.base}/note/{note_id}"
    csrf = csrf_of(http("GET", url)[2])
    code, headers, page = http("POST", url, form(csrf=csrf, pin=APIN), SAME_ORIGIN)
    assert code == 200 and headers["Cache-Control"] == "no-store"
    assert "Line one: the door code is 4711<br>Line two" in page
    assert len(served.agent.notes) == 0
    for method, data in (("GET", None), ("POST", form(csrf=csrf, pin=APIN))):
        code, _, page = http(method, url, data, SAME_ORIGIN if data else None)
        assert code == 404 and INVALID_EN in page and "4711" not in page


def test_post_checks_type_origin_and_csrf_without_counting_a_pin(served):
    note_id = deliver_ok(served)["id"]
    url = f"{served.base}/note/{note_id}"
    csrf = csrf_of(http("GET", url)[2])
    assert http("POST", url, form(pin=APIN), FORM)[0] == 403  # no csrf
    assert http("POST", url, form(csrf="forged", pin=APIN), FORM)[0] == 403
    assert http("POST", url, form(csrf=csrf, pin=APIN), {"Content-Type": "text/plain"})[0] == 415
    assert http("POST", url, form(csrf=csrf, pin=APIN), {**FORM, "Origin": "https://evil.example"})[0] == 403
    assert http("POST", url, form(csrf=csrf, pin=APIN), {**FORM, "Origin": "null"})[0] == 403
    assert http("POST", url, form(csrf=csrf, pin=APIN), {**FORM, "Sec-Fetch-Site": "cross-site"})[0] == 403
    body = "&".join(f"f{i}=1" for i in range(20)).encode()
    assert http("POST", url, body, FORM)[0] == 400
    assert served.agent.notes.get(note_id).pin_attempts == 0
    assert served.agent.notes.lockout.status() == (0, False)
    code, _, page = http("POST", url, form(csrf=csrf, pin=APIN), FORM)
    assert code == 200 and "4711" in page


def test_three_wrong_pins_delete_the_note_and_count_globally(served):
    note_id = deliver_ok(served)["id"]
    url = f"{served.base}/note/{note_id}"
    csrf = csrf_of(http("GET", url)[2])
    code, _, page = http("POST", url, form(csrf=csrf, pin="111111"), FORM)
    assert code == 200 and "Wrong PIN. 2 attempt(s) left." in page and 'name="pin"' in page
    assert "4711" not in page
    assert http("POST", url, form(csrf=csrf, pin="222222"), FORM)[0] == 200
    code, _, page = http("POST", url, form(csrf=csrf, pin="333333"), FORM)
    assert code == 403 and "The note was deleted" in page
    code, _, page = http("POST", url, form(csrf=csrf, pin=APIN), FORM)
    assert code == 404 and "4711" not in page
    assert http("GET", url)[0] == 404
    assert served.agent.notes.lockout.status() == (3, False)  # the approval page's shared counter
    assert (served.agent.config.state_dir / remote.PIN_LOCK_FILE).exists()


def test_the_global_pin_lockout_stops_note_pins_too(served):
    first, second = deliver_ok(served)["id"], deliver_ok(served)["id"]
    for note_id in (first, second):
        url = f"{served.base}/note/{note_id}"
        csrf = csrf_of(http("GET", url)[2])
        for _ in range(remote.MAX_PIN_ATTEMPTS):
            http("POST", url, form(csrf=csrf, pin="999999"), FORM)
    assert served.agent.notes.lockout.status() == (remote.MAX_WRONG_PINS_PER_DAY, True)
    third = deliver_ok(served)["id"]
    url = f"{served.base}/note/{third}"
    csrf = csrf_of(http("GET", url)[2])
    code, _, page = http("POST", url, form(csrf=csrf, pin=APIN), FORM)  # even the right PIN is not compared
    assert code == 403 and "PIN entry is locked" in page and "4711" not in page
    assert http("GET", url)[0] == 200  # the note waits until it expires or the lock is cleared
    served.agent.notes.lockout.clear()
    assert "4711" in http("POST", url, form(csrf=csrf, pin=APIN), FORM)[2]


def test_notes_share_the_lockout_of_the_approval_inbox(tmp_path):
    inbox = ApprovalInbox(None, PUBLIC, pin=APIN)
    agent = Agent(make_config(tmp_path), provider=FakeProvider(), approvals=inbox)
    assert agent.notes.lockout is inbox.lockout
    note = agent.notes.add("t", "info", "a", "secret")
    assert agent.notes.open(note.id, note.csrf, "000000")[0] == "bad_pin"
    assert inbox.lockout.status() == (1, False)


def test_an_expired_note_shows_nothing(served):
    note_id = deliver_ok(served, ttl_min=10)["id"]
    url = f"{served.base}/note/{note_id}"
    csrf = csrf_of(http("GET", url)[2])
    served.clock.now += 600
    code, _, page = http("GET", url)
    assert code == 404 and INVALID_EN in page and "Bank call" not in page
    code, _, page = http("POST", url, form(csrf=csrf, pin=APIN), FORM)
    assert code == 404 and "4711" not in page
    assert len(served.agent.notes) == 0


@pytest.mark.parametrize("note_id", ["x" * 22, "short", "../../etc", "a" * 23, "a" * 32])
def test_unknown_or_malformed_ids_get_the_neutral_page(served, note_id):
    code, headers, page = http("GET", f"{served.base}/note/{note_id}")
    assert code == 404 and headers["X-Frame-Options"] == "DENY" and INVALID_EN in page
    assert http("POST", f"{served.base}/note/{note_id}", form(csrf="c", pin=APIN), FORM)[0] == 404


def test_script_is_escaped_everywhere(served):
    note_id = deliver_ok(served, title='<script>alert("t")</script>', area="<b>x</b>",
                         text='<script>alert("x")</script>\r\n<img src=x onerror=1>')["id"]
    url = f"{served.base}/note/{note_id}"
    _, _, page = http("GET", url)
    assert "<script>" not in page and "&lt;script&gt;" in page and "<b>" not in page
    _, _, page = http("POST", url, form(csrf=csrf_of(page), pin=APIN), FORM)
    assert "<script>" not in page and "<img" not in page
    assert "&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt;<br>&lt;img src=x onerror=1&gt;" in page


def test_german_page(tmp_path):
    server, ns = serve_agent(tmp_path, language="de")
    try:
        note_id = deliver_ok(ns, level="notfall")["id"]
        url = f"{ns.base}/note/{note_id}"
        _, _, page = http("GET", url)
        assert "Vertrauliche Meldung" in page and "Stufe: Notfall" in page and "Bereich: finance" in page
        _, _, page = http("POST", url, form(csrf=csrf_of(page), pin="000000"), FORM)
        assert "Falsche PIN. Noch 2 Versuch(e)." in page
        assert remote.TEXTS["de"]["invalid"] in http("GET", f"{ns.base}/note/{'z' * 22}")[2]
    finally:
        server.shutdown()
        server.server_close()


def test_text_title_area_and_ids_never_reach_the_log(served, caplog):
    caplog.set_level(logging.DEBUG)
    note_id = deliver_ok(served, title="Title-SECRET", area="Area-SECRET", text="Text-SECRET line")["id"]
    url = f"{served.base}/note/{note_id}"
    csrf = csrf_of(http("GET", url)[2])
    http("POST", url, form(csrf=csrf, pin="000000"), FORM)
    assert "Text-SECRET" in http("POST", url, form(csrf=csrf, pin=APIN), FORM)[2]
    log = caplog.text
    for secret in ("Text-SECRET", "Title-SECRET", "Area-SECRET", note_id, csrf, served.token, APIN):
        assert secret not in log
    assert f"note {note_id[:6]} stored: level sofort, 16 characters" in log
    assert note_id[:6] in log and "/note/…" in log


def raw_request(base, request: bytes, timeout=5.0) -> bytes:
    import socket

    host, port = base.removeprefix("http://").split(":")
    with socket.create_connection((host, int(port)), timeout=timeout) as sock:
        sock.sendall(request)
        chunks = []
        while chunk := sock.recv(4096):
            chunks.append(chunk)
    return b"".join(chunks)


def test_without_the_token_the_body_is_never_read(served):
    # 100 KiB announced but never sent: reading it would block until the 15 s socket timeout
    head = ("POST /internal/notes HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer wrong\r\n"
            f"Content-Type: application/json\r\nContent-Length: {MAX_NOTE_BODY}\r\nConnection: close\r\n\r\n")
    started = time.monotonic()
    answer = raw_request(served.base, head.encode())
    assert answer.startswith(b"HTTP/1.0 401") or answer.startswith(b"HTTP/1.1 401")
    assert time.monotonic() - started < 4


def test_an_absolute_form_target_is_redacted_in_the_log_too(served, caplog):
    caplog.set_level(logging.DEBUG)
    note_id = deliver_ok(served)["id"]
    answer = raw_request(served.base, (f"GET {served.base}/note/{note_id} HTTP/1.1\r\nHost: x\r\n"
                                       "Connection: close\r\n\r\n").encode())
    assert b" 200 " in answer.split(b"\r\n", 1)[0]
    assert note_id not in caplog.text and "GET /note/…" in caplog.text
    answer = raw_request(served.base, f"GET http://[x/note/{note_id} HTTP/1.0\r\n\r\n".encode())
    assert answer.startswith(b"HTTP/1.0 400") and note_id not in caplog.text  # answered, never a dropped request


def test_the_watch_loop_drops_expired_notes_from_memory(served):
    from personal_agent.server import _watch_loop

    deliver_ok(served, ttl_min=10)
    served.clock.now += 600
    store = served.agent.notes
    assert len(store._notes) == 1  # still in memory until someone looks
    stop = threading.Event()
    thread = threading.Thread(target=_watch_loop, args=(served.agent, stop, 0.05), daemon=True)
    thread.start()
    deadline = time.monotonic() + 5
    while store._notes and time.monotonic() < deadline:
        time.sleep(0.02)
    stop.set()
    thread.join(2)
    assert not store._notes


# --- the token file --------------------------------------------------------------


def test_token_is_created_with_0600(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    token = ensure_note_token(tmp_path)
    path = tmp_path / NOTE_TOKEN_FILE
    assert token and re.fullmatch(r"[A-Za-z0-9_-]{43}", token)
    assert stat.S_IMODE(path.lstat().st_mode) == 0o600
    assert path.read_text() == token
    assert token not in caplog.text
    assert not [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")]


def test_an_existing_token_file_stays_unchanged(tmp_path):
    path = tmp_path / NOTE_TOKEN_FILE
    path.write_text("my-own-token-0123456789-abcdefghijklmnop\n")  # pragma: allowlist secret
    os.chmod(path, 0o600)
    before = path.stat()
    assert ensure_note_token(tmp_path) == "my-own-token-0123456789-abcdefghijklmnop"  # pragma: allowlist secret
    after = path.stat()
    assert (before.st_ino, before.st_mtime_ns, before.st_size) == (after.st_ino, after.st_mtime_ns, after.st_size)


@pytest.mark.parametrize("mode", [0o644, 0o640, 0o604, 0o660])
def test_a_token_file_open_to_others_is_refused(tmp_path, caplog, mode):
    path = tmp_path / NOTE_TOKEN_FILE
    path.write_text("x" * 43)
    os.chmod(path, mode)
    assert ensure_note_token(tmp_path) is None
    assert "confidential notes off" in caplog.text and "x" * 43 not in caplog.text
    assert path.read_text() == "x" * 43 and stat.S_IMODE(path.stat().st_mode) == mode  # left as it was


def test_a_symlinked_or_bad_token_file_is_refused(tmp_path, caplog):
    target = tmp_path / "elsewhere"
    target.write_text("y" * 43)
    os.chmod(target, 0o600)
    (tmp_path / NOTE_TOKEN_FILE).symlink_to(target)
    assert ensure_note_token(tmp_path) is None
    assert "symbolic link" in caplog.text and "y" * 43 not in caplog.text
    (tmp_path / NOTE_TOKEN_FILE).unlink()
    (tmp_path / NOTE_TOKEN_FILE).mkdir()
    assert ensure_note_token(tmp_path) is None
    (tmp_path / NOTE_TOKEN_FILE).rmdir()
    for content in ("short", "with space in it 0123456789012345678901234", ""):
        path = tmp_path / NOTE_TOKEN_FILE
        path.write_text(content)
        os.chmod(path, 0o600)
        assert ensure_note_token(tmp_path) is None
        path.unlink()


def test_serve_creates_the_token_and_logs_without_it(tmp_path, monkeypatch, caplog):
    from personal_agent import server as server_module

    caplog.set_level(logging.INFO)
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)  # serve installs its own; restore after the test
    monkeypatch.setattr(threading, "excepthook", threading.excepthook)
    started = {}

    class Done:  # serve_forever returns at once, so serve() runs its whole start and stop
        def serve_forever(self):
            pass

        def server_close(self):
            pass

    def fake_make_server(agent):
        started["agent"] = agent
        return Done()

    monkeypatch.setattr(server_module, "make_server", fake_make_server)
    server_module.serve(make_config(tmp_path))  # PA_PUBLIC_APPROVAL_URL plus PA_APPROVAL_PIN, nothing else
    token = started["agent"].note_token
    assert token == (tmp_path / "state" / NOTE_TOKEN_FILE).read_text()
    assert "confidential notes on" in caplog.text and token not in caplog.text


# --- store and config details ----------------------------------------------------


def test_store_repr_and_note_repr_hide_secrets():
    store = NoteStore(PUBLIC, APIN)
    note = store.add("t", "info", "a", "the secret text")
    assert "secret" not in repr(note) and note.id not in repr(note) and note.csrf not in repr(note)
    assert repr(store) == "NoteStore(1 notes)"
    assert store.ready and not NoteStore(None, APIN).ready and not NoteStore(PUBLIC, None).ready
    assert store.link(note) == f"{PUBLIC}/note/{note.id}"


def test_public_url_with_only_a_pin_is_a_valid_serve_config(tmp_path):
    base = Config(state_dir=tmp_path / "state", status_dir=tmp_path / "sessions", port=0)
    dataclasses.replace(base, public_approval_url=PUBLIC, approval_pin=APIN).validate_for_serve()
    with pytest.raises(ConfigError, match="PA_PUBLIC_APPROVAL_URL needs"):
        dataclasses.replace(base, public_approval_url=PUBLIC).validate_for_serve()
    with pytest.raises(ConfigError, match="PA_APPROVAL_PIN"):
        dataclasses.replace(base, public_approval_url=PUBLIC, approval_pin="12").validate_for_serve()


def test_levels_are_the_five_agreed_ones():
    assert confidential.LEVELS == ("notfall", "sofort", "bald", "leise", "info")
