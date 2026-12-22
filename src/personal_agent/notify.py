"""The notification layer: one place that sends notices to the configured channels.

Kinds of notices:

  brief      the morning brief (rendered per channel by brief.py)
  alert      an escalation event and whether it calls (server.py)
  approval   a remote approval notice (remote.ApprovalInbox)
  task_done  task counts, optionally ids and titles (coordinator.TaskNotifier)
  info       fixed operational notices (e.g. the morning brief gave up for today)
  mail       new important mail and paused mail accounts (mailpoll.py); counts and the
             account address, sender and subject only with PA_MAIL_PUSH=detail or full,
             mail text only with full and only on ntfy
  security   web app security notices (web/listener.py): sign-in, passkey added or removed,
             signed out everywhere, recovery code used, sensitive settings changed

PA_NOTIFY_<KIND> picks the channels: a comma list of `telegram`, `discord`, `ntfy` or
`none`. ntfy (your own server, PA_NTFY_URL) is opt-in per kind. It carries an approval notice (tool
name, level and the one-time page link) but never a decision: approving happens on that page, never
over ntfy. Whoever can read the topic sees the link, so read access to the topic counts as the owner's
(level 3 still needs the PIN or the send code on the page). Unset, a kind goes to Telegram when a paired Telegram bot is ready, and
otherwise to Discord as before: the brief when PA_DISCORD_WEBHOOK is set,
approvals when the webhook and PA_PUBLIC_APPROVAL_URL are set, task counts only
with PA_TASK_DISCORD=counts. Alerts and info notices are opt-in on Discord. Alerts, mail and
security notices go to ntfy by default once PA_NTFY_URL is set.

Privacy is enforced by the renderers below, not by callers: the approval
renderer has no parameter for the tool input, the task renderers take counts
(or an id, a status and a cleaned title) and never results, errors or paths,
and info notices are fixed templates. Every untrusted field goes through the
channel's own `inert` function (no markup, no mentions, defanged URLs).

Each channel declares its message limit and how many chunks one notice may use;
longer text is split at line boundaries and cut with a note. Nothing here ever
logs the text of a notice.
"""

from __future__ import annotations

import logging
import queue
import re
import threading
import time
from typing import TYPE_CHECKING, Callable, Protocol

from .approval import LEVEL_LABELS, Level
from .config import NOTIFY_KINDS, NOTIFY_TARGETS
from .notify_stats import NotifyStats
from .status import clean_text
from .textsafe import strip_invisible

if TYPE_CHECKING:
    from .config import Config
    from .escalation import Event

log = logging.getLogger(__name__)

KINDS = NOTIFY_KINDS
TARGET_NAMES = NOTIFY_TARGETS
ASYNC_KINDS = ("alert", "info", "task_done", "mail", "security")
LIMITED_KINDS = ("alert", "info", "mail", "security")  # rate limit and one notice per key per hour

DISCORD_LIMIT = 1900          # Discord allows 2000 characters per message; kept with margin
DISCORD_MAX_CHUNKS = 5
TELEGRAM_API_LIMIT = 4096     # UTF-16 code units per Telegram message
TELEGRAM_LIMIT = 4000         # kept with margin
TELEGRAM_MAX_CHUNKS = 5
NTFY_LIMIT = 3800             # ntfy takes 4096 bytes per message; measured in UTF-8 bytes, with margin
NTFY_MAX_CHUNKS = 3
CHUNK_GAP_S = 0.6             # between two chunks of one notice
QUEUE_SIZE = 50
RATE_WINDOW_S = 10 * 60       # alert, info and mail: at most RATE_LIMIT per window ...
RATE_LIMIT = 10
KEY_WINDOW_S = 60 * 60        # ... and the same key at most once per hour
KEY_RETRY_S = 10 * 60         # a key whose notice reached no channel may try again after this (T-18)
KEYS_PRUNE_AT = 256           # past this many remembered keys, those out of their window are forgotten
REASON_LOG_EVERY_S = 10 * 60
OVERFLOW_NOTE = "\n… (cut)"

DISCORD_MARKUP = re.compile(r"([\\_*~|`>#\[\]()-])")
_SPACES = re.compile(r"\s+")
_TASK_ID = re.compile(r"^[0-9a-f]{6}$")
_TASK_STATES = ("done", "failed", "cancelled")


# --- text helpers --------------------------------------------------------------


