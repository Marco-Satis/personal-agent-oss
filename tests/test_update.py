"""U1: central update of instances. Real git on temporary folders (a local folder is the "origin", no network),
fake systemctl, fake or real backup child, fake clock. No real unit is ever touched."""

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from personal_agent import update as upd
from personal_agent.update import Entry, UpdateError, Updater, parse_instances, read_env_file

ROOT = Path(__file__).resolve().parent.parent
GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.org", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@example.org", "PATH": os.environ["PATH"], "HOME": os.environ.get("HOME", "/tmp"),
           "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"}


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], env=GIT_ENV, capture_output=True, text=True, check=True).stdout.strip()


def make_checkout(base: Path, name: str = "a") -> tuple[Path, Path]:
    """origin with tags v0.1.0 and v0.2.0 plus a clone sitting on branch main at v0.1.0."""
    origin = base / f"origin-{name}"
    origin.mkdir()
    git(origin, "init", "-q", "-b", "main")
    (origin / "f.txt").write_text("one")
    git(origin, "add", "f.txt")
    git(origin, "commit", "-q", "-m", "one")
    git(origin, "tag", "v0.1.0")
    clone = base / f"repo-{name}"
    subprocess.run(["git", "clone", "-q", str(origin), str(clone)], env=GIT_ENV, check=True)
    (origin / "f.txt").write_text("two")
    git(origin, "commit", "-q", "-am", "two")
    git(origin, "tag", "v0.2.0")
    return origin, clone


class World:
    """Fake clock, fake systemctl, real git, backup child either fake or real."""

    def __init__(self, tmp: Path, *, serve_ok: bool = True, backup_ok: bool = True, real_backup: bool = False) -> None:
        self.now = 1_800_000_000.0
        self.calls: list[str] = []
        self.serve_ok, self.backup_ok, self.real_backup = serve_ok, backup_ok, real_backup
        self.restarts = 0
        self.old_schema: int | None = None  # what the old code answers when asked how many focus.db migrations it knows
        self.entry_by_unit: dict[str, Entry] = {}

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds

    def runner(self, argv, env, timeout):  # noqa: ANN001
        argv = list(argv)
        if argv[0] == "git":
            self.calls.append("git " + " ".join(argv[3:]))
            done = subprocess.run(argv, env=GIT_ENV, capture_output=True, text=True)
            return done.returncode, done.stdout + done.stderr
        if argv[0] == "systemctl":
            verb, unit = argv[2], argv[-1]
            self.calls.append(f"systemctl {verb}")
            if verb == "restart":
                self.restarts += 1
                entry = self.entry_by_unit[unit]
                if self.serve_ok:
                    describe = git(entry.repo, "describe", "--tags", "--always")
                    run = entry.state / "run"
                    run.mkdir(exist_ok=True)
                    (run / "alive.json").write_text(json.dumps({"version": 1, "time": int(self.now) + 1, "pid": 1,
                                                                "agent": "0.1.0", "build": describe}))
            return 0, ""
        if argv[1] == "-c":  # the schema probe run by the code that is checked out
            self.calls.append("schema-probe")
            return (1, "no answer") if self.old_schema is None else (0, f"{self.old_schema}\n")
        assert argv[1:4] == ["-m", "personal_agent", "backup"]
        self.calls.append("backup")
        if self.real_backup:
            env = dict(env, PYTHONPATH=str(ROOT / "src"))
            done = subprocess.run(argv, env=env, capture_output=True, text=True)
            return done.returncode, done.stdout + done.stderr
        if not self.backup_ok:
            return 1, "backup failed: disk full"
        archive = Path(env["PA_STATE_DIR"]) / "backups" / "pa-backup-20261215-120000.tar.gz"
        archive.parent.mkdir(exist_ok=True)
        archive.write_bytes(b"x")
        return 0, f"backup: {archive} (3 files, 1 KB)\ncheck: ok\n"

    def updater(self, tag: str = "v0.2.0", **kw) -> tuple[Updater, list[str]]:
        out: list[str] = []
        return Updater(tag, runner=self.runner, clock=self.clock, sleep=self.sleep, write=out.append, **kw), out


