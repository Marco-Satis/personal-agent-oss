"""L1-3: accounts, sign-in, sessions, CSRF and lockouts of the web app (design gate G4)."""

import base64
import json
import os
import stat
import threading
import time
import urllib.error
import urllib.request

import pytest

from personal_agent.cli import main
from personal_agent.config import Config
from personal_agent.server import Agent
from personal_agent.telephony import FakeProvider
from personal_agent.web import auth
from personal_agent.web.auth import (
    PENDING_COOKIE, SESSION_COOKIE, Accounts, AuthError, Lockout, Pending, Sessions, check_password_rules,
    csrf_token, hash_password, match_totp, totp_code, totp_step, verify_password, web_dir,
)
from personal_agent.web.listener import make_web_server, parse_cookies

ORIGIN = "https://agent.example.org:8788"
PASSWORD = "correct horse battery"  # pragma: allowlist secret
DEFAULT_N = auth.SCRYPT_N  # read before the fixture lowers it


@pytest.fixture(autouse=True)
def fast_scrypt(monkeypatch):
    monkeypatch.setattr(auth, "SCRYPT_N", 2 ** 10)  # the real cost (2^17) is pinned in its own test


class Clock:
    def __init__(self, now=1_795_500_000.0):
        self.now = now

    def __call__(self):
        return self.now


# --- passwords, TOTP, recovery codes --------------------------------------------------------------------


def test_scrypt_parameters_of_the_design_gate():
    assert (DEFAULT_N, auth.SCRYPT_R, auth.SCRYPT_P, auth.SCRYPT_MAXMEM) == (2 ** 17, 8, 1, 256 * 1024 * 1024)


def test_passwords_hash_and_verify_without_telling_unknown_accounts_apart():
    stored = hash_password(PASSWORD)
    assert stored.startswith("scrypt$1024$8$1$") and PASSWORD not in stored
    assert verify_password(PASSWORD, stored) and not verify_password(PASSWORD + "x", stored)
    assert not verify_password(PASSWORD, None)  # unknown account: a dummy hash is still computed
    assert not verify_password(PASSWORD, "scrypt$999999999$8$1$AA$AA")  # cost outside the allowed range
    assert not verify_password(None, stored) and not verify_password(PASSWORD, "garbage")
    with pytest.raises(AuthError):
        check_password_rules("short")


SECRET = base64.b32encode(b"12345678901234567890").decode()  # RFC 6238 appendix B, SHA-1


@pytest.mark.parametrize("unix,code", [(59, "287082"), (1111111109, "081804"), (1234567890, "005924"),
                                       (2000000000, "279037")])
def test_totp_matches_the_rfc_6238_vectors(unix, code):
    assert totp_code(SECRET, totp_step(unix)) == code


def test_totp_allows_one_step_of_drift_and_each_step_once():
    now = 1_795_500_000.0
    step = totp_step(now)
    assert match_totp(SECRET, totp_code(SECRET, step - 1), now, -1) == step - 1
    assert match_totp(SECRET, totp_code(SECRET, step + 1), now, -1) == step + 1
    assert match_totp(SECRET, totp_code(SECRET, step - 2), now, -1) is None
    assert match_totp(SECRET, totp_code(SECRET, step), now, step) is None  # used already
    assert match_totp(SECRET, " ".join(totp_code(SECRET, step)), now, -1) == step  # "1 2 3 4 5 6" still fine
    for bad in ("12345", "abcdef", 123456, None, "1234567"):
        assert match_totp(SECRET, bad, now, -1) is None


# --- accounts ------------------------------------------------------------------------------------------


def test_setup_link_works_once_and_expires(tmp_path, monkeypatch):
    monkeypatch.setattr(auth, "SECOND_OWNER_READY", True)  # this test is about owners(), not about the block
    clock = Clock()
    accounts = Accounts(tmp_path, clock)
    token = accounts.start_setup("marco")
    assert accounts.setup_user(token) == "marco" and accounts.setup_user(token + "x") is None
    with pytest.raises(AuthError, match="exists"):
        accounts.start_setup("marco")
    with pytest.raises(AuthError):
        accounts.start_setup("Marco Satis")
    secret = auth.new_totp_secret()
    with pytest.raises(AuthError, match="code"):
        accounts.finish_setup(token, PASSWORD, secret, "000000")
    with pytest.raises(AuthError, match="password"):
        accounts.finish_setup(token, "short", secret, totp_code(secret, totp_step(clock.now)))
    user, codes = accounts.finish_setup(token, PASSWORD, secret, totp_code(secret, totp_step(clock.now)))
    assert user == "marco" and len(codes) == 10 and len(set(codes)) == 10
    assert accounts.setup_user(token) is None  # used
    late = accounts.start_setup("anna", reset=False)
    clock.now += 15 * 60 + 1
    assert accounts.setup_user(late) is None  # expired
    assert accounts.people() == [("anna", "owner", False, False, 0), ("marco", "owner", True, True, 10)]
    assert accounts.owners() == 1  # anna has not finished her setup: she cannot sign in, so she does not count