def utf16_len(text: str) -> int:
    """Length in UTF-16 code units (the unit of Telegram's message limit)."""
    return len(text.encode("utf-16-le")) // 2


def utf8_len(text: str) -> int:
    return len(text.encode("utf-8"))


def defang(text: str) -> str:
    """'https://x' becomes 'https[:]//x', so no client shows a link."""
    return text.replace("://", "[:]//")


def discord_safe(text: object, limit: int = 60) -> str:
    """Plain text for a Discord message: no mentions, no markup (`mcp__a__b` would underline)."""
    return DISCORD_MARKUP.sub(r"\\\1", clean_text(text, limit))


def discord_line(text: object, limit: int = 160) -> str:
    """Untrusted text (notes, status files, model output) as one inert Discord line."""
    return defang(discord_safe(text, limit))


def plain_line(text: object, limit: int = 160) -> str:
    """Untrusted text as one inert line of plain text (Telegram sends no markup at all)."""
    flat = _SPACES.sub(" ", strip_invisible(str(text) if text is not None else "", keep="\n\t")).strip()
    if len(flat) > limit:
        flat = flat[: max(1, limit - 1)].rstrip() + "…"
    return defang(flat)


_TG_COMMAND = re.compile(r"(^|[\s(\[{\"'«“‚„<>|,;:!?])/(?=\w)")
_TG_MENTION = re.compile(r"@(?=[A-Za-z0-9_])")
_TG_DOMAIN = re.compile(r"(?<![\w.-])(?:[\w-]+\.)+(?:[^\W\d_]{2,}|xn--[\w-]+)(?![\w-])", re.UNICODE)


def soft_defang(text: str) -> str:
    """Like defang_domains, but the dot becomes U+2024: it reads as a dot and no app links it."""
    return _TG_DOMAIN.sub(lambda m: m.group().replace(".", "\u2024"), text)


def telegram_untrusted(text: object, limit: int = 160) -> str:
    """Third-party text (mail subjects, senders, bodies, calendar titles) as one inert
    Telegram line.

    Telegram turns '/word' in a bot message into a tappable bot command (a tap sends
    it as the owner), '@name' into a mention and bare domains into links. On top of
    plain_line: '/' at the start of a token becomes U+2215, '@' before a name character
    becomes U+FF20, and the dots of domain-like tokens become '[.]'.
    """
    flat = plain_line(text, limit)
    flat = _TG_COMMAND.sub(lambda m: m.group(1) + "∕", flat)
    flat = _TG_MENTION.sub("＠", flat)
    return defang_domains(flat)


def defang_domains(text: str) -> str:
    """The dots of domain-like tokens become '[.]', so no app turns a sender's domain into a link."""
    return _TG_DOMAIN.sub(lambda m: m.group().replace(".", "[.]"), text)


def channel_limits(name: str) -> tuple[int, int, Callable[[str], int]]:
    """(limit, max_chunks, measure) of a channel."""
    if name == "telegram":
        return TELEGRAM_LIMIT, TELEGRAM_MAX_CHUNKS, utf16_len
    if name == "ntfy":
        return NTFY_LIMIT, NTFY_MAX_CHUNKS, utf8_len
    return DISCORD_LIMIT, DISCORD_MAX_CHUNKS, len


def _cut(text: str, budget: int, measure: Callable[[str], int]) -> int:
    """The largest n with measure(text[:n]) <= budget. Indexing is per code point, so a
    character outside the BMP (two UTF-16 units) is never split."""
    if measure(text) <= budget:
        return len(text)
    low, high = 0, len(text)
    while low < high:
        mid = (low + high + 1) // 2
        if measure(text[:mid]) <= budget:
            low = mid
        else:
            high = mid - 1
    return low


