"""D4: upload into the file root as one raw PUT stream (module fileupload, route files_upload).

Core tests use FileService + Organizer in a temp home; route tests run the real web listener with raw
`http.client` requests (a lying Content-Length, an aborted body and a missing length cannot be sent with
urllib). Nothing here touches the real home folder, the network or a real account. Process-wide state
(umask, cwd, environment) is never changed; patches go through `monkeypatch`.
"""

import ast
import errno
import http.client
import inspect
import io
import json
import os
import stat
import threading
import time
import unicodedata
import urllib.parse

import pytest
from test_files_organize import home, org, put, rec, state, svc  # noqa: F401 - fixtures and helpers
from test_web_auth import ORIGIN, call, fast_scrypt  # noqa: F401 - fast_scrypt is an autouse fixture
from test_web_files import build, clean_env, enter_root  # noqa: F401 - clean_env is an autouse fixture

from personal_agent import fileupload, files
from personal_agent.audit import read_audit
from personal_agent.files import Conflict, InvalidName, NotFound, NotUndoable, QuotaError, RootError, StaleError
from personal_agent.web import auth
from personal_agent.web.auth import RateLimit
from personal_agent.web.filesend import TransferGate, classify, magic_ok

PNG = b"\x89PNG\r\n\x1a\n" + bytes(range(64))
PDF = b"%PDF-1.4\n" + bytes(range(32))
HTML = b"<!doctype html><html><body><script>alert(1)</script></body></html>"


# --- helpers ----------------------------------------------------------------------------------------


@pytest.fixture
def site(tmp_path):
    server, base, config, home_dir, session = build(tmp_path, ("files",))
    assert enter_root(base, session, home_dir)[0] == 200
    folder = home_dir / "Nightporch-Dateien"
    code, _, listing = call(base + "/api/files", headers=session)
    assert code == 200
    yield server.RequestHandlerClass.web, base, config, folder, session, listing["root"]["id"]
    server.shutdown()
    server.server_close()


def connect(base):
    parts = urllib.parse.urlsplit(base)
    return http.client.HTTPConnection(parts.hostname, parts.port, timeout=10)


def start_put(base, session, folder, query, *, declared, headers=None, origin=ORIGIN, with_session=True):
    conn = connect(base)
    conn.putrequest("PUT", f"/api/files/folders/{folder}/upload" + (f"?{query}" if query is not None else ""),
                    skip_accept_encoding=True)
    head = {"Content-Type": "application/octet-stream", **(headers or {})}
    if origin:
        head["Origin"] = origin
    if with_session:
        head.update(session)
    for key, value in head.items():
        conn.putheader(key, value)
    if declared is not None:
        conn.putheader("Content-Length", str(declared))
    conn.endheaders()
    return conn


def finish(conn):
    resp = conn.getresponse()
    text = resp.read().decode() or "{}"
    conn.close()
    return resp.status, resp.headers, json.loads(text)


def raw_put(base, session, folder, name=None, data=b"", *, declared="auto", query=None, headers=None,
            origin=ORIGIN, with_session=True):
    """One complete PUT: (status, headers, json). `declared` is the Content-Length (None: no header)."""
    if query is None and name is not None:
        query = "name=" + urllib.parse.quote(name, safe="")
    length = len(data) if declared == "auto" else declared
    conn = start_put(base, session, folder, query, declared=length, headers=headers, origin=origin,
                     with_session=with_session)
    try:
        if data:
            conn.send(data)
    except (BrokenPipeError, ConnectionResetError):
        pass
    return finish(conn)


def incoming(folder):
    path = folder / files.APP_DIR / fileupload.INCOMING_DIR
    return sorted(os.listdir(path)) if path.is_dir() else []


