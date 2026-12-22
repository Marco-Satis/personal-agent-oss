"""MB630: two instances in one process share nothing (one instance per client: own state folder, port, origin).

The product rule (Marco 15.12.2026): every client gets an instance of its own, so there is no special path for
one person in the code. These tests start two web listeners in the same test process, each with its own state
folder, port and origin, and check that accounts, sessions, passkeys, settings, audit, brakes and files of one
never show up in the other. Findings the code does not (yet) guard against end as `xfail` with the reason.
"""

import hashlib
import json
import os
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from personal_agent import watch
from personal_agent.audit import read_audit, record_approval
from personal_agent.backup import backup_dir, create_backup, list_backups
from personal_agent.config import Config, ConfigError
from personal_agent.server import Agent
from personal_agent.settings import EDITABLE, read_settings, settings_dir
from personal_agent.telephony import FakeProvider
from personal_agent.web import auth
from personal_agent.web.auth import (
    SESSION_COOKIE, Accounts, Sessions, totp_code, totp_step, web_dir,
)
from personal_agent.web.listener import make_web_server, parse_cookies

PASSWORD_A = "correct horse battery"  # pragma: allowlist secret
PASSWORD_B = "another staple stable"  # pragma: allowlist secret
JSON_HEADERS = {"Content-Type": "application/json"}


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch):
    monkeypatch.setattr(auth, "SCRYPT_N", 2 ** 10)  # the real cost (2^17) is pinned in test_web_auth
    for key in EDITABLE:
        monkeypatch.delenv(key, raising=False)


class Instance:
    """One installation: own state folder, own web listener on a free port, own origin."""

    def __init__(self, tmp_path: Path, name: str, user: str, password: str) -> None:
        self.name, self.user, self.password = name, user, password
        self.origin = f"https://{name}.agent.example.org"
        self.root = tmp_path / name
        self.config = Config(state_dir=self.root / "state", status_dir=self.root / "state" / "sessions", port=0, web_port=0,
                             web_enabled=True, web_origin=self.origin)
        self.agent = Agent(self.config, provider=FakeProvider())
        self.server = make_web_server(self.agent)
        self.web = self.server.RequestHandlerClass.web
        self.thread = threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True)
        self.thread.start()
        self.port = self.server.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.state = self.config.state_dir
        self.cookie = self.csrf = self.secret = None

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def call(self, path, method="GET", payload=None, cookie=None, csrf=None, origin="own", extra=None):
        head = dict(JSON_HEADERS)
        if origin == "own":
            origin = self.origin
        if origin:
            head["Origin"] = origin
        if cookie:
            head["Cookie"] = cookie
        if csrf:
            head["X-CSRF-Token"] = csrf
        head.update(extra or {})
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=head)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, r.headers, json.loads(r.read().decode() or "{}")
        except urllib.error.HTTPError as e:
            return e.code, e.headers, json.loads(e.read().decode() or "{}")

    def set_up(self) -> "Instance":
        token = Accounts(self.state).start_setup(self.user)
        code, _, begin = self.call("/api/setup/begin", "POST", {"token": token})
        assert code == 200
        self.secret = begin["totp_secret"]
        code, headers, done = self.call("/api/setup/finish", "POST",
                                        {"token": token, "password": self.password,
                                         "code": totp_code(self.secret, totp_step(time.time()))})
        assert code == 200
        self.cookie = "; ".join(f"{k}={v}" for k, v in _cookies(headers).items() if v)
        self.csrf = done["csrf"]
        self.session_token = parse_cookies(self.cookie)[SESSION_COOKIE]
        self.recovery = done["recovery_codes"]
        return self

    def own(self, path, method="GET", payload=None):
        return self.call(path, method, payload, cookie=self.cookie, csrf=self.csrf)

    def files(self) -> dict[str, bytes]:
        """Every file under the state folder: relative name -> content."""
        found = {}
        for dirpath, _, names in os.walk(self.state):
            for name in names:
                path = Path(dirpath) / name
                found[str(path.relative_to(self.state))] = path.read_bytes()
        return found


