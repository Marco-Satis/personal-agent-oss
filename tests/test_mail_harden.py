"""The hardened mail worker: its own system user through sudo, config under /etc, and the send PIN.

Nothing here runs sudo or needs the system user: the sudo path is checked through its argv and a stand-in
child, the PIN store lives in tmp_path.
"""

import dataclasses
import json
import os
import sys
import time

import pytest

from fake_smtp import FakeSMTP
from mail_helpers import PASSWORD, USER, account, certs, plain  # noqa: F401 - certs is a fixture
from personal_agent import mail as mail_mod
from personal_agent.config import Config, ConfigError
from personal_agent.mail import WorkerClient, WorkerError, worker_client, worker_problem
from personal_agent.mail_worker import (
    MAX_PIN_FAILS,
    PIN_FAILS_FILE,
    SendPin,
    WorkerFailure,
    handle,
    main,
    make_pin_record,
    system_mode,
)
from personal_agent.mailconfig import (
    INSTALLED_WORKER,
    SYSTEM_CONFIG,
    WORKER_USER,
    file_problem,
    parse_connector_config,
)

PIN = "246801"


def make_pins(root, pin=PIN, max_fails=MAX_PIN_FAILS):
    state = root / "state"
    state.mkdir(parents=True)
    state.chmod(0o700)
    record = root / "send-pin"
    record.write_text(make_pin_record(pin, iterations=1000) + "\n")
    record.chmod(0o600)
    return SendPin(record, state, max_fails=max_fails)


def fails(pins):
    path = pins.state_dir / PIN_FAILS_FILE
    return path.read_text().strip() if path.exists() else ""


# --- the PIN store ---------------------------------------------------------------------------------


def test_the_right_pin_passes_and_counts_nothing(tmp_path):
    pins = make_pins(tmp_path)
    pins.check(PIN)
    assert fails(pins) in ("", "0")


def test_a_missing_pin_is_not_counted(tmp_path):
    pins = make_pins(tmp_path)
    for value in (None, "", 123456):
        with pytest.raises(WorkerFailure) as err:
            pins.check(value)
        assert err.value.code == "pin_required"
    assert fails(pins) == ""


def test_wrong_pins_lock_after_the_limit_and_the_right_one_no_longer_helps(tmp_path):
    pins = make_pins(tmp_path)
    codes = []
    for _ in range(MAX_PIN_FAILS):
        with pytest.raises(WorkerFailure) as err:
            pins.check("000000")
        codes.append(err.value.code)
    assert codes == ["pin_wrong"] * (MAX_PIN_FAILS - 1) + ["pin_locked"]
    with pytest.raises(WorkerFailure) as err:
        pins.check(PIN)
    assert err.value.code == "pin_locked" and fails(pins) == str(MAX_PIN_FAILS)


def test_a_right_pin_resets_the_counter(tmp_path):
    pins = make_pins(tmp_path)
    for _ in range(2):
        with pytest.raises(WorkerFailure):
            pins.check("999999")
    assert fails(pins) == "2"
    pins.check(PIN)
    assert fails(pins) == "0"


@pytest.mark.parametrize("guess", ["24680", "246801 ", "２４６８０１", "x" * 500])
def test_malformed_pins_are_wrong_pins(tmp_path, guess):
    pins = make_pins(tmp_path)
    with pytest.raises(WorkerFailure) as err:
        pins.check(guess)
    assert err.value.code == "pin_wrong" and fails(pins) == "1"


def test_a_broken_counter_locks(tmp_path):
    pins = make_pins(tmp_path)
    (pins.state_dir / PIN_FAILS_FILE).write_text("garbage")
    with pytest.raises(WorkerFailure) as err:
        pins.check(PIN)
    assert err.value.code == "pin_locked"


