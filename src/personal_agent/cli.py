"""Command line of the personal agent. `personal-agent <command> --help` explains one command."""

from __future__ import annotations

import argparse
import dataclasses
import http.client
import json
import logging
import os
import shlex
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import TYPE_CHECKING

import personal_agent

from . import __version__
from .config import Config, ConfigError, validate_pin
from .conversation import Call
from .escalation import SEVERITIES, Event
from .status import clean_text, format_status_line, read_statuses, session_overview
from .textsafe import strip_invisible

if TYPE_CHECKING:
    from .remote import PinLockout


def _cmd_serve(config: Config, _args: argparse.Namespace) -> int:
    from .server import serve

    if not os.environ.get("PA_STATE_DIR", "").strip():  # S2: no silent default folder for a long-running instance
        raise ConfigError("serve needs PA_STATE_DIR set explicitly, one folder per instance "
                          "(e.g. PA_STATE_DIR=/var/lib/personal-agent/anna)")
    serve(config)
    return 0


def _local_url(config: Config, path: str) -> str:
    """URL of our own server. A wildcard bind address is reached through loopback."""
    host = {"0.0.0.0": "127.0.0.1", "::": "::1", "": "127.0.0.1"}.get(config.bind_host, config.bind_host)
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"http://{host}:{config.port}{path}"


def _cmd_escalate(config: Config, args: argparse.Namespace) -> int:
    from .remote import local_opener

    if not config.api_token:
        print("PA_API_TOKEN is not set", file=sys.stderr)
        return 2
    payload = json.dumps(
        {"key": args.key, "severity": args.severity, "summary": args.summary, "source": args.source}
    ).encode()
    request = urllib.request.Request(_local_url(config, "/escalate"), data=payload, method="POST")
    request.add_unredirected_header("Authorization", f"Bearer {config.api_token}")
    request.add_header("Content-Type", "application/json")
    try:
        with local_opener()(request, timeout=20) as response:
            print(response.read().decode())
    except urllib.error.HTTPError as exc:
        print(f"the agent answered HTTP {exc.code}", file=sys.stderr)
        return 1
    except urllib.error.URLError as exc:
        print(f"could not reach the agent: {exc.reason}", file=sys.stderr)
        return 1
    except (OSError, http.client.HTTPException) as exc:  # connected, but no (complete) answer came back
        print(f"could not reach the agent: {str(exc) or type(exc).__name__}", file=sys.stderr)
        return 1
    return 0


def _cmd_status(config: Config, _args: argparse.Namespace) -> int:
    statuses = read_statuses(config.status_dir, config.status_max_age_min)
    if not statuses:
        print(f"no session status in {config.status_dir}")
    for s in statuses:
        print(format_status_line(s))
    return 0


def _cmd_simulate(config: Config, args: argparse.Namespace) -> int:
    """Play a call in the terminal. Type digits (e.g. '123456#', '1') or words."""
    pin = config.call_pin or "000000"
    validate_pin(pin)
    event = Event(key="simulated", severity="critical", summary=args.summary, source="simulator")
    call = Call(
        pin=pin,
        event_key=event.key,
        event_summary=event.summary,
        event_source=event.source,
        read_statuses=lambda: read_statuses(config.status_dir, config.status_max_age_min),
        acknowledge=lambda key: print(f"[acknowledged {key}]"),
        language=config.language,
    )
    if not config.call_pin:
        print("[PA_CALL_PIN not set, simulator PIN is 000000]")
    turn = call.start()
    while True:
        for line in turn.say:
            print(f"AGENT: {line}")
        if turn.expect is None:
            print("[call ended]")
            return 0
        try:
            entered = input("YOU (digits or words, empty = silence): ").strip()
        except EOFError:
            return 0
        if entered and entered.rstrip("#").isdigit():
            turn = call.handle(digits=entered)
        else:
            turn = call.handle(speech=entered or None)


# Moved to assistant.py (shared with serve's Telegram assistant); the names stay importable here.
from .assistant import CHAT_TOOLS, DELEGATION_PROMPT, STATE_ENTRIES  # noqa: E402,F401
from .assistant import _inside, _python_paths  # noqa: E402,F401
from .assistant import workdir_problem as _workdir_problem  # noqa: E402


def _cmd_vault(config: Config, args: argparse.Namespace) -> int:
    """Create the vault skeleton (never overwriting a file) or print its path."""
    from .vault import Vault, VaultError

    path = config.vault_path
    if args.vault_command == "path":
        print(path)
        return 0
    _, config_dir = config.bridge_paths()
    problem = _workdir_problem(config, path, config_dir)
    if problem:
        print(f"[error] {problem}", file=sys.stderr)
        return 2
    try:
        result = Vault(path, config.language).init()
    except VaultError as exc:
        print(f"[error] {exc}", file=sys.stderr)
        return 1
    print(f"vault {path}")
    for name in result.created:
        print(f"created {clean_text(name, 80)}")
    for name in result.kept:
        print(f"kept {clean_text(name, 80)}")
    for name in result.skipped:
        print(f"skipped {clean_text(name, 80)} (symlink or not a regular file)")
    return 0


def _print_findings(report: object) -> None:
    from .plugins import shown

    for finding in report.findings:  # type: ignore[attr-defined]
        where = shown(finding.path) + (f":{finding.line}" if finding.line else "")
        print(f"{finding.severity:7}  {where}  {finding.rule}: {finding.message}")


def _print_components(report: object) -> None:
    for component in report.components:  # type: ignore[attr-defined]
        description = json.dumps(component.description, ensure_ascii=True)
        print(f"  {component.kind:7}  /{report.name}:{component.name}  {description}")  # type: ignore[attr-defined]


def _confirm(question: str) -> bool:
    try:
        if not sys.stdin.isatty():
            return False
        return input(question).strip().lower() in ("y", "yes", "j", "ja")
    except (EOFError, OSError, ValueError):
        return False


def _cmd_plugins(config: Config, args: argparse.Namespace) -> int:
    """List, check, enable or disable plugins (standard Claude Code plugin folders)."""
    from .plugins import PluginError, check_plugin, disable_plugin, enable_plugin, list_plugins, shown

    command = args.plugins_command
    if command == "list":
        plugins = list_plugins(config)
        if not plugins:
            print("no plugins (core plugin not found: set PA_CORE_PLUGIN_DIR)")
        for plugin in plugins:
            digest = (plugin.report.digest or "-")[:12]
            mark = " (shipped)" if plugin.shipped else ""
            print(f"{shown(plugin.name)}{mark}  {shown(plugin.version or '-')}  {plugin.status}  {digest}  "
                  f"{shown(plugin.path)}")
        return 0
    if command == "disable":
        try:
            disable_plugin(config, args.name)
        except PluginError as exc:
            print(f"[error] {exc}", file=sys.stderr)
            return 1
        print(f"disabled {shown(args.name)}; restart chat to unload it")
        return 0

    source = Path(args.dir).expanduser()
    if not os.path.lexists(source):
        print(f"[error] not found: {shown(source)}", file=sys.stderr)
        return 2
    report = check_plugin(source)
    if command == "check":
        _print_findings(report)
        errors = sum(f.severity == "error" for f in report.findings)
        warnings = len(report.findings) - errors
        name = shown(report.name or "?")
        verdict = "ok" if report.ok else "refused"
        print(f"{verdict}: {name} {shown(report.version or '-')}, {report.files} files, {report.total_bytes} bytes, "
              f"{len(report.components)} skills/commands/agents, {errors} errors, {warnings} warnings")
        if report.ok:
            _print_components(report)
        return 0 if report.ok else 1

    # enable
    if not report.ok:
        _print_findings(report)
        print("[error] plugin check failed: not enabled", file=sys.stderr)
        return 1
    _print_findings(report)  # warnings only
    print(f"plugin {shown(report.name)} {shown(report.version or '-')} adds:")
    _print_components(report)
    print("Skill descriptions are part of every request to the assistant.")
    if not args.yes and not _confirm("Enable this plugin? [y/N] "):
        print("[not enabled] (confirm in a terminal or pass --yes)", file=sys.stderr)
        return 1
    try:
        installed = enable_plugin(config, source, replace=args.replace, expected_digest=report.digest)
    except PluginError as exc:
        print(f"[error] {exc}", file=sys.stderr)
        return 1
    print(f"enabled {shown(installed.name)} {shown(installed.version or '-')}; restart chat to load it")
    return 0