def _cookies(headers) -> dict[str, str]:
    cookies = {}
    for line in headers.get_all("Set-Cookie") or []:
        name, _, rest = line.partition("=")
        cookies[name] = rest.split(";", 1)[0]
    return cookies


@pytest.fixture
def make(tmp_path):
    started: list[Instance] = []

    def build(name: str, user: str, password: str) -> Instance:
        instance = Instance(tmp_path, name, user, password)
        started.append(instance)
        return instance

    yield build
    for instance in started:
        instance.stop()


@pytest.fixture
def pair(make):
    """A and B with an owner each, signed in; different account names."""
    return make("inst-a", "anna", PASSWORD_A).set_up(), make("inst-b", "ben", PASSWORD_B).set_up()


def grind(instance: Instance) -> None:
    """Touch every writing part of one instance, so there is something to leak."""
    code, _, saved = instance.own("/api/settings", "PUT", {"revision": 0, "changes": {"PA_LANGUAGE": "de"}})
    assert code == 200 and saved["revision"] == 1
    assert instance.own("/api/focus", "POST", {"list": "inbox", "text": f"note of {instance.name}"})[0] == 200
    record_approval(instance.state, scope="web", channel="web", tool="Write", level=2, allow=True,
                    reason=f"approved on {instance.name}", person=instance.user)
    Accounts(instance.state).add_passkey(instance.user, f"cred-{instance.name}".encode(), b"k" * 32, -7, 1, "key")
    assert watch.beat(instance.state)
    create_backup(instance.state, instance.config.vault_path, claude_config_dir=instance.config.bridge_paths()[1])


# --- (a) no shared state ---------------------------------------------------------------------------------


def test_accounts_sessions_passkeys_and_totp_stay_in_their_instance(pair):
    a, b = pair
    grind(a)
    assert Accounts(b.state).get("anna") is None and Accounts(a.state).get("ben") is None
    assert [p[0] for p in Accounts(a.state).people()] == ["anna"]
    assert [p[0] for p in Accounts(b.state).people()] == ["ben"]
    assert Accounts(b.state).passkeys("anna") == []
    assert Accounts(b.state).find_passkey(b"cred-inst-a") is None
    assert Accounts(a.state).find_passkey(b"cred-inst-a") is not None
    # the session of A is no row in B (only SHA-256 hashes are stored), and the other way round
    hash_a = hashlib.sha256(a.session_token.encode()).hexdigest()
    sessions_b = (web_dir(b.state) / "sessions.json").read_text()
    assert hash_a not in sessions_b and a.session_token not in sessions_b
    assert Sessions(b.state).user(a.session_token) is None and Sessions(a.state).user(b.session_token) is None
    # the secrets of A (authenticator key, password hash, recovery hashes) are nowhere in the files of B
    for name, content in b.files().items():
        text = content.decode("utf-8", "replace")
        assert a.secret not in text and a.session_token not in text, name
        assert "note of inst-a" not in text and "cred-inst-a" not in text, name
    # B's authenticator key is its own; A's key does not open B
    assert a.secret != b.secret
    assert not Accounts(b.state).use_totp("ben", totp_code(a.secret, totp_step(time.time())))
    # every key made at start differs: device cookies and web push keys are not transferable
    assert a.web.key != b.web.key
    assert a.web.push.keys.public_b64 != b.web.push.keys.public_b64


