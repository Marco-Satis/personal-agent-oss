"""Central update of one or more instances on a host (U1): backup first, version tag only, health check, way back.

`personal-agent update --tag vX.Y.Z` lists what it would do (dry run, the default: nothing is written, nothing
is fetched). With `--run` it works through the instances of a list file, one after the other, and for each:

1. checks: state folder, git checkout without local changes, unit known, no foreign process on the state folder;
2. makes a full backup (`backup create`, run by the code that is installed now) and stops if that fails;
3. fetches tags from `origin` (never forced) and moves the checkout to the tag only (detached, never a branch head);
4. restarts the instance's user unit and waits until alive.json is fresh and reports the new build;
5. on any failure puts the code back on the old commit, restarts and checks again.

The state is never rolled back automatically: the new code may have written to it, and a restore would lose
everything written since the backup. The output prints the exact restore commands instead. One check is made
before the rollback is called a success: if the new code migrated focus.db to a schema the old code does not
know, the old code would refuse it, so the run ends as failed and says to restore the backup now.

The first entry of the list is the trial instance; if it fails, no further instance is touched. Everything is
stdlib; git and systemctl are called with argument lists (no shell) through one injectable runner.
"""

from __future__ import annotations

import fcntl
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Mapping, Sequence

from .backup import MAX_KEEP
from .focus import DB_FILE
from .instance_lock import is_locked
from .mailconfig import check_instance
from .watch import ALIVE_MAX_S, read_alive

TAG_RE = re.compile(r"v\d+\.\d+\.\d+")
UNIT_RE = re.compile(r"[A-Za-z0-9@._-]{1,80}\.service")
ENV_KEY_RE = re.compile(r"[A-Z_][A-Z0-9_]*")
URL_LOGIN_RE = re.compile(r"://[^/\s]+@")  # up to the last @: a password may hold one itself
DETAIL_CHARS = 300
DEFAULT_WAIT_S = 150.0  # serve beats at once on start; the unit may need a few seconds to come up
POLL_S = 2.0
GIT_TIMEOUT_S = 120.0
BACKUP_TIMEOUT_S = 1800.0
LIST_ENV = "PA_UPDATE_INSTANCES"
SCHEMA_PROBE = "from personal_agent.focus import MIGRATIONS; print(len(MIGRATIONS))"

Runner = Callable[[Sequence[str], "Mapping[str, str] | None", float], "tuple[int, str]"]


class UpdateError(Exception):
    """A problem with the request itself (list file, tag), not with one instance."""


@dataclass(frozen=True)
class Entry:
    name: str
    state: Path
    repo: Path
    unit: str
    env_file: Path | None = None


@dataclass
class Result:
    name: str
    ok: bool
    status: str  # planned | unchanged | updated | rolled-back | failed
    lines: list[str] = field(default_factory=list)


def parse_instances(text: str) -> list[Entry]:
    """One instance per line: `name state=/abs repo=/abs [unit=x.service] [env=/abs]` (shell quoting allowed)."""
    entries: list[Entry] = []
    for number, raw in enumerate(text.splitlines(), 1):
        try:
            words = shlex.split(raw, comments=True)
        except ValueError:
            raise UpdateError(f"line {number}: unbalanced quotes") from None
        if not words:
            continue
        try:
            name = check_instance(words[0])
        except ValueError as exc:
            raise UpdateError(f"line {number}: {exc}") from None
        if not name:
            raise UpdateError(f"line {number}: the instance needs a name")
        options: dict[str, str] = {}
        for word in words[1:]:
            key, sep, value = word.partition("=")
            if not sep or key not in ("state", "repo", "unit", "env") or key in options:
                raise UpdateError(f"line {number}: expected state=, repo=, unit=, env= once each")
            options[key] = value
        for key in ("state", "repo"):
            if key not in options:
                raise UpdateError(f"line {number}: {key}= is missing")
        paths = {k: Path(v) for k, v in options.items() if k != "unit"}
        if not all(p.is_absolute() for p in paths.values()):
            raise UpdateError(f"line {number}: paths must be absolute")
        unit = options.get("unit") or f"personal-agent-serve-{name}.service"
        if not UNIT_RE.fullmatch(unit):
            raise UpdateError(f"line {number}: unit must look like name.service")
        entries.append(Entry(name, paths["state"], paths["repo"], unit, paths.get("env")))
    if not entries:
        raise UpdateError("the instance list is empty")
    for attr in ("name", "state", "repo", "unit"):
        values = [getattr(e, attr) for e in entries]
        if len(set(values)) != len(values):
            # One checkout shared by two instances would change the code of the other one without a restart.
            raise UpdateError(f"every instance needs its own {attr} (found a duplicate)")
    return entries


