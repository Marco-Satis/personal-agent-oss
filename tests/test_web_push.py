"""L1-7: web push - RFC 8291 encryption, RFC 8292 VAPID, endpoint allowlist (design gate G5)."""

import http.client
import json
import os
import stat
import urllib.error

import pytest

pytest.importorskip("cryptography")

from cryptography.hazmat.primitives import hashes, serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import ec  # noqa: E402
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature  # noqa: E402

from personal_agent.web import push  # noqa: E402
from personal_agent.web.push import (  # noqa: E402
    PushError, VapidKeys, b64url, check_endpoint, encrypt, send, unb64url, vapid_header,
)

# RFC 8291, section 5 and appendix A (whitespace removed)
PLAINTEXT = b"When I grow up, I want to be a watermelon"
AS_PRIVATE = "yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw"  # pragma: allowlist secret
UA_PUBLIC = "BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4"  # public RFC 8291 test key  # pragma: allowlist secret
UA_PRIVATE = "q1dXpw3UpT5VOmu_cf_v6ih07Aems3njxI-JWgLcM94"  # pragma: allowlist secret
AUTH = "BTBZMqHH6r4Tts7J_aSIgg"  # pragma: allowlist secret
SALT = "DGv6ra1nlYgDCS1FRnbzlw"
BODY = ("DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27mlmlMoZIIgDll6e3vCYLocInmYWAmS6TlzAC8wEqKK6PBr"  # pragma: allowlist secret
        "u3jl7A_yl95bQpu6cVPTpK4Mqgkf1CXztLVBSt2Ks3oZwbuwXPXLWyouBWLVWGNWQexSgSxsj_Qulcy4a-fN")  # pragma: allowlist secret


def test_encryption_matches_rfc_8291_section_5():
    body = encrypt(PLAINTEXT, UA_PUBLIC, AUTH, as_private_scalar=unb64url(AS_PRIVATE), salt=unb64url(SALT))
    assert b64url(body) == BODY


def _decrypt(body: bytes, ua_private_b64: str, auth_b64: str) -> bytes:
    """The receiver's side, written from RFC 8291 section 3.4, to check fresh keys round-trip."""
    import hashlib
    import hmac

    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    def mac(k, d):
        return hmac.new(k, d, hashlib.sha256).digest()

    salt, idlen = body[:16], body[20]
    as_public, ciphertext = body[21:21 + idlen], body[21 + idlen:]
    private = ec.derive_private_key(int.from_bytes(unb64url(ua_private_b64), "big"), ec.SECP256R1())
    ua_public = private.public_key().public_bytes(serialization.Encoding.X962,
                                                  serialization.PublicFormat.UncompressedPoint)
    secret = private.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), as_public))
    ikm = mac(mac(unb64url(auth_b64), secret), b"WebPush: info\x00" + ua_public + as_public + b"\x01")
    prk = mac(salt, ikm)
    plain = AESGCM(mac(prk, b"Content-Encoding: aes128gcm\x00\x01")[:16]).decrypt(
        mac(prk, b"Content-Encoding: nonce\x00\x01")[:12], ciphertext, None)
    assert plain.endswith(b"\x02")
    return plain[:-1]


def test_fresh_sender_keys_and_salt_round_trip():
    one = encrypt(b'{"title":"Freigabe wartet"}', UA_PUBLIC, AUTH)
    two = encrypt(b'{"title":"Freigabe wartet"}', UA_PUBLIC, AUTH)
    assert one != two  # new salt and sender key every time
    assert _decrypt(one, UA_PRIVATE, AUTH) == b'{"title":"Freigabe wartet"}'


@pytest.mark.parametrize("ua,auth,text", [
    ("AAAA", AUTH, b"x"), (UA_PUBLIC, "AAAA", b"x"), (UA_PUBLIC[:-4] + "AAAA", AUTH, b"x"),
    (UA_PUBLIC, AUTH, b"x" * 3001), (5, AUTH, b"x"),
])
def test_malformed_subscriptions_are_refused(ua, auth, text):
    with pytest.raises(PushError):
        encrypt(text, ua, auth)