def test_settings_audit_focus_and_backups_stay_in_their_instance(pair):
    a, b = pair
    grind(a)
    assert read_settings(a.state) == (1, {"PA_LANGUAGE": "de"})
    assert read_settings(b.state) == (0, {})
    value = [k for g in b.own("/api/settings")[2]["groups"] for k in g["keys"] if k["key"] == "PA_LANGUAGE"][0]
    assert value["value"] != "de"
    assert {e.get("area") or e.get("action") for e in read_audit(a.state)} == {"settings", "focus", "approval"}
    assert read_audit(b.state) == [] and not (b.state / "audit.jsonl").exists()
    assert "note of inst-a" in json.dumps(a.own("/api/today")[2])
    assert "note of inst-a" not in json.dumps(b.own("/api/today")[2])
    assert watch.read_alive(a.state) is not None and watch.read_alive(b.state) is None
    assert len(list_backups(backup_dir(a.state))) == 1 and list_backups(backup_dir(b.state)) == []
    # the watcher of B does not see the sign of life or the backups of A
    keys_b = {f.key for f in watch.findings(b.config, now=time.time(), fetch=lambda url: True)}
    keys_a = {f.key for f in watch.findings(a.config, now=time.time(), fetch=lambda url: True)}
    assert "alive" in keys_b and "alive" not in keys_a
    assert watch.status(b.config, now=time.time())["backup"]["state"] == "none"
    assert watch.status(a.config, now=time.time())["backup"]["state"] == "ok"


def test_lockout_and_rate_limit_counters_are_per_instance(pair):
    a, b = pair
    assert a.web.lockout is not b.web.lockout and a.web.rate is not b.web.rate
    assert a.web.pending_login is not b.web.pending_login and a.web.events is not b.web.events
    wrong = {"user": "anna", "password": "not the password at all"}  # pragma: allowlist secret
    codes_a = [a.call("/api/login/password", "POST", wrong)[0] for _ in range(7)]
    assert codes_a[:5] == [401] * 5 and codes_a[5] == 429  # the sixth try waits
    # the same account name and the same address at B: fresh counters, an ordinary 401, no wait
    assert b.call("/api/login/password", "POST", wrong)[0] == 401
    # the sensitive write bucket of A runs dry; B (own session, own counter) still answers
    codes = [a.own("/api/settings", "PUT", {"revision": 0, "changes": {}})[0] for _ in range(12)]
    assert codes[:10] == [400] * 10 and codes[10:] == [429, 429]
    assert b.own("/api/settings", "PUT", {"revision": 0, "changes": {}})[0] == 400


def test_live_events_are_per_instance(pair):
    a, b = pair
    a.web.events.publish("settings.changed", {"revision": 9, "keys": ["PA_LANGUAGE"]})
    assert a.web.events.since(0) and not any(e[1] == "settings.changed" for e in b.web.events.since(0))


# --- (b) a session of one instance is worthless at the other -----------------------------------------------


def test_a_session_of_a_is_refused_by_b(pair):
    a, b = pair
    assert a.own("/api/today")[0] == 200
    for path, method in (("/api/today", "GET"), ("/api/settings", "GET"), ("/api/approvals", "GET"),
                         ("/api/totp", "GET"), ("/api/passkeys", "GET"), ("/api/system", "GET")):
        assert b.call(path, method, cookie=a.cookie)[0] == 401, path
    assert b.call("/api/session", cookie=a.cookie)[2] == {"authenticated": False}
    # writing calls: the right CSRF token of A and A's origin do not help at B
    for origin in (a.origin, b.origin):
        code, _, _ = b.call("/api/logout", "POST", {}, cookie=a.cookie, csrf=a.csrf, origin=origin)
        assert code == 401
        code, _, _ = b.call("/api/settings", "PUT", {"revision": 0, "changes": {"PA_LANGUAGE": "de"}},
                            cookie=a.cookie, csrf=a.csrf, origin=origin)
        assert code == 401
    assert read_settings(b.state) == (0, {})
    assert a.own("/api/today")[0] == 200  # and A is unharmed
    # the origin is each instance's own: a call from A's page to B's listener is a cross-site call
    assert b.call("/api/login/password", "POST", {"user": "ben", "password": PASSWORD_B}, origin=a.origin)[0] == 403
    assert a.call("/api/login/password", "POST", {"user": "anna", "password": PASSWORD_A}, origin=b.origin)[0] == 403


