"""Web push for approvals and warnings, with `cryptography` only (design gate G5).

- VAPID (RFC 8292): one P-256 key pair per installation in state_dir/web/vapid.json (0600); every
  request carries `Authorization: vapid t=<JWT ES256>, k=<public key>` with an audience of the push
  service's origin and an expiry of at most 24 hours (12 hours here).
- Encryption (RFC 8291, `aes128gcm` from RFC 8188): ECDH P-256 with the browser's key, HKDF-SHA-256
  with its auth secret, AES-128-GCM, one record. Checked against the example of RFC 8291 section 5.
- The browser's subscription names the URL to post to. That is outside input, so only the known push
  services are allowed (FCM, Mozilla, Apple, Windows): https, port 443, no IP literals, no redirects.
  Nothing else can be reached through a subscription (no SSRF).
- A notice holds only a title and a grouping tag ("approval waiting"), never mail content or an id that
  opens anything; the app fetches details after sign-in.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
import json
import logging
import os
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from ..statefiles import read_private_json, write_private_json

log = logging.getLogger(__name__)

VAPID_FILE = "vapid.json"
RECORD_SIZE = 4096
TOKEN_LIFETIME_S = 12 * 3600
MAX_PAYLOAD = 3000  # well below the 4 KiB push services accept after encryption overhead
PUSH_HOSTS = ("fcm.googleapis.com", "updates.push.services.mozilla.com")
PUSH_SUFFIXES = (".push.apple.com", ".notify.windows.com")


class PushError(ValueError):
    """A subscription or notice that cannot be used; never echoes keys."""


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def unb64url(text: object) -> bytes:
    if not isinstance(text, str) or len(text) > 400:
        raise PushError("malformed key")
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (ValueError, TypeError) as exc:
        raise PushError("malformed key") from exc


def check_endpoint(url: object) -> str:
    """The subscription URL if it points to a known push service, else PushError."""
    if not isinstance(url, str) or len(url) > 1000 or not all("!" <= c <= "~" for c in url):
        raise PushError("push endpoint not allowed")  # spaces, control or non-ASCII characters cannot be posted to
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise PushError("push endpoint not allowed") from exc
    host = (parts.hostname or "").lower().rstrip(".")
    known = host in PUSH_HOSTS or any(host.endswith(s) and len(host) > len(s) for s in PUSH_SUFFIXES)
    if parts.scheme != "https" or port not in (None, 443) or parts.username or parts.password or not known:
        raise PushError("push endpoint not allowed")
    return url


# --- keys -----------------------------------------------------------------------------------------------


def _ec():
    from cryptography.hazmat.primitives.asymmetric import ec

    return ec


def _public_bytes(public_key) -> bytes:  # noqa: ANN001 - EllipticCurvePublicKey
    from cryptography.hazmat.primitives import serialization

    return public_key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)


def _private_from_scalar(scalar: bytes):  # noqa: ANN202
    ec = _ec()
    return ec.derive_private_key(int.from_bytes(scalar, "big"), ec.SECP256R1())


@dataclass(frozen=True)
class VapidKeys:
    private_scalar: bytes
    public: bytes  # uncompressed point, 65 bytes

    @classmethod
    def load_or_create(cls, state_dir: Path) -> "VapidKeys":
        directory = Path(state_dir) / "web"
        data = read_private_json(directory, VAPID_FILE, 4096, 1)
        if data is not None:
            try:
                keys = cls(unb64url(data.get("private")), unb64url(data.get("public")))
                if _public_bytes(_private_from_scalar(keys.private_scalar).public_key()) == keys.public:
                    return keys
            except (PushError, ValueError):
                pass
            raise PushError("vapid.json is damaged; move it away to create new keys (subscriptions renew)")
        if os.path.lexists(directory / VAPID_FILE):  # unreadable: never replace it silently (T-51)
            raise PushError("vapid.json is unreadable; check its owner and rights, or move it away for new keys")
        private = _ec().generate_private_key(_ec().SECP256R1())
        scalar = private.private_numbers().private_value.to_bytes(32, "big")
        keys = cls(scalar, _public_bytes(private.public_key()))
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not write_private_json(directory, VAPID_FILE, {"version": 1, "private": b64url(keys.private_scalar),
                                                          "public": b64url(keys.public)}):
            raise PushError("could not save the push keys")
        return keys

    @property
    def public_b64(self) -> str:
        return b64url(self.public)


def vapid_header(endpoint: str, keys: VapidKeys, subject: str, now: float | None = None) -> str:
    """`vapid t=<JWT>, k=<key>` for one push service (RFC 8292)."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

    parts = urllib.parse.urlsplit(check_endpoint(endpoint))
    claims = {"aud": f"{parts.scheme}://{parts.netloc}", "exp": int((time.time() if now is None else now)
                                                                     + TOKEN_LIFETIME_S), "sub": subject}
    signing_input = (b64url(json.dumps({"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode()) + "."
                     + b64url(json.dumps(claims, separators=(",", ":")).encode()))
    der = _private_from_scalar(keys.private_scalar).sign(signing_input.encode(), _ec().ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(der)
    token = signing_input + "." + b64url(r.to_bytes(32, "big") + s.to_bytes(32, "big"))
    return f"vapid t={token}, k={keys.public_b64}"


# --- encryption (RFC 8291 / RFC 8188) -------------------------------------------------------------------


def _hmac(key: bytes, data: bytes) -> bytes:
    return hmac.new(key, data, hashlib.sha256).digest()


def encrypt(plaintext: bytes, ua_public_b64: str, auth_secret_b64: str, *, as_private_scalar: bytes | None = None,
            salt: bytes | None = None) -> bytes:
    """The `aes128gcm` body for one push message. Sender key and salt are fresh unless given (tests)."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    ec = _ec()
    ua_public, auth_secret = unb64url(ua_public_b64), unb64url(auth_secret_b64)
    if len(ua_public) != 65 or ua_public[0] != 4 or len(auth_secret) != 16:
        raise PushError("malformed subscription keys")
    if len(plaintext) > MAX_PAYLOAD:
        raise PushError("push message too long")
    try:
        receiver = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_public)
    except ValueError as exc:
        raise PushError("malformed subscription keys") from exc
    sender = (_private_from_scalar(as_private_scalar) if as_private_scalar is not None
              else ec.generate_private_key(ec.SECP256R1()))
    as_public = _public_bytes(sender.public_key())
    salt = os.urandom(16) if salt is None else salt
    ecdh_secret = sender.exchange(ec.ECDH(), receiver)
    prk_key = _hmac(auth_secret, ecdh_secret)
    ikm = _hmac(prk_key, b"WebPush: info\x00" + ua_public + as_public + b"\x01")
    prk = _hmac(salt, ikm)
    cek = _hmac(prk, b"Content-Encoding: aes128gcm\x00\x01")[:16]
    nonce = _hmac(prk, b"Content-Encoding: nonce\x00\x01")[:12]
    header = salt + struct.pack(">I", RECORD_SIZE) + bytes([len(as_public)]) + as_public
    return header + AESGCM(cek).encrypt(nonce, plaintext + b"\x02", None)


# --- sending --------------------------------------------------------------------------------------------


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # noqa: ANN002, ANN003
        return None  # a push service never needs a redirect; following one would leave the allowlist


_OPENER = urllib.request.build_opener(_NoRedirect)


def send(subscription: dict, title: str, ref: str, keys: VapidKeys, subject: str, *, ttl_s: int = 3600,
         opener=None, timeout_s: float = 10, body: str | None = None) -> str:  # noqa: ANN001 - opener for tests
    """Post one notice. Returns "ok", "gone" (404/410: drop the subscription) or "failed".
    `body` is optional; the payload stays `{title, ref}` without it (approval notices)."""
    endpoint = check_endpoint(subscription.get("endpoint"))
    fields = {"title": str(title)[:120], "ref": str(ref)[:64]}
    if body is not None:
        fields["body"] = str(body)[:200]
    payload = json.dumps(fields, ensure_ascii=False).encode()
    body = encrypt(payload, subscription.get("p256dh"), subscription.get("auth"))
    request = urllib.request.Request(endpoint, data=body, method="POST", headers={
        "Content-Encoding": "aes128gcm", "Content-Type": "application/octet-stream", "TTL": str(int(ttl_s)),
        "Urgency": "high", "Authorization": vapid_header(endpoint, keys, subject)})
    try:
        with (opener or _OPENER).open(request, timeout=timeout_s) as response:
            return "ok" if 200 <= response.status < 300 else "failed"
    except urllib.error.HTTPError as exc:
        return "gone" if exc.code in (404, 410) else "failed"
    except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError):
        return "failed"  # also an endpoint the HTTP client itself refuses, or an answer that is no HTTP


# --- subscriptions and sending (L1-7, part 2) -----------------------------------------------------------

PUSH_FILE = "push.json"
MAX_SUBSCRIPTIONS_PER_PERSON = 5
TITLES = {"de": "Freigabe wartet", "en": "Approval waiting"}

# Security notices (2d): a fixed vocabulary, so a notice can never carry an address, a code or a name.
# code -> (German title, English title); the body is only "at <time>" plus a fixed sentence.
NOTICE_TITLES = {
    "signin": ("Neue Anmeldung", "New sign-in"),
    "code_lock": ("Zu viele falsche Codes", "Too many wrong codes"),
    "code_unlock": ("Code-Sperre aufgehoben", "Code lock lifted"),
    "second_factor": ("Falsche Codes bei der Anmeldung", "Wrong codes at sign-in"),
    "recovery": ("Wiederherstellungscode benutzt", "Recovery code used"),
    "settings": ("Einstellungen geändert", "Settings changed"),
    "passkey_add": ("Passkey hinzugefügt", "Passkey added"),
    "passkey_remove": ("Passkey entfernt", "Passkey removed"),
    "signout_all": ("Überall abgemeldet", "Signed out everywhere"),
    "account": ("Konto eingerichtet", "Account set up"),
    "push_add": ("Neues Gerät für Hinweise", "New device for notices"),
}
NOTICE_BODIES = {"de": "Um {time} Uhr. Wenn du das nicht warst, öffne die App und prüfe die Anmeldungen.",
                 "en": "At {time}. If this was not you, open the app and check the sign-ins."}
NOTICE_KEY_WINDOW_S = 60 * 60   # the same key once per hour per person, as Notifier does for LIMITED_KINDS
NOTICE_RATE_WINDOW_S = 10 * 60  # and at most this many per person and window
NOTICE_RATE_LIMIT = 10
IDLE_S = 30  # the sender thread ends after this long without a job


def check_subscription(data: object) -> dict:
    """{endpoint, p256dh, auth} from the browser's PushSubscription JSON, or PushError."""
    if not isinstance(data, dict):
        raise PushError("malformed subscription")
    keys = data.get("keys") if isinstance(data.get("keys"), dict) else {}
    endpoint = check_endpoint(data.get("endpoint"))
    p256dh, auth_secret = keys.get("p256dh"), keys.get("auth")
    if len(unb64url(p256dh)) != 65 or len(unb64url(auth_secret)) != 16:
        raise PushError("malformed subscription keys")
    return {"endpoint": endpoint, "p256dh": p256dh, "auth": auth_secret}


class Subscriptions:
    """push.json: per person at most MAX_SUBSCRIPTIONS_PER_PERSON browsers (0600, locked writes)."""

    def __init__(self, state_dir: Path) -> None:
        from .auth import _LockedFile  # one locking and last-good scheme for all web files

        self.file = _LockedFile(state_dir, PUSH_FILE, lambda: {"version": 1, "people": {}})

    def _people(self, data: dict) -> dict:
        people = data.get("people")
        if not isinstance(people, dict):
            people = data["people"] = {}
        return people

    def add(self, person: str, subscription: dict) -> None:
        def change(data: dict) -> None:
            people = self._people(data)
            for name, subs in people.items():  # one browser belongs to the person who subscribed last
                if isinstance(subs, list):
                    people[name] = [s for s in subs if isinstance(s, dict)
                                    and s.get("endpoint") != subscription["endpoint"]]
            mine = people.get(person) if isinstance(people.get(person), list) else []
            people[person] = [*mine, {**subscription, "created": int(time.time())}][-MAX_SUBSCRIPTIONS_PER_PERSON:]

        self.file.update(change)

    def remove(self, person: str, endpoint: str) -> bool:
        def change(data: dict) -> bool:
            mine = self._people(data).get(person, [])
            kept = [s for s in mine if isinstance(s, dict) and s.get("endpoint") != endpoint]
            self._people(data)[person] = kept
            return len(kept) != len(mine)

        return bool(self.file.update(change))

    def remove_all(self, person: str) -> int:
        """Forget every browser of a person (signed out everywhere, account reset)."""
        def change(data: dict) -> int:
            mine = self._people(data).pop(person, None)
            return len(mine) if isinstance(mine, list) else 0

        return int(self.file.update(change))

    def all(self) -> list[tuple[str, dict]]:
        people = self._people(self.file.read())
        return [(person, s) for person, subs in people.items() if isinstance(subs, list)
                for s in subs if isinstance(s, dict)]


class PushSender:
    """One background thread posts notices, so a slow push service never delays an approval or a sign-in."""

    def __init__(self, subscriptions: Subscriptions, keys: VapidKeys, subject: str, language: str = "en",
                 may_receive=lambda person, ref="": True, opener=None, recipients=None,  # noqa: ANN001
                 clock=time.monotonic, stats=None) -> None:  # noqa: ANN001 - notify_stats.NotifyStats
        import queue

        self.stats = stats  # ML-C: counts the verdicts of `notice` (kind "push"); None keeps no numbers
        self.subscriptions, self.keys, self.subject = subscriptions, keys, subject
        self.language = language if language in TITLES else "en"
        self.title = TITLES[self.language]
        self.may_receive = may_receive
        self.recipients = recipients or (lambda person: {person} if person else set())
        self.opener = opener
        self.clock = clock
        self._queue: "queue.Queue[tuple]" = queue.Queue(maxsize=100)
        self._thread: "threading.Thread | None" = None
        self._lock = threading.Lock()
        self._seen: dict[tuple[str, str], float] = {}  # (person, key) -> last notice
        self._recent: dict[str, list[float]] = {}      # person -> times of the last notices

    def _start(self) -> None:
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._run, daemon=True, name="web-push")
                self._thread.start()

    def approval_listener(self, kind: str, entry) -> None:  # noqa: ANN001 - remote.PendingApproval
        if kind != "new":
            return
        try:
            self._queue.put_nowait(("approval", entry.id))
        except Exception:  # noqa: BLE001 - a full queue drops the notice, never the approval
            return
        self._start()

    def _run(self) -> None:
        import queue

        while True:
            try:
                job = self._queue.get(timeout=IDLE_S)
            except queue.Empty:
                with self._lock:  # a job queued just now either is seen here or finds no thread in _start
                    if not self._queue.empty():
                        continue
                    self._thread = None
                    return
            try:
                if job[0] == "approval":
                    self.deliver(job[1])
                else:
                    self._deliver_notice(*job[1:])
            except Exception:  # noqa: BLE001 - one bad job never ends the sender
                continue

    def deliver(self, ref: str) -> int:
        """Send one notice to every allowed subscription; drops the ones the service reports gone."""
        # the push service and the browser get a hash to group by, never the id that opens /approve/<id>
        tag, sent = hashlib.sha256(ref.encode()).hexdigest()[:16], 0
        for person, sub in self.subscriptions.all():
            if not self.may_receive(person, ref):
                continue
            sent += self._post(person, sub, self.title, tag) == "ok"
        return sent

    def _post(self, person: str, sub: dict, title: str, ref: str, body: str | None = None) -> str:
        try:
            result = send(sub, title, ref, self.keys, self.subject, opener=self.opener, body=body)
        except PushError:
            result = "gone"  # a stored subscription that no longer passes the checks
        except Exception as exc:  # noqa: BLE001 - one bad subscription never keeps the notice from the next one
            log.warning("web push failed: %s", type(exc).__name__)
            result = "failed"
        if result == "gone":
            try:
                self.subscriptions.remove(person, str(sub.get("endpoint")))
            except OSError as exc:
                log.warning("push subscription not removed: %s", type(exc).__name__)
        return result

    # --- security notices (2d) ---

    def notice(self, code: str, person: str, key: str | None = None, fallback=None) -> str:  # noqa: ANN001
        """Queue a security notice for `person` and the people `recipients(person)` adds (the owners).

        Returns "none" when nobody concerned has a subscription (the caller uses its other channel), "limited"
        when the same key was sent within the hour or the rate cap is reached (nothing goes out), else "queued".
        `fallback` runs in the background thread when no subscription accepted the notice. Never raises."""
        try:
            if code not in NOTICE_TITLES:
                return "none"
            people = set(self.recipients(person)) | ({person} if person else set())
            targets = [(p, s) for p, s in self.subscriptions.all() if p in people]
            if not targets:
                return "none"
            if not self._allow(sorted(people), key or code + ":" + person):
                if self.stats is not None:
                    self.stats.count("push", "limited")
                return "limited"
            when = time.strftime("%H:%M")
            self._queue.put_nowait(("notice", code, targets, when, fallback))
            self._start()
            if self.stats is not None:
                self.stats.count("push", "queued")
            return "queued"
        except Exception:  # noqa: BLE001 - a notice never blocks a sign-in
            return "none"

    def _allow(self, people: list[str], key: str) -> bool:
        now = self.clock()
        with self._lock:
            for p in people:
                recent = [t for t in self._recent.get(p, []) if now - t < NOTICE_RATE_WINDOW_S]
                self._recent[p] = recent
                last = self._seen.get((p, key))
                if (last is not None and now - last < NOTICE_KEY_WINDOW_S) or len(recent) >= NOTICE_RATE_LIMIT:
                    return False
            for p in people:
                self._recent[p].append(now)
                self._seen[(p, key)] = now
        return True

    def _deliver_notice(self, code: str, targets: list, when: str, fallback) -> int:  # noqa: ANN001
        index = 0 if self.language == "de" else 1
        title = NOTICE_TITLES[code][index]
        body = NOTICE_BODIES[self.language].format(time=when)
        sent = sum(self._post(person, sub, title, "n-" + code, body) == "ok" for person, sub in targets)
        if not sent and fallback is not None:
            fallback()
        return sent