@pytest.mark.parametrize("url", [
    "https://fcm.googleapis.com/fcm/send/abc",
    "https://updates.push.services.mozilla.com/wpush/v2/abc",
    "https://web.push.apple.com/QGuQyavXutnMH2",
    "https://wns2-par02p.notify.windows.com/w/?token=abc",
])
def test_known_push_services_are_allowed(url):
    assert check_endpoint(url) == url


@pytest.mark.parametrize("url", [
    "http://fcm.googleapis.com/fcm/send/abc", "https://fcm.googleapis.com:8443/x", "https://127.0.0.1/x",
    "https://localhost/x", "https://evil.example/x", "https://push.apple.com.evil.example/x",
    "https://evilpush.apple.com/x", "https://user@fcm.googleapis.com/x", "https://.push.apple.com/x", None,
    "https://169.254.169.254/latest/meta-data", "file:///etc/passwd",
    "https://fcm.googleapis.com/fcm/send/a b", "https://fcm.googleapis.com/fcm/send/\u00e4",
    "https://fcm.googleapis.com/fcm/send/a\r\nX: y",
])
def test_everything_else_is_refused(url):
    with pytest.raises(PushError):
        check_endpoint(url)


def test_vapid_keys_are_created_once_and_private(tmp_path):
    keys = VapidKeys.load_or_create(tmp_path)
    assert len(keys.public) == 65 and keys.public[0] == 4
    assert VapidKeys.load_or_create(tmp_path) == keys
    path = tmp_path / "web" / "vapid.json"
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    path.write_text(json.dumps({"version": 1, "private": b64url(b"\x01" * 32), "public": keys.public_b64}))
    with pytest.raises(PushError, match="damaged"):
        VapidKeys.load_or_create(tmp_path)  # never silently replace keys: that would break every subscription


def test_vapid_header_is_a_valid_es256_jwt_for_the_push_origin(tmp_path):
    keys = VapidKeys.load_or_create(tmp_path)
    header = vapid_header("https://fcm.googleapis.com/fcm/send/abc", keys, "https://agent.example.org", now=1000)
    assert header.startswith("vapid t=") and header.endswith(", k=" + keys.public_b64)
    token = header[len("vapid t="):header.index(",")]
    head, body, sig = token.split(".")
    assert json.loads(unb64url(head)) == {"typ": "JWT", "alg": "ES256"}
    assert json.loads(unb64url(body)) == {"aud": "https://fcm.googleapis.com", "exp": 1000 + 12 * 3600,
                                         "sub": "https://agent.example.org"}
    raw = unb64url(sig)
    public = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), keys.public)
    public.verify(encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big")),
                  f"{head}.{body}".encode(), ec.ECDSA(hashes.SHA256()))


class FakeOpener:
    def __init__(self, status=201, error=None):
        self.status, self.error, self.requests = status, error, []

    def open(self, request, timeout=None):
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        status = self.status

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        response = Response()
        response.status = status
        return response


def test_send_posts_encrypted_without_content_and_reports_gone(tmp_path):
    keys = VapidKeys.load_or_create(tmp_path)
    sub = {"endpoint": "https://fcm.googleapis.com/fcm/send/abc", "p256dh": UA_PUBLIC, "auth": AUTH}
    opener = FakeOpener()
    assert send(sub, "Freigabe wartet", "a1", keys, "https://agent.example.org", opener=opener) == "ok"
    request = opener.requests[0]
    assert request.headers["Content-encoding"] == "aes128gcm" and request.headers["Ttl"] == "3600"
    assert request.headers["Authorization"].startswith("vapid t=")
    assert json.loads(_decrypt(request.data, UA_PRIVATE, AUTH)) == {"title": "Freigabe wartet", "ref": "a1"}
    gone = urllib.error.HTTPError(sub["endpoint"], 410, "Gone", {}, None)
    assert send(sub, "x", "a", keys, "https://a.example", opener=FakeOpener(error=gone)) == "gone"
    assert send(sub, "x", "a", keys, "https://a.example", opener=FakeOpener(error=OSError())) == "failed"
    for error in (http.client.BadStatusLine("x"), http.client.InvalidURL("x"), ValueError("x")):
        assert send(sub, "x", "a", keys, "https://a.example", opener=FakeOpener(error=error)) == "failed"
    with pytest.raises(PushError):
        send({**sub, "endpoint": "https://evil.example/x"}, "x", "a", keys, "https://a.example", opener=opener)