def test_a_second_owner_is_refused_until_the_two_person_chain_exists(tmp_path, monkeypatch):
    accounts = Accounts(tmp_path, Clock())
    accounts.start_setup("marco")  # created, not set up: it blocks a second owner as well
    with pytest.raises(AuthError, match="second owner"):
        accounts.start_setup("anna")  # the default role is owner
    with pytest.raises(AuthError, match="second owner"):
        accounts.start_setup("anna", "owner")
    assert [row[0] for row in accounts.people()] == ["marco"]  # nothing was written
    accounts.start_setup("anna", auth.Role.OFFICE)  # other roles are not affected
    accounts.start_setup("tablet", auth.Role.DEVICE)
    accounts.start_setup("marco", reset=True)  # a reset keeps the single owner
    assert [row[0] for row in accounts.people()] == ["anna", "marco", "tablet"]
    monkeypatch.setattr(auth, "SECOND_OWNER_READY", True)
    accounts.start_setup("lena", auth.Role.OWNER)  # the switch is the one place Part B lifts
    assert dict((row[0], row[1]) for row in accounts.people())["lena"] == "owner"


@pytest.mark.parametrize("name", ["me", "shared", "system"])
def test_ids_with_a_meaning_of_their_own_are_no_accounts(tmp_path, name):
    accounts = Accounts(tmp_path, Clock())
    with pytest.raises(AuthError, match="reserved"):
        accounts.start_setup(name, auth.Role.EMPLOYEE)
    assert accounts.people() == []


def test_an_existing_account_with_a_reserved_id_can_still_be_reset(tmp_path):
    accounts = Accounts(tmp_path, Clock())
    accounts.start_setup("anna", auth.Role.EMPLOYEE)
    accounts.file.update(lambda data: data["users"].update(me=data["users"].pop("anna")))
    assert accounts.setup_user(accounts.start_setup("me", reset=True)) == "me"


def test_totp_and_recovery_codes_work_once(tmp_path):
    clock = Clock()
    accounts = Accounts(tmp_path, clock)
    secret = auth.new_totp_secret()
    _, codes = accounts.finish_setup(accounts.start_setup("marco"), PASSWORD, secret,
                                     totp_code(secret, totp_step(clock.now)))
    assert not accounts.use_totp("marco", totp_code(secret, totp_step(clock.now)))  # the setup used this step
    assert accounts.use_totp("marco", totp_code(secret, totp_step(clock.now) + 1))
    assert not accounts.use_totp("marco", totp_code(secret, totp_step(clock.now) + 1))
    assert accounts.use_recovery("marco", codes[0].upper().replace("-", " ")) == 9
    assert accounts.use_recovery("marco", codes[0]) is None
    assert accounts.use_recovery("nobody", codes[1]) is None and accounts.use_recovery("marco", "x") is None


def test_reset_clears_every_factor(tmp_path):
    clock = Clock()
    accounts = Accounts(tmp_path, clock)
    secret = auth.new_totp_secret()
    accounts.finish_setup(accounts.start_setup("marco", "office"), PASSWORD, secret,
                          totp_code(secret, totp_step(clock.now)))
    with pytest.raises(AuthError, match="no such"):
        accounts.start_setup("anna", reset=True)
    accounts.start_setup("marco", reset=True)
    assert accounts.people() == [("marco", "office", False, False, 0)]  # role kept, factors gone


def test_files_are_private_and_hold_no_plain_secret(tmp_path):
    clock = Clock()
    accounts, sessions = Accounts(tmp_path, clock), Sessions(tmp_path, clock)
    secret = auth.new_totp_secret()
    token = accounts.start_setup("marco")
    _, codes = accounts.finish_setup(token, PASSWORD, secret, totp_code(secret, totp_step(clock.now)))
    session = sessions.create("marco")
    directory = web_dir(tmp_path)
    assert stat.S_IMODE(os.stat(directory).st_mode) == 0o700
    raw = ""
    for name in ("users.json", "sessions.json"):
        assert stat.S_IMODE(os.stat(directory / name).st_mode) == 0o600
        raw += (directory / name).read_text()
    for plain in (PASSWORD, token, session, codes[0], codes[0].replace("-", "")):
        assert plain not in raw


# --- sessions, pending, lockouts -----------------------------------------------------------------------


def test_sessions_expire_idle_and_absolute_and_end_everywhere(tmp_path):
    clock = Clock()
    sessions = Sessions(tmp_path, clock)
    a, b = sessions.create("marco"), sessions.create("marco")
    assert sessions.user(a) == "marco" and sessions.user("x" * 43) is None and sessions.user(None) is None
    clock.now += 11 * 3600
    assert sessions.user(a) == "marco"  # touched: idle starts again
    clock.now += 11 * 3600
    assert sessions.user(a) == "marco" and sessions.user(b) is None  # b idled out after 12 h
    for _ in range(13):  # 22 h + 13 x 11 h = 165 h: still inside 7 days, always touched in time
        clock.now += 11 * 3600
        assert sessions.user(a) == "marco"
    clock.now += 11 * 3600
    assert sessions.user(a) is None  # 176 h: never longer than 7 days
    c, d = sessions.create("marco"), sessions.create("anna")
    assert sessions.end_all("marco") == 1 and sessions.user(c) is None and sessions.user(d) == "anna"
    sessions.end(d)
    assert sessions.user(d) is None


