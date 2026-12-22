"""HTTP server: local escalation endpoint, the Twilio webhooks and remote approvals.

Endpoints:
  POST /escalate                          local, `Authorization: Bearer <PA_API_TOKEN>`
  POST /twilio/voice                      Twilio webhook, call start (signature checked)
  POST /twilio/gather                     Twilio webhook, caller input (signature checked)
  GET  /approve/<id>                      approval page behind the one-time link (public)
  POST /approve/<id>                      approve or deny (CSRF token, origin checks)
  POST /internal/approvals                local, bearer: register a remote approval
  GET  /internal/approvals/<id>?wait=N    local, bearer: state of an approval (long poll)
  POST /internal/approvals/<id>/cancel    local, bearer: the agent stopped waiting
  POST /internal/notes                    local, `Authorization: Bearer <note token>`: store a confidential
                                          note, answers its one-time link (confidential.py)
  GET  /note/<id>                         note page behind the one-time link (public): level, area, title
  POST /note/<id>                         approval PIN (CSRF token, origin checks): the text once, then gone
  POST /chat                              tailnet only, `Authorization: Bearer <device token>` (devchat.py)
  GET  /chat/<id>?wait=N                  the same: pick up a reply that took longer
  GET  /healthz                           liveness

Bind to 127.0.0.1 and put a reverse proxy or tunnel in front that forwards only
`/twilio/`, `/approve/` and `/note/` (with the trailing slash) to the outside. `/escalate`
and `/internal/` must never be forwarded. As defense in depth, both answer 404
unless the client is on loopback (or in PA_TRUSTED_CLIENTS, e.g. a container's
bridge gateway) and the request carries no forwarding header, because many
tunnel tools forward the whole port when no path is given.

With PA_BRIEF_TIME set, a separate thread sends the morning brief once per day
(see brief.BriefScheduler). Notices (brief, alerts, task counts, info) go through
one notification layer (notify.Notifier, PA_NOTIFY_<KIND>); an alert is sent after
every escalation decision, asynchronously, so /escalate never waits for it.

With PA_TELEGRAM_TOKEN set and the bot paired (`personal-agent telegram pair`),
serve also runs the Telegram assistant (telegram_bot.TelegramService): long polling
only, outbound HTTPS, no inbound port. Its approvals and console approvals share
one inbox. SIGTERM shuts down cleanly (threads joined, Claude Code processes stopped).
"""

from __future__ import annotations

import hmac
import ipaddress
import json
import logging
import os
import re
import signal
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Callable

from .config import Config, ConfigError
from .conversation import Call, CallRegistry
from .devchat import WAIT_S
from .escalation import EscalationPolicy, Event
from .approval import CONFIRM_WORD, ApprovalRequest, Level
from .audit import record_approval
from .confidential import (
    MAX_NOTE_BODY, NOTE_ID_RE, NOTE_TOKEN_FILE, NoteStore, ensure_note_token, parse_note, render_note_message,
    render_note_page, render_note_text, texts as note_texts,
)
from .notify import Notifier, alert_notice, alert_outcome, resolve_route
from .remote import (
    ID_RE, ORIGIN_RE, TEXTS, ApprovalInbox, DiscordWebhook, NtfyClient, PinLockout, RemoteChannel, render_message,
    render_page,
)
from .status import read_statuses
from .telephony import CallProvider, CallRefused, FakeProvider, TwilioProvider, render_twiml, valid_twilio_signature

if TYPE_CHECKING:
    from .brief import BriefScheduler
    from .devchat import DeviceChat
    from .telegram_bot import TelegramService

log = logging.getLogger(__name__)

MAX_BODY = 8 * 1024
HANGUP_TWIML = '<?xml version="1.0" encoding="UTF-8"?><Response><Hangup/></Response>'
FORWARDING_HEADERS = ("forwarded", "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto", "x-real-ip")
APPROVE_PREFIX = "/approve/"
INTERNAL_PREFIX = "/internal/approvals"
NOTE_PREFIX = "/note/"
NOTES_PATH = "/internal/notes"
MAIL_SEND_PATH = "/internal/mail-send"
CODE_CHECK_TIMEOUT_S = 10
CHAT_PATH = "/chat"
TAILNET_IDENTITY = "tailscale-user-login"  # set by tailscale serve for tailnet traffic, never for Funnel
PAGE_HEADERS = {
    "Cache-Control": "no-store",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    # same-origin, not no-referrer: with no-referrer browsers send `Origin: null` on the form POST.
    # The page loads nothing and links nowhere, so the one-time URL never leaves the origin.
    "Referrer-Policy": "same-origin",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; "
    "frame-ancestors 'none'",
}


def _page_text(language: str, key: str) -> str:
    return TEXTS.get(language, TEXTS["en"])[key]


def _code_check(config: Config) -> "Callable[[str], str] | None":
    """The authenticator code for level-3 approvals, checked by the mail worker (the secret stays there)."""
    if not config.approval_code:
        return None
    from .mail import WorkerError, worker_client

    client = worker_client(config)

    def check(code: str) -> str:
        try:
            response = client.call("verify", {"pin": code}, timeout_s=CODE_CHECK_TIMEOUT_S)
        except WorkerError as exc:
            return exc.code
        if response["ok"]:
            return "ok"
        errors = response.get("errors")
        error = errors[0].get("code") if errors and isinstance(errors[0], dict) else None
        return error if isinstance(error, str) and re.fullmatch(r"[a-z_]{1,24}", error) else "protocol"

    return check


