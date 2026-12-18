"""L1-4: passkeys over HTTP - add one in a confirmed session, sign in with it, no replays."""

import hashlib
import json
import time

import pytest

pytest.importorskip("cryptography")

from test_web_auth import ORIGIN, PASSWORD, call, fast_scrypt, jar, set_up, web  # noqa: E402, F401 - fixtures
from test_webauthn import auth_data, enc, es256  # noqa: E402

from personal_agent.web import auth  # noqa: E402
from personal_agent.web.listener import parse_cookies  # noqa: E402
from personal_agent.web.webauthn import FLAG_AT, FLAG_UP, FLAG_UV, b64url  # noqa: E402

CRED = b"credential-of-the-phone"


def signed_in(base, config):
    _, secret, done, headers = set_up(base, config)
    return {"Cookie": jar(headers), "X-CSRF-Token": done["csrf"]}


def add_passkey(base, session, cose):
    code, _, options = call(base + "/api/passkeys/begin", "POST", {}, session)
    assert code == 200
    pk = options["publicKey"]
    assert pk["rp"] == {"id": "agent.example.org", "name": "Personal Agent"}
    assert pk["authenticatorSelection"]["userVerification"] == "required" and pk["attestation"] == "none"
    client = json.dumps({"type": "webauthn.create", "challenge": pk["challenge"], "origin": ORIGIN}).encode()
    att = enc({"fmt": "none", "attStmt": {}, "authData": auth_data(FLAG_UP | FLAG_UV | FLAG_AT, 0, CRED, cose)})
    code, _, body = call(base + "/api/passkeys/finish", "POST",
                         {"clientDataJSON": b64url(client), "attestationObject": b64url(att), "name": "Handy"}, session)
    return code, body, pk["user"]["id"]


def assertion(base, sign, handle, count=1, cred=CRED):
    code, _, options = call(base + "/api/login/passkey/begin", "POST", {})
    assert code == 200 and options["publicKey"]["userVerification"] == "required"
    challenge = options["publicKey"]["challenge"]
    data = auth_data(FLAG_UP | FLAG_UV, count)
    client = json.dumps({"type": "webauthn.get", "challenge": challenge, "origin": ORIGIN}).encode()
    return {"id": b64url(cred), "clientDataJSON": b64url(client), "authenticatorData": b64url(data),
            "signature": b64url(sign(data + hashlib.sha256(client).digest())), "userHandle": handle}


def test_add_a_passkey_then_sign_in_with_it_alone(web):
    _, base, config = web
    session = signed_in(base, config)
    cose, sign = es256()
    code, body, handle = add_passkey(base, session, cose)
    assert code == 200 and body == {"ok": True}
    assert handle != b64url(b"marco")  # the handle is random, not the login id
    listing = call(base + "/api/passkeys", headers=session)[2]["passkeys"]
    assert [k["name"] for k in listing] == ["Handy"]
    response = assertion(base, sign, handle)
    code, headers, body = call(base + "/api/login/passkey/finish", "POST", response)
    assert code == 200 and body["authenticated"] and body["user"] == "marco"
    assert auth.SESSION_COOKIE in jar(headers) and auth.DEVICE_COOKIE in jar(headers)
    assert call(base + "/api/login/passkey/finish", "POST", response)[0] == 401  # the challenge works once


def test_counter_handle_and_unknown_keys_are_checked(web):
    _, base, config = web
    session = signed_in(base, config)
    cose, sign = es256()
    _, _, handle = add_passkey(base, session, cose)
    assert call(base + "/api/login/passkey/finish", "POST", assertion(base, sign, handle, count=5))[0] == 200
    assert call(base + "/api/login/passkey/finish", "POST", assertion(base, sign, handle, count=5))[0] == 401
    assert call(base + "/api/login/passkey/finish", "POST", assertion(base, sign, b64url(b"x" * 16), count=6))[0] == 401
    assert call(base + "/api/login/passkey/finish", "POST", assertion(base, sign, handle, 7, cred=b"other"))[0] == 401
    _, other_sign = es256()
    assert call(base + "/api/login/passkey/finish", "POST", assertion(base, other_sign, handle, count=8))[0] == 401
    for garbage in ({}, {"clientDataJSON": "!!!"}, {"clientDataJSON": b64url(b"[1]")}):
        assert call(base + "/api/login/passkey/finish", "POST", garbage)[0] == 401


def test_adding_needs_a_fresh_begin_in_the_same_session_and_no_duplicates(web):
    server, base, config = web
    session = signed_in(base, config)
    cose, _ = es256()
    client = json.dumps({"type": "webauthn.create", "challenge": b64url(b"\0" * 32), "origin": ORIGIN}).encode()
    att = enc({"fmt": "none", "attStmt": {}, "authData": auth_data(FLAG_UP | FLAG_UV | FLAG_AT, 0, CRED, cose)})
    code, _, _ = call(base + "/api/passkeys/finish", "POST",
                      {"clientDataJSON": b64url(client), "attestationObject": b64url(att)}, session)
    assert code == 409  # no begin in this session
    assert add_passkey(base, session, cose)[0] == 200
    code, body, _ = add_passkey(base, session, cose)
    assert code == 400 and "registered already" in body["error"]
    token = parse_cookies(session["Cookie"])[auth.SESSION_COOKIE]
    sessions = server.RequestHandlerClass.web.sessions
    sessions.file.update(lambda data: data["sessions"][auth._sha256(token)].update(confirmed_until=0))
    assert call(base + "/api/passkeys/begin", "POST", {}, session)[0] == 403  # adding needs a fresh factor