def test_csrf_token_belongs_to_its_session():
    assert csrf_token("a" * 43) == csrf_token("a" * 43) != csrf_token("b" * 43)


def test_pending_tokens_expire_and_are_taken_once():
    clock = Clock()
    pending = Pending(ttl_s=300, clock=clock)
    token = pending.put("marco")
    assert pending.get(token) == "marco" and pending.get(token, take=True) == "marco" and pending.get(token) is None
    late = pending.put("marco")
    clock.now += 301
    assert pending.get(late) is None


def test_lockout_waits_grow_after_five_failures_and_only_brakes_an_account():
    clock = Clock()
    lockout = Lockout(clock)
    for _ in range(5):
        assert lockout.attempt("marco", "100.64.0.1") == 0  # counted at once (review N3)
    assert lockout.attempt("marco", "100.64.0.1") == 60   # the sixth try waits a minute
    assert lockout.attempt("marco", "100.64.0.2") == 0    # another address is not affected
    clock.now += 60
    assert lockout.attempt("marco", "100.64.0.1") == 0
    assert lockout.wait_s("marco", "100.64.0.1") == 120
    lockout.success("marco", "100.64.0.1")
    assert lockout.wait_s("marco", "100.64.0.1") == 0
    for i in range(14):  # 6 counted + 14 = 20 failures within the hour (success took one back)
        assert lockout.attempt("marco", f"100.64.1.{i}") == 0
    assert lockout.wait_s("marco", "100.64.9.9") == 60    # a brake: one try a minute, never an hour (review M3)
    assert lockout.wait_s("marco", "100.64.9.9", known_device=True) == 0  # a device that signed in before
    clock.now += 60
    assert lockout.attempt("marco", "100.64.9.9") == 0


def test_one_address_is_braked_over_all_accounts():
    clock = Clock()
    lockout = Lockout(clock)
    for i in range(30):
        assert lockout.attempt(f"user{i}", "100.64.0.7") == 0
    assert lockout.attempt("user99", "100.64.0.7") == 60  # rotating names does not help (review N2)
    assert lockout.attempt("user99", "100.64.0.8") == 0


def test_ipv6_addresses_count_per_64():
    assert auth.address_key("2001:db8:1:2:aaaa::1") == auth.address_key("2001:db8:1:2:bbbb::9") == "2001:db8:1:2::/64"
    assert auth.address_key("100.64.0.1") == "100.64.0.1" and auth.address_key("?") == "?"


def test_known_device_cookie_is_made_by_this_server_only(tmp_path):
    key = auth.server_key(tmp_path)
    assert auth.server_key(tmp_path) == key and len(key) == 32
    assert stat.S_IMODE(os.stat(web_dir(tmp_path) / "server_key.json").st_mode) == 0o600
    token = auth.device_token(key, "marco")
    assert auth.device_user(key, token) == "marco"
    assert auth.device_user(key, "anna" + token[5:]) is None
    assert auth.device_user(b"x" * 32, token) is None and auth.device_user(key, None) is None


def test_an_unreadable_accounts_file_is_never_overwritten(tmp_path):
    clock = Clock()
    accounts = Accounts(tmp_path, clock)
    secret = auth.new_totp_secret()
    accounts.finish_setup(accounts.start_setup("marco"), PASSWORD, secret, totp_code(secret, totp_step(clock.now)))
    path = web_dir(tmp_path) / "users.json"
    good = path.read_text()
    path.write_text("{damaged")
    assert accounts.get("marco") is not None  # reads fall back to the last good copy
    with pytest.raises(OSError, match="refusing"):
        accounts.use_totp("marco", "123456")
    assert path.read_text() == "{damaged"     # left for a human to look at, not replaced by an empty file
    path.write_text(good)
    os.chmod(path, 0o600)


def test_a_wrong_code_writes_nothing(tmp_path):
    clock = Clock()
    accounts = Accounts(tmp_path, clock)
    secret = auth.new_totp_secret()
    accounts.finish_setup(accounts.start_setup("marco"), PASSWORD, secret, totp_code(secret, totp_step(clock.now)))
    path = web_dir(tmp_path) / "users.json"
    before = (path.read_text(), os.stat(path).st_mtime_ns)
    assert not accounts.use_totp("marco", "000000") and accounts.use_recovery("marco", "aaaa-bbbb-cccc") is None
    assert (path.read_text(), os.stat(path).st_mtime_ns) == before


def test_a_confirmation_lasts_five_minutes(tmp_path):
    clock = Clock()
    sessions = Sessions(tmp_path, clock)
    token = sessions.create("marco")
    assert sessions.confirmed(token)  # signing in is a fresh second factor
    clock.now += 301
    assert not sessions.confirmed(token) and sessions.user(token) == "marco"
    sessions.confirm(token)
    assert sessions.confirmed(token) and not sessions.confirmed("x" * 43)


def test_surrogates_and_odd_tokens_are_refused_not_crashing(tmp_path):
    accounts = Accounts(tmp_path, Clock())
    assert accounts.setup_user("\ud800" * 30) is None and accounts.setup_user("a b" * 10) is None
    with pytest.raises(AuthError):
        check_password_rules("password-\ud800-long")
    assert not verify_password("x\ud800" * 5, hash_password(PASSWORD))


