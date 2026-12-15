"""D7: the event `files.changed` after every successful change of the file area (root id only, never a name).

The listener publishes it in one helper (`_files_changed`), called from the one success path of every ordering
change and from the upload. These tests drive the real routes and read the hub; nothing touches the real home
folder, the network or process-wide state.
"""

import http.client
import json
import urllib.parse

from test_files_organize import listing, tag, web_files
from test_files_upload import raw_put
from test_web_auth import call, fast_scrypt  # noqa: F401 - fast_scrypt is an autouse fixture
from test_web_files import app, clean_env  # noqa: F401 - fixtures


def changed(server):
    hub = server.RequestHandlerClass.web.events
    return [data for _, kind, data in (hub.since(0) or []) if kind == "files.changed"]


def test_every_kind_of_change_publishes_the_root_id_and_nothing_else(app):
    server, base, config, home, session = app
    folder = web_files(base, session, home)
    (folder / "geheim-vertrag.txt").write_text("secret contract")
    shown = listing(base, session)
    entry = shown["geheim-vertrag.txt"]
    root_id = call(base + "/api/files", headers=session)[2]["root"]["id"]
    assert changed(server) == []  # reading publishes nothing
    code, _, body = call(base + f"/api/files/{entry['id']}/labels", "POST", {"labels": ["steuer"]},
                         {**session, **tag(entry)})
    assert code == 200
    assert changed(server) == [{"root": root_id}]
    entry = body["entry"]
    code, _, body = call(base + f"/api/files/{entry['id']}/rename", "POST", {"name": "neu-privat.txt"},
                         {**session, **tag(entry)})
    assert code == 200 and len(changed(server)) == 2
    entry = body["entry"]
    code, _, made = call(base + "/api/files/folders", "POST", {"parent": "", "name": "Ablage"}, session)
    assert code == 200 and len(changed(server)) == 3
    code, _, moved = call(base + f"/api/files/{entry['id']}/move", "POST", {"parent": made["entry"]["id"]},
                          {**session, **tag(entry)})
    assert code == 200 and len(changed(server)) == 4
    entry = moved["entry"]
    code, _, copied = call(base + f"/api/files/{entry['id']}/copy", "POST", {"parent": ""}, {**session, **tag(entry)})
    assert code == 200 and len(changed(server)) == 5
    code, _, trashed = call(base + f"/api/files/{copied['entry']['id']}/trash", "POST", {},
                            {**session, **tag(copied["entry"])})
    assert code == 200 and len(changed(server)) == 6
    code, _, _ = call(base + f"/api/files/trash/{trashed['entry']['nr']}/restore", "POST", {}, session)
    assert code == 200 and len(changed(server)) == 7
    code, _, journal = call(base + "/api/files/journal", headers=session)
    undoable = next(e for e in journal["entries"] if e["undoable"] and e["op"] == "label")
    code, _, _ = call(base + f"/api/files/journal/{undoable['seq']}/undo", "POST", {}, session)
    assert code == 200 and len(changed(server)) == 8
    code, _, again = call(base + f"/api/files/{entry['id']}/trash", "POST", {}, {**session, **tag(entry)})
    assert code == 200 and len(changed(server)) == 9
    assert call(base + f"/api/files/trash/{again['entry']['nr']}", "DELETE", None, session)[0] == 200
    assert call(base + "/api/files/trash", "DELETE", None, session)[0] == 200
    assert len(changed(server)) == 11
    text = json.dumps(changed(server))
    assert all(item == {"root": root_id} for item in changed(server))
    for word in ("geheim", "vertrag", "privat", "Ablage", ".txt", str(home), "steuer"):
        assert word not in text


def test_an_upload_publishes_the_event_too(app):
    server, base, config, home, session = app
    web_files(base, session, home)
    root_id = call(base + "/api/files", headers=session)[2]["root"]["id"]
    code, _, body = raw_put(base, session, root_id, "Reise-Foto.txt", b"hello")
    assert code == 200
    assert changed(server) == [{"root": root_id}]
    assert "Reise" not in json.dumps(changed(server))


def test_a_refused_change_publishes_nothing(app):
    server, base, config, home, session = app
    folder = web_files(base, session, home)
    (folder / "a.txt").write_text("alpha")
    entry = listing(base, session)["a.txt"]
    assert call(base + f"/api/files/{entry['id']}/rename", "POST", {"name": "b.txt"}, session)[0] == 428
    assert call(base + f"/api/files/{entry['id']}/rename", "POST", {"name": "../x"}, {**session, **tag(entry)})[0] == 400
    assert call(base + "/api/files/f_nonexistent00000/trash", "POST", {}, {**session, **tag(entry)})[0] == 404
    assert raw_put(base, session, "", "x.txt", b"", declared=None)[0] in (400, 404, 411)
    assert changed(server) == []


def stream_lines(server, base, session, marker, count=40):
    first = f"{server.RequestHandlerClass.web.events.boot}-0"  # replay everything of this run
    parts = urllib.parse.urlsplit(base)
    conn = http.client.HTTPConnection(parts.hostname, parts.port, timeout=5)
    conn.request("GET", "/api/events", headers={"Cookie": session["Cookie"], "Last-Event-ID": first})
    response = conn.getresponse()
    seen = []
    for _ in range(count):
        line = response.fp.readline().decode()
        seen.append(line)
        if marker in line:
            break
    conn.close()
    return seen


def test_the_event_reaches_an_owner_over_the_live_stream_without_a_name(app):
    server, base, config, home, session = app
    folder = web_files(base, session, home)
    (folder / "privat-notiz.txt").write_text("x")
    entry = listing(base, session)["privat-notiz.txt"]
    assert call(base + f"/api/files/{entry['id']}/rename", "POST", {"name": "andere-notiz.txt"},
                {**session, **tag(entry)})[0] == 200
    seen = stream_lines(server, base, session, "files.changed")
    text = "".join(seen)
    assert "event: files.changed\n" in text
    assert "privat" not in text and "andere" not in text and ".txt" not in text


def test_a_role_without_file_rights_gets_no_files_event(app):
    from personal_agent.web import auth
    server, base, config, home, session = app
    folder = web_files(base, session, home)
    (folder / "a.txt").write_text("x")
    entry = listing(base, session)["a.txt"]
    assert call(base + f"/api/files/{entry['id']}/rename", "POST", {"name": "b.txt"}, {**session, **tag(entry)})[0] == 200
    auth.Accounts(config.state_dir).file.update(lambda data: data["users"]["marco"].update(role="office"))
    first = f"{server.RequestHandlerClass.web.events.boot}-0"
    parts = urllib.parse.urlsplit(base)
    conn = http.client.HTTPConnection(parts.hostname, parts.port, timeout=3)
    conn.request("GET", "/api/events", headers={"Cookie": session["Cookie"], "Last-Event-ID": first})
    response = conn.getresponse()
    lines = []
    for _ in range(6):
        try:
            lines.append(response.fp.readline().decode())
        except TimeoutError:
            break
    conn.close()
    assert "files.changed" not in "".join(lines)