def split_message(text: str, limit: int, max_chunks: int, measure: Callable[[str], int] = len,
                  overflow_note: str = OVERFLOW_NOTE, *, keep: str = "\n") -> list[str]:
    """Split at line boundaries into messages of at most `limit` (in the channel's unit).

    A single longer line is hard-split. Beyond max_chunks the last chunk ends with
    overflow_note. Control and invisible characters except those in `keep` (newlines;
    model replies also keep tabs) are removed.
    """
    text = strip_invisible(text, keep=keep if "\n" in keep else keep + "\n")
    chunks: list[str] = []
    current = ""
    for line in text.split("\n"):
        while measure(line) > limit:
            if current.strip():
                chunks.append(current)
            current = ""
            n = max(1, _cut(line, limit, measure))
            chunks.append(line[:n])
            line = line[n:]
        candidate = f"{current}\n{line}" if current else line
        if measure(candidate) > limit:
            chunks.append(current)
            current = line
        else:
            current = candidate
    if current.strip():
        chunks.append(current)
    chunks = [chunk.strip("\n") for chunk in chunks if chunk.strip()]
    if len(chunks) > max_chunks:
        chunks = chunks[:max_chunks]
        last = chunks[-1]
        chunks[-1] = last[: _cut(last, max(0, limit - measure(overflow_note)), measure)].rstrip() + overflow_note
    return chunks


# --- channels ------------------------------------------------------------------


class Target(Protocol):
    name: str          # "telegram" | "discord" | "ntfy"
    limit: int         # max size of one message in the channel's own unit
    max_chunks: int

    def measure(self, text: str) -> int: ...
    def inert(self, text: object, limit: int = 160) -> str: ...
    def ready(self) -> str | None: ...       # None: can send now; else a short reason
    def post(self, text: str) -> bool: ...   # one message within limit; never raises; never logs text


class DiscordTarget:
    """A Discord webhook as a notification channel (counts by default, escaped text)."""

    name = "discord"
    limit = DISCORD_LIMIT
    max_chunks = DISCORD_MAX_CHUNKS

    def __init__(self, webhook: object) -> None:
        self.webhook = webhook  # anything with .post(text) -> bool, usually remote.DiscordWebhook

    def __repr__(self) -> str:
        return "DiscordTarget(<hidden>)"

    def measure(self, text: str) -> int:
        return len(text)

    def inert(self, text: object, limit: int = 160) -> str:
        return discord_line(text, limit)

    def ready(self) -> str | None:
        return None

    def post(self, text: str) -> bool:
        try:
            return bool(self.webhook.post(text))  # type: ignore[attr-defined]
        except Exception as exc:  # noqa: BLE001 - a notice never raises; the message may hold the URL
            log.warning("discord post failed: %s", type(exc).__name__)
            return False


class NtfyTarget:
    """Your own ntfy topic as a notification channel: plain text, no markdown, no links."""

    name = "ntfy"
    limit = NTFY_LIMIT
    max_chunks = NTFY_MAX_CHUNKS

    def __init__(self, client: object) -> None:
        self.client = client  # anything with .post(text) -> bool, usually remote.NtfyClient

    def __repr__(self) -> str:
        return "NtfyTarget(<hidden>)"

    def measure(self, text: str) -> int:
        return utf8_len(text)

    def inert(self, text: object, limit: int = 160) -> str:
        return plain_line(text, limit)

    def ready(self) -> str | None:
        return None

    def post(self, text: str) -> bool:
        try:
            return bool(self.client.post(text))  # type: ignore[attr-defined]
        except Exception as exc:  # noqa: BLE001 - a notice never raises; the message may hold the URL
            log.warning("ntfy post failed: %s", type(exc).__name__)
            return False


# --- renderers (the only way text reaches a channel) ---------------------------

NOTICE_TEXTS = {
    "en": {
        "discord": "Approval needed (level {level}): {tool}. Open <{link}> (expires in {minutes} min).",
        "head": "Approval needed · {origin}",
        "head_seq": "Approval #{seq} needed · {origin}",
        "level": "Level {level} ({label}): {tool}",
        "context": "(this request may come from note text or a plugin skill)",
        "expires": "Expires in {minutes} min.",
        "review": "Review: {link}",
    },
    "de": {
        "discord": "Freigabe nötig (Stufe {level}): {tool}. Öffnen: <{link}> (läuft in {minutes} Min. ab).",
        "head": "Freigabe nötig · {origin}",
        "head_seq": "Freigabe #{seq} nötig · {origin}",
        "level": "Stufe {level} ({label}): {tool}",
        "context": "(diese Anfrage kann aus Notiztext oder einem Plugin-Skill stammen)",
        "expires": "Läuft in {minutes} Min. ab.",
        "review": "Prüfen: {link}",
    },
}

ALERT_TEXTS = {
    "en": {"alert": "Alert ({severity}) {key}: {summary} — {outcome}", "calling": "calling you now",
           "no_call": "no call: {reason}"},
    "de": {"alert": "Alarm ({severity}) {key}: {summary} — {outcome}", "calling": "Anruf läuft",
           "no_call": "kein Anruf: {reason}"},
}