def test_redirects_are_never_followed():
    handler = push._NoRedirect()
    assert handler.redirect_request(None, None, 302, "Found", {}, "https://evil.example/") is None


# --- subscriptions and sending over HTTP (L1-7, part 2) ---------------------------------------------------

from test_web_approvals import app  # noqa: E402, F401 - fixture
from test_web_auth import call, fast_scrypt  # noqa: E402, F401 - fixtures

FCM = "https://fcm.googleapis.com/fcm/send/device-1"


def test_subscribe_list_key_and_unsubscribe(app):
    server, base, _, _, session = app
    key = call(base + "/api/system", headers=session)[2]["push_key"]
    assert len(unb64url(key)) == 65
    body = {"endpoint": FCM, "keys": {"p256dh": UA_PUBLIC, "auth": AUTH}}
    assert call(base + "/api/push/subscribe", "POST", body, session)[0] == 200
    assert call(base + "/api/push/subscribe", "POST", {**body, "endpoint": "https://evil.example/x"}, session)[0] == 400
    assert call(base + "/api/push/subscribe", "POST", {"endpoint": FCM, "keys": {}}, session)[0] == 400
    subs = server.RequestHandlerClass.web.push.subscriptions
    assert [s["endpoint"] for _, s in subs.all()] == [FCM]
    assert call(base + "/api/push/subscribe", "DELETE", {"endpoint": FCM}, session)[0] == 200
    assert subs.all() == [] and call(base + "/api/push/subscribe", "DELETE", {"endpoint": FCM}, session)[0] == 404


def test_a_new_approval_is_pushed_and_gone_subscriptions_are_dropped(app):
    server, base, _, inbox, session = app
    call(base + "/api/push/subscribe", "POST", {"endpoint": FCM, "keys": {"p256dh": UA_PUBLIC, "auth": AUTH}}, session)
    sender = server.RequestHandlerClass.web.push
    sender.opener = FakeOpener()
    entry = inbox.register("Write", 2, "secret summary", 300)
    assert sender.deliver(entry.id) == 1
    request = sender.opener.requests[-1]
    payload = json.loads(_decrypt(request.data, UA_PRIVATE, AUTH))
    assert set(payload) == {"title", "ref"} and payload["title"] == "Approval waiting"
    assert re.fullmatch(r"[0-9a-f]{16}", payload["ref"]) and entry.id not in json.dumps(payload)  # a tag, no way in
    sender.opener = FakeOpener(error=urllib.error.HTTPError(FCM, 410, "Gone", {}, None))
    assert sender.deliver(entry.id) == 0 and sender.subscriptions.all() == []


# --- security notices by web push (2d, PA_SECURITY_PUSH) ---------------------------------------------------

import re  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402

from personal_agent.config import Config, ConfigError  # noqa: E402
from personal_agent.roles import Role  # noqa: E402
from personal_agent.server import Agent  # noqa: E402
from personal_agent.telephony import FakeProvider  # noqa: E402
from personal_agent.web.auth import Accounts  # noqa: E402
from personal_agent.web.listener import make_web_server  # noqa: E402
from test_web_auth import ORIGIN, set_up  # noqa: E402


def _sub(n):
    return {"endpoint": f"https://fcm.googleapis.com/fcm/send/device-{n}", "p256dh": UA_PUBLIC, "auth": AUTH}


def _change(base, session):
    """A change of a cost cap: a security notice (code "settings") that leaves the subscriptions alone."""
    return call(base + "/api/settings", "PUT", {"revision": 0, "changes": {"PA_SPEND_CAP_DAY_USD": "2"}}, session)[0]


def _wait(condition, seconds=5):
    end = time.time() + seconds
    while time.time() < end and not condition():
        time.sleep(0.01)
    return condition()


class Said:
    """A notifier that records what would go to ntfy."""

    def __init__(self):
        self.items = []

    def send(self, kind, build, key=None):
        self.items.append((kind, build(None), key))