def entry_for(tmp: Path, world: World, name: str = "a") -> tuple[Entry, Path]:
    origin, repo = make_checkout(tmp, name)
    state = tmp / f"state-{name}"
    state.mkdir(mode=0o700)
    entry = Entry(name, state, repo, f"personal-agent-serve-{name}.service")
    world.entry_by_unit[entry.unit] = entry
    return entry, origin


def test_parse_instances_reads_quoted_lines_and_refuses_bad_ones():
    text = "# trial first\nmarco state=/srv/m/state repo=/srv/m/repo\nstudio state='/srv/a b/state' repo=/srv/ma unit=x@1.service env=/srv/ma.env\n"
    one, two = parse_instances(text)
    assert one.unit == "personal-agent-serve-marco.service" and one.env_file is None
    assert two.state == Path("/srv/a b/state") and two.unit == "x@1.service" and two.env_file == Path("/srv/ma.env")
    for bad in ("", "x state=/a", "X state=/a repo=/b", "x state=a repo=/b", "x state=/a repo=/b color=red",
                "x state=/a repo=/b state=/c", "x state=/a repo=/b unit=evil;rm",
                "a state=/a repo=/r\nb state=/b repo=/r", "a state=/a repo=/r\na state=/b repo=/s"):
        with pytest.raises(UpdateError):
            parse_instances(bad)


def test_env_file_values_reach_the_backup_child_only(tmp_path):
    path = tmp_path / "instance-env"
    path.write_text("# c\nPA_VAULT_DIR='/v'\nexport PA_X=1\nbad line\nlower=1\n")
    assert read_env_file(path) == {"PA_VAULT_DIR": "/v", "PA_X": "1"}


@pytest.mark.parametrize("tag", ["main", "v1", "v1.2", "1.2.3", "v1.2.3-rc1", "v1.2.3;x", "HEAD", "refs/tags/v1.2.3"])
def test_only_version_tags_are_accepted(tag):
    with pytest.raises(UpdateError):
        Updater(tag)


def test_dry_run_changes_and_fetches_nothing(tmp_path):
    world = World(tmp_path)
    entry, _ = entry_for(tmp_path, world)
    before = git(entry.repo, "rev-parse", "HEAD")
    updater, out = world.updater()
    assert updater.update_all([entry]) is True
    assert git(entry.repo, "rev-parse", "HEAD") == before
    assert not any(c.startswith(("backup", "systemctl restart", "git fetch", "git checkout")) for c in world.calls)
    assert any("plan:" in line for line in out) and any("not present locally" in line for line in out)
    assert not (entry.state / "backups").exists()


def test_update_backs_up_first_then_moves_to_the_tag_and_waits_for_the_new_build(tmp_path):
    world = World(tmp_path)
    entry, origin = entry_for(tmp_path, world)
    updater, out = world.updater(run=True)
    assert updater.update_all([entry]) is True
    assert git(entry.repo, "rev-parse", "HEAD") == git(origin, "rev-parse", "v0.2.0^{commit}")
    order = [c.split()[0] + " " + c.split()[1] if c.startswith("git") else c for c in world.calls]
    assert order.index("backup") < order.index("git fetch") < order.index("git checkout") < order.index("systemctl restart")
    assert "  -> updated" in out and world.restarts == 1


def test_a_failed_backup_stops_before_anything_changes(tmp_path):
    world = World(tmp_path, backup_ok=False)
    entry, _ = entry_for(tmp_path, world)
    before = git(entry.repo, "rev-parse", "HEAD")
    updater, out = world.updater(run=True)
    assert updater.update_all([entry]) is False
    assert git(entry.repo, "rev-parse", "HEAD") == before and world.restarts == 0
    assert not any(c.startswith(("git fetch", "git checkout")) for c in world.calls)
    assert any("backup failed; nothing was changed" in line for line in out)


def test_missing_tag_and_dirty_checkout_change_nothing(tmp_path):
    world = World(tmp_path)
    entry, _ = entry_for(tmp_path, world)
    updater, out = world.updater("v9.9.9", run=True)
    assert updater.update_all([entry]) is False and world.restarts == 0
    assert any("does not exist; nothing was changed" in line for line in out)
    (entry.repo / "f.txt").write_text("local edit")
    updater, out = world.updater(run=True)
    assert updater.update_all([entry]) is False
    assert any("local changes" in line for line in out)
    assert git(entry.repo, "rev-parse", "--abbrev-ref", "HEAD") == "main"


