"""F1: the feedback note from the app. Text is data: stored in one 0600 file, never in the audit line or the notice."""

import json
import threading

import pytest

from test_web_auth import ORIGIN, call, fast_scrypt, jar, set_up  # noqa: F401 - fast_scrypt is an autouse fixture
from personal_agent import cli
from personal_agent.audit import AUDIT_FILE
from personal_agent.config import Config
from personal_agent.feedback import (FEEDBACK_FILE, KEEP_LINES, MAX_TEXT, FeedbackError, add_feedback,
                                     clean_feedback_text, format_feedback, read_feedback)
from personal_agent.server import Agent
from personal_agent.telephony import FakeProvider
from personal_agent.web.listener import make_web_server
from personal_agent.web.routes import ROUTES

NOTE_TEXT = "Der Export hängt bei Seite 3 MARKER-4711"


class FakeNotifier:
    def __init__(self):
        self.sent = []

    def send(self, kind, build, *, key=None, exclude=()):
        self.sent.append((kind, build("ntfy"), key))


# --- the module ---------------------------------------------------------------------------------------------

def test_clean_text_removes_control_characters_and_keeps_lines():
    assert clean_feedback_text("a\x1b[31m b‮ c\r\n\r\n\r\n\r\nd\t") == "a[31m b c\n\nd"
    assert clean_feedback_text("  Zeile 1\r\nZeile 2  ") == "Zeile 1\nZeile 2"


@pytest.mark.parametrize("bad", [None, 5, b"x", ["x"], "", "   ", "\x00\x01", "x" * (MAX_TEXT + 1), "x" * 5000])
def test_bad_text_is_refused(bad):
    with pytest.raises(FeedbackError):
        clean_feedback_text(bad)


def test_exactly_the_limit_is_fine():
    assert len(clean_feedback_text("x" * MAX_TEXT)) == MAX_TEXT


@pytest.mark.parametrize("category", ["", "Fehler", "bug", None, 1, ["fehler"]])
def test_unknown_category_writes_nothing(tmp_path, category):
    with pytest.raises(FeedbackError):
        add_feedback(tmp_path, user="marco", role="owner", category=category, text="x")
    assert not (tmp_path / FEEDBACK_FILE).exists()


def test_file_is_private_and_capped(tmp_path):
    for i in range(KEEP_LINES + 7):
        add_feedback(tmp_path, user="marco", role="owner", category="lob", text=f"n{i}", now=1000 + i)
    path = tmp_path / FEEDBACK_FILE
    assert path.stat().st_mode & 0o777 == 0o600
    assert len(path.read_text(encoding="utf-8").splitlines()) == KEEP_LINES
    notes = read_feedback(tmp_path)
    assert notes[0]["text"] == "n7" and notes[-1]["text"] == f"n{KEEP_LINES + 6}"


