"""Passkeys (WebAuthn) checked with `cryptography` only (design gate G4, U-E6).

Only what passkeys need, nothing else:

- a strict CBOR decoder for attestation objects and COSE keys: integers, byte and text strings,
  arrays, maps and the simple values false/true/null; no tags, no floats, no indefinite lengths;
  depth, item count and lengths are capped, duplicate map keys are refused;
- registration: client data (type `webauthn.create`, the one-time challenge, origin = PA_WEB_ORIGIN),
  authenticator data (SHA-256 of the RP ID, user present, user verified, attested credential).
  Attestation is "none": the server checks possession of the key, not the device maker;
- sign-in: client data (`webauthn.get`), authenticator data, the signature over
  authenticatorData || SHA-256(clientDataJSON) with the stored key (ES256, EdDSA or RS256), and a
  signature counter that only grows (0 stays allowed: synced passkeys do not count).

User verification is required, not just preferred: a passkey replaces password and second factor
together, so it must prove the person (PIN, fingerprint, face), not only the device.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import struct
from dataclasses import dataclass

FLAG_UP = 0x01
FLAG_UV = 0x04
FLAG_AT = 0x40
FLAG_ED = 0x80
ALG_ES256 = -7
ALG_EDDSA = -8
ALG_RS256 = -257
ALGORITHMS = (ALG_ES256, ALG_EDDSA, ALG_RS256)
MAX_DEPTH = 8
MAX_ITEMS = 512
MAX_INPUT = 16 * 1024
MAX_CLIENT_DATA = 4096
MAX_CREDENTIAL_ID = 1023


class WebAuthnError(ValueError):
    """The passkey response was refused; the message is generic enough to show."""


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def unb64url(text: object, limit: int = MAX_INPUT) -> bytes:
    if not isinstance(text, str) or len(text) > limit * 4 // 3 + 4:
        raise WebAuthnError("malformed passkey response")
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (ValueError, TypeError) as exc:
        raise WebAuthnError("malformed passkey response") from exc


# --- CBOR (RFC 8949, the subset WebAuthn uses) ----------------------------------------------------------


class _Reader:
    def __init__(self, data: bytes) -> None:
        if len(data) > MAX_INPUT:
            raise WebAuthnError("passkey data too large")
        self.data = data
        self.pos = 0
        self.items = 0

    def take(self, n: int) -> bytes:
        if n < 0 or self.pos + n > len(self.data):
            raise WebAuthnError("truncated passkey data")
        chunk = self.data[self.pos:self.pos + n]
        self.pos += n
        return chunk

    def argument(self, info: int) -> int:
        if info < 24:
            return info
        if info in (24, 25, 26, 27):
            size = 1 << (info - 24)
            return int.from_bytes(self.take(size), "big")
        raise WebAuthnError("unsupported CBOR encoding")  # 28-30 reserved, 31 indefinite length

    def value(self, depth: int = 0) -> object:
        if depth > MAX_DEPTH:
            raise WebAuthnError("passkey data nested too deeply")
        self.items += 1
        if self.items > MAX_ITEMS:
            raise WebAuthnError("passkey data has too many items")
        head = self.take(1)[0]
        major, info = head >> 5, head & 0x1F
        if major == 7:
            simple = {20: False, 21: True, 22: None}
            if info in simple:
                return simple[info]
            raise WebAuthnError("unsupported CBOR value")  # floats, undefined, other simple values
        arg = self.argument(info)
        if major == 0:
            return arg
        if major == 1:
            return -1 - arg
        if major == 2:
            return self.take(arg)
        if major == 3:
            try:
                return self.take(arg).decode("utf-8")
            except UnicodeDecodeError as exc:
                raise WebAuthnError("invalid text in passkey data") from exc
        if major == 4:
            if arg > MAX_ITEMS:
                raise WebAuthnError("passkey data has too many items")
            return [self.value(depth + 1) for _ in range(arg)]
        if major == 5:
            if arg > MAX_ITEMS:
                raise WebAuthnError("passkey data has too many items")
            result: dict = {}
            for _ in range(arg):
                key = self.value(depth + 1)
                if not isinstance(key, (int, str)) or isinstance(key, bool):
                    raise WebAuthnError("unsupported CBOR map key")
                if key in result:
                    raise WebAuthnError("duplicate key in passkey data")
                result[key] = self.value(depth + 1)
            return result
        raise WebAuthnError("unsupported CBOR value")  # major 6: tags


def cbor_decode_prefix(data: bytes) -> tuple[object, int]:
    """The first CBOR item and the number of bytes it used (authenticator data continues after it)."""
    reader = _Reader(bytes(data))
    value = reader.value()
    return value, reader.pos


def cbor_decode(data: bytes) -> object:
    value, used = cbor_decode_prefix(data)
    if used != len(data):
        raise WebAuthnError("trailing bytes after passkey data")
    return value


# --- authenticator data, COSE keys ----------------------------------------------------------------------


@dataclass(frozen=True)
class AuthData:
    rp_id_hash: bytes
    flags: int
    sign_count: int
    credential_id: bytes | None = None
    public_key: bytes | None = None  # the COSE key as received (CBOR), stored as is


def parse_auth_data(data: bytes) -> AuthData:
    if not isinstance(data, (bytes, bytearray)) or not 37 <= len(data) <= MAX_INPUT:
        raise WebAuthnError("malformed authenticator data")
    data = bytes(data)
    rp_id_hash, flags = data[:32], data[32]
    sign_count = struct.unpack(">I", data[33:37])[0]
    rest, credential_id, public_key = data[37:], None, None
    if flags & FLAG_AT:
        if len(rest) < 18:
            raise WebAuthnError("malformed authenticator data")
        length = struct.unpack(">H", rest[16:18])[0]
        if not 1 <= length <= MAX_CREDENTIAL_ID or len(rest) < 18 + length:
            raise WebAuthnError("malformed authenticator data")
        credential_id = rest[18:18 + length]
        key, used = cbor_decode_prefix(rest[18 + length:])
        if not isinstance(key, dict):
            raise WebAuthnError("malformed credential key")
        public_key = rest[18 + length:18 + length + used]
        rest = rest[18 + length + used:]
    if flags & FLAG_ED:
        extensions = cbor_decode(rest)
        if not isinstance(extensions, dict):
            raise WebAuthnError("malformed authenticator extensions")
        rest = b""
    if rest:
        raise WebAuthnError("trailing bytes in authenticator data")
    return AuthData(rp_id_hash, flags, sign_count, credential_id, public_key)


def cose_algorithm(cose: bytes) -> int:
    """The algorithm of a COSE key after checking its shape; refuses everything else."""
    key = cbor_decode(cose)
    if not isinstance(key, dict):
        raise WebAuthnError("malformed credential key")
    kty, alg = key.get(1), key.get(3)
    if alg == ALG_ES256 and kty == 2 and key.get(-1) == 1 and _sized(key.get(-2), 32) and _sized(key.get(-3), 32):
        return alg
    if alg == ALG_EDDSA and kty == 1 and key.get(-1) == 6 and _sized(key.get(-2), 32):
        return alg
    n, e = key.get(-1), key.get(-2)
    if (alg == ALG_RS256 and kty == 3 and isinstance(n, bytes) and 256 <= len(n) <= 512
            and isinstance(e, bytes) and 1 <= len(e) <= 8):
        return alg
    raise WebAuthnError("unsupported passkey algorithm")


def _sized(value: object, size: int) -> bool:
    return isinstance(value, bytes) and len(value) == size


def verify_signature(cose: bytes, signature: bytes, signed: bytes) -> bool:
    """Check `signature` over `signed` with the COSE key. Needs `cryptography` (the web extra)."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    alg = cose_algorithm(cose)
    key = cbor_decode(cose)
    assert isinstance(key, dict)
    try:
        if alg == ALG_ES256:
            point = ec.EllipticCurvePublicNumbers(int.from_bytes(key[-2], "big"), int.from_bytes(key[-3], "big"),
                                                  ec.SECP256R1()).public_key()
            point.verify(signature, signed, ec.ECDSA(hashes.SHA256()))
        elif alg == ALG_EDDSA:
            Ed25519PublicKey.from_public_bytes(key[-2]).verify(signature, signed)
        else:
            public = rsa.RSAPublicNumbers(int.from_bytes(key[-2], "big"), int.from_bytes(key[-1], "big")).public_key()
            public.verify(signature, signed, padding.PKCS1v15(), hashes.SHA256())
    except (InvalidSignature, ValueError):
        return False
    return True


