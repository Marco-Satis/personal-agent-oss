"""The hardened mail worker: its own system user behind a systemd socket, config under /etc, and the send code.

Nothing here needs root or the system user: the units are checked as the script writes them, the socket path
with the real worker behind a stand-in service, the send-code secret and its state live in tmp_path.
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
    CODE_FAILS_FILE,
    CODE_PERIOD_S,
    MAX_CODE_FAILS,
    PEER_UID_ENV,
    SendCode,
    CODE_FAIL_WINDOW_S,
    WorkerFailure,
    handle,
    main,
    make_code_record,
    new_code_command,
    peer_problem,
    system_mode,
    totp,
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
from personal_agent.mailconfig import worker_paths as real_paths

SECRET = b"12345678901234567890"  # the RFC 6238 test secret (appendix B, SHA-1)
NOW = 1_700_000_000.0


class Clock:
    def __init__(self, t=NOW):
        self.t = t

    def __call__(self):
        return self.t


def make_codes(root, secret=SECRET, max_fails=MAX_CODE_FAILS, now=NOW):
    state = root / "state"
    state.mkdir(parents=True)
    state.chmod(0o700)
    record = root / "send-code"
    record.write_text(make_code_record(secret) + "\n")
    record.chmod(0o600)
    return SendCode(record, state, max_fails=max_fails, clock=Clock(now))


def code_at(codes, steps=0):
    """The app's code `steps` time steps away from the store's clock."""
    return totp(SECRET, int(codes.clock()) // CODE_PERIOD_S + steps)


def wrong_code(codes):
    window = {code_at(codes, k) for k in (-1, 0, 1)}
    return next(c for c in ("000000", "111111", "999999") if c not in window)


def state(codes):
    path = codes.state_dir / CODE_FAILS_FILE
    return path.read_text().split() if path.exists() else []


# --- the send code ---------------------------------------------------------------------------------


@pytest.mark.parametrize(("t", "code"), [(59, "94287082"), (1111111109, "07081804"), (1111111111, "14050471"),
                                         (1234567890, "89005924"), (2000000000, "69279037"),
                                         (20000000000, "65353130")])
def test_totp_matches_the_rfc_6238_vectors(t, code):
    assert totp(SECRET, t // 30, digits=8) == code
    assert totp(SECRET, t // 30) == code[-6:]  # the apps show the last 6 digits


def test_the_record_is_the_secret_in_base32_as_the_apps_take_it():
    assert make_code_record(SECRET) == "totp-sha1$6$30$GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"


@pytest.mark.parametrize("secret", [b"", b"x" * 19, b"x" * 21, "12345678901234567890", None])
def test_make_code_record_takes_only_20_bytes(secret):
    with pytest.raises(ValueError):
        make_code_record(secret)


def test_the_current_code_passes_once(tmp_path):
    codes = make_codes(tmp_path)
    codes.check(code_at(codes))
    assert state(codes) == ["0", str(int(NOW) // 30)]
    for _ in range(MAX_CODE_FAILS + 1):
        with pytest.raises(WorkerFailure) as err:
            codes.check(code_at(codes))  # read off the screen and tried again: refused
        assert err.value.code == "pin_used"  # and never counted, so the owner cannot lock himself out
    assert state(codes)[0] == "0"


@pytest.mark.parametrize(("steps", "passes"), [(-2, False), (-1, True), (0, True), (1, True), (2, False)])
def test_one_step_either_side_passes_and_no_more(tmp_path, steps, passes):
    codes = make_codes(tmp_path)
    if passes:
        codes.check(code_at(codes, steps))
        assert state(codes)[0] == "0"
    else:
        with pytest.raises(WorkerFailure) as err:
            codes.check(code_at(codes, steps))
        assert err.value.code == "pin_wrong"


def test_an_older_code_after_a_newer_one_is_refused(tmp_path):
    codes = make_codes(tmp_path)
    codes.check(code_at(codes, 1))
    with pytest.raises(WorkerFailure) as err:
        codes.check(code_at(codes, 0))
    assert err.value.code == "pin_used"


def test_the_next_step_works_again(tmp_path):
    codes = make_codes(tmp_path)
    codes.check(code_at(codes))
    codes.clock.t += CODE_PERIOD_S
    codes.check(code_at(codes))
    assert state(codes) == ["0", str(int(NOW) // 30 + 1)]


def test_a_missing_code_is_not_counted(tmp_path):
    codes = make_codes(tmp_path)
    for value in (None, "", 123456):
        with pytest.raises(WorkerFailure) as err:
            codes.check(value)
        assert err.value.code == "pin_required"
    assert state(codes) == []


def test_wrong_codes_lock_after_the_limit_and_the_right_one_no_longer_helps(tmp_path):
    codes = make_codes(tmp_path)
    found = []
    for _ in range(MAX_CODE_FAILS):
        with pytest.raises(WorkerFailure) as err:
            codes.check(wrong_code(codes))
        found.append(err.value.code)
    assert found == ["pin_wrong"] * (MAX_CODE_FAILS - 1) + ["pin_locked"]
    with pytest.raises(WorkerFailure) as err:
        codes.check(code_at(codes))
    assert err.value.code == "pin_locked" and state(codes)[0] == str(MAX_CODE_FAILS)


def test_a_right_code_does_not_reset_the_count(tmp_path):
    codes = make_codes(tmp_path)
    for _ in range(2):
        with pytest.raises(WorkerFailure):
            codes.check(wrong_code(codes))
    assert state(codes)[0] == "2"
    codes.check(code_at(codes))
    assert state(codes)[0] == "2"


def test_the_lock_opens_after_a_day(tmp_path):
    codes = make_codes(tmp_path)
    for _ in range(MAX_CODE_FAILS):
        with pytest.raises(WorkerFailure):
            codes.check(wrong_code(codes))
    codes.clock.t += CODE_FAIL_WINDOW_S - 60
    with pytest.raises(WorkerFailure) as err:
        codes.check(code_at(codes))
    assert err.value.code == "pin_locked"
    codes.clock.t += 120
    codes.check(code_at(codes))
    assert state(codes)[0] == "0"


def test_the_state_of_an_older_worker_is_taken_over(tmp_path):
    codes = make_codes(tmp_path)
    (codes.state_dir / CODE_FAILS_FILE).write_text("2 5\n")
    codes.check(code_at(codes))
    assert state(codes)[0] == "2"


@pytest.mark.parametrize("guess", ["short", "spaced", "fullwidth", "long"])
def test_malformed_codes_are_wrong_codes(tmp_path, guess):
    codes = make_codes(tmp_path)
    right = code_at(codes)
    value = {"short": right[:5], "spaced": right + " ",
             "fullwidth": right.translate({ord(d): 0xFF10 + int(d) for d in "0123456789"}),
             "long": right * 50}[guess]
    with pytest.raises(WorkerFailure) as err:
        codes.check(value)
    assert err.value.code == "pin_wrong" and state(codes)[0] == "1"


@pytest.mark.parametrize("broken", ["garbage", "3", "1 2 3", "-1 5"])
def test_a_broken_state_locks(tmp_path, broken):
    codes = make_codes(tmp_path)
    (codes.state_dir / CODE_FAILS_FILE).write_text(broken)
    with pytest.raises(WorkerFailure) as err:
        codes.check(code_at(codes))
    assert err.value.code == "pin_locked"


@pytest.mark.parametrize("damage", ["missing", "group_readable", "garbage", "old_pin_record", "short_secret",
                                    "symlink"])
def test_an_unusable_record_means_no_sending(tmp_path, damage):
    codes = make_codes(tmp_path)
    if damage == "missing":
        codes.record_file.unlink()
    elif damage == "group_readable":
        codes.record_file.chmod(0o640)
    elif damage == "garbage":
        codes.record_file.write_text("246801\n")
    elif damage == "old_pin_record":
        codes.record_file.write_text("pbkdf2-sha256$600000$c2FsdA==$aGFzaA==\n")
    elif damage == "short_secret":
        codes.record_file.write_text("totp-sha1$6$30$GEZDGNBVGY3TQOJQ\n")
    else:
        real = tmp_path / "real-code"
        codes.record_file.rename(real)
        codes.record_file.symlink_to(real)
    with pytest.raises(WorkerFailure) as err:
        codes.check(code_at(codes))
    assert err.value.code == "send_disabled"


@pytest.mark.parametrize("damage", ["open_dir", "missing_dir", "state_symlink"])
def test_an_unsafe_state_means_no_sending(tmp_path, damage):
    codes = make_codes(tmp_path)
    if damage == "open_dir":
        codes.state_dir.chmod(0o755)
    elif damage == "missing_dir":
        codes.state_dir.rmdir()
    else:
        (tmp_path / "elsewhere").write_text("0 0")
        (codes.state_dir / CODE_FAILS_FILE).symlink_to(tmp_path / "elsewhere")
    with pytest.raises(WorkerFailure) as err:
        codes.check(code_at(codes))
    assert err.value.code == "send_disabled"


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
    response = handle(send_request(pin="123456"), send_config(smtp_server.port, certs), time.monotonic())
    assert response["errors"][0]["code"] == "send_disabled" and smtp_server.commands == []


@pytest.mark.parametrize(("pin", "code"), [(None, "pin_required"), ("wrong", "pin_wrong")])
def test_a_missing_or_wrong_code_stops_before_any_connection(tmp_path, smtp_server, certs, pin, code):
    codes = make_codes(tmp_path)
    fields = {} if pin is None else {"pin": wrong_code(codes)}
    response = handle(send_request(**fields), send_config(smtp_server.port, certs), time.monotonic(),
                      send_pin=codes)
    # the IMAP port 993 is never contacted either: the code is checked before the reply lookup
    assert response["errors"][0]["code"] == code and smtp_server.commands == []


def test_the_worker_runs_as_the_person_here():
    assert system_mode() is False  # the test user is never the worker's own user


def test_the_worker_refuses_unknown_arguments():
    assert main(["--debug"]) == 2
    assert main(["hash-pin"]) == 2  # the old fixed PIN is gone


def new_code(monkeypatch, answers, clock=Clock()):
    """Runs `new-code` with the RFC secret instead of a random one and `answers` typed at the prompt."""
    typed = iter(answers)

    def prompt(text=""):
        answer = next(typed)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    monkeypatch.setattr("secrets.token_bytes", lambda n: SECRET[:n])
    monkeypatch.setattr("getpass.getpass", prompt)
    return new_code_command(clock=clock)


def test_new_code_prints_the_record_after_a_matching_code(monkeypatch, capsys):
    now = totp(SECRET, int(NOW) // CODE_PERIOD_S)
    assert new_code(monkeypatch, [" " + now + " "]) == 0
    out, err = capsys.readouterr()
    assert out.strip() == make_code_record(SECRET)
    assert "GEZD GNBV GY3T QOJQ GEZD GNBV GY3T QOJQ" in err  # typed into the app by hand
    assert "otpauth://totp/personal-agent:send?secret=GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ&" in err


def test_new_code_takes_the_code_of_a_neighbouring_step(monkeypatch, capsys):
    previous = totp(SECRET, int(NOW) // CODE_PERIOD_S - 1)
    assert new_code(monkeypatch, [previous]) == 0


def test_new_code_writes_nothing_after_three_wrong_codes(monkeypatch, capsys):
    window = {totp(SECRET, int(NOW) // CODE_PERIOD_S + k) for k in (-1, 0, 1)}
    wrong = next(c for c in ("000000", "111111", "999999") if c not in window)
    assert new_code(monkeypatch, [wrong, "12345", wrong]) == 2
    out, err = capsys.readouterr()
    assert out == "" and err.count("that code does not match") == 3


@pytest.mark.parametrize("stop", [EOFError(), KeyboardInterrupt()])
def test_new_code_stops_quietly_when_the_prompt_ends(monkeypatch, capsys, stop):
    assert new_code(monkeypatch, [stop]) == 2
    assert capsys.readouterr().out == ""


def test_main_runs_new_code(monkeypatch, capsys):
    monkeypatch.setattr("secrets.token_bytes", lambda n: SECRET[:n])
    monkeypatch.setattr("getpass.getpass",
                        lambda text="": totp(SECRET, int(time.time()) // CODE_PERIOD_S))
    assert main(["new-code"]) == 0
    assert capsys.readouterr().out.strip() == make_code_record(SECRET)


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
              "PKG": str(INSTALLED_WORKER.parent), "STATE": str(WORKER_STATE_DIR), "1": uid, "LABEL": ""}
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


def test_a_service_that_hangs_up_after_a_complete_request_gave_no_answer(short_dir):
    """The worker may have died after it did the work: never "unavailable", which means nothing was started."""
    sock = short_dir / "worker.sock"
    fake_service(sock, lambda conn: conn.recv(65536))  # reads the whole request, then closes
    with pytest.raises(WorkerError) as err:
        WorkerClient(SYSTEM_CONFIG, 10, run_dir=short_dir, socket_path=sock).call("send", {})
    assert err.value.code == "no_answer"


def test_a_request_that_could_not_be_handed_over_is_unavailable(short_dir):
    sock = short_dir / "worker.sock"
    fake_service(sock, lambda conn: None)  # closes at once; a large request does not fit into the buffer
    with pytest.raises(WorkerError) as err:
        WorkerClient(SYSTEM_CONFIG, 10, run_dir=short_dir, socket_path=sock)._exchange(
            "send", b"x" * (8 * 1024 * 1024), 5)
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
    monkeypatch.setattr(mail_mod, "worker_uid", lambda user=WORKER_USER: None)
    assert WORKER_USER in worker_problem(config)
    monkeypatch.setattr(mail_mod, "worker_uid", lambda user=WORKER_USER: os.getuid())

    def use(installed, sock):  # the worker paths of the first instance, pointed at test files
        monkeypatch.setattr(mail_mod, "worker_paths", lambda instance="": dataclasses.replace(
            real_paths(instance), installed_worker=installed, socket=sock))

    use(tmp_path / "missing.py", WORKER_SOCKET)
    assert "install_mail_worker.sh" in worker_problem(config)
    installed = tmp_path / "mail_worker.py"
    installed.write_text("")
    conn = tmp_path / "pa_mail.json"
    conn.write_text("{}")
    conn.chmod(0o600)
    use(installed, tmp_path / "missing.sock")
    assert "not running" in worker_problem(dataclasses.replace(config, mail_config=conn))
    listening = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    short = Path(tempfile.mkdtemp(prefix="pa-", dir="/tmp"))
    try:
        listening.bind(str(short / "w.sock"))
        use(installed, short / "w.sock")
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


def test_check_sort_and_backlog_together_fit_the_hourly_limit():
    """A backlog batch must leave the check and the sorting after it their full share (seen 09.12.: 30 of 30
    starts used, every sort run after a check refused for an hour)."""
    assert (mail_mod.POLL_SPAWNS_PER_HOUR + mail_mod.SORT_SPAWNS_PER_HOUR + mail_mod.BACKLOG_SPAWNS_PER_HOUR
            <= mail_mod.SPAWNS_PER_HOUR)


# --- refused login: only the RFC 5530 code leaves the worker (09.12., web.de refused two accounts) ---


@pytest.mark.parametrize("arg,reason", [
    (b"[AUTHENTICATIONFAILED] Authentication failed.", "AUTHENTICATIONFAILED"),
    (b"[UNAVAILABLE] Temporary failure", "UNAVAILABLE"),
    ("b'[LIMIT] Too many logins'", "LIMIT"),
    (b"[ALERT] Bitte melden Sie sich im Webmailer an", "ALERT"),
    (b"[SECRETCODE] password=hunter2", None),  # unknown token: nothing leaves
    (b"Login failed: user marco@example.org", None),
    (b"", None),
])
def test_login_reason_passes_only_known_rfc5530_codes(arg, reason):
    from personal_agent.mail_worker import WorkerFailure, login_reason
    import imaplib
    assert login_reason(imaplib.IMAP4.error(arg)) == reason
    failure = WorkerFailure("auth", login_reason(imaplib.IMAP4.error(arg)))
    assert failure.code == "auth" and failure.reason == reason
    assert WorkerFailure("auth", "hunter2").reason is None


def test_serve_shows_only_a_well_formed_reason():
    from personal_agent.mail import _reason
    assert _reason("AUTHENTICATIONFAILED") == " [AUTHENTICATIONFAILED]"
    assert _reason("lower") == "" and _reason("A]B") == "" and _reason(None) == "" and _reason("X" * 30) == ""