INFO_TEXTS = {
    "en": {
        "brief_gave_up": "The morning brief could not be sent today (every attempt failed). Run personal-agent brief --send to retry.",
        "rhythm_gave_up": "A midday, evening or weekly update could not be sent (3 attempts failed). The next one follows its schedule.",
        "safety_stop": "The Telegram assistant was stopped by a safety stop. Check the logs, then run personal-agent safety clear in a terminal and restart serve.",
        "telegram_rejected": "The Telegram bot token was rejected: Telegram notices are off until the token is fixed and serve restarts.",
        "telegram_hijack": "Another client receives this bot's updates: the token may be leaked; revoke it with the bot owner tools and set a new PA_TELEGRAM_TOKEN. Telegram is off until serve restarts.",
    },
    "de": {
        "brief_gave_up": "Der Morgen-Brief konnte heute nicht gesendet werden (alle Versuche fehlgeschlagen). Erneut senden: personal-agent brief --send",
        "rhythm_gave_up": "Ein Mittags-, Abend- oder Wochen-Update konnte nicht gesendet werden (3 Versuche fehlgeschlagen). Das nächste kommt zum geplanten Zeitpunkt.",
        "safety_stop": "Der Telegram-Assistent wurde durch einen Sicherheitsstopp angehalten. Logs prüfen, dann im Terminal personal-agent safety clear ausführen und serve neu starten.",
        "telegram_rejected": "Das Telegram-Bot-Token wurde abgelehnt: Telegram-Meldungen sind aus, bis das Token korrigiert und serve neu gestartet ist.",
        "telegram_hijack": "Ein anderer Client empfängt die Nachrichten dieses Bots: das Token ist womöglich bekannt geworden. Token mit den Bot-Verwaltungswerkzeugen widerrufen und ein neues PA_TELEGRAM_TOKEN setzen. Telegram ist aus, bis serve neu startet.",
    },
}
INFO_CODES = tuple(INFO_TEXTS["en"])


def _lang(table: dict, language: str) -> dict:
    return table.get(language, table["en"])


def render_approval_notice(target_name: str, tool_name: str, level: int, origin_label: str, context: bool,
                           minutes: int, link: str | None, language: str = "en", *,
                           sequence: int | None = None) -> str:
    """The approval notice. By construction it can only show the tool name, the level, the
    trusted origin label, a per-serve sequence number and the link: there is no parameter
    for the tool input."""
    t = _lang(NOTICE_TEXTS, language)
    if target_name == "ntfy" and not link:
        raise ValueError("an ntfy approval notice needs the one-time link")
    if target_name == "discord":
        if not link:
            raise ValueError("a Discord approval notice needs the one-time link")
        return t["discord"].format(level=int(level), tool=discord_safe(tool_name, 60), link=link, minutes=minutes)
    label = LEVEL_LABELS.get(Level(int(level)), str(level)) if int(level) in (1, 2, 3) else str(int(level))
    origin = plain_line(origin_label, 80)
    head = t["head_seq"].format(seq=int(sequence), origin=origin) if sequence is not None else \
        t["head"].format(origin=origin)
    lines = [
        head,
        t["level"].format(level=int(level), label=label, tool=plain_line(tool_name, 60)),
    ]
    if context:
        lines.append(t["context"])
    lines.append(t["expires"].format(minutes=minutes))
    if link:
        lines.append(t["review"].format(link=link))
    return "\n".join(lines)


def alert_outcome(called: bool, reason: str, language: str = "en") -> str:
    """'calling you now' or 'no call: <policy reason>' (reasons are fixed policy strings)."""
    t = _lang(ALERT_TEXTS, language)
    return t["calling"] if called else t["no_call"].format(reason=clean_text(reason, 80))


def alert_notice(event: "Event", outcome: str, language: str = "en") -> Callable[[Target], str]:
    """An escalation event: severity (trusted), key and summary (untrusted, inert), outcome."""
    t = _lang(ALERT_TEXTS, language)
    severity = event.severity if event.severity in ("info", "warning", "critical") else "info"

    def build(target: Target) -> str:
        return t["alert"].format(severity=severity, key=target.inert(event.key, 80),
                                 summary=target.inert(event.summary, 160), outcome=target.inert(outcome, 120))

    return build