class Agent:
    """Wires policy, provider, call registry and status together."""

    def __init__(
        self, config: Config, provider: CallProvider | None = None, approvals: ApprovalInbox | None = None,
        notifier: Notifier | None = None, telegram: "TelegramService | None" = None,
    ) -> None:
        self.config = config
        self.notifier = notifier
        self.telegram = telegram
        self.device_chat: "DeviceChat | None" = None  # serve starts it with PA_CHAT_DEVICES=on
        if approvals is None and config.remote_approvals:
            approvals = ApprovalInbox(
                DiscordWebhook(config.discord_webhook) if config.discord_webhook else None,
                config.public_approval_url,
                config.language,
                config.approval_timeout_s,
                pin=config.approval_pin,
                route=self.approval_route,
                telegram=telegram.approval_sender if telegram is not None else None,
                on_final=telegram.on_final if telegram is not None else None,
                state_dir=config.state_dir,
                ntfy=self._approval_ntfy(config),
                code_check=_code_check(config),
            )
        self.approvals = approvals
        # Confidential notes (confidential.py): wrong PINs count toward the approval page's lockout.
        lockout = getattr(approvals, "lockout", None)
        self.notes = NoteStore(config.public_approval_url, config.approval_pin,
                               lockout if isinstance(lockout, PinLockout) else PinLockout(config.state_dir))
        self.note_token: str | None = None  # serve reads or creates <state_dir>/note-token
        self.mail_send_lock = threading.Lock()  # one send approval page at a time (POST /internal/mail-send)
        self.policy = EscalationPolicy(
            config.state_dir / "escalation.json",
            config.max_calls_per_day,
            config.min_call_interval_min,
            config.quiet_hours,
        )
        self.calls = CallRegistry()
        if provider is not None:
            self.provider = provider
        elif config.provider == "twilio":
            assert config.twilio is not None and config.public_url
            self.provider = TwilioProvider(config.twilio, config.public_url)
        else:
            self.provider = FakeProvider()

    def statuses(self):
        return read_statuses(self.config.status_dir, self.config.status_max_age_min)

    @staticmethod
    def _approval_ntfy(config: Config) -> NtfyClient | None:
        """The own ntfy topic for approval notices (MB356 2b); its posts carry the own tag (no inbox loop)."""
        if not config.ntfy_url:
            return None
        from .ntfy_inbox import NTFY_OWN
        return NtfyClient(config.ntfy_url, config.ntfy_token, own=NTFY_OWN)

    def approval_route(self) -> str | None:
        """The channel of a console approval right now (PA_NOTIFY_APPROVAL or the default)."""
        if self.telegram is not None:
            ready = self.telegram.target.ready() is None and not self.telegram.hijacked
        else:
            ready = self.notifier.telegram_ready() if self.notifier is not None else False
        route = resolve_route(self.config, "approval", ready)
        return route[0] if route else None

    def new_call(self, event: Event) -> Call:
        assert self.config.call_pin
        return Call(
            pin=self.config.call_pin,
            event_key=event.key,
            event_summary=event.summary,
            event_source=event.source,
            read_statuses=self.statuses,
            acknowledge=self.policy.acknowledge,
            language=self.config.language,
        )

    def escalate(self, event: Event) -> dict:
        try:
            result = self._decide_and_call(event)
        except Exception as exc:  # noqa: BLE001 - a broken policy must not swallow the alert (audit F02)
            log.error("escalation policy failed: %s", type(exc).__name__)
            result = {"called": False, "reason": "policy error"}
        self._alert(event, result)
        return result

    def _decide_and_call(self, event: Event) -> dict:
        if not self.config.escalation_enabled:
            log.info("event %s (%s): call=False, phone escalation is off", event.key, event.severity)
            return {"called": False, "reason": "phone escalation is off"}
        decision = self.policy.decide(event)
        log.info("event %s (%s): call=%s, %s", event.key, event.severity, decision.call, decision.reason)
        if not decision.call:
            return {"called": False, "reason": decision.reason}
        call = self.new_call(event)
        self.calls.add(call)
        assert self.config.call_to
        try:
            self.provider.place_call(self.config.call_to, call.call_id)
        except CallRefused as exc:  # certainly no call: it leaves the daily limit (T-24)
            log.error("the provider refused the call: %s", exc)
            self.policy.call_failed(event.key)
            return {"called": False, "reason": "provider error"}
        except Exception as exc:  # provider errors must not crash the server
            # unclear whether the call went out (e.g. a timeout after sending): it keeps counting
            log.error("placing the call failed: %s", type(exc).__name__)
            return {"called": False, "reason": "provider error"}
        return {"called": True, "reason": decision.reason}

    def _alert(self, event: Event, result: dict) -> None:
        """The alert notice (PA_NOTIFY_ALERT): queued, deduplicated per key; never affects the call."""
        if self.notifier is None:
            return
        try:
            outcome = alert_outcome(bool(result.get("called")), str(result.get("reason", "")), self.config.language)
            self.notifier.send("alert", alert_notice(event, outcome, self.config.language),
                               key=f"{event.severity}:{event.key}")
        except Exception as exc:  # noqa: BLE001 - a notice never changes the call decision
            log.warning("alert notice failed: %s", type(exc).__name__)

    def check_waiting_sessions(self) -> None:
        """Escalate sessions that wait for input longer than configured."""
        limit = self.config.waiting_escalate_min
        if limit <= 0:
            return
        for status in self.statuses():
            if status.state == "waiting" and status.age_minutes() >= limit:
                try:  # one broken session never stops the round for the others
                    self.escalate(
                        Event(
                            key=f"waiting:{status.session_id}",
                            severity="critical",
                            summary=f"{status.project} waits for input since {status.age_minutes()} minutes.",
                            source="session watch",
                        )
                    )
                except Exception as exc:  # noqa: BLE001
                    log.error("session watch: escalating one session failed: %s", type(exc).__name__)


