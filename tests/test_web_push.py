"""L1-7: web push - RFC 8291 encryption, RFC 8292 VAPID, endpoint allowlist (design gate G5)."""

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
    assert json.loads(_decrypt(request.data, UA_PRIVATE, AUTH)) == {"title": "Approval waiting", "ref": entry.id}
    sender.opener = FakeOpener(error=urllib.error.HTTPError(FCM, 410, "Gone", {}, None))
    assert sender.deliver(entry.id) == 0 and sender.subscriptions.all() == []