def read_env_file(path: Path) -> dict[str, str]:
    """KEY=VALUE lines of an instance's environment file, for the backup child only (values never printed)."""
    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.removeprefix("export ").partition("=")
        key, value = key.strip(), value.strip()
        if sep and ENV_KEY_RE.fullmatch(key):
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                value = value[1:-1]
            values[key] = value
    return values


def default_runner(argv: Sequence[str], env: "Mapping[str, str] | None" = None, timeout: float = GIT_TIMEOUT_S) -> tuple[int, str]:
    try:
        done = subprocess.run(list(argv), capture_output=True, text=True, timeout=timeout, env=None if env is None else dict(env),
                              stdin=subprocess.DEVNULL, check=False)
    except subprocess.TimeoutExpired:
        return 124, "timed out"
    except OSError as exc:
        return 127, type(exc).__name__
    return done.returncode, (done.stdout or "") + (done.stderr or "")


def _detail(out: str) -> str:
    """The last lines a failed command printed, on one line and short; a login inside a URL is masked."""
    lines = [line.strip() for line in out.splitlines() if line.strip()][-3:]
    text = URL_LOGIN_RE.sub("://***@", " | ".join(lines))
    text = "".join(c if c.isprintable() else " " for c in text)
    return f": {text[-DETAIL_CHARS:]}" if text else ""


