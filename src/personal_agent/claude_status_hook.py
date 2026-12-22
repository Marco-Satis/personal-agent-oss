#!/usr/bin/env python3
"""Claude Code hook: report the session state to the personal agent.

Writes one small JSON file per session into the status directory
(PA_STATUS_DIR, default ~/.local/state/personal-agent/sessions). The agent only
reads these files. The hook never blocks Claude Code: it always exits 0.

Register it for the events UserPromptSubmit, PreToolUse, PostToolUse (ends
"waiting" once a permission was granted), Notification, Stop, StopFailure (a turn
ended by an API error) and SessionEnd. `personal-agent hooks snippet` prints the
settings snippet; it never edits a settings file itself.

Standard library only and no package imports, so it runs with `python3 -I -S`.
A copy ships inside the package (personal_agent/claude_status_hook.py); both
files are kept byte-identical.
"""

import json
import os
import sys
import tempfile
import time
from pathlib import Path

STATE_BY_EVENT = {
    "UserPromptSubmit": "working",
    "PreToolUse": "working",
    "PostToolUse": "working",
    "Notification": "waiting",
    "Stop": "idle",
    "StopFailure": "error",
}
# Notifications that only inform: nobody has to act, so the state stays as it is. Every other type, also an unknown
# one or none at all (older Claude Code), counts as waiting.
INFO_NOTIFICATIONS = frozenset({
    "auth_success", "auth_storage_failure", "elicitation_complete", "elicitation_response", "agent_completed",
    "quota_auto_resume_fired", "plugin_notification",
})
ERROR_SUMMARY = "the turn ended with an API error"


def status_dir() -> Path:
    configured = os.environ.get("PA_STATUS_DIR")
    if configured:
        return Path(configured).expanduser()
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "personal-agent" / "sessions"


def main() -> None:
    data = json.load(sys.stdin)
    session_id = "".join(c for c in str(data.get("session_id", "")) if c.isalnum() or c == "-")[:64]
    if not session_id:
        return
    event = data.get("hook_event_name", "")
    target = status_dir() / f"{session_id}.json"

    if event == "SessionEnd":
        target.unlink(missing_ok=True)
        return
    state = STATE_BY_EVENT.get(event)
    if state is None:
        return
    if event == "Notification" and str(data.get("notification_type")) in INFO_NOTIFICATIONS:
        return

    now = time.time()
    since = now
    try:
        previous = json.loads(target.read_text(encoding="utf-8"))
        if previous.get("state") == state:
            since = float(previous.get("since", now))
    except (OSError, ValueError, TypeError, AttributeError):
        pass

    summary = ""
    if state == "waiting":
        summary = str(data.get("message", ""))[:200]
    elif state == "error":
        summary = ERROR_SUMMARY
    record = {
        "session_id": session_id,
        "project": Path(str(data.get("cwd", ""))).name or "unknown",
        "state": state,
        "summary": summary,
        "since": since,
        "updated_at": now,
    }
    target.parent.mkdir(parents=True, exist_ok=True)
    # A unique temp name: parallel PreToolUse hooks of one session must not share it (audit F15).
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix="." + target.stem + "-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(record))
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


if __name__ == "__main__":
    try:
        main()
    except Exception:  # a status hook must never break the session
        pass
    sys.exit(0)