def test_password_checks_never_queue_without_end(monkeypatch):
    monkeypatch.setattr(auth, "_SCRYPT_SLOTS", threading.BoundedSemaphore(1))
    monkeypatch.setattr(auth, "SCRYPT_WAIT_S", 0.05)
    auth._SCRYPT_SLOTS.acquire()
    try:
        with pytest.raises(auth.Busy):
            hash_password(PASSWORD)
    finally:
        auth._SCRYPT_SLOTS.release()


# --- over HTTP -----------------------------------------------------------------------------------------


@pytest.fixture
def web(tmp_path):
    config = Config(state_dir=tmp_path / "state", status_dir=tmp_path / "sessions", port=0, web_port=0,
                    web_enabled=True, web_origin=ORIGIN)
    agent = Agent(config, provider=FakeProvider())
    server = make_web_server(agent)
    threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
    yield server, f"http://127.0.0.1:{server.server_address[1]}", config
    server.shutdown()
    server.server_close()


def call(url, method="GET", payload=None, headers=None, origin=ORIGIN):
    data = json.dumps(payload).encode() if payload is not None else None
    head = {"Content-Type": "application/json", **({"Origin": origin} if origin else {}), **(headers or {})}
    req = urllib.request.Request(url, data=data, method=method, headers=head)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.headers, json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        return e.code, e.headers, json.loads(e.read().decode() or "{}")


def jar(headers):
    """Set-Cookie headers -> Cookie header value (only cookies with a value)."""
    cookies = {}
    for line in headers.get_all("Set-Cookie") or []:
        name, _, rest = line.partition("=")
        value = rest.split(";", 1)[0]
        cookies[name] = value
    return "; ".join(f"{k}={v}" for k, v in cookies.items() if v)


def set_up(base, config, user="marco"):
    token = Accounts(config.state_dir).start_setup(user)
    code, _, begin = call(base + "/api/setup/begin", "POST", {"token": token})
    assert code == 200 and begin["user"] == user and begin["otpauth_uri"].startswith("otpauth://totp/")
    secret = begin["totp_secret"]
    code, headers, done = call(base + "/api/setup/finish", "POST",
                               {"token": token, "password": PASSWORD, "code": totp_code(secret, totp_step(time.time()))})
    assert code == 200 and len(done["recovery_codes"]) == 10
    return token, secret, done, headers


def test_setup_link_signs_in_and_the_cookie_is_strict(web):
    _, base, config = web
    token, _, done, headers = set_up(base, config)
    line = [c for c in headers.get_all("Set-Cookie") if c.startswith(SESSION_COOKIE + "=")][0]
    for flag in ("Path=/", "Secure", "HttpOnly", "SameSite=Strict", "Max-Age=604800"):
        assert flag in line
    cookie = jar(headers)
    device = parse_cookies(cookie)[auth.DEVICE_COOKIE]  # the browser of the setup is a known device from now on
    assert auth.device_user(auth.server_key(config.state_dir), device) == "marco"
    code, _, state = call(base + "/api/session", headers={"Cookie": cookie})
    assert state == {"authenticated": True, "user": "marco", "role": "owner", "csrf": done["csrf"]}
    assert call(base + "/api/setup/begin", "POST", {"token": token})[0] == 401  # the link works once
    session_token = parse_cookies(cookie)[SESSION_COOKIE]
    assert session_token not in (web_dir(config.state_dir) / "sessions.json").read_text()


def test_session_routes_need_the_cookie_and_changes_need_csrf_and_origin(web):
    _, base, config = web
    _, _, done, headers = set_up(base, config)
    cookie = jar(headers)
    assert call(base + "/api/today", headers={"Cookie": cookie})[0] == 200  # signed in (L1-5)
    assert call(base + "/api/today")[0] == 401
    assert call(base + "/api/logout", "POST", {}, {"Cookie": cookie})[0] == 403  # no CSRF token
    csrf = {"Cookie": cookie, "X-CSRF-Token": done["csrf"]}
    assert call(base + "/api/logout", "POST", {}, csrf, origin="https://evil.example")[0] == 403
    assert call(base + "/api/logout", "POST", {}, csrf, origin=None)[0] == 403
    assert call(base + "/api/logout", "POST", {}, {**csrf, "Sec-Fetch-Site": "cross-site"})[0] == 403
    assert call(base + "/api/logout", "POST", {}, {**csrf, "X-CSRF-Token": "é" * 10})[0] == 403
    code, headers, _ = call(base + "/api/logout", "POST", {}, csrf)
    assert code == 200 and headers["Clear-Site-Data"] == '"cache", "storage"'
    assert call(base + "/api/session", headers={"Cookie": cookie})[2] == {"authenticated": False}