class Updater:
    def __init__(self, tag: str, *, run: bool = False, wait_s: float = DEFAULT_WAIT_S, require_signed: bool = False,
                 runner: Runner = default_runner, clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep, write: Callable[[str], None] = print) -> None:
        if not TAG_RE.fullmatch(tag):
            raise UpdateError("the target must be a version tag like v1.2.3 (never a branch)")
        self.tag, self.run, self.wait_s, self.require_signed = tag, run, wait_s, require_signed
        self._runner, self._clock, self._sleep, self._write = runner, clock, sleep, write

    # -- helpers ---------------------------------------------------------------------------------------------
    def _cmd(self, argv: Sequence[str], timeout: float = GIT_TIMEOUT_S, env: "Mapping[str, str] | None" = None) -> tuple[int, str]:
        return self._runner(argv, env, timeout)

    def _git(self, entry: Entry, *args: str, timeout: float = GIT_TIMEOUT_S) -> tuple[int, str]:
        return self._cmd(["git", "-C", str(entry.repo), *args], timeout)

    def _ctl(self, *args: str) -> tuple[int, str]:
        return self._cmd(["systemctl", "--user", *args], 60.0)

    def _backup_env(self, entry: Entry) -> dict[str, str]:
        env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG") if k in os.environ}
        if entry.env_file is not None:
            env.update(read_env_file(entry.env_file))
        env.update({"PA_STATE_DIR": str(entry.state), "PA_INSTANCE": entry.name,
                    "PYTHONPATH": str(entry.repo / "src")})
        return env

    # -- one instance ----------------------------------------------------------------------------------------
    def update_one(self, entry: Entry) -> Result:
        res = Result(entry.name, False, "failed")
        say = res.lines.append

        def fail(message: str, status: str = "failed") -> Result:
            say(f"FAILED: {message}")
            res.status = status
            return res

        if not entry.state.is_dir():
            return fail("the state folder does not exist")
        if not (entry.repo / ".git").exists():
            return fail("the code folder is not a git checkout")
        code, out = self._git(entry, "status", "--porcelain", "--untracked-files=no")
        if code != 0:
            return fail("git status failed" + _detail(out))
        if out.strip():
            return fail("the checkout has local changes; commit or undo them first")
        code, old = self._git(entry, "rev-parse", "HEAD")
        if code != 0:
            return fail("cannot read the current commit" + _detail(old))
        old = old.strip()
        _, old_build = self._git(entry, "describe", "--tags", "--always")
        old_build = old_build.strip()
        code, branch = self._git(entry, "symbolic-ref", "--quiet", "--short", "HEAD")
        branch = branch.strip() if code == 0 else ""
        if self._ctl("cat", entry.unit)[0] != 0:
            return fail(f"unit {entry.unit} is not known to systemctl --user")
        active = self._ctl("is-active", "--quiet", entry.unit)[0] == 0
        if is_locked(entry.state) and not active:
            return fail("another process holds the state folder, not this unit")
        say(f"now: {old_build or old[:12]} ({'unit running' if active else 'unit not running'}); target: {self.tag}")
        if entry.env_file is None:
            say("note: the list names no env= file; a vault outside the state folder (PA_VAULT_DIR) is then not in the backup")
        have = self._git(entry, "rev-parse", "--verify", "--quiet", f"refs/tags/{self.tag}^{{commit}}")
        if not self.run:
            say("plan: backup create -> fetch tags from origin -> checkout "
                f"{self.tag} (detached) -> restart {entry.unit} -> wait for a fresh sign of life with the new build"
                " -> on failure: old commit back, restart, check")
            say("tag is " + ("present locally" if have[0] == 0 else "not present locally; --run fetches it"))
            res.ok, res.status = True, "planned"
            return res

        # 1. backup: nothing else happens before it succeeded
        archive = self._backup(entry, say)
        if archive is None:
            return fail("the backup failed; nothing was changed")
        # 2. fetch and verify the tag
        code, out = self._git(entry, "fetch", "--tags", "origin")
        if code != 0:
            return fail("git fetch failed; nothing was changed" + _detail(out))
        code, new = self._git(entry, "rev-parse", "--verify", "--quiet", f"refs/tags/{self.tag}^{{commit}}")
        if code != 0 or not new.strip():
            return fail(f"tag {self.tag} does not exist; nothing was changed")
        new = new.strip()
        if self.require_signed and self._git(entry, "verify-tag", self.tag)[0] != 0:
            return fail(f"tag {self.tag} has no valid signature; nothing was changed")
        if new == old:
            say(f"already at {self.tag}; nothing to do")
            running = self._other_build(entry, old) if active else None
            if running:
                say(f"WARNING: the running service still reports build {running}; restart it to run {self.tag}: "
                    f"systemctl --user restart {shlex.quote(entry.unit)}")
            res.ok, res.status = True, "unchanged"
            return res
        # 3. move the code, restart, check
        code, out = self._git(entry, "checkout", "--detach", f"refs/tags/{self.tag}")
        if code != 0:
            return self._rollback(entry, res, old, branch, old_build, archive, "git checkout failed" + _detail(out))
        expected = self._git(entry, "describe", "--tags", "--always")[1].strip()
        since = int(self._clock())
        code, out = self._ctl("restart", entry.unit)
        if code != 0:
            return self._rollback(entry, res, old, branch, old_build, archive, f"restart of {entry.unit} failed" + _detail(out))
        if not self._healthy(entry, since, expected, strict=True):
            return self._rollback(entry, res, old, branch, old_build, archive, "no fresh sign of life with the new build in time")
        say(f"updated to {expected}; the backup {archive.name} was made before")
        res.ok, res.status = True, "updated"
        return res

    def _backup(self, entry: Entry, say: Callable[[str], None]) -> Path | None:
        try:
            env = self._backup_env(entry)
        except (OSError, UnicodeDecodeError):
            say("the environment file could not be read")
            return None
        # the operator's own rotation decides how many archives stay; an update must not remove any of them
        code, out = self._cmd([sys.executable, "-m", "personal_agent", "backup", "create", "--keep", str(MAX_KEEP)],
                              BACKUP_TIMEOUT_S, env)
        if code != 0:
            say("backup create failed" + _detail(out))
            return None
        found = re.search(r"^backup: (.+?) \(\d+ files", out, re.MULTILINE)
        if not found:
            say("backup create named no archive" + _detail(out))
            return None
        say(f"backup: {Path(found.group(1)).name}")
        return Path(found.group(1))

    def _other_build(self, entry: Entry, commit: str) -> str | None:
        """The build the running service reports, if that is not the code at `commit`; None if it fits or is unknown."""
        build = (read_alive(entry.state) or {}).get("build")
        if not isinstance(build, str) or not build or build.startswith("-"):
            return None
        code, found = self._git(entry, "rev-parse", "--verify", "--quiet", f"{build}^{{commit}}")
        return None if code == 0 and found.strip() == commit else build

    def _healthy(self, entry: Entry, since: int, expected: str, *, strict: bool) -> bool:
        deadline = self._clock() + self.wait_s
        while True:
            alive = read_alive(entry.state)
            if alive is not None and alive["time"] >= since and self._clock() - alive["time"] <= ALIVE_MAX_S:
                build = alive.get("build")
                if build == expected or (not strict and build is None):  # code from before U1 reports no build
                    if self._ctl("is-active", "--quiet", entry.unit)[0] == 0:
                        return True
            if self._clock() >= deadline:
                return False
            self._sleep(POLL_S)

    def _old_code_schema(self, entry: Entry) -> int | None:
        """How many focus.db migrations the code now checked out in the instance's repo knows; None if it cannot say."""
        env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG") if k in os.environ}
        env["PYTHONPATH"] = str(entry.repo / "src")
        code, out = self._cmd([sys.executable, "-c", SCHEMA_PROBE], 60.0, env)
        if code != 0:
            return None
        try:
            return int(out.strip().splitlines()[-1])
        except (ValueError, IndexError):
            return None

    def _rollback(self, entry: Entry, res: Result, old: str, branch: str, old_build: str, archive: Path, why: str) -> Result:
        say = res.lines.append
        say(f"FAILED: {why}; putting the old code back")
        target = branch or old  # the branch still points at the old commit; a detached checkout goes back by hash
        back = self._git(entry, "checkout", *(() if branch else ("--detach",)), target)[0] == 0
        if back:  # the fetch may have brought a tag for the old commit, which changes the build it reports
            code, build = self._git(entry, "describe", "--tags", "--always")
            old_build = build.strip() if code == 0 and build.strip() else old_build
        since = int(self._clock())
        restarted = back and self._ctl("restart", entry.unit)[0] == 0
        ok = restarted and self._healthy(entry, since, old_build, strict=False)
        # The old code may be alive but unable to read a state that the new code migrated (focus.db only goes forward).
        state_schema = _state_schema(entry.state)
        code_schema = self._old_code_schema(entry) if back and state_schema is not None else None
        too_new = state_schema is not None and code_schema is not None and state_schema > code_schema
        res.status = "rolled-back" if ok and not too_new else "failed"
        if too_new:
            say(f"STATE TOO NEW FOR THE OLD CODE: focus.db is at schema {state_schema}, the old code knows {code_schema} "
                "and will refuse it; restore the backup now")
        else:
            say("old code is back and alive" if ok else "ROLLBACK DID NOT SUCCEED: look at the unit and the checkout now")
            if back and state_schema is not None and code_schema is None:
                say("could not ask the old code which focus.db schema it reads; check that it opens the state")
        failed_dir = f"{entry.state}.failed-{int(self._clock())}"
        say("the state was NOT rolled back automatically (the new code may have written to it). "
            + ("Restore it now:" if too_new else "Only if the old code cannot read it:"))
        for line in (f"systemctl --user stop {shlex.quote(entry.unit)}",
                     f"mv {shlex.quote(str(entry.state))} {shlex.quote(failed_dir)}",
                     f"PA_STATE_DIR={shlex.quote(str(entry.state))} PYTHONPATH={shlex.quote(str(entry.repo / 'src'))} python3 -m personal_agent "
                     f"backup restore --archive {shlex.quote(str(Path(failed_dir) / 'backups' / archive.name))} --to {shlex.quote(str(entry.state))}",
                     f"systemctl --user start {shlex.quote(entry.unit)}"):
            say("  " + line)
        return res

    # -- all instances ---------------------------------------------------------------------------------------
    def update_all(self, entries: Sequence[Entry]) -> bool:
        ok = True
        for index, entry in enumerate(entries):
            self._write(f"== {entry.name}" + (" (trial instance)" if index == 0 else ""))
            lock = _repo_lock(entry.repo) if self.run else None
            try:
                if self.run and lock is None:
                    result = Result(entry.name, False, "failed", ["FAILED: another update is running on this checkout"])
                else:
                    result = self.update_one(entry)
            finally:
                if lock is not None:
                    os.close(lock)
            for line in result.lines:
                self._write("  " + line)
            self._write(f"  -> {result.status}")
            if not result.ok:
                ok = False
                rest = [e.name for e in entries[index + 1:]]
                if self.run and rest:
                    self._write(f"stopped: not touched: {', '.join(rest)}")
                if self.run:
                    break
        return ok