def _cmd_brief(config: Config, args: argparse.Namespace) -> int:
    """Build today's brief without a model, write it to the vault, optionally polish and send it."""
    from .brief import run_brief

    return run_brief(config, send=args.send, polish=args.polish, by="manual",
                     out=None if args.quiet else print)


def _cmd_chat(config: Config, args: argparse.Namespace) -> int:
    """Talk to the assistant in the terminal. Writing asks for your approval first."""
    from .approval import PERMISSION_TOOL, ConsoleChannel
    from .approval_server import SERVER_NAME
    from .assistant import AssistantError, finish_assistant, prepare_assistant, reply_lines
    from .bridge import BridgeError
    from .console import ChatConsole
    from .remote import RemoteChannel, local_opener
    from .vault import HELPER_SYSTEM_PROMPT

    remote = bool(getattr(args, "remote_approvals", False))
    if remote and not config.api_token:
        print("[error] --remote-approvals needs PA_API_TOKEN (the same as for serve)", file=sys.stderr)
        return 2
    console_lock = threading.Lock()
    console = ChatConsole(console_lock)

    def make_channel(broker: object) -> object:
        def stop() -> bool:
            # Only the broker's end stops every prompt; each prompt's own scope decides the rest.
            return broker.closing.is_set()  # type: ignore[attr-defined]

        if remote:
            assert config.api_token
            try:
                with local_opener()(_local_url(config, "/healthz"), timeout=3) as response:
                    response.read(64)
            except (OSError, ValueError):
                print("[warning] `personal-agent serve` is not reachable: remote approvals will be denied")
            return RemoteChannel(_local_url(config, ""), config.api_token, console_lock, stop=stop,
                                 stop_for=broker.request_stopped)  # type: ignore[attr-defined]
        return ConsoleChannel(console_lock, stop=stop, stop_for=broker.request_stopped,  # type: ignore[attr-defined]
                              console=console, preempted=broker.request_preempted)  # type: ignore[attr-defined]

    try:
        parts = prepare_assistant(config, label="chat", channel=make_channel, note=print,
                                  warn=lambda line: print(line, file=sys.stderr))
    except AssistantError as exc:
        print(f"[error] {exc}", file=sys.stderr)
        return exc.code
    broker, workdir, config_dir = parts.broker, parts.workdir, parts.config_dir
    shared_stop = parts.latch.reason
    if shared_stop:
        # A safety stop of another session (e.g. serve's Telegram assistant) holds for this
        # chat too. Only the terminal lifts it, after an explicit confirmation.
        print(f"[safety] the assistant was stopped earlier ({shared_stop})")
        if _confirm("Clear this stop for every session and continue? [y/N] "):
            parts.latch.clear()
            print("[safety stop cleared]")
        else:
            print("[turns stay refused; `personal-agent safety clear` lifts the stop]")
    coordinator, notifier, service = _start_tasks(
        config, args, console, broker, parts.guard, parts.latch, parts.vault, workdir, config_dir,
        parts.mcp_timeout, HELPER_SYSTEM_PROMPT, PERMISSION_TOOL, SERVER_NAME, parts.domains,
    )
    # Delegation is offered (MCP flag, system prompt, init tripwire) only when the task
    # service really runs: otherwise the person would approve a call that can never run.
    delegation = service is not None and config.task_delegation

    def close_tasks() -> None:
        active = service.coordinator if service is not None else coordinator
        if active is not None:
            active.close()
        if notifier is not None:
            notifier.close()

    try:
        runtime = finish_assistant(
            parts, tasks=service, delegation=delegation, model=args.model or config.claude_model,
            # Only this typed tier-1 command may read `claude agents --json` (PA_SESSIONS_SOURCE).
            sessions=lambda: session_overview(config.status_dir, config.status_max_age_min,
                                              config.sessions_source, config.claude_bin),
        )
    except AssistantError as exc:
        close_tasks()
        broker.close()
        print(f"[error] {exc}", file=sys.stderr)
        return exc.code
    router = runtime.router
    say = console.say

    def on_event(event: dict) -> None:
        broker.observe(event)  # first, and without the console lock: approvals wait for it
        if event.get("type") != "assistant":
            return
        message = event.get("message")
        for block in (message.get("content") if isinstance(message, dict) else None) or []:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                # Never block the event stream on a prompt that holds the console.
                if console_lock.acquire(blocking=False):
                    try:
                        print(f"  [tool: {clean_text(block.get('name'), 80)}]")
                    finally:
                        console_lock.release()

    where = "on your phone" if remote else "here"
    say(f"[vault {workdir} · writing asks first ({where}) · help for commands · /exit to quit]")
    try:
        while True:
            if service is not None and service.try_take_over():
                say("[tasks: this chat now runs the task board]")
            line = console.read_message("you> ")
            if line is None:
                break
            text = line.strip()
            if text in ("/exit", "/quit"):
                break
            if not text:
                continue
            broker.begin_turn()
            error: BridgeError | None = None
            files_read = 0
            try:
                reply = router.handle(text, on_event=on_event)
                files_read = broker.files_content_read()  # the broker's count of delivered file texts
            except BridgeError as exc:
                error = exc
            finally:
                # End the turn before printing anything: an orphaned approval prompt for a
                # dead Claude Code process holds the console lock until the turn ends.
                broker.end_turn()
            if error is not None:
                say(f"[error] {strip_invisible(str(error), keep=chr(10) + chr(9))}")
                continue
            if files_read:
                reply = dataclasses.replace(reply, files_read=files_read)
            for out_line in reply_lines(reply, config_dir):
                say(out_line)
    except KeyboardInterrupt:
        return 130
    finally:
        # No console lock here: a prompt thread may hold it; closing the broker ends that prompt.
        # The coordinator closes first, while the broker still runs, so its scopes close cleanly.
        active = service.coordinator if service is not None else coordinator
        if active is not None:
            active.close()
        router.close()
        broker.close()
        if notifier is not None:
            notifier.close()
        console.flush()
    return 0


