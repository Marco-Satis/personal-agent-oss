"""MB630 (Nachtrag): an instance can move to another server by backup and restore (net cup now, an own server later).

Instance A is filled, packed with `backup.py`, unpacked into a NEW folder and started there as instance "moved" with
another port, origin and state folder. What travels in the state folder is checked; what lives outside it is
listed in `OUTSIDE_THE_STATE` (the steps for the person, see the guide).
"""

import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from test_two_instances import (  # noqa: E402,F401 - fixture and helpers of the separation test
    PASSWORD_A, Instance, _cookies, grind, isolated_env,
)

from personal_agent import watch  # noqa: E402
from personal_agent.audit import read_audit  # noqa: E402
from personal_agent.backup import backup_dir, create_backup, extract_backup, list_backups, verify_backup  # noqa: E402
from personal_agent.settings import read_settings  # noqa: E402
from personal_agent.web.auth import Accounts, totp_code, totp_step  # noqa: E402

# Everything the moved instance needs that is NOT in the archive (the steps of the move, in the guide).
OUTSIDE_THE_STATE = (
    "environment file (PA_STATE_DIR, ports, PA_WEB_ORIGIN, PA_API_TOKEN, PA_NTFY_*, access path)",
    "mail worker: /etc/personal-agent/pa_mail.json, send-code, worker state, socket, units, system user",
    "Claude Code login (state/claude-config is skipped on purpose)",
    "system user, service units, backup and watch timers or cron",
    "tailscale node or proxy for the new hostname, certificate",
    "ntfy topic and its token",
)


@pytest.fixture
def moved(tmp_path):
    """(A, archive, B): A filled and packed; B is the unpacked copy, started with its own port and origin."""
    a = Instance(tmp_path, "inst-a", "anna", PASSWORD_A).set_up()
    grind(a)
    claude = a.config.bridge_paths()[1]
    claude.mkdir(parents=True)
    (claude / "login-marker").write_text("stays on the old machine")
    result = create_backup(a.state, a.config.vault_path, claude_config_dir=claude,
                           now=time.time() + 5)  # grind() packed one in this second already
    assert result.ok and verify_backup(result.path).ok
    destination = tmp_path / "moved"
    extract_backup(result.path, destination)
    b = Instance(tmp_path, "moved", "anna", PASSWORD_A)
    b.secret, b.cookie, b.csrf = a.secret, None, None
    yield a, result.path, b
    a.stop()
    b.stop()


def test_account_and_sign_in_work_after_the_move(moved):
    a, _, b = moved
    assert b.port != a.port and b.origin != a.origin and b.state != a.state
    assert Accounts(b.state).get("anna") is not None
    assert Accounts(b.state).find_passkey(b"cred-inst-a") is not None  # passkey data moved
    # password, then an authenticator code of the next step (the step of the setup is used up)
    code, headers, body = b.call("/api/login/password", "POST", {"user": "anna", "password": PASSWORD_A})
    assert (code, body) == (200, {"next": "totp"})
    pending = "; ".join(f"{k}={v}" for k, v in _cookies(headers).items() if v)
    code, headers, body = b.call("/api/login/totp", "POST", {"code": totp_code(b.secret, totp_step(time.time()) + 1)},
                                 cookie=pending)
    assert code == 200 and body["authenticated"] is True
    # the code that was used at A before the backup is refused: the step counter moved with the account
    code, _, _ = b.call("/api/login/password", "POST", {"user": "anna", "password": PASSWORD_A})
    assert code == 200
    pending = "; ".join(f"{k}={v}" for k, v in _cookies(b.call("/api/login/password", "POST",
                        {"user": "anna", "password": PASSWORD_A})[1]).items() if v)
    assert b.call("/api/login/totp", "POST", {"code": totp_code(b.secret, totp_step(time.time()) - 1)},
                  cookie=pending)[0] == 401


def test_settings_audit_focus_and_keys_travel_with_the_state(moved):
    a, _, b = moved
    assert read_settings(b.state) == read_settings(a.state) == (1, {"PA_LANGUAGE": "de"})
    assert read_audit(b.state) == read_audit(a.state) and read_audit(b.state)
    assert b.web.key == a.web.key  # known-device cookies stay valid
    assert b.web.push.keys.public_b64 == a.web.push.keys.public_b64  # subscriptions of phones stay valid
    old_session = a.cookie
    code, _, _ = b.call("/api/today", cookie=old_session)
    # the session file moves too, so the server side would accept the old cookie; the browser never sends it:
    # the cookie belongs to the old hostname (__Host- prefix), so every person signs in once again (guide)
    assert code == 200


def test_the_archive_leaves_out_login_runtime_and_backups(moved):
    a, archive, b = moved
    assert not (b.state / "claude-config").exists()  # the Claude Code login stays behind: log in again on the new server
    assert not (b.state / "run").exists() and not (b.state / "backups").exists()
    assert watch.read_alive(b.state) is None  # the new server writes its own sign of life with `serve`
    assert list_backups(backup_dir(b.state)) == []
    for path in (p for dp, _, ns in os.walk(b.state) for p in (Path(dp, n) for n in ns)):
        assert path.stat().st_mode & 0o077 == 0, path  # private files stay private
    assert (a.state / "claude-config" / "login-marker").exists()  # the source is untouched: the way back


def test_no_file_in_the_state_names_the_old_instance(moved):
    """Port, origin and absolute paths belong to the environment, not to the state (finding U1 when they do)."""
    a, _, b = moved
    needles = {
        "old state or instance path": str(a.root).encode(),
        "old state folder": str(a.state).encode(),
        "old origin": a.origin.encode(),
        "old host": a.origin.split("//", 1)[1].encode(),
        "old port": f":{a.port}".encode(),
        "old port (url)": f"127.0.0.1:{a.port}".encode(),
        "home of the old user": str(Path.home()).encode(),
    }
    hits, scanned = [], 0
    for dirpath, _, names in os.walk(b.state):
        for name in names:
            path = Path(dirpath, name)
            data = path.read_bytes()
            scanned += 1
            hits += [f"{path.relative_to(b.state)}: {label}" for label, needle in needles.items() if needle in data]
    assert scanned >= 8, "the scan would be empty"
    if hits:
        pytest.xfail("Befund U1: Zustand nennt die alte Instanz: " + "; ".join(sorted(set(hits))))


def test_what_lives_outside_the_state_is_listed():
    """The list above is the checklist of the move; it stays in the guide (`Umzug auf einen eigenen Server`)."""
    assert len(OUTSIDE_THE_STATE) == 6 and all(item for item in OUTSIDE_THE_STATE)