class Handler(BaseHTTPRequestHandler):
    agent: Agent  # set by make_server
    server_version = "personal-agent"
    sys_version = ""
    timeout = 15  # public clients on /approve/ and /twilio/ must not hold a thread forever

    def log_message(self, fmt: str, *args) -> None:  # route through logging, without paths or queries
        try:  # http.server refuses a broken request line before it sets path (and command): log it, do not crash
            path = urllib.parse.urlsplit(getattr(self, "path", "")).path  # as routed: absolute-form is redacted too
        except ValueError:  # e.g. "http://[x/" on a 400: logged without any part of it
            path = "…"
        if path.startswith(APPROVE_PREFIX):
            path = APPROVE_PREFIX + "…"  # the one-time id is a capability
        elif path.startswith(NOTE_PREFIX):
            path = NOTE_PREFIX + "…"  # so is a note id
        elif path.startswith(INTERNAL_PREFIX + "/"):
            path = INTERNAL_PREFIX + "/…" + ("/cancel" if path.endswith("/cancel") else "")
        elif path.startswith(CHAT_PATH + "/"):
            path = CHAT_PATH + "/…"
        log.debug("%s %s", getattr(self, "command", None) or "-", path or "-")

    def _send(self, code: int, body: str, content_type: str, headers: dict[str, str] | None = None) -> None:
        data = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

    def _json(self, code: int, payload: dict) -> None:
        self._send(code, json.dumps(payload), "application/json")

    def _html(self, code: int, body: str) -> None:
        self._send(code, body, "text/html; charset=utf-8", PAGE_HEADERS)

    def _empty(self, code: int) -> None:
        """An error answer without a body (the confidential notes API)."""
        self.send_response(code)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _read_body(self, limit: int = MAX_BODY) -> bytes | None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return None
        if length < 0 or length > limit:
            return None
        return self.rfile.read(length)

    # --- access checks ---

    def _authorized(self) -> bool:
        token = self.agent.config.api_token or ""
        auth = self.headers.get("Authorization", "")
        return bool(token) and hmac.compare_digest(auth.encode(), f"Bearer {token}".encode())

    def _local(self) -> bool:
        """Trusted client (loopback or PA_TRUSTED_CLIENTS) and no forwarding header."""
        try:
            address = ipaddress.ip_address(str(self.client_address[0]).split("%", 1)[0])
        except (ValueError, IndexError):
            return False
        mapped = getattr(address, "ipv4_mapped", None)
        if mapped is not None:
            address = mapped
        trusted = address.is_loopback or any(
            address.version == network.version and address in network
            for network in self.agent.config.trusted_clients
        )
        if not trusted:
            return False
        for name in self.headers.keys():
            lowered = name.lower()
            if lowered in FORWARDING_HEADERS or lowered.startswith("tailscale-"):
                return False
        return True

    # --- routing ---

    def _target(self) -> urllib.parse.SplitResult | None:
        """The request target, or None after a 400 (e.g. "http://[x/" makes urlsplit raise)."""
        try:
            return urllib.parse.urlsplit(self.path)
        except ValueError:
            self._json(400, {"error": "invalid request"})
            return None

    def do_GET(self) -> None:
        parts = self._target()
        if parts is None:
            return
        path = parts.path
        if path == "/healthz":
            self._json(200, {"ok": True})
        elif path.startswith(APPROVE_PREFIX):
            self._approve_page(path[len(APPROVE_PREFIX):])
        elif path.startswith(NOTE_PREFIX):
            self._note_page(path[len(NOTE_PREFIX):])
        elif path.startswith(INTERNAL_PREFIX + "/"):
            self._internal_state(path[len(INTERNAL_PREFIX) + 1:], parts.query)
        elif path.startswith(CHAT_PATH + "/"):
            self._chat_result(path[len(CHAT_PATH) + 1:], parts.query)
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self) -> None:
        parts = self._target()
        if parts is None:
            return
        path = parts.path
        if path == NOTES_PATH:
            self._notes_post()  # reads its own body, and only after the token check
            return
        body = self._read_body()
        if body is None:
            self._json(413, {"error": "body too large or invalid"})
            return
        if path == "/escalate":
            self._escalate(body)
        elif path == CHAT_PATH:
            self._chat_post(body)
        elif path in ("/twilio/voice", "/twilio/gather"):
            self._twilio(path, body)
        elif path.startswith(APPROVE_PREFIX):
            self._approve_post(path[len(APPROVE_PREFIX):], body)
        elif path.startswith(NOTE_PREFIX):
            self._note_post(path[len(NOTE_PREFIX):], body)
        elif path == MAIL_SEND_PATH:
            self._mail_send(body)
        elif path == INTERNAL_PREFIX:
            self._internal_register(body)
        elif path.startswith(INTERNAL_PREFIX + "/") and path.endswith("/cancel"):
            self._internal_cancel(path[len(INTERNAL_PREFIX) + 1:-len("/cancel")])
        else:
            self._json(404, {"error": "not found"})

    def _escalate(self, body: bytes) -> None:
        if not self._local():
            self._json(404, {"error": "not found"})
            return
        if not self._authorized():
            self._json(401, {"error": "unauthorized"})
            return
        try:
            event = Event.from_dict(json.loads(body.decode() or "{}"))
        except RecursionError:  # deeply nested JSON inside the size limit
            self._json(400, {"error": "invalid JSON"})
            return
        except (ValueError, UnicodeDecodeError) as exc:
            self._json(400, {"error": str(exc)})
            return
        self._json(200, self.agent.escalate(event))

    # --- device chat (phone shortcuts), tailnet only ---

    def _chat_device(self) -> str | None:
        """The device name of an allowed /chat request, or None after an answer was sent.

        Off, not from loopback, or without the tailnet identity header (Funnel or a direct
        public request): 404. Then the device token decides (401).
        """
        chat = self.agent.device_chat
        try:
            loopback = ipaddress.ip_address(str(self.client_address[0]).split("%", 1)[0]).is_loopback
        except (ValueError, IndexError):
            loopback = False
        if chat is None or not loopback or not self.headers.get(TAILNET_IDENTITY, "").strip():
            self._json(404, {"error": "not found"})
            return None
        auth = self.headers.get("Authorization", "")
        device = chat.devices.verify(auth[len("Bearer "):]) if auth.startswith("Bearer ") else None
        if device is None:
            self._json(401, {"error": "unauthorized"})
            return None
        return device

    def _chat_post(self, body: bytes) -> None:
        device = self._chat_device()
        if device is None:
            return
        try:
            data = json.loads(body.decode() or "{}")
        except (ValueError, UnicodeDecodeError, RecursionError):
            self._json(400, {"error": "invalid JSON"})
            return
        if not isinstance(data, dict):
            self._json(400, {"error": "invalid JSON"})
            return
        chat = self.agent.device_chat
        code, payload = chat.submit(device, data.get("text"))
        if code == 202:
            code, payload = chat.result(device, payload["id"], WAIT_S)
        self._json(code, payload)

    def _chat_result(self, job_id: str, query: str) -> None:
        device = self._chat_device()
        if device is None:
            return
        try:
            wait = float(urllib.parse.parse_qs(query).get("wait", ["0"])[0])
        except ValueError:
            wait = 0.0
        code, payload = self.agent.device_chat.result(device, job_id, wait)
        self._json(code, payload)

    # --- remote approvals: local API for the chat process ---

    def _internal_guard(self) -> ApprovalInbox | None:
        """The inbox if the caller may use the internal API; otherwise the reply is already sent."""
        if not self._local():
            self._json(404, {"error": "not found"})
            return None
        if not self._authorized():
            self._json(401, {"error": "unauthorized"})
            return None
        if self.agent.approvals is None:
            self._json(503, {"error": "remote approvals not configured"})
            return None
        return self.agent.approvals

    def _internal_register(self, body: bytes) -> None:
        inbox = self._internal_guard()
        if inbox is None:
            return
        try:
            data = json.loads(body.decode() or "{}")
        except (ValueError, UnicodeDecodeError, RecursionError):
            data = None
        if not isinstance(data, dict):
            self._json(400, {"error": "invalid request"})
            return
        level, timeout_s = data.get("level"), data.get("timeout_s")
        tool_name, summary = data.get("tool_name"), data.get("summary")
        origin, context = data.get("origin", "chat"), data.get("context", False)
        if (
            type(level) is not int or level not in (2, 3)
            or type(timeout_s) is not int or not 1 <= timeout_s <= 3600
            or not isinstance(tool_name, str) or not tool_name or len(tool_name) > 200
            or not isinstance(summary, str) or len(summary) > 2000
            or not isinstance(origin, str) or not ORIGIN_RE.fullmatch(origin)
            or type(context) is not bool
        ):
            self._json(400, {"error": "invalid request"})
            return
        entry = inbox.register(tool_name, level, summary, timeout_s, origin=origin, context=context)
        if entry is None:
            self._json(429, {"error": "not available"})
            return
        self._json(200, {"id": entry.id, "via": entry.via})

    def _internal_state(self, approval_id: str, query: str) -> None:
        inbox = self._internal_guard()
        if inbox is None:
            return
        if not ID_RE.fullmatch(approval_id):
            self._json(404, {"error": "not found"})
            return
        try:
            raw = (urllib.parse.parse_qs(query, max_num_fields=5).get("wait") or ["0"])[0]
            wait = max(0, min(int(raw), 30))
        except ValueError:
            wait = 0
        state = inbox.wait(approval_id, wait)
        if state is None:
            self._json(404, {"error": "not found"})
            return
        self._json(200, {"state": state})

    def _internal_cancel(self, approval_id: str) -> None:
        inbox = self._internal_guard()
        if inbox is None:
            return
        if not ID_RE.fullmatch(approval_id) or not inbox.cancel(approval_id):
            self._json(404, {"error": "not found"})
            return
        self._json(200, {"cancelled": True})

    # --- mail send: local API (Mail-Hub stage 5, hardened worker) ---

    def _mail_send(self, body: bytes) -> None:
        """Send one own draft after a level-3 approval whose page also asks for the send code.

        `mail send` asks serve to do it because only serve shows the one-time page: the send code goes
        from that form to the mail worker's stdin and nowhere else. The answer waits for the approval.
        """
        from .mail import REF_RE, MailService

        inbox = self._internal_guard()
        if inbox is None:
            return
        try:
            data = json.loads(body.decode() or "{}")
        except (ValueError, UnicodeDecodeError, RecursionError):
            data = None
        ref = data.get("ref") if isinstance(data, dict) else None
        if not isinstance(ref, str) or set(data) != {"ref"} or not REF_RE.fullmatch(ref):
            self._json(400, {"error": "invalid request"})
            return
        service = MailService.from_config(self.agent.config)
        if service is None:
            self._json(503, {"error": "mail is not configured"})
            return
        if not self.agent.mail_send_lock.acquire(blocking=False):
            self._json(429, {"error": "another send is waiting for its approval"})
            return
        timeout_s = self.agent.config.approval_timeout_s

        def approve(summary: str) -> str | bool:
            page = RemoteChannel.page_summary(ApprovalRequest(
                tool_name="mail_send", level=Level.DANGER, summary=summary, tool_use_id=None, scope_label="mail"))
            if len(page) > 2000:  # the page shows everything that goes out, or nothing is asked
                self._audit_send(inbox, False, "not asked: the text does not fit on the approval page")
                return False
            code = inbox.ask_send_pin("mail_send", page, timeout_s)
            self._audit_send(inbox, bool(code), "approved on the one-time page" if code
                             else "denied, expired or no approval page available")
            return code or False

        try:
            text, error = service.send_draft(ref, approve, on_wrong_code=inbox.lockout.record_wrong)
        except Exception as exc:  # noqa: BLE001 - the caller gets an answer, the log the type only
            log.warning("mail send failed: %s", type(exc).__name__)
            self._json(500, {"error": "internal error"})
            return
        finally:
            self.agent.mail_send_lock.release()
        self._json(200, {"text": text, "error": bool(error)})

    def _audit_send(self, inbox: ApprovalInbox, allow: bool, reason: str) -> None:
        """One audit line per asked send: no recipient, subject or code. A full disk never stops the answer."""
        try:
            record_approval(self.agent.config.state_dir, scope="mail", channel=inbox.page_route(), tool="mail_send",
                            level=int(Level.DANGER), allow=allow, reason=reason)
        except (OSError, ValueError) as exc:
            log.warning("audit log failed: %s", type(exc).__name__)

    # --- confidential notes: local API (confidential.py) ---

    def _notes_post(self) -> None:
        """Store a note. 404 like every /internal/ route off loopback; other errors carry no body.

        The body (up to MAX_NOTE_BODY, more than the generic 8 KiB) is read only after the
        access checks: a caller without the token never makes the server read 100 KiB.
        """
        if not self._local():
            self._json(404, {"error": "not found"})
            return
        token = self.agent.note_token
        if not token:  # the token file is missing or was refused at start: the endpoint is off
            self._empty(503)
            return
        auth = self.headers.get("Authorization", "")
        if not hmac.compare_digest(auth.encode("utf-8", "replace"), f"Bearer {token}".encode()):
            self._empty(401)
            return
        store = self.agent.notes
        if not store.ready:  # no PA_PUBLIC_APPROVAL_URL or no PA_APPROVAL_PIN
            self._empty(503)
            return
        body = self._read_body(MAX_NOTE_BODY)
        if body is None:
            self._empty(413)
            return
        fields = parse_note(body)
        if fields is None:
            self._empty(400)
            return
        note = store.add(**fields)
        if note is None:
            self._empty(429)
            return
        self._json(201, {"id": note.id, "link": store.link(note), "expires": int(note.expires_at)})

    # --- remote approvals: the public page ---

    def _language(self) -> str:
        return self.agent.config.language

    def _not_found_page(self) -> None:
        # One generic answer for unknown, malformed, expired and used ids: no oracle.
        self._html(404, render_message(_page_text(self._language(), "invalid"), self._language()))

    def _approve_page(self, approval_id: str) -> None:
        inbox = self.agent.approvals
        entry = inbox.get(approval_id) if inbox is not None and ID_RE.fullmatch(approval_id) else None
        if entry is None:
            self._not_found_page()
            return
        self._html(200, render_page(entry, self._language()))

    def _origin_ok(self) -> bool:
        origin = self.headers.get("Origin")
        if origin is not None:
            public = urllib.parse.urlsplit(self.agent.config.public_approval_url or "")
            expected = f"{public.scheme}://{public.netloc}".lower()
            if not public.netloc or origin.strip().lower() != expected:
                return False
        site = self.headers.get("Sec-Fetch-Site")
        return site is None or site.strip().lower() in ("same-origin", "none")

    def _approve_post(self, approval_id: str, body: bytes) -> None:
        inbox = self.agent.approvals
        language = self._language()
        if inbox is None or not ID_RE.fullmatch(approval_id):
            self._not_found_page()
            return
        content_type = self.headers.get("Content-Type", "")
        if not content_type.lower().startswith("application/x-www-form-urlencoded"):
            self._html(415, render_message(_page_text(language, "rejected"), language))
            return
        if not self._origin_ok():
            self._html(403, render_message(_page_text(language, "rejected"), language))
            return
        try:
            form = urllib.parse.parse_qs(body.decode("utf-8"), keep_blank_values=True, max_num_fields=10)
        except (ValueError, UnicodeDecodeError):
            self._html(400, render_message(_page_text(language, "rejected"), language))
            return

        def field(name: str) -> str:
            values = form.get(name) or [""]
            return values[0]

        decision = field("decision")
        if decision not in ("allow", "deny"):
            self._html(400, render_message(_page_text(language, "rejected"), language))
            return
        outcome = inbox.resolve(approval_id, field("csrf"), decision, field("confirm"), field("pin"),
                                field("send_pin"))
        if outcome == "ok":
            self._html(200, render_message(_page_text(language, "approved" if decision == "allow" else "denied"), language))
        elif outcome in ("need_confirm", "need_send_pin", "need_code", "bad_pin", "bad_code", "used_code",
                         "code_unavailable"):
            entry = inbox.get(approval_id)
            if entry is None:
                self._not_found_page()
                return
            if outcome == "need_confirm":
                error = _page_text(language, "need_confirm").format(word=CONFIRM_WORD)
            elif outcome in ("bad_pin", "bad_code"):
                error = _page_text(language, outcome).format(left=inbox.pin_attempts_left(entry))
            else:
                error = _page_text(language, outcome)
            self._html(200, render_page(entry, language, error))
        elif outcome in ("locked", "pin_disabled", "code_locked"):
            self._html(403, render_message(_page_text(language, outcome), language))
        elif outcome == "checking":
            self._html(409, render_message(_page_text(language, outcome), language))
        elif outcome == "bad_csrf":
            self._html(403, render_message(_page_text(language, "rejected"), language))
        elif outcome == "bad_request":
            self._html(400, render_message(_page_text(language, "rejected"), language))
        else:
            self._not_found_page()

    # --- confidential notes: the public page ---

    def _note_page(self, note_id: str) -> None:
        note = self.agent.notes.get(note_id) if NOTE_ID_RE.fullmatch(note_id) else None
        if note is None:
            self._not_found_page()  # the same neutral page as for approvals
            return
        self._html(200, render_note_page(note, self._language()))

    def _note_post(self, note_id: str, body: bytes) -> None:
        """The approval PIN shows the text once; the same type, origin and CSRF checks as /approve/."""
        store = self.agent.notes
        language = self._language()
        if not NOTE_ID_RE.fullmatch(note_id):
            self._not_found_page()
            return
        content_type = self.headers.get("Content-Type", "")
        if not content_type.lower().startswith("application/x-www-form-urlencoded"):
            self._html(415, render_note_message("rejected", language))
            return
        if not self._origin_ok():
            self._html(403, render_note_message("rejected", language))
            return
        try:
            form = urllib.parse.parse_qs(body.decode("utf-8"), keep_blank_values=True, max_num_fields=10)
        except (ValueError, UnicodeDecodeError):
            self._html(400, render_note_message("rejected", language))
            return

        def field(name: str) -> str:
            values = form.get(name) or [""]
            return values[0]

        outcome, note = store.open(note_id, field("csrf"), field("pin"))
        if outcome == "ok" and note is not None:
            self._html(200, render_note_text(note, language))
        elif outcome == "bad_pin" and note is not None:
            error = note_texts(language)["bad_pin"].format(left=store.attempts_left(note))
            self._html(200, render_note_page(note, language, error))
        elif outcome in ("locked", "disabled"):
            self._html(403, render_note_message(outcome, language))
        elif outcome == "bad_csrf":
            self._html(403, render_note_message("rejected", language))
        else:
            self._not_found_page()

    def _twilio(self, path: str, body: bytes) -> None:
        config = self.agent.config
        # empty fields count for the signature too (Tiefen-Audit T-03)
        form = urllib.parse.parse_qs(body.decode(errors="replace"), keep_blank_values=True)
        params = {k: v[0] for k, v in form.items()}
        if config.provider == "twilio":
            assert config.twilio is not None
            url = f"{config.public_url}{self.path}"
            if not valid_twilio_signature(
                config.twilio.auth_token, url, params, self.headers.get("X-Twilio-Signature")
            ):
                log.warning("rejected webhook with invalid signature")
                self._send(403, HANGUP_TWIML, "text/xml")
                return
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        call_id = (query.get("cid") or [None])[0]
        call = self.agent.calls.get(call_id)
        if call is None:
            self._send(200, HANGUP_TWIML, "text/xml")
            return
        if path == "/twilio/voice":
            turn = call.start()
        else:
            turn = call.handle(digits=params.get("Digits"), speech=params.get("SpeechResult"))
        action = f"{config.public_url or ''}/twilio/gather?{urllib.parse.urlencode({'cid': call.call_id})}"
        self._send(200, render_twiml(turn, action), "text/xml")


