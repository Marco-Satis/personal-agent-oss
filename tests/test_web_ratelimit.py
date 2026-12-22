"""MB621: a sliding-window brake on every writing route of the web listener, per signed-in session."""

import threading

import pytest

from test_web_auth import ORIGIN, call, fast_scrypt, jar, set_up  # noqa: F401 - fast_scrypt is an autouse fixture
from personal_agent.config import Config
from personal_agent.server import Agent
from personal_agent.telephony import FakeProvider
from personal_agent.web import auth
from personal_agent.web.auth import RateLimit
from personal_agent.web.listener import SENSITIVE_WRITES, make_web_server
from personal_agent.web.routes import ROUTES


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


# --- the brake itself ---

def test_the_limit_holds_and_the_window_runs_out():
    clock = Clock()
    rate = RateLimit(clock, general=3, sensitive=2)
    assert [rate.hit("a") for _ in range(3)] == [0, 0, 0]
    wait = rate.hit("a")
    assert wait >= 1
    clock.now += 30
    assert rate.hit("a") > 0  # not yet, and the refused call did not push the end out
    clock.now += 31
    assert rate.hit("a") == 0


def test_the_window_can_be_longer_than_a_minute():
    clock = Clock()
    rate = RateLimit(clock, general=1, window_s=600)
    assert rate.hit("a") == 0
    clock.now += 61
    assert 530 <= rate.hit("a") <= 540
    clock.now += 540
    assert rate.hit("a") == 0


def test_refused_calls_do_not_extend_the_wait():
    clock = Clock()
    rate = RateLimit(clock, general=1, sensitive=1)
    assert rate.hit("a") == 0
    first = rate.hit("a")
    clock.now += 10
    assert rate.hit("a") <= first - 9


def test_the_sensitive_bucket_is_narrower_and_also_counts_in_the_general_one():
    clock = Clock()
    rate = RateLimit(clock, general=5, sensitive=2)
    assert rate.hit("a", True) == 0 and rate.hit("a", True) == 0
    assert rate.hit("a", True) > 0           # the narrow one is full
    assert rate.hit("a") == 0                # the general one has room (2 of 5 used)
    assert [rate.hit("a") for _ in range(2)] == [0, 0]
    assert rate.hit("a") > 0                 # 5 of 5 now: the sensitive calls counted in the general bucket too


def test_sessions_do_not_influence_each_other():
    clock = Clock()
    rate = RateLimit(clock, general=1, sensitive=1)
    assert rate.hit("a") == 0 and rate.hit("a") > 0
    assert rate.hit("b") == 0


def test_memory_is_bounded(monkeypatch):
    monkeypatch.setattr(auth, "MAX_RATE_SESSIONS", 5)
    rate = RateLimit(Clock())
    for n in range(100):
        rate.hit(f"s{n}", True)
    assert len(rate._calls) <= 10


def test_defaults_are_the_named_constants():
    rate = RateLimit()
    assert rate.general == auth.WRITES_PER_MINUTE == 60
    assert rate.sensitive == auth.SENSITIVE_WRITES_PER_MINUTE == 10


def test_threads_never_get_more_than_the_limit():
    rate = RateLimit(Clock(), general=20, sensitive=20)
    results = []

    def work():
        for _ in range(10):
            results.append(rate.hit("a"))

    threads = [threading.Thread(target=work) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count(0) == 20


def test_the_sensitive_routes_exist_in_the_table():
    assert SENSITIVE_WRITES <= {r.name for r in ROUTES}


# --- through the listener ---

@pytest.fixture
def app(tmp_path):
    config = Config(state_dir=tmp_path / "state", status_dir=tmp_path / "sessions", port=0, web_port=0,
                    web_enabled=True, web_origin=ORIGIN)
    server = make_web_server(Agent(config, provider=FakeProvider()))
    threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    _, _, done, headers = set_up(base, config)
    session = {"Cookie": jar(headers), "X-CSRF-Token": done["csrf"]}
    web = server.RequestHandlerClass.web
    yield server, base, session, web
    server.shutdown()
    server.server_close()


def test_writes_over_the_limit_get_429_with_a_fixed_code_and_header(app):
    _, base, session, web = app
    web.rate = RateLimit(general=3, sensitive=2)
    entry_text = "Eigener Eintragstext 4711"
    for _ in range(3):
        assert call(base + "/api/focus", "POST", {"list": "inbox", "text": entry_text}, session)[0] == 200
    code, headers, body = call(base + "/api/focus", "POST", {"list": "inbox", "text": entry_text}, session)
    assert code == 429
    assert set(body) == {"error", "retry_after"} and body["error"] == "rate limited"
    assert 1 <= body["retry_after"] <= 60
    assert str(headers.get("Retry-After")) == str(body["retry_after"])
    assert entry_text not in str(body)


def test_refused_calls_count_too(app):
    _, base, session, web = app
    web.rate = RateLimit(general=2, sensitive=2)
    bad = dict(session, **{"X-CSRF-Token": "wrong"})
    assert call(base + "/api/focus", "POST", {"list": "inbox", "text": "x"}, bad)[0] == 403
    assert call(base + "/api/focus", "POST", {"list": "bad", "text": ""}, session)[0] == 400
    assert call(base + "/api/focus", "POST", {"list": "inbox", "text": "x"}, session)[0] == 429


def test_reads_are_never_limited(app):
    _, base, session, web = app
    web.rate = RateLimit(general=1, sensitive=1)
    for _ in range(15):
        assert call(base + "/api/today", "GET", None, session)[0] == 200
        assert call(base + "/api/settings", "GET", None, session)[0] == 200


def test_settings_write_has_the_narrow_bucket(app):
    _, base, session, web = app
    web.rate = RateLimit(general=50, sensitive=2)
    codes = [call(base + "/api/settings", "PUT", {}, session)[0] for _ in range(3)]
    assert codes[2] == 429 and 429 not in codes[:2]
    assert call(base + "/api/focus", "POST", {"list": "inbox", "text": "x"}, session)[0] == 200  # other routes go on


def test_a_second_session_is_not_slowed_by_the_first(app):
    _, base, session, web = app
    web.rate = RateLimit(general=1, sensitive=1)
    assert call(base + "/api/focus", "POST", {"list": "inbox", "text": "x"}, session)[0] == 200
    assert call(base + "/api/focus", "POST", {"list": "inbox", "text": "x"}, session)[0] == 429
    other = web.sessions.create("marco")
    headers = {"Cookie": f"{auth.SESSION_COOKIE}={other}", "X-CSRF-Token": auth.csrf_token(other)}
    assert call(base + "/api/focus", "POST", {"list": "inbox", "text": "y"}, headers)[0] != 429