def test_already_at_the_tag_is_a_no_op(tmp_path):
    world = World(tmp_path)
    entry, _ = entry_for(tmp_path, world)
    updater, out = world.updater("v0.1.0", run=True)
    assert updater.update_all([entry]) is True
    assert world.restarts == 0 and "  -> unchanged" in out


def test_no_sign_of_life_rolls_back_to_the_branch_and_prints_the_restore_commands(tmp_path):
    world = World(tmp_path, serve_ok=False)
    entry, origin = entry_for(tmp_path, world)
    old = git(entry.repo, "rev-parse", "HEAD")
    updater, out = world.updater(run=True, wait_s=20)
    assert updater.update_all([entry]) is False
    assert git(entry.repo, "rev-parse", "HEAD") == old
    assert git(entry.repo, "rev-parse", "--abbrev-ref", "HEAD") == "main"  # back on the branch, not detached
    assert world.restarts == 2
    text = "\n".join(out)
    assert "putting the old code back" in text and "state was NOT rolled back" in text
    assert "backup restore --archive" in text and "pa-backup-20261215-120000.tar.gz" in text
    assert "ROLLBACK DID NOT SUCCEED" in text  # the fake service never answers, not even with the old code


def test_rollback_succeeds_when_the_old_code_answers(tmp_path):
    world = World(tmp_path)
    entry, _ = entry_for(tmp_path, world)

    real = world.runner

    def runner(argv, env, timeout):  # noqa: ANN001
        # the new build starts but writes a wrong build (as a broken release would)
        code, out = real(argv, env, timeout)
        if list(argv)[2:3] == ["restart"] and world.restarts == 1:
            path = entry.state / "run" / "alive.json"
            data = json.loads(path.read_text())
            data["build"] = "something-else"
            path.write_text(json.dumps(data))
        return code, out

    world.runner = runner
    updater, out = world.updater(run=True, wait_s=10)
    assert updater.update_all([entry]) is False
    text = "\n".join(out)
    assert "old code is back and alive" in text and "  -> rolled-back" in out
    assert git(entry.repo, "rev-parse", "--abbrev-ref", "HEAD") == "main"


def broken_new_build(world: World, entry: Entry) -> None:
    """The new build starts but reports a wrong build, so the update must roll back; the old code then answers."""
    real = world.runner

    def runner(argv, env, timeout):  # noqa: ANN001
        code, out = real(argv, env, timeout)
        if list(argv)[2:3] == ["restart"] and world.restarts == 1:
            path = entry.state / "run" / "alive.json"
            data = json.loads(path.read_text())
            data["build"] = "something-else"
            path.write_text(json.dumps(data))
        return code, out

    world.runner = runner


def write_focus_schema(entry: Entry, version: int) -> None:
    import sqlite3

    conn = sqlite3.connect(entry.state / "focus.db")
    conn.execute(f"PRAGMA user_version = {version}")
    conn.close()


def test_rollback_that_leaves_a_state_the_old_code_cannot_read_is_a_failure(tmp_path):
    """C4-19: the new code migrated focus.db; the old code is alive but would refuse the database."""
    world = World(tmp_path)
    entry, _ = entry_for(tmp_path, world)
    broken_new_build(world, entry)
    world.old_schema = 3
    write_focus_schema(entry, 4)
    updater, out = world.updater(run=True, wait_s=10)
    assert updater.update_all([entry]) is False
    text = "\n".join(out)
    assert "  -> failed" in out and "rolled-back" not in text
    assert "STATE TOO NEW FOR THE OLD CODE" in text and "schema 4" in text and "knows 3" in text
    assert "old code is back and alive" not in text
    assert "Restore it now:" in text and "backup restore --archive" in text
    assert "schema-probe" in world.calls


def test_rollback_with_a_state_the_old_code_can_read_stays_a_success(tmp_path):
    world = World(tmp_path)
    entry, _ = entry_for(tmp_path, world)
    broken_new_build(world, entry)
    world.old_schema = 4
    write_focus_schema(entry, 4)  # same schema as the old code: nothing was migrated
    updater, out = world.updater(run=True, wait_s=10)
    assert updater.update_all([entry]) is False
    text = "\n".join(out)
    assert "old code is back and alive" in text and "  -> rolled-back" in out
    assert "TOO NEW" not in text and "Only if the old code cannot read it:" in text