class _Server(ThreadingHTTPServer):
    def handle_error(self, request, client_address) -> None:  # noqa: ANN001 - socketserver signature
        """Only the type, never a traceback with request data or the client address on stderr."""
        log.warning("connection failed: %s", getattr(sys.exc_info()[0], "__name__", "?"))


def make_server(agent: Agent) -> ThreadingHTTPServer:
    handler = type("BoundHandler", (Handler,), {"agent": agent})
    return _Server((agent.config.bind_host, agent.config.port), handler)


def _watch_loop(agent: Agent, stop: threading.Event, interval_s: int = 60) -> None:
    """Check waiting sessions once a minute and write the sign of life after every round.

    The beat comes from this loop on purpose: if a round hangs, alive.json goes stale and
    `personal-agent watch check` reports it, even while /healthz still answers.
    """
    from .metrics import record_daily
    from .watch import beat

    beat(agent.config.state_dir)
    while not stop.wait(interval_s):
        try:
            agent.check_waiting_sessions()
        except Exception as exc:  # keep watching even if one round fails
            log.error("session watch failed: %s", type(exc).__name__)
        try:
            len(agent.notes)  # drops expired confidential notes from memory, even when nobody asks for one
        except Exception as exc:  # the beat must still follow
            log.error("note cleanup failed: %s", type(exc).__name__)
        beat(agent.config.state_dir)
        record_daily(agent.config)  # K1: one line of numbers per day; never raises


