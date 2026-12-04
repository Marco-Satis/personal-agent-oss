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
from personal_agent.mail_mcp import DATA_NOTE, TOOL_NAMES, MailTools, handle, scrub_environ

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
    def __init__(self, records, text="Hallo,\nIhr Code: 482913\nGruß", draft=None):
        self.answer, self.text = scan(records), text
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
                                           "text": self.text, "signals": ["reply_to_differs"],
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


def test_search_finds_sender_or_subject_and_masks_codes(config):
    tools = tools_for(config, Worker([rec(1, "Ihr Sicherheitscode 123456"), rec(2, "Termin", sender="x@y.example")]))
    text, failed = call(tools, "mail_search", {"query": "shop.example"})
    assert not failed and "1 found" in text and "123456" not in text
    assert call(tools, "mail_search", {"query": "x"})[1]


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


def test_draft_answers_the_sender_only_and_never_sends(config):
    worker = Worker([rec(1, "Anfrage Angebot")])
    tools = tools_for(config, worker)
    call(tools, "mail_list", {})
    ref = tools.service.cache.load().messages()[0].ref
    text, failed = call(tools, "mail_draft", {"id": ref, "body": "Hallo,\nanbei das Angebot.\nGruß Marco"})
    assert not failed and "Nothing was sent" in text
    [(_, payload)] = [c for c in worker.calls if c[0] == "draft"]
    assert payload["to"] == "bill@shop.example" and payload["subject"] == "Re: Anfrage Angebot"
    assert payload["body"].startswith("Hallo,")
    assert call(tools, "mail_draft", {"id": ref, "body": "   "})[1]
    assert call(tools, "mail_draft", {"id": ref, "body": "x" * 20_001})[1]
    worker.draft = {"ok": False, "errors": [{"code": "append_disabled"}]}
    text, failed = call(tools, "mail_draft", {"id": ref, "body": "Hallo"})
    assert failed and "allow_draft_append" in text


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
    worker = Worker([rec(1, "Hallo")])
    tools = tools_for(config, worker)
    call(tools, "mail_list", {})
    ref = tools.service.cache.load().messages()[0].ref
    tools.service._note_login("work", "auth")
    before = len(worker.calls)
    assert "paused" in call(tools, "mail_read", {"id": ref})[0]
    assert "paused" in call(tools, "mail_draft", {"id": ref, "body": "Hallo"})[0]
    assert [c[0] for c in worker.calls[before:]] == []


def test_environment_is_scrubbed():
    env = {"PA_MAIL_CONFIG": "/x", "HOME": "/h", "ANTHROPIC_API_KEY": "k", "GITHUB_TOKEN": "t", "PATH": "/bin"}
    scrub_environ(env)
    assert env == {"PA_MAIL_CONFIG": "/x", "HOME": "/h", "PATH": "/bin"}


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