def _start_tasks(config: Config, args: argparse.Namespace, console: object, broker: object, guard: object,
                 latch: object, vault: object, workdir: Path, config_dir: Path, mcp_timeout: dict[str, str],
                 helper_prompt_text: str, permission_tool: str, server_name: str,
                 domains: object = None) -> tuple:
    """The task board and, if this chat owns it, the coordinator. (coordinator, notifier, service)."""
    from .bridge import ClaudeSession
    from .coordinator import (
        Coordinator,
        TaskNotifier,
        TaskService,
        helper_bridge_config,
        helper_turn_timeout,
        notice_line,
    )
    from .notify import Notifier, NotifierPost, resolve_route
    from .tasks import TaskBoard, TaskError

    if not config.tasks_enabled:
        return None, None, None
    try:
        helper_prompt = broker.write_runtime_file("helper-system-prompt.md", helper_prompt_text)  # type: ignore[attr-defined]
    except OSError as exc:
        console.say(f"[warning] tasks are off: could not write the helper prompt ({type(exc).__name__})")  # type: ignore[attr-defined]
        return None, None, None
    board = TaskBoard(config.state_dir)
    notifier = None
    # Task notices outside the chat go through the notification layer (PA_NOTIFY_TASK_DONE;
    # by default Discord only with PA_TASK_DISCORD=counts). Sends are synchronous here, on
    # the TaskNotifier's own thread.
    messenger = Notifier.from_config(config, run_thread=False)
    # With a Telegram token the notifier is built even while the bot is unpaired: the channel
    # is resolved per notice, so a pairing made while this chat runs is picked up.
    if config.telegram_token or resolve_route(config, "task_done", messenger.telegram_ready()):
        notifier = TaskNotifier(NotifierPost(messenger, "task_done"), board, detail=config.notify_task_detail)
    elif config.task_discord == "counts" and not config.discord_webhook:
        console.say("[warning] PA_TASK_DISCORD=counts needs PA_DISCORD_WEBHOOK; task notices stay in the chat")  # type: ignore[attr-defined]

    def notify(event: object) -> None:
        console.notice(notice_line(event))  # type: ignore[arg-type, attr-defined]
        if notifier is not None:
            notifier.record(event)  # type: ignore[arg-type]

    model = config.task_model or args.model or config.claude_model

    def make_session(task: object, scope: object) -> ClaudeSession:
        cfg = helper_bridge_config(
            task, scope,  # type: ignore[arg-type]
            workdir=workdir, config_dir=config_dir, claude_bin=config.claude_bin, model=model,
            system_prompt_file=helper_prompt, permission_tool=permission_tool, server_name=server_name,
            oauth_token=config.claude_oauth_token,
            api_key=config.claude_api_key,
        )
        return ClaudeSession(cfg, extra_env=dict(mcp_timeout),
                             turn_timeout_s=helper_turn_timeout(config.approval_timeout_s))

    coordinator = Coordinator(
        board, broker, guard, latch, vault, make_session, notify,  # type: ignore[arg-type]
        max_parallel=config.task_parallel, task_timeout_s=config.task_timeout_s,
        task_quota_stop=config.task_quota_stop, max_age_s=config.task_max_age_h * 3600,
        domains=domains, domain_context_chars=config.domain_context_chars,  # type: ignore[arg-type]
    )
    try:
        aside = board.repair()
        if aside:
            console.say(f"[tasks: the task board was unreadable and was set aside as {aside}]")  # type: ignore[attr-defined]
        owner = coordinator.start()
    except TaskError as exc:
        console.say(f"[warning] tasks are off: {exc}")  # type: ignore[attr-defined]
        if notifier is not None:
            notifier.close()
        return None, None, None
    if owner:
        queued = sum(1 for t in board.load()[0] if t.status in ("queued", "waiting"))
        if queued:
            console.say(f"[tasks: {queued} queued]")  # type: ignore[attr-defined]
    else:
        console.say("[tasks: another chat owns the task board; tasks you add here run there]")  # type: ignore[attr-defined]
    # A chat that is not the owner keeps the coordinator on standby: when the owner chat
    # exits, this one takes over (TaskService.try_take_over) instead of leaving tasks queued.
    service = TaskService(board, coordinator if owner else None, latch, vault, domains,  # type: ignore[arg-type]
                          standby=None if owner else coordinator)
    return (coordinator if owner else None), notifier, service


HOOK_EVENTS = ("UserPromptSubmit", "PreToolUse", "PostToolUse", "Notification", "Stop", "StopFailure", "SessionEnd")


def _hook_default_status_dir() -> Path:
    """Where the status hook writes without PA_STATUS_DIR (same rule as in the hook)."""
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "personal-agent" / "sessions"


def hook_snippet(config: Config) -> dict:
    """The value of the "hooks" key of a Claude Code settings file for the status hook."""
    if not os.path.isabs(sys.executable or ""):
        raise ValueError("the Python interpreter path is not absolute")
    hook = Path(personal_agent.__file__).resolve().parent / "claude_status_hook.py"
    if not hook.is_file():
        raise ValueError("the packaged status hook is missing")
    command = shlex.join([sys.executable, "-I", "-S", str(hook)])
    status_dir = Path(os.path.abspath(config.status_dir.expanduser()))
    if status_dir != Path(os.path.abspath(_hook_default_status_dir().expanduser())):
        command = f"PA_STATUS_DIR={shlex.quote(str(status_dir))} {command}"
    return {event: [{"hooks": [{"type": "command", "command": command}]}] for event in HOOK_EVENTS}


def _cmd_hooks(config: Config, args: argparse.Namespace) -> int:
    """Print the settings snippet for the status hook. Never opens, reads or writes a settings file."""
    if args.hooks_command != "snippet":  # argparse allows only "snippet"
        return 2
    try:
        snippet = hook_snippet(config)
    except ValueError as exc:
        print(f"[error] {exc}", file=sys.stderr)
        return 2
    print(json.dumps(snippet, indent=2))
    print('Add this to the "hooks" section of your Claude Code settings (for example ~/.claude/settings.json).',
          file=sys.stderr)
    print("This command never edits any settings file.", file=sys.stderr)
    return 0


def _cmd_telegram(config: Config, args: argparse.Namespace) -> int:
    """Pair, inspect or unpair the Telegram bot. Never prints the bot token."""
    from .telegram import run_pairing

    command = args.telegram_command
    if not config.telegram_token:
        clear = command == "status" and args.clear_lock
        if command == "status":  # the lockout also guards the one-time page, so it is usable without a bot
            lockout = _clear_lock(config, clear)
            _print_lock(lockout)
        print("[error] PA_TELEGRAM_TOKEN is not set", file=sys.stderr)
        return 0 if clear else 2
    if command == "pair":
        return run_pairing(config, force=args.force, yes=args.yes, print_code=args.print_code)
    if command == "unpair":
        return _telegram_unpair(config)
    return _telegram_status(config, args)


def _telegram_unpair(config: Config) -> int:
    from .telegram import OwnerStore, PairingStore, TelegramClient

    client = TelegramClient.from_config(config)
    removed = OwnerStore(config.state_dir, client.bot_id).remove()
    PairingStore(config.state_dir, client.bot_id).remove()
    print("unpaired; a running serve stops polling within 5 seconds" if removed else "not paired")
    return 0


def _clear_lock(config: Config, clear: bool) -> "PinLockout":
    from .remote import PinLockout

    lockout = PinLockout(config.state_dir)
    if clear:
        lockout.clear()
        print("PIN lockouts cleared (a running serve picks this up at once)")
    return lockout


