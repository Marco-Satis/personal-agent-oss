"""D1b: the file routes and the settings group "Wurzeln" (module files, owners only, fresh factor for the root)."""

import json
import threading

import pytest
from test_web_approvals import unconfirm
from test_web_auth import ORIGIN, call, fast_scrypt, jar, set_up  # noqa: F401 - fast_scrypt is an autouse fixture

from personal_agent.audit import read_audit
from personal_agent.config import Config
from personal_agent.remote import ApprovalInbox
from personal_agent.server import Agent
from personal_agent.settings import EDITABLE
from personal_agent.telephony import FakeProvider
from personal_agent.web import auth
from personal_agent.web.listener import make_web_server
from test_web_approvals import FakeNotifier


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for key in EDITABLE:
        monkeypatch.delenv(key, raising=False)


def build(tmp_path, modules):
    home = tmp_path / "home"
    home.mkdir()
    config = Config(state_dir=tmp_path / "state", status_dir=tmp_path / "sessions", port=0, web_port=0,
                    web_enabled=True, web_origin=ORIGIN, modules=modules)
    inbox = ApprovalInbox(FakeNotifier(), "https://agent.tailnet.example", pin="731946")
    server = make_web_server(Agent(config, provider=FakeProvider(), approvals=inbox))
    server.RequestHandlerClass.web.files_home = home
    threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    _, _, done, headers = set_up(base, config)
    session = {"Cookie": jar(headers), "X-CSRF-Token": done["csrf"]}
    return server, base, config, home, session


@pytest.fixture
def app(tmp_path):
    server, base, config, home, session = build(tmp_path, ("files",))
    yield server, base, config, home, session
    server.shutdown()
    server.server_close()


@pytest.fixture
def app_off(tmp_path):
    server, base, config, home, session = build(tmp_path, ())
    yield base, session
    server.shutdown()
    server.server_close()


def enter_root(base, session, home, revision=0):
    folder = home / "Nightporch-Dateien"
    return call(base + "/api/settings", "PUT", {"revision": revision, "changes": {"PA_FILES_ROOT": str(folder)}}, session)


def test_the_routes_need_a_session(app):
    _, base, _, _, _ = app
    assert call(base + "/api/files")[0] == 401
    assert call(base + "/api/files/search?q=a")[0] == 401


def test_module_off_means_not_found(app_off):
    base, session = app_off
    assert call(base + "/api/files", headers=session)[0] == 404
    assert call(base + "/api/files/search?q=a", headers=session)[0] == 404


def test_without_a_root_the_list_is_empty(app):
    _, base, _, _, session = app
    code, _, body = call(base + "/api/files", headers=session)
    assert code == 200 and body["root"] is None and body["entries"] == [] and body["path"] == []


def test_enter_the_root_list_and_search_show_only_ids_and_names(app):
    _, base, config, home, session = app
    code, _, body = enter_root(base, session, home)
    assert code == 200, body
    folder = home / "Nightporch-Dateien"
    assert folder.is_dir() and folder.stat().st_mode & 0o027 == 0
    (folder / "Rechnungen").mkdir()
    (folder / "Rechnungen" / "Mia 2026.txt").write_text("x")
    (folder / "Rechnungen" / "Alt").mkdir()
    (folder / "notiz.txt").write_text("y")
    code, _, body = call(base + "/api/files", headers=session)
    assert code == 200 and [e["name"] for e in body["entries"]] == ["Rechnungen", "notiz.txt"]
    text = json.dumps(body)
    assert str(home) not in text and "ino" not in text and "dev" not in text.replace("device", "")
    folder_id = body["entries"][0]["id"]
    assert folder_id.startswith("f_")
    code, _, sub = call(base + f"/api/files?parent={folder_id}", headers=session)
    assert code == 200 and [e["name"] for e in sub["entries"]] == ["Alt", "Mia 2026.txt"]
    old_id = sub["entries"][0]["id"]
    deep = call(base + f"/api/files?parent={old_id}", headers=session)[2]
    assert body["path"] == [] and sub["path"] == [{"id": folder_id, "name": "Rechnungen"}]
    assert deep["path"] == [{"id": folder_id, "name": "Rechnungen"}, {"id": old_id, "name": "Alt"}]
    code, _, found = call(base + "/api/files/search?q=MIA", headers=session)
    assert code == 200 and [e["name"] for e in found["entries"]] == ["Mia 2026.txt"]
    assert call(base + "/api/files/search", headers=session)[0] == 400
    assert call(base + "/api/files?parent=f_nonexistent00000", headers=session)[0] == 404
    assert call(base + "/api/files?parent=../etc", headers=session)[0] in (400, 404)


def test_the_root_needs_a_fresh_factor(app):
    server, base, _, home, session = app
    unconfirm(server, session)
    code, _, body = enter_root(base, session, home)
    assert code == 403 and body == {"error": "confirm required"}


def test_system_and_foreign_folders_are_rejected(app, tmp_path):
    _, base, _, home, session = app
    for bad in ("/etc", "/", str(home), str(tmp_path / "elsewhere"), "relative/path", ""):
        code, _, _ = call(base + "/api/settings", "PUT",
                          {"revision": 0, "changes": {"PA_FILES_ROOT": bad}}, session)
        assert code == 400, bad


def test_a_second_root_is_rejected(app):
    _, base, _, home, session = app
    assert enter_root(base, session, home)[0] == 200
    other = home / "Anderes"
    other.mkdir()
    code, _, _ = call(base + "/api/settings", "PUT", {"revision": 1, "changes": {"PA_FILES_ROOT": str(other)}}, session)
    assert code == 400


def test_only_owners_use_the_file_routes(app):
    _, base, config, home, session = app
    enter_root(base, session, home)
    auth.Accounts(config.state_dir).file.update(lambda data: data["users"]["marco"].update(role="office"))
    assert call(base + "/api/files", headers=session)[0] == 403
    assert call(base + "/api/files/search?q=a", headers=session)[0] == 403


def test_the_audit_names_no_path(app):
    _, base, config, home, session = app
    enter_root(base, session, home)
    text = json.dumps(read_audit(config.state_dir))
    assert str(home) not in text and "Nightporch-Dateien" not in text
