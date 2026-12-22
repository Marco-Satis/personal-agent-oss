"""Configuration from environment variables.

Everything is read from the environment so that secrets never need to live in a
file inside the repository. See `.env.example` for the full list.
"""

from __future__ import annotations

import contextvars
import ipaddress
import logging
import math
import os
import re
import urllib.parse
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from .status import SESSION_SOURCES
from .modules import parse_modules
from .rhythm import parse_slot_time, parse_weekly
from .mailsum import CLOUD_MODEL, DEFAULT_URL as DEFAULT_OLLAMA_URL, MODEL_NAME, loopback_url
from .stt import parse_command as parse_stt_command

log = logging.getLogger(__name__)


class ConfigError(ValueError):
    pass


# The source `from_env` reads: os.environ, or the merged settings layers (settings.py) for one call.
_ENVIRON: contextvars.ContextVar[Mapping[str, str] | None] = contextvars.ContextVar("pa_environ", default=None)


def _env(name: str, default: str | None = None) -> str | None:
    source = _ENVIRON.get()
    value = (os.environ if source is None else source).get(name)
    if value is None or value.strip() == "":
        return default
    return value.strip()


def _env_int(name: str, default: int) -> int:
    raw = _env(name)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer") from exc


def _env_float(name: str, default: float) -> float:
    raw = _env(name)
    if raw is None:
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number") from exc
    if not math.isfinite(value):
        raise ConfigError(f"{name} must be a finite number")
    return value


def _parse_quiet_hours(raw: str | None) -> tuple[int, int] | None:
    """Parse "23-7" into (23, 7). None or empty disables quiet hours."""
    if not raw:
        return None
    try:
        start, end = (int(part) for part in raw.split("-", 1))
    except ValueError as exc:
        raise ConfigError("PA_QUIET_HOURS must look like '23-7'") from exc
    if not (0 <= start <= 23 and 0 <= end <= 23):
        raise ConfigError("PA_QUIET_HOURS hours must be between 0 and 23")
    return start, end


WEBHOOK_HOSTS = ("discord.com", "discordapp.com")


def _parse_webhook(raw: str | None) -> str | None:
    """The Discord webhook URL. Error messages never contain the value."""
    if not raw:
        return None
    try:
        parts = urllib.parse.urlsplit(raw)
        host = parts.hostname
    except ValueError as exc:
        raise ConfigError("PA_DISCORD_WEBHOOK is not a valid URL") from exc
    if parts.scheme != "https":
        raise ConfigError("PA_DISCORD_WEBHOOK must be an https:// URL")
    if host not in WEBHOOK_HOSTS or not parts.path.startswith("/api/webhooks/"):
        raise ConfigError("PA_DISCORD_WEBHOOK must be a Discord webhook URL (https://discord.com/api/webhooks/...)")
    return raw


def _parse_public_approval_url(raw: str | None) -> str | None:
    """Base URL of the approval page as the phone sees it; https is added when missing."""
    if not raw:
        return None
    if raw.lower().startswith("http://"):
        raise ConfigError("PA_PUBLIC_APPROVAL_URL must use https")
    if "://" not in raw:
        raw = f"https://{raw}"
    try:
        parts = urllib.parse.urlsplit(raw)
        host = parts.hostname
    except ValueError as exc:
        raise ConfigError("PA_PUBLIC_APPROVAL_URL is not a valid URL") from exc
    if parts.scheme != "https" or not host or parts.query or parts.fragment or parts.username:
        raise ConfigError("PA_PUBLIC_APPROVAL_URL must look like https://host[/prefix]")
    return raw.rstrip("/")


def _parse_trusted_clients(raw: str | None, name: str = "PA_TRUSTED_CLIENTS",
                           ) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    """Extra client networks allowed on /escalate and /internal/ (loopback always is).

    Needed when `serve` runs in a container: published ports reach it from the
    bridge gateway (e.g. 172.17.0.1), not from loopback. The same rules apply to
    PA_TRUSTED_PROXIES (the proxies whose X-Forwarded-For the web listener believes).
    """
    if not raw:
        return ()
    networks = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            network = ipaddress.ip_network(part, strict=False)
        except ValueError as exc:
            raise ConfigError(f"{name} must be a comma-separated list of IP networks") from exc
        if network.prefixlen == 0 or not network.is_private:
            raise ConfigError(f"{name} may only name private or loopback networks, not all addresses")
        networks.append(network)
    return tuple(networks)


DEFAULT_TRUSTED_PROXIES = "127.0.0.1,::1"  # tailscale serve and a local Caddy both connect from loopback
_LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "[::1]")


def _parse_web_origin(raw: str | None) -> str | None:
    """PA_WEB_ORIGIN: the one origin the web app is served from, e.g. https://agent.tailnet.ts.net.

    https only; plain http only for a loopback host (local tests). No path, query or user info,
    because CSRF and passkeys compare it byte for byte with the browser's Origin.
    """
    if not raw:
        return None
    try:
        parts = urllib.parse.urlsplit(raw.strip())
        port = parts.port
    except ValueError as exc:
        raise ConfigError("PA_WEB_ORIGIN is not a valid origin") from exc
    host = (parts.hostname or "").lower()
    netloc_host = f"[{host}]" if ":" in host else host
    if (not host or parts.path not in ("", "/") or parts.query or parts.fragment or parts.username
            or parts.password or parts.scheme not in ("https", "http")
            or (parts.scheme == "http" and netloc_host not in _LOOPBACK_HOSTS)):
        raise ConfigError("PA_WEB_ORIGIN must look like https://host[:port] (http only for 127.0.0.1)")
    default = {"https": 443, "http": 80}[parts.scheme]  # browsers send the origin without its default port
    return f"{parts.scheme}://{netloc_host}" + (f":{port}" if port and port != default else "")


NTFY_TOKEN_RE = re.compile(r"^tk_[A-Za-z0-9]{20,64}$")


