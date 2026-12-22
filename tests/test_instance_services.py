"""M1/B1 (MB630): names and paths of the hardened mail worker per instance, the units, and swappable connections.

Nothing here touches the host: no sudo, no systemd, no real account. The install script is only asked for `names`.
"""
from __future__ import annotations

import dataclasses
import itertools
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from test_web_connections import make_app  # noqa: F401 - helper, not a fixture
from test_web_auth import call, fast_scrypt  # noqa: F401 - fast_scrypt is an autouse fixture there

from personal_agent import connections, settings
from personal_agent.config import Config, ConfigError
from personal_agent.mailconfig import (
    INSTALLED_WORKER,
    SEND_CODE_FILE,
    SYSTEM_CONFIG,
    WORKER_SOCKET,
    WORKER_STATE_DIR,
    WORKER_USER,
    check_instance,
    worker_paths,
)

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "install_mail_worker.sh"
UNIT_DIR = ROOT / "deploy" / "systemd"

GOOD = ["a", "studio", "x1", "a-b", "abc-def-1", "z" * 24, "a1-b2-c3"]
BAD = ["", "A", "Studio", "1a", "-a", "a-", "a--", "a_b", "a b", "a/b", "../x", "a..b", "a.b", "a\n", "a" * 25,
       "ä", "a\x00b", "/etc", "~"]


# --- one place derives the names -------------------------------------------------------------------------------


def test_the_first_instance_keeps_the_historic_names():
    paths = worker_paths("")
    assert (WORKER_USER, str(SYSTEM_CONFIG), str(SEND_CODE_FILE), str(WORKER_STATE_DIR), str(INSTALLED_WORKER),
            str(WORKER_SOCKET)) == ("pa-mail", "/etc/personal-agent/pa_mail.json", "/etc/personal-agent/send-code",
                                    "/var/lib/personal-agent-mail", "/opt/personal-agent/personal_agent/mail_worker.py",
                                    "/run/personal-agent-mail/worker.sock")
    assert (paths.socket_unit, paths.service_unit) == ("personal-agent-mail.socket", "personal-agent-mail@.service")
    assert paths.user == WORKER_USER and paths.system_config == SYSTEM_CONFIG


@pytest.mark.parametrize("name", GOOD)
def test_good_instance_names_are_accepted(name):
    assert check_instance(name) == name
    paths = worker_paths(name)
    assert paths.user == f"pa-mail-{name}" and len(paths.user) <= 32
    assert paths.system_config == Path(f"/etc/personal-agent-{name}/pa_mail.json")


@pytest.mark.parametrize("name", [b for b in BAD if b])
def test_bad_instance_names_are_refused(name):
    with pytest.raises(ValueError):
        check_instance(name)
    with pytest.raises(ValueError):
        worker_paths(name)


def _all_values(paths):
    values = []
    for field in dataclasses.fields(paths):
        if field.name != "instance":
            values.append(str(getattr(paths, field.name)))
    return values


def test_two_instances_never_share_a_user_file_socket_or_unit():
    names = ["", *GOOD, "mail", "personal-agent", "pa-mail", "studio-2", "studio"[:-1]]
    names = list(dict.fromkeys(names))
    by_field: dict[str, dict[str, str]] = {}
    for name in names:
        paths = worker_paths(name)
        for field in dataclasses.fields(paths):
            if field.name == "instance":
                continue
            value = str(getattr(paths, field.name))
            owner = by_field.setdefault(field.name, {}).setdefault(value, name)
            assert owner == name, f"{field.name} is shared by {owner!r} and {name!r}: {value}"
    # no value of one field equals a value of another field of another instance (a user is never a directory...)
    for a, b in itertools.combinations(names, 2):
        assert not set(_all_values(worker_paths(a))) & set(_all_values(worker_paths(b)))


def test_no_instance_name_builds_a_path_outside_its_roots():
    for name in GOOD:
        paths = worker_paths(name)
        for value in _all_values(paths):
            assert ".." not in Path(value).parts and "\0" not in value and "\n" not in value
        assert paths.etc_dir.parent == Path("/etc") and paths.opt_dir.parent == Path("/opt")
        assert paths.state_dir.parent == Path("/var/lib") and paths.socket.parent.parent == Path("/run")
        assert "/" not in paths.user and "/" not in paths.socket_unit and "/" not in paths.service_unit


# --- Config -----------------------------------------------------------------------------------------------------


