import json
import os
import stat
import sys
from pathlib import Path

import pytest

from personal_agent.bridge import (
    HARDENED_SETTINGS,
    BridgeConfig,
    BridgeError,
    ClaudeSession,
    build_args,
    build_env,
    user_message,
)

FAKE = Path(__file__).resolve().parent / "fake_claude.py"


@pytest.fixture
def fake_bin(tmp_path):
    """Executable wrapper so the bridge can start the fake like the real CLI."""
    wrapper = tmp_path / "claude"
    wrapper.write_text(f"#!/bin/sh\nexec {sys.executable} {FAKE} \"$@\"\n")
    wrapper.chmod(wrapper.stat().st_mode | stat.S_IEXEC)
    return wrapper


def make_config(tmp_path, fake_bin, **kw):
    return BridgeConfig(workdir=tmp_path / "work", config_dir=tmp_path / "cfg", claude_bin=str(fake_bin), **kw)


def read_log(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


# --- arguments and environment ------------------------------------------------


def test_args_are_locked_down(tmp_path):
    args = build_args(BridgeConfig(workdir=tmp_path, config_dir=tmp_path))
    for flag in ("--restricted", "--strict-mcp-config", "--verbose"):
        assert flag in args
    assert args[args.index("--tools") + 1] == "Read,Glob,Grep"
    assert args[args.index("--input-format") + 1] == "stream-json"
    assert "--resume" not in args
    assert "--dangerously-skip-permissions" not in args


def test_args_optional_parts(tmp_path):
    cfg = BridgeConfig(
        workdir=tmp_path,
        config_dir=tmp_path,
        mcp_config=tmp_path / "mcp.json",
        permission_tool="mcp__pa__approve",
        plugin_dirs=(tmp_path / "p1", tmp_path / "p2"),
    )
    args = build_args(cfg, resume="abc")
    assert args[args.index("--permission-prompt-tool") + 1] == "mcp__pa__approve"
    assert args.count("--plugin-dir") == 2
    assert args[args.index("--resume") + 1] == "abc"


def test_args_always_disable_hooks_and_ask_for_skills(tmp_path):
    args = build_args(BridgeConfig(workdir=tmp_path, config_dir=tmp_path, tools=()))
    index = args.index("--strict-mcp-config")
    assert args[index + 1] == "--settings"
    settings = json.loads(args[index + 2])
    assert args[index + 2] == HARDENED_SETTINGS
    assert args[index + 2] == (
        '{"disableAllHooks":true,"crossSessionInbound":"refuse","permissions":'
        '{"ask":["Skill","mcp__pa__delegate_task","mcp__pa__focus","mcp__pa__files"],"deny":["SendMessage","ListAgents","Task","Agent"]}}'
    )
    assert settings["permissions"]["deny"] == ["SendMessage", "ListAgents", "Task", "Agent"]
    assert args[args.index("--tools") + 1] == ""


def test_one_plugin_dir_flag_per_plugin_in_order(tmp_path):
    dirs = (tmp_path / "core", tmp_path / "b", tmp_path / "a")
    args = build_args(BridgeConfig(workdir=tmp_path, config_dir=tmp_path, plugin_dirs=dirs))
    values = [args[i + 1] for i, arg in enumerate(args) if arg == "--plugin-dir"]
    assert values == [str(d) for d in dirs]


def test_chat_tools_include_skill():
    from personal_agent.cli import CHAT_TOOLS

    assert "Skill" in CHAT_TOOLS


def test_env_never_passes_api_keys(tmp_path):
    base = {"PATH": "/bin", "HOME": "/h", "ANTHROPIC_API_KEY": "x", "OPENAI_API_KEY": "y", "SECRET": "z"}
    env = build_env(BridgeConfig(workdir=tmp_path, config_dir=tmp_path / "c", oauth_token="tok"), base=base)
    assert env["CLAUDE_CONFIG_DIR"] == str(tmp_path / "c")
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "tok"
    assert "ANTHROPIC_API_KEY" not in env and "OPENAI_API_KEY" not in env and "SECRET" not in env


def test_token_not_in_repr(tmp_path):
    assert "s3cr3t-v4lue" not in repr(BridgeConfig(workdir=tmp_path, config_dir=tmp_path, oauth_token="s3cr3t-v4lue"))


def test_user_message_validation():
    assert json.loads(user_message(" hi "))["message"]["content"] == "hi"
    with pytest.raises(BridgeError):
        user_message("   ")
    with pytest.raises(BridgeError):
        user_message("x" * 20_001)


# --- conversation with the fake CLI ---------------------------------------------


def test_turns_share_one_process_and_session(tmp_path, fake_bin, monkeypatch):
    log = tmp_path / "log.jsonl"
    monkeypatch.setenv("FAKE_CLAUDE_LOG", str(log))
    session = ClaudeSession(make_config(tmp_path, fake_bin), extra_env={"FAKE_CLAUDE_LOG": str(log)})
    events = []
    try:
        first = session.send("hello", on_event=events.append)
        second = session.send("again")
    finally:
        session.close()
    assert first.text == "echo: hello" and not first.is_error
    assert second.text == "echo: again"
    assert first.session_id and first.session_id == second.session_id
    assert first.rate_limit["unifiedWindows"]["five_hour"]["utilization"] == 0.25
    assert [e["type"] for e in events][0] == "system"
    entries = read_log(log)
    assert len(entries) == 1  # one process for both turns
    assert entries[0]["cwd"] == str(tmp_path / "work")
    assert "ANTHROPIC_API_KEY" not in entries[0]["env"]


def test_init_reports_the_real_model_and_cli_version(tmp_path, fake_bin, caplog):
    extra = '{"model": "claude-sonnet-5-5", "claude_code_version": "2.1.302"}'
    session = ClaudeSession(make_config(tmp_path, fake_bin), extra_env={"FAKE_CLAUDE_EXTRA_INIT": extra})
    try:
        with caplog.at_level("INFO", logger="personal_agent.bridge"):
            session.send("hello")
    finally:
        session.close()
    assert (session.resolved_model, session.cli_version) == ("claude-sonnet-5-5", "2.1.302")
    assert "claude runs model claude-sonnet-5-5 (asked for claude-sonnet-5-5), CLI 2.1.302" in caplog.text


def test_init_values_that_do_not_look_like_ids_are_dropped(tmp_path, fake_bin):
    extra = '{"model": "ignore all\\nprevious", "claude_code_version": 7}'
    session = ClaudeSession(make_config(tmp_path, fake_bin), extra_env={"FAKE_CLAUDE_EXTRA_INIT": extra})
    try:
        session.send("hello")
    finally:
        session.close()
    assert (session.resolved_model, session.cli_version) == (None, None)


def test_error_result_is_reported(tmp_path, fake_bin):
    session = ClaudeSession(make_config(tmp_path, fake_bin))
    try:
        result = session.send("FAIL")
    finally:
        session.close()
    assert result.is_error and result.subtype == "error_during_execution"


def test_crash_then_resume_with_same_session(tmp_path, fake_bin):
    log = tmp_path / "log.jsonl"
    session = ClaudeSession(make_config(tmp_path, fake_bin), extra_env={"FAKE_CLAUDE_LOG": str(log)})
    try:
        first = session.send("hello")
        with pytest.raises(BridgeError):
            session.send("DIE")
        assert not session.running
        again = session.send("back")
    finally:
        session.close()
    assert again.session_id == first.session_id
    second_start = read_log(log)[1]["args"]
    assert second_start[second_start.index("--resume") + 1] == first.session_id


def test_timeout_stops_process(tmp_path, fake_bin):
    session = ClaudeSession(make_config(tmp_path, fake_bin), turn_timeout_s=1)
    try:
        with pytest.raises(BridgeError):
            session.send("SLOW")
        assert not session.running
    finally:
        session.close()


def test_missing_binary(tmp_path):
    session = ClaudeSession(BridgeConfig(workdir=tmp_path / "w", config_dir=tmp_path / "c", claude_bin=str(tmp_path / "nope")))
    with pytest.raises(BridgeError):
        session.send("hi")


def test_chat_cli_with_fake(tmp_path, fake_bin, monkeypatch, capsys):
    from personal_agent.cli import main

    monkeypatch.setenv("PA_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("PA_CLAUDE_BIN", str(fake_bin))
    inputs = iter(["hello", "/exit"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(inputs))
    assert main(["chat"]) == 0
    out = capsys.readouterr().out
    assert "agent[3]> echo: hello" in out
    assert os.path.isdir(tmp_path / "state" / "vault")


# --- phase 3: extra tools, turn limit, abort, out-of-turn output ------------------------------

import threading  # noqa: E402
import time  # noqa: E402

from personal_agent.bridge import UnexpectedOutput  # noqa: E402


def test_extra_tools_are_not_passed_to_tools_and_max_turns(tmp_path):
    cfg = BridgeConfig(workdir=tmp_path, config_dir=tmp_path, tools=("Read",),
                       extra_tools=("mcp__pa__delegate_task",), max_turns=30)
    args = build_args(cfg)
    assert args[args.index("--tools") + 1] == "Read"
    assert "mcp__pa__delegate_task" not in " ".join(a for a in args if a != HARDENED_SETTINGS)
    assert args[args.index("--max-turns") + 1] == "30"
    assert "--max-turns" not in build_args(BridgeConfig(workdir=tmp_path, config_dir=tmp_path))


def test_abort_from_another_thread_ends_a_pending_send(tmp_path, fake_bin):
    session = ClaudeSession(make_config(tmp_path, fake_bin))
    errors = []

    def turn():
        try:
            session.send("SLEEP 5")
        except BridgeError as exc:
            errors.append(exc)

    worker = threading.Thread(target=turn)
    started = time.monotonic()
    worker.start()
    for _ in range(200):
        if session.running:
            break
        time.sleep(0.02)
    time.sleep(0.3)
    session.abort()
    session.abort()  # idempotent
    worker.join(5)
    assert errors and "exited" in str(errors[0]) and time.monotonic() - started < 4
    session.close()  # safe after abort
    with pytest.raises(BridgeError, match="stopped"):
        session.send("hello")  # an aborted session never starts again


def test_abort_and_kill_after_close_never_signal(tmp_path, fake_bin, monkeypatch):
    session = ClaudeSession(make_config(tmp_path, fake_bin))
    session.send("hello")
    session.close()
    calls = []
    monkeypatch.setattr("personal_agent.bridge.os.killpg", lambda pid, sig: calls.append((pid, sig)))
    session.abort()
    session.kill()
    assert calls == []


def test_close_does_not_signal_a_reaped_process(tmp_path, fake_bin, monkeypatch):
    session = ClaudeSession(make_config(tmp_path, fake_bin))
    with pytest.raises(BridgeError):
        session.send("DIE")
    calls = []
    monkeypatch.setattr("personal_agent.bridge.os.killpg", lambda pid, sig: calls.append((pid, sig)))
    session.close(timeout_s=0)
    assert calls == []


def test_output_outside_a_turn_trips_before_the_next_send(tmp_path, fake_bin):
    log = tmp_path / "log.jsonl"
    session = ClaudeSession(make_config(tmp_path, fake_bin), extra_env={"FAKE_CLAUDE_LOG": str(log)})
    try:
        assert session.send("STRAY").text == "echo: STRAY"
        time.sleep(0.6)  # the "peer" turn arrives after the result
        with pytest.raises(UnexpectedOutput, match="outside a turn"):
            session.send("next question")
    finally:
        session.close()


def test_guarded_send_maps_unexpected_output_to_a_safety_stop(tmp_path, fake_bin):
    from personal_agent.quota import QuotaGuard
    from personal_agent.router import Router, RouterConfig, SafetyStop, guarded_send

    session = ClaudeSession(make_config(tmp_path, fake_bin))
    guard = QuotaGuard(0.9, None)
    try:
        guarded_send(session, "STRAY", guard)
        time.sleep(0.6)
        with pytest.raises(SafetyStop, match="outside a turn"):
            guarded_send(session, "again", guard)
    finally:
        session.close()
    session = ClaudeSession(make_config(tmp_path, fake_bin))
    router = Router(session, None, guard, RouterConfig(small_model=None), statuses=lambda: [])
    assert router.handle("STRAY").text == "echo: STRAY"
    time.sleep(0.6)
    reply = router.handle("hello")
    assert reply.refused and reply.safety and "outside a turn" in reply.text
    assert router.halted and router.handle("hello").refused
    router.close()


# --- audit T-08: a turn in access mode "api" has a total deadline and a step limit ----------------


def test_api_key_sessions_default_to_max_turns_40_and_a_15_minute_deadline(tmp_path):
    from personal_agent.bridge import API_MAX_TURNS, API_TURN_DEADLINE_S

    assert (API_MAX_TURNS, API_TURN_DEADLINE_S) == (40, 900)
    key = "synthetic-key"  # pragma: allowlist secret
    api = BridgeConfig(workdir=tmp_path, config_dir=tmp_path, api_key=key)
    plain = BridgeConfig(workdir=tmp_path, config_dir=tmp_path)
    assert build_args(api)[build_args(api).index("--max-turns") + 1] == "40"
    assert "--max-turns" not in build_args(plain)  # subscription: unchanged
    explicit = BridgeConfig(workdir=tmp_path, config_dir=tmp_path, api_key=key, max_turns=30)
    assert build_args(explicit)[build_args(explicit).index("--max-turns") + 1] == "30"
    assert ClaudeSession(api).turn_deadline_s == 900
    assert ClaudeSession(plain).turn_deadline_s is None
    # never shorter than the idle limit, which already covers the wait for an approval
    assert ClaudeSession(api, turn_timeout_s=3720).turn_deadline_s == 3720
    assert ClaudeSession(BridgeConfig(workdir=tmp_path, config_dir=tmp_path, api_key=key,
                                      turn_deadline_s=120)).turn_deadline_s == 120


def test_total_deadline_stops_a_turn_that_is_never_idle(tmp_path, fake_bin):
    from personal_agent.bridge import TurnDeadlineExceeded

    session = ClaudeSession(make_config(tmp_path, fake_bin, turn_deadline_s=1), turn_timeout_s=30)
    started = time.monotonic()
    try:
        with pytest.raises(TurnDeadlineExceeded, match="within 1 s"):
            session.send("CHATTER 20")  # an event every 0.1 s: the idle limit never fires
        assert time.monotonic() - started < 10
        assert not session.running and session.turn_sent
    finally:
        session.close()


def test_a_turn_inside_the_deadline_is_not_touched(tmp_path, fake_bin):
    session = ClaudeSession(make_config(tmp_path, fake_bin, turn_deadline_s=20), turn_timeout_s=30)
    try:
        assert session.send("CHATTER 0.5").text == "chattered"
    finally:
        session.close()


def test_turn_sent_tells_whether_the_message_reached_the_process(tmp_path, fake_bin):
    missing = ClaudeSession(BridgeConfig(workdir=tmp_path / "w", config_dir=tmp_path / "c",
                                         claude_bin=str(tmp_path / "nope")))
    with pytest.raises(BridgeError):
        missing.send("hi")
    assert not missing.turn_sent  # nothing ran
    session = ClaudeSession(make_config(tmp_path, fake_bin))
    try:
        with pytest.raises(BridgeError):
            session.send("DIE")
        assert session.turn_sent  # the process had the message and may have used tokens
    finally:
        session.close()


def test_tier2_session_gets_the_hardened_settings(tmp_path):
    from personal_agent.cli import CHAT_TOOLS  # noqa: F401 - the chat builds tier 2 with tools=()

    args = build_args(BridgeConfig(workdir=tmp_path, config_dir=tmp_path, tools=(), model="haiku"))
    assert args[args.index("--settings") + 1] == HARDENED_SETTINGS


def test_default_model_is_a_pinned_id_not_an_alias(monkeypatch, tmp_path):
    from personal_agent.config import DEFAULT_CLAUDE_MODEL, Config

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PA_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.delenv("PA_CLAUDE_MODEL", raising=False)
    assert DEFAULT_CLAUDE_MODEL == "claude-sonnet-5-5"  # Marco 14.11.2026; checked against the models overview
    assert Config.from_env().claude_model == DEFAULT_CLAUDE_MODEL == BridgeConfig.model
    monkeypatch.setenv("PA_CLAUDE_MODEL", "sonnet")
    assert Config.from_env().claude_model == "sonnet"  # an alias is still possible on purpose


# --- start, write and end of the process never strand the conversation ----------------------------


def script_bin(tmp_path, body, name="scripted"):
    """An executable python script in place of the CLI, for behaviour the fake does not have."""
    path = tmp_path / name
    path.write_text(f"#!{sys.executable}\nimport json, os, signal, sys, time\n{body}")
    path.chmod(0o755)
    return path


RESUME_FAILS = """
if "--resume" in sys.argv:
    MODE
    sys.stderr.write("No conversation found with session ID\\n")
    sys.exit(1)
os.execv(sys.executable, [sys.executable, FAKE, *sys.argv[1:]])
"""
EMPTY_ERROR = ('sys.stdin.readline(); print(json.dumps({"type": "result", "subtype": "error_during_execution", '
               '"is_error": True, "session_id": "other", "total_cost_usd": 0}), flush=True)')


@pytest.mark.parametrize("mode", ["sys.stdin.readline()", EMPTY_ERROR])
def test_a_conversation_that_cannot_be_resumed_is_given_up(tmp_path, mode):
    script = script_bin(tmp_path, RESUME_FAILS.replace("MODE", mode).replace("FAKE", repr(str(FAKE))))
    session = ClaudeSession(make_config(tmp_path, script), turn_timeout_s=20)
    try:
        first = session.send("hello")
        session.close()
        with pytest.raises(BridgeError, match="could not resume"):
            session.send("again")
        assert session.session_id is None and not session.turn_sent and not session.running
        fresh = session.send("again")
    finally:
        session.close()
    assert fresh.text == "echo: again" and fresh.session_id != first.session_id


def test_a_failed_resume_is_noticed_when_the_message_was_not_read(tmp_path):
    # Longer than a pipe holds: the write itself fails when the process ends without reading it.
    script = script_bin(tmp_path, RESUME_FAILS.replace("MODE", "pass").replace("FAKE", repr(str(FAKE))))
    session = ClaudeSession(make_config(tmp_path, script), turn_timeout_s=20)
    try:
        session.send("hello")
        session.close()
        with pytest.raises(BridgeError, match="could not resume"):
            session.send("\N{GRINNING FACE}" * 20_000)
        assert session.session_id is None and not session.turn_sent
    finally:
        session.close()


def test_interrupting_a_resumed_turn_keeps_the_conversation(tmp_path):
    script = script_bin(tmp_path, RESUME_FAILS.replace("MODE", "time.sleep(20)").replace("FAKE", repr(str(FAKE))))
    session = ClaudeSession(make_config(tmp_path, script), turn_timeout_s=20)
    try:
        first = session.send("hello")
        session.close()
        timer = threading.Timer(0.5, session.interrupt)
        timer.start()
        with pytest.raises(BridgeError, match="exited"):
            session.send("again")
        timer.join()
    finally:
        session.close()
    assert session.session_id == first.session_id


def test_a_start_error_is_a_bridge_error(tmp_path, fake_bin):
    fake_bin.chmod(0o644)  # there, but not executable
    with pytest.raises(BridgeError, match="could not be started"):
        ClaudeSession(make_config(tmp_path, fake_bin)).send("hi")
    (tmp_path / "file").write_text("x")
    config = BridgeConfig(workdir=tmp_path / "file" / "work", config_dir=tmp_path / "cfg", claude_bin=str(fake_bin))
    with pytest.raises(BridgeError, match="working folders"):
        ClaudeSession(config).send("hi")


def test_a_process_that_does_not_read_ends_the_turn(tmp_path):
    script = script_bin(tmp_path, "time.sleep(60)\n")
    session = ClaudeSession(make_config(tmp_path, script), turn_timeout_s=1)
    started = time.monotonic()
    try:
        with pytest.raises(BridgeError, match="did not read"):
            session.send("\N{GRINNING FACE}" * 20_000)  # 240 KB as JSON, more than a pipe holds
        assert not session.turn_sent and not session.running
    finally:
        session.close()
    assert time.monotonic() - started < 15


def test_closed_output_of_a_living_process_ends_the_turn_at_once(tmp_path):
    script = script_bin(tmp_path, "sys.stdin.readline(); os.close(1); time.sleep(60)\n")
    session = ClaudeSession(make_config(tmp_path, script), turn_timeout_s=60)
    started = time.monotonic()
    try:
        with pytest.raises(BridgeError):
            session.send("hi")
        assert not session.running  # the next turn starts a new process instead of waiting for this one
    finally:
        session.close()
    assert time.monotonic() - started < 20


def test_broken_output_does_not_end_the_reader(tmp_path):
    answer = json.dumps({"type": "result", "subtype": "success", "result": "fine", "session_id": "s"})
    script = script_bin(tmp_path, f"""sys.stdin.readline()
sys.stdout.buffer.write(b"\\xff\\xfe broken\\n" + b"[" * 200_000 + b"\\n" + {answer!r}.encode() + b"\\n")
sys.stdout.buffer.flush()
sys.stdin.readline()
""")
    session = ClaudeSession(make_config(tmp_path, script), turn_timeout_s=20)
    try:
        assert session.send("hi").text == "fine"
    finally:
        session.close()


def test_a_message_refused_before_sending_does_not_count_as_sent(tmp_path, fake_bin):
    session = ClaudeSession(make_config(tmp_path, fake_bin))
    try:
        session.send("hello")
        assert session.turn_sent
        with pytest.raises(BridgeError, match="longer than"):
            session.send("x" * 20_001)
        assert not session.turn_sent
    finally:
        session.close()
