"""L1-4: passkeys - strict CBOR, COSE keys, registration and sign-in checks (design gate G4)."""

import hashlib
import json
import os
import random
import struct

import pytest

cryptography = pytest.importorskip("cryptography")  # the web extra; the core never needs it

from cryptography.hazmat.primitives import hashes  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, padding, rsa  # noqa: E402

from personal_agent.web.webauthn import (  # noqa: E402
    ALG_EDDSA, ALG_ES256, ALG_RS256, FLAG_AT, FLAG_ED, FLAG_UP, FLAG_UV, WebAuthnError, b64url, cbor_decode,
    cbor_decode_prefix, cose_algorithm, parse_auth_data, verify_assertion, verify_registration,
)

ORIGIN = "https://agent.example.org:8788"
RP_ID = "agent.example.org"
CHALLENGE = bytes(range(32))


# --- a tiny CBOR encoder for the tests ------------------------------------------------------------------


def _head(major, n):
    if n < 24:
        return bytes([major << 5 | n])
    for info, size in ((24, 1), (25, 2), (26, 4), (27, 8)):
        if n < 1 << (8 * size):
            return bytes([major << 5 | info]) + n.to_bytes(size, "big")
    raise ValueError(n)


def enc(value):
    if value is False:
        return b"\xf4"
    if value is True:
        return b"\xf5"
    if value is None:
        return b"\xf6"
    if isinstance(value, int):
        return _head(0, value) if value >= 0 else _head(1, -1 - value)
    if isinstance(value, bytes):
        return _head(2, len(value)) + value
    if isinstance(value, str):
        raw = value.encode()
        return _head(3, len(raw)) + raw
    if isinstance(value, list):
        return _head(4, len(value)) + b"".join(enc(v) for v in value)
    if isinstance(value, dict):
        return _head(5, len(value)) + b"".join(enc(k) + enc(v) for k, v in value.items())
    raise TypeError(value)


# --- keys and authenticator responses -------------------------------------------------------------------


def es256():
    key = ec.generate_private_key(ec.SECP256R1())
    nums = key.public_key().public_numbers()
    cose = enc({1: 2, 3: ALG_ES256, -1: 1, -2: nums.x.to_bytes(32, "big"), -3: nums.y.to_bytes(32, "big")})
    return cose, lambda data: key.sign(data, ec.ECDSA(hashes.SHA256()))


def eddsa():
    key = ed25519.Ed25519PrivateKey.generate()
    from cryptography.hazmat.primitives import serialization

    raw = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return enc({1: 1, 3: ALG_EDDSA, -1: 6, -2: raw}), key.sign


def rs256():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    nums = key.public_key().public_numbers()
    cose = enc({1: 3, 3: ALG_RS256, -1: nums.n.to_bytes(256, "big"), -2: nums.e.to_bytes(3, "big")})
    return cose, lambda data: key.sign(data, padding.PKCS1v15(), hashes.SHA256())


def auth_data(flags=FLAG_UP | FLAG_UV, count=0, cred=None, cose=None, rp_id=RP_ID, extensions=None):
    data = hashlib.sha256(rp_id.encode()).digest() + bytes([flags]) + struct.pack(">I", count)
    if cred is not None:
        data += b"\x00" * 16 + struct.pack(">H", len(cred)) + cred + cose
    if extensions is not None:
        data += enc(extensions)
    return data


def client_data(kind, challenge=CHALLENGE, origin=ORIGIN, **extra):
    return json.dumps({"type": kind, "challenge": b64url(challenge), "origin": origin, **extra}).encode()


def register(cose, **kw):
    cred = b"credential-1"
    flags = kw.pop("flags", FLAG_UP | FLAG_UV | FLAG_AT)
    att = enc({"fmt": "none", "attStmt": {}, "authData": auth_data(flags, 0, cred, cose, kw.pop("rp_id", RP_ID))})
    return verify_registration(client_data("webauthn.create", **kw), att, CHALLENGE, ORIGIN, RP_ID)


# --- CBOR -----------------------------------------------------------------------------------------------


def test_cbor_round_trip_and_prefix():
    value = {1: 2, -1: b"\x00\xff", "fmt": "none", "list": [0, 23, 24, 255, 256, 65536, 2 ** 32, -1, -25],
             "flags": [True, False, None]}
    assert cbor_decode(enc(value)) == value
    data = enc({1: 2}) + b"rest"
    assert cbor_decode_prefix(data) == ({1: 2}, 3)
    with pytest.raises(WebAuthnError, match="trailing"):
        cbor_decode(data)