def _parse_ntfy_url(raw: str | None) -> str | None:
    """PA_NTFY_URL: the full topic URL of your own ntfy server (https, or http on this machine).

    It is treated as a secret (a topic name is a password on servers without access control)."""
    if not raw:
        return None
    try:
        parts = urllib.parse.urlsplit(raw)
        host = parts.hostname
    except ValueError as exc:
        raise ConfigError("PA_NTFY_URL is not a valid URL") from exc
    local = host in ("127.0.0.1", "localhost", "::1")
    topic = parts.path.strip("/")
    if (parts.scheme != "https" and not (parts.scheme == "http" and local)) or not host or parts.query \
            or parts.fragment or parts.username or not topic or "/" in topic:
        raise ConfigError("PA_NTFY_URL must look like https://host/topic (http only on this machine)")
    return raw.rstrip("/")


def _parse_ntfy_token(raw: str | None) -> str | None:
    """PA_NTFY_TOKEN: an ntfy access token (secret). The error never contains the value."""
    if not raw:
        return None
    if not NTFY_TOKEN_RE.fullmatch(raw):
        raise ConfigError("PA_NTFY_TOKEN must look like tk_<letters and digits>, as issued by ntfy")
    return raw


TELEGRAM_TOKEN_RE = re.compile(r"^(\d{5,16}):([A-Za-z0-9_-]{30,64})$")


def _parse_telegram_token(raw: str | None) -> str | None:
    """The Telegram bot token (a secret). The error never contains the value."""
    if not raw:
        return None
    if not TELEGRAM_TOKEN_RE.fullmatch(raw):
        raise ConfigError("PA_TELEGRAM_TOKEN must look like <bot id>:<secret>, exactly as issued for the bot")
    return raw


NOTIFY_KINDS = ("brief", "alert", "approval", "task_done", "info", "mail", "security")
NOTIFY_TARGETS = ("telegram", "discord", "ntfy")


def _parse_route(kind: str, raw: str | None) -> tuple[str, ...] | None:
    """PA_NOTIFY_<KIND>: a comma list of telegram, discord, ntfy or none. None means: default rule."""
    if raw is None:
        return None
    name = f"PA_NOTIFY_{kind.upper()}"
    values: list[str] = []
    for part in raw.split(","):
        value = part.strip().lower()
        if not value:
            continue
        if value not in NOTIFY_TARGETS + ("none",):
            raise ConfigError(f"{name} must be a comma-separated list of telegram, discord, ntfy or none")
        if value not in values:
            values.append(value)
    if not values:
        raise ConfigError(f"{name} must be a comma-separated list of telegram, discord, ntfy or none")
    if "none" in values and len(values) > 1:
        raise ConfigError(f"{name}: none cannot be combined with a channel")
    if kind == "approval" and len(values) > 1:
        raise ConfigError("PA_NOTIFY_APPROVAL takes exactly one value (one delivery path per approval)")
    return tuple(values)


def _validate_routes(routes: tuple[tuple[str, tuple[str, ...]], ...], telegram_token: str | None,
                     discord_webhook: str | None, public_approval_url: str | None,
                     ntfy_url: str | None = None) -> None:
    for kind, route in routes:
        name = f"PA_NOTIFY_{kind.upper()}"
        if "ntfy" in route and not ntfy_url:
            raise ConfigError(f"{name}=ntfy needs PA_NTFY_URL")
        if "telegram" in route and not telegram_token:
            raise ConfigError(f"{name}=telegram needs PA_TELEGRAM_TOKEN")
        if "discord" in route and not discord_webhook:
            raise ConfigError(f"{name}=discord needs PA_DISCORD_WEBHOOK")
        # discord and ntfy post a notice with the one-time page link: the page decides (MB356 2b)
        if kind == "approval" and route in (("discord",), ("ntfy",)) and not public_approval_url:
            raise ConfigError(f"PA_NOTIFY_APPROVAL={route[0]} needs PA_PUBLIC_APPROVAL_URL")


_BRIEF_TIME = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
MODULE_DEFAULTS = parse_modules(None)

# Exactly one way to reach Claude per installation: the owner's own subscription
# (Claude Code login) or an API key that is billed per token. Never both.
ACCESS_MODES = ("subscription", "api")
BRIEF_DISCORD_MODES = ("counts", "full")
BRIEF_TELEGRAM_MODES = ("counts", "full")
TASK_DISCORD_MODES = ("off", "counts")
TASK_DETAIL_MODES = ("counts", "title")
TELEGRAM_TASK_MODES = ("queue", "off")
MAIL_TELEGRAM_MODES = ("off", "counts", "subjects", "full")
MAIL_PUSH_MODES = ("off", "count", "detail", "full")
SECURITY_PUSH_MODES = ("auto", "on", "off")
_KEEP_SENDER_RE = re.compile(r"(?:[a-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64})?@[a-z0-9-]+(?:\.[a-z0-9-]+)+")
_TRUE = ("1", "true", "yes", "on")
_FALSE = ("0", "false", "no", "off")


def _env_bool(name: str, default: bool) -> bool:
    """on/off switch; the error never echoes the value."""
    raw = _env(name)
    if raw is None:
        return default
    value = raw.lower()
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    raise ConfigError(f"{name} must be 'on' or 'off'")


def _parse_brief_time(raw: str | None) -> tuple[int, int] | None:
    """Parse "07:30" (or "7:30") into (7, 30). None or empty turns the morning brief off."""
    if not raw:
        return None
    match = _BRIEF_TIME.fullmatch(raw)
    if not match:
        raise ConfigError("PA_BRIEF_TIME must look like 07:30")
    return int(match[1]), int(match[2])


def _optional_path(name: str) -> Path | None:
    raw = _env(name)
    return Path(raw).expanduser() if raw else None