def test_the_same_account_name_in_both_instances_stays_separate(make):
    """The worst case for sessions: both have an owner called "pat" (the cookie carries no instance name)."""
    a = make("inst-a", "pat", PASSWORD_A).set_up()
    b = make("inst-b", "pat", PASSWORD_B).set_up()
    assert a.cookie != b.cookie and a.session_token != b.session_token and a.csrf != b.csrf
    assert b.call("/api/today", cookie=a.cookie)[0] == 401 and a.call("/api/today", cookie=b.cookie)[0] == 401
    assert b.call("/api/logout", "POST", {}, cookie=a.cookie, csrf=a.csrf)[0] == 401
    # the password of one is not the password of the other
    code, _, _ = b.call("/api/login/password", "POST", {"user": "pat", "password": PASSWORD_A})
    assert code == 401
    code, _, body = b.call("/api/login/password", "POST", {"user": "pat", "password": PASSWORD_B})
    assert code == 200 and body == {"next": "totp"}
    # the authenticator code of A does not pass at B
    pending = _cookies(b.call("/api/login/password", "POST", {"user": "pat", "password": PASSWORD_B})[1])
    cookie = "; ".join(f"{k}={v}" for k, v in pending.items() if v)
    assert a.secret != b.secret
    code, _, _ = b.call("/api/login/totp", "POST", {"code": totp_code(a.secret, totp_step(time.time()))},
                        cookie=cookie)
    assert code == 401
    # logging out everywhere at A leaves B's session alone
    assert a.own("/api/logout-all", "POST", {})[0] in (200, 403)
    assert b.own("/api/today")[0] == 200


# --- (c) every path lies under its own state folder -------------------------------------------------------


def test_every_file_and_every_derived_path_lies_under_its_own_state_folder(pair, tmp_path):
    a, b = pair
    grind(a)
    grind(b)
    for me, other in ((a, b), (b, a)):
        state = me.state.resolve()
        found = [Path(dp, n) for dp, _, ns in os.walk(me.state) for n in ns]
        assert found, "nothing was written, the check would be empty"
        assert all(p.resolve().is_relative_to(state) for p in found)
        derived = {
            "status_dir": me.config.status_dir, "vault": me.config.vault_path,
            "claude_config": me.config.bridge_paths()[1], "backups": backup_dir(me.state),
            "run": me.state / "run", "alive": me.state / "run" / watch.ALIVE_FILE,
            "web": web_dir(me.state), "settings": settings_dir(me.state),
            "audit": me.state / "audit.jsonl",
        }
        for name, path in derived.items():
            assert path.resolve().is_relative_to(state), name
            assert not path.resolve().is_relative_to(other.state.resolve()), name
    # the whole test tree: nothing leaked next to the two instances
    assert sorted(p.name for p in tmp_path.iterdir()) == ["inst-a", "inst-b"]
    names_a, names_b = set(a.files()), set(b.files())
    assert {"web/users.json", "web/sessions.json", "web/settings.json", "audit.jsonl", "run/alive.json",
            "web/server_key.json"} <= names_a & names_b  # same layout, different folders
    assert a.state.resolve() != b.state.resolve() and a.port != b.port


def test_two_configs_from_the_environment_get_disjoint_paths(tmp_path):
    def env(name):
        return {"PA_STATE_DIR": str(tmp_path / name / "state"), "PA_PORT": "9101" if name == "a" else "9201",
                "PA_WEB": "on", "PA_WEB_PORT": "9102" if name == "a" else "9202",
                "PA_WEB_ORIGIN": f"https://{name}.agent.example.org"}

    a, b = Config.from_env(env("a")), Config.from_env(env("b"))
    a.validate_for_serve()
    b.validate_for_serve()
    assert a.state_dir != b.state_dir and a.status_dir != b.status_dir and a.vault_path != b.vault_path
    assert a.bridge_paths() != b.bridge_paths() and a.web_origin != b.web_origin
    assert {a.port, a.web_port}.isdisjoint({b.port, b.web_port})
    for me in (a, b):
        assert all(p.is_relative_to(me.state_dir) for p in (me.status_dir, me.vault_path, *me.bridge_paths()))


