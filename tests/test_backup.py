"""B10: backups of state and vault (backup.py, `personal-agent backup`)."""

import io
import os
import socket
import stat
import tarfile
import time
from pathlib import Path

import pytest

from personal_agent.backup import BackupError, create_backup, list_backups, verify_backup
from personal_agent.cli import main

NOW = time.mktime((2026, 11, 14, 9, 0, 0, 0, 0, -1))


def fill(state, vault=None):
    (state / "wiki").mkdir(parents=True)
    (state / "escalation.json").write_text("{}")
    (state / "wiki" / "note.md").write_text("hello")
    (state / "run").mkdir()
    (state / "run" / "worker.pipe").write_text("x")
    (state / "mail.lock").write_text("")
    (state / "x.json.tmp").write_text("")
    (state / "claude-config").mkdir()
    (state / "claude-config" / ".credentials.json").write_text("secret-login")  # pragma: allowlist secret
    (state / "link").symlink_to("/etc/hostname")
    if vault is not None:
        vault.mkdir()
        (vault / "heute.md").write_text("# heute")


def names(path):
    with tarfile.open(path) as tar:
        return sorted(tar.getnames())


def test_backup_packs_state_and_outside_vault_without_secrets_and_runtime_files(tmp_path):
    state, vault = tmp_path / "state", tmp_path / "vault"
    fill(state, vault)
    result = create_backup(state, vault, now=NOW)
    assert result.path.name == "pa-backup-20261114-090000.tar.gz"
    assert names(result.path) == ["state", "state/escalation.json", "state/wiki", "state/wiki/note.md",
                                  "vault", "vault/heute.md"]
    assert stat.S_IMODE(os.stat(result.path).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(result.path.parent).st_mode) == 0o700
    assert result.files == 3
    check = verify_backup(result.path)
    assert check.ok and check.files == 3 and check.roots == ("state", "vault")
    with tarfile.open(result.path) as tar:
        assert all(m.uid == 0 and m.uname == "" for m in tar)


def test_vault_inside_state_is_not_packed_twice_and_backups_are_not_nested(tmp_path):
    state = tmp_path / "state"
    fill(state)
    (state / "vault").mkdir()
    (state / "vault" / "heute.md").write_text("x")
    first = create_backup(state, state / "vault", now=NOW)
    second = create_backup(state, state / "vault", now=NOW + 1)
    assert "state/vault/heute.md" in names(second.path)
    assert not any(n.startswith(("vault", "state/backups")) for n in names(second.path))
    assert list_backups(first.path.parent) == [first.path, second.path]


def test_rotation_keeps_the_newest_and_only_touches_own_archives(tmp_path):
    state = tmp_path / "state"
    fill(state)
    other = state / "backups" / "keep-me.tar.gz"
    other.parent.mkdir(mode=0o700)
    other.write_text("not ours")
    for i in range(4):
        result = create_backup(state, tmp_path / "none", keep=2, now=NOW + i)
    assert [p.name for p in list_backups(state / "backups")] == ["pa-backup-20261114-090002.tar.gz",
                                                                  "pa-backup-20261114-090003.tar.gz"]
    assert result.removed == ("pa-backup-20261114-090001.tar.gz",)
    assert other.exists()


def test_same_second_does_not_overwrite_and_leaves_no_temp_file(tmp_path):
    state = tmp_path / "state"
    fill(state)
    create_backup(state, tmp_path / "none", now=NOW)
    with pytest.raises(BackupError):
        create_backup(state, tmp_path / "none", now=NOW)
    assert not [p for p in (state / "backups").iterdir() if p.name.endswith(".tmp")]


def test_missing_state_dir_is_an_error(tmp_path):
    with pytest.raises(BackupError):
        create_backup(tmp_path / "nope", tmp_path / "vault")


def _archive(path, members):
    with tarfile.open(path, "w:gz") as tar:
        for name, kind in members:
            info = tarfile.TarInfo(name)
            if kind == "file":
                info.size = 2
                tar.addfile(info, io.BytesIO(b"ok"))
            elif kind == "link":
                info.type, info.linkname = tarfile.SYMTYPE, "/etc/passwd"
                tar.addfile(info)


def test_verify_flags_foreign_paths_links_and_broken_archives(tmp_path):
    bad = tmp_path / "bad.tar.gz"
    _archive(bad, [("state/a", "file"), ("../evil", "file"), ("/abs", "file"), ("state/l", "link")])
    check = verify_backup(bad)
    assert not check.ok and len(check.problems) == 3
    empty = tmp_path / "empty.tar.gz"
    _archive(empty, [("vault/a", "file")])
    assert verify_backup(empty).problems == ("the archive holds no state directory",)
    broken = tmp_path / "broken.tar.gz"
    broken.write_bytes(b"\x1f\x8b not really gzip")
    assert not verify_backup(broken).ok