@pytest.fixture
def secure(tmp_path):
    """make(mode, language) -> (server, base, config, sender, said, session); servers are shut down afterwards."""
    started = []

    def make(mode="auto", language="en"):
        config = Config(state_dir=tmp_path / f"s{len(started)}", status_dir=tmp_path / f"x{len(started)}", port=0,
                        web_port=0, web_enabled=True, web_origin=ORIGIN, security_push=mode, language=language)
        agent = Agent(config, provider=FakeProvider())
        agent.notifier = said = Said()
        server = make_web_server(agent)
        threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
        started.append(server)
        base = f"http://127.0.0.1:{server.server_address[1]}"
        _, _, done, headers = set_up(base, config)
        from test_web_auth import jar

        session = {"Cookie": jar(headers), "X-CSRF-Token": done["csrf"]}
        sender = server.RequestHandlerClass.web.push
        sender.opener = FakeOpener()
        said.items.clear()  # the set-up sign-in said its own piece
        return server, base, config, sender, said, session

    yield make
    for server in started:
        server.shutdown()
        server.server_close()


def _people(config):
    accounts = Accounts(config.state_dir)
    accounts.start_setup("pia", Role.OFFICE)
    accounts.start_setup("lena", Role.EMPLOYEE)
    accounts.start_setup("omar", Role.OWNER)


def test_a_notice_reaches_the_person_and_every_owner_and_no_one_else(secure, monkeypatch):
    monkeypatch.setattr("personal_agent.web.auth.SECOND_OWNER_READY", True)  # this test needs a second owner
    _, _, config, sender, _, _ = secure()
    _people(config)
    for n, person in enumerate(("marco", "pia", "lena", "omar")):
        sender.subscriptions.add(person, _sub(n))
    assert sender.notice("signin", "pia") == "queued"  # pia is the person, marco and omar are owners
    assert _wait(lambda: len(sender.opener.requests) == 3)
    time.sleep(0.1)
    assert sorted(r.full_url for r in sender.opener.requests) == sorted(_sub(n)["endpoint"] for n in (0, 1, 3))
    payload = json.loads(_decrypt(sender.opener.requests[0].data, UA_PRIVATE, AUTH))
    assert set(payload) == {"title", "body", "ref"} and payload["title"] == "New sign-in"
    assert re.fullmatch(r"At \d\d:\d\d\. If this was not you, open the app and check the sign-ins\.", payload["body"])
    assert len(sender.opener.requests[0].data) < 1024


def test_notices_use_the_language_and_carry_no_address_code_or_name(secure):
    _, _, config, sender, _, _ = secure(language="de")
    sender.subscriptions.add("marco", _sub(1))
    for code in push.NOTICE_TITLES:
        sender.opener.requests.clear()
        sender._seen.clear()
        sender._recent.clear()  # there are more codes than notices allowed per window
        assert sender.notice(code, "marco") == "queued"
        assert _wait(lambda: len(sender.opener.requests) == 1)
        payload = json.loads(_decrypt(sender.opener.requests[0].data, UA_PRIVATE, AUTH))
        assert payload["title"] == push.NOTICE_TITLES[code][0] and payload["ref"] == "n-" + code
        assert re.fullmatch(r"Um \d\d:\d\d Uhr\. Wenn du das nicht warst, öffne die App und prüfe die Anmeldungen\.",
                            payload["body"])
        assert "marco" not in json.dumps(payload) and not re.search(r"\d+\.\d+\.\d+", json.dumps(payload))
    assert sender.notice("unknown", "marco") == "none"  # only the fixed vocabulary can be sent


def test_the_same_key_goes_out_once_an_hour_and_the_rate_is_capped(tmp_path):
    now = [1000.0]
    sender = push.PushSender(push.Subscriptions(tmp_path), VapidKeys.load_or_create(tmp_path), "https://a.example",
                             opener=FakeOpener(), clock=lambda: now[0])
    sender.subscriptions.add("marco", _sub(1))
    assert sender.notice("signin", "marco") == "queued"
    assert sender.notice("signin", "marco") == "limited"
    assert sender.notice("passkey_add", "marco") == "queued"  # another key is its own notice
    now[0] += 3601
    assert sender.notice("signin", "marco") == "queued"
    for n in range(20):  # distinct keys: the window cap of ten per person still holds
        sender.notice("settings", "marco", key=f"k{n}")
    assert _wait(lambda: sender._queue.empty())
    assert len(sender._recent["marco"]) == push.NOTICE_RATE_LIMIT