@pytest.mark.parametrize("damage", ["missing", "group_readable", "garbage", "symlink"])
def test_an_unusable_record_means_no_sending(tmp_path, damage):
    pins = make_pins(tmp_path)
    if damage == "missing":
        pins.record_file.unlink()
    elif damage == "group_readable":
        pins.record_file.chmod(0o640)
    elif damage == "garbage":
        pins.record_file.write_text("246801\n")
    else:
        real = tmp_path / "real-pin"
        pins.record_file.rename(real)
        pins.record_file.symlink_to(real)
    with pytest.raises(WorkerFailure) as err:
        pins.check(PIN)
    assert err.value.code == "send_disabled"


@pytest.mark.parametrize("damage", ["open_dir", "missing_dir", "counter_symlink"])
def test_an_unsafe_counter_means_no_sending(tmp_path, damage):
    pins = make_pins(tmp_path)
    if damage == "open_dir":
        pins.state_dir.chmod(0o755)
    elif damage == "missing_dir":
        pins.state_dir.rmdir()
    else:
        (tmp_path / "elsewhere").write_text("0")
        (pins.state_dir / PIN_FAILS_FILE).symlink_to(tmp_path / "elsewhere")
    with pytest.raises(WorkerFailure) as err:
        pins.check(PIN)
    assert err.value.code == "send_disabled"


@pytest.mark.parametrize("pin", ["12345", "12a456", "1" * 33, "", None])
def test_make_pin_record_only_takes_6_to_32_digits(pin):
    with pytest.raises(ValueError):
        make_pin_record(pin, iterations=1000)


def test_the_record_holds_no_pin_and_differs_per_salt():
    one, two = make_pin_record(PIN, iterations=1000), make_pin_record(PIN, iterations=1000)
    assert one != two and PIN not in one and one.startswith("pbkdf2-sha256$1000$")


# --- the worker's send command with and without the hardened setup ---------------------------------


@pytest.fixture
def smtp_server(certs):
    srv = FakeSMTP(str(certs.cert), str(certs.key), user=USER, password=PASSWORD)
    yield srv
    srv.close()


def send_config(port, certs):
    return parse_connector_config(json.dumps({"version": 1, "accounts": [account(
        port=993, ca_file=certs.ca, address="me@example.org", smtp_host="127.0.0.1", smtp_port=port,
        allow_send=True)]}).encode())


def send_request(**fields):
    return {"protocol": 1, "command": "send", "deadline_s": 10, "account": "work", "to": "alice@example.net",
            "subject": "Re: x", "body": "ok", "reply_to_mail": {"folder": "INBOX", "uidvalidity": 1, "uid": 1},
            **fields}


def test_without_the_hardened_setup_the_worker_never_sends(smtp_server, certs):
    response = handle(send_request(pin=PIN), send_config(smtp_server.port, certs), time.monotonic())
    assert response["errors"][0]["code"] == "send_disabled" and smtp_server.commands == []


@pytest.mark.parametrize(("pin", "code"), [(None, "pin_required"), ("111111", "pin_wrong")])
def test_a_missing_or_wrong_pin_stops_before_any_connection(tmp_path, smtp_server, certs, pin, code):
    fields = {} if pin is None else {"pin": pin}
    response = handle(send_request(**fields), send_config(smtp_server.port, certs), time.monotonic(),
                      send_pin=make_pins(tmp_path))
    # the IMAP port 993 is never contacted either: the PIN is checked before the reply lookup
    assert response["errors"][0]["code"] == code and smtp_server.commands == []


def test_the_worker_runs_as_the_person_here():
    assert system_mode() is False  # the test user is never the worker's own user


def test_the_worker_refuses_unknown_arguments():
    assert main(["--debug"]) == 2


def test_hash_pin_prints_one_record_and_never_the_pin(monkeypatch, capsys):
    answers = iter([PIN, PIN])
    monkeypatch.setattr("getpass.getpass", lambda prompt="": next(answers))
    assert main(["hash-pin"]) == 0
    out = capsys.readouterr().out.strip()
    assert out.startswith("pbkdf2-sha256$600000$") and PIN not in out


