"""The hardened mail worker: its own system user behind a systemd socket, config under /etc, and the send PIN.

Nothing here needs root or the system user: the units are checked as the script writes them, the socket path
with the real worker behind a stand-in service, the PIN store lives in tmp_path.
"""

import dataclasses
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

from fake_smtp import FakeSMTP
from mail_helpers import PASSWORD, USER, account, certs, plain  # noqa: F401 - certs is a fixture
from personal_agent import mail as mail_mod
from personal_agent.config import Config, ConfigError
from personal_agent.mail import WorkerClient, WorkerError, worker_client, worker_problem
from personal_agent.mail_worker import (
    MAX_PIN_FAILS,
    PEER_UID_ENV,
    PIN_FAILS_FILE,
    SendPin,
    WorkerFailure,
    handle,
    main,
    make_pin_record,
    peer_problem,
    system_mode,
)
from personal_agent.mailconfig import (
    INSTALLED_WORKER,
    SYSTEM_CONFIG,
    SYSTEM_PYTHON,
    WORKER_SOCKET,
    WORKER_STATE_DIR,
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


def test_the_service_starts_the_copy_the_script_installs():
    text = SCRIPT.read_text()
    assert "ExecStart=$PY -I -S $PKG/mail_worker.py" in text
    assert script_value("PY") == SYSTEM_PYTHON
    assert script_value("PKG").replace("$OPT", script_value("OPT")) == str(INSTALLED_WORKER.parent)
    assert script_value("SOCKET") == str(WORKER_SOCKET)
    assert script_value("WORKER_USER") == WORKER_USER
    assert script_value("ETC") == str(SYSTEM_CONFIG.parent)
    assert script_value("STATE") == str(WORKER_STATE_DIR)
    assert f"Environment={PEER_UID_ENV}=$1" in text and "SocketMode=0600" in text and "Accept=yes" in text
    assert "sudoers" not in text.replace("OLD_SUDOERS=/etc/sudoers.d/", "")


def rendered_units(directory, uid="1001"):
    """The two unit files exactly as `install` writes them, with sample values."""
    text = SCRIPT.read_text()
    values = {"CALLER": "someone", "WORKER_USER": WORKER_USER, "SOCKET": str(WORKER_SOCKET), "PY": SYSTEM_PYTHON,
              "PKG": str(INSTALLED_WORKER.parent), "STATE": str(WORKER_STATE_DIR), "1": uid}
    names = {"SOCKET_UNIT": "personal-agent-mail.socket", "SERVICE_UNIT": "personal-agent-mail@.service"}
    paths = []
    for var, body in re.findall(r'cat >"\$UNITS/\$(\w+)\.new" <<EOF\n(.*?)\nEOF\n', text, re.S):
        path = directory / names[var]
        path.write_text(re.sub(r"\$(\w+)", lambda m: values[m.group(1)], body) + "\n")
        paths.append(path)
    assert [p.name for p in paths] == list(names.values())
    return paths


def test_the_units_pass_systemd_analyze_without_a_warning(tmp_path):
    if shutil.which("systemd-analyze") is None:
        pytest.skip("no systemd-analyze")
    paths = rendered_units(tmp_path)
    out = subprocess.run(["systemd-analyze", "verify", *map(str, paths)], capture_output=True, text=True,
                         cwd=tmp_path, timeout=60)
    # verify also reports unrelated units of this machine and exits 0 even on unknown keys: only ours count
    ours = [line for line in (out.stdout + out.stderr).splitlines() if "personal-agent-mail" in line]
    assert ours == []
    service = paths[1].read_text()
    for line in ("User=pa-mail", "StandardInput=socket", "StandardOutput=socket", "NoNewPrivileges=yes",
                 "ProtectSystem=strict", "ProtectHome=yes", f"ReadWritePaths={WORKER_STATE_DIR}", "RuntimeMaxSec=210"):
        assert line in service.splitlines()


def test_the_unit_outlives_the_worker_deadline():
    from personal_agent.mail_worker import ALARM_GRACE_S, MAX_DEADLINE_S

    runtime = int(re.search(r"RuntimeMaxSec=(\d+)", SCRIPT.read_text()).group(1))
    assert MAX_DEADLINE_S + ALARM_GRACE_S < runtime


# --- the worker answers only the agreed peer ------------------------------------------------------


def test_a_pipe_is_no_peer(monkeypatch):
    monkeypatch.delenv(PEER_UID_ENV, raising=False)
    read, write = os.pipe()
    try:
        assert peer_problem(read) is None
    finally:
        os.close(read)
        os.close(write)


def test_the_peer_must_be_the_agreed_user(monkeypatch):
    one, two = socket.socketpair()
    try:
        monkeypatch.delenv(PEER_UID_ENV, raising=False)
        assert peer_problem(two.fileno()) == f"{PEER_UID_ENV} is not set"
        monkeypatch.setenv(PEER_UID_ENV, str(os.getuid() + 1))
        assert peer_problem(two.fileno()) == "the peer is not the agreed user"
        monkeypatch.setenv(PEER_UID_ENV, str(os.getuid()))
        assert peer_problem(two.fileno()) is None
        two.getsockname()  # the fd is still open: peer_problem closed only its own duplicate
    finally:
        one.close()
        two.close()


@pytest.fixture
def mail_conf(tmp_path):
    conf = tmp_path / "mail.json"
    conf.write_text(json.dumps({"version": 1, "accounts": [account()]}))
    conf.chmod(0o600)
    return conf


def worker_env(conf, uid):
    return {"PATH": os.environ.get("PATH", "/usr/bin"), "PA_MAIL_CONFIG": str(conf), PEER_UID_ENV: str(uid)}


@pytest.mark.parametrize("uid_offset", [0, 1])
def test_the_worker_on_a_socket_answers_only_the_agreed_user(mail_conf, uid_offset):
    one, two = socket.socketpair()
    with one, two:
        proc = subprocess.Popen([sys.executable, "-I", "-S", str(mail_mod.WORKER_PATH)], stdin=two, stdout=two,
                                stderr=subprocess.DEVNULL, env=worker_env(mail_conf, os.getuid() + uid_offset))
        two.close()
        one.sendall(json.dumps({"protocol": 1, "command": "describe", "deadline_s": 10}).encode())
        one.shutdown(socket.SHUT_WR)
        try:
            out = b"".join(iter(lambda: one.recv(65536), b""))
        except ConnectionResetError:  # the refusing worker closes with the request unread: a reset, no data
            out = b""
        assert proc.wait(30) == (0 if uid_offset == 0 else 1)
    if uid_offset:
        assert out == b""  # a stranger gets nothing, not even an error code
    else:
        answer = json.loads(out)
        assert answer["ok"] is True and answer["accounts"][0]["name"] == "work" and PASSWORD not in out.decode()


# --- the client: through the service's socket ------------------------------------------------------


@pytest.fixture
def short_dir():
    directory = Path(tempfile.mkdtemp(prefix="pa-", dir="/tmp"))  # AF_UNIX paths are limited to 108 bytes
    yield directory
    shutil.rmtree(directory, ignore_errors=True)


def fake_service(path, handle, count=1):
    """Accept `count` connections on a Unix socket like systemd with Accept=yes; handle(conn) per connection."""
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(path))
    server.listen()

    def loop():
        with server:
            for _ in range(count):
                conn, _ = server.accept()
                with conn:
                    handle(conn)

    thread = threading.Thread(target=loop, daemon=True)
    thread.start()
    return thread