def _print_lock(lockout: "PinLockout") -> None:
    wrong, disabled = lockout.status()
    print(f"wrong approval PINs (24 h): {wrong}{' · level-3 remote approvals disabled' if disabled else ''}")


def _telegram_status(config: Config, args: argparse.Namespace) -> int:
    from .notify import KINDS, resolve_route
    from .telegram import OwnerStore, PairingStore, PollLock, TelegramClient, TelegramError

    client = TelegramClient.from_config(config)
    lockout = _clear_lock(config, args.clear_lock)
    print(f"token: set (bot id {client.bot_id})")
    if not args.offline:
        try:
            me = client.get_me()
            username = me.get("username") if isinstance(me.get("username"), str) else "?"
            print(f"bot: @{clean_text(username, 40)}")
            hook = client.get_webhook_info().get("url")
            print(f"webhook set: {'yes (another client may receive the updates; revoke the token)' if hook else 'no'}")
        except TelegramError as exc:
            print(f"bot: not reachable ({exc})")
    owner = OwnerStore(config.state_dir, client.bot_id).current()
    if owner is None:
        print("paired: no (personal-agent telegram pair)")
    else:
        paired_at = time.strftime("%Y-%m-%d %H:%M", time.localtime(owner.paired_at))
        print(f"paired: yes (chat {owner.masked_chat()}, since {paired_at})")
    pending = PairingStore(config.state_dir, client.bot_id).load()
    if pending is not None:
        print(f"pending pairing code: expires {time.strftime('%H:%M:%S', time.localtime(pending['expires_at']))}")
    print(f"poller running: {'yes' if PollLock(config.state_dir).held_elsewhere() else 'no'}")
    _print_lock(lockout)
    ready = owner is not None
    for kind in KINDS:
        route = resolve_route(config, kind, ready)
        print(f"notices {kind}: {', '.join(route) if route else 'none'}")
    return 0


def _cmd_modules(config: Config, args: argparse.Namespace) -> int:
    """Access mode, usage guard and the modules this installation runs (starts no model)."""
    from .modules import describe
    from .spend import make_guard

    print(f"access mode: {config.access_mode}")
    print(f"usage: {make_guard(config).describe()}")
    for line in describe(config.modules):
        print(line)
    return 0


def _cmd_safety(config: Config, args: argparse.Namespace) -> int:
    """Show or clear the safety stop that every session of this agent shares."""
    from .router import clear_shared_stop, read_shared_stop

    if args.safety_command == "clear":
        print("safety stop cleared; restart serve and open chats (a running process keeps its stop)" if clear_shared_stop(config.state_dir)
              else "no safety stop is set")
        return 0
    reason = read_shared_stop(config.state_dir)
    print(f"safety stop: {reason}" if reason else "no safety stop is set")
    return 0


def _cmd_audit(config: Config, args: argparse.Namespace) -> int:
    """Show the newest approval decisions and list changes (ids and fixed words, never the input)."""
    from .audit import format_entry, read_audit

    entries = read_audit(config.state_dir, max(1, min(args.last, 1000)))
    if not entries:
        print("no approvals or changes recorded yet")
    for entry in entries:
        print(format_entry(entry))
    return 0


def _cmd_watch(config: Config, args: argparse.Namespace) -> int:
    """One round of the outside watcher (cron/timer every 5 min); prints only when a notice is due."""
    from .watch import run_check

    code, text = run_check(config, alive_max_s=args.alive_max_s, backup_max_h=args.backup_max_h)
    if text is not None:
        print(text if code == 0 else f"watch: notice NOT delivered (no ready alert channel or delivery failed): {text}")
    return code


def _cmd_metrics(config: Config, args: argparse.Namespace) -> int:
    """The daily numbers of this instance (state/metrics.jsonl): latest line and a short history."""
    from .metrics import format_line, read_metrics
    from .notify_stats import NotifyStats, format_lines, recent_days

    entries = read_metrics(config.state_dir, max(1, min(args.last, 400)))
    delivery = recent_days(NotifyStats(config.state_dir).read(), args.last)  # ML-C: numbers only
    if args.json:
        print(json.dumps({"latest": entries[-1] if entries else None, "history": entries, "delivery": delivery},
                         indent=2))
        return 0
    if not entries:
        print("no measurements yet (serve takes one snapshot per day, from midday on)")
    else:
        print("latest:")
        print("  " + format_line(entries[-1]))
        if len(entries) > 1:
            print("history (oldest first):")
            for entry in entries[:-1]:
                print("  " + format_line(entry))
    if delivery:
        print("delivery per day and kind (oldest first):")
        for line in format_lines(delivery):
            print("  " + line)
    return 0


def _cmd_feedback(config: Config, args: argparse.Namespace) -> int:
    """Notes people sent from the app (state/feedback.jsonl). The text is data: it is only printed."""
    from .feedback import format_feedback, read_feedback

    entries = read_feedback(config.state_dir, max(1, min(args.last, 500)))
    if args.json:
        print(json.dumps(entries, indent=2, ensure_ascii=False))
        return 0
    if not entries:
        print("no feedback yet")
        return 0
    for entry in entries:
        print(format_feedback(entry))
    return 0


def _cmd_proactive(config: Config, args: argparse.Namespace) -> int:
    """Read-only overview of the proactive agent: settings, tally, pauses, newest journal lines (no notice texts)."""
    import datetime as _dt

    from .proactive import status_summary

    summary = status_summary(config.state_dir, _dt.datetime.now().astimezone(), last=args.last)
    if args.json:
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        return 0
    quiet = summary["quiet"] or "off"
    print(f"mode: {summary['mode']}  daily limit: {summary['daily_limit']}  quiet hours: {quiet}")
    today = summary["sent_today"]
    print(f"counted today: dry {today['dry']}, on {today['on']}")
    tally = summary["last_24h"]
    print("last 24 h: " + (", ".join(f"{name} {count}" for name, count in sorted(tally.items())) or "nothing"))
    for pause in summary["paused"]:
        print(f"paused: {pause['rule']} until {pause['until']}")
    print(f"held back for the next brief: {summary['held_back_waiting']}")
    print(f"journal lines: {summary['journal_lines']}")
    for item in summary["newest"]:
        print(f"{item['t']}  {item['rule']}  {item['class']}  {item['decision']}  {item['reason']}  {item['key']}")
    return 0


def _cmd_devices(config: Config, args: argparse.Namespace) -> int:
    """Device tokens for phone shortcuts (POST /chat, PA_CHAT_DEVICES=on)."""
    import datetime as _dt

    from .devchat import DeviceError, DeviceStore

    store = DeviceStore(config.state_dir)
    if args.devices_command == "add":
        try:
            token = store.add(args.name)
        except (DeviceError, OSError) as exc:
            print(f"devices: {exc}", file=sys.stderr)
            return 1
        print(f"device {args.name} added. Its token, shown only now (put it into the shortcut, not into a chat):")
        print(token)
        if not config.chat_devices:
            print("note: PA_CHAT_DEVICES is off; /chat answers 404 until you switch it on and restart serve")
        return 0
    if args.devices_command == "revoke":
        try:
            revoked = store.revoke(args.name)
        except (DeviceError, OSError) as exc:
            print(f"devices: {exc}; the token still works", file=sys.stderr)
            return 1
        if revoked:
            print(f"device {args.name} revoked; its token no longer works")
            return 0
        print(f"no active device {args.name}", file=sys.stderr)
        return 1
    devices = store.list()
    if not devices:
        print("no devices")
    def day(stamp: int) -> str:
        return _dt.datetime.fromtimestamp(stamp).strftime("%Y-%m-%d") if stamp else "-"

    for name, active, created, revoked_at in devices:
        if active:
            print(f"{name:<32} active  since {day(created)}")
        else:
            # Devices revoked before revoked_at was kept show only when they were added.
            when = f"since {day(revoked_at)}" if revoked_at else "(date not recorded)"
            print(f"{name:<32} revoked {when}, added {day(created)}")
    return 0


