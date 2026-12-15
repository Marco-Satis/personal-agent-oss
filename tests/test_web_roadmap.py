"""R1: the roadmap page's data route. Read only, owners only, one file named by PA_ROADMAP_FILE, path never shown."""

import json
import os
import threading
from pathlib import Path

import pytest
from test_web_approvals import FakeNotifier
from test_web_auth import ORIGIN, call, fast_scrypt, jar, set_up  # noqa: F401 - fast_scrypt is an autouse fixture

from personal_agent import roadmap
from personal_agent.config import Config
from personal_agent.remote import ApprovalInbox
from personal_agent.server import Agent
from personal_agent.settings import EDITABLE
from personal_agent.telephony import FakeProvider
from personal_agent.web import auth
from personal_agent.web.listener import make_web_server

GOOD = {
    "stand": "2026-01-02",
    "hinweis": "Demo note",
    "projekte": [
        {"name": "Alpha", "jetzt": ["Build the thing"], "naechstes": ["Ship it", "Then rest"],
         "spaeter": [{"text": "Move", "grund": "waiting", "ausloeser": "a date"}, "plain later"],
         "erledigt": ["Done one"]},
    ],
    "offene_mb": [{"nr": 12, "projekt": "Alpha", "titel": "Decide <b>x</b>", "dauer": "5 min"}],
}


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for key in EDITABLE:
        monkeypatch.delenv(key, raising=False)


@pytest.fixture
def app(tmp_path):
    config = Config(state_dir=tmp_path / "state", status_dir=tmp_path / "sessions", port=0, web_port=0,
                    web_enabled=True, web_origin=ORIGIN, modules=("brief",))
    inbox = ApprovalInbox(FakeNotifier(), "https://agent.tailnet.example", pin="731946")
    server = make_web_server(Agent(config, provider=FakeProvider(), approvals=inbox))
    threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    _, _, done, headers = set_up(base, config)
    session = {"Cookie": jar(headers), "X-CSRF-Token": done["csrf"]}
    yield base, session, config, tmp_path
    server.shutdown()
    server.server_close()


def get(base, session):
    return call(base + "/api/roadmap", headers=session)


def point_to(monkeypatch, path):
    monkeypatch.setenv("PA_ROADMAP_FILE", str(path))


def test_default_is_not_set_up(app):
    base, session, _, _ = app
    code, headers, body = get(base, session)
    assert code == 200 and body == {"configured": False}
    assert headers["Cache-Control"] == "no-store"


def test_empty_setting_counts_as_not_set_up(app, monkeypatch):
    base, session, _, _ = app
    monkeypatch.setenv("PA_ROADMAP_FILE", "   ")
    assert get(base, session)[2] == {"configured": False}


def test_no_session_is_refused(app):
    base, _, _, _ = app
    assert call(base + "/api/roadmap")[0] == 401


@pytest.mark.parametrize("role", ["office", "employee", "device"])
def test_only_owners_may_see_it(app, monkeypatch, role):
    base, session, config, tmp_path = app
    path = tmp_path / "r.json"
    path.write_text(json.dumps(GOOD))
    point_to(monkeypatch, path)
    auth.Accounts(config.state_dir).file.update(lambda data: data["users"]["marco"].update(role=role))
    code, _, body = get(base, session)
    assert code == 403 and body == {"error": "forbidden"}


def test_a_valid_file_is_shown_normalized(app, monkeypatch):
    base, session, _, tmp_path = app
    path = tmp_path / "r.json"
    path.write_text(json.dumps(GOOD))
    point_to(monkeypatch, path)
    code, _, body = get(base, session)
    assert code == 200 and body["configured"] and body["available"]
    assert body["stand"] == "2026-01-02" and body["note"] == "Demo note"
    project = body["projects"][0]
    assert project["name"] == "Alpha" and project["now"] == [{"text": "Build the thing", "until": ""}]
    assert project["next"] == [{"text": "Ship it", "until": ""}, {"text": "Then rest", "until": ""}]
    assert project["done"] == ["Done one"]
    assert project["later"] == [{"text": "Move", "reason": "waiting", "trigger": "a date", "until": ""},
                                {"text": "plain later", "reason": "", "trigger": "", "until": ""}]
    assert body["open"] == [{"nr": "12", "project": "Alpha", "title": "Decide <b>x</b>", "duration": "5 min",
                             "until": "", "condition": False}]


def test_the_deadline_note_is_passed_on_as_text(app, monkeypatch):
    base, session, _, tmp_path = app
    path = tmp_path / "r.json"
    path.write_text(json.dumps({**GOOD, "hinweis_fristen": "Latest dates\x1b, <b>not</b> fixed ones"}))
    point_to(monkeypatch, path)
    body = get(base, session)[2]
    assert body["deadline_note"] == "Latest dates , <b>not</b> fixed ones"  # control characters go, markup stays text
    path.write_text(json.dumps(GOOD))
    assert get(base, session)[2]["deadline_note"] == ""  # a file without the key: empty, never a failure