# --- (d) ports and state folders --------------------------------------------------------------------------


def test_the_web_port_must_differ_from_the_internal_port(tmp_path):
    kwargs = dict(state_dir=tmp_path / "s", status_dir=tmp_path / "t", web_enabled=True,
                  web_origin="https://a.agent.example.org")
    with pytest.raises(ConfigError, match="PA_WEB_PORT must differ from PA_PORT"):
        Config(port=9301, web_port=9301, **kwargs).validate_for_serve()
    Config(port=9301, web_port=9302, **kwargs).validate_for_serve()
    environ = {"PA_STATE_DIR": str(tmp_path / "s"), "PA_PORT": "9301", "PA_WEB_PORT": "9301", "PA_WEB": "on",
               "PA_WEB_ORIGIN": "https://a.agent.example.org"}
    with pytest.raises(ConfigError, match="PA_WEB_PORT must differ"):
        Config.from_env(environ).validate_for_serve()


def test_the_defaults_collide_so_a_second_instance_must_set_its_own_ports(tmp_path):
    """Both ports default to 8787/8788: an instance without its own PA_PORT/PA_WEB_PORT takes the first one's."""
    first = Config.from_env({"PA_STATE_DIR": str(tmp_path / "a")})
    second = Config.from_env({"PA_STATE_DIR": str(tmp_path / "b")})
    assert (first.port, first.web_port) == (second.port, second.web_port) == (8787, 8788)


def test_a_second_listener_on_a_taken_port_fails_loudly(pair, tmp_path):
    a, _ = pair
    clash = Config(state_dir=tmp_path / "inst-c" / "state", status_dir=tmp_path / "inst-c" / "sessions", port=0,
                   web_port=a.port, web_enabled=True, web_origin="https://c.agent.example.org")
    with pytest.raises(OSError):
        make_web_server(Agent(clash, provider=FakeProvider())).server_close()
    assert a.call("/healthz")[0] == 200


def test_two_instances_on_one_state_folder_are_detected(make, tmp_path):
    """S1 (MB630): `serve` takes a flock on <state>/run/instance.lock; a second one on the same folder is refused."""
    from personal_agent.instance_lock import InstanceLock, is_locked

    a = make("inst-a", "anna", PASSWORD_A).set_up()
    first = InstanceLock(a.state)
    first.acquire()  # what serve does
    try:
        assert is_locked(a.state)
        with pytest.raises(ConfigError) as refused:
            InstanceLock(a.state).acquire()
        assert "already used by another instance" in str(refused.value)
        assert str(tmp_path) not in str(refused.value)  # names the folder, not its path
        assert (a.state / "run").stat().st_mode & 0o777 == 0o700
        assert (a.state / "run" / "instance.lock").stat().st_mode & 0o777 == 0o600
        InstanceLock(tmp_path / "other-state").acquire()  # another folder is free
    finally:
        first.release()
    assert not is_locked(a.state)
    again = InstanceLock(a.state)
    again.acquire()  # released: the next start works
    again.release()


def test_a_short_look_at_the_lock_does_not_keep_serve_from_starting(tmp_path, monkeypatch):
    """is_locked() holds the lock for a moment; a start in that moment must not end with "already used"."""
    import fcntl

    from personal_agent import instance_lock

    looker = instance_lock.InstanceLock(tmp_path / "state")
    looker.acquire()
    waits = []

    def look_ends(seconds):
        waits.append(seconds)
        looker.release()

    monkeypatch.setattr(instance_lock.time, "sleep", look_ends)
    starting = instance_lock.InstanceLock(tmp_path / "state")
    starting.acquire()
    try:
        assert len(waits) == 1
        with open(tmp_path / "state" / "run" / "instance.lock", "rb") as other, pytest.raises(BlockingIOError):
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)  # and it really holds the lock now
    finally:
        starting.release()