def test_the_client_talks_to_the_real_worker_through_a_socket(short_dir, mail_conf):
    def run_worker(conn):
        subprocess.run([sys.executable, "-I", "-S", str(mail_mod.WORKER_PATH)], stdin=conn, stdout=conn,
                       stderr=subprocess.DEVNULL, env=worker_env(mail_conf, os.getuid()), timeout=30)

    sock = short_dir / "worker.sock"
    fake_service(sock, run_worker)
    client = WorkerClient(Path("/nonexistent/never-read.json"), 10, run_dir=short_dir, socket_path=sock)
    response = client.call("describe", {})
    assert response["ok"] is True and response["accounts"][0]["name"] == "work"


def test_no_socket_is_unavailable(short_dir):
    client = WorkerClient(SYSTEM_CONFIG, 10, run_dir=short_dir, socket_path=short_dir / "missing.sock")
    with pytest.raises(WorkerError) as err:
        client.call("describe", {})
    assert err.value.code == "unavailable"


def test_a_service_that_hangs_up_without_an_answer_is_unavailable(short_dir):
    sock = short_dir / "worker.sock"
    fake_service(sock, lambda conn: conn.recv(65536))  # reads, then closes: no worker started
    with pytest.raises(WorkerError) as err:
        WorkerClient(SYSTEM_CONFIG, 10, run_dir=short_dir, socket_path=sock).call("send", {})
    assert err.value.code == "unavailable"