def _cmd_web(config: Config, args: argparse.Namespace) -> int:
    """Accounts of the web app: a one-time setup link (15 min), reset, list. No secret is ever printed twice."""
    from .statefiles import read_private_json
    from .web.auth import MAX_FILE_BYTES, VERSION, Accounts, AuthError, Sessions

    accounts = Accounts(config.state_dir)
    if args.web_command in ("init", "reset"):
        reset, ended, left_open = args.web_command == "reset", 0, None
        try:
            if reset and accounts.get(args.user) is not None:
                # First: if the sessions cannot be ended, the factors stay as they are and nothing is half done.
                ended = Sessions(config.state_dir).end_all(args.user)
            token = accounts.start_setup(args.user, "owner" if reset else args.role, reset=reset)
        except (AuthError, ValueError, OSError) as exc:
            print(f"web: {exc}", file=sys.stderr)
            return 1
        if reset:
            try:  # a sign-in with the old factors between the two steps
                ended += Sessions(config.state_dir).end_all(args.user)
            except (AuthError, ValueError, OSError) as exc:
                left_open = exc  # the factors are gone already: without the link nobody could sign in again
        if reset:
            print(f"{args.user}: password, authenticator and recovery codes cleared, {ended} session(s) ended")
        base = config.web_origin or "https://<PA_WEB_ORIGIN>"
        print(f"setup link for {args.user}, valid 15 minutes, works once (open it only yourself):")
        print(f"{base}/app/#setup={token}")
        if not config.web_enabled:
            print("note: PA_WEB is off; the link works once serve runs with PA_WEB=on")
        if left_open is not None:
            print(f"web: {left_open}; the link above works, but a session opened during the reset may still be signed in "
                  "(run the reset again to end it)", file=sys.stderr)
            return 1
        return 0
    people = accounts.people()
    users_file = accounts.file.directory / accounts.file.name
    broken = (os.path.lexists(users_file)
              and read_private_json(users_file.parent, users_file.name, MAX_FILE_BYTES, VERSION) is None)
    if broken:
        print(f"web: {users_file} exists but cannot be read (damaged, wrong owner or a newer version); "
              + ("the list below is the last good copy" if people else "the accounts are unknown"), file=sys.stderr)
    elif not people:
        print("no accounts; create the first one with: personal-agent web init <id>")
    for user, role, has_password, has_totp, left in people:
        state = "ready" if has_password and has_totp else "setup pending"
        print(f"{user:<32} {role:<9} {state:<14} recovery codes left: {left}")
    return 1 if broken else 0


def _cmd_backup(config: Config, args: argparse.Namespace) -> int:
    """Pack, list, check or probe backups of the state directory and the vault (never over live data)."""
    from .backup import (BackupError, backup_dir, create_backup, extract_backup, incomplete_names, list_backups,
                         newest_complete, verify_backup)

    target = backup_dir(config.state_dir, args.dir)
    if args.backup_command == "create":
        try:
            result = create_backup(config.state_dir, config.vault_path, claude_config_dir=config.bridge_paths()[1],
                                   dest=args.dir, keep=args.keep)
        except (BackupError, OSError) as exc:
            print(f"backup failed: {exc}", file=sys.stderr)
            return 1
        check = result.check or verify_backup(result.path)
        print(f"backup: {result.path} ({result.files} files, {result.size // 1024} KB)"
              + (f"; removed {len(result.removed)} older" if result.removed else ""))
        print("check: ok" if check.ok else "check FAILED: " + "; ".join(check.problems))
        print("note: the Claude Code login is not in the backup; copy the archive off this machine")
        if result.unreadable:
            print(f"warning: {result.unreadable} files or folders could not be read and are NOT in the archive "
                  "(check their owner and permissions)", file=sys.stderr)
        if not result.recorded:
            print("warning: backups/created.json could not be written; the watcher does not know this run",
                  file=sys.stderr)
        if check.ok and not result.unreadable:
            return 0 if result.recorded else 1
        print("older complete archives were kept: this one is not complete", file=sys.stderr)
        return 1
    archives = list_backups(target)
    if args.backup_command == "probe":
        from .backup import probe_backup, record_probe

        path = Path(args.path) if args.path else newest_complete(target)
        if path is None:
            if not record_probe(target, None, reason="no backup found"):
                print("note: the probe result could not be recorded", file=sys.stderr)
            print(f"probe FAILED: no backups in {target}", file=sys.stderr)
            return 1
        result = probe_backup(path, max_age_h=args.max_age_h)
        if not record_probe(target, result):
            print("note: the probe result could not be recorded", file=sys.stderr)
        age = "-" if result.age_h is None else f"{result.age_h:.1f} h old"
        if result.ok:
            print(f"probe ok: {result.archive}, {age}, {result.files} files, {result.databases} databases, "
                  f"{result.json_files} JSON files")
            return 0
        print(f"probe FAILED: {result.archive}, {age}: " + "; ".join(result.problems))
        return 1
    if args.backup_command == "list":
        if not archives:
            print(f"no backups in {target}")
        incomplete = incomplete_names(target)
        for path in archives:
            flag = "  incomplete" if path.name in incomplete else ""
            print(f"{path.name}  {path.stat().st_size // 1024} KB{flag}")
        return 0
    path = Path(args.path) if args.path else newest_complete(target)
    if path is None:
        print(f"no backups in {target}", file=sys.stderr)
        return 1
    if args.backup_command == "restore":
        from .backup import restore_backup

        try:
            count, extra = restore_backup(path, args.to, args.vault_to)
        except (BackupError, OSError) as exc:
            print(f"restore failed: {exc}", file=sys.stderr)
            return 1
        print(f"{path.name}: {count} files restored into {args.to}")
        if args.vault_to is not None:
            print(f"the separate vault folder was restored into {args.vault_to}; set PA_VAULT_DIR to it")
        if extra:
            print("note: the archive also holds a separate vault folder; it was not restored "
                  "(add `--vault-to <folder>` or use `backup extract`)")
        print("to use it: set PA_STATE_DIR to this folder, run `claude setup-token`, start `serve`")
        return 0
    if args.backup_command == "extract":
        try:
            count = extract_backup(path, args.target)
        except (BackupError, OSError) as exc:
            print(f"extract failed: {exc}", file=sys.stderr)
            return 1
        print(f"{path.name}: {count} files unpacked into {args.target}")
        print("to use it: stop the agent, set PA_STATE_DIR to the state/ folder in there, run `claude setup-token`")
        return 0
    check = verify_backup(path)
    print(f"{path.name}: {check.files} files in {', '.join(check.roots) or '-'}; "
          + ("ok" if check.ok else "FAILED: " + "; ".join(check.problems)))
    return 0 if check.ok else 1