def test_serve_refuses_a_state_folder_held_by_another_process(tmp_path):
    import subprocess
    import sys

    import personal_agent
    from personal_agent.instance_lock import InstanceLock

    state = tmp_path / "st"
    held = InstanceLock(state)
    held.acquire()
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path), "PA_STATE_DIR": str(state), "PA_PORT": "0",
           "PYTHONPATH": str(Path(personal_agent.__file__).resolve().parent.parent)}
    try:
        done = subprocess.run([sys.executable, "-m", "personal_agent", "serve"], env=env, capture_output=True,
                              text=True, timeout=30)
    finally:
        held.release()
    assert done.returncode != 0 and "already used by another instance" in done.stderr
    assert "Traceback" not in done.stderr


def test_serve_needs_an_explicit_state_folder(tmp_path):
    """S2 (MB630): no silent default folder for `serve`; other commands keep the default."""
    import subprocess
    import sys

    import personal_agent

    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path),
           "PYTHONPATH": str(Path(personal_agent.__file__).resolve().parent.parent)}
    done = subprocess.run([sys.executable, "-m", "personal_agent", "serve"], env=env, capture_output=True,
                          text=True, timeout=30)
    assert done.returncode == 2 and "PA_STATE_DIR" in done.stderr and "Traceback" not in done.stderr
    assert not (tmp_path / ".local").exists()  # nothing was created in the default place
    other = subprocess.run([sys.executable, "-m", "personal_agent", "status"], env=env, capture_output=True,
                           text=True, timeout=30)
    assert other.returncode == 0


# --- (e) module globals --------------------------------------------------------------------------------------


def test_module_level_state_is_not_keyed_by_instance_but_holds_no_instance_data():
    """Process-wide variables found by grep (MB630, Teil 1e); each is checked here, none carries instance data.

    - status._agent_cache: key = (claude binary, CLAUDE_CONFIG_DIR of the *process* environment), no state folder
    - auth._DUMMY: dummy password hash per scrypt cost, no data of an account
    - auth._SCRYPT_SLOTS: one limit of two parallel hashes per process, shared by instances of the same process
    - files._race_hook: test hook, None in production
    - config._ENVIRON: a ContextVar, set only inside Config.from_env
    """
    from personal_agent import files, status
    from personal_agent.config import _ENVIRON

    assert files._race_hook is None
    assert _ENVIRON.get() is None
    assert set(auth._DUMMY) <= {auth.SCRYPT_N, 2 ** 17, 2 ** 10}
    assert all(isinstance(key, tuple) and len(key) == 2 for key in status._agent_cache)  # (bin, config dir), no path of an instance
    # Config.from_env restores the context variable: two loads one after the other do not leak into each other
    one = Config.from_env({"PA_STATE_DIR": "/tmp/pa-test-one"})
    two = Config.from_env({"PA_STATE_DIR": "/tmp/pa-test-two"})
    assert one.state_dir != two.state_dir and _ENVIRON.get() is None


def test_the_hardened_mail_worker_is_one_per_instance(tmp_path):
    """Finding (MB630) closed by M1/B1: with PA_MAIL_WORKER_SERVICE=on a further instance names itself with
    PA_INSTANCE and gets its own system config, socket, worker state and user (mailconfig.worker_paths)."""
    from personal_agent.mailconfig import worker_paths

    def env(name, instance):
        return {"PA_STATE_DIR": str(tmp_path / name), "PA_MODULES": "mail", "PA_MAIL_WORKER_SERVICE": "on",
                "PA_INSTANCE": instance}

    a, b = Config.from_env(env("a", "")), Config.from_env(env("b", "studio"))
    assert a.mail_config != b.mail_config
    pa, pb = worker_paths(a.instance), worker_paths(b.instance)
    assert {pa.socket, pa.state_dir, pa.send_code_file} .isdisjoint({pb.socket, pb.state_dir, pb.send_code_file})
    assert pa.user != pb.user