def env(tmp_path, name, **extra):
    return {"PA_STATE_DIR": str(tmp_path / (name or "first")), "PA_MODULES": "mail", "PA_MAIL_WORKER_SERVICE": "on",
            **({"PA_INSTANCE": name} if name else {}), **extra}


def test_pa_instance_selects_the_worker_config(tmp_path):
    first, other = Config.from_env(env(tmp_path, "")), Config.from_env(env(tmp_path, "studio"))
    assert first.instance == "" and first.mail_config == SYSTEM_CONFIG  # unchanged for the running installation
    assert other.instance == "studio" and other.mail_config == Path("/etc/personal-agent-studio/pa_mail.json")
    assert other.mail_config != first.mail_config


def test_an_instance_refuses_the_config_of_another(tmp_path):
    with pytest.raises(ConfigError, match="PA_MAIL_WORKER_SERVICE=on"):
        Config.from_env(env(tmp_path, "studio", PA_MAIL_CONFIG=str(SYSTEM_CONFIG)))


@pytest.mark.parametrize("name", ["../x", "A", "a-", "a" * 25, "a b"])
def test_a_bad_pa_instance_stops_the_start(tmp_path, name):
    with pytest.raises(ConfigError, match="PA_INSTANCE"):
        Config.from_env({"PA_STATE_DIR": str(tmp_path / "s"), "PA_INSTANCE": name})


def test_the_app_cannot_change_the_instance_name():
    assert "PA_INSTANCE" not in settings.EDITABLE


def test_the_client_of_each_instance_connects_to_its_own_socket(tmp_path):
    from personal_agent.mail import worker_client

    config = Config.from_env(env(tmp_path, "studio"))
    assert worker_client(config).socket_path == Path("/run/personal-agent-mail-studio/worker.sock")
    assert worker_client(Config.from_env(env(tmp_path, ""))).socket_path == WORKER_SOCKET


# --- the install script derives the same names -----------------------------------------------------------------


def script_names(*args):
    out = subprocess.run(["sh", str(SCRIPT), *args, "names"], capture_output=True, text=True, timeout=30)
    values = dict(line.split("=", 1) for line in out.stdout.splitlines())
    return out.returncode, values, out.stderr


@pytest.mark.parametrize("name", ["", *GOOD])
def test_the_script_derives_what_the_code_derives(name):
    code, values, _ = script_names("--instance", name) if name else script_names()
    paths = worker_paths(name)
    assert code == 0
    assert values["WORKER_USER"] == paths.user
    assert values["ETC"] == str(paths.etc_dir) and values["STATE"] == str(paths.state_dir)
    assert values["PKG"] == str(paths.installed_worker.parent) and values["OPT"] == str(paths.opt_dir)
    assert values["SOCKET"] == str(paths.socket)
    assert (values["SOCKET_UNIT"], values["SERVICE_UNIT"]) == (paths.socket_unit, paths.service_unit)


@pytest.mark.parametrize("name", [b for b in BAD if b and "\n" not in b and "\0" not in b])
def test_the_script_refuses_what_the_code_refuses(name):
    code, values, stderr = script_names("--instance", name)
    assert code != 0 and not values and "instance name" in stderr


def test_the_script_takes_the_instance_from_the_variable_too():
    out = subprocess.run(["sh", str(SCRIPT), "names"], capture_output=True, text=True, timeout=30,
                         env={"PATH": "/usr/bin:/bin", "PA_INSTANCE": "x1"})
    assert "WORKER_USER=pa-mail-x1" in out.stdout.splitlines()


def render_units(directory, instance=""):
    """The unit files as `install` writes them (heredocs plus the appended Environment line), sample values."""
    text = SCRIPT.read_text()
    _, names, _ = script_names("--instance", instance) if instance else script_names()
    values = {**names, "CALLER": "someone", "PY": "/usr/bin/python3", "LABEL": f" ({instance})" if instance else "",
              "1": "1001"}
    paths = {}
    for var, body in re.findall(r'cat >"\$UNITS/\$(\w+)\.new" <<EOF\n(.*?)\nEOF\n', text, re.S):
        out = re.sub(r"\$(\w+)", lambda m: values[m.group(1)], body) + "\n"
        if var == "SERVICE_UNIT" and instance:
            assert 'echo "Environment=PA_INSTANCE=$INSTANCE" >>"$UNITS/$SERVICE_UNIT.new"' in text
            out += f"Environment=PA_INSTANCE={instance}\n"
        path = directory / values[var]
        path.write_text(out)
        paths[var] = path
    return paths