def test_hash_pin_refuses_two_different_pins(monkeypatch, capsys):
    answers = iter([PIN, "135791"])
    monkeypatch.setattr("getpass.getpass", lambda prompt="": next(answers))
    assert main(["hash-pin"]) == 2
    assert capsys.readouterr().out == ""


# --- the install script matches the code -----------------------------------------------------------


SCRIPT = __import__("pathlib").Path(__file__).resolve().parents[1] / "scripts" / "install_mail_worker.sh"


def script_value(name):
    for line in SCRIPT.read_text().splitlines():
        if line.startswith(f"{name}="):
            return line.split("=", 1)[1].strip('"')
    raise AssertionError(name)


def test_the_script_copies_exactly_the_modules_the_worker_loads():
    import subprocess

    src = SCRIPT.parents[1] / "src"
    code = ("import sys; sys.path.append(sys.argv[1]); import personal_agent.mail_worker; "
            "print(' '.join(sorted(m for m in sys.modules if m.startswith('personal_agent'))))")
    out = subprocess.run([sys.executable, "-I", "-S", "-c", code, str(src)], capture_output=True, text=True,
                         check=True).stdout.split()
    loaded = {"__init__.py" if m == "personal_agent" else m.split(".", 1)[1] + ".py" for m in out}
    assert loaded == set(script_value("MODULES").split())


def test_the_sudo_rule_is_the_command_the_client_starts(tmp_path):
    pkg = script_value("PKG").replace("$OPT", script_value("OPT"))
    assert f"{script_value('PY')} -I -S {pkg}/mail_worker.py".split() == \
        WorkerClient(SYSTEM_CONFIG, 30, run_dir=tmp_path, sudo=True).argv()[4:]
    assert script_value("WORKER_USER") == WORKER_USER
    assert script_value("ETC") == str(SYSTEM_CONFIG.parent)
    assert f"{script_value('STATE')}" == str(__import__("personal_agent.mailconfig").mailconfig.WORKER_STATE_DIR)
    assert 'NOPASSWD: $PY -I -S $PKG/mail_worker.py"' in SCRIPT.read_text()


# --- the parent: sudo start, environment, config owner ---------------------------------------------


def test_the_sudo_argv_is_exactly_the_sudo_rule(tmp_path):
    client = WorkerClient(SYSTEM_CONFIG, 30, run_dir=tmp_path, sudo=True)
    assert client.argv() == ["/usr/bin/sudo", "-n", "-u", WORKER_USER, "/usr/bin/python3", "-I", "-S",
                             str(INSTALLED_WORKER)]
    env = client.environment()
    assert "PA_MAIL_CONFIG" not in env


def test_without_sudo_nothing_changes(tmp_path):
    client = WorkerClient(tmp_path / "mail.json", 30, run_dir=tmp_path)
    assert client.argv()[1:3] == ["-I", "-S"] and client.environment()["PA_MAIL_CONFIG"] == str(tmp_path / "mail.json")