def _state_schema(state: Path) -> int | None:
    """focus.db schema version of a state folder, read only (never migrates, never creates); None without a database."""
    try:
        conn = sqlite3.connect(f"{(state / DB_FILE).as_uri()}?mode=ro", uri=True)
    except sqlite3.Error:
        return None
    try:
        return int(conn.execute("PRAGMA user_version").fetchone()[0])
    except (sqlite3.Error, TypeError, ValueError):
        return None
    finally:
        conn.close()


def _repo_lock(repo: Path) -> int | None:
    """Exclusive lock inside .git so two update runs never work on one checkout; None if it is taken."""
    try:
        fd = os.open(repo / ".git" / "pa-update.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    except OSError:
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd


def main(tag: str, instances_file: Path | None, *, run: bool, only: str | None, wait_s: float, require_signed: bool) -> int:
    """The `update` command. 0 = plan or update fine, 1 = an instance failed, 2 = the request is wrong."""
    try:
        path = instances_file or (Path(os.environ[LIST_ENV]) if os.environ.get(LIST_ENV) else None)
        if path is None:
            raise UpdateError(f"name the instance list: --instances FILE or {LIST_ENV}")
        try:
            entries = parse_instances(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            raise UpdateError("the instance list cannot be read") from None
        if only:
            entries = [e for e in entries if e.name == only]
            if not entries:
                raise UpdateError(f"no instance {only!r} in the list")
        updater = Updater(tag, run=run, wait_s=wait_s, require_signed=require_signed)
    except UpdateError as exc:
        print(f"update: {exc}", file=sys.stderr)
        return 2
    if not run:
        print("dry run: nothing is changed or fetched (add --run to update)")
    return 0 if updater.update_all(entries) else 1


__all__ = ["Entry", "Result", "Updater", "UpdateError", "parse_instances", "read_env_file", "main"]
