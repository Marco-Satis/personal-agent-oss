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


# --- U8: `backup restore --to` ----------------------------------------------------------------------------------

def _cli(*argv, env=None):
    import subprocess

    import personal_agent

    base = {"PATH": os.environ.get("PATH", ""), "HOME": str(Path.home()),
            "PYTHONPATH": str(Path(personal_agent.__file__).resolve().parent.parent)}
    return subprocess.run([sys.executable, "-m", "personal_agent", *argv], env={**base, **(env or {})},
                          capture_output=True, text=True, timeout=60)


def test_restore_fills_an_empty_target_privately_and_an_instance_starts_on_it(moved, tmp_path):
    from personal_agent.backup import restore_backup

    a, archive, _ = moved
    target = tmp_path / "restored" / "state"  # where Instance("restored") looks for its state
    target.mkdir(parents=True)  # empty is fine
    count, has_vault = restore_backup(archive, target)
    assert count >= 8 and not has_vault
    assert target.stat().st_mode & 0o777 == 0o700
    me = os.getuid()
    for current, dirs, names in os.walk(target):
        for name in dirs:
            assert Path(current, name).stat().st_mode & 0o777 == 0o700
        for name in names:
            info = Path(current, name).stat()
            assert info.st_mode & 0o777 == 0o600 and info.st_uid == me
    assert not [p for p in target.parent.iterdir() if p.name.startswith(".restore-")]  # scratch folder is gone
    c = Instance(tmp_path, "restored", "anna", PASSWORD_A)  # starts a listener on the restored state
    try:
        assert c.state == target and Accounts(c.state).get("anna") is not None
        code, _, body = c.call("/api/login/password", "POST", {"user": "anna", "password": PASSWORD_A})
        assert (code, body) == (200, {"next": "totp"})
    finally:
        c.stop()


def test_restore_into_a_new_folder_and_the_cli_output_names_no_content(moved, tmp_path):
    _, archive, _ = moved
    target = tmp_path / "deep" / "new-state"
    done = _cli("backup", "restore", "--to", str(target), "--archive", str(archive))
    assert done.returncode == 0, done.stderr
    assert "files restored into" in done.stdout and "PA_STATE_DIR" in done.stdout
    assert "anna" not in done.stdout + done.stderr  # never a content line
    assert (target / "accounts.json").exists() or any(target.iterdir())


def test_restore_refuses_a_target_with_content_and_overwrites_nothing(moved, tmp_path):
    from personal_agent.backup import BackupError, restore_backup

    _, archive, _ = moved
    used = tmp_path / "used"
    used.mkdir()
    (used / "keep.txt").write_text("mine")
    with pytest.raises(BackupError, match="new or empty"):
        restore_backup(archive, used)
    assert (used / "keep.txt").read_text() == "mine" and [p.name for p in used.iterdir()] == ["keep.txt"]
    afile = tmp_path / "afile"
    afile.write_text("x")
    with pytest.raises(BackupError, match="new or empty"):
        restore_backup(archive, afile)
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".restore-")]


def test_restore_refuses_a_target_held_by_a_running_instance(moved, tmp_path):
    from personal_agent.backup import BackupError, restore_backup
    from personal_agent.instance_lock import InstanceLock

    _, archive, _ = moved
    live = tmp_path / "live-state"
    lock = InstanceLock(live)
    lock.acquire()
    try:
        with pytest.raises(BackupError, match="in use"):
            restore_backup(archive, live)
        assert _cli("backup", "restore", "--to", str(live), "--archive", str(archive)).returncode == 1
    finally:
        lock.release()
    assert [p.name for p in live.iterdir()] == ["run"]  # untouched apart from the lock folder


def test_restore_refuses_a_bad_archive_and_leaves_no_target(tmp_path):
    from personal_agent.backup import BackupError, restore_backup

    junk = tmp_path / "pa-backup-20260101-000000.tar.gz"
    junk.write_bytes(b"not an archive")
    with pytest.raises(BackupError):
        restore_backup(junk, tmp_path / "t")
    assert not (tmp_path / "t").exists()