def task_counts_notice(done: int, failed: int, cancelled: int, running: int, queued: int) -> Callable[[Target | None], str]:
    """Task counts only: no ids, titles, domains, errors or paths."""
    text = (f"Tasks: {int(done)} done, {int(failed)} failed, {int(cancelled)} cancelled"
            f" · {int(running)} running, {int(queued)} queued")

    def build(target: Target | None) -> str:
        return text

    return build


def task_detail_notice(task_id: str, status: str, title: str | None) -> Callable[[Target], str]:
    """One task line for PA_NOTIFY_TASK_DETAIL=title: id, status and the cleaned title (<= 60).
    Never the result, the error, the domain or a path."""
    shown_id = task_id if isinstance(task_id, str) and _TASK_ID.fullmatch(task_id) else "-"
    shown_status = status if status in _TASK_STATES else "-"

    def build(target: Target) -> str:
        line = f"- task {shown_id} {shown_status}"
        if title:
            line += f": {target.inert(title, 60)}"
        return line

    return build


def info_notice(code: str, language: str = "en") -> Callable[[Target], str]:
    """A fixed operational notice; no variable text at all."""
    t = _lang(INFO_TEXTS, language)
    if code not in t:
        raise ValueError(f"unknown info notice: {code}")
    text = t[code]

    def build(target: Target) -> str:
        return text

    return build


def spend_notice(percent: int, day_usd: float, cap_day: float, month_usd: float, cap_month: float,
                 language: str = "en") -> Callable[[Target | None], str]:
    """API spend against the caps (access mode "api"): numbers only, no prompt text."""
    if language == "de":
        text = (f"API-Kosten bei {int(percent)} % des Monatsdeckels: heute ${day_usd:.2f} von ${cap_day:.2f}, "
                f"Monat ${month_usd:.2f} von ${cap_month:.2f}")
    else:
        text = (f"API spend at {int(percent)} % of the monthly cap: today ${day_usd:.2f} of ${cap_day:.2f}, "
                f"this month ${month_usd:.2f} of ${cap_month:.2f}")

    def build(target: Target | None) -> str:
        return text

    return build


def rhythm_notice(title: str, lines: list[str]) -> Callable[[Target], str]:
    """A midday, evening or weekly update: our own counts; any name in it is made inert."""
    def build(target: Target) -> str:
        inert = getattr(target, "inert", None)
        shown = [inert(line, 300) if inert else line[:300] for line in lines]
        return "\n".join([title, *shown])

    return build


def mail_notice(title: str, lines: list[str], rich: list[str] | None = None) -> Callable[[Target], str]:
    """A mail push (mailpoll.py): a fixed title with numbers and the account address; every line
    (addresses, and with PA_MAIL_PUSH=detail senders and subjects from mail) is made inert per channel."""
    def build(target: Target) -> str:
        inert = getattr(target, "inert", None)
        # rich (PA_MAIL_PUSH=full, with mail text) goes to your own ntfy topic only; others get the short lines
        chosen, width, count = (rich, 420, 48) if rich and getattr(target, "name", "") == "ntfy" else (lines, 200, 12)
        shown = [inert(line, width) if inert else line[:width] for line in chosen[:count]]
        return "\n".join([title, *shown])

    return build


def watch_notice(text: str) -> Callable[[Target], str]:
    """The outside watcher (watch.py): fixed sentences with numbers, made inert per channel anyway."""
    def build(target: Target) -> str:
        inert = getattr(target, "inert", None)
        return inert(text, 500) if inert else text[:500]

    return build


NOTICE_FACTORIES = ("alert_notice", "info_notice", "task_counts_notice", "task_detail_notice", "spend_notice",
                    "rhythm_notice", "watch_notice", "mail_notice")


# --- routes --------------------------------------------------------------------