# --- ceremonies -----------------------------------------------------------------------------------------


@dataclass(frozen=True)
class NewCredential:
    credential_id: bytes
    public_key: bytes  # COSE, CBOR as received
    algorithm: int
    sign_count: int


def _client_data(raw: bytes, kind: str, challenge: bytes, origin: str) -> None:
    if not isinstance(raw, (bytes, bytearray)) or len(raw) > MAX_CLIENT_DATA:
        raise WebAuthnError("malformed client data")
    try:
        data = json.loads(bytes(raw).decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise WebAuthnError("malformed client data") from exc
    if not isinstance(data, dict) or data.get("type") != kind:
        raise WebAuthnError("wrong passkey ceremony")
    sent = data.get("challenge")
    try:
        sent_bytes = unb64url(sent, 256)
    except WebAuthnError:
        sent_bytes = b""
    if not hmac.compare_digest(sent_bytes, challenge):
        raise WebAuthnError("the passkey challenge does not match")
    if data.get("origin") != origin or data.get("crossOrigin") is True:
        raise WebAuthnError("the passkey answer came from another origin")


def _flags(auth: AuthData, rp_id: str) -> None:
    if not hmac.compare_digest(auth.rp_id_hash, hashlib.sha256(rp_id.encode()).digest()):
        raise WebAuthnError("the passkey belongs to another site")
    if not auth.flags & FLAG_UP or not auth.flags & FLAG_UV:
        raise WebAuthnError("the passkey did not verify the person")


def verify_registration(client_data_json: bytes, attestation_object: bytes, challenge: bytes, origin: str,
                        rp_id: str) -> NewCredential:
    _client_data(client_data_json, "webauthn.create", challenge, origin)
    attestation = cbor_decode(attestation_object)
    if not isinstance(attestation, dict) or not isinstance(attestation.get("fmt"), str):
        raise WebAuthnError("malformed attestation")
    raw_auth = attestation.get("authData")
    if not isinstance(raw_auth, bytes):
        raise WebAuthnError("malformed attestation")
    auth = parse_auth_data(raw_auth)
    _flags(auth, rp_id)
    if not auth.flags & FLAG_AT or auth.credential_id is None or auth.public_key is None:
        raise WebAuthnError("the passkey sent no credential")
    algorithm = cose_algorithm(auth.public_key)
    return NewCredential(auth.credential_id, auth.public_key, algorithm, auth.sign_count)


def verify_assertion(client_data_json: bytes, authenticator_data: bytes, signature: bytes, challenge: bytes,
                     origin: str, rp_id: str, public_key: bytes, stored_count: int) -> int:
    """The new signature counter after a valid sign-in; raises WebAuthnError otherwise."""
    _client_data(client_data_json, "webauthn.get", challenge, origin)
    auth = parse_auth_data(authenticator_data)
    _flags(auth, rp_id)
    if not isinstance(signature, (bytes, bytearray)) or not 1 <= len(signature) <= 1024:
        raise WebAuthnError("malformed passkey signature")
    signed = bytes(authenticator_data) + hashlib.sha256(bytes(client_data_json)).digest()
    if not verify_signature(public_key, bytes(signature), signed):
        raise WebAuthnError("the passkey signature does not match")
    if (auth.sign_count or stored_count) and auth.sign_count <= stored_count:
        raise WebAuthnError("the passkey counter went backwards (possibly a copied key)")
    return auth.sign_count