def test_password_then_authenticator_and_each_code_once(web):
    _, base, config = web
    _, secret, _, _ = set_up(base, config)
    assert call(base + "/api/login/password", "POST", {"user": "marco", "password": "wrong password!"})[0] == 401  # pragma: allowlist secret
    assert call(base + "/api/login/password", "POST", {"user": "nobody", "password": PASSWORD})[0] == 401
    code, headers, body = call(base + "/api/login/password", "POST", {"user": "marco", "password": PASSWORD})
    assert code == 200 and body == {"next": "totp"}
    pending = jar(headers)
    assert PENDING_COOKIE in pending and SESSION_COOKIE not in pending
    used = totp_code(secret, Accounts(config.state_dir).get("marco")["totp"]["last_step"])  # the step of the setup
    assert call(base + "/api/login/totp", "POST", {"code": used}, {"Cookie": pending})[0] == 401
    assert call(base + "/api/login/totp", "POST", {"code": "123456"})[0] == 401  # no pending cookie
    fresh = totp_code(secret, totp_step(time.time()) + 1)
    code, headers, body = call(base + "/api/login/totp", "POST", {"code": fresh}, {"Cookie": pending})
    assert code == 200 and body["authenticated"] and SESSION_COOKIE in jar(headers)
    assert call(base + "/api/login/totp", "POST", {"code": fresh}, {"Cookie": pending})[0] == 401  # pending used up


def test_recovery_code_replaces_the_authenticator_once(web):
    _, base, config = web
    _, _, done, _ = set_up(base, config)
    recovery = done["recovery_codes"][0]
    for expected in (200, 401):
        _, headers, _ = call(base + "/api/login/password", "POST", {"user": "marco", "password": PASSWORD})
        assert call(base + "/api/recovery", "POST", {"code": recovery}, {"Cookie": jar(headers)})[0] == expected


def test_sixth_wrong_password_waits(web):
    _, base, config = web
    set_up(base, config)
    for _ in range(5):
        assert call(base + "/api/login/password", "POST", {"user": "marco", "password": "x" * 12})[0] == 401
    code, headers, body = call(base + "/api/login/password", "POST", {"user": "marco", "password": PASSWORD})
    assert code == 429 and headers["Retry-After"] == "60" and body["retry_after"] == 60


def test_sign_in_needs_json_from_the_app_itself(web):
    _, base, config = web
    set_up(base, config)
    req = urllib.request.Request(base + "/api/login/password", data=b"user=marco&password=x", method="POST",
                                 headers={"Origin": ORIGIN, "Content-Type": "application/x-www-form-urlencoded"})
    with pytest.raises(urllib.error.HTTPError) as err:
        urllib.request.urlopen(req, timeout=5)
    assert err.value.code == 400
    assert call(base + "/api/login/password", "POST", {"user": "marco", "password": PASSWORD},
                origin="https://evil.example")[0] == 403


def test_logout_everywhere_ends_every_session_of_the_person(web):
    _, base, config = web
    _, secret, done, headers = set_up(base, config)
    first = jar(headers)
    _, h, _ = call(base + "/api/login/password", "POST", {"user": "marco", "password": PASSWORD})
    _, h2, body = call(base + "/api/login/totp", "POST", {"code": totp_code(secret, totp_step(time.time()) + 1)},
                       {"Cookie": jar(h)})
    second = jar(h2)
    code, _, result = call(base + "/api/logout-all", "POST", {}, {"Cookie": second, "X-CSRF-Token": body["csrf"]})
    assert code == 200 and result["ended"] == 2
    assert call(base + "/api/today", headers={"Cookie": first})[0] == 401


def test_setup_with_a_wrong_or_expired_link(web):
    _, base, config = web
    assert call(base + "/api/setup/begin", "POST", {"token": "x" * 43})[0] == 401
    token = Accounts(config.state_dir).start_setup("marco")
    assert call(base + "/api/setup/finish", "POST", {"token": token, "password": PASSWORD, "code": "123456"})[0] == 409
    _, _, begin = call(base + "/api/setup/begin", "POST", {"token": token})
    code, _, body = call(base + "/api/setup/finish", "POST", {"token": token, "password": "short", "code": "000000"})
    assert code == 400 and "password" in body["error"]


# --- CLI -----------------------------------------------------------------------------------------------