def test_rollback_says_so_when_the_old_code_cannot_be_asked(tmp_path):
    world = World(tmp_path)
    entry, _ = entry_for(tmp_path, world)
    broken_new_build(world, entry)
    world.old_schema = None  # the probe fails
    write_focus_schema(entry, 9)
    updater, out = world.updater(run=True, wait_s=10)
    assert updater.update_all([entry]) is False
    text = "\n".join(out)
    assert "could not ask the old code which focus.db schema it reads" in text
    assert "  -> rolled-back" in out  # unknown is not proof of damage; the operator is told to check


def test_a_state_without_a_database_needs_no_schema_probe(tmp_path):
    world = World(tmp_path)
    entry, _ = entry_for(tmp_path, world)
    broken_new_build(world, entry)
    updater, out = world.updater(run=True, wait_s=10)
    updater.update_all([entry])
    assert "schema-probe" not in world.calls
    assert not (entry.state / "focus.db").exists()  # reading the schema never creates the file


def test_the_trial_instance_decides_and_the_others_stay_untouched(tmp_path):
    world = World(tmp_path, serve_ok=False)
    first, _ = entry_for(tmp_path, world, "a")
    second, _ = entry_for(tmp_path, world, "b")
    before = git(second.repo, "rev-parse", "HEAD")
    updater, out = world.updater(run=True, wait_s=5)
    assert updater.update_all([first, second]) is False
    assert git(second.repo, "rev-parse", "HEAD") == before and not (second.state / "backups").exists()
    assert "stopped: not touched: b" in out


def test_all_instances_are_updated_one_after_the_other(tmp_path):
    world = World(tmp_path)
    first, _ = entry_for(tmp_path, world, "a")
    second, origin = entry_for(tmp_path, world, "b")
    updater, out = world.updater(run=True)
    assert updater.update_all([first, second]) is True
    assert git(second.repo, "rev-parse", "HEAD") == git(origin, "rev-parse", "v0.2.0^{commit}")
    assert out.index("== a (trial instance)") < out.index("== b")


def test_unit_unknown_or_foreign_process_on_the_state_folder_refuses(tmp_path):
    world = World(tmp_path)
    entry, _ = entry_for(tmp_path, world)
    real = world.runner
    world.runner = lambda argv, env, timeout: (1, "") if list(argv)[2:3] == ["cat"] else real(argv, env, timeout)
    updater, out = world.updater(run=True)
    assert updater.update_all([entry]) is False and any("not known to systemctl" in line for line in out)
    world.runner = lambda argv, env, timeout: (3, "") if list(argv)[2:3] == ["is-active"] else real(argv, env, timeout)
    from personal_agent.instance_lock import InstanceLock

    lock = InstanceLock(entry.state)
    lock.acquire()
    try:
        updater, out = world.updater(run=True)
        assert updater.update_all([entry]) is False and any("another process holds" in line for line in out)
    finally:
        lock.release()
    assert world.restarts == 0


def test_second_update_on_the_same_checkout_is_refused(tmp_path):
    world = World(tmp_path)
    entry, _ = entry_for(tmp_path, world)
    held = upd._repo_lock(entry.repo)
    assert held is not None
    try:
        updater, out = world.updater(run=True)
        assert updater.update_all([entry]) is False
        assert any("another update is running" in line for line in out) and world.restarts == 0
    finally:
        os.close(held)