MAIL_SEND_HTTP = {
    401: "PA_API_TOKEN here differs from the one of `personal-agent serve`",
    404: "serve does not offer sending (an older version, or this is no local call)",
    429: "another send is waiting for its approval; finish or let it expire first",
    503: "serve has no approval page (PA_PUBLIC_APPROVAL_URL with PA_NTFY_URL or PA_DISCORD_WEBHOOK) "
         "or no mail configuration",
}


def mail_send_via_serve(config: Config, ref: str, write=print, opener=None) -> tuple[str, bool]:  # noqa: ANN001
    """`mail send`: the running `serve` asks for the level-3 approval (one-time link: confirmation word
    and send code) and sends the draft itself, so the send code never reaches this process. No serve or no
    PA_API_TOKEN means nothing is sent, never a fallback."""
    if not config.api_token:
        return "not sent: sending needs `personal-agent serve` and PA_API_TOKEN (the approval page runs there)", True
    from .remote import local_opener

    request = urllib.request.Request(_local_url(config, "/internal/mail-send"),
                                     data=json.dumps({"ref": ref}).encode(), method="POST")
    request.add_unredirected_header("Authorization", f"Bearer {config.api_token}")
    request.add_header("Content-Type", "application/json")
    minutes = max(1, round(config.approval_timeout_s / 60))
    write(f"[approval link goes out now: type the confirmation word and the send code from the "
          f"authenticator app on the page within {minutes} min]")
    try:  # the answer waits for the approval and the worker; serve gives up before this does
        with (opener or local_opener())(request, timeout=config.approval_timeout_s + config.mail_timeout_s + 30) \
                as response:
            reply = json.loads(response.read(16384) or b"{}")
    except urllib.error.HTTPError as exc:
        code = exc.code
        exc.close()
        return f"not sent: {MAIL_SEND_HTTP.get(code, f'serve answered HTTP {code}')}", True
    except (OSError, ValueError, http.client.HTTPException) as exc:  # refused, timed out, broken or cut answer
        return (f"no answer from serve ({type(exc).__name__}): if you approved, look into your sent mail "
                "before you try again"), True
    text = reply.get("text") if isinstance(reply, dict) else None
    if not isinstance(text, str):
        return "no valid answer from serve: look into your sent mail before you try again", True
    return text, reply.get("error") is not False


def _cmd_mail_read(config: Config, args: argparse.Namespace) -> int:
    """mail list | search | show | sort | undo on the console. list, search, show and sort --dry-run
    only read; sort and undo change the mailbox (flag, move) when switched on. Nothing is ever
    marked as read, deleted or sent; subjects and senders are third-party text."""
    from .mail import REF_RE, SEARCH_MAX, SEARCH_MIN, MailCommand, MailService

    service = MailService.from_config(config)
    if service is None:
        print("mail is not configured (PA_MAIL_CONFIG)")
        return 2
    if args.mail_command == "sort":
        if args.review:
            if args.backlog or args.restart or args.dry_run or args.refresh:
                print("--review only reads the sort folder: use it alone")
                return 2
            text, error = service.sort_review()
            print(text)
            return 1 if error else 0
        if args.backlog or args.restart:
            if args.refresh or (args.restart and (args.dry_run or not args.backlog)):
                print("--backlog reads the mailbox itself (no --refresh); --restart goes with --backlog, "
                      "not with --dry-run")
                return 2
            text, error = service.sort_backlog(dry_run=args.dry_run, restart=args.restart)
            print(text)
            return 1 if error else 0
        if args.dry_run:
            text, error = service.sort_preview(force=args.refresh)
            print(text)
            return 1 if error else 0
        text, error = service.sort_apply(force=args.refresh)
        print(text)
        return 1 if error else 0
    if args.mail_command == "undo":
        text, error = service.sort_undo(args.run.strip().lower() if args.run else None)
        print(text)
        return 1 if error else 0
    if args.mail_command == "send":
        ref = args.id.strip().lower()
        if not REF_RE.fullmatch(ref):
            print("id: six hex characters from mail list or mail search")
            return 2
        if args.mark:
            text, error = service.mark_sent_state(ref, args.mark)
        else:
            text, error = mail_send_via_serve(config, ref)
        print(text)
        return 1 if error else 0
    if args.mail_command == "list":
        command = MailCommand("mail_refresh" if args.refresh else "mail_overview")
    elif args.mail_command == "search":
        query = " ".join(" ".join(args.text).split())
        if not SEARCH_MIN <= len(query) <= SEARCH_MAX:
            print(f"search text: {SEARCH_MIN} to {SEARCH_MAX} characters")
            return 2
        if args.refresh:
            _, note = service.refresh(True, "console")
            if note:
                print(note)
        command = MailCommand("mail_search", query)
    else:
        ref = args.id.strip().lower()
        if not REF_RE.fullmatch(ref):
            print("id: six hex characters from mail list or mail search")
            return 2
        command = MailCommand("mail_show", ref)
    text, error = service.command(command, "console")
    print(text)
    return 1 if error else 0