def test_a_gone_subscription_is_removed_and_the_fallback_runs(tmp_path):
    keys = VapidKeys.load_or_create(tmp_path)
    gone = urllib.error.HTTPError(FCM, 410, "Gone", {}, None)
    sender = push.PushSender(push.Subscriptions(tmp_path), keys, "https://a.example", opener=FakeOpener(error=gone))
    sender.subscriptions.add("marco", _sub(1))
    ran = []
    assert sender.notice("signin", "marco", fallback=lambda: ran.append(1)) == "queued"
    assert _wait(lambda: ran) and sender.subscriptions.all() == []


def test_auto_uses_the_push_when_there_is_a_subscription_and_ntfy_when_not(secure):
    server, base, _, sender, said, session = secure("auto")
    assert _change(base, session) == 200
    assert [n[0] for n in said.items] == ["security"] and not sender.opener.requests  # nobody subscribed: ntfy

    server, base, config, sender, said, session = secure("auto")
    sender.subscriptions.add("marco", _sub(1))
    assert _change(base, session) == 200
    assert _wait(lambda: len(sender.opener.requests) == 1)
    time.sleep(0.1)
    assert said.items == []  # the push took it: no second channel
    payload = json.loads(_decrypt(sender.opener.requests[0].data, UA_PRIVATE, AUTH))
    assert payload["title"] == "Settings changed"


def test_auto_keeps_ntfy_when_the_push_is_limited(secure):
    """C3-01: the same key within the hour sends no push, so the repeat must still reach ntfy."""
    _, base, _, sender, said, session = secure("auto")
    sender.subscriptions.add("marco", _sub(1))
    assert sender.notice("settings", "marco") == "queued"  # takes the key settings:marco for the hour
    assert _change(base, session) == 200  # same key again: "limited", no push
    assert _wait(lambda: len(said.items) == 1)  # so ntfy carries it
    assert "changed PA_SPEND_CAP_DAY_USD" in said.items[0][1]


def test_auto_falls_back_to_ntfy_when_no_subscription_accepts_the_push(secure):
    _, base, _, sender, said, session = secure("auto")
    sender.opener = FakeOpener(error=urllib.error.HTTPError(FCM, 410, "Gone", {}, None))
    sender.subscriptions.add("marco", _sub(1))
    assert _change(base, session) == 200
    assert _wait(lambda: len(said.items) == 1) and sender.subscriptions.all() == []
    assert "changed PA_SPEND_CAP_DAY_USD" in said.items[0][1]  # the ntfy text keeps its details


def test_off_never_pushes_and_on_pushes_next_to_ntfy(secure):
    _, base, _, sender, said, session = secure("off")
    sender.subscriptions.add("marco", _sub(1))
    assert _change(base, session) == 200
    time.sleep(0.2)
    assert len(said.items) == 1 and sender.opener.requests == []

    _, base, _, sender, said, session = secure("on")
    sender.subscriptions.add("marco", _sub(1))
    assert _change(base, session) == 200
    assert _wait(lambda: len(sender.opener.requests) == 1) and len(said.items) == 1