def _brief_loop(scheduler: "BriefScheduler", stop: threading.Event, interval_s: float = 30,
                name: str | None = None) -> None:
    """Tick the morning brief scheduler until stop is set. A failed tick never ends the loop.

    With a name, every round (also a failed one) is marked for the sign of life (watch.tick_mark, O-01), so a thread
    that died or hangs shows up in `watch check`.
    """
    from .watch import tick_mark

    while not stop.is_set():
        if name:
            tick_mark(name, interval_s)
        try:
            scheduler.tick()
        except Exception as exc:  # noqa: BLE001 - log the type only, keep scheduling
            log.error("morning brief tick failed: %s", type(exc).__name__)
        if name:
            tick_mark(name, interval_s)
        if stop.wait(interval_s):
            break


def start_brief_thread(config: Config, stop: threading.Event,
                       notifier: Notifier | None = None) -> threading.Thread | None:
    """Start the daily brief in its own thread (separate from the session watch), or None when off.

    Local time comes from the process (TZ). The webhook is never logged.
    """
    if config.brief_time is None:
        return None
    from .brief import BriefScheduler

    thread = threading.Thread(target=_brief_loop, args=(BriefScheduler(config, notifier=notifier), stop),
                              kwargs={"name": "morning-brief"}, daemon=True, name="morning-brief")
    thread.start()
    hour, minute = config.brief_time
    log.info("morning brief daily at %02d:%02d (grace %d min)", hour, minute, config.brief_grace_min)
    return thread