def test_cli_create_list_verify(tmp_path, monkeypatch, capsys):
    state = tmp_path / "state"
    fill(state)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PA_STATE_DIR", str(state))
    monkeypatch.delenv("PA_VAULT_DIR", raising=False)
    assert main(["backup", "create", "--keep", "3"]) == 0
    out = capsys.readouterr().out
    assert "check: ok" in out and "not in the backup" in out
    assert main(["backup", "list"]) == 0
    assert "pa-backup-" in capsys.readouterr().out
    assert main(["backup", "verify"]) == 0
    assert "ok" in capsys.readouterr().out


def test_sockets_are_skipped(tmp_path):
    state = tmp_path / "state"
    fill(state)
    sock = socket.socket(socket.AF_UNIX)
    path = state / "s.sock"
    if len(str(path)) > 100:
        pytest.skip("path too long for a unix socket")
    sock.bind(str(path))
    try:
        result = create_backup(state, tmp_path / "none", now=NOW)
    finally:
        sock.close()
    assert "state/s.sock" not in names(result.path)


def _tree(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file() and not p.is_symlink()}


def test_restore_probe_gives_back_every_packed_file_byte_for_byte(tmp_path):
    from personal_agent.backup import extract_backup

    state, vault = tmp_path / "state", tmp_path / "vault"
    fill(state, vault)
    (state / "big.bin").write_bytes(os.urandom(300_000))
    result = create_backup(state, vault, now=NOW)
    restored = tmp_path / "restored"
    assert extract_backup(result.path, restored) == result.files == 4
    expected = {k: v for k, v in _tree(state).items()
                if not k.startswith(("run/", "claude-config/", "backups/")) and not k.endswith((".lock", ".tmp"))}
    assert _tree(restored / "state") == expected
    assert _tree(restored / "vault") == _tree(vault)
    assert stat.S_IMODE(os.stat(restored / "state" / "big.bin").st_mode) == 0o600


def test_extract_never_writes_into_a_used_folder_or_from_a_bad_archive(tmp_path):
    from personal_agent.backup import extract_backup

    state = tmp_path / "state"
    fill(state)
    result = create_backup(state, tmp_path / "none", now=NOW)
    with pytest.raises(BackupError):
        extract_backup(result.path, state)  # live data
    bad = tmp_path / "bad.tar.gz"
    _archive(bad, [("state/a", "file"), ("../evil", "file")])
    with pytest.raises(BackupError):
        extract_backup(bad, tmp_path / "new")
    assert not (tmp_path / "evil").exists() and not (tmp_path / "new").exists()


def test_cli_extract(tmp_path, monkeypatch, capsys):
    state = tmp_path / "state"
    fill(state)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PA_STATE_DIR", str(state))
    assert main(["backup", "create"]) == 0
    capsys.readouterr()
    assert main(["backup", "extract", str(tmp_path / "copy")]) == 0
    assert "unpacked" in capsys.readouterr().out and (tmp_path / "copy" / "state" / "wiki" / "note.md").exists()
    assert main(["backup", "extract", str(tmp_path / "copy")]) == 1  # not empty any more


# --- restore with a separate vault (C4-22) -------------------------------------------------------------

def _separate(tmp_path):
    """An archive of a state folder and a vault kept apart from it; returns (archive, workdir for the targets)."""
    state, vault = tmp_path / "old-state", tmp_path / "old-vault"
    fill(state, vault)
    (vault / "notes").mkdir()
    (vault / "notes" / "idea.md").write_text("an idea")
    result = create_backup(state, vault, now=NOW)
    assert verify_backup(result.path).roots == ("state", "vault")
    return result.path, tmp_path / "new"


def test_restore_with_vault_to_brings_the_separate_vault_back_privately(tmp_path):
    from personal_agent.backup import restore_backup

    archive, work = _separate(tmp_path)
    count, left_behind = restore_backup(archive, work / "state", work / "vault")
    assert not left_behind and count == 4  # two state files, two vault files
    assert (work / "state" / "wiki" / "note.md").read_text() == "hello"
    assert (work / "vault" / "heute.md").read_text() == "# heute"
    assert (work / "vault" / "notes" / "idea.md").read_text() == "an idea"
    me = os.getuid()
    for root in (work / "state", work / "vault"):
        assert stat.S_IMODE(root.stat().st_mode) == 0o700
        for current, dirs, files in os.walk(root):
            assert all(stat.S_IMODE(Path(current, d).stat().st_mode) == 0o700 for d in dirs)
            for name in files:
                info = Path(current, name).stat()
                assert stat.S_IMODE(info.st_mode) == 0o600 and info.st_uid == me
    assert not [p for p in work.iterdir() if p.name.startswith(".restore-")]  # scratch folder is gone