def test_printed_restore_commands_really_restore_the_backup(tmp_path):
    """Real `backup create` as child, a failing rollback, then the printed commands are executed for real."""
    world = World(tmp_path, serve_ok=False, real_backup=True)
    entry, _ = entry_for(tmp_path, world)
    (entry.state / "escalation.json").write_text('{"keep": 1}')
    updater, out = world.updater(run=True, wait_s=5)
    assert updater.update_all([entry]) is False
    lines = [line.strip() for line in out if line.startswith("    ")]
    stop, move, restore, start = lines[-4:]
    assert stop.startswith("systemctl --user stop") and start.startswith("systemctl --user start")
    os.rename(*(shlex.split(move)[1:3]))  # the operator moves the damaged folder away
    words = shlex.split(restore)
    env = {k: v for k, v in (w.split("=", 1) for w in words if "=" in w.split("/")[0])}
    env["PYTHONPATH"] = str(ROOT / "src")
    env["PATH"] = os.environ["PATH"]
    command = [sys.executable if w == "python3" else w for w in words if "=" not in w.split("/")[0] or w.startswith("-")]
    done = subprocess.run(command, env=env, capture_output=True, text=True)
    assert done.returncode == 0, done.stdout + done.stderr
    assert (entry.state / "escalation.json").read_text() == '{"keep": 1}'


def test_cli_dry_run_needs_a_list_and_a_tag_and_reads_no_instance_environment(tmp_path, monkeypatch, capsys):
    from personal_agent.cli import main

    monkeypatch.delenv(upd.LIST_ENV, raising=False)
    assert main(["update", "--tag", "v0.2.0"]) == 2
    assert main(["update", "--tag", "main", "--instances", str(tmp_path / "x")]) == 2
    listing = tmp_path / "list"
    listing.write_text(f"a state={tmp_path}/s repo={tmp_path}/r\n")
    monkeypatch.setenv("PA_STATE_DIR", "relative-garbage")  # an operator's own variables must not matter
    assert main(["update", "--tag", "v0.2.0", "--instances", str(listing), "--only", "zzz"]) == 2
    assert main(["update", "--tag", "v0.2.0", "--instances", str(listing)]) == 1  # state folder missing: reported, not crashed
    assert "state folder does not exist" in capsys.readouterr().out


def test_beat_reports_the_build(tmp_path, monkeypatch):
    from personal_agent import watch

    _, repo = make_checkout(tmp_path)
    watch._builds.clear()
    assert watch.build_id(repo) == "v0.1.0"
    assert watch.build_id(tmp_path / "no-checkout") is None
    state = tmp_path / "state"
    own = str(Path(watch.__file__).resolve().parents[2])
    monkeypatch.setitem(watch._builds, own, "v1.2.3-4-gabcdef0")
    assert watch.beat(state)
    alive = watch.read_alive(state)
    assert alive["agent"] == "0.1.0" and alive["build"] == "v1.2.3-4-gabcdef0"
    monkeypatch.setitem(watch._builds, own, None)  # no git checkout: the key is left out, never empty
    assert watch.beat(state) and "build" not in watch.read_alive(state)


# --- every step that can fail --------------------------------------------------------------------------------

def failing(world: World, *words: str, code: int = 1, out: str = "it broke") -> None:
    """The first call that contains all `words` as arguments fails, everything else runs as before."""
    real, hit = world.runner, []

    def runner(argv, env, timeout):  # noqa: ANN001
        if not hit and set(words) <= set(argv):
            hit.append(1)
            world.calls.append("failed " + " ".join(words))
            return code, out
        return real(argv, env, timeout)

    world.runner = runner


def edit_alive(world: World, entry: Entry, change) -> None:  # noqa: ANN001
    """`change(data, restarts)` edits alive.json after every restart."""
    real = world.runner

    def runner(argv, env, timeout):  # noqa: ANN001
        done = real(argv, env, timeout)
        if list(argv)[2:3] == ["restart"]:
            path = entry.state / "run" / "alive.json"
            data = json.loads(path.read_text())
            change(data, world.restarts)
            path.write_text(json.dumps(data))
        return done

    world.runner = runner


@pytest.mark.parametrize(("words", "message"), [
    (("status", "--porcelain"), "git status failed: it broke"),
    (("rev-parse", "HEAD"), "cannot read the current commit: it broke"),
    (("fetch",), "git fetch failed; nothing was changed: it broke"),
])
def test_a_git_command_that_fails_early_changes_nothing(tmp_path, words, message):
    world = World(tmp_path)
    entry, _ = entry_for(tmp_path, world)
    before = git(entry.repo, "rev-parse", "HEAD")
    failing(world, *words)
    updater, out = world.updater(run=True)
    assert updater.update_all([entry]) is False
    assert f"  FAILED: {message}" in out and "  -> failed" in out
    assert git(entry.repo, "rev-parse", "HEAD") == before and world.restarts == 0
    assert git(entry.repo, "rev-parse", "--abbrev-ref", "HEAD") == "main"