def test_the_units_of_the_first_instance_are_the_historic_ones(tmp_path):
    units = render_units(tmp_path)
    socket_text, service = units["SOCKET_UNIT"].read_text(), units["SERVICE_UNIT"].read_text()
    assert "Description=personal-agent mail worker socket\n" in socket_text
    assert "Description=personal-agent mail worker (one request)\n" in service
    assert "ListenStream=/run/personal-agent-mail/worker.sock" in socket_text
    assert "User=pa-mail\n" in service and "ReadWritePaths=/var/lib/personal-agent-mail\n" in service
    assert "PA_INSTANCE" not in socket_text + service  # nothing new for the running installation


def test_the_units_of_two_instances_do_not_overlap(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir(), b.mkdir()
    one, two = render_units(a, "studio"), render_units(b, "kunde-2")
    assert {p.name for p in one.values()}.isdisjoint({p.name for p in two.values()})
    assert {p.name for p in one.values()}.isdisjoint({"personal-agent-mail.socket", "personal-agent-mail@.service"})
    s1, s2 = one["SERVICE_UNIT"].read_text(), two["SERVICE_UNIT"].read_text()
    assert "User=pa-mail-studio\n" in s1 and "ReadWritePaths=/var/lib/personal-agent-mail-studio\n" in s1
    assert "Environment=PA_INSTANCE=studio\n" in s1 and "Environment=PA_INSTANCE=kunde-2\n" in s2
    assert "ListenStream=/run/personal-agent-mail-studio/worker.sock" in one["SOCKET_UNIT"].read_text()
    assert not {line for line in s1.splitlines() if "studio" in line} & {line for line in s2.splitlines()}


def test_the_worker_reads_the_variable_the_unit_sets():
    from personal_agent import mail_worker

    assert mail_worker.INSTANCE_ENV == "PA_INSTANCE"
    assert "Environment=PA_INSTANCE=$INSTANCE" in SCRIPT.read_text()
    assert mail_worker.system_mode(worker_paths("studio").user) is False  # the test user is nobody's worker


def test_the_script_never_names_another_instance():
    text = SCRIPT.read_text()
    assert not re.search(r"personal-agent-mail-[a-z]", text.replace("personal-agent-mail-$INSTANCE", "").replace(
        "personal-agent-mail-studio", ""))  # no literal name of an instance outside the derivation


def test_the_instance_units_pass_systemd_analyze(tmp_path):
    if shutil.which("systemd-analyze") is None:
        pytest.skip("no systemd-analyze")
    paths = render_units(tmp_path, "studio")
    out = subprocess.run(["systemd-analyze", "verify", *map(str, paths.values())], capture_output=True, text=True,
                         cwd=tmp_path, timeout=60)
    ours = [line for line in (out.stdout + out.stderr).splitlines() if "personal-agent-mail" in line]
    assert ours == []


# --- the unit templates in deploy/systemd -----------------------------------------------------------------------


PLACEHOLDERS = {"INSTANCE", "REPO", "STATE_DIR", "ENV_FILE", "PORT", "WEB_PORT"}
SAMPLE = {"INSTANCE": "studio", "REPO": "/srv/repo", "STATE_DIR": "/srv/state/studio", "ENV_FILE": "/srv/studio.env",
          "PORT": "9001", "WEB_PORT": "9002"}


def templates():
    return sorted(UNIT_DIR.glob("*.in"))


def test_the_templates_are_there_and_use_only_known_placeholders():
    names = {p.name for p in templates()}
    assert names == {f"personal-agent-{role}.{kind}.in" for role, kind in (
        ("serve", "service"), ("watch", "service"), ("watch", "timer"), ("backup", "service"), ("backup", "timer"),
        ("probe", "service"), ("probe", "timer"))}
    for path in templates():
        used = set(re.findall(r"@([A-Z_]+)@", path.read_text()))
        assert used and used <= PLACEHOLDERS, path.name
        assert "@INSTANCE@" in path.read_text()


def test_the_templates_hold_no_values_or_secrets():
    for path in templates():
        for line in path.read_text().splitlines():
            if line.startswith("Environment="):  # only fixed names or placeholders
                value = line.split("=", 2)[2]
                assert re.fullmatch(r"@[A-Z_]+@(/src)?", value), (path.name, line)
            assert not re.search(r"(?i)token|password|secret|api[_-]?key", line.split("#")[0]), (path.name, line)
            assert "/home/" not in line, (path.name, line)


def test_rendered_templates_leave_no_placeholder_and_timers_point_at_their_service(tmp_path):
    for path in templates():
        text = path.read_text()
        for key, value in SAMPLE.items():
            text = text.replace(f"@{key}@", value)
        assert "@" not in re.sub(r"#.*", "", text), path.name
        match = re.search(r"^Unit=(.+)$", text, re.M)
        if path.name.endswith(".timer.in"):
            role = path.name.split(".")[0]
            assert match and match.group(1) == f"{role.removeprefix('personal-agent-').join(['personal-agent-', '-studio.service'])}"
    serve = (UNIT_DIR / "personal-agent-serve.service.in").read_text()
    assert "PA_STATE_DIR=@STATE_DIR@" in serve and "PA_INSTANCE=@INSTANCE@" in serve


def test_the_mail_worker_units_come_from_the_install_script_only():
    assert not list(UNIT_DIR.glob("*mail*"))  # one source for the worker units, no copy that could drift


# --- connections as swappable blocks -----------------------------------------------------------------------------


def cfg(state, **extra):
    return Config(state_dir=state, status_dir=state / "sessions", modules=("brief",), **extra)


@pytest.fixture
def registry(monkeypatch):
    monkeypatch.setattr(connections, "_REGISTRY", dict(connections._REGISTRY))
    return connections


def can_all(permission):
    return True


def test_mail_is_the_first_kind(registry):
    assert registry.kinds()[0] == "mail"


def test_a_new_kind_is_one_registration(registry):
    registry.register(connections.Connection("demo", "mail.read", lambda config, web: {"configured": True, "n": 1}))
    assert registry.kinds() == ("mail", "demo")
    blocks = registry.collect(cfg(Path("/nonexistent")), object(), can_all)
    assert blocks["demo"] == {"configured": True, "n": 1} and blocks["mail"]["configured"] is False


@pytest.mark.parametrize("kind", ["", "Mail", "1a", "a b", "a/b", "x" * 25, "ä"])
def test_a_bad_kind_name_is_refused(registry, kind):
    with pytest.raises(ValueError):
        registry.register(connections.Connection(kind, "mail.read", lambda c, w: {}))


def test_a_kind_cannot_be_replaced(registry):
    with pytest.raises(ValueError):
        registry.register(connections.Connection("mail", "mail.read", lambda c, w: {}))


def test_a_role_without_the_permission_sees_no_block(registry):
    registry.register(connections.Connection("demo", "files.view", lambda c, w: {"configured": True}))
    config = cfg(Path("/nonexistent"))
    assert registry.collect(config, object(), lambda p: p == "mail.read").keys() == {"mail"}
    assert registry.view("demo", config, object(), lambda p: False) is None
    assert registry.view("nope", config, object(), can_all) is None


def test_a_broken_view_does_not_break_the_others(registry):
    def broken(config, web):
        raise RuntimeError("secret detail that must not leave")

    registry.register(connections.Connection("demo", "mail.read", broken))
    blocks = registry.collect(cfg(Path("/nonexistent")), object(), can_all)
    assert blocks["demo"] == {"configured": True, "available": False}
    assert "mail" in blocks and "secret" not in str(blocks)


def test_each_instance_has_its_own_block(registry, tmp_path):
    seen = []
    registry.register(connections.Connection("demo", "mail.read", lambda c, w: seen.append(c.instance) or {"i": c.instance}))
    one = cfg(tmp_path / "a", instance="")
    two = cfg(tmp_path / "b", instance="studio")
    assert registry.collect(one, object(), can_all)["demo"] == {"i": ""}
    assert registry.collect(two, object(), can_all)["demo"] == {"i": "studio"}


def test_the_system_page_lists_every_registered_kind(registry, tmp_path):
    registry.register(connections.Connection("demo", "mail.read", lambda c, w: {"configured": True, "available": True}))
    server, base, config, session = make_app(tmp_path, ("brief",))
    try:
        body = call(base + "/api/system", headers=session)[2]
        assert set(body["connections"]) == {"mail", "demo"} and body["mail"] == body["connections"]["mail"]
        assert body["connections"]["demo"] == {"configured": True, "available": True}
    finally:
        server.shutdown()
        server.server_close()


def test_a_role_without_mail_sees_no_block_on_the_system_page(registry, tmp_path):
    registry.register(connections.Connection("demo", "mail.read", lambda c, w: {"configured": True}))
    server, base, config, session = make_app(tmp_path, ("brief", "mail"), role="device")
    try:
        body = call(base + "/api/system", headers=session)[2]
        assert body["connections"] == {} and body["mail"] is None
    finally:
        server.shutdown()
        server.server_close()