def test_the_path_never_appears_in_an_answer(app, monkeypatch):
    base, session, _, tmp_path = app
    secret_dir = tmp_path / "very-private-folder-name"
    secret_dir.mkdir()
    for target, content in ((secret_dir / "r.json", "{not json"), (secret_dir / "missing.json", None),
                            (secret_dir, None), (secret_dir / "ok.json", json.dumps(GOOD))):
        if content is not None:
            target.write_text(content)
        point_to(monkeypatch, target)
        code, _, body = get(base, session)
        assert code == 200
        assert "very-private-folder-name" not in json.dumps(body) and str(tmp_path) not in json.dumps(body)


def test_missing_file(app, monkeypatch):
    base, session, _, tmp_path = app
    point_to(monkeypatch, tmp_path / "nope.json")
    assert get(base, session)[2] == {"configured": True, "available": False, "reason": "missing"}


def test_garbage_json(app, monkeypatch):
    base, session, _, tmp_path = app
    path = tmp_path / "r.json"
    for text in ("{not json", "[1, 2]", '"just text"', "\x00\xff", ""):
        path.write_bytes(text.encode("latin-1"))
        point_to(monkeypatch, path)
        assert get(base, session)[2] == {"configured": True, "available": False, "reason": "invalid"}, repr(text)


def test_too_large_file(app, monkeypatch):
    base, session, _, tmp_path = app
    path = tmp_path / "r.json"
    path.write_text(json.dumps({"stand": "x" * (roadmap.MAX_FILE_BYTES + 10)}))
    point_to(monkeypatch, path)
    assert get(base, session)[2] == {"configured": True, "available": False, "reason": "invalid"}


def test_a_folder_is_not_read(app, monkeypatch):
    base, session, _, tmp_path = app
    point_to(monkeypatch, tmp_path)
    assert get(base, session)[2] == {"configured": True, "available": False, "reason": "unreadable"}


def test_a_fifo_is_not_read(app, monkeypatch):
    base, session, _, tmp_path = app
    fifo = tmp_path / "pipe"
    os.mkfifo(fifo)
    point_to(monkeypatch, fifo)
    assert get(base, session)[2] == {"configured": True, "available": False, "reason": "unreadable"}


def test_wrong_types_and_caps(app, monkeypatch):
    base, session, _, tmp_path = app
    data = {"stand": ["not", "text"], "hinweis": 5, "projekte": [
        "string", None, {"name": ""}, {"name": ["x"]},
        {"name": "Beta\x1b[31m\nname", "jetzt": "one single", "naechstes": {"a": 1}, "spaeter": 7,
         "erledigt": [None, 3, True, ["nested"], {"text": "from dict"}, "x" * 900]},
        {"name": "Gamma", "jetzt": [f"item {i}" for i in range(500)]},
    ], "offene_mb": ["x", {"titel": ""}, {"nr": None, "titel": "T", "projekt": 4, "dauer": {"a": 1}}]}
    path = tmp_path / "r.json"
    path.write_text(json.dumps(data))
    point_to(monkeypatch, path)
    code, _, body = get(base, session)
    assert code == 200 and body["available"]
    assert body["stand"] == "" and body["note"] == "5"
    assert len(body["projects"]) == 2  # strings, None and nameless entries are skipped
    beta, gamma = body["projects"]
    assert gamma["name"] == "Gamma"
    assert "\x1b" not in beta["name"] and "\n" not in beta["name"]
    assert beta["now"] == [{"text": "one single", "until": ""}] and beta["next"] == [] and beta["later"] == []
    assert beta["done"][0] == "3" and "from dict" in beta["done"] and max(map(len, beta["done"])) == 500
    assert True not in beta["done"] and "nested" not in beta["done"]
    assert len(gamma["now"]) == roadmap.MAX_LIST
    assert body["open"] == [{"nr": "", "project": "4", "title": "T", "duration": "", "until": "", "condition": False}]


def test_a_project_list_is_capped(app, monkeypatch):
    base, session, _, tmp_path = app
    path = tmp_path / "r.json"
    path.write_text(json.dumps({"projekte": [{"name": f"P{i}"} for i in range(300)]}))
    point_to(monkeypatch, path)
    assert len(get(base, session)[2]["projects"]) == roadmap.MAX_LIST