def wait_incoming_empty(folder, seconds=3.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not incoming(folder):
            return True
        time.sleep(0.02)
    return not incoming(folder)


def visible(folder):
    return sorted(n for n in os.listdir(folder) if n != files.APP_DIR)


def reader(data):
    return io.BytesIO(data).read


# --- the happy path -----------------------------------------------------------------------------------


def test_a_raw_stream_becomes_a_file_with_catalog_journal_and_an_audit_line_without_names(site):
    web, base, config, folder, session, root_id = site
    code, headers, body = raw_put(base, session, root_id, "Geheim-Rechnung 2026.pdf", PDF)
    assert code == 200, body
    entry = body["entry"]
    assert entry["name"] == "Geheim-Rechnung 2026.pdf" and entry["size"] == len(PDF) and entry["id"].startswith("f_")
    assert entry["kind"] == "file" and entry["journaled"] is True and body["root"]["id"] == root_id
    target = folder / "Geheim-Rechnung 2026.pdf"
    assert target.read_bytes() == PDF
    mode = stat.S_IMODE(target.stat().st_mode)
    assert mode == 0o640 and not mode & 0o111
    assert incoming(folder) == []
    assert stat.S_IMODE((folder / files.APP_DIR / fileupload.INCOMING_DIR).stat().st_mode) == 0o700
    _, _, listing = call(base + "/api/files", headers=session)
    assert [e["name"] for e in listing["entries"]] == ["Geheim-Rechnung 2026.pdf"]
    assert listing["entries"][0]["id"] == entry["id"]
    code, _, journal = call(base + "/api/files/journal", headers=session)
    assert code == 200 and journal["entries"][0]["op"] == "upload" and journal["entries"][0]["undoable"] is True
    lines = [e for e in read_audit(config.state_dir) if e.get("op") == "upload"]
    assert len(lines) == 1 and lines[0]["area"] == "files" and lines[0]["actor"] == "person"
    assert lines[0]["target"] == f"file:{entry['id']}"
    text = json.dumps(read_audit(config.state_dir))
    assert "Geheim" not in text and "Rechnung" not in text and str(folder) not in text


def test_into_a_subfolder_with_a_name_that_needs_percent_encoding(site):
    web, base, config, folder, session, root_id = site
    (folder / "Berichte").mkdir()
    _, _, listing = call(base + "/api/files", headers=session)
    fid = listing["entries"][0]["id"]
    name = "Über Größe 2026.txt"
    code, _, body = raw_put(base, session, fid, name, "hallo".encode())
    assert code == 200, body
    assert (folder / "Berichte" / unicodedata.normalize("NFC", name)).read_bytes() == b"hallo"
    assert body["entry"]["parent"] == fid


def test_an_empty_file_is_a_file(site):
    web, base, config, folder, session, root_id = site
    code, _, body = raw_put(base, session, root_id, "leer.txt", b"")
    assert code == 200 and body["entry"]["size"] == 0 and (folder / "leer.txt").read_bytes() == b""


def test_an_upload_is_undone_into_the_trash_and_only_while_unchanged(site):
    web, base, config, folder, session, root_id = site
    _, _, body = raw_put(base, session, root_id, "a.txt", b"abc")
    seq = body["entry"]["seq"]
    (folder / "a.txt").write_bytes(b"abc, edited")           # changed since: refused, nothing touched
    code, _, answer = call(base + f"/api/files/journal/{seq}/undo", "POST", {}, session)
    assert code == 409 and answer["error"] == "cannot be undone"
    assert (folder / "a.txt").read_bytes() == b"abc, edited"
    _, _, body = raw_put(base, session, root_id, "b.txt", b"xyz")
    code, _, answer = call(base + f"/api/files/journal/{body['entry']['seq']}/undo", "POST", {}, session)
    assert code == 200 and not (folder / "b.txt").exists()   # moved into the trash, not deleted
    day = next((folder / files.APP_DIR / "trash").iterdir())
    assert [p.read_bytes() for p in day.iterdir()] == [b"xyz"]


def test_a_larger_file_arrives_whole(site):
    web, base, config, folder, session, root_id = site
    data = os.urandom(3 * 1024 * 1024 + 17)
    code, _, body = raw_put(base, session, root_id, "gross.bin", data)
    assert code == 200 and (folder / "gross.bin").read_bytes() == data and body["entry"]["size"] == len(data)


# --- order of the refusals ------------------------------------------------------------------------------


def test_the_module_off_is_the_first_answer(tmp_path):
    server, base, config, home_dir, session = build(tmp_path, ())
    try:
        code, _, _ = raw_put(base, session, "f_aaaaaaaaaaaaaaaa", query="nonsense", declared=None)
        assert code == 404
    finally:
        server.shutdown()
        server.server_close()


def test_the_role_comes_before_the_name_and_the_length(site):
    web, base, config, folder, session, root_id = site
    auth.Accounts(config.state_dir).file.update(lambda data: data["users"]["marco"].update(role="office"))
    code, _, _ = raw_put(base, session, root_id, query="name=../x", declared=None)
    assert code == 403
    assert visible(folder) == []


@pytest.mark.parametrize("query", [
    None, "", "name=", "x=a.txt", "name=a.txt&x=1", "name=a.txt&name=b.txt", "name=a/b.txt", "name=..%2Fa.txt",
    "name=%2e%2e", "name=.hidden", "name=-rf", "name=con.txt", "name=a.txt.", "name=%20a.txt", "name=a%00.txt",
    "name=%ff%fe.txt", "name=.nightporch", "name=a%5Cb.txt", "name=" + "x" * 300, "name=a%0D%0Ab.txt",
    "name=a%E2%80%AEtxt.exe",
])
def test_a_name_that_is_not_allowed_is_a_400_and_nothing_is_created(site, query):
    web, base, config, folder, session, root_id = site
    code, _, body = raw_put(base, session, root_id, query=query, data=b"abc")
    assert code == 400, body
    assert visible(folder) == [] and incoming(folder) == []


def test_the_name_is_checked_before_the_length(site):
    web, base, config, folder, session, root_id = site
    assert raw_put(base, session, root_id, query="name=../x", declared=None)[0] == 400


def test_a_missing_length_is_411_and_a_chunked_body_too(site):
    web, base, config, folder, session, root_id = site
    assert raw_put(base, session, root_id, "a.txt", declared=None)[0] == 411
    conn = start_put(base, session, root_id, "name=a.txt", declared=None, headers={"Transfer-Encoding": "chunked"})
    conn.send(b"3\r\nabc\r\n0\r\n\r\n")
    assert finish(conn)[0] == 411
    assert visible(folder) == [] and incoming(folder) == []


@pytest.mark.parametrize("declared", ["abc", "-5", "+5", "1e3", "0x10", "", " ", "5 5", "99999999999999999999"])
def test_a_malformed_length_is_a_400(site, declared):
    web, base, config, folder, session, root_id = site
    assert raw_put(base, session, root_id, "a.txt", declared=declared)[0] == 400


def test_two_lengths_are_a_400(site):
    web, base, config, folder, session, root_id = site
    conn = start_put(base, session, root_id, "name=a.txt", declared=3, headers={})
    # a second Content-Length line on the same request: build it by hand on a fresh connection
    conn.close()
    conn = connect(base)
    conn.putrequest("PUT", f"/api/files/folders/{root_id}/upload?name=a.txt", skip_accept_encoding=True)
    for key, value in {"Origin": ORIGIN, **session}.items():
        conn.putheader(key, value)
    conn.putheader("Content-Length", "3")
    conn.putheader("Content-Length", "3")
    conn.endheaders()
    conn.send(b"abc")
    assert finish(conn)[0] == 400
    assert visible(folder) == []


def test_too_large_is_decided_from_the_announced_length_before_any_byte_is_read(site, monkeypatch):
    web, base, config, folder, session, root_id = site
    monkeypatch.setattr(fileupload, "MAX_UPLOAD_BYTES", 100)
    conn = start_put(base, session, root_id, "name=a.txt", declared=101)  # no body is ever sent
    code, _, body = finish(conn)
    assert code == 413 and body["max_bytes"] == 100
    assert visible(folder) == [] and incoming(folder) == []
    huge = start_put(base, session, root_id, "name=a.txt", declared=10 * 1024 ** 3)
    assert finish(huge)[0] == 413
    assert raw_put(base, session, root_id, "ok.txt", b"x" * 100)[0] == 200  # exactly the limit passes


def test_the_default_limit_is_25_mb_and_the_ceiling_500_mb(site):
    web, base, config, folder, session, root_id = site
    assert fileupload.MAX_UPLOAD_BYTES == 25 * 1024 * 1024 == files.MAX_COPY_BYTES == files.MAX_READ_BYTES
    assert fileupload.UPLOAD_CEILING_BYTES == 500 * 1024 * 1024
    code, _, body = finish(start_put(base, session, root_id, "name=a.bin", declared=25 * 1024 * 1024 + 1))
    assert code == 413 and visible(folder) == []


def test_more_bytes_than_announced_are_refused_and_nothing_stays(site, monkeypatch):
    web, base, config, folder, session, root_id = site
    code, _, body = raw_put(base, session, root_id, "a.txt", b"x" * 200, declared=50)
    assert code == 400 and "Content-Length" in body["error"]
    assert visible(folder) == [] and wait_incoming_empty(folder)
    monkeypatch.setattr(fileupload, "MAX_UPLOAD_BYTES", 100)  # a lie that also exceeds the limit
    code, _, _ = raw_put(base, session, root_id, "b.txt", b"x" * 400, declared=50)
    assert code == 400 and visible(folder) == [] and wait_incoming_empty(folder)


def test_an_unknown_folder_or_a_malformed_id_is_404(site):
    web, base, config, folder, session, root_id = site
    for fid in ("f_aaaaaaaaaaaaaaaa", "abc", "r_zzzzzzzz", "f_AAAAAAAAAAAAAAAA", "x" * 64):
        assert raw_put(base, session, fid, "a.txt", b"abc")[0] == 404, fid
    assert visible(folder) == []


def test_a_file_is_not_a_folder(site):
    web, base, config, folder, session, root_id = site
    (folder / "datei.txt").write_text("x")
    _, _, listing = call(base + "/api/files", headers=session)
    fid = listing["entries"][0]["id"]
    assert raw_put(base, session, fid, "a.txt", b"abc")[0] == 400
    assert visible(folder) == ["datei.txt"]


def test_a_taken_name_is_a_409_with_a_suggestion_and_the_old_file_stays(site):
    web, base, config, folder, session, root_id = site
    (folder / "Rechnung.pdf").write_bytes(b"alt")
    code, _, body = raw_put(base, session, root_id, "Rechnung.pdf", PDF)
    assert code == 409 and body == {"error": "name taken", "suggestion": "Rechnung (2).pdf"}
    assert (folder / "Rechnung.pdf").read_bytes() == b"alt" and incoming(folder) == []
    code, _, ok = raw_put(base, session, root_id, body["suggestion"], PDF)
    assert code == 200 and (folder / "Rechnung (2).pdf").read_bytes() == PDF


def test_a_look_alike_name_counts_as_taken_in_case_and_in_unicode_form(site):
    web, base, config, folder, session, root_id = site
    (folder / "Rechnung.pdf").write_bytes(b"alt")
    (folder / unicodedata.normalize("NFD", "café.txt")).write_bytes(b"alt")
    (folder / "Berichte").mkdir()
    for name in ("rechnung.PDF", "RECHNUNG.pdf", unicodedata.normalize("NFC", "café.txt"), "CAFÉ.txt", "berichte"):
        code, _, body = raw_put(base, session, root_id, name, b"abc")
        assert code == 409 and body["suggestion"], name
    assert sorted(visible(folder)) == sorted(["Rechnung.pdf", unicodedata.normalize("NFD", "café.txt"), "Berichte"])


def test_a_name_taken_by_a_hard_linked_file_is_taken_and_the_other_name_is_untouched(site, tmp_path):
    web, base, config, folder, session, root_id = site
    outside = tmp_path / "outside.txt"
    outside.write_text("geheim")
    os.link(outside, folder / "link.txt")
    assert raw_put(base, session, root_id, "link.txt", b"neu")[0] == 409
    assert outside.read_text() == "geheim"


# --- quota, disk, type -----------------------------------------------------------------------------------


def test_a_full_quota_is_a_507_with_a_clear_message(site, monkeypatch):
    web, base, config, folder, session, root_id = site
    (folder / "voll.bin").write_bytes(b"x" * 100)
    _, _, listing = call(base + "/api/files", headers=session)
    monkeypatch.setattr(files, "ROOT_QUOTA_BYTES", 110)
    code, _, body = raw_put(base, session, root_id, "neu.bin", b"y" * 11)
    assert code == 507 and body["error"] == "the file area is full" and "neu" not in json.dumps(body)
    assert visible(folder) == ["voll.bin"] and incoming(folder) == []
    assert raw_put(base, session, root_id, "klein.bin", b"y" * 10)[0] == 200


def test_less_free_disk_than_the_reserve_is_a_507(site, monkeypatch):
    web, base, config, folder, session, root_id = site

    class Vfs:
        f_bavail = files.RESERVE_FREE_BYTES // 4096 + 10
        f_frsize = 4096

    monkeypatch.setattr(os, "fstatvfs", lambda fd: Vfs)
    code, _, body = raw_put(base, session, root_id, "a.bin", b"x" * 100)
    assert code == 200
    Vfs.f_bavail = files.RESERVE_FREE_BYTES // 4096  # exactly the reserve: the new file would cut into it
    code, _, body = raw_put(base, session, root_id, "b.bin", b"x" * 100)
    assert code == 507 and body["reason"] == "not enough free space on the disk"
    assert visible(folder) == ["a.bin"] and incoming(folder) == []


@pytest.mark.parametrize("name, data", [("a.png", HTML), ("a.png", b""), ("a.jpg", PNG), ("a.pdf", b"<html>"),
                                         ("a.txt", b"ab\x00cd"), ("a.txt", b"\xff\xfe\xfa"), ("a.zip", b"nope"),
                                         ("A.PNG", HTML), ("a.docx", PDF)])
def test_content_that_does_not_fit_the_extension_is_a_415_and_leaves_nothing(site, name, data):
    web, base, config, folder, session, root_id = site
    code, _, body = raw_put(base, session, root_id, name, data)
    assert code == 415 and body["error"] == "the content does not fit the file type"
    assert visible(folder) == [] and wait_incoming_empty(folder)


@pytest.mark.parametrize("name, data", [("a.png", PNG), ("a.pdf", PDF), ("a.txt", "Grüße".encode()),
                                         ("a.html", HTML), ("a.svg", b"<svg/>"), ("a", b"\x00\x01"), ("a.bin", HTML)])
def test_matching_and_unknown_types_are_accepted_but_unknown_ones_are_never_inline(site, name, data):
    web, base, config, folder, session, root_id = site
    code, _, body = raw_put(base, session, root_id, name, data)
    assert code == 200, body
    ctype, inline = classify(name, data)
    assert inline is (name == "a.png")


def test_a_text_cut_in_the_middle_of_a_character_by_the_head_is_not_a_fault(site):
    web, base, config, folder, session, root_id = site
    data = b"a" * (fileupload.HEAD_BYTES - 1) + "é".encode() * 20
    assert raw_put(base, session, root_id, "t.txt", data)[0] == 200
    assert magic_ok("x.txt", b"a" + "é".encode()[:1], complete=False)
    assert not magic_ok("x.txt", b"a" + "é".encode()[:1], complete=True)


# --- aborted streams and leftovers -------------------------------------------------------------------------


def test_a_connection_that_ends_mid_upload_leaves_nothing_behind(site):
    web, base, config, folder, session, root_id = site
    conn = start_put(base, session, root_id, "name=halb.bin", declared=100000)
    conn.send(b"x" * 5000)
    time.sleep(0.2)
    conn.close()
    assert wait_incoming_empty(folder)
    assert visible(folder) == []
    assert raw_put(base, session, root_id, "heil.bin", b"ok")[0] == 200  # the server carries on


def test_the_stream_is_in_incoming_while_it_runs_and_the_file_is_not_visible_yet(site):
    web, base, config, folder, session, root_id = site
    conn = start_put(base, session, root_id, "name=lang.bin", declared=3000)
    conn.send(b"x" * 1000)
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and not incoming(folder):
        time.sleep(0.02)
    (name,) = incoming(folder)
    assert name.startswith(fileupload.TEMP_PREFIX) and "lang" not in name
    path = folder / files.APP_DIR / fileupload.INCOMING_DIR / name
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert visible(folder) == []
    conn.send(b"y" * 2000)
    code, _, body = finish(conn)
    assert code == 200 and (folder / "lang.bin").stat().st_size == 3000 and incoming(folder) == []


def test_old_temp_files_of_the_app_go_at_the_next_upload_and_nothing_else(svc, rec, org):
    org.upload(rec, "", "erste.txt", 1, reader(b"1"), "marco", magic=magic_ok)
    inc = os.path.join(rec.root.path, files.APP_DIR, fileupload.INCOMING_DIR)
    old = time.time() - 2 * 3600
    own_old, own_new = os.path.join(inc, "up-alt"), os.path.join(inc, "up-neu")
    foreign_old, link, subdir = os.path.join(inc, "fremd.txt"), os.path.join(inc, "up-link"), os.path.join(inc, "up-dir")
    for path in (own_old, own_new, foreign_old):
        with open(path, "wb") as fh:
            fh.write(b"x")
    os.symlink(foreign_old, link)
    os.mkdir(subdir)
    for path in (own_old, foreign_old, subdir):
        os.utime(path, (old, old))
    os.utime(link, (old, old), follow_symlinks=False)
    org.upload(rec, "", "zweite.txt", 1, reader(b"2"), "marco", magic=magic_ok)
    assert sorted(os.listdir(inc)) == ["fremd.txt", "up-dir", "up-link", "up-neu"]


def test_the_sweep_looks_at_the_inode_it_removes(svc, rec, org):
    org.upload(rec, "", "erste.txt", 1, reader(b"1"), "marco", magic=magic_ok)
    inc_path = os.path.join(rec.root.path, files.APP_DIR, fileupload.INCOMING_DIR)
    victim = os.path.join(inc_path, "up-x")
    with open(victim, "wb") as fh:
        fh.write(b"x")
    fd = os.open(inc_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        seen = os.stat(victim)
        os.utime(victim, (0, 0))
        assert fileupload._unlink_own(fd, "up-x", (seen.st_dev, seen.st_ino + 1)) is False
        assert os.path.exists(victim)
        assert fileupload._unlink_own(fd, "up-x", (seen.st_dev, seen.st_ino)) is True
        assert not os.path.exists(victim)
    finally:
        os.close(fd)


# --- races and unsafe places ------------------------------------------------------------------------------


@pytest.mark.parametrize("fallback", [False, True])
def test_a_name_taken_in_the_last_instant_is_a_conflict_and_never_an_overwrite(svc, rec, org, monkeypatch, fallback):
    monkeypatch.setattr(files, "_force_fallback", fallback)
    target = os.path.join(rec.root.path, "spaet.txt")

    def hook(stage, name):
        if stage == "upload" and name == "spaet.txt":
            with open(target, "wb") as fh:
                fh.write(b"theirs")

    monkeypatch.setattr(files, "_race_hook", hook)
    with pytest.raises(Conflict) as raised:
        org.upload(rec, "", "spaet.txt", 4, reader(b"mine"), "marco", magic=magic_ok)
    assert raised.value.suggestion == "spaet (2).txt"
    assert open(target, "rb").read() == b"theirs"
    assert os.listdir(os.path.join(rec.root.path, files.APP_DIR, fileupload.INCOMING_DIR)) == []


@pytest.mark.parametrize("fallback", [False, True])
def test_two_uploads_of_one_name_at_once_exactly_one_wins(svc, rec, org, monkeypatch, fallback):
    monkeypatch.setattr(files, "_force_fallback", fallback)
    results, barrier = {}, threading.Barrier(2)

    def run(tag):
        data = tag.encode() * 1000
        barrier.wait()
        try:
            org.upload(rec, "", "same.txt", len(data), reader(data), tag, magic=magic_ok)
            results[tag] = "ok"
        except Conflict:
            results[tag] = "conflict"

    threads = [threading.Thread(target=run, args=(t,)) for t in ("aaa", "bbb")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
    assert sorted(results.values()) == ["conflict", "ok"]
    winner = next(t for t, r in results.items() if r == "ok")
    assert open(os.path.join(rec.root.path, "same.txt"), "rb").read() == winner.encode() * 1000
    assert os.listdir(os.path.join(rec.root.path, files.APP_DIR, fileupload.INCOMING_DIR)) == []


def test_a_symlinked_target_folder_is_refused(svc, rec, org, tmp_path):
    out_dir = tmp_path / "outdir"
    out_dir.mkdir()
    put(rec, "Leer/x.txt")
    svc.scan(rec)
    folder = next(e for e in svc.list_dir(rec, "")["entries"] if e["name"] == "Leer")
    os.unlink(os.path.join(rec.root.path, "Leer", "x.txt"))
    os.rmdir(os.path.join(rec.root.path, "Leer"))
    os.symlink(out_dir, os.path.join(rec.root.path, "Leer"))
    with pytest.raises((NotFound, StaleError)):
        org.upload(rec, folder["id"], "a.txt", 3, reader(b"abc"), "marco", magic=magic_ok)
    assert os.listdir(out_dir) == []


def test_a_folder_swapped_for_a_symlink_in_the_last_instant_never_leaves_the_root(svc, rec, org, tmp_path, monkeypatch):
    out_dir = tmp_path / "outdir"
    out_dir.mkdir()
    put(rec, "Leer/x.txt")
    svc.scan(rec)
    folder = next(e for e in svc.list_dir(rec, "")["entries"] if e["name"] == "Leer")
    base = rec.root.path

    def hook(stage, name):
        if stage == "upload":
            os.rename(os.path.join(base, "Leer"), os.path.join(base, "Leer.alt"))
            os.symlink(out_dir, os.path.join(base, "Leer"))

    monkeypatch.setattr(files, "_race_hook", hook)
    org.upload(rec, folder["id"], "a.txt", 3, reader(b"abc"), "marco", magic=magic_ok)
    monkeypatch.setattr(files, "_race_hook", None)
    assert os.listdir(out_dir) == []                       # the open descriptor stayed on the real folder
    assert os.path.isfile(os.path.join(base, "Leer.alt", "a.txt"))


def test_an_incoming_folder_that_is_a_symlink_is_refused_before_any_change(svc, rec, org, tmp_path):
    out_dir = tmp_path / "outdir"
    out_dir.mkdir()
    app_dir = os.path.join(rec.root.path, files.APP_DIR)
    os.mkdir(app_dir, 0o700)
    os.symlink(out_dir, os.path.join(app_dir, fileupload.INCOMING_DIR))
    with pytest.raises(RootError):
        org.upload(rec, "", "a.txt", 3, reader(b"abc"), "marco", magic=magic_ok)
    assert os.listdir(out_dir) == [] and "a.txt" not in os.listdir(rec.root.path)


def test_an_app_folder_that_is_a_symlink_is_refused(svc, rec, org, tmp_path):
    out_dir = tmp_path / "outdir"
    out_dir.mkdir()
    os.symlink(out_dir, os.path.join(rec.root.path, files.APP_DIR))
    with pytest.raises(RootError):
        org.upload(rec, "", "a.txt", 3, reader(b"abc"), "marco", magic=magic_ok)
    assert os.listdir(out_dir) == []


def test_an_incoming_folder_others_can_write_into_is_refused(svc, rec, org):
    app_dir = os.path.join(rec.root.path, files.APP_DIR)
    os.mkdir(app_dir, 0o700)
    inc = os.path.join(app_dir, fileupload.INCOMING_DIR)
    os.mkdir(inc)
    os.chmod(inc, 0o770)
    with pytest.raises(RootError):
        org.upload(rec, "", "a.txt", 3, reader(b"abc"), "marco", magic=magic_ok)
    assert os.listdir(inc) == []


def test_a_root_error_over_the_web_is_a_409_and_changes_nothing(site):
    web, base, config, folder, session, root_id = site
    os.mkdir(folder / files.APP_DIR, 0o700)
    os.mkdir(folder / files.APP_DIR / fileupload.INCOMING_DIR)
    os.chmod(folder / files.APP_DIR / fileupload.INCOMING_DIR, 0o777)
    code, _, body = raw_put(base, session, root_id, "a.txt", b"abc")
    assert code == 409 and body == {"error": "the file root is not available"}
    assert visible(folder) == []


def test_a_disk_that_fills_up_during_the_upload_is_a_507_and_leaves_nothing(site, monkeypatch):
    web, base, config, folder, session, root_id = site
    real, chunks = files.fdtree.write_all, []

    def full(fd, data):
        if chunks:
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        chunks.append(len(data))
        real(fd, data)

    monkeypatch.setattr(files.fdtree, "write_all", full)
    code, _, body = raw_put(base, session, root_id, "gross.bin", b"x" * (fileupload.CHUNK * 2))
    assert code == 507 and body["reason"] == "not enough free space on the disk" and "gross" not in json.dumps(body)
    assert chunks and visible(folder) == [] and wait_incoming_empty(folder)


def test_the_received_bytes_are_charged_to_the_free_disk_only_once(svc, rec, org, monkeypatch):
    size, real = 5000, files.fdtree.write_all

    class Vfs:
        f_bavail = files.RESERVE_FREE_BYTES + size + 10       # fits once, not twice
        f_frsize = 1

    def writing(fd, data):
        real(fd, data)
        Vfs.f_bavail -= len(data)

    monkeypatch.setattr(os, "fstatvfs", lambda fd: Vfs)
    monkeypatch.setattr(files.fdtree, "write_all", writing)
    out = org.upload(rec, "", "a.bin", size, reader(b"x" * size), "marco", magic=magic_ok)
    assert out["size"] == size
    Vfs.f_bavail = files.RESERVE_FREE_BYTES + size
    monkeypatch.setattr(files.fdtree, "write_all", lambda fd, data: (writing(fd, data), setattr(Vfs, "f_bavail", 0)))
    with pytest.raises(QuotaError):                           # somebody else filled the disk meanwhile
        org.upload(rec, "", "b.bin", size, reader(b"x" * size), "marco", magic=magic_ok)


# --- the core, without the web ----------------------------------------------------------------------------


def test_the_core_stores_exactly_the_announced_bytes_and_journals_the_upload(svc, rec, org):
    out = org.upload(rec, "", "a.txt", 5, reader(b"hallo"), "marco", magic=magic_ok)
    assert out["name"] == "a.txt" and out["size"] == 5 and out["journaled"] is True
    assert open(os.path.join(rec.root.path, "a.txt"), "rb").read() == b"hallo"
    journal = org.journal(rec)
    assert journal[0]["op"] == "upload" and journal[0]["undoable"] is True
    org.undo(rec, journal[0]["seq"], "marco")
    assert not os.path.exists(os.path.join(rec.root.path, "a.txt")) and len(org.trash_list(rec)["entries"]) == 1
    with pytest.raises(NotUndoable):
        org.undo(rec, journal[0]["seq"], "marco")


def test_a_reader_that_gives_more_than_asked_is_a_bad_length(svc, rec, org):
    def greedy(n):
        return b"x" * (n + 5)

    with pytest.raises(fileupload.BadLength):
        org.upload(rec, "", "a.txt", 10, greedy, "marco", magic=magic_ok)
    assert os.listdir(os.path.join(rec.root.path, files.APP_DIR, fileupload.INCOMING_DIR)) == []


def test_a_reader_that_ends_early_or_breaks_is_aborted_and_leaves_nothing(svc, rec, org):
    def broken(n):
        raise OSError("reset")

    for source in (reader(b"abc"), broken):
        with pytest.raises(fileupload.Aborted):
            org.upload(rec, "", "a.txt", 10, source, "marco", magic=magic_ok)
    assert os.listdir(os.path.join(rec.root.path, files.APP_DIR, fileupload.INCOMING_DIR)) == []
    assert os.listdir(rec.root.path) == [files.APP_DIR]


def test_a_failing_fstat_on_the_temporary_file_leaks_no_descriptor(svc, rec, monkeypatch):
    opened, closed = [], []
    real_open, real_close, real_fstat = os.open, os.close, os.fstat

    def spy_open(path, *args, **kwargs):
        fd = real_open(path, *args, **kwargs)
        if isinstance(path, str) and path.startswith(fileupload.TEMP_PREFIX):
            opened.append(fd)
            closed.clear()                                  # descriptor numbers are reused: count closes from here
        return fd

    def spy_close(fd):
        closed.append(fd)
        return real_close(fd)

    def spy_fstat(fd):
        if fd in opened and fd not in closed:
            raise OSError("fstat failed")
        return real_fstat(fd)

    monkeypatch.setattr(os, "open", spy_open)
    monkeypatch.setattr(os, "close", spy_close)
    monkeypatch.setattr(os, "fstat", spy_fstat)
    with pytest.raises(OSError):
        fileupload.receive(rec.root, reader(b"abc"), 3, "a.txt", magic=magic_ok)
    assert len(opened) == 1 and opened[0] in closed        # review A5: the descriptor was given back


def test_an_upload_that_takes_too_long_is_aborted(svc, rec):
    ticks = iter(range(0, 10 ** 6, 400))
    with pytest.raises(fileupload.Aborted):
        fileupload.receive(rec.root, reader(b"x" * 500000), 500000, "a.bin", magic=magic_ok,
                           clock=lambda: float(next(ticks)))
    assert os.listdir(os.path.join(rec.root.path, files.APP_DIR, fileupload.INCOMING_DIR)) == []


def test_a_length_over_the_limit_is_refused_before_the_reader_is_touched(svc, rec, org):
    def never(n):
        raise AssertionError("the stream must not be read")

    with pytest.raises(fileupload.TooLarge):
        org.upload(rec, "", "a.bin", fileupload.MAX_UPLOAD_BYTES + 1, never, "marco", magic=magic_ok)
    with pytest.raises(fileupload.TooLarge):
        org.upload(rec, "", "a.bin", 11, never, "marco", magic=magic_ok, limit=10)
    with pytest.raises(fileupload.BadLength):
        fileupload.receive(rec.root, never, -1, "a.bin", magic=magic_ok)


def test_the_limit_can_be_raised_but_never_over_the_ceiling(svc, rec, org):
    def never(n):
        raise AssertionError("the stream must not be read")

    with pytest.raises(fileupload.TooLarge):
        org.upload(rec, "", "a.bin", fileupload.UPLOAD_CEILING_BYTES + 1, never, "marco", magic=magic_ok,
                   limit=10 ** 12)


@pytest.mark.parametrize("name", ["../a.txt", ".hidden", "con.txt", "a/b", "", ".nightporch", "a‮txt"])
def test_name_rules_are_those_of_every_new_name(svc, rec, org, name):
    with pytest.raises(InvalidName):
        org.upload(rec, "", name, 1, reader(b"x"), "marco", magic=magic_ok)
    assert os.listdir(rec.root.path) == []


def test_an_unknown_folder_is_not_found_and_the_quota_is_checked_before_reading(svc, rec, org, monkeypatch):
    with pytest.raises(NotFound):
        org.upload(rec, "f_aaaaaaaaaaaaaaaa", "a.txt", 1, reader(b"x"), "marco", magic=magic_ok)
    monkeypatch.setattr(files, "ROOT_QUOTA_BYTES", 5)

    def never(n):
        raise AssertionError("the stream must not be read")

    with pytest.raises(QuotaError):
        org.upload(rec, "", "a.txt", 6, never, "marco", magic=magic_ok)


def test_the_catalog_follows_the_upload(svc, rec, org):
    org.upload(rec, "", "a.txt", 1, reader(b"x"), "marco", magic=magic_ok)
    from test_files_organize import consistent
    consistent(svc, rec)


# --- the route: session, CSRF, roles, rate limit, gate -----------------------------------------------------


def test_the_route_needs_a_session_csrf_and_the_same_origin(site):
    web, base, config, folder, session, root_id = site
    assert raw_put(base, session, root_id, "a.txt", b"abc", with_session=False)[0] == 401
    no_csrf = {"Cookie": session["Cookie"]}
    assert raw_put(base, no_csrf, root_id, "a.txt", b"abc")[0] == 403
    bad_csrf = {**session, "X-CSRF-Token": "0" * 20}
    assert raw_put(base, bad_csrf, root_id, "a.txt", b"abc")[0] == 403
    assert raw_put(base, session, root_id, "a.txt", b"abc", origin="https://evil.example")[0] == 403
    assert raw_put(base, session, root_id, "a.txt", b"abc", origin=None)[0] == 403
    assert raw_put(base, session, root_id, "a.txt", b"abc", headers={"Sec-Fetch-Site": "cross-site"})[0] == 403
    assert visible(folder) == []


def test_only_the_owner_uploads(site):
    web, base, config, folder, session, root_id = site
    for role in ("office", "employee"):
        auth.Accounts(config.state_dir).file.update(lambda data, r=role: data["users"]["marco"].update(role=r))
        assert raw_put(base, session, root_id, "a.txt", b"abc")[0] == 403, role
    assert visible(folder) == []


def test_without_a_root_the_route_is_a_404(tmp_path):
    server, base, config, home_dir, session = build(tmp_path, ("files",))
    try:
        assert raw_put(base, session, "f_aaaaaaaaaaaaaaaa", "a.txt", b"abc")[0] == 404
    finally:
        server.shutdown()
        server.server_close()


def test_the_write_rate_limit_is_shared_with_the_other_write_routes(site):
    web, base, config, folder, session, root_id = site
    now = [1000.0]
    web.rate = RateLimit(clock=lambda: now[0], general=4)
    assert call(base + "/api/files/folders", "POST", {"parent": "", "name": "Ordner"}, session)[0] == 200
    assert call(base + "/api/files/folders", "POST", {"parent": "", "name": "Ordner2"}, session)[0] == 200
    assert raw_put(base, session, root_id, "a.txt", b"abc")[0] == 200
    assert raw_put(base, session, root_id, "b.txt", b"abc")[0] == 200
    code, headers, body = raw_put(base, session, root_id, "c.txt", b"abc")
    assert code == 429 and int(headers["Retry-After"]) >= 1
    assert "c.txt" not in visible(folder)
    now[0] += 61
    assert raw_put(base, session, root_id, "c.txt", b"abc")[0] == 200


def test_the_listener_keeps_the_two_busy_classes_apart():
    # review D8: `from ..files import Busy` once shadowed auth.Busy and turned the
    # sign-in 503 into a 500 (full run 17.12.), so the file one is imported under its own name
    from personal_agent.web import listener

    assert listener.Busy is auth.Busy
    assert listener.FilesBusy is files.Busy
    assert listener.Busy is not listener.FilesBusy


def test_a_busy_file_area_is_a_503_and_any_other_refusal_a_fixed_500(site, monkeypatch):
    web, base, config, folder, session, root_id = site
    from personal_agent.filecatalog import FileService

    def busy(self, *args, **kwargs):
        raise files.Busy("the catalog is busy")

    def refused(self, *args, **kwargs):
        raise files.OpError("the file system refused the change")

    monkeypatch.setattr(FileService, "list_dir", busy)
    code, headers, body = call(base + "/api/files", headers=session)[0:3]
    assert code == 503 and headers["Retry-After"] == "2" and body == {"error": "busy, try again"}
    monkeypatch.setattr(FileService, "list_dir", refused)
    code, headers, body = call(base + "/api/files", headers=session)[0:3]
    assert code == 500 and body == {"error": "the request failed"}     # review A6: no bare 500, no detail leaked


def place_is_free(web, seconds=3.0):
    """Whether the only place of the gate comes back in time (the answer leaves before the handler does)."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if web.transfers.try_enter():
            web.transfers.leave()
            return True
        time.sleep(0.02)
    return False


def test_a_copy_waits_for_a_place_and_gives_it_back(site):
    web, base, config, folder, session, root_id = site
    assert raw_put(base, session, root_id, "a.txt", b"abc")[0] == 200
    entry = call(base + "/api/files", headers=session)[2]["entries"][0]
    url, tag = base + f"/api/files/{entry['id']}/copy", {"If-Match": f'"{entry["etag"]}"', **session}
    web.transfers = TransferGate(1)
    assert web.transfers.try_enter()
    code, headers, _ = call(url, "POST", {"parent": "", "name": "k.txt"}, tag)
    assert code == 503 and visible(folder) == ["a.txt"]
    web.transfers.leave()
    assert call(url, "POST", {"parent": "", "name": "k.txt"}, tag)[0] == 200 and place_is_free(web)
    assert call(url, "POST", {"parent": "", "name": "k.txt"}, tag)[0] == 409 and place_is_free(web)     # a refused copy frees it too
    assert visible(folder) == ["a.txt", "k.txt"]


def test_a_busy_gate_is_a_503_and_an_upload_gives_its_place_back(site):
    web, base, config, folder, session, root_id = site
    web.transfers = TransferGate(1)
    assert web.transfers.try_enter()
    code, headers, _ = raw_put(base, session, root_id, "a.txt", b"abc")
    assert code == 503 and headers["Retry-After"] == "2"
    assert visible(folder) == []
    web.transfers.leave()
    assert raw_put(base, session, root_id, "a.txt", b"abc")[0] == 200
    assert place_is_free(web)
    assert raw_put(base, session, root_id, "b.txt", b"xyz", query="name=../zu")[0] == 400  # a refused call frees it too
    assert place_is_free(web)
    assert raw_put(base, session, root_id, "c.txt", b"xyz")[0] == 200


def test_a_running_upload_holds_a_place_and_a_second_one_is_refused_meanwhile(site):
    web, base, config, folder, session, root_id = site
    web.transfers = TransferGate(1)
    first = start_put(base, session, root_id, "name=lang.bin", declared=2000)
    first.send(b"x" * 500)
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if web.transfers.try_enter():
            web.transfers.leave()
            time.sleep(0.02)
        else:
            break
    else:
        pytest.fail("the running upload never took its place")
    code, headers, _ = raw_put(base, session, root_id, "zweit.bin", b"abc")
    assert code == 503 and headers["Retry-After"] == "2"
    first.send(b"y" * 1500)
    assert finish(first)[0] == 200
    assert (folder / "lang.bin").stat().st_size == 2000 and not (folder / "zweit.bin").exists()


def test_parallel_uploads_within_the_gate_all_arrive(site):
    web, base, config, folder, session, root_id = site
    results = {}

    def run(i):
        results[i] = raw_put(base, session, root_id, f"p{i}.bin", bytes([i]) * 200000)[0]

    threads = [threading.Thread(target=run, args=(i,)) for i in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert results == {0: 200, 1: 200, 2: 200}
    assert all((folder / f"p{i}.bin").read_bytes() == bytes([i]) * 200000 for i in range(3))
    assert incoming(folder) == []


def test_the_route_table_has_one_streaming_route(site):
    from personal_agent.web import listener
    from personal_agent.web.routes import ROUTES

    assert listener.STREAMING_ROUTES == {"files_upload"}
    rows = [r for r in ROUTES if r.name == "files_upload"]
    assert [(r.method, r.path, r.access) for r in rows] == [("PUT", "/api/files/folders/<id>/upload", "session")]


# --- invariants of the code ---------------------------------------------------------------------------------


def test_the_upload_code_removes_only_its_own_unfinished_temp_file():
    text = inspect.getsource(fileupload)
    assert text.count("os.unlink(") == 1 and "os.remove(" not in text and "rmtree" not in text
    assert "rmdir(" not in text and "shutil" not in text
    start = text.index("def _unlink_own")
    assert text.index("os.unlink(") > start and "ident" in text[start:text.index("os.unlink(")]


def test_the_upload_core_imports_nothing_from_the_web_or_the_network():
    tree = ast.parse(inspect.getsource(fileupload))
    modules = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            modules.add(("." * node.level) + (node.module or ""))
    assert not modules & {"socket", "http", "urllib", "ssl", "subprocess", "requests", "sqlite3"}
    assert not any("web" in m or "bridge" in m for m in modules)


# --- quota: leftovers in incoming/ and a stale catalog (F-13) ------------------------------------------------


def _temp(svc, rec, name, size, age):
    from personal_agent.fileorganize import Organizer
    org_ = Organizer(svc)
    org_.upload(rec, "", "seed.txt", 1, reader(b"s"), "marco", magic=magic_ok) if not os.path.isdir(
        os.path.join(rec.root.path, files.APP_DIR)) else None      # lets the app create its own folders
    inc = os.path.join(rec.root.path, files.APP_DIR, fileupload.INCOMING_DIR)
    path = os.path.join(inc, name)
    with open(path, "wb") as fh:
        fh.write(b"x" * size)
    stamp = time.time() - age
    os.utime(path, (stamp, stamp))
    return path


def test_leftovers_older_than_one_upload_count_toward_the_quota_young_ones_do_not(svc, rec, org, monkeypatch):
    monkeypatch.setattr(files, "ROOT_QUOTA_BYTES", 100)
    _temp(svc, rec, "up-young", 60, 10)                       # could belong to a running upload
    assert fileupload.leftover_bytes(rec.root) == 0
    org.upload(rec, "", "a.txt", 50, reader(b"y" * 50), "marco", magic=magic_ok)
    _temp(svc, rec, "up-old", 60, fileupload.MAX_SECONDS + 100)   # older than any upload may last, not yet swept
    assert fileupload.leftover_bytes(rec.root) == 60
    with pytest.raises(QuotaError):
        org.upload(rec, "", "b.txt", 10, reader(b"z" * 10), "marco", magic=magic_ok)
    assert not os.path.exists(os.path.join(rec.root.path, "b.txt"))


def test_only_our_regular_temp_files_count_as_leftovers(svc, rec):
    _temp(svc, rec, "fremd.txt", 70, 5000)
    path = _temp(svc, rec, "up-real", 7, fileupload.MAX_SECONDS + 100)
    os.symlink(path, os.path.join(os.path.dirname(path), "up-link"))
    assert fileupload.leftover_bytes(rec.root) == 7


def test_leftovers_that_fill_the_quota_are_swept_and_never_block_an_upload_for_good(svc, rec, org, monkeypatch):
    monkeypatch.setattr(files, "ROOT_QUOTA_BYTES", 100)
    path = _temp(svc, rec, "up-old", 100, fileupload.TEMP_MAX_AGE_S + 100)
    out = org.upload(rec, "", "a.txt", 50, reader(b"y" * 50), "marco", magic=magic_ok)
    assert out["size"] == 50 and not os.path.exists(path)


def test_a_stale_catalog_is_refreshed_before_the_quota_decision_only_after_a_complete_scan(home, state, monkeypatch):
    from personal_agent.filecatalog import FileService
    from personal_agent.fileorganize import Organizer
    now = [1000.0]
    service = FileService(state, home, wall=lambda: now[0], rescan_after_s=30)
    record = service.commit_root(service.validate_root(str(home / "Nightporch-Dateien")))
    organizer = Organizer(service)
    monkeypatch.setattr(files, "ROOT_QUOTA_BYTES", 100)
    service.scan(record)
    with open(os.path.join(record.root.path, "big.bin"), "wb") as fh:    # arrives behind the catalog's back
        fh.write(b"b" * 90)
    organizer.upload(record, "", "ok.txt", 5, reader(b"12345"), "marco", magic=magic_ok)   # not stale yet: judged on the old state
    now[0] += 100
    with pytest.raises(QuotaError):
        organizer.upload(record, "", "no.txt", 10, reader(b"x" * 10), "marco", magic=magic_ok)


# --- a stalled sender gives its slot back (F-15) ---------------------------------------------------------------


class _Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def _trickle(clock, step_s, chunk):
    """A sender that delivers `chunk` bytes per call and lets `step_s` seconds pass each time."""
    def read(n):
        clock.now += step_s
        return b"x" * min(n, chunk)
    return read


def test_a_stalled_sender_is_stopped_after_one_window_and_leaves_nothing(svc, rec):
    clock = _Clock()
    with pytest.raises(fileupload.TooSlow) as caught:
        fileupload.receive(rec.root, _trickle(clock, 10, 100), 5_000_000, "a.bin", magic=magic_ok, clock=clock)
    assert isinstance(caught.value, fileupload.Aborted) and clock.now < fileupload.MAX_SECONDS
    assert os.listdir(os.path.join(rec.root.path, files.APP_DIR, fileupload.INCOMING_DIR)) == []


def test_a_slow_but_steady_sender_above_the_minimum_rate_goes_through(svc, rec):
    clock = _Clock()
    rate = fileupload.MIN_RATE_BYTES_S                       # exactly the minimum, per second
    incoming = fileupload.receive(rec.root, _trickle(clock, 1, rate), rate * 150, "a.bin", magic=magic_ok, clock=clock)
    try:
        assert incoming.size == rate * 150
    finally:
        incoming.close()


def test_a_fast_sender_that_pauses_a_little_is_not_cut_off(svc, rec):
    clock = _Clock()
    pauses = iter([30.0, 0.0, 0.0, 0.0, 0.0])

    def read(n):
        clock.now += next(pauses, 0.0)
        return b"y" * min(n, 200_000)

    incoming = fileupload.receive(rec.root, read, 800_000, "a.bin", magic=magic_ok, clock=clock)
    incoming.close()