def test_a_folder_that_is_no_git_checkout_is_refused(tmp_path):
    world = World(tmp_path)
    (tmp_path / "state").mkdir()
    (tmp_path / "plain").mkdir()
    entry = Entry("a", tmp_path / "state", tmp_path / "plain", "a.service")
    updater, out = world.updater()  # the dry run says so too
    assert updater.update_all([entry]) is False
    assert "  FAILED: the code folder is not a git checkout" in out and world.calls == []


def test_a_backup_that_names_no_archive_counts_as_failed(tmp_path):
    world = World(tmp_path)
    entry, _ = entry_for(tmp_path, world)
    failing(world, "backup", code=0, out="done\n")
    updater, out = world.updater(run=True)
    assert updater.update_all([entry]) is False
    assert any("named no archive: done" in line for line in out)
    assert any("backup failed; nothing was changed" in line for line in out) and world.restarts == 0


def test_an_unsigned_tag_is_refused_when_a_signature_is_required(tmp_path):
    world = World(tmp_path)
    entry, _ = entry_for(tmp_path, world)
    updater, out = world.updater(run=True, require_signed=True)
    assert updater.update_all([entry]) is False
    assert "  FAILED: tag v0.2.0 has no valid signature; nothing was changed" in out
    assert world.restarts == 0 and not any(c.startswith("git checkout") for c in world.calls)


@pytest.mark.parametrize(("words", "message"), [
    (("checkout", "refs/tags/v0.2.0"), "git checkout failed: it broke"),
    (("restart",), "restart of personal-agent-serve-a.service failed: it broke"),
])
def test_a_failing_checkout_or_restart_puts_the_old_code_back(tmp_path, words, message):
    world = World(tmp_path)
    entry, _ = entry_for(tmp_path, world)
    old = git(entry.repo, "rev-parse", "HEAD")
    failing(world, *words)
    updater, out = world.updater(run=True)
    assert updater.update_all([entry]) is False
    assert f"  FAILED: {message}; putting the old code back" in out
    assert "  old code is back and alive" in out and "  -> rolled-back" in out
    assert git(entry.repo, "rev-parse", "HEAD") == old and world.restarts == 1