def _cmd_mail(config: Config, args: argparse.Namespace) -> int:
    """Check the mail setup: names, folders and switches, never a user, address, URL or password."""
    from .mail import WorkerError, worker_client, worker_problem

    if args.mail_command != "check":
        return _cmd_mail_read(config, args)
    if config.mail_config is None:
        print("mail is not configured (PA_MAIL_CONFIG)")
        return 2
    problem = worker_problem(config)
    if problem:
        print(f"mail config: {problem}")
        return 2
    vault_problem = _workdir_problem(config, config.vault_path, config.bridge_paths()[1])
    if vault_problem and "mail config" in vault_problem:
        print(f"mail config: {vault_problem}")
        return 2
    worker = worker_client(config)
    roots = [str(config.vault_path.expanduser().resolve()), str(config.state_dir.expanduser().resolve())]
    try:
        described = worker.call("describe", {})
    except WorkerError as exc:
        print(f"mail config: {exc.detail or exc.code}")
        return 2 if exc.code == "config" else 1
    for account in described.get("accounts") or []:
        if not isinstance(account, dict):
            continue
        folders = ", ".join(clean_text(f, 60) for f in account.get("folders") or [] if isinstance(f, str))
        print(f"account {clean_text(account.get('name'), 24)}: folders {folders}"
              f"{' · draft saving allowed' if account.get('allow_draft_append') is True else ''}")
    for calendar in described.get("calendars") or []:
        if isinstance(calendar, dict):
            print(f"calendar {clean_text(calendar.get('name'), 24)}")
    request: dict = {"connect": bool(args.connect), "forbidden_roots": roots}
    cache, stamp, paused = None, None, []
    if args.connect:
        from .mail import MailCache, config_stamp

        cache, stamp = MailCache(config.state_dir), config_stamp(config.mail_config)
        paused = cache.paused(stamp)
        if paused:  # a wrong password is not tried again: web.de and others lock the mailbox after a few
            names = [a.get("name") for a in described.get("accounts") or [] if isinstance(a, dict)]
            request["accounts"] = [n for n in names if isinstance(n, str) and n not in paused]
            print(f"skipped (login refused before, renew the mail config file): {', '.join(paused)}")
    try:
        result = worker.call("check", request)
    except WorkerError as exc:
        print(f"check failed: {exc.code}")
        return 1
    ok = not paused
    for entry in result.get("accounts") or []:
        if isinstance(entry, dict):
            code = clean_text(entry.get("code"), 24)
            ok = ok and code == "ok"
            features = [clean_text(f, 16) for f in entry.get("features") or [] if isinstance(f, str)][:8]
            print(f"{clean_text(entry.get('account'), 24)}: {code}" + (f" ({', '.join(features)})" if features else ""))
    if cache is not None:
        cache.record_logins({"accounts": [{"name": e.get("account"), "error": None if e.get("code") == "ok"
                                           else e.get("code")} for e in result.get("accounts") or []
                                          if isinstance(e, dict)]}, stamp)
    for entry in result.get("calendars") or []:
        if isinstance(entry, dict):
            print(f"{clean_text(entry.get('calendar'), 24)} (calendar): {clean_text(entry.get('code'), 24)}")
    if not args.connect:
        print("(no connection made; use --connect to log in and check every folder)")
    return 0 if ok else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="personal-agent", description=__doc__)
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("serve", help="run the HTTP server and the session watch")

    esc = sub.add_parser("escalate", help="send an event to the running server")
    esc.add_argument("key", help="stable id, e.g. 'backup-failed'")
    esc.add_argument("summary", help="one sentence that will be read to you")
    esc.add_argument("--severity", choices=SEVERITIES, default="critical")
    esc.add_argument("--source", default="cli")

    sub.add_parser("status", help="print the session status the agent can see")

    sim = sub.add_parser("simulate", help="play a phone call in the terminal (no provider needed)")
    sim.add_argument("--summary", default="This is a test alert.")

    chat = sub.add_parser("chat", help="talk to the assistant (Claude Code, locked down)")
    chat.add_argument("--model", default=None, help="model id or alias; default is PA_CLAUDE_MODEL (pinned id, see README)")
    chat.add_argument(
        "--remote-approvals",
        action="store_true",
        help="ask for approvals on your phone through `serve`: Telegram buttons when the bot is paired, "
             "else a Discord notice and a one-time link (PA_NOTIFY_APPROVAL)",
    )

    vault = sub.add_parser("vault", help="the Markdown vault the assistant works in")
    vault_sub = vault.add_subparsers(dest="vault_command", required=True)
    vault_sub.add_parser("init", help="create the vault skeleton (existing files are kept)")
    vault_sub.add_parser("path", help="print the vault path")

    plugins = sub.add_parser("plugins", help="checked Claude Code plugins (skills, commands, agents)")
    plugins_sub = plugins.add_subparsers(dest="plugins_command", required=True)
    plugins_sub.add_parser("list", help="list the core plugin and the enabled plugins")
    check = plugins_sub.add_parser("check", help="check a plugin folder without enabling it")
    check.add_argument("dir")
    enable = plugins_sub.add_parser("enable", help="check a plugin folder and copy it into the state directory")
    enable.add_argument("dir")
    enable.add_argument("--replace", action="store_true", help="replace an enabled plugin of the same name")
    enable.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    disable = plugins_sub.add_parser("disable", help="remove an enabled plugin")
    disable.add_argument("name")

    brief = sub.add_parser("brief", help="build today's brief (no model) and write it to the vault")
    brief.add_argument("--send", action="store_true",
                       help="send it to the brief channels (PA_NOTIFY_BRIEF; by default the paired Telegram bot, "
                            "else PA_DISCORD_WEBHOOK)")
    brief.add_argument("--polish", action="store_true",
                       help="let the small model rewrite the text once per day (respects the quota guard)")
    brief.add_argument("--quiet", action="store_true", help="do not print the brief")

    hooks = sub.add_parser("hooks", help="the status hook for your Claude Code sessions")
    hooks_sub = hooks.add_subparsers(dest="hooks_command", required=True)
    hooks_sub.add_parser("snippet", help="print the settings.json snippet (never edits any settings file)")

    telegram = sub.add_parser("telegram", help="the Telegram bot: pair, status, unpair")
    telegram_sub = telegram.add_subparsers(dest="telegram_command", required=True)
    pair = telegram_sub.add_parser("pair", help="print a one-time code and bind the chat that sends it")
    pair.add_argument("--force", action="store_true", help="replace an existing pairing")
    pair.add_argument("--yes", action="store_true", help="bind without asking (no terminal to confirm)")
    pair.add_argument("--print-code", action="store_true",
                      help="print the code even when stdout is not a terminal (it may end up in logs)")
    status = telegram_sub.add_parser("status", help="token, pairing, poller and notice routes (never the token)")
    status.add_argument("--offline", action="store_true", help="do not contact Telegram")
    status.add_argument("--clear-lock", action="store_true", help="reset the PIN lockout counter")
    telegram_sub.add_parser("unpair", help="forget the paired chat (a running serve stops polling)")

    sub.add_parser("modules", help="access mode, spend or quota, and the modules this installation runs")

    safety = sub.add_parser("safety", help="the safety stop shared by every session of this agent")
    safety_sub = safety.add_subparsers(dest="safety_command", required=True)
    safety_sub.add_parser("status", help="show the safety stop")
    safety_sub.add_parser("clear", help="clear the safety stop (terminal only)")

    audit = sub.add_parser("audit", help="the newest approval decisions and list changes (never inputs or texts)")
    audit.add_argument("--last", type=int, default=20, help="how many lines (1-1000, default 20)")

    backup = sub.add_parser("backup", help="back up the state directory and the vault (never writes over live data)")
    backup.add_argument("--dir", type=Path, default=None, 
                        help="backup folder (default: <state dir>/backups; the watcher only checks the default)")
    backup_sub = backup.add_subparsers(dest="backup_command", required=True)
    create = backup_sub.add_parser("create", help="pack a new archive, check it, keep the newest N")
    create.add_argument("--keep", type=int, default=7, help="archives to keep (1-90, default 7)")
    backup_sub.add_parser("list", help="list the archives")
    verify = backup_sub.add_parser("verify", help="read every file of an archive (default: the newest)")
    verify.add_argument("path", nargs="?", help="archive to check")
    extract = backup_sub.add_parser("extract", help="unpack an archive into a NEW or empty folder (never over live data)")
    extract.add_argument("target", type=Path, help="new or empty folder")
    extract.add_argument("path", nargs="?", help="archive (default: the newest)")
    restore = backup_sub.add_parser("restore", help="restore an archive as the state folder of an instance "
                                                    "(--to must be new or empty and not in use)")
    restore.add_argument("--to", type=Path, required=True, help="the future PA_STATE_DIR: missing or empty")
    restore.add_argument("--vault-to", dest="vault_to", type=Path, default=None,
                         help="also restore a separate vault folder of the archive here (missing or empty, "
                              "apart from --to, same disk)")
    restore.add_argument("--archive", dest="path", default=None, help="archive (default: the newest)")
    probe = backup_sub.add_parser("probe", help="restore test: unpack beside the archive, check, remove again")
    probe.add_argument("--archive", dest="path", default=None, help="archive to probe (default: the newest)")
    probe.add_argument("--max-age-h", type=float, default=30.0, help="fail if the archive is older (default 30)")

    watch = sub.add_parser("watch", help="outside watcher: health, sign of life, backup age; alerts on change")
    watch_sub = watch.add_subparsers(dest="watch_command", required=True)
    watch_check = watch_sub.add_parser("check", help="one round (run every 5 min from cron or a timer)")
    watch_check.add_argument("--alive-max-s", type=int, default=300, help="sign of life older than this is trouble")
    watch_check.add_argument("--backup-max-h", type=float, default=30.0, help="newest backup older than this is trouble")

    metrics = sub.add_parser("metrics", help="daily numbers of this instance: memory, CPU, disk, spend (never contents)")
    metrics.add_argument("--last", type=int, default=7, help="how many days to show (default 7, at most 400)")
    metrics.add_argument("--json", action="store_true", help="print JSON")

    feedback = sub.add_parser("feedback", help="notes people sent from the app (text is data, never executed)")
    feedback_sub = feedback.add_subparsers(dest="feedback_command", required=True)
    feedback_list = feedback_sub.add_parser("list", help="show the newest notes, oldest first")
    feedback_list.add_argument("--last", type=int, default=20, help="how many notes to show (default 20, at most 500)")
    feedback_list.add_argument("--json", action="store_true", help="print JSON")

    proactive = sub.add_parser("proactive", help="what the proactive agent decided (identifiers and numbers, never notice texts)")
    proactive_sub = proactive.add_subparsers(dest="proactive_command", required=True)
    proactive_status = proactive_sub.add_parser("status", help="settings, 24 h tally, pauses and the newest journal lines")
    proactive_status.add_argument("--last", type=int, default=20, help="how many journal lines to show (default 20, at most 200)")
    proactive_status.add_argument("--json", action="store_true", help="print JSON")

    devices = sub.add_parser("devices", help="device tokens for phone shortcuts (POST /chat, tailnet only)")
    devices_sub = devices.add_subparsers(dest="devices_command", required=True)
    devices_add = devices_sub.add_parser("add", help="create a token for a phone; shown once")
    devices_add.add_argument("name", help="lowercase letters, digits and dashes, e.g. iphone")
    devices_sub.add_parser("list", help="list the devices (never a token)")
    devices_revoke = devices_sub.add_parser("revoke", help="revoke a device token at once")
    devices_revoke.add_argument("name")

    update = sub.add_parser("update", help="update instances to a version tag: backup first, health check, way back "
                                           "(dry run unless --run)")
    update.add_argument("--tag", required=True, help="version tag like v1.2.3 (a branch is refused)")
    update.add_argument("--instances", type=Path, default=None, help="instance list file (default: $PA_UPDATE_INSTANCES)")
    update.add_argument("--only", default=None, help="only this instance of the list")
    update.add_argument("--run", action="store_true", help="really update (default: show the plan, change nothing)")
    update.add_argument("--wait-s", type=float, default=150.0, help="how long to wait for a fresh sign of life (default 150)")
    update.add_argument("--require-signed", action="store_true", help="refuse a tag without a valid git signature")

    web = sub.add_parser("web", help="accounts of the web app: setup link, reset, list")
    web_sub = web.add_subparsers(dest="web_command", required=True)
    for name, text in (("init", "create an account and print its one-time setup link (15 min)"),
                       ("reset", "clear password, authenticator and recovery codes; new setup link")):
        cmd = web_sub.add_parser(name, help=text)
        cmd.add_argument("user", help="login id: a-z, 0-9, - and _")
        if name == "init":  # a reset keeps the role of the account
            cmd.add_argument("--role", default="owner", choices=("owner", "office", "employee", "device"))
    web_sub.add_parser("users", help="list the accounts (never a secret)")

    mail = sub.add_parser("mail", help="the read-only mail reader (PA_MAIL_CONFIG)")
    mail_sub = mail.add_subparsers(dest="mail_command", required=True)
    mail_check = mail_sub.add_parser("check", help="check the mail config (names only; --connect logs in)")
    mail_check.add_argument("--connect", action="store_true",
                            help="log in to every account and check every folder (read-only)")
    mail_list = mail_sub.add_parser("list", help="counts, categories and the latest mails (read-only)")
    mail_list.add_argument("--refresh", action="store_true", help="check the mailboxes now")
    mail_search = mail_sub.add_parser("search", help="find sender or subject in the checked window (read-only)")
    mail_search.add_argument("text", nargs="+")
    mail_search.add_argument("--refresh", action="store_true", help="check the mailboxes first")
    mail_show = mail_sub.add_parser("show", help="one mail as plain text (read-only, never marked as read)")
    mail_show.add_argument("id")
    mail_sort = mail_sub.add_parser("sort", help="flag important mail, move automated mail to the sort folder "
                                                 "(needs PA_MAIL_SORT=on; --dry-run changes nothing)")
    mail_sort.add_argument("--dry-run", action="store_true", help="show what sorting would do")
    mail_sort.add_argument("--refresh", action="store_true", help="check the mailboxes first")
    mail_sort.add_argument("--backlog", action="store_true",
                           help="old INBOX mail (older than PA_MAIL_SORT_DAYS), one batch of 100 per run")
    mail_sort.add_argument("--restart", action="store_true",
                           help="with --backlog: forget where the backlog stands and start from the newest old mail")
    mail_sort.add_argument("--review", action="store_true",
                           help="list what lies in the sort folder (last PA_MAIL_SORT_DAYS days, read only)")
    mail_undo = mail_sub.add_parser("undo", help="undo a sort run: mails back to INBOX, flags off")
    mail_undo.add_argument("run", nargs="?", help="the run id from mail sort (default: the latest)")
    mail_send = mail_sub.add_parser("send", help="send the own draft for one mail after a level-3 approval "
                                                 "(one-time page: confirmation word and the send code from the "
                                                 "authenticator app; serve sends it, needs PA_MAIL_SEND=on "
                                                 "and the hardened worker)")
    mail_send.add_argument("id")
    mail_send.add_argument("--mark", choices=("sent", "draft"),
                           help="settle an open send after looking into your sent mail (sends nothing)")
    return parser