def start_rhythm_thread(config: Config, stop: threading.Event,
                        notifier: Notifier | None = None) -> threading.Thread | None:
    """Midday/evening updates and the weekly review (rhythm.py), or None when all are off."""
    from .rhythm import RhythmScheduler

    scheduler = RhythmScheduler(config, notifier=notifier)
    if not scheduler.active:
        return None
    thread = threading.Thread(target=_brief_loop, args=(scheduler, stop), kwargs={"name": "rhythm"}, daemon=True,
                              name="rhythm")
    thread.start()
    log.info("rhythm updates on (midday %s, evening %s, weekly %s)", config.rhythm_midday,
             config.rhythm_evening, config.rhythm_weekly)
    return thread


def start_trash_thread(config: Config, stop: threading.Event,
                       notifier: Notifier | None = None) -> threading.Thread | None:
    """The daily trash run of the file area (filepurge.py): a dry run unless PA_FILES_PURGE=on."""
    if "files" not in config.modules:
        log.info("trash clock off (the module files is not enabled in PA_MODULES)")
        return None
    from .filepurge import TrashScheduler

    thread = threading.Thread(target=_brief_loop, args=(TrashScheduler(config, notifier=notifier), stop, 300),
                              kwargs={"name": "trash-clock"}, daemon=True, name="trash-clock")
    thread.start()
    log.info("trash clock on (a dry run unless PA_FILES_PURGE=on)")
    return thread