def test_a_detached_checkout_goes_back_to_its_commit(tmp_path):
    world = World(tmp_path)
    entry, _ = entry_for(tmp_path, world)
    git(entry.repo, "checkout", "-q", "--detach")
    old = git(entry.repo, "rev-parse", "HEAD")
    broken_new_build(world, entry)
    updater, out = world.updater(run=True, wait_s=10)
    assert updater.update_all([entry]) is False and "  -> rolled-back" in out
    assert git(entry.repo, "rev-parse", "HEAD") == old and git(entry.repo, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"


def test_a_sign_of_life_from_before_the_restart_does_not_count(tmp_path):
    world = World(tmp_path, serve_ok=False)
    entry, _ = entry_for(tmp_path, world)
    (entry.state / "run").mkdir()
    (entry.state / "run" / "alive.json").write_text(json.dumps({"version": 1, "time": int(world.now) - 1, "build": "v0.2.0"}))
    updater, out = world.updater(run=True, wait_s=10)
    assert updater.update_all([entry]) is False
    assert any("no fresh sign of life with the new build in time" in line for line in out)


def test_new_code_without_a_build_is_not_accepted_but_old_code_is(tmp_path):
    world = World(tmp_path)
    entry, _ = entry_for(tmp_path, world)
    edit_alive(world, entry, lambda data, _restarts: data.pop("build"))
    updater, out = world.updater(run=True, wait_s=10)
    assert updater.update_all([entry]) is False
    assert any("no fresh sign of life with the new build in time" in line for line in out) and "  -> rolled-back" in out


def test_a_new_tag_on_the_old_commit_does_not_spoil_the_rollback(tmp_path):
    world = World(tmp_path)
    entry, origin = entry_for(tmp_path, world)
    git(origin, "tag", "-a", "-m", "same code, new name", "v0.1.5", "v0.1.0^{commit}")  # the fetch brings it
    broken_new_build(world, entry)
    updater, out = world.updater(run=True, wait_s=10)
    assert updater.update_all([entry]) is False
    assert git(entry.repo, "describe", "--tags", "--always") == "v0.1.5"
    assert "  old code is back and alive" in out and "  -> rolled-back" in out


def test_already_at_the_tag_warns_when_the_service_still_runs_another_build(tmp_path):
    world = World(tmp_path)
    entry, _ = entry_for(tmp_path, world)
    git(entry.repo, "fetch", "-q", "--tags", "origin")
    git(entry.repo, "checkout", "-q", "--detach", "v0.2.0")
    (entry.state / "run").mkdir()
    for build, warned in (("v0.1.0", True), ("v0.2.0", False), (git(entry.repo, "rev-parse", "--short", "HEAD"), False),
                          ("v7.7.7", True), ("--help", False), (None, False)):
        alive = {"version": 1, "time": int(world.now)} | ({"build": build} if build else {})
        (entry.state / "run" / "alive.json").write_text(json.dumps(alive))
        updater, out = world.updater(run=True)
        assert updater.update_all([entry]) is True and "  -> unchanged" in out
        assert any(f"still reports build {build}; restart it" in line for line in out) is warned, build
    assert world.restarts == 0  # only a hint


def test_the_list_without_an_environment_file_says_what_the_backup_may_miss(tmp_path):
    world = World(tmp_path)
    entry, _ = entry_for(tmp_path, world)
    updater, out = world.updater()
    assert updater.update_all([entry]) and any("PA_VAULT_DIR" in line and "not in the backup" in line for line in out)
    env_file = tmp_path / "instance-env"
    env_file.write_text("PA_VAULT_DIR=/v\n")
    updater, out = world.updater()
    assert updater.update_all([Entry(entry.name, entry.state, entry.repo, entry.unit, env_file)])
    assert not any("PA_VAULT_DIR" in line for line in out)


def test_the_backup_before_an_update_removes_no_older_archive(tmp_path):
    world = World(tmp_path, real_backup=True)
    entry, _ = entry_for(tmp_path, world)
    (entry.state / "backups").mkdir(mode=0o700)
    old = [entry.state / "backups" / f"pa-backup-20261101-0000{i:02d}.tar.gz" for i in range(12)]
    for path in old:
        path.write_bytes(b"x")
    updater, out = world.updater(run=True)
    assert updater.update_all([entry]) is True, out
    assert all(path.exists() for path in old)


def test_a_failure_shows_the_last_output_lines_without_a_login(tmp_path):
    world = World(tmp_path, backup_ok=False)
    entry, _ = entry_for(tmp_path, world)
    updater, out = world.updater(run=True)
    assert updater.update_all([entry]) is False
    assert "  backup create failed: backup failed: disk full" in out
    text = "first\n" + "x" * 900 + "\nfatal: unable to access 'https://user:geheim@example.org/r.git/'\n\x1b[31mred\n"  # pragma: allowlist secret
    shown = upd._detail(text)
    assert shown.endswith("'https://***@example.org/r.git/' |  [31mred") and "geheim" not in shown
    assert len(shown) <= upd.DETAIL_CHARS + 2 and upd._detail(" \n") == ""
    at_sign = "fatal: https://user:first@second@example.org/r.git/ and https://example.org/a@b"  # pragma: allowlist secret
    assert upd._detail(at_sign) == ": fatal: https://***@example.org/r.git/ and https://example.org/a@b"


def test_files_that_are_not_utf_8_are_reported_not_raised(tmp_path, capsys):
    world = World(tmp_path)
    entry, _ = entry_for(tmp_path, world)
    env_file = tmp_path / "instance-env"
    env_file.write_bytes(b"PA_LABEL=gr\xfcn\n")
    updater, out = world.updater(run=True)
    assert updater.update_all([Entry(entry.name, entry.state, entry.repo, entry.unit, env_file)]) is False
    assert "  the environment file could not be read" in out and world.restarts == 0
    listing = tmp_path / "list"
    listing.write_bytes(b"# gr\xfcn\n")
    assert upd.main("v0.2.0", listing, run=False, only=None, wait_s=1, require_signed=False) == 2
    assert "the instance list cannot be read" in capsys.readouterr().err