COMMANDS = {
    "serve": _cmd_serve,
    "escalate": _cmd_escalate,
    "status": _cmd_status,
    "simulate": _cmd_simulate,
    "chat": _cmd_chat,
    "vault": _cmd_vault,
    "plugins": _cmd_plugins,
    "brief": _cmd_brief,
    "hooks": _cmd_hooks,
    "telegram": _cmd_telegram,
    "safety": _cmd_safety,
    "modules": _cmd_modules,
    "mail": _cmd_mail,
    "backup": _cmd_backup,
    "watch": _cmd_watch,
    "metrics": _cmd_metrics,
    "feedback": _cmd_feedback,
    "proactive": _cmd_proactive,
    "audit": _cmd_audit,
    "devices": _cmd_devices,
    "web": _cmd_web,
    "update": None,  # runs in main() before the configuration is loaded: it must not depend on one instance's environment
}


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    from .telegram import install_redaction

    install_redaction()  # bot tokens never reach a log line, tracebacks included
    if args.command == "update":
        from .update import main as update_main

        return update_main(args.tag, args.instances, run=args.run, only=args.only, wait_s=max(1.0, min(args.wait_s, 1800.0)),
                           require_signed=args.require_signed)
    try:
        from .settings import load_config

        config = load_config()  # environment over the settings saved by the app (G2)
        install_redaction(config)
        return COMMANDS[args.command](config, args)
    except ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 2