def test_a_silent_service_times_out(short_dir):
    sock = short_dir / "worker.sock"
    release = threading.Event()
    fake_service(sock, lambda conn: release.wait(10))
    client = WorkerClient(SYSTEM_CONFIG, 1, run_dir=short_dir, socket_path=sock)
    client.KILL_GRACE_S = 0.2
    started = time.monotonic()
    try:
        with pytest.raises(WorkerError) as err:
            client.call("describe", {})
    finally:
        release.set()
    assert err.value.code == "timeout" and time.monotonic() - started < 5


def test_too_much_output_is_refused(short_dir, monkeypatch):
    monkeypatch.setattr(mail_mod, "MAX_WORKER_OUTPUT", 1000)
    sock = short_dir / "worker.sock"
    fake_service(sock, lambda conn: (conn.recv(65536), conn.sendall(b"x" * 5000)))
    with pytest.raises(WorkerError) as err:
        WorkerClient(SYSTEM_CONFIG, 10, run_dir=short_dir, socket_path=sock).call("describe", {})
    assert err.value.code == "output_too_large"


def test_through_the_service_the_client_passes_no_config_path(tmp_path):
    client = WorkerClient(SYSTEM_CONFIG, 30, run_dir=tmp_path, socket_path=WORKER_SOCKET)
    assert client.socket_path == WORKER_SOCKET
    client = WorkerClient(tmp_path / "mail.json", 30, run_dir=tmp_path)
    assert client.argv()[1:3] == ["-I", "-S"] and client.environment()["PA_MAIL_CONFIG"] == str(tmp_path / "mail.json")


def test_a_crashing_child_is_still_a_crash(tmp_path):
    class Crash(WorkerClient):
        def argv(self):
            return [sys.executable, "-c", "import sys; sys.exit(1)"]

    with pytest.raises(WorkerError) as err:
        Crash(tmp_path / "mail.json", 10, run_dir=tmp_path).call("send", {})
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
    for name in ("PA_LANGUAGE", "PA_MODULES", "PA_MAIL_CONFIG", "PA_MAIL_WORKER_SERVICE"):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def test_the_switch_points_the_config_to_etc(base_config):
    base_config.setenv("PA_MAIL_WORKER_SERVICE", "on")
    config = Config.from_env()
    assert config.mail_worker_service is True and config.mail_config == SYSTEM_CONFIG
    assert worker_client(config).socket_path == WORKER_SOCKET


def test_the_switch_refuses_another_config_path(base_config, tmp_path):
    base_config.setenv("PA_MAIL_WORKER_SERVICE", "on")
    base_config.setenv("PA_MAIL_CONFIG", str(tmp_path / "mail.json"))
    with pytest.raises(ConfigError, match="PA_MAIL_WORKER_SERVICE"):
        Config.from_env()
    base_config.setenv("PA_MAIL_CONFIG", str(SYSTEM_CONFIG))
    assert Config.from_env().mail_config == SYSTEM_CONFIG


def test_the_switch_is_off_by_default(base_config):
    assert Config.from_env().mail_worker_service is False


def test_worker_problem_names_what_is_missing(base_config, tmp_path, monkeypatch):
    base_config.setenv("PA_MAIL_WORKER_SERVICE", "on")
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
    monkeypatch.setattr(mail_mod, "WORKER_SOCKET", tmp_path / "missing.sock")
    assert "not running" in worker_problem(dataclasses.replace(config, mail_config=conn))
    listening = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    short = Path(tempfile.mkdtemp(prefix="pa-", dir="/tmp"))
    try:
        listening.bind(str(short / "w.sock"))
        monkeypatch.setattr(mail_mod, "WORKER_SOCKET", short / "w.sock")
        assert worker_problem(dataclasses.replace(config, mail_config=conn)) is None
    finally:
        listening.close()
        shutil.rmtree(short, ignore_errors=True)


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
    assert error and "PA_MAIL_WORKER_SERVICE" in text