def test_removing_a_passkey_ends_its_sign_ins(web):
    _, base, config = web
    session = signed_in(base, config)
    cose, sign = es256()
    _, _, handle = add_passkey(base, session, cose)
    pid = call(base + "/api/passkeys", headers=session)[2]["passkeys"][0]["id"]
    assert call(base + "/api/passkeys", "DELETE", {"id": "nope"}, session)[0] == 404
    assert call(base + "/api/passkeys", "DELETE", {"id": pid}, session)[0] == 200
    assert call(base + "/api/login/passkey/finish", "POST", assertion(base, sign, handle))[0] == 401


def test_sign_in_challenges_are_braked_per_address_and_keep_their_own_pot(web):
    """C3-05: /api/login/passkey/begin is public. A flood from one address gets 429 with a wait, and the sign-in
    challenges never share a pot with the registration challenge of a signed-in person."""
    server, base, config = web
    session = signed_in(base, config)
    cose, sign = es256()
    code, _, options = call(base + "/api/passkeys/begin", "POST", {}, session)  # a registration challenge waits
    assert code == 200
    registration = options["publicKey"]["challenge"]
    state = server.RequestHandlerClass.web
    for _ in range(auth.PASSKEY_BEGINS_PER_MINUTE):
        assert call(base + "/api/login/passkey/begin", "POST", {})[0] == 200
    code, headers, body = call(base + "/api/login/passkey/begin", "POST", {})
    assert code == 429 and body["error"] == "rate limited" and body["retry_after"] >= 1
    assert int(headers["Retry-After"]) >= 1
    # the public flood left the registration challenge alone: its pot is separate from the sign-in pot
    assert state.pending_passkey.get("reg:" + parse_cookies(session["Cookie"])[auth.SESSION_COOKIE]) == registration
    assert state.pending_passkey_login is not state.pending_passkey
    assert state.pending_passkey.get("login:" + registration) is None


def test_the_sign_in_brake_is_counted_per_address_and_a_v6_host_owns_its_whole_64(web):
    server, base, _ = web
    state = server.RequestHandlerClass.web
    for _ in range(auth.PASSKEY_BEGINS_PER_MINUTE):
        assert call(base + "/api/login/passkey/begin", "POST", {})[0] == 200
    assert call(base + "/api/login/passkey/begin", "POST", {})[0] == 429  # this address (127.0.0.1) is spent
    assert state.passkey_rate.hit(auth.address_key("203.0.113.9")) == 0  # another address starts fresh
    spent = auth.address_key("2001:db8:1:2::1")
    for _ in range(auth.PASSKEY_BEGINS_PER_MINUTE):
        assert state.passkey_rate.hit(spent) == 0
    assert state.passkey_rate.hit(auth.address_key("2001:db8:1:2:ffff::7")) >= 1  # same /64, same bucket


def test_passkey_sign_in_needs_the_apps_origin(web):
    _, base, _ = web
    assert call(base + "/api/login/passkey/begin", "POST", {}, origin="https://evil.example")[0] == 403


def test_a_passkey_sign_in_opens_the_daily_code_lock_and_the_password_does_not(web, monkeypatch):
    from personal_agent.web import listener

    monkeypatch.setattr(auth, "CODE_FAILS_PER_DAY", 3)
    monkeypatch.setattr(listener, "CODE_FAILS_PER_DAY", 3)
    server, base, config = web
    said = []
    server.RequestHandlerClass.agent.notifier = type("N", (), {"send": lambda self, kind, build, key=None:
                                                               said.append((kind, build(None)))})()
    _, secret, done, headers = set_up(base, config)
    session = {"Cookie": jar(headers), "X-CSRF-Token": done["csrf"]}
    cose, sign = es256()
    _, _, handle = add_passkey(base, session, cose)
    for _ in range(3):
        assert call(base + "/api/confirm", "POST", {"code": "000000"}, session)[0] == 401
    accounts = auth.Accounts(config.state_dir)
    assert accounts.code_locked("marco")
    _, headers, _ = call(base + "/api/login/password", "POST", {"user": "marco", "password": PASSWORD})
    right = auth.totp_code(secret, auth.totp_step(time.time()) + 1)
    assert call(base + "/api/login/totp", "POST", {"code": right}, {"Cookie": jar(headers)})[0] == 423
    assert accounts.code_locked("marco")  # password and a right authenticator code open nothing
    said.clear()
    code, _, body = call(base + "/api/login/passkey/finish", "POST", assertion(base, sign, handle))
    assert code == 200 and body["authenticated"]
    assert not accounts.code_locked("marco") and "code_fails" not in accounts.get("marco")
    assert any("lock of marco was lifted by passkey" in text for _, text in said)
    _, headers, _ = call(base + "/api/login/password", "POST", {"user": "marco", "password": PASSWORD})
    assert call(base + "/api/login/totp", "POST", {"code": right}, {"Cookie": jar(headers)})[0] == 200
