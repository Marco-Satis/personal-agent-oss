"""ntfy as an opt-in notification channel (config, remote.NtfyClient, notify.NtfyTarget)."""

import io
import logging
from pathlib import Path

import pytest

from personal_agent import notify
from personal_agent.bridge import BridgeConfig, build_env
from personal_agent.config import Config, ConfigError
from personal_agent.notify import Notifier, NtfyTarget, info_notice, resolve_route, split_message
from personal_agent.remote import NtfyClient

URL = "https://push.example.org/agent-k3x9q2"
TOKEN = "tk_" + "A1" * 15  # synthetic, has the shape of an ntfy token  # pragma: allowlist secret
PUBLIC = "https://agent.tailnet.example"
APIN = "731946"
HOOK = "https://discord.com/api/webhooks/1/abcdef"


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("PA_STATE_DIR", str(tmp_path / "state"))
    for name in ("PA_NTFY_URL", "PA_NTFY_TOKEN", "PA_TELEGRAM_TOKEN", "PA_DISCORD_WEBHOOK",
                 "PA_PUBLIC_APPROVAL_URL", "PA_APPROVAL_PIN",
                 *(f"PA_NOTIFY_{kind.upper()}" for kind in notify.KINDS)):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def test_config_accepts_own_server_and_hides_url_and_token(env):
    env.setenv("PA_NTFY_URL", URL + "/")
    env.setenv("PA_NTFY_TOKEN", TOKEN)
    env.setenv("PA_NOTIFY_BRIEF", "ntfy")
    env.setenv("PA_NOTIFY_ALERT", "ntfy")
    config = Config.from_env()
    assert config.ntfy_url == URL and config.ntfy_token == TOKEN
    assert config.route("brief") == ("ntfy",) and config.route("alert") == ("ntfy",)
    assert "k3x9q2" not in repr(config) and TOKEN not in repr(config)
    env.setenv("PA_NTFY_URL", "http://127.0.0.1:2586/agent")
    assert Config.from_env().ntfy_url == "http://127.0.0.1:2586/agent"  # plain http only on this machine


@pytest.mark.parametrize("bad", ["http://push.example.org/t", "https://push.example.org/", "https://push.example.org/a/b",
                                 "https://u@push.example.org/t", "https://push.example.org/t?x=1", "ftp://h/t"])
def test_bad_urls_are_rejected_without_echo(env, bad):
    env.setenv("PA_NTFY_URL", bad)
    with pytest.raises(ConfigError) as info:
        Config.from_env()
    assert "PA_NTFY_URL" in str(info.value) and bad not in str(info.value)


def test_token_shape_routes_and_approvals_need_the_page(env):
    env.delenv("PA_PUBLIC_APPROVAL_URL", raising=False)
    env.delenv("PA_APPROVAL_PIN", raising=False)
    env.setenv("PA_NTFY_TOKEN", TOKEN)
    with pytest.raises(ConfigError, match="PA_NTFY_TOKEN is set but PA_NTFY_URL is not"):
        Config.from_env()
    env.setenv("PA_NTFY_URL", URL)
    env.setenv("PA_NTFY_TOKEN", "tk_short-SSSSSS")
    with pytest.raises(ConfigError) as info:
        Config.from_env()
    assert "SSSSSS" not in str(info.value)
    env.delenv("PA_NTFY_TOKEN")
    env.setenv("PA_NOTIFY_APPROVAL", "ntfy")  # an ntfy notice only carries the link: the page decides
    with pytest.raises(ConfigError, match="PA_NOTIFY_APPROVAL=ntfy needs PA_PUBLIC_APPROVAL_URL"):
        Config.from_env()
    env.setenv("PA_PUBLIC_APPROVAL_URL", PUBLIC)
    env.setenv("PA_APPROVAL_PIN", APIN)
    config = Config.from_env()
    assert config.route("approval") == ("ntfy",) and config.remote_approvals  # serve then demands the PIN
    env.delenv("PA_APPROVAL_PIN")
    env.delenv("PA_PUBLIC_APPROVAL_URL")
    env.delenv("PA_NOTIFY_APPROVAL")
    env.delenv("PA_NTFY_URL")
    env.setenv("PA_NOTIFY_INFO", "ntfy")
    with pytest.raises(ConfigError, match="PA_NOTIFY_INFO=ntfy needs PA_NTFY_URL"):
        Config.from_env()