@pytest.mark.parametrize("raw,reason", [
    (b"\x9f\x01\xff", "unsupported"),                 # indefinite-length array
    (b"\xc1\x01", "unsupported"),                     # tag
    (b"\xfa\x00\x00\x00\x00", "unsupported"),         # float
    (b"\xa2\x01\x01\x01\x02", "duplicate"),           # duplicate map key
    (b"\xa1\x41\x00\x01", "map key"),                 # byte-string map key
    (b"\x5a\xff\xff\xff\xff", "truncated"),           # length beyond the data
    (b"\x63ab", "truncated"),
    (b"\x62\xff\xfe", "invalid text"),
    (b"\x81" * 10 + b"\x00", "nested"),               # depth 10
    (b"\x9a\x00\x01\x00\x00", "too many"),            # 65536 items announced
])
def test_cbor_refuses_what_passkeys_never_send(raw, reason):
    with pytest.raises(WebAuthnError, match=reason):
        cbor_decode(raw)


def test_cbor_fuzz_never_raises_anything_but_webauthn_error():
    rng = random.Random(4711)
    seeds = [enc({1: 2, 3: -7, -1: 1, -2: b"x" * 32, -3: b"y" * 32}), enc({"fmt": "none", "authData": b"z" * 40})]
    for _ in range(3000):
        data = bytearray(rng.choice(seeds))
        for _ in range(rng.randint(1, 4)):
            op = rng.randint(0, 2)
            if op == 0 and data:
                data[rng.randrange(len(data))] = rng.randrange(256)
            elif op == 1:
                data.insert(rng.randrange(len(data) + 1), rng.randrange(256))
            elif data:
                del data[rng.randrange(len(data))]
        try:
            cbor_decode(bytes(data))
        except WebAuthnError:
            pass
    for _ in range(2000):
        try:
            cbor_decode(os.urandom(rng.randint(0, 64)))
        except WebAuthnError:
            pass


# --- COSE and authenticator data ------------------------------------------------------------------------


def test_cose_keys_of_the_three_algorithms_and_nothing_else():
    assert cose_algorithm(es256()[0]) == ALG_ES256
    assert cose_algorithm(eddsa()[0]) == ALG_EDDSA
    assert cose_algorithm(rs256()[0]) == ALG_RS256
    for bad in ({1: 2, 3: ALG_ES256, -1: 2, -2: b"x" * 32, -3: b"y" * 32},   # P-384 curve id
                {1: 2, 3: -35, -1: 1, -2: b"x" * 32, -3: b"y" * 32},         # ES384
                {1: 2, 3: ALG_ES256, -1: 1, -2: b"x" * 31, -3: b"y" * 32},   # short coordinate
                {1: 3, 3: ALG_RS256, -1: b"n" * 128, -2: b"\x01\x00\x01"},   # 1024-bit RSA
                {1: 1, 3: ALG_EDDSA, -1: 7, -2: b"x" * 32}):                  # Ed448
        with pytest.raises(WebAuthnError, match="algorithm"):
            cose_algorithm(enc(bad))


def test_authenticator_data_with_credential_and_extensions():
    cose = es256()[0]
    parsed = parse_auth_data(auth_data(FLAG_UP | FLAG_UV | FLAG_AT | FLAG_ED, 7, b"id", cose,
                                       extensions={"credProtect": 2}))
    assert parsed.sign_count == 7 and parsed.credential_id == b"id" and parsed.public_key == cose
    for bad in (b"short", auth_data() + b"x", auth_data(FLAG_UP | FLAG_AT),
                auth_data(FLAG_UP | FLAG_AT)[:37] + b"\x00" * 16 + b"\xff\xff"):
        with pytest.raises(WebAuthnError):
            parse_auth_data(bad)


# --- registration ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("make", [es256, eddsa, rs256])
def test_registration_accepts_a_good_passkey(make):
    cose, _ = make()
    new = register(cose)
    assert new.credential_id == b"credential-1" and new.public_key == cose and new.sign_count == 0