def test_restore_without_vault_to_says_the_vault_was_left_behind(tmp_path):
    from personal_agent.backup import restore_backup

    archive, work = _separate(tmp_path)
    count, left_behind = restore_backup(archive, work / "state")
    assert left_behind and count == 2
    assert not (work / "vault").exists()
    assert [p.name for p in work.iterdir()] == ["state"]  # the vault does not linger in a scratch folder either


def test_restore_judges_the_vault_target_before_it_unpacks_anything(tmp_path):
    from personal_agent.backup import restore_backup

    archive, work = _separate(tmp_path)
    used = work / "vault"
    used.mkdir(parents=True)
    (used / "keep.txt").write_text("mine")
    with pytest.raises(BackupError, match="vault target folder must be new or empty"):
        restore_backup(archive, work / "state", used)
    assert not (work / "state").exists() and [p.name for p in used.iterdir()] == ["keep.txt"]
    assert not [p for p in work.iterdir() if p.name.startswith(".restore-")]
    link = work / "link"
    link.symlink_to(tmp_path)
    with pytest.raises(BackupError, match="new or empty"):
        restore_backup(archive, work / "state", link)
    assert not (work / "state").exists()


def test_restore_refuses_a_vault_target_inside_or_around_the_state_folder(tmp_path):
    from personal_agent.backup import restore_backup

    archive, work = _separate(tmp_path)
    state = work / "state"
    for vault_to in (state, state / "vault", work):
        with pytest.raises(BackupError, match="apart from the state folder"):
            restore_backup(archive, state, vault_to)
    assert not state.exists() and not (state / "vault").exists()


def test_restore_with_vault_to_needs_a_separate_vault_in_the_archive(tmp_path):
    from personal_agent.backup import restore_backup

    state = tmp_path / "old-state"
    fill(state)
    archive = create_backup(state, tmp_path / "no-vault", now=NOW).path
    with pytest.raises(BackupError, match="no separate vault"):
        restore_backup(archive, tmp_path / "new" / "state", tmp_path / "new" / "vault")
    assert not (tmp_path / "new" / "state").exists()


def test_cli_restore_with_vault_to(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PA_STATE_DIR", str(tmp_path / "unrelated-state"))
    monkeypatch.delenv("PA_VAULT_DIR", raising=False)
    archive, work = _separate(tmp_path)
    assert main(["backup", "restore", "--to", str(work / "state"), "--vault-to", str(work / "vault"),
                 "--archive", str(archive)]) == 0
    out = capsys.readouterr().out
    assert "vault folder was restored" in out and "PA_VAULT_DIR" in out and "not restored" not in out
    assert (work / "vault" / "heute.md").exists()
    other = tmp_path / "other"
    assert main(["backup", "restore", "--to", str(other / "state"), "--archive", str(archive)]) == 0
    assert "--vault-to" in capsys.readouterr().out and not (other / "vault").exists()


# --- restore probe (AOS-PA-06) -------------------------------------------------------------------------

import json  # noqa: E402
import sqlite3  # noqa: E402

from personal_agent.backup import probe_backup, read_probe, record_probe  # noqa: E402


def _state_with_db(state):
    fill(state)
    (state / "web").mkdir()
    (state / "web" / "users.json").write_text(json.dumps({"users": {}}))
    conn = sqlite3.connect(state / "focus.db")
    conn.execute("create table t (x)")
    conn.execute("insert into t values (1)")
    conn.commit()
    conn.close()


def test_probe_of_a_fresh_archive_checks_everything_and_leaves_nothing(tmp_path):
    state = tmp_path / "state"
    _state_with_db(state)
    result = create_backup(state, tmp_path / "none", now=NOW)
    probe = probe_backup(result.path, now=NOW + 3600)
    assert probe.ok, probe.problems
    assert probe.files == result.files and probe.databases == 1 and probe.json_files == 2  # escalation + users
    assert round(probe.age_h) == 1
    assert [p.name for p in result.path.parent.iterdir() if p.name.startswith(".probe-")] == []


def test_probe_fails_an_old_archive(tmp_path):
    state = tmp_path / "state"
    fill(state)
    result = create_backup(state, tmp_path / "none", now=NOW)
    probe = probe_backup(result.path, now=NOW + 31 * 3600)
    assert not probe.ok and "31 h old" in probe.problems[0]
    assert probe_backup(result.path, now=NOW + 31 * 3600, max_age_h=48).ok


def test_probe_fails_a_broken_archive_and_names_damaged_files_without_contents(tmp_path):
    broken = tmp_path / "pa-backup-20261114-090000.tar.gz"
    broken.write_bytes(b"\x1f\x8b not really gzip")
    assert not probe_backup(broken, now=NOW).ok
    bad = tmp_path / "bad.tar.gz"
    with tarfile.open(bad, "w:gz") as tar:
        for name, data in (("state/users.json", b'{"secret": '), ("state/focus.db", b"not a database at all"),
                           ("state/claude-config/.credentials.json", b"{}")):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    os.utime(bad, (NOW, NOW))
    probe = probe_backup(bad, now=NOW)
    text = " ".join(probe.problems)
    assert not probe.ok and "state/users.json" in text and "state/focus.db" in text and "claude-config" in text
    assert "secret" not in text
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".probe-")] == []