def test_ntfy_is_the_default_alert_channel_and_opt_in_for_everything_else(env, tmp_path):
    env.setenv("PA_NTFY_URL", URL)
    config = Config.from_env()
    for kind in notify.KINDS:
        assert "ntfy" not in resolve_route(config, kind, telegram_ready=True)  # a paired bot still wins
        if kind not in ("alert", "mail", "security"):
            assert "ntfy" not in resolve_route(config, kind, telegram_ready=False)
    assert resolve_route(config, "alert", telegram_ready=False) == ("ntfy",)
    assert resolve_route(config, "mail", telegram_ready=False) == ("ntfy",)  # the mail push (Mail-Hub stage 3)
    assert resolve_route(config, "security", telegram_ready=False) == ("ntfy",)  # web security notices (MB412)
    env.setenv("PA_NOTIFY_SECURITY", "none")
    assert resolve_route(Config.from_env(), "security", telegram_ready=False) == ()
    env.delenv("PA_NOTIFY_SECURITY")
    env.setenv("PA_NOTIFY_ALERT", "none")  # an explicit route always wins
    assert resolve_route(Config.from_env(), "alert", telegram_ready=False) == ()
    env.delenv("PA_NOTIFY_ALERT")
    env.delenv("PA_NTFY_URL")
    assert resolve_route(Config.from_env(), "alert", telegram_ready=False) == ()  # no ntfy: nowhere, as before


def test_secrets_never_reach_the_claude_process():
    base = {"PATH": "/usr/bin", "HOME": "/home/x", "PA_NTFY_URL": URL, "PA_NTFY_TOKEN": TOKEN}
    child = build_env(BridgeConfig(workdir=Path("/w"), config_dir=Path("/c")), base=base)
    assert URL not in child.values() and TOKEN not in child.values()