@pytest.mark.parametrize("changes,reason", [
    ({"origin": "https://evil.example"}, "another origin"),
    ({"origin": "https://agent.example.org"}, "another origin"),        # missing port: not the same origin
    ({"challenge": b"\x00" * 32}, "challenge"),
    ({"crossOrigin": True}, "another origin"),
    ({"rp_id": "evil.example"}, "another site"),
    ({"flags": FLAG_UP | FLAG_AT}, "verify the person"),                 # no user verification
    ({"flags": FLAG_UV | FLAG_AT}, "verify the person"),                 # no user presence
    ({"flags": FLAG_UP | FLAG_UV}, "trailing|no credential"),            # no attested credential
])
def test_registration_refuses_mismatches(changes, reason):
    with pytest.raises(WebAuthnError, match=reason):
        register(es256()[0], **changes)


def test_registration_refuses_a_sign_in_response():
    cose = es256()[0]
    att = enc({"fmt": "none", "attStmt": {}, "authData": auth_data(FLAG_UP | FLAG_UV | FLAG_AT, 0, b"c", cose)})
    with pytest.raises(WebAuthnError, match="ceremony"):
        verify_registration(client_data("webauthn.get"), att, CHALLENGE, ORIGIN, RP_ID)


# --- sign-in --------------------------------------------------------------------------------------------


def assertion(sign, count=1, flags=FLAG_UP | FLAG_UV, kind="webauthn.get", **kw):
    data = auth_data(flags, count, rp_id=kw.pop("rp_id", RP_ID))
    client = client_data(kind, **kw)
    return client, data, sign(data + hashlib.sha256(client).digest())


@pytest.mark.parametrize("make", [es256, eddsa, rs256])
def test_sign_in_checks_the_signature_with_the_stored_key(make):
    cose, sign = make()
    client, data, signature = assertion(sign, count=5)
    assert verify_assertion(client, data, signature, CHALLENGE, ORIGIN, RP_ID, cose, 4) == 5
    other_cose, _ = make()
    with pytest.raises(WebAuthnError, match="signature"):
        verify_assertion(client, data, signature, CHALLENGE, ORIGIN, RP_ID, other_cose, 4)
    tampered = data[:-1] + bytes([data[-1] ^ 1])
    with pytest.raises(WebAuthnError):
        verify_assertion(client, tampered, signature, CHALLENGE, ORIGIN, RP_ID, cose, 0)


def test_sign_in_counter_must_grow_unless_both_are_zero():
    cose, sign = es256()
    client, data, signature = assertion(sign, count=0)
    assert verify_assertion(client, data, signature, CHALLENGE, ORIGIN, RP_ID, cose, 0) == 0  # synced passkey
    client, data, signature = assertion(sign, count=3)
    with pytest.raises(WebAuthnError, match="counter"):
        verify_assertion(client, data, signature, CHALLENGE, ORIGIN, RP_ID, cose, 3)
    client, data, signature = assertion(sign, count=0)
    with pytest.raises(WebAuthnError, match="counter"):
        verify_assertion(client, data, signature, CHALLENGE, ORIGIN, RP_ID, cose, 9)


@pytest.mark.parametrize("changes,reason", [
    ({"origin": "https://evil.example"}, "another origin"),
    ({"challenge": b"\x01" * 32}, "challenge"),
    ({"kind": "webauthn.create"}, "ceremony"),
    ({"rp_id": "evil.example"}, "another site"),
    ({"flags": FLAG_UP}, "verify the person"),
])
def test_sign_in_refuses_mismatches(changes, reason):
    cose, sign = es256()
    client, data, signature = assertion(sign, **changes)
    with pytest.raises(WebAuthnError, match=reason):
        verify_assertion(client, data, signature, CHALLENGE, ORIGIN, RP_ID, cose, 0)


def test_garbage_client_data_and_signatures_are_refused_cleanly():
    cose, sign = es256()
    _, data, signature = assertion(sign)
    for client in (b"", b"[]", b"{", "é".encode("latin-1"), b"x" * 5000,
                   json.dumps({"type": "webauthn.get", "challenge": 5, "origin": ORIGIN}).encode()):
        with pytest.raises(WebAuthnError):
            verify_assertion(client, data, signature, CHALLENGE, ORIGIN, RP_ID, cose, 0)
    client, data, _ = assertion(sign)
    for bad in (b"", b"\x00" * 2000, b"\x30\x00"):
        with pytest.raises(WebAuthnError):
            verify_assertion(client, data, bad, CHALLENGE, ORIGIN, RP_ID, cose, 0)