def test_reading_checks_every_field_again(tmp_path):
    path = tmp_path / FEEDBACK_FILE
    good = {"ts": 1, "id": "abcd1234", "user": "marco", "role": "owner", "category": "wunsch", "text": "ok"}
    lines = [
        "not json",
        json.dumps({**good, "category": "evil"}),
        json.dumps({**good, "text": 5}),
        json.dumps({**good, "id": "../../x"}),
        json.dumps({**good, "text": "x\x1b[2Jy"}),
        json.dumps(good),
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    notes = read_feedback(tmp_path)
    assert notes and notes[-1]["text"] == "ok"
    assert all("\x1b" not in n["text"] for n in notes)
    assert all(n["category"] in ("fehler", "wunsch", "lob") for n in notes)
    assert [n["id"] for n in notes].count("?") == 1 and "../../x" not in json.dumps(notes)


def test_formatting_has_no_control_characters(tmp_path):
    add_feedback(tmp_path, user="marco", role="owner", category="fehler", text="a\x1b]0;x\x07b\n$(id)")
    out = format_feedback(read_feedback(tmp_path)[0])
    assert "\x1b" not in out and "\x07" not in out
    assert "$(id)" in out  # printed as data, nothing runs it


def test_a_line_with_an_impossible_time_does_not_hide_the_others(tmp_path):
    add_feedback(tmp_path, user="anna", role="owner", category="lob", text="kept", now=1_700_000_000)
    line = (tmp_path / FEEDBACK_FILE).read_text()
    broken = "".join(line.replace("1700000000", ts) for ts in ("Infinity", "-Infinity", "NaN", "1e400", "9" * 400, "-5", "1e15"))
    (tmp_path / FEEDBACK_FILE).write_text(broken + line)
    notes = read_feedback(tmp_path)
    assert [n["ts"] for n in notes] == [1_700_000_000] and "kept" in format_feedback(notes[0])


def test_missing_file_reads_as_empty(tmp_path):
    assert read_feedback(tmp_path / "nowhere") == []


# --- the route ----------------------------------------------------------------------------------------------

def _start(tmp_path, notifier):
    config = Config(state_dir=tmp_path / "state", status_dir=tmp_path / "sessions", port=0, web_port=0,
                    web_enabled=True, web_origin=ORIGIN)
    server = make_web_server(Agent(config, provider=FakeProvider(), notifier=notifier))
    threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    _, _, done, headers = set_up(base, config)
    return server, base, config, {"Cookie": jar(headers), "X-CSRF-Token": done["csrf"]}


@pytest.fixture
def app(tmp_path):
    notifier = FakeNotifier()
    server, base, config, session = _start(tmp_path, notifier)
    notifier.sent.clear()  # the sign-in notice of the set-up is not ours
    yield base, config, session, notifier
    server.shutdown()
    server.server_close()


def test_route_is_in_the_table_for_signed_in_sessions():
    rows = {(r.method, r.path): r.access for r in ROUTES}
    assert rows[("POST", "/api/feedback")] == "session"


def test_send_stores_audits_and_notifies_without_the_text(app):
    base, config, session, notifier = app
    code, _, body = call(base + "/api/feedback", "POST", {"category": "fehler", "text": NOTE_TEXT}, session)
    assert (code, body) == (200, {"ok": True})
    notes = read_feedback(config.state_dir)
    assert len(notes) == 1 and notes[0]["text"] == NOTE_TEXT
    assert notes[0]["category"] == "fehler" and notes[0]["user"] == "marco" and notes[0]["role"] == "owner"
    audit = (config.state_dir / AUDIT_FILE).read_text(encoding="utf-8")
    assert "feedback" in audit and notes[0]["id"] in audit
    assert "MARKER-4711" not in audit
    assert notifier.sent == [("security", "New feedback (fehler)", f"feedback:{notes[0]['id']}")]
    assert (config.state_dir / FEEDBACK_FILE).stat().st_mode & 0o777 == 0o600


def test_send_does_not_log_the_text(app, caplog):
    base, config, session, notifier = app
    with caplog.at_level("DEBUG"):
        call(base + "/api/feedback", "POST", {"category": "lob", "text": NOTE_TEXT}, session)
    assert "MARKER-4711" not in caplog.text


def test_without_login_nothing_is_stored(app):
    base, config, session, notifier = app
    code, _, _ = call(base + "/api/feedback", "POST", {"category": "lob", "text": "x"})
    assert code == 401
    assert read_feedback(config.state_dir) == [] and notifier.sent == []


def test_without_csrf_token_nothing_is_stored(app):
    base, config, session, notifier = app
    code, _, _ = call(base + "/api/feedback", "POST", {"category": "lob", "text": "x"}, {"Cookie": session["Cookie"]})
    assert code == 403
    assert read_feedback(config.state_dir) == []


def test_foreign_origin_is_refused(app):
    base, config, session, notifier = app
    code, _, _ = call(base + "/api/feedback", "POST", {"category": "lob", "text": "x"}, session,
                      origin="https://evil.example")
    assert code in (400, 403)
    assert read_feedback(config.state_dir) == []


@pytest.mark.parametrize("payload", [
    {}, {"category": "lob"}, {"text": "x"}, {"category": "lob", "text": "x", "extra": 1},
    {"category": "other", "text": "x"}, {"category": "lob", "text": 5}, {"category": ["lob"], "text": "x"},
    {"category": "lob", "text": ""}, {"category": "lob", "text": "  \x00 "},
    {"category": "lob", "text": "x" * (MAX_TEXT + 1)},
])
def test_invalid_requests_are_400_and_store_nothing(app, payload):
    base, config, session, notifier = app
    code, _, body = call(base + "/api/feedback", "POST", payload, session)
    assert code == 400 and body == {"error": "invalid request"}
    assert read_feedback(config.state_dir) == [] and notifier.sent == []


def test_rate_limit_stops_a_flood(app):
    base, config, session, notifier = app
    codes = [call(base + "/api/feedback", "POST", {"category": "lob", "text": f"n{i}"}, session)[0]
             for i in range(40)]
    assert 429 in codes and codes[0] == 200
    assert len(read_feedback(config.state_dir)) == codes.count(200)


def test_every_role_may_send_and_the_matrix_says_so():
    from personal_agent.roles import allowed
    assert all(allowed(role, "feedback.send") for role in ("owner", "office", "employee", "device"))
    assert not allowed("stranger", "feedback.send")


# --- the CLI ------------------------------------------------------------------------------------------------

def test_cli_list_prints_notes_as_data(tmp_path, capsys):
    add_feedback(tmp_path, user="marco", role="owner", category="wunsch", text="Bitte dunkler\n$(id)")
    config = Config(state_dir=tmp_path, status_dir=tmp_path / "s")
    args = cli.build_parser().parse_args(["feedback", "list"])
    assert cli._cmd_feedback(config, args) == 0
    out = capsys.readouterr().out
    assert "wunsch" in out and "    $(id)" in out
    args = cli.build_parser().parse_args(["feedback", "list", "--json"])
    assert cli._cmd_feedback(config, args) == 0
    assert json.loads(capsys.readouterr().out)[0]["category"] == "wunsch"


def test_cli_list_empty(tmp_path, capsys):
    args = cli.build_parser().parse_args(["feedback", "list"])
    assert cli._cmd_feedback(Config(state_dir=tmp_path, status_dir=tmp_path / "s"), args) == 0
    assert "no feedback yet" in capsys.readouterr().out