def test_cli_prints_a_one_time_link_and_lists_without_secrets(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PA_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("PA_WEB_ORIGIN", ORIGIN)
    assert main(["web", "users"]) == 0 and "no accounts" in capsys.readouterr().out
    assert main(["web", "init", "marco"]) == 0
    out = capsys.readouterr().out
    link = [line for line in out.splitlines() if line.startswith(ORIGIN + "/app/#setup=")][0]
    assert Accounts(tmp_path / "state").setup_user(link.split("=", 1)[1]) == "marco"
    assert main(["web", "init", "marco"]) == 1
    assert main(["web", "users"]) == 0 and "setup pending" in capsys.readouterr().out
    assert main(["web", "reset", "marco"]) == 0 and "0 session(s) ended" in capsys.readouterr().out


@pytest.fixture
def cli_state(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PA_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("PA_WEB_ORIGIN", ORIGIN)
    return tmp_path / "state"


def test_cli_users_names_a_damaged_accounts_file(cli_state, capsys):
    assert main(["web", "init", "anna"]) == 0
    capsys.readouterr()
    (cli_state / "web" / "users.json").write_text("{broken")
    assert main(["web", "users"]) == 1
    out = capsys.readouterr()
    assert "no accounts" not in out.out and "users.json" in out.err and "unknown" in out.err


def test_cli_users_lists_the_last_good_copy_of_a_damaged_file(cli_state, capsys):
    assert main(["web", "init", "anna"]) == 0
    assert main(["web", "reset", "anna"]) == 0  # the second write keeps the first as .last-good
    capsys.readouterr()
    (cli_state / "web" / "users.json").write_text("{broken")
    assert main(["web", "users"]) == 1
    out = capsys.readouterr()
    assert "anna" in out.out and "last good copy" in out.err


def test_cli_reset_changes_nothing_when_the_sessions_cannot_be_ended(cli_state, capsys):
    assert main(["web", "init", "anna"]) == 0
    before = (cli_state / "web" / "users.json").read_bytes()
    sessions = cli_state / "web" / "sessions.json"
    sessions.write_text("{broken")
    sessions.chmod(0o600)
    capsys.readouterr()
    assert main(["web", "reset", "anna"]) == 1
    out = capsys.readouterr()
    assert "sessions.json" in out.err and "cleared" not in out.out and "#setup=" not in out.out
    assert (cli_state / "web" / "users.json").read_bytes() == before


def test_cli_reset_still_shows_the_link_when_only_the_second_end_of_the_sessions_fails(cli_state, capsys, monkeypatch):
    """The factors are cleared by then: without the link the person would be locked out."""
    assert main(["web", "init", "anna"]) == 0
    capsys.readouterr()
    real, calls = Sessions.end_all, []

    def end_all(self, user):
        calls.append(user)
        if len(calls) == 2:
            raise OSError("disk full")
        return real(self, user)

    monkeypatch.setattr(Sessions, "end_all", end_all)
    assert main(["web", "reset", "anna"]) == 1
    out = capsys.readouterr()
    link = [line for line in out.out.splitlines() if line.startswith(ORIGIN + "/app/#setup=")][0]
    assert Accounts(cli_state).setup_user(link.split("=", 1)[1]) == "anna"
    assert "disk full" in out.err and "may still be signed in" in out.err


def test_cli_reset_takes_no_role_and_keeps_the_one_of_the_account(cli_state, capsys):
    assert main(["web", "init", "anna", "--role", "office"]) == 0
    with pytest.raises(SystemExit) as refused:
        main(["web", "reset", "anna", "--role", "owner"])
    assert refused.value.code == 2
    assert main(["web", "reset", "anna"]) == 0
    assert Accounts(cli_state).get("anna")["role"] == "office"
    assert main(["web", "reset", "ben"]) == 1 and "no such account" in capsys.readouterr().err


def test_confirm_routes_need_a_fresh_factor_and_api_confirm_gives_one(web):
    server, base, config = web
    _, secret, done, headers = set_up(base, config)
    cookie = jar(headers)
    auth_headers = {"Cookie": cookie, "X-CSRF-Token": done["csrf"]}
    assert call(base + "/api/totp", "POST", {}, auth_headers)[0] == 501  # confirmed right after signing in
    sessions = server.RequestHandlerClass.web.sessions
    token = parse_cookies(cookie)[SESSION_COOKIE]
    sessions.file.update(lambda data: data["sessions"][auth._sha256(token)].update(confirmed_until=0))
    code, _, body = call(base + "/api/totp", "POST", {}, auth_headers)
    assert code == 403 and body == {"error": "confirm required"}  # fail closed (review M4)
    assert call(base + "/api/confirm", "POST", {"code": "000000"}, auth_headers)[0] == 401
    fresh = totp_code(secret, totp_step(time.time()) + 1)
    assert call(base + "/api/confirm", "POST", {"code": fresh}, auth_headers)[2] == {"confirmed": True}
    assert call(base + "/api/totp", "POST", {}, auth_headers)[0] == 501


def test_sign_in_sets_a_known_device_cookie_that_skips_the_account_brake(web):
    server, base, config = web
    _, secret, _, _ = set_up(base, config)
    _, h, _ = call(base + "/api/login/password", "POST", {"user": "marco", "password": PASSWORD})
    _, h2, _ = call(base + "/api/login/totp", "POST", {"code": totp_code(secret, totp_step(time.time()) + 1)},
                    {"Cookie": jar(h)})
    line = [c for c in h2.get_all("Set-Cookie") if c.startswith(auth.DEVICE_COOKIE + "=")][0]
    assert "HttpOnly" in line and "Max-Age=31536000" in line
    device = jar(h2).split("; ")
    device = [c for c in device if c.startswith(auth.DEVICE_COOKIE)][0]
    lockout = server.RequestHandlerClass.web.lockout
    for i in range(20):  # someone else guesses from 20 addresses: the account is braked
        lockout.attempt("marco", f"100.64.5.{i}")
    assert call(base + "/api/login/password", "POST", {"user": "marco", "password": PASSWORD})[0] == 429
    code, _, body = call(base + "/api/login/password", "POST", {"user": "marco", "password": PASSWORD},
                         {"Cookie": device})
    assert code == 200 and body == {"next": "totp"}  # the owner's own device is not slowed (review M3)


def test_a_flood_of_password_checks_gets_503_not_a_queue(web, monkeypatch):
    _, base, config = web
    set_up(base, config)
    monkeypatch.setattr(auth, "_SCRYPT_SLOTS", threading.BoundedSemaphore(1))
    monkeypatch.setattr(auth, "SCRYPT_WAIT_S", 0.05)
    auth._SCRYPT_SLOTS.acquire()
    try:
        code, headers, _ = call(base + "/api/login/password", "POST", {"user": "marco", "password": PASSWORD})
        assert code == 503 and headers["Retry-After"] == "2"
    finally:
        auth._SCRYPT_SLOTS.release()


def test_setup_begin_link_carries_exactly_the_shown_key_and_is_stable(web):
    _, base, config = web
    token = Accounts(config.state_dir).start_setup("marco")
    _, _, first = call(base + "/api/setup/begin", "POST", {"token": token})
    _, _, again = call(base + "/api/setup/begin", "POST", {"token": token})
    assert first["totp_secret"] == again["totp_secret"]  # a reload shows the same key, the app stays valid
    uri = first["otpauth_uri"]
    assert uri.startswith("otpauth://totp/") and f"secret={first['totp_secret']}" in uri
    assert not any(c in uri for c in " \"'<>")  # the page only links it when it matches this shape


# --- W-M2: a daily cap of wrong second-factor codes per account (MB425, 9d) ----------------------------------------


def _locked_state(config, user="marco"):
    return json.loads((web_dir(config.state_dir) / "users.json").read_text())["users"][user].get("code_fails")


def test_fifty_wrong_codes_lock_the_account_and_a_restart_does_not_open_it(tmp_path):
    clock = Clock()
    accounts = Accounts(tmp_path, clock)
    secret = auth.new_totp_secret()
    _, codes = accounts.finish_setup(accounts.start_setup("marco"), PASSWORD, secret,
                                     totp_code(secret, totp_step(clock.now)))
    assert auth.CODE_FAILS_PER_DAY == 50 and auth.CODE_LOCK_S == 24 * 3600
    for n in range(49):
        assert accounts.note_wrong_code("marco") is False, n
        clock.now += 60
    assert not accounts.code_locked("marco")
    assert accounts.note_wrong_code("marco") is True  # the 50th
    assert accounts.code_locked("marco") and Accounts(tmp_path, clock).code_locked("marco")  # saved, survives a restart
    assert accounts.note_wrong_code("marco") is False  # nothing more is counted while the lock holds
    assert _locked_state(type("C", (), {"state_dir": tmp_path})())["count"] == 50
    clock.now += 12 * 3600  # half a day later it is still locked, whatever the clock says inside the day
    assert accounts.code_locked("marco")
    raw = (web_dir(tmp_path) / "users.json").read_text()
    assert "000000" not in raw and codes[0] not in raw  # the record holds a count and times, never a code


def test_the_lock_ends_with_its_day_and_the_count_with_its_window(tmp_path):
    clock = Clock()
    accounts = Accounts(tmp_path, clock)
    accounts.finish_setup(accounts.start_setup("marco"), PASSWORD, secret := auth.new_totp_secret(),
                          totp_code(secret, totp_step(clock.now)))
    for _ in range(49):
        accounts.note_wrong_code("marco")
    clock.now += auth.CODE_WINDOW_S  # a quiet day: the count starts again, 49 old failures do not add up
    assert accounts.note_wrong_code("marco") is False and not accounts.code_locked("marco")
    for _ in range(48):
        accounts.note_wrong_code("marco")
    assert accounts.note_wrong_code("marco") is True and accounts.code_locked("marco")
    clock.now += auth.CODE_LOCK_S - 1
    assert accounts.code_locked("marco")
    clock.now += 2
    assert not accounts.code_locked("marco")
    assert accounts.note_wrong_code("marco") is False  # a fresh window after the lock


def test_a_right_code_does_not_reset_the_count_and_unknown_accounts_count_nothing(tmp_path):
    clock = Clock()
    accounts = Accounts(tmp_path, clock)
    secret = auth.new_totp_secret()
    accounts.finish_setup(accounts.start_setup("marco"), PASSWORD, secret, totp_code(secret, totp_step(clock.now)))
    for _ in range(49):
        accounts.note_wrong_code("marco")
    assert accounts.use_totp("marco", totp_code(secret, totp_step(clock.now) + 1))  # a real sign-in in between
    assert accounts.note_wrong_code("marco") is True  # still the 50th: guessing cannot restart after a real use
    assert accounts.note_wrong_code("nobody") is False and not accounts.code_locked("nobody")
    assert accounts.note_wrong_code("../x") is False and not accounts.code_locked(None)


def test_clearing_the_lock_forgets_count_and_lock_and_a_damaged_record_stays_locked(tmp_path):
    clock = Clock()
    accounts = Accounts(tmp_path, clock)
    accounts.finish_setup(accounts.start_setup("marco"), PASSWORD, secret := auth.new_totp_secret(),
                          totp_code(secret, totp_step(clock.now)))
    assert accounts.clear_code_lock("marco") is False  # nothing to clear
    for _ in range(50):
        accounts.note_wrong_code("marco")
    assert accounts.clear_code_lock("marco") is True and not accounts.code_locked("marco")
    assert "code_fails" not in accounts.get("marco")
    for _ in range(10):
        accounts.note_wrong_code("marco")
    assert accounts.clear_code_lock("marco") is False and "code_fails" not in accounts.get("marco")  # count only
    accounts.file.update(lambda data: data["users"]["marco"].update(code_fails={"locked_until": "soon"}))
    assert accounts.code_locked("marco") and accounts.note_wrong_code("marco") is False
    assert accounts.clear_code_lock("marco") is True and not accounts.code_locked("marco")
    accounts.start_setup("marco", reset=True)  # the operator's reset starts clean too
    assert not accounts.code_locked("marco")


@pytest.fixture
def small_cap(monkeypatch):
    from personal_agent.web import listener

    monkeypatch.setattr(auth, "CODE_FAILS_PER_DAY", 3)
    monkeypatch.setattr(listener, "CODE_FAILS_PER_DAY", 3)


def _notices(server):
    said = []
    server.RequestHandlerClass.agent.notifier = type("N", (), {"send": lambda self, kind, build, key=None:
                                                               said.append((kind, build(None), key))})()
    return said


def test_wrong_codes_lock_the_sign_in_and_only_a_recovery_code_opens_it(web, small_cap):
    server, base, config = web
    said = _notices(server)
    _, secret, done, _ = set_up(base, config)
    _, headers, _ = call(base + "/api/login/password", "POST", {"user": "marco", "password": PASSWORD})
    pending = jar(headers)
    said.clear()
    for _ in range(3):
        assert call(base + "/api/login/totp", "POST", {"code": "000000"}, {"Cookie": pending})[0] == 401
    locks = [n for n in said if "locked for 24 hours" in n[1]]
    assert len(locks) == 1 and locks[0][0] == "security" and locks[0][2] == "code-lock:marco"
    assert "000000" not in locks[0][1] and "3 wrong codes" in locks[0][1]  # names the account, never a value
    assert _locked_state(config)["count"] == 3 and _locked_state(config)["locked_until"] > time.time()

    right = totp_code(secret, totp_step(time.time()) + 1)
    code, _, body = call(base + "/api/login/totp", "POST", {"code": right}, {"Cookie": pending})
    assert code == 423 and body["error"] == "locked" and "recovery code" in body["detail"]  # right, but refused
    code, headers, _ = call(base + "/api/login/password", "POST", {"user": "marco", "password": PASSWORD})
    assert code == 200  # the password alone neither opens nor blocks the next step
    fresh = jar(headers)
    assert call(base + "/api/login/totp", "POST", {"code": right}, {"Cookie": fresh})[0] == 423
    assert call(base + "/api/recovery", "POST", {"code": "wrong-wrong-wrong"}, {"Cookie": fresh})[0] == 401
    assert _locked_state(config)["count"] == 3  # nothing more counted while locked

    said.clear()
    code, headers, body = call(base + "/api/recovery", "POST", {"code": done["recovery_codes"][0]}, {"Cookie": fresh})
    assert code == 200 and body["authenticated"] and SESSION_COOKIE in jar(headers)
    assert _locked_state(config) is None  # count and lock are gone
    assert any("lock of marco was lifted by recovery code" in n[1] for n in said)
    _, headers, _ = call(base + "/api/login/password", "POST", {"user": "marco", "password": PASSWORD})
    assert call(base + "/api/login/totp", "POST", {"code": right}, {"Cookie": jar(headers)})[0] == 200  # works again


def test_the_confirmation_code_counts_and_is_refused_while_locked(web, small_cap):
    server, base, config = web
    said = _notices(server)
    _, secret, done, headers = set_up(base, config)
    session = {"Cookie": jar(headers), "X-CSRF-Token": done["csrf"]}
    for _ in range(3):
        assert call(base + "/api/confirm", "POST", {"code": "000000"}, session)[0] == 401
    assert any("locked for 24 hours" in n[1] for n in said)
    right = totp_code(secret, totp_step(time.time()) + 1)
    assert call(base + "/api/confirm", "POST", {"code": right}, session)[0] == 423
    assert call(base + "/api/session", headers=session)[2]["authenticated"]  # the session itself stays valid
    assert accounts_locked(config)


def accounts_locked(config, user="marco"):
    return Accounts(config.state_dir).code_locked(user)


def test_nobody_outside_can_lock_an_account_wrong_passwords_never_count(web, small_cap):
    _, base, config = web
    set_up(base, config)
    for _ in range(5):
        assert call(base + "/api/login/password", "POST", {"user": "marco", "password": "x" * 12})[0] == 401
    assert call(base + "/api/login/totp", "POST", {"code": "000000"})[0] == 401  # no pending sign-in: nothing counted
    assert _locked_state(config) is None and not accounts_locked(config)


def test_an_unsaved_count_never_turns_a_wrong_code_into_a_right_one(web, small_cap, monkeypatch):
    server, base, config = web
    set_up(base, config)

    def broken(self, user):
        raise OSError("disk full")

    monkeypatch.setattr(Accounts, "note_wrong_code", broken)
    _, headers, _ = call(base + "/api/login/password", "POST", {"user": "marco", "password": PASSWORD})
    assert call(base + "/api/login/totp", "POST", {"code": "000000"}, {"Cookie": jar(headers)})[0] == 401