def test_a_failing_push_never_blocks_the_request_and_ntfy_still_goes(secure, monkeypatch):
    _, base, _, sender, said, session = secure("auto")
    monkeypatch.setattr(sender.subscriptions, "all", lambda: (_ for _ in ()).throw(OSError("disk")))
    assert _change(base, session) == 200
    assert len(said.items) == 1
    monkeypatch.setattr(sender, "notice", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    _, base2, _, sender2, said2, session2 = secure("auto")
    monkeypatch.setattr(sender2, "notice", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    assert _change(base2, session2) == 200 and len(said2.items) == 1


def test_security_push_is_read_from_the_environment(monkeypatch, tmp_path):
    base = {"PA_STATE_DIR": str(tmp_path)}
    assert Config.from_env(base).security_push == "auto"
    assert Config.from_env({**base, "PA_SECURITY_PUSH": "OFF"}).security_push == "off"
    with pytest.raises(ConfigError):
        Config.from_env({**base, "PA_SECURITY_PUSH": "maybe"})


def test_push_limits_equal_the_notifier_limits():
    # The push sender restates the Notifier's limits for its own per-person books; the
    # documentation ("who throttles what", docs/CONCEPT.md 3f) promises they are the same.
    from personal_agent import notify

    assert push.NOTICE_KEY_WINDOW_S == notify.KEY_WINDOW_S
    assert push.NOTICE_RATE_WINDOW_S == notify.RATE_WINDOW_S
    assert push.NOTICE_RATE_LIMIT == notify.RATE_LIMIT


# --- subscriptions that end, move or break -------------------------------------------------------------------


def test_signing_out_everywhere_forgets_the_devices_and_says_so_over_ntfy(secure):
    _, base, _, sender, said, session = secure("auto")
    sender.subscriptions.add("marco", _sub(1))
    sender.subscriptions.add("lena", _sub(2))
    assert call(base + "/api/logout-all", "POST", {}, session)[0] == 200
    assert [(p, s["endpoint"]) for p, s in sender.subscriptions.all()] == [("lena", _sub(2)["endpoint"])]
    assert len(said.items) == 1 and "signed out everywhere" in said.items[0][1] and not sender.opener.requests


def test_a_broken_push_file_never_stops_signing_out_everywhere(secure):
    _, base, config, _, said, session = secure("auto")
    (config.state_dir / "web" / "push.json").write_text("{damaged")
    assert call(base + "/api/logout-all", "POST", {}, session)[0] == 200
    assert call(base + "/api/today", headers=session)[0] == 401 and len(said.items) == 1


def test_resetting_an_account_forgets_its_devices(secure, monkeypatch, tmp_path):
    from personal_agent.cli import main

    _, _, config, sender, _, _ = secure("auto")
    sender.subscriptions.add("marco", _sub(1))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PA_STATE_DIR", str(config.state_dir))
    monkeypatch.setenv("PA_WEB_ORIGIN", ORIGIN)
    assert main(["web", "reset", "marco"]) == 0
    assert sender.subscriptions.all() == []


def test_a_new_device_is_announced_on_the_known_ones_and_always_over_ntfy(secure):
    _, base, _, sender, said, session = secure("auto")
    sender.subscriptions.add("marco", _sub(1))
    body = {"endpoint": FCM + "-new", "keys": {"p256dh": UA_PUBLIC, "auth": AUTH}}
    assert call(base + "/api/push/subscribe", "POST", body, session)[0] == 200
    assert _wait(lambda: sender.opener.requests)
    time.sleep(0.1)
    assert [r.full_url for r in sender.opener.requests] == [_sub(1)["endpoint"]]  # not the new one itself
    payload = json.loads(_decrypt(sender.opener.requests[0].data, UA_PRIVATE, AUTH))
    assert payload["title"] == "New device for notices"
    assert len(said.items) == 1 and "added a device for notices" in said.items[0][1]
    assert FCM not in json.dumps(said.items)  # neither the text nor the key carries the endpoint
    assert call(base + "/api/push/subscribe", "POST", body, session)[0] == 200  # the same browser renews: no news
    second = {**body, "endpoint": FCM + "-second"}
    assert call(base + "/api/push/subscribe", "POST", second, session)[0] == 200
    assert len(said.items) == 2 and said.items[0][2] != said.items[1][2]  # its own key, never held back as a repeat


def test_a_browser_belongs_to_the_person_who_subscribed_last(tmp_path):
    subs = push.Subscriptions(tmp_path)
    subs.add("marco", _sub(1))
    subs.add("marco", _sub(2))
    subs.add("lena", _sub(1))
    assert sorted((p, s["endpoint"]) for p, s in subs.all()) == [("lena", _sub(1)["endpoint"]),
                                                                 ("marco", _sub(2)["endpoint"])]


class PickyOpener(FakeOpener):
    """Fails for the first device in a way `send` does not know, works for every other one."""

    def open(self, request, timeout=None):
        if request.full_url.endswith("device-1"):
            raise RuntimeError("boom")
        return super().open(request, timeout)


def test_one_broken_subscription_keeps_nothing_from_the_next_one(tmp_path):
    sender = push.PushSender(push.Subscriptions(tmp_path), VapidKeys.load_or_create(tmp_path), "https://a.example",
                             opener=PickyOpener())
    sender.subscriptions.add("marco", _sub(1))
    sender.subscriptions.add("marco", _sub(2))
    assert sender.deliver("a1") == 1
    ran = []
    assert sender.notice("signin", "marco", fallback=lambda: ran.append(1)) == "queued"
    assert _wait(lambda: len(sender.opener.requests) == 2) and not ran

    alone = push.PushSender(push.Subscriptions(tmp_path / "b"), sender.keys, "https://a.example", opener=PickyOpener())
    alone.subscriptions.add("marco", _sub(1))
    assert alone.notice("signin", "marco", fallback=lambda: ran.append(1)) == "queued"
    assert _wait(lambda: ran)  # nobody got the push, so the other channel runs


def test_a_notice_queued_while_the_thread_goes_idle_is_still_sent(tmp_path, monkeypatch):
    import queue

    class LateQueue(queue.Queue):
        late = True

        def get(self, block=True, timeout=None):
            if self.late:  # the job arrives between the timeout of the wait and the end of the thread
                self.late = False
                self.put_nowait(("approval", "a1"))
                raise queue.Empty
            return super().get(block, timeout)

    monkeypatch.setattr(push, "IDLE_S", 0.05)
    sender = push.PushSender(push.Subscriptions(tmp_path), VapidKeys.load_or_create(tmp_path), "https://a.example",
                             opener=FakeOpener())
    sender.subscriptions.add("marco", _sub(1))
    sender._queue = LateQueue()
    sender._start()
    assert _wait(lambda: len(sender.opener.requests) == 1)
    assert _wait(lambda: sender._thread is None)  # idle again: the thread ended by itself
    assert sender.notice("signin", "marco") == "queued"
    assert _wait(lambda: len(sender.opener.requests) == 2)  # and a new one starts with the next notice


def test_every_feedback_note_is_announced(secure):
    _, base, _, _, said, session = secure("auto")
    for text in ("eins", "zwei"):
        assert call(base + "/api/feedback", "POST", {"category": "wunsch", "text": text}, session)[0] == 200
    keys = [key for _, _, key in said.items]
    assert len(set(keys)) == 2 and all(key.startswith("feedback:") for key in keys)


def test_a_flood_of_feedback_leaves_the_notices_of_a_foreign_sign_in(secure):
    _, base, config, _, said, session = secure("auto")
    for n in range(8):
        assert call(base + "/api/feedback", "POST", {"category": "wunsch", "text": f"note {n}"}, session)[0] == 200
    assert len(said.items) == 3  # the notifier sends ten security notices per window, all kinds together
    assert len((config.state_dir / "feedback.jsonl").read_text().splitlines()) == 8  # but every note is stored


def test_a_flood_of_new_devices_is_refused_before_it_uses_up_the_notices(secure):
    server, base, _, sender, said, session = secure("off")

    def add(n):
        body = {"endpoint": _sub(n)["endpoint"], "keys": {"p256dh": UA_PUBLIC, "auth": AUTH}}
        return call(base + "/api/push/subscribe", "POST", body, session)

    assert [add(n)[0] for n in range(3)] == [200] * 3
    code, headers, answer = add(3)
    assert code == 429 and answer["error"] == "rate limited" and 1 <= answer["retry_after"] <= 600
    assert len(said.items) == len(sender.subscriptions.all()) == 3  # never stored without its notice
    assert add(2)[0] == 200  # renewing a known browser is no news and always works
    web = server.RequestHandlerClass.web
    web.push_adds.clock = lambda: time.time() + web.push_adds.window_s + 1
    assert add(3)[0] == 200 and len(said.items) == 4


def test_two_accounts_and_feedback_together_stay_below_the_notice_limit():
    from personal_agent.web import auth

    assert 3 * auth.NOTICED_WRITES < push.NOTICE_RATE_LIMIT and auth.NOTICED_WINDOW_S == push.NOTICE_RATE_WINDOW_S