class EchoSudo(WorkerClient):
    """Stands in for sudo: a child that answers with its own working directory and environment names."""

    def __init__(self, *args, code=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.code = code

    def argv(self):
        if self.code is not None:
            return [sys.executable, "-c", f"import sys; sys.exit({self.code})"]
        script = ("import json, os, sys; sys.stdin.read(); print(json.dumps({'protocol': 1, 'ok': True, "
                  "'errors': [], 'cwd': os.getcwd(), 'env': sorted(os.environ)}))")
        return [sys.executable, "-c", script]


def test_through_sudo_the_child_starts_in_root_without_the_config_path(tmp_path):
    response = EchoSudo(SYSTEM_CONFIG, 10, run_dir=tmp_path, sudo=True).call("describe", {})
    assert response["cwd"] == "/" and "PA_MAIL_CONFIG" not in response["env"]


def test_a_sudo_refusal_is_unavailable_not_a_crash(tmp_path):
    # sudo -n exits 1 without output when the rule is missing: the worker never ran, a draft stays a draft
    with pytest.raises(WorkerError) as err:
        EchoSudo(SYSTEM_CONFIG, 10, run_dir=tmp_path, sudo=True, code=1).call("send", {})
    assert err.value.code == "unavailable"
    with pytest.raises(WorkerError) as err:
        EchoSudo(SYSTEM_CONFIG, 10, run_dir=tmp_path, sudo=False, code=1).call("send", {})
    assert err.value.code == "crashed"


def test_file_problem_checks_the_given_owner(tmp_path):
    conn = tmp_path / "mail.json"
    conn.write_text("{}")
    conn.chmod(0o600)
    assert file_problem(conn, owner=os.getuid()) is None
    assert WORKER_USER in file_problem(conn, owner=os.getuid() + 1)
    assert file_problem(conn) is None


@pytest.fixture
def base_config(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PA_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("PA_VAULT_DIR", str(tmp_path / "vault"))
    for name in ("PA_LANGUAGE", "PA_MODULES", "PA_MAIL_CONFIG", "PA_MAIL_WORKER_SUDO"):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def test_the_switch_points_the_config_to_etc(base_config):
    base_config.setenv("PA_MAIL_WORKER_SUDO", "on")
    config = Config.from_env()
    assert config.mail_worker_sudo is True and config.mail_config == SYSTEM_CONFIG
    assert worker_client(config).sudo is True


def test_the_switch_refuses_another_config_path(base_config, tmp_path):
    base_config.setenv("PA_MAIL_WORKER_SUDO", "on")
    base_config.setenv("PA_MAIL_CONFIG", str(tmp_path / "mail.json"))
    with pytest.raises(ConfigError, match="PA_MAIL_WORKER_SUDO"):
        Config.from_env()
    base_config.setenv("PA_MAIL_CONFIG", str(SYSTEM_CONFIG))
    assert Config.from_env().mail_config == SYSTEM_CONFIG


def test_the_switch_is_off_by_default(base_config):
    assert Config.from_env().mail_worker_sudo is False


def test_worker_problem_names_what_is_missing(base_config, tmp_path, monkeypatch):
    base_config.setenv("PA_MAIL_WORKER_SUDO", "on")
    config = Config.from_env()
    monkeypatch.setattr(mail_mod, "worker_uid", lambda: None)
    assert WORKER_USER in worker_problem(config)
    monkeypatch.setattr(mail_mod, "worker_uid", lambda: os.getuid())
    monkeypatch.setattr(mail_mod, "INSTALLED_WORKER", tmp_path / "missing.py")
    assert "install_mail_worker.sh" in worker_problem(config)
    installed = tmp_path / "mail_worker.py"
    installed.write_text("")
    conn = tmp_path / "pa_mail.json"
    conn.write_text("{}")
    conn.chmod(0o600)
    monkeypatch.setattr(mail_mod, "INSTALLED_WORKER", installed)
    monkeypatch.setattr(mail_mod, "SUDO", sys.executable)
    assert worker_problem(dataclasses.replace(config, mail_config=conn)) is None


def test_sending_needs_the_hardened_worker(base_config, tmp_path):
    conn = tmp_path / "mail.json"
    conn.write_text("{}")
    conn.chmod(0o600)
    base_config.setenv("PA_MAIL_CONFIG", str(conn))
    base_config.setenv("PA_MAIL_SEND", "on")
    config = Config.from_env()

    class NoWorker:
        def call(self, *args, **kwargs):
            raise AssertionError("the worker must not start")

    svc = mail_mod.MailService(config, NoWorker(), mail_mod.MailCache(config.state_dir))
    text, error = svc.send_draft("abc", lambda summary: True)
    assert error and "PA_MAIL_WORKER_SUDO" in text