def start_proactive_thread(config: Config, stop: threading.Event,
                           notifier: Notifier | None = None) -> threading.Thread | None:
    """The daily proactive run (proactive_tick.py): idle until PA_PROACTIVE is explicitly dry or on."""
    if "focus" not in config.modules:
        log.info("proactive clock off (the module focus is not enabled in PA_MODULES)")
        return None
    from .proactive_tick import ProactiveScheduler

    thread = threading.Thread(target=_brief_loop, args=(ProactiveScheduler(config, notifier=notifier), stop, 300),
                              kwargs={"name": "proactive-clock"}, daemon=True, name="proactive-clock")
    thread.start()
    log.info("proactive clock on (idle until PA_PROACTIVE is dry or on)")
    return thread


def start_mirror_thread(config: Config, stop: threading.Event) -> threading.Thread | None:
    """Copies of the assistant's decision journal for a local memory service (decision_mirror.py), or None when off.

    A setting that cannot work switches only the copies off, never the server.
    """
    from .decision_mirror import MirrorScheduler, target_from_env

    try:
        target = target_from_env(os.environ)
    except ValueError as exc:  # names the variable, never the key
        log.error("decision journal copies off: %s", exc)
        return None
    if target is None:
        return None
    thread = threading.Thread(target=_brief_loop, args=(MirrorScheduler(config.state_dir, target), stop, 300),
                              kwargs={"name": "journal-mirror"}, daemon=True, name="journal-mirror")
    thread.start()
    log.info("decision journal is copied to the memory service on this machine")
    return thread