def resolve_route(config: "Config", kind: str, telegram_ready: bool) -> tuple[str, ...]:
    """The channel names for a kind. An explicit PA_NOTIFY_<KIND> is returned as configured
    (no fallback when a channel is not ready); otherwise the default rule applies."""
    if kind not in KINDS:
        raise ValueError(f"unknown notice kind: {kind}")
    explicit = config.route(kind)
    if explicit is not None:
        return () if explicit == ("none",) else explicit
    if telegram_ready:
        return ("telegram",)
    if kind == "brief":
        return ("discord",) if config.discord_webhook else ()
    if kind == "approval":  # a notice with the one-time page link; your own ntfy first (MB356 2b, like 2c)
        if not config.public_approval_url:
            return ()
        if config.ntfy_url:
            return ("ntfy",)
        return ("discord",) if config.discord_webhook else ()
    if kind == "task_done":
        return ("discord",) if config.task_discord == "counts" and config.discord_webhook else ()
    if kind in ("alert", "mail", "security"):  # your own ntfy server is the push channel once it is set up
        return ("ntfy",) if config.ntfy_url else ()  # (Discord opt-in); security: MB412, Audit F01
    return ()  # info: opt-in


# --- the notifier --------------------------------------------------------------


class Notifier:
    """Sends notices of one kind to the channels of that kind.

    `send` is asynchronous (alert, info, task_done): a bounded queue and one sender
    thread, started on first use. `send_now` is synchronous and returns whether every
    resolved channel accepted every chunk.

    `stats` (ML-C) counts what became of each notice (sent, deduped, dropped_rate, failed, no_route);
    None counts nothing. Counting never changes a verdict and never runs under the limiter lock.
    """

    def __init__(self, config: "Config", targets: dict[str, Target] | None = None, *,
                 clock: Callable[[], float] = time.monotonic, run_thread: bool = True,
                 sleep: Callable[[float], None] = time.sleep, stats: NotifyStats | None = None) -> None:
        self.config = config
        self.targets: dict[str, Target] = dict(targets or {})
        self.clock = clock
        self.run_thread = run_thread
        self.sleep = sleep
        self.stats = stats
        self._lock = threading.Lock()
        self._sent: dict[str, list[float]] = {}
        self._keys: dict[tuple[str, str], float] = {}
        self._reasons: dict[str, float] = {}
        self._queue: queue.Queue = queue.Queue(maxsize=QUEUE_SIZE)
        self._thread: threading.Thread | None = None
        self._closed = False
        self._overflow_logged = False

    def __repr__(self) -> str:
        return f"Notifier({', '.join(sorted(self.targets)) or 'no channels'})"

    @classmethod
    def from_config(cls, config: "Config", telegram: Target | None = None, **kwargs: object) -> "Notifier":
        """Discord when PA_DISCORD_WEBHOOK is set; Telegram when PA_TELEGRAM_TOKEN is set (or a
        Telegram channel is given). Telegram is ready only once the bot is paired."""
        targets: dict[str, Target] = {}
        if config.discord_webhook:
            from .remote import DiscordWebhook  # remote imports this module

            targets["discord"] = DiscordTarget(DiscordWebhook(config.discord_webhook))
        if config.ntfy_url:
            from .remote import NtfyClient
            from .ntfy_inbox import NTFY_OWN

            targets["ntfy"] = NtfyTarget(NtfyClient(config.ntfy_url, config.ntfy_token, own=NTFY_OWN))
        if telegram is None and config.telegram_token:
            from .telegram import TelegramTarget  # telegram imports this module

            telegram = TelegramTarget.from_config(config)
        if telegram is not None:
            targets["telegram"] = telegram
        state_dir = getattr(config, "state_dir", None)
        if state_dir is not None:
            kwargs.setdefault("stats", NotifyStats(state_dir))
        return cls(config, targets, **kwargs)  # type: ignore[arg-type]

    def note(self, kind: str, what: str, n: int = 1) -> None:
        """Count one outcome of a notice (see notify_stats.WHATS); a no-op without stats, never raises."""
        stats = self.stats
        if stats is not None:
            stats.count(kind, what, n)

    # --- resolution ---

    def telegram_ready(self) -> bool:
        target = self.targets.get("telegram")
        return target is not None and target.ready() is None

    def _resolve(self, kind: str, exclude: tuple[str, ...] = ()) -> tuple[list[Target], list[str]]:
        ready: list[Target] = []
        reasons: list[str] = []
        for name in resolve_route(self.config, kind, self.telegram_ready()):
            if name in exclude:
                continue
            target = self.targets.get(name)
            reason = f"{name} channel not available" if target is None else target.ready()
            if reason is None:
                ready.append(target)  # type: ignore[arg-type]
            else:
                reasons.append(reason)
        return ready, reasons

    def targets_for(self, kind: str, exclude: tuple[str, ...] = ()) -> list[Target]:
        """The ready channels of a kind; each not-ready reason is logged at most every 10 min.
        exclude drops channels (a notice about Telegram itself never goes to Telegram)."""
        ready, reasons = self._resolve(kind, exclude)
        for reason in reasons:
            self._log_reason(kind, reason)
        return ready

    def unready_reasons(self, kind: str) -> list[str]:
        return self._resolve(kind)[1]

    def _log_reason(self, kind: str, reason: str) -> None:
        now = self.clock()
        with self._lock:
            last = self._reasons.get(reason)
            if last is not None and now - last < REASON_LOG_EVERY_S:
                return
            self._reasons[reason] = now
        log.warning("notify %s: skipped (%s)", kind, reason)

    # --- limits ---

    def _gate(self, kind: str, key: str | None) -> str | None:
        """Alert, info, mail and security: at most 10 per 10 min, and the same key at most once per hour.
        None when the notice may go; "key" when the same key was sent within the hour (deliberate dedup),
        "rate" when the 10-minute budget is spent (the notice is dropped)."""
        if kind not in LIMITED_KINDS:
            return None
        now = self.clock()
        with self._lock:
            recent = [t for t in self._sent.get(kind, []) if now - t < RATE_WINDOW_S]
            self._sent[kind] = recent
            if key is not None:
                last = self._keys.get((kind, key))
                if last is not None and now - last < KEY_WINDOW_S:
                    return "key"
            if len(recent) >= RATE_LIMIT:
                log.warning("notify %s: dropped (rate limit)", kind)
                return "rate"
            recent.append(now)
            if key is not None:
                if len(self._keys) >= KEYS_PRUNE_AT:  # K-06: keys of past windows would pile up for the life of serve
                    for stale in [k for k, t in self._keys.items() if now - t >= KEY_WINDOW_S]:
                        del self._keys[stale]
                self._keys[(kind, key)] = now
        return None

    def _gated(self, kind: str, key: str | None) -> str | None:
        """_gate, and the verdict counted (outside the limiter lock)."""
        verdict = self._gate(kind, key)
        if verdict is not None:
            self.note(kind, "deduped" if verdict == "key" else "dropped_rate")
        return verdict

    def _release(self, kind: str, key: str | None) -> None:
        """A notice that reached no channel must not block its key for an hour (Tiefen-Audit T-18), but
        neither may the session watch, which repeats its alert every minute, retry every minute (review
        02.12.2026): the key is blocked for KEY_RETRY_S instead. The rate-limit slot stays used."""
        if key is None:
            return
        with self._lock:
            if (kind, key) in self._keys:
                self._keys[(kind, key)] = self.clock() - KEY_WINDOW_S + KEY_RETRY_S

    def _deliver_keyed(self, kind: str, build: Callable[[Target], str], targets: list[Target],
                       key: str | None, need_all: bool = True) -> bool:
        """Deliver; the key stays for an hour once at least one channel took the notice, else for
        KEY_RETRY_S. True when every channel took it (need_all) or at least one did."""
        try:
            delivered, total = self._deliver_count(kind, build, targets)
        except BaseException:
            self._release(kind, key)
            self.note(kind, "failed")
            raise
        if delivered:
            self.note(kind, "sent")
        if delivered < total:
            self.note(kind, "failed")
        if total and not delivered:
            self._release(kind, key)
        return delivered == total if need_all else delivered > 0 or not total

    # --- delivery ---

    def _deliver_count(self, kind: str, build: Callable[[Target], str],
                       targets: list[Target]) -> tuple[int, int]:
        """(channels that took every chunk, channels tried)."""
        delivered = 0
        for target in targets:
            try:
                text = build(target)
            except Exception as exc:  # noqa: BLE001 - a broken notice never stops the caller
                log.warning("notify %s via %s: render failed (%s)", kind, target.name, type(exc).__name__)
                continue
            chunks = split_message(text, target.limit, target.max_chunks, target.measure, OVERFLOW_NOTE)
            sent = 0
            for index, chunk in enumerate(chunks):
                if index:
                    self.sleep(CHUNK_GAP_S)
                if not target.post(chunk):
                    break
                sent += 1
            if sent == len(chunks):
                log.info("notify %s via %s: sent", kind, target.name)
                delivered += 1
            else:
                log.warning("notify %s via %s: failed", kind, target.name)
        return delivered, len(targets)

    def send_now(self, kind: str, build: Callable[[Target], str], *, key: str | None = None,
                 exclude: tuple[str, ...] = (), need_all: bool = True, strict: bool = False) -> bool:
        """Deliver synchronously. True when every resolved channel took every chunk (or none resolved);
        with need_all=False already when one channel took it (a caller that repeats an undelivered notice
        must not repeat it on the working channel while another one is down).

        strict=True is for a caller that moves a mark forward on True (new mail, review C2-01 17.12.2026):
        a notice that nothing took then reads False when the route names a channel that is not ready or
        when the 10-minute budget dropped it. An empty route (no channel configured) and the one-hour key
        window stay True: there nothing is meant to go, and the caller must not queue up."""
        targets = self.targets_for(kind, exclude)
        if not targets:
            self.note(kind, "no_route")
            return not (strict and self._resolve(kind, exclude)[1])
        verdict = self._gated(kind, key)
        if verdict is not None:
            return not (strict and verdict == "rate")
        return self._deliver_keyed(kind, build, targets, key, need_all)

    def send(self, kind: str, build: Callable[[Target], str], *, key: str | None = None,
             exclude: tuple[str, ...] = ()) -> None:
        """Queue a notice (alert, info, task_done) for the sender thread; never blocks on the network."""
        if kind not in ASYNC_KINDS:
            raise ValueError(f"{kind} notices are sent synchronously")
        if self._closed:
            log.warning("notify %s: dropped (closing)", kind)
            self.note(kind, "failed")
            return
        if not self.targets_for(kind, exclude):
            self.note(kind, "no_route")
            return
        if self._gated(kind, key) is not None:
            return
        if not self.run_thread:
            self._deliver_keyed(kind, build, self.targets_for(kind, exclude), key)
            return
        self._ensure_thread()
        try:
            self._queue.put_nowait((kind, build, exclude, key))
            self._overflow_logged = False
        except queue.Full:
            self._release(kind, key)
            self.note(kind, "dropped_rate")
            if not self._overflow_logged:
                self._overflow_logged = True
                log.warning("notify %s: dropped (queue full)", kind)

    def _ensure_thread(self) -> None:
        with self._lock:
            if self._thread is None:
                self._thread = threading.Thread(target=self._loop, name="notify-sender", daemon=True)
                self._thread.start()

    def _loop(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                return
            kind, build, exclude, key = item
            try:
                self._deliver_keyed(kind, build, self.targets_for(kind, exclude), key)
            except Exception as exc:  # noqa: BLE001 - keep sending later notices
                log.warning("notify %s: failed (%s)", kind, type(exc).__name__)

    def close(self, timeout_s: float = 5.0) -> None:
        """Send what is queued (within timeout_s) and stop the sender thread."""
        self._closed = True
        with self._lock:
            thread = self._thread
        if thread is None:
            return
        try:
            self._queue.put(None, timeout=timeout_s)
        except queue.Full:
            log.warning("notify: queue still full at shutdown")
            return
        thread.join(timeout_s)


class NotifierPost:
    """Webhook-shaped adapter (`.post(text) -> bool`) for one kind, used by TaskNotifier.

    `post_build` takes a renderer, so untrusted fields are made inert per channel."""

    def __init__(self, notifier: Notifier, kind: str = "task_done") -> None:
        if kind not in KINDS:
            raise ValueError(f"unknown notice kind: {kind}")
        self.notifier = notifier
        self.kind = kind

    def __repr__(self) -> str:
        return f"NotifierPost({self.kind})"

    def post_build(self, build: Callable[[Target], str]) -> bool:
        return self.notifier.send_now(self.kind, build)

    def post(self, text: str) -> bool:
        return self.notifier.send_now(self.kind, lambda target: text)


__all__ = [
    "ASYNC_KINDS", "DISCORD_LIMIT", "DISCORD_MAX_CHUNKS", "KINDS", "TARGET_NAMES", "TELEGRAM_LIMIT",
    "TELEGRAM_MAX_CHUNKS", "DiscordTarget", "NtfyTarget", "Notifier", "NotifierPost", "Target", "alert_notice", "alert_outcome",
    "channel_limits", "defang", "discord_line", "discord_safe", "info_notice", "plain_line", "render_approval_notice",
    "resolve_route", "split_message", "task_counts_notice", "task_detail_notice", "telegram_untrusted", "utf16_len",
]
