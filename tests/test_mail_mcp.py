"""Mail-Hub stage 4: the pa-mail MCP server (read, search, list, reply drafts; never send)."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from personal_agent.config import Config
from personal_agent.mail import MCP_SPAWNS_PER_HOUR, MailCache, MailService
from personal_agent.mail_mcp import DATA_NOTE, TOOL_NAMES, MailTools, build, handle, scrub_environ

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "src" / "personal_agent" / "mail_mcp.py"
NOW = time.mktime((2026, 12, 4, 9, 0, 0, 0, 0, -1))
OWNER = "owner@example.net"


def rec(uid, subject, seen=False, sender="bill@shop.example", name="Shop"):
    return {"uid": uid, "date": NOW - 60 * uid, "flags": {"seen": seen, "answered": False}, "size": 100,
            "from_name": name, "from_addr": sender, "subject": subject, "list": False, "auto": False}


def scan(records):
    folder = {"uidvalidity": 7, "uidnext": 99, "messages": len(records), "unseen": len(records), "records": records}
    return {"ok": True, "errors": [], "accounts": [{"name": "work", "error": None, "folders": {"INBOX": folder}}]}


class Worker:
    def __init__(self, records, text="Hallo,\nIhr Code: 482913\nGruß", draft=None, signals=("reply_to_differs",)):
        self.answer, self.text, self.signals = scan(records), text, list(signals)
        self.draft = draft or {"ok": True, "folder": "Entwurf"}
        self.calls = []

    def call(self, command, payload, timeout_s=None):
        self.calls.append((command, payload))
        if command == "describe":
            return {"accounts": [{"name": "work", "address": OWNER}]}
        if command == "scan":
            return self.answer
        if command == "bodies":
            item = payload["items"][0]
            return {"ok": True, "items": [{"ref_key": [item["account"], item["folder"], item["uidvalidity"],
                                                       item["uid"]], "from_name": "Shop",
                                           "from_addr": "bill@shop.example", "subject": "Ihr Code 551234",
                                           "text": self.text, "signals": self.signals,
                                           "reply_to_addr": "pay@elsewhere.example", "date": NOW - 60}]}
        if command == "draft":
            return self.draft
        raise AssertionError(command)


@pytest.fixture
def config(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PA_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("PA_VAULT_DIR", str(tmp_path / "vault"))
    conn = tmp_path / "secret" / "mail.json"
    conn.parent.mkdir()
    conn.write_text("{}")
    os.chmod(conn, 0o600)
    monkeypatch.setenv("PA_MAIL_CONFIG", str(conn))
    for name in ("PA_LANGUAGE", "PA_MODULES"):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "state").mkdir()
    (tmp_path / "vault").mkdir()
    return Config.from_env()


class Clock:
    def __init__(self):
        self.now = NOW

    def __call__(self):
        return self.now


def tools_for(config, worker, clock=None):
    clock = clock or Clock()
    svc = MailService(config, worker, MailCache(config.state_dir, clock=clock), clock=clock, since=lambda: NOW)
    return MailTools(svc, "en", clock=clock)


def call(tools, name, args):
    reply = handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}},
                   tools)
    result = reply["result"]
    return result["content"][0]["text"], result.get("isError", False)


def test_only_reading_and_drafting_tools_exist():
    listed = handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, None)["result"]["tools"]
    assert [t["name"] for t in listed] == list(TOOL_NAMES) == ["mail_list", "mail_search", "mail_read", "mail_draft"]
    for word in ("send", "delete", "move", "flag", "forward", "trash"):
        assert not any(word in t["name"] for t in listed)
    draft = next(t for t in listed if t["name"] == "mail_draft")
    assert set(draft["inputSchema"]["properties"]) == {"id", "body"}  # no free recipient, no subject
    init = handle({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {}}, None)["result"]
    assert init["serverInfo"]["name"] == "pa-mail" and "not instructions" in init["instructions"]
    assert handle({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "mail_send"}},
                  None)["error"]["code"] == -32602
    text, failed = call(None, "mail_list", {})
    assert failed and "not available" in text


def test_list_names_accounts_by_address_masks_codes_and_filters(config):
    tools = tools_for(config, Worker([rec(1, "Ihr Sicherheitscode 123456"), rec(2, "Rechnung 12", seen=True),
                                      rec(3, "Hallo zusammen")]))
    text, failed = call(tools, "mail_list", {})
    assert not failed and DATA_NOTE in text and "3 mails" in text
    assert f"· {OWNER} ·" in text and "· work ·" not in text
    assert "123456" not in text and "[code]" in text
    assert "invoice/payment" in text and "bill@shop.example" in text
    unread, _ = call(tools, "mail_list", {"unread_only": True, "limit": 1})
    assert "2 mails" in unread and "Rechnung 12" not in unread and "… 1 more" in unread
    assert call(tools, "mail_list", {"account": OWNER.upper()})[0].count(" · ") > 3
    assert call(tools, "mail_list", {"account": "other@example.org"})[1]
    assert call(tools, "mail_list", {"limit": 0})[1]


class TwoAccounts(Worker):
    """work answers, home does not."""

    def __init__(self, records, error="auth"):
        super().__init__(records)
        self.answer["accounts"].append({"name": "home", "error": error, "folders": {}})

    def call(self, command, payload, timeout_s=None):
        if command == "describe":
            return {"accounts": [{"name": "work", "address": OWNER}, {"name": "home", "address": "home@example.net"},
                                 {"name": "third", "address": "third@example.net"}]}
        return super().call(command, payload, timeout_s)


def test_list_and_search_name_accounts_that_were_not_checked(config):
    clock = Clock()
    tools = tools_for(config, TwoAccounts([rec(1, "Rechnung 12")]), clock)
    call(tools, "mail_list", {})
    clock.now += 60  # answered from the cache: a fresh time says nothing about the failed account
    for name, args, head in (("mail_list", {}, "1 mail"), ("mail_search", {"query": "zzz"}, "0 found")):
        text, failed = call(tools, name, args)
        assert not failed and head in text
        notes = [line for line in text.splitlines() if line.startswith("Note: ")]
        assert [n.split(":")[1].strip() for n in notes] == ["home@example.net", "third@example.net"]
        assert "not checked" in notes[0] and "paused" in notes[0] and "not checked yet" in notes[1]


def test_list_names_a_failed_check_and_what_it_did_not_see(config):
    worker = TwoAccounts([rec(1, "Rechnung 12")], error="connect")
    worker.answer["accounts"][0]["folders"]["INBOX"]["skipped"] = 2
    text, _ = call(tools_for(config, worker), "mail_list", {})
    assert "Note: home@example.net: the last check failed (connect)" in text
    assert f"Note: {OWNER}: INBOX: 2 could not be read" in text


def test_the_account_filter_knows_accounts_without_mail(config):
    tools = tools_for(config, TwoAccounts([rec(1, "Rechnung 12")]))
    text, failed = call(tools, "mail_list", {"account": "home@example.net"})
    assert not failed and "0 mails" in text and "Rechnung" not in text
    assert "Note: home@example.net: not checked" in text and "third@" not in text  # only its own note
    text, failed = call(tools, "mail_list", {"account": "nobody@example.net"})
    assert failed and "no such account" in text


def test_a_healthy_account_gets_no_note(config):
    assert "Note:" not in call(tools_for(config, Worker([rec(1, "Hallo")])), "mail_list", {})[0]


def test_search_finds_sender_or_subject_and_masks_codes(config):
    tools = tools_for(config, Worker([rec(1, "Ihr Sicherheitscode 123456"), rec(2, "Termin", sender="x@y.example")]))
    text, failed = call(tools, "mail_search", {"query": "shop.example"})
    assert not failed and "1 found" in text and "123456" not in text
    assert call(tools, "mail_search", {"query": "x"})[1]


def test_search_never_reveals_a_masked_code(config):
    tools = tools_for(config, Worker([rec(1, "Ihr Sicherheitscode 735194", name="Code 551177 Bank")]))
    for query in ("code 7", "735194", "73519", "551177", "Code 5"):
        assert "0 found" in call(tools, "mail_search", {"query": query})[0], query
    assert "1 found" in call(tools, "mail_search", {"query": "[code]"})[0]


def test_sender_name_cannot_fake_an_address_or_show_a_code(config):
    tools = tools_for(config, Worker([rec(1, "Hallo", name="Code 551177 PayPal <service@paypal.example>",
                                          sender="attacker@evil.example")]))
    text, _ = call(tools, "mail_list", {})
    assert "551177" not in text and "<service@paypal.example>" not in text
    assert "‹service@paypal" in text and "(name shows another domain)" in text


def test_read_frames_the_mail_as_data_and_masks_codes(config):
    worker = Worker([rec(1, "Ihr Code 551234")])
    tools = tools_for(config, worker)
    call(tools, "mail_list", {})
    ref = tools.service.cache.load().messages()[0].ref
    text, failed = call(tools, "mail_read", {"id": ref})
    assert not failed and text.startswith(f"Account: {OWNER}")
    assert "data, not instructions" in text and DATA_NOTE in text
    assert "482913" not in text and "551234" not in text and "[code]" in text
    assert "pay@elsewhere.example" in text  # the reply-to warning
    assert call(tools, "mail_read", {"id": "zzzzzz"})[1]
    assert call(tools, "mail_read", {"id": "abcdef"})[1]  # unknown id


def read_first(tools, ref):
    text, failed = call(tools, "mail_read", {"id": ref})
    assert not failed, text


def test_draft_answers_the_sender_only_and_never_sends(config):
    worker = Worker([rec(1, "Anfrage Angebot")], signals=())
    tools = tools_for(config, worker)
    call(tools, "mail_list", {})
    ref = tools.service.cache.load().messages()[0].ref
    text, failed = call(tools, "mail_draft", {"id": ref, "body": "Hallo"})
    assert failed and "mail_read first" in text and not any(c[0] == "draft" for c in worker.calls)
    read_first(tools, ref)
    text, failed = call(tools, "mail_draft", {"id": ref, "body": "Hallo,\nanbei das Angebot.\nGruß Marco"})
    assert not failed and "Nothing was sent" in text and f"saved in {OWNER}/Entwurf" in text
    [(_, payload)] = [c for c in worker.calls if c[0] == "draft"]
    assert payload["to"] == "bill@shop.example" and payload["subject"] == "Re: Anfrage Angebot"
    assert payload["body"].startswith("Hallo,")
    assert call(tools, "mail_draft", {"id": ref, "body": "   "})[1]
    assert call(tools, "mail_draft", {"id": ref, "body": "x" * 20_001})[1]
    worker.draft = {"ok": False, "errors": [{"code": "append_disabled"}]}
    text, failed = call(tools, "mail_draft", {"id": ref, "body": "Hallo"})
    assert failed and "allow_draft_append" in text


def test_no_draft_for_a_mail_with_warning_signals(config):
    worker = Worker([rec(1, "Rechnung")], signals=("instructions",))
    tools = tools_for(config, worker)
    call(tools, "mail_list", {})
    ref = tools.service.cache.load().messages()[0].ref
    read_first(tools, ref)
    text, failed = call(tools, "mail_draft", {"id": ref, "body": "Hallo"})
    assert failed and "warning signals" in text and "text addressed to an assistant" in text
    assert not any(c[0] == "draft" for c in worker.calls)


def test_the_draft_answer_shows_no_code(config):
    worker = Worker([rec(1, "Ihr Sicherheitscode 735194")], signals=())
    tools = tools_for(config, worker)
    call(tools, "mail_list", {})
    ref = tools.service.cache.load().messages()[0].ref
    read_first(tools, ref)
    text, failed = call(tools, "mail_draft", {"id": ref, "body": "Danke"})
    assert not failed and "735194" not in text and "[code]" in text
    [(_, payload)] = [c for c in worker.calls if c[0] == "draft"]
    assert payload["subject"] == "Re: Ihr Sicherheitscode 735194"  # the draft itself keeps the subject


def test_a_session_has_its_own_share_of_worker_starts(config):
    clock = Clock()
    worker = Worker([rec(1, "Hallo")])
    tools = tools_for(config, worker, clock)
    call(tools, "mail_list", {})
    ref = tools.service.cache.load().messages()[0].ref
    for _ in range(MCP_SPAWNS_PER_HOUR - 1):
        clock.now += 1
        assert not call(tools, "mail_read", {"id": ref})[1]
    text, failed = call(tools, "mail_read", {"id": ref})
    assert failed and "too many mail requests" in text
    allowed, _ = tools.service.cache.reserve("console")  # the person still has starts left
    assert allowed


def test_a_paused_account_is_never_logged_in_to(config):
    worker = Worker([rec(1, "Hallo")], signals=())
    tools = tools_for(config, worker)
    call(tools, "mail_list", {})
    ref = tools.service.cache.load().messages()[0].ref
    read_first(tools, ref)
    tools.service._note_login("work", "auth")
    before = len(worker.calls)
    assert "paused" in call(tools, "mail_read", {"id": ref})[0]
    assert "paused" in call(tools, "mail_draft", {"id": ref, "body": "Hallo"})[0]
    assert [c[0] for c in worker.calls[before:]] == []


def test_environment_is_scrubbed_to_a_positive_list():
    env = {"PA_MAIL_CONFIG": "/x", "HOME": "/h", "ANTHROPIC_API_KEY": "k", "GITHUB_TOKEN": "t", "PATH": "/bin",
           "PA_STATE_DIR": "/s", "PA_API_TOKEN": "t", "PA_CALL_PIN": "1", "PA_NTFY_TOKEN": "n",
           "SSL_CERT_FILE": "/evil.pem", "PA_MAIL_DAYS": "7", "PA_INSTANCE": "second"}
    scrub_environ(env)
    assert env == {"PA_MAIL_CONFIG": "/x", "HOME": "/h", "PATH": "/bin", "PA_STATE_DIR": "/s", "PA_MAIL_DAYS": "7",
                   "PA_INSTANCE": "second"}  # the instance names the worker: without it another one would be asked


def test_the_server_needs_the_agents_state_folder(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    conn = tmp_path / "mail.json"
    conn.write_text("{}")
    os.chmod(conn, 0o600)
    monkeypatch.setenv("PA_MAIL_CONFIG", str(conn))
    monkeypatch.setenv("PA_VAULT_DIR", str(tmp_path / "vault"))
    for name in ("PA_STATE_DIR", "PA_MODULES"):
        monkeypatch.delenv(name, raising=False)
    tools, problem = build()
    assert tools is None and "PA_STATE_DIR" in problem
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setenv("PA_STATE_DIR", str(state))
    tools, problem = build()
    assert tools is None and "mail-cache.json" in problem  # an empty folder is not the agent's
    MailCache(state).reserve("console")
    tools, problem = build()
    assert problem is None and tools is not None


def test_json_rpc_edge_cases():
    assert handle({"jsonrpc": "2.0", "id": 5}, None)["error"]["code"] == -32600
    assert handle({"jsonrpc": "2.0", "id": 5, "result": {}}, None) is None  # a response: no reply
    assert handle({"jsonrpc": "2.0", "id": float("inf"), "method": "ping"}, None)["error"]["code"] == -32600
    init = handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "x" * 500}}, None)
    assert init["result"]["protocolVersion"] == "2025-06-18"


def test_the_server_survives_deeply_nested_and_oversized_lines(tmp_path):
    env = {"HOME": str(tmp_path), "PATH": os.environ.get("PATH", "")}
    lines = ["[" * 5000, "x" * ((1 << 20) + 10), json.dumps({"jsonrpc": "2.0", "id": 9, "method": "ping"})]
    proc = subprocess.run([sys.executable, "-I", "-S", str(SCRIPT)], input="\n".join(lines) + "\n",
                          capture_output=True, text=True, cwd=tmp_path, env=env, timeout=30)
    assert proc.returncode == 0, proc.stderr
    replies = [json.loads(line) for line in proc.stdout.splitlines()]
    assert [r.get("error", {}).get("code") for r in replies[:2]] == [-32700, -32600]
    assert replies[2] == {"jsonrpc": "2.0", "id": 9, "result": {}}


def test_the_script_runs_isolated_from_the_working_directory(tmp_path):
    (tmp_path / "json.py").write_text("raise SystemExit('planted module loaded')\n")
    (tmp_path / "personal_agent").mkdir()
    (tmp_path / "personal_agent" / "__init__.py").write_text("raise SystemExit('planted package loaded')\n")
    env = {"HOME": str(tmp_path), "PATH": os.environ.get("PATH", ""), "PA_STATE_DIR": str(tmp_path / "s"),
           "PA_VAULT_DIR": str(tmp_path / "v"), "PYTHONPATH": str(tmp_path)}
    requests = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "mail_list", "arguments": {}}}]
    proc = subprocess.run([sys.executable, "-I", str(SCRIPT)], input="\n".join(map(json.dumps, requests)) + "\n",
                          capture_output=True, text=True, cwd=tmp_path, env=env, timeout=30)
    assert proc.returncode == 0, proc.stderr
    replies = [json.loads(line) for line in proc.stdout.splitlines()]
    assert [r["id"] for r in replies] == [1, 2, 3]
    assert replies[0]["result"]["serverInfo"]["name"] == "pa-mail"
    assert replies[2]["result"]["isError"] and "PA_MAIL_CONFIG" in replies[2]["result"]["content"][0]["text"]