def serve(config: Config) -> None:
    config.validate_for_serve()
    if config.web_enabled:
        import importlib.util

        if importlib.util.find_spec("cryptography") is None:  # passkeys and web push need it (U-E6)
            raise ConfigError("PA_WEB=on needs the optional dependency: pip install -e '.[web]' in the project folder")
    if not config.escalation_enabled:
        log.info("phone escalation is off (PA_CALL_TO and PA_CALL_PIN not set); alerts still go to the notice channels")
    if not config.api_token:
        log.info("PA_API_TOKEN not set: /escalate and /internal/ refuse every request")
    from .instance_lock import InstanceLock

    instance_lock = InstanceLock(config.state_dir)
    instance_lock.acquire()  # S1: one serve per state folder; held until this function ends
    try:
        _serve_locked(config)
    finally:
        instance_lock.release()


def _serve_locked(config: Config) -> None:
    config.state_dir.mkdir(parents=True, exist_ok=True)
    Path(config.status_dir).mkdir(parents=True, exist_ok=True)
    if config.bind_host not in ("127.0.0.1", "::1", "localhost"):
        log.warning(
            "binding to %s: make sure /escalate and /internal/ are not reachable from outside", config.bind_host
        )
    from .telegram import install_excepthooks, install_redaction

    install_redaction(config)
    install_excepthooks()
    telegram: "TelegramService | None" = None
    if config.telegram_token:
        from .telegram_bot import TelegramService

        notifier = Notifier.from_config(config)
        telegram = TelegramService(config, notifier)
        notifier.targets["telegram"] = telegram.target  # one client, one cooldown and pacing state
    else:
        notifier = Notifier.from_config(config)
    agent = Agent(config, notifier=notifier, telegram=telegram)
    if agent.approvals is not None:
        log.info("remote approvals enabled: forward only /approve/ (never /internal/) to your phone")
    agent.note_token = ensure_note_token(config.state_dir)
    if agent.note_token is not None and agent.notes.ready:
        log.info("confidential notes on: POST /internal/notes with the token in %s; forward /note/ like /approve/",
                 NOTE_TOKEN_FILE)
    elif agent.note_token is not None:
        log.info("confidential notes: /internal/notes answers 503 until PA_PUBLIC_APPROVAL_URL and "
                 "PA_APPROVAL_PIN are set")
    server = make_server(agent)
    stop = threading.Event()
    watcher = threading.Thread(target=_watch_loop, args=(agent, stop), daemon=True, name="session-watch")
    watcher.start()
    start_brief_thread(config, stop, notifier)
    start_rhythm_thread(config, stop, notifier)
    start_trash_thread(config, stop, notifier)
    start_proactive_thread(config, stop, notifier)
    start_mirror_thread(config, stop)
    from .mailpoll import start_mail_poll_thread

    start_mail_poll_thread(config, stop, notifier)  # off unless PA_MAIL_POLL_MIN is set
    if telegram is not None:
        telegram.start(agent.approvals)
        log.info("telegram enabled: the assistant polls once the bot is paired (personal-agent telegram pair)")
    from .ntfy_inbox import start_ntfy_inbox

    ntfy_inbox = start_ntfy_inbox(config)
    from .devchat import start_device_chat

    agent.device_chat = start_device_chat(config)
    web_server = None
    if config.web_enabled:
        from .web.listener import start_web_listener

        try:
            web_server, _ = start_web_listener(agent)
        except Exception as exc:  # noqa: BLE001 - a broken web state (e.g. vapid.json) must not stop the agent (T-32)
            log.error("web app not started: %s; the agent runs without it", type(exc).__name__)
            agent.escalate(Event(key="web-start-failed", severity="warning",
                                 summary="The web app did not start; the agent runs without it.", source="serve"))

    def on_sigterm(_signum: int, _frame: object) -> None:
        # serve_forever runs in this (main) thread: shutdown() must come from another one.
        threading.Thread(target=server.shutdown, name="shutdown", daemon=True).start()

    previous = None
    if threading.current_thread() is threading.main_thread():
        previous = signal.signal(signal.SIGTERM, on_sigterm)
    log.info("listening on %s:%s (provider: %s)", config.bind_host, config.port, config.provider)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        if web_server is not None:
            web_server.shutdown()
            web_server.server_close()
        if telegram is not None:
            telegram.close(join_s=8.0)
        if ntfy_inbox is not None:
            ntfy_inbox.close(join_s=5.0)
        if agent.device_chat is not None:
            agent.device_chat.close(join_s=5.0)
        notifier.close(5.0)
        server.server_close()
        if previous is not None:
            signal.signal(signal.SIGTERM, previous)