def test_probe_removes_stale_scratch_folders(tmp_path):
    state = tmp_path / "state"
    fill(state)
    result = create_backup(state, tmp_path / "none", now=NOW)
    stale = result.path.parent / ".probe-old"
    stale.mkdir()
    (stale / "left.json").write_text("{}")
    os.utime(stale, (NOW - 7200, NOW - 7200))
    assert probe_backup(result.path, now=NOW).ok and not stale.exists()


def test_probe_record_is_private_and_readable(tmp_path):
    record_probe(tmp_path, None, now=NOW, reason="no backup found")
    assert read_probe(tmp_path) == {"version": 1, "time": round(NOW), "archive": None, "ok": False,
                                    "problems": ["no backup found"]}
    assert stat.S_IMODE(os.stat(tmp_path / "probe.json").st_mode) == 0o600
    (tmp_path / "probe.json").write_text("{broken")
    assert read_probe(tmp_path) is None


def test_probe_record_is_flushed_and_leaves_no_fixed_temp_file(tmp_path, monkeypatch):
    """O-16: probe.json goes through the shared writer (unique temp name, fsync), not a fixed .tmp name."""
    synced = []
    real_fsync = os.fsync
    monkeypatch.setattr(os, "fsync", lambda fd: (synced.append(fd), real_fsync(fd))[1])
    assert record_probe(tmp_path, None, now=NOW, reason="no backup found") is True
    assert len(synced) == 1
    assert sorted(p.name for p in tmp_path.iterdir()) == ["probe.json"]
    assert not (tmp_path / ".probe.json.tmp").exists()


def test_probe_record_reports_a_failed_write_instead_of_raising(tmp_path, monkeypatch):
    assert record_probe(tmp_path, None, now=NOW, reason="first") is True
    first = read_probe(tmp_path)

    def broken(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(os, "fsync", broken)
    assert record_probe(tmp_path, None, now=NOW + 60, reason="second") is False
    assert read_probe(tmp_path) == first  # the older record stays, no half-written file
    assert sorted(p.name for p in tmp_path.iterdir()) == ["probe.json"]
    blocker = tmp_path / "blocker"
    blocker.write_text("x")
    assert record_probe(blocker / "backups", None, now=NOW) is False  # the folder cannot be created


def test_cli_probe_notes_a_probe_result_that_could_not_be_recorded(tmp_path, monkeypatch, capsys):
    state = tmp_path / "state"
    _state_with_db(state)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PA_STATE_DIR", str(state))
    monkeypatch.delenv("PA_VAULT_DIR", raising=False)
    assert main(["backup", "create"]) == 0
    capsys.readouterr()
    monkeypatch.setattr("personal_agent.backup.record_probe", lambda *a, **k: False)
    assert main(["backup", "probe"]) == 0  # the probe itself passed; only the record is missing
    captured = capsys.readouterr()
    assert captured.out.startswith("probe ok: pa-backup-")
    assert "the probe result could not be recorded" in captured.err


def test_cli_probe(tmp_path, monkeypatch, capsys):
    state = tmp_path / "state"
    _state_with_db(state)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PA_STATE_DIR", str(state))
    monkeypatch.delenv("PA_VAULT_DIR", raising=False)
    assert main(["backup", "probe"]) == 1  # nothing to probe yet
    assert read_probe(state / "backups")["ok"] is False
    capsys.readouterr()
    assert main(["backup", "create"]) == 0
    capsys.readouterr()
    assert main(["backup", "probe"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("probe ok: pa-backup-") and "1 databases" in out
    assert read_probe(state / "backups")["ok"] is True
    newest = list_backups(state / "backups")[-1]
    newest.write_bytes(b"\x1f\x8b broken")
    assert main(["backup", "probe", "--archive", str(newest)]) == 1
    assert "probe FAILED" in capsys.readouterr().out and read_probe(state / "backups")["ok"] is False