DEADLINES = {
    "projekte": [
        {"name": "Alpha",
         "jetzt": [{"text": "Now with date", "bis": "16.12.2026"}, {"text": "Now object only"}, "Now plain"],
         "naechstes": [{"text": "Next dated", "bis": "2026-12-20"}, {"bis": "17.12.2026"}, {"text": ["x"], "bis": 5}],
         "spaeter": [{"text": "Later", "grund": "g", "ausloeser": "a", "bis": "22.12.2026"}, {"text": "Later no date"}],
         "erledigt": ["Done"]},
    ],
    "offene_mb": [
        {"nr": "MB7", "projekt": "Alpha", "titel": "Dated", "dauer": "1 min"},
        {"nr": "8", "projekt": "Alpha", "titel": "Condition", "dauer": "2 min"},
        {"nr": 9, "projekt": "Alpha", "titel": "Not in the table", "dauer": "3 min"},
        {"nr": "mb 10", "projekt": "Alpha", "titel": "Case and space", "dauer": "4 min"},
    ],
    "fristen_mb": {"MB7": "2026-12-16", "mb8": "after <b>the</b> demo\x1b[31m", "MB10": "2026-02-30", "": "2026-01-01",
                   "MB11": None, "MB12": {"a": 1}},
    "fristen_mb_ohne": [],
}


def test_deadlines_are_shown_in_german_and_conditions_as_text(app, monkeypatch):
    base, session, _, tmp_path = app
    path = tmp_path / "r.json"
    path.write_text(json.dumps(DEADLINES))
    point_to(monkeypatch, path)
    body = get(base, session)[2]
    project = body["projects"][0]
    assert project["now"] == [{"text": "Now with date", "until": "16.12.2026"},
                              {"text": "Now object only", "until": ""}, {"text": "Now plain", "until": ""}]
    assert project["next"] == [{"text": "Next dated", "until": "20.12.2026"}]  # no text -> skipped, list text -> skipped
    assert project["later"][0] == {"text": "Later", "reason": "g", "trigger": "a", "until": "22.12.2026"}
    assert project["later"][1]["until"] == "" and project["done"] == ["Done"]
    dated, cond, absent, spaced = body["open"]
    assert (dated["nr"], dated["until"], dated["condition"]) == ("7", "16.12.2026", False)
    assert cond["condition"] is True and "\x1b" not in cond["until"] and cond["until"].startswith("after <b>the</b> demo")
    assert (absent["nr"], absent["until"], absent["condition"]) == ("9", "", False)
    # "mb 10" finds MB10; 30 February is no date, so it stays a condition text
    assert spaced["nr"] == "10" and spaced["until"] == "2026-02-30" and spaced["condition"] is True


def test_deadline_edge_cases_never_fail(app, monkeypatch):
    base, session, _, tmp_path = app
    path = tmp_path / "r.json"
    for table in (None, [], "text", 5, {"MB1": ["x"]}, {1: "2026-01-01"}, {"MB": "2026-01-01"}):
        path.write_text(json.dumps({"offene_mb": [{"nr": "MB1", "titel": "T"}], "fristen_mb": table}))
        point_to(monkeypatch, path)
        code, _, body = get(base, session)
        assert code == 200 and body["available"] and len(body["open"]) == 1, repr(table)
    # a numeric key (JSON keys are text, but be sure) and a plain numeric nr match
    path.write_text(json.dumps({"offene_mb": [{"nr": 1, "titel": "T"}], "fristen_mb": {"1": "2026-03-04"}}))
    assert get(base, session)[2]["open"][0]["until"] == "04.03.2026"


def test_deadline_texts_and_tables_are_capped(app, monkeypatch):
    base, session, _, tmp_path = app
    path = tmp_path / "r.json"
    table = {f"MB{i}": "2026-01-01" for i in range(2000)}
    table["MB1"] = "x" * 900
    path.write_text(json.dumps({"projekte": [{"name": "A", "jetzt": [{"text": "t", "bis": "y" * 900}]}],
                                "offene_mb": [{"nr": "1", "titel": "T"}, {"nr": "1999", "titel": "Far"}],
                                "fristen_mb": table}))
    point_to(monkeypatch, path)
    body = get(base, session)[2]
    assert len(body["projects"][0]["now"][0]["until"]) == 80
    assert len(body["open"][0]["until"]) == 200
    assert body["open"][1]["until"] == ""  # beyond the cap of the table


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE"])
def test_there_is_no_write_route(app, method):
    base, session, _, _ = app
    code, _, _ = call(base + "/api/roadmap", method, {}, session)
    assert code in (404, 405)


def test_the_path_is_environment_only_not_editable_in_the_app(app, tmp_path, monkeypatch):
    """A tenant owner must not be able to point the page at another instance's file (shared host)."""
    assert "PA_ROADMAP_FILE" not in EDITABLE
    base, session, config, _ = app
    folder = Path(config.state_dir) / "web"
    folder.mkdir(parents=True, exist_ok=True)
    target = tmp_path / "roadmap.json"
    target.write_text(json.dumps({"stand": "x", "projekte": []}), encoding="utf-8")
    (folder / "settings.json").write_text(json.dumps({"version": 1, "values": {"PA_ROADMAP_FILE": str(target)}}),
                                          encoding="utf-8")
    monkeypatch.delenv("PA_ROADMAP_FILE", raising=False)
    code, _, body = get(base, session)
    assert code == 200 and body == {"configured": False}