def _default_state_dir() -> Path:
    base = _env("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "personal-agent"


def _state_dir() -> Path:
    return Path(_env("PA_STATE_DIR") or _default_state_dir()).expanduser()


def state_dir_from(environ: Mapping[str, str] | None = None) -> Path:
    """The state directory `environ` names, without checking anything else: the settings layer needs it to
    find the saved settings before the whole configuration can be judged."""
    token = _ENVIRON.set(environ)
    try:
        return _state_dir()
    finally:
        _ENVIRON.reset(token)


# Pinned model id (Marco 14.11.2026, B7): an alias like "sonnet" silently moves to the next release.
# Checked against the Claude models overview on 14.11.2026. PA_CLAUDE_MODEL still accepts an alias.
DEFAULT_CLAUDE_MODEL = "claude-sonnet-5-5"

@dataclass(frozen=True)
class TwilioConfig:
    account_sid: str
    auth_token: str
    from_number: str


@dataclass(frozen=True)
class Config:
    state_dir: Path
    status_dir: Path
    bind_host: str = "127.0.0.1"
    port: int = 8787
    api_token: str | None = None
    provider: str = "fake"
    call_to: str | None = None
    call_pin: str | None = None
    public_url: str | None = None
    language: str = "en"
    max_calls_per_day: int = 3
    min_call_interval_min: int = 30
    quiet_hours: tuple[int, int] | None = None
    waiting_escalate_min: int = 0
    status_max_age_min: int = 24 * 60
    twilio: TwilioConfig | None = field(default=None, repr=False)
    claude_bin: str = "claude"
    claude_model: str = DEFAULT_CLAUDE_MODEL
    vault_dir: Path | None = None
    vault_context_chars: int = 3000
    core_plugin: Path | None = None  # PA_CORE_PLUGIN_DIR; None means auto-discovery
    core_plugin_off: bool = False    # PA_CORE_PLUGIN_DIR=off
    claude_config_dir: Path | None = None
    claude_oauth_token: str | None = field(default=None, repr=False)
    access_mode: str = "subscription"
    claude_api_key: str | None = field(default=None, repr=False)  # only in access_mode "api"
    modules: tuple[str, ...] = MODULE_DEFAULTS  # PA_MODULES (modules.py)
    rhythm_midday: tuple[int, int] | None = None   # PA_RHYTHM_MIDDAY HH:MM (rhythm.py); None = off
    rhythm_evening: tuple[int, int] | None = None  # PA_RHYTHM_EVENING HH:MM
    rhythm_weekly: tuple[int, int, int] | None = None  # PA_RHYTHM_WEEKLY "fri 16:30"
    stt_command: tuple[str, ...] | None = None  # PA_STT_COMMAND (stt.py); None = voice messages off
    stt_timeout_s: int = 120
    voice_max_s: int = 120              # PA_VOICE_MAX_S: longer voice messages are refused
    ffmpeg_bin: str = "ffmpeg"
    spend_cap_day_usd: float = 3.0      # access_mode "api" only (spend.SpendGuard)
    spend_cap_month_usd: float = 40.0
    approval_timeout_s: int = 300
    quota_stop: float = 0.9
    router_small_model: str | None = "haiku"
    router_small_max_chars: int = 160
    discord_webhook: str | None = field(default=None, repr=False)
    public_approval_url: str | None = None
    approval_pin: str | None = field(default=None, repr=False)
    trusted_clients: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = ()
    brief_time: tuple[int, int] | None = None  # PA_BRIEF_TIME, local (hour, minute); None = off
    brief_grace_min: int = 120
    brief_polish: bool = False
    brief_discord: str = "counts"  # "counts": only counts go to Discord; "full": the escaped text
    tasks_enabled: bool = True       # PA_TASKS
    task_parallel: int = 2           # PA_TASK_PARALLEL, 1..2
    task_model: str | None = None    # PA_TASK_MODEL; None: the chat's model
    task_timeout_s: int = 900        # PA_TASK_TIMEOUT_S
    task_quota_stop: float = 0.8     # PA_TASK_QUOTA_STOP, at most quota_stop
    task_discord: str = "off"        # PA_TASK_DISCORD: off | counts
    task_delegation: bool = False    # PA_TASK_DELEGATION
    time_note: bool = True           # PA_TIME_NOTE: time, gap and events in front of each model turn
    task_max_age_h: int = 24         # PA_TASK_MAX_AGE_H: older queued tasks expire
    domain_context_chars: int = 4000  # PA_DOMAIN_CONTEXT_CHARS: domain notes per helper prompt, 0 = none
    sessions_source: str = "hooks"   # PA_SESSIONS_SOURCE: hooks | agents | both (chat `sessions` only)
    telegram_token: str | None = field(default=None, repr=False)  # PA_TELEGRAM_TOKEN (secret)
    ntfy_url: str | None = field(default=None, repr=False)  # PA_NTFY_URL (full topic URL, secret)
    ntfy_token: str | None = field(default=None, repr=False)  # PA_NTFY_TOKEN (secret, optional)
    ntfy_inbound: bool = False  # PA_NTFY_INBOUND: read the owner's messages from the same topic (default off)
    chat_devices: bool = False  # PA_CHAT_DEVICES: POST /chat for paired phones over tailscale serve (default off)
    web_enabled: bool = False   # PA_WEB: the web listener for the app (L1), its own port
    web_port: int = 8788        # PA_WEB_PORT
    web_origin: str | None = None  # PA_WEB_ORIGIN: https://host[:port] the app is served from
    # PA_TRUSTED_PROXIES: only their X-Forwarded-For counts for the client address (web listener)
    trusted_proxies: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = ()
    # PA_NOTIFY_<KIND>, only the kinds set explicitly, e.g. (("alert", ("discord",)),)
    notify_routes: tuple[tuple[str, tuple[str, ...]], ...] = ()
    brief_telegram: str = "full"       # PA_BRIEF_TELEGRAM: what the brief shows on Telegram
    notify_task_detail: str = "counts"  # PA_NOTIFY_TASK_DETAIL: counts | title (id, status, cleaned title)
    telegram_inbound: bool = True      # PA_TELEGRAM_INBOUND: chat over Telegram (approvals always work)
    telegram_tasks: str = "queue"      # PA_TELEGRAM_TASKS: queue | off (`task ...` from Telegram)
    telegram_max_turns_per_hour: int = 30  # PA_TELEGRAM_MAX_TURNS_PER_HOUR: model turns from Telegram
    # PA_MAIL_CONFIG: the 0600 connector file with mail passwords; only the mail worker reads it.
    mail_config: Path | None = None
    mail_days: int = 7               # PA_MAIL_DAYS: window of `mail` (UID SEARCH SINCE)
    mail_max_per_folder: int = 50    # PA_MAIL_MAX_PER_FOLDER: newest messages kept per folder
    mail_timeout_s: int = 45         # PA_MAIL_TIMEOUT_S: one worker call
    mail_cache_s: int = 300          # PA_MAIL_CACHE_S: `mail` reuses a fresher cache
    mail_telegram: str = "counts"    # PA_MAIL_TELEGRAM: off | counts | subjects | full
    mail_keep_senders: tuple[str, ...] = ()  # PA_MAIL_KEEP_SENDERS: addresses or @domains never sorted away
    mail_keep_subjects: tuple[str, ...] = ()  # PA_MAIL_KEEP_SUBJECTS: subject markers never sorted away (case-folded)
    mail_sort: bool = False  # PA_MAIL_SORT: `mail sort` may change the mailbox (plus allow_sort per account)
    # PA_MAIL_TO_POINTS: the mail check parks a fixed-text proposal in the steward for a deadline or payment date
    # it finds in new important mail (never the mail's own words; the person has to take it over by hand)
    mail_to_points: bool = False
    mail_send: bool = False  # PA_MAIL_SEND: `mail send` may send own drafts after a level-3 approval (plus allow_send)
    # PA_MAIL_WORKER_SERVICE: reach the mail worker through its systemd service (its own system user, root-owned
    # copy, config in /etc/personal-agent, socket in /run/personal-agent-mail): the hardened setup; sending needs it
    mail_worker_service: bool = False
    # PA_INSTANCE: name of this instance on a shared host ("" = the first instance). It only selects the names and
    # paths of the hardened mail worker (mailconfig.worker_paths). Process environment only: settings.EDITABLE
    # does not list it, so the app and settings.json can never change it.
    instance: str = ""
    approval_code: bool = False
    mail_sort_days: int = 7  # PA_MAIL_SORT_DAYS: only INBOX mail of the last N days is sorted (1-60)
    mail_poll_min: int = 0  # PA_MAIL_POLL_MIN: serve checks the mail every N minutes (5-60); 0 = off
    mail_push: str = "count"  # PA_MAIL_PUSH: off | count | detail (plus sender, subject) | full (plus urgency, text)
    security_push: str = "auto"  # PA_SECURITY_PUSH: auto | on | off (browser web push for security notices, 2d)
    mail_summary_model: str | None = None  # PA_MAIL_SUMMARY_MODEL: local model that summarizes for "full"
    ollama_url: str = DEFAULT_OLLAMA_URL   # PA_OLLAMA_URL: loopback only, mail text never leaves the machine
    # names of saved settings that settings.load_config left out because they no longer pass; never values.
    # No variable of its own: the watcher and the system view report it.
    settings_dropped: tuple[str, ...] = ()

    def route(self, kind: str) -> tuple[str, ...] | None:
        """The explicit PA_NOTIFY_<KIND> channels, or None for the default rule (notify.resolve_route)."""
        return dict(self.notify_routes).get(kind)

    @property
    def remote_approvals(self) -> bool:
        """Whether `serve` offers approvals from the phone: Telegram buttons, or an ntfy or
        Discord notice plus the one-time link."""
        return (bool((self.discord_webhook or self.ntfy_url) and self.public_approval_url)
                or bool(self.telegram_token))

    @property
    def escalation_enabled(self) -> bool:
        """Phone escalation runs only with a number and a PIN (both optional since 15.11.2026)."""
        return bool(self.call_to and self.call_pin)

    @property
    def vault_path(self) -> Path:
        """The vault: the assistant's Markdown workspace (PA_VAULT_DIR or state_dir/vault)."""
        return self.vault_dir or self.state_dir / "vault"

    def bridge_paths(self) -> tuple[Path, Path]:
        """Working directory (the vault) and Claude Code config directory for the assistant."""
        config_dir = self.claude_config_dir or self.state_dir / "claude-config"
        return self.vault_path, config_dir

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> "Config":
        """The configuration from `environ` (default: os.environ), with every check below.

        The settings layers (settings.py) pass `{**settings_json, **os.environ}` here, so a value
        saved by the app goes through exactly the same validation as one set by the operator.
        """
        token = _ENVIRON.set(environ)
        try:
            return cls._from_env()
        finally:
            _ENVIRON.reset(token)

    @classmethod
    def _from_env(cls) -> "Config":
        state_dir = _state_dir()
        status_dir = Path(_env("PA_STATUS_DIR") or state_dir / "sessions").expanduser()
        provider = (_env("PA_PROVIDER", "fake") or "fake").lower()
        if provider not in ("fake", "twilio"):
            raise ConfigError("PA_PROVIDER must be 'fake' or 'twilio'")
        language = (_env("PA_LANGUAGE", "en") or "en").lower()
        if language not in ("en", "de"):
            raise ConfigError("PA_LANGUAGE must be 'en' or 'de'")

        twilio = None
        if provider == "twilio":
            sid = _env("TWILIO_ACCOUNT_SID")
            token = _env("TWILIO_AUTH_TOKEN")
            from_number = _env("TWILIO_FROM")
            if not (sid and token and from_number):
                raise ConfigError(
                    "PA_PROVIDER=twilio needs TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN and TWILIO_FROM"
                )
            twilio = TwilioConfig(sid, token, from_number)

        approval_timeout_s = _env_int("PA_APPROVAL_TIMEOUT_S", 300)
        if not 10 <= approval_timeout_s <= 3600:
            raise ConfigError("PA_APPROVAL_TIMEOUT_S must be between 10 and 3600 seconds")
        quota_stop = _env_float("PA_QUOTA_STOP", 0.9)
        if not 0 < quota_stop <= 1:
            raise ConfigError("PA_QUOTA_STOP must be greater than 0 and at most 1 (e.g. 0.9)")
        small_model = _env("PA_ROUTER_SMALL_MODEL", "haiku")
        if small_model is not None and small_model.lower() in ("off", "none", "0"):
            small_model = None
        small_max_chars = _env_int("PA_ROUTER_SMALL_MAX_CHARS", 160)
        if not 20 <= small_max_chars <= 2000:
            raise ConfigError("PA_ROUTER_SMALL_MAX_CHARS must be between 20 and 2000")
        approval_pin = _env("PA_APPROVAL_PIN")
        if approval_pin is not None:
            validate_pin(approval_pin, "PA_APPROVAL_PIN")
        vault_dir = _optional_path("PA_VAULT_DIR")
        legacy_workdir = _optional_path("PA_WORKDIR")  # legacy alias of PA_VAULT_DIR
        if vault_dir and legacy_workdir and vault_dir.resolve() != legacy_workdir.resolve():
            raise ConfigError("set PA_VAULT_DIR or PA_WORKDIR, not both")
        vault_context_chars = _env_int("PA_VAULT_CONTEXT_CHARS", 3000)
        if not 0 <= vault_context_chars <= 12000:
            raise ConfigError("PA_VAULT_CONTEXT_CHARS must be between 0 and 12000 (0 turns note excerpts off)")
        core_raw = _env("PA_CORE_PLUGIN_DIR")
        core_plugin_off = core_raw is not None and core_raw.lower() in ("off", "none", "0")
        core_plugin = None if core_raw is None or core_plugin_off else Path(core_raw).expanduser()
        brief_grace_min = _env_int("PA_BRIEF_GRACE_MIN", 120)
        if not 1 <= brief_grace_min <= 720:
            raise ConfigError("PA_BRIEF_GRACE_MIN must be between 1 and 720 minutes")
        try:
            modules = parse_modules(_env("PA_MODULES"))
        except ValueError as exc:
            raise ConfigError(f"PA_MODULES: {exc}") from None
        try:
            rhythm_midday = parse_slot_time(_env("PA_RHYTHM_MIDDAY")) if "brief" in modules else None
            rhythm_evening = parse_slot_time(_env("PA_RHYTHM_EVENING")) if "brief" in modules else None
            rhythm_weekly = parse_weekly(_env("PA_RHYTHM_WEEKLY")) if "brief" in modules else None
        except ValueError:
            raise ConfigError("PA_RHYTHM_MIDDAY/EVENING take HH:MM; PA_RHYTHM_WEEKLY takes e.g. 'fri 16:30'") from None
        try:
            stt_command = parse_stt_command(_env("PA_STT_COMMAND")) if "voice" in modules else None
        except ValueError as exc:
            raise ConfigError(str(exc)) from None
        stt_timeout_s = _env_int("PA_STT_TIMEOUT_S", 120)
        if not 10 <= stt_timeout_s <= 600:
            raise ConfigError("PA_STT_TIMEOUT_S must be between 10 and 600 seconds")
        voice_max_s = _env_int("PA_VOICE_MAX_S", 120)
        if not 5 <= voice_max_s <= 600:
            raise ConfigError("PA_VOICE_MAX_S must be between 5 and 600 seconds")
        brief_discord = (_env("PA_BRIEF_DISCORD", "counts") or "counts").lower()
        if brief_discord not in BRIEF_DISCORD_MODES:
            raise ConfigError("PA_BRIEF_DISCORD must be 'counts' or 'full'")
        tasks_enabled = _env_bool("PA_TASKS", True) and "tasks" in modules
        task_parallel = _env_int("PA_TASK_PARALLEL", 2)
        if not 1 <= task_parallel <= 2:
            raise ConfigError("PA_TASK_PARALLEL must be 1 or 2")
        task_timeout_s = _env_int("PA_TASK_TIMEOUT_S", 900)
        if not 60 <= task_timeout_s <= 3600:
            raise ConfigError("PA_TASK_TIMEOUT_S must be between 60 and 3600 seconds")
        task_quota_stop = _env_float("PA_TASK_QUOTA_STOP", min(0.8, quota_stop))
        if not 0 < task_quota_stop <= quota_stop:
            raise ConfigError("PA_TASK_QUOTA_STOP must be greater than 0 and at most PA_QUOTA_STOP")
        task_discord = (_env("PA_TASK_DISCORD", "off") or "off").lower()
        if task_discord not in TASK_DISCORD_MODES:
            raise ConfigError("PA_TASK_DISCORD must be 'off' or 'counts'")
        task_max_age_h = _env_int("PA_TASK_MAX_AGE_H", 24)
        if not 1 <= task_max_age_h <= 24 * 30:
            raise ConfigError("PA_TASK_MAX_AGE_H must be between 1 and 720 hours")
        domain_context_chars = _env_int("PA_DOMAIN_CONTEXT_CHARS", 4000)
        if not 0 <= domain_context_chars <= 8000:
            raise ConfigError("PA_DOMAIN_CONTEXT_CHARS must be between 0 and 8000 (0 attaches no domain notes)")
        if "domains" not in modules:
            domain_context_chars = 0
        sessions_source = (_env("PA_SESSIONS_SOURCE", "hooks") or "hooks").lower()
        if sessions_source not in SESSION_SOURCES:
            raise ConfigError("PA_SESSIONS_SOURCE must be 'hooks', 'agents' or 'both'")
        discord_webhook = _parse_webhook(_env("PA_DISCORD_WEBHOOK"))
        public_approval_url = _parse_public_approval_url(_env("PA_PUBLIC_APPROVAL_URL"))
        telegram_token = _parse_telegram_token(_env("PA_TELEGRAM_TOKEN")) if "telegram" in modules else None
        notify_routes = tuple(
            (kind, route) for kind in NOTIFY_KINDS
            if (route := _parse_route(kind, _env(f"PA_NOTIFY_{kind.upper()}"))) is not None
        )
        ntfy_url = _parse_ntfy_url(_env("PA_NTFY_URL"))
        ntfy_token = _parse_ntfy_token(_env("PA_NTFY_TOKEN"))
        if ntfy_token and not ntfy_url:
            raise ConfigError("PA_NTFY_TOKEN is set but PA_NTFY_URL is not")
        ntfy_inbound = _env_bool("PA_NTFY_INBOUND", False)
        chat_devices = _env_bool("PA_CHAT_DEVICES", False)
        if ntfy_inbound and not (ntfy_url and ntfy_token):
            raise ConfigError("PA_NTFY_INBOUND needs PA_NTFY_URL and PA_NTFY_TOKEN (a topic only you can write to)")
        _validate_routes(notify_routes, telegram_token, discord_webhook, public_approval_url, ntfy_url)
        brief_telegram = (_env("PA_BRIEF_TELEGRAM", "full") or "full").lower()
        if brief_telegram not in BRIEF_TELEGRAM_MODES:
            raise ConfigError("PA_BRIEF_TELEGRAM must be 'counts' or 'full'")
        notify_task_detail = (_env("PA_NOTIFY_TASK_DETAIL", "counts") or "counts").lower()
        if notify_task_detail not in TASK_DETAIL_MODES:
            raise ConfigError("PA_NOTIFY_TASK_DETAIL must be 'counts' or 'title'")
        telegram_tasks = (_env("PA_TELEGRAM_TASKS", "queue") or "queue").lower()
        if telegram_tasks not in TELEGRAM_TASK_MODES:
            raise ConfigError("PA_TELEGRAM_TASKS must be 'queue' or 'off'")
        telegram_max_turns = _env_int("PA_TELEGRAM_MAX_TURNS_PER_HOUR", 30)
        if not 1 <= telegram_max_turns <= 600:
            raise ConfigError("PA_TELEGRAM_MAX_TURNS_PER_HOUR must be between 1 and 600")
        access_mode = (_env("PA_ACCESS_MODE", "subscription") or "subscription").lower()
        if access_mode not in ACCESS_MODES:
            raise ConfigError("PA_ACCESS_MODE must be 'subscription' or 'api'")
        oauth_token = _env("CLAUDE_CODE_OAUTH_TOKEN")
        api_key = None
        if access_mode == "api":
            api_key = _env("ANTHROPIC_API_KEY")
            if not api_key:
                raise ConfigError("PA_ACCESS_MODE=api needs ANTHROPIC_API_KEY")
            if oauth_token:
                raise ConfigError(
                    "PA_ACCESS_MODE=api must not be combined with CLAUDE_CODE_OAUTH_TOKEN "
                    "(exactly one access path per installation)"
                )
        spend_cap_month = _env_float("PA_SPEND_CAP_MONTH_USD", 40.0)
        if not 0 < spend_cap_month <= 10_000:
            raise ConfigError("PA_SPEND_CAP_MONTH_USD must be greater than 0 and at most 10000")
        spend_cap_day = _env_float("PA_SPEND_CAP_DAY_USD", min(3.0, spend_cap_month))
        if not 0 < spend_cap_day <= spend_cap_month:
            raise ConfigError("PA_SPEND_CAP_DAY_USD must be greater than 0 and at most PA_SPEND_CAP_MONTH_USD")
        mail_config = _optional_path("PA_MAIL_CONFIG") if "mail" in modules else None
        if mail_config is not None and not mail_config.is_absolute():
            raise ConfigError("PA_MAIL_CONFIG must be an absolute path")
        mail_worker_service = _env_bool("PA_MAIL_WORKER_SERVICE", False)
        from .mailconfig import check_instance, worker_paths

        try:
            instance = check_instance(_env("PA_INSTANCE") or "")
        except ValueError as exc:
            raise ConfigError(str(exc)) from None
        if mail_worker_service and "mail" in modules:
            system_config = worker_paths(instance).system_config
            if mail_config is not None and mail_config != system_config:
                raise ConfigError(f"with PA_MAIL_WORKER_SERVICE=on the mail config is {system_config}: "
                                  "set PA_MAIL_CONFIG to it or remove PA_MAIL_CONFIG")
            mail_config = system_config
        # Level-3 approvals ask for the authenticator code (checked by the mail worker) instead of the PIN;
        # PA_APPROVAL_CODE=off is the way back to the PIN when the worker is broken.
        approval_code = (_env_bool("PA_APPROVAL_CODE", True) and mail_worker_service and mail_config is not None)
        mail_days = _env_int("PA_MAIL_DAYS", 7)
        if not 1 <= mail_days <= 60:
            raise ConfigError("PA_MAIL_DAYS must be between 1 and 60")
        mail_max_per_folder = _env_int("PA_MAIL_MAX_PER_FOLDER", 50)
        if not 10 <= mail_max_per_folder <= 100:
            raise ConfigError("PA_MAIL_MAX_PER_FOLDER must be between 10 and 100")
        mail_timeout_s = _env_int("PA_MAIL_TIMEOUT_S", 45)
        if not 10 <= mail_timeout_s <= 180:
            raise ConfigError("PA_MAIL_TIMEOUT_S must be between 10 and 180 seconds")
        mail_cache_s = _env_int("PA_MAIL_CACHE_S", 300)
        if not 0 <= mail_cache_s <= 3600:
            raise ConfigError("PA_MAIL_CACHE_S must be between 0 and 3600 seconds")
        mail_telegram = (_env("PA_MAIL_TELEGRAM", "counts") or "counts").lower()
        if mail_telegram not in MAIL_TELEGRAM_MODES:
            raise ConfigError("PA_MAIL_TELEGRAM must be 'off', 'counts', 'subjects' or 'full'")
        mail_keep_senders = tuple(dict.fromkeys(
            item.strip().lower() for item in (_env("PA_MAIL_KEEP_SENDERS", "") or "").split(",") if item.strip()))
        if len(mail_keep_senders) > 50 or not all(_KEEP_SENDER_RE.fullmatch(item) for item in mail_keep_senders):
            raise ConfigError("PA_MAIL_KEEP_SENDERS must be up to 50 comma-separated addresses or @domains")
        mail_keep_subjects = tuple(dict.fromkeys(
            item.strip().casefold() for item in (_env("PA_MAIL_KEEP_SUBJECTS", "") or "").split(",") if item.strip()))
        if len(mail_keep_subjects) > 20 or not all(3 <= len(item) <= 60 and item.isprintable()
                                                   for item in mail_keep_subjects):
            raise ConfigError("PA_MAIL_KEEP_SUBJECTS must be up to 20 comma-separated subject markers of 3-60 characters")
        mail_sort_days = _env_int("PA_MAIL_SORT_DAYS", 7)
        if not 1 <= mail_sort_days <= 60:
            raise ConfigError("PA_MAIL_SORT_DAYS must be between 1 and 60")
        mail_poll_min = _env_int("PA_MAIL_POLL_MIN", 0)
        if mail_poll_min != 0 and not 5 <= mail_poll_min <= 60:
            raise ConfigError("PA_MAIL_POLL_MIN must be 0 (off) or between 5 and 60 minutes")
        mail_push = (_env("PA_MAIL_PUSH", "count") or "count").lower()
        security_push = (_env("PA_SECURITY_PUSH", "auto") or "auto").lower()
        if security_push not in SECURITY_PUSH_MODES:
            raise ConfigError("PA_SECURITY_PUSH must be 'auto', 'on' or 'off'")
        if mail_push not in MAIL_PUSH_MODES:
            raise ConfigError("PA_MAIL_PUSH must be 'off', 'count', 'detail' or 'full'")
        mail_summary_model = (_env("PA_MAIL_SUMMARY_MODEL", "") or "").strip()
        if mail_summary_model.lower() in ("", "off"):
            mail_summary_model = None
        elif not MODEL_NAME.fullmatch(mail_summary_model) or CLOUD_MODEL.search(mail_summary_model):
            raise ConfigError("PA_MAIL_SUMMARY_MODEL must be a local model such as qwen3.5:4b, or 'off'")
        try:
            ollama_url = loopback_url(_env("PA_OLLAMA_URL", DEFAULT_OLLAMA_URL) or DEFAULT_OLLAMA_URL)
        except ValueError as exc:
            raise ConfigError(f"PA_OLLAMA_URL: {exc}") from None
        web_port = _env_int("PA_WEB_PORT", 8788)
        if not 1 <= web_port <= 65535:
            raise ConfigError("PA_WEB_PORT must be between 1 and 65535")
        trusted_proxies = _parse_trusted_clients(_env("PA_TRUSTED_PROXIES", DEFAULT_TRUSTED_PROXIES),
                                                 "PA_TRUSTED_PROXIES")

        return cls(
            state_dir=state_dir,
            status_dir=status_dir,
            bind_host=_env("PA_BIND_HOST", "127.0.0.1") or "127.0.0.1",
            port=_env_int("PA_PORT", 8787),
            api_token=_env("PA_API_TOKEN"),
            provider=provider,
            call_to=_env("PA_CALL_TO"),
            call_pin=_env("PA_CALL_PIN"),
            public_url=(_env("PA_PUBLIC_URL") or "").rstrip("/") or None,
            language=language,
            max_calls_per_day=_env_int("PA_MAX_CALLS_PER_DAY", 3),
            min_call_interval_min=_env_int("PA_MIN_CALL_INTERVAL_MIN", 30),
            quiet_hours=_parse_quiet_hours(_env("PA_QUIET_HOURS")),
            waiting_escalate_min=_env_int("PA_WAITING_ESCALATE_MIN", 0),
            status_max_age_min=_env_int("PA_STATUS_MAX_AGE_MIN", 24 * 60),
            twilio=twilio,
            claude_bin=_env("PA_CLAUDE_BIN", "claude") or "claude",
            claude_model=_env("PA_CLAUDE_MODEL", DEFAULT_CLAUDE_MODEL) or DEFAULT_CLAUDE_MODEL,
            vault_dir=vault_dir or legacy_workdir,
            vault_context_chars=vault_context_chars,
            core_plugin=core_plugin,
            core_plugin_off=core_plugin_off,
            claude_config_dir=_optional_path("PA_CLAUDE_CONFIG_DIR"),
            claude_oauth_token=oauth_token,
            access_mode=access_mode,
            claude_api_key=api_key,
            spend_cap_day_usd=spend_cap_day,
            spend_cap_month_usd=spend_cap_month,
            approval_timeout_s=approval_timeout_s,
            quota_stop=quota_stop,
            router_small_model=small_model,
            router_small_max_chars=small_max_chars,
            discord_webhook=discord_webhook,
            ntfy_url=ntfy_url,
            ntfy_token=ntfy_token,
            ntfy_inbound=ntfy_inbound,
            chat_devices=chat_devices,
            web_enabled=_env_bool("PA_WEB", False),
            web_port=web_port,
            web_origin=_parse_web_origin(_env("PA_WEB_ORIGIN")),
            trusted_proxies=trusted_proxies,
            public_approval_url=public_approval_url,
            approval_pin=approval_pin,
            trusted_clients=_parse_trusted_clients(_env("PA_TRUSTED_CLIENTS")),
            brief_time=_parse_brief_time(_env("PA_BRIEF_TIME")) if "brief" in modules else None,
            modules=modules,
            rhythm_midday=rhythm_midday,
            rhythm_evening=rhythm_evening,
            rhythm_weekly=rhythm_weekly,
            stt_command=stt_command,
            stt_timeout_s=stt_timeout_s,
            voice_max_s=voice_max_s,
            ffmpeg_bin=_env("PA_FFMPEG", "ffmpeg") or "ffmpeg",
            brief_grace_min=brief_grace_min,
            brief_polish=_env_bool("PA_BRIEF_POLISH", False),  # "on" works like everywhere else (T-78)
            brief_discord=brief_discord,
            tasks_enabled=tasks_enabled,
            task_parallel=task_parallel,
            task_model=_env("PA_TASK_MODEL"),
            task_timeout_s=task_timeout_s,
            task_quota_stop=task_quota_stop,
            task_discord=task_discord,
            task_delegation=_env_bool("PA_TASK_DELEGATION", False),
            time_note=_env_bool("PA_TIME_NOTE", True),
            task_max_age_h=task_max_age_h,
            domain_context_chars=domain_context_chars,
            sessions_source=sessions_source,
            telegram_token=telegram_token,
            notify_routes=notify_routes,
            brief_telegram=brief_telegram,
            notify_task_detail=notify_task_detail,
            telegram_inbound=_env_bool("PA_TELEGRAM_INBOUND", True),
            telegram_tasks=telegram_tasks,
            telegram_max_turns_per_hour=telegram_max_turns,
            mail_config=mail_config,
            mail_days=mail_days,
            mail_max_per_folder=mail_max_per_folder,
            mail_timeout_s=mail_timeout_s,
            mail_cache_s=mail_cache_s,
            mail_telegram=mail_telegram,
            mail_keep_senders=mail_keep_senders,
            mail_keep_subjects=mail_keep_subjects,
            mail_sort=_env_bool("PA_MAIL_SORT", False),
            mail_to_points=_env_bool("PA_MAIL_TO_POINTS", False),
            mail_send=_env_bool("PA_MAIL_SEND", False),
            mail_worker_service=mail_worker_service,
            instance=instance,
            approval_code=approval_code,
            mail_sort_days=mail_sort_days,
            mail_poll_min=mail_poll_min,
            mail_push=mail_push,
            security_push=security_push,
            mail_summary_model=mail_summary_model,
            ollama_url=ollama_url,
        )

    def validate_for_serve(self) -> None:
        """`check_serve` plus one log line about a combination that is allowed but does nothing."""
        self.check_serve()
        if self.waiting_escalate_min > 0 and self.waiting_escalate_min >= self.status_max_age_min:
            log.warning("PA_WAITING_ESCALATE_MIN (%d) is not below PA_STATUS_MAX_AGE_MIN (%d): a waiting session is "
                        "dropped as outdated before it can raise an alert", self.waiting_escalate_min,
                        self.status_max_age_min)

    def check_serve(self) -> None:
        """Checks that only matter when the HTTP server runs."""
        # Phone escalation is optional (Marco 15.11.2026, MB195 B): without PA_CALL_TO and PA_CALL_PIN
        # serve still starts, alerts still go to the notice channels, nobody is called.
        if self.api_token is not None and len(self.api_token) < 24:
            raise ConfigError("PA_API_TOKEN must be at least 24 characters long")
        if bool(self.call_to) != bool(self.call_pin):
            raise ConfigError("PA_CALL_TO and PA_CALL_PIN go together: set both for phone escalation, or neither")
        if self.call_pin:
            validate_pin(self.call_pin)
        if self.provider == "twilio" and not self.escalation_enabled:
            raise ConfigError("PA_PROVIDER=twilio needs PA_CALL_TO and PA_CALL_PIN")
        if self.provider == "twilio" and not (self.public_url or "").startswith("https://"):
            raise ConfigError("PA_PUBLIC_URL must be an https:// URL when using Twilio")
        # The URL alone is a misconfiguration; with PA_APPROVAL_PIN it serves confidential notes (/note/).
        if self.public_approval_url and not (self.discord_webhook or self.telegram_token or self.approval_pin):
            raise ConfigError("PA_PUBLIC_APPROVAL_URL needs PA_DISCORD_WEBHOOK, PA_TELEGRAM_TOKEN or PA_APPROVAL_PIN")
        if self.public_approval_url and self.approval_pin:
            validate_pin(self.approval_pin, "PA_APPROVAL_PIN")
        if self.brief_time is not None and not (self.discord_webhook or self.telegram_token
                                                or "ntfy" in (self.route("brief") or ())):
            raise ConfigError("PA_BRIEF_TIME needs PA_DISCORD_WEBHOOK, PA_TELEGRAM_TOKEN or PA_NOTIFY_BRIEF=ntfy")
        if self.remote_approvals:
            # With Telegram, turns that start in Telegram always ask there: level 3 must be
            # deniable safely, so the PIN is required as soon as the token is set.
            validate_pin(self.approval_pin, "PA_APPROVAL_PIN")
        if self.web_enabled:
            if not self.web_origin:
                raise ConfigError("PA_WEB=on needs PA_WEB_ORIGIN (the https:// address the app is opened at)")
            if self.web_port == self.port:
                raise ConfigError("PA_WEB_PORT must differ from PA_PORT: the web listener has its own port")


def validate_pin(pin: str | None, name: str = "PA_CALL_PIN") -> None:
    if not pin or not pin.isascii() or not pin.isdigit() or len(pin) < 6:
        raise ConfigError(f"{name} must be at least 6 digits")