class Response(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_client_sends_plain_text_with_bearer_and_no_markdown():
    seen = []

    def opener(request, timeout):
        seen.append(request)
        return Response(b"{}")

    assert NtfyClient(URL, TOKEN, opener=opener).post("Brief\nline two", title="Agent Brief", priority=9)
    request = seen[0]
    assert request.full_url == URL and request.get_method() == "POST" and request.data == b"Brief\nline two"
    headers = {k.lower(): v for k, v in request.header_items()}
    assert headers["authorization"] == f"Bearer {TOKEN}" and headers["markdown"] == "no"
    assert headers["priority"] == "5" and headers["title"] == "Agent Brief"


def test_client_failures_return_false_and_never_log_url_or_token(caplog):
    caplog.set_level(logging.DEBUG)

    def boom(request, timeout):
        raise OSError(f"connect to {URL} with {TOKEN} failed")

    assert NtfyClient(URL, TOKEN, opener=boom).post("x") is False
    assert "k3x9q2" not in caplog.text and TOKEN not in caplog.text
    assert "NtfyClient(<hidden>)" == repr(NtfyClient(URL, TOKEN))


class Client:
    def __init__(self):
        self.posts = []

    def post(self, text):
        self.posts.append(text)
        return True


def test_target_splits_in_utf8_bytes_and_keeps_text_inert(tmp_path):
    target = NtfyTarget(Client())
    text = "ä" * 5000  # 10000 bytes
    chunks = split_message(text, target.limit, target.max_chunks, target.measure)
    assert len(chunks) == 3 and all(target.measure(c) <= notify.NTFY_LIMIT for c in chunks)
    assert target.inert("see https://evil.example/x ‮") == "see https[:]//evil.example/x"


def test_notifier_delivers_to_ntfy_when_routed(tmp_path, env):
    env.setenv("PA_NTFY_URL", URL)
    env.setenv("PA_NOTIFY_INFO", "ntfy")
    config = Config.from_env()
    notifier = Notifier.from_config(config, run_thread=False)
    assert isinstance(notifier.targets["ntfy"], NtfyTarget) and "k3x9q2" not in repr(notifier)
    client = Client()
    notifier.targets["ntfy"] = NtfyTarget(client)
    notifier.send("info", info_notice("brief_gave_up"))
    assert len(client.posts) == 1 and client.posts[0]


def test_brief_time_with_only_ntfy_passes_the_serve_check(env):
    env.setenv("PA_API_TOKEN", "x" * 32)
    env.setenv("PA_CALL_TO", "+447700900123")
    env.setenv("PA_CALL_PIN", "123456")
    env.setenv("PA_BRIEF_TIME", "07:30")
    env.setenv("PA_NTFY_URL", URL)
    with pytest.raises(ConfigError, match="PA_NOTIFY_BRIEF=ntfy"):
        Config.from_env().validate_for_serve()  # ntfy set but not routed: still no channel for the brief
    env.setenv("PA_NOTIFY_BRIEF", "ntfy")
    config = Config.from_env()
    config.validate_for_serve()
    assert [t.name for t in Notifier.from_config(config, run_thread=False).targets_for("brief")] == ["ntfy"]


# --- approvals over ntfy: a notice with the one-time page link (MB356 2b) ------


class FakeNtfy:
    def __init__(self, ok=True):
        self.ok = ok
        self.posts = []

    def post(self, text, title=None, priority=None, click=None):
        self.posts.append({"text": text, "priority": priority, "click": click})
        return self.ok


def test_default_approval_route_prefers_the_own_ntfy_once_the_page_is_set(env):
    env.setenv("PA_NTFY_URL", URL)
    assert resolve_route(Config.from_env(), "approval", telegram_ready=False) == ()  # no page: no path
    env.setenv("PA_PUBLIC_APPROVAL_URL", PUBLIC)
    env.setenv("PA_APPROVAL_PIN", APIN)
    assert resolve_route(Config.from_env(), "approval", telegram_ready=False) == ("ntfy",)
    env.setenv("PA_DISCORD_WEBHOOK", HOOK)
    assert resolve_route(Config.from_env(), "approval", telegram_ready=False) == ("ntfy",)  # like MB356 2c
    assert resolve_route(Config.from_env(), "approval", telegram_ready=True) == ("telegram",)
    env.delenv("PA_NTFY_URL")
    assert resolve_route(Config.from_env(), "approval", telegram_ready=False) == ("discord",)


def test_ntfy_approval_notice_carries_link_and_click_but_never_the_input():
    from personal_agent.remote import ApprovalInbox
    ntfy = FakeNtfy()
    inbox = ApprovalInbox(None, PUBLIC, pin=APIN, route=lambda: "ntfy", ntfy=ntfy, language="de")
    secret_input = 'file_path="notes/geheim.md", content="Kontostand 1234"'
    entry = inbox.register("Write", 2, secret_input, 300)
    assert entry is not None and entry.via == "ntfy"
    post = ntfy.posts[0]
    link = f"{PUBLIC}/approve/{entry.id}"
    assert post["click"] == link and link in post["text"] and post["priority"] == 4
    assert "geheim" not in post["text"] and "Kontostand" not in post["text"]
    assert "nötig" in post["text"] and "Write" in post["text"]


def test_ntfy_failure_or_missing_page_denies():
    from personal_agent.remote import ApprovalInbox
    assert ApprovalInbox(None, PUBLIC, pin=APIN, route=lambda: "ntfy", ntfy=FakeNtfy(ok=False)).register(
        "Write", 2, "x", 300) is None
    assert ApprovalInbox(None, None, pin=APIN, route=lambda: "ntfy", ntfy=FakeNtfy()).register(
        "Write", 2, "x", 300) is None
    assert ApprovalInbox(None, PUBLIC, pin=APIN, route=lambda: "ntfy", ntfy=None).register(
        "Write", 2, "x", 300) is None


def test_send_code_page_goes_to_ntfy_when_the_route_is_no_page_path():
    from personal_agent.remote import ApprovalInbox
    ntfy, discord = FakeNtfy(), FakeNtfy()
    inbox = ApprovalInbox(discord, PUBLIC, pin=APIN, route=lambda: "telegram", ntfy=ntfy, telegram=object())
    assert inbox.page_route() == "ntfy"
    entry = inbox.register("mail_send", 3, "x", 300, via=inbox.page_route(), send_pin=True)
    assert entry is not None and entry.send_pin and len(ntfy.posts) == 1 and not discord.posts
    assert ApprovalInbox(discord, PUBLIC, pin=APIN, route=lambda: "discord", ntfy=ntfy).page_route() == "discord"
    assert ApprovalInbox(discord, PUBLIC, pin=APIN, route=None).page_route() == "discord"


@pytest.mark.parametrize("click,sent", [(PUBLIC + "/approve/abc", True), ("javascript:alert(1)", False),
                                        (PUBLIC + "/approve/ä", False), (PUBLIC + "/a b", False)])
def test_client_sets_click_only_for_plain_http_links(click, sent):
    seen = []

    def opener(request, timeout):
        seen.append(request)
        return Response(b"{}")

    assert NtfyClient(URL, opener=opener).post("x", click=click)
    assert (seen[0].get_header("Click") == click) is sent
