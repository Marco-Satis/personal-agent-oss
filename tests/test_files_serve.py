"""D2: delivery of file content (raw and download): types, headers, limits, escapes (design MB622 3.6)."""

import json
import os
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request

import pytest
from test_web_auth import call
from test_web_files import build, clean_env, enter_root  # noqa: F401 - clean_env is an autouse fixture

from personal_agent.audit import read_audit
from personal_agent.web import auth
from personal_agent.web.filesend import (
    FILE_CSP, BulkWatch, TransferGate, classify, content_disposition, etag_header, etag_matches,
)
from personal_agent.web.routes import ROUTES

PNG = b"\x89PNG\r\n\x1a\n" + bytes(range(64))
JPEG = b"\xff\xd8\xff\xe0" + bytes(range(64))
GIF = b"GIF89a" + bytes(range(64))
WEBP = b"RIFF\x24\x00\x00\x00WEBPVP8 " + bytes(range(32))
HTML = b"<!doctype html><html><body><script>alert(1)</script></body></html>"
SVG = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'


def fetch(url, headers=None):
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.headers, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e.read()


@pytest.fixture
def app(tmp_path):
    server, base, config, home, session = build(tmp_path, ("files",))
    assert enter_root(base, session, home)[0] == 200
    yield server.RequestHandlerClass.web, base, config, home / "Nightporch-Dateien", session
    server.shutdown()
    server.server_close()


def ids(base, session, parent=""):
    url = base + "/api/files" + (f"?parent={parent}" if parent else "")
    code, _, body = call(url, headers=session)
    assert code == 200
    return {e["name"]: e["id"] for e in body["entries"]}


def raw(base, session, fid, route="raw", extra=None):
    return fetch(f"{base}/api/files/{fid}/{route}", {**session, **(extra or {})})


# --- types: inline only for raster images whose first bytes fit ------------------------------------------


@pytest.mark.parametrize("name, data, mime", [("a.png", PNG, "image/png"), ("b.JPG", JPEG, "image/jpeg"),
                                              ("c.jpeg", JPEG, "image/jpeg"), ("d.gif", GIF, "image/gif"),
                                              ("e.webp", WEBP, "image/webp")])
def test_a_raster_image_with_matching_bytes_is_shown_inline_with_all_headers(app, name, data, mime):
    web, base, config, folder, session = app
    (folder / name).write_bytes(data)
    code, headers, body = raw(base, session, ids(base, session)[name])
    assert code == 200 and body == data
    assert headers["Content-Type"] == mime
    assert headers["Content-Disposition"].startswith("inline; filename=")
    assert headers["Content-Length"] == str(len(data))
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert headers.get_all("Content-Security-Policy") == [FILE_CSP] == ["default-src 'none'; sandbox; frame-ancestors 'none'"]
    assert headers["Cross-Origin-Resource-Policy"] == "same-origin"
    assert headers["Cache-Control"] == "private, no-cache"
    assert headers["ETag"].startswith('"') and headers["ETag"].endswith('"')
    assert headers["Referrer-Policy"] == "same-origin"
    assert headers.get_all("Set-Cookie") is None


def test_download_is_always_an_attachment(app):
    web, base, config, folder, session = app
    (folder / "a.png").write_bytes(PNG)
    code, headers, body = raw(base, session, ids(base, session)["a.png"], "download")
    assert code == 200 and body == PNG
    assert headers["Content-Type"] == "image/png"
    assert headers["Content-Disposition"].startswith("attachment; filename=")
    assert headers.get_all("Content-Security-Policy") == [FILE_CSP]


@pytest.mark.parametrize("name, data", [("fake.png", HTML), ("fake.jpg", SVG), ("page.html", HTML), ("vector.svg", SVG),
                                        ("data.xml", b"<?xml version='1.0'?><a/>"), ("run.js", b"alert(1)"),
                                        ("run.sh", b"#!/bin/sh\nid\n"), ("noext", PNG), ("odd.png.html", PNG),
                                        ("fake.gif", PNG), ("fake.webp", b"RIFF\x00\x00\x00\x00WAVEfmt ")])
@pytest.mark.parametrize("route", ["raw", "download"])
def test_active_or_mismatching_content_is_only_ever_an_anonymous_download(app, name, data, route):
    web, base, config, folder, session = app
    (folder / name).write_bytes(data)
    code, headers, body = raw(base, session, ids(base, session)[name], route)
    assert code == 200 and body == data
    assert headers["Content-Type"] == "application/octet-stream"
    assert headers["Content-Disposition"].startswith("attachment;")
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert headers.get_all("Content-Security-Policy") == [FILE_CSP]


def test_a_png_with_html_appended_keeps_the_image_type_under_nosniff_and_a_sandbox_csp(app):
    web, base, config, folder, session = app
    (folder / "poly.png").write_bytes(PNG + HTML)
    code, headers, body = raw(base, session, ids(base, session)["poly.png"])
    assert code == 200 and body == PNG + HTML
    assert headers["Content-Type"] == "image/png" and headers["X-Content-Type-Options"] == "nosniff"
    assert "sandbox" in headers["Content-Security-Policy"] and "script" not in headers["Content-Security-Policy"]


@pytest.mark.parametrize("name, data, mime", [
    ("n.txt", "Grüße\n".encode(), "text/plain; charset=utf-8"), ("n.md", b"# title\n", "text/plain; charset=utf-8"),
    ("n.json", b'{"a": 1}', "text/plain; charset=utf-8"), ("n.csv", b"a;b\n1;2\n", "text/plain; charset=utf-8"),
    ("n.pdf", b"%PDF-1.7\n%%EOF", "application/pdf"), ("n.docx", b"PK\x03\x04" + bytes(20), None),
    ("n.zip", b"PK\x03\x04" + bytes(20), "application/zip")])
def test_text_pdf_and_office_files_are_attachments_with_their_table_type(app, name, data, mime):
    web, base, config, folder, session = app
    (folder / name).write_bytes(data)
    code, headers, body = raw(base, session, ids(base, session)[name])  # raw never shows these inline
    assert code == 200 and body == data
    assert headers["Content-Disposition"].startswith("attachment;")
    if mime:
        assert headers["Content-Type"] == mime
    else:
        assert headers["Content-Type"].startswith("application/vnd.openxmlformats")


@pytest.mark.parametrize("name, data", [("bad.txt", b"caf\xe9\n"), ("nul.json", b'{"a":\x001}'), ("fake.pdf", b"<html>"),
                                        ("fake.docx", b"not a zip"), ("empty.png", b""), ("empty.txt", b"")])
def test_bytes_that_do_not_fit_the_extension_give_octet_stream(app, name, data):
    web, base, config, folder, session = app
    (folder / name).write_bytes(data)
    code, headers, body = raw(base, session, ids(base, session)[name])
    assert code == 200 and body == data and headers["Content-Type"] == "application/octet-stream"
    assert headers["Content-Disposition"].startswith("attachment;")


def test_classify_is_the_one_place_that_decides():
    assert classify("x.png", PNG) == ("image/png", True)
    assert classify("X.PNG", PNG) == ("image/png", True)
    assert classify("x.png", HTML) == ("application/octet-stream", False)
    assert classify("x.svg", SVG) == ("application/octet-stream", False)
    assert classify("x.png", b"") == ("application/octet-stream", False)


def test_the_type_is_remembered_in_the_catalog_but_never_trusted(app):
    web, base, config, folder, session = app
    (folder / "a.png").write_bytes(PNG)
    fid = ids(base, session)["a.png"]
    assert raw(base, session, fid)[0] == 200
    with sqlite3.connect(config.state_dir / "files.sqlite") as conn:
        assert conn.execute("SELECT mime FROM files WHERE id=?", (fid,)).fetchone()[0] == "image/png"
        conn.execute("UPDATE files SET mime='text/html' WHERE id=?", (fid,))
    assert raw(base, session, fid)[1]["Content-Type"] == "image/png"


# --- Content-Disposition ----------------------------------------------------------------------------------


def test_the_disposition_survives_quotes_unicode_and_percent_signs_in_a_real_name(app):
    web, base, config, folder, session = app
    names = ['say "hi"; x=1.png', "Übersicht – Ärger 日本.png", "%41%0d%0a.png"]
    for name in names:
        (folder / name).write_bytes(PNG)
    found = ids(base, session)
    for name in names:
        code, headers, _ = raw(base, session, found[name], "download")
        assert code == 200
        lines = headers.get_all("Content-Disposition")
        assert len(lines) == 1 and "\r" not in lines[0] and "\n" not in lines[0]
        head, _, star = lines[0].partition("; filename*=UTF-8''")
        assert urllib.parse.unquote(star) == name
        fallback = head.split('filename="', 1)[1]
        assert fallback.endswith('"') and '"' not in fallback[:-1] and "\\" not in fallback and ";" not in fallback
        assert all(0x20 <= ord(ch) < 0x7F for ch in fallback)
        assert "x-evil" not in {h.lower() for h in headers.keys()}


@pytest.mark.parametrize("name", ["a\r\nX-Evil: 1.png", "a\nb.png", 'q"uote.png', "x\x00y.png", "‮txt.png", "\ud800.png", ""])
def test_content_disposition_never_lets_a_name_break_out(name):
    for kind in ("inline", "attachment", "bogus"):
        value = content_disposition(kind, name)
        assert "\r" not in value and "\n" not in value and "\x00" not in value
        assert value.startswith(("inline;", "attachment;"))
        assert value.count('"') == 2
        assert value.isascii()


def test_a_name_with_a_line_break_in_the_catalog_is_not_served_at_all(app):
    web, base, config, folder, session = app
    (folder / "a.png").write_bytes(PNG)
    fid = ids(base, session)["a.png"]
    with sqlite3.connect(config.state_dir / "files.sqlite") as conn:
        conn.execute("UPDATE files SET name=? WHERE id=?", ("a\r\nX-Evil: 1.png", fid))
    code, headers, body = raw(base, session, fid)
    assert code == 404 and "X-Evil" not in headers


# --- paths, links, locked names ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad", ["..", "%2e%2e", "%2e%2e%2f", "f_..%2f..", "a.b", "f_aaaaaaaaaaaaaaaa", "F_AAAAAAAAAAAAAAAA",
                                 "f_" + "a" * 70, "etc"])
def test_traversal_and_unknown_ids_are_not_found(app, bad):
    web, base, config, folder, session = app
    (folder / "a.png").write_bytes(PNG)
    ids(base, session)
    for route in ("raw", "download"):
        assert raw(base, session, bad, route)[0] == 404


def test_a_catalog_row_cannot_be_bent_into_a_path_outside_or_a_locked_name(app, tmp_path):
    web, base, config, folder, session = app
    outside = tmp_path / "home" / "outside.png"
    outside.write_bytes(PNG)
    (folder / "a.png").write_bytes(PNG)
    (folder / "b.png").write_bytes(PNG)
    (folder / ".env").write_text("TOKEN=not-a-real-one")
    found = ids(base, session)
    for name, evil in (("a.png", "../outside.png"), ("b.png", ".env")):
        for route in ("raw", "download"):  # a refused read refreshes the row, so bend it again each time
            with sqlite3.connect(config.state_dir / "files.sqlite") as conn:
                conn.execute("UPDATE files SET name=? WHERE id=?", (evil, found[name]))
            code, _, body = raw(base, session, found[name], route)
            assert code == 404 and b"TOKEN" not in body and PNG not in body


def test_a_file_swapped_for_a_symlink_after_listing_is_not_followed(app, tmp_path):
    web, base, config, folder, session = app
    secret = tmp_path / "home" / "private.png"
    secret.write_bytes(PNG + b"private")
    (folder / "a.png").write_bytes(PNG)
    fid = ids(base, session)["a.png"]
    (folder / "a.png").unlink()
    os.symlink(secret, folder / "a.png")
    for route in ("raw", "download"):
        code, _, body = raw(base, session, fid, route)
        assert code == 404 and b"private" not in body


def test_a_folder_swapped_for_a_symlink_after_listing_is_not_followed(app, tmp_path):
    web, base, config, folder, session = app
    other = tmp_path / "home" / "elsewhere"
    other.mkdir()
    (other / "a.png").write_bytes(PNG + b"private")
    (folder / "sub").mkdir()
    (folder / "sub" / "a.png").write_bytes(PNG)
    sub = ids(base, session)["sub"]
    fid = ids(base, session, sub)["a.png"]
    (folder / "sub" / "a.png").unlink()
    (folder / "sub").rmdir()
    os.symlink(other, folder / "sub")
    code, _, body = raw(base, session, fid)
    assert code == 404 and b"private" not in body


def test_a_hard_linked_file_and_a_folder_are_not_delivered(app, tmp_path):
    web, base, config, folder, session = app
    (folder / "a.png").write_bytes(PNG)
    (folder / "sub").mkdir()
    found = ids(base, session)
    os.link(folder / "a.png", tmp_path / "home" / "second-name.png")
    assert raw(base, session, found["a.png"])[0] == 404
    assert raw(base, session, found["sub"])[0] == 404
    assert raw(base, session, found["sub"], "download")[0] == 404


def test_a_vanished_file_is_not_found_and_a_changed_one_asks_for_a_reload(app):
    web, base, config, folder, session = app
    (folder / "gone.png").write_bytes(PNG)
    (folder / "moved.png").write_bytes(PNG)
    found = ids(base, session)
    (folder / "gone.png").unlink()
    assert raw(base, session, found["gone.png"])[0] == 404
    (folder / "moved.png").write_bytes(PNG + b"more")
    assert raw(base, session, found["moved.png"])[0] == 409
    code, _, body = raw(base, session, found["moved.png"])  # the row was refreshed
    assert code == 200 and body == PNG + b"more"


def test_a_file_over_25_mb_is_refused_without_reading_it(app):
    web, base, config, folder, session = app
    with open(folder / "big.png", "wb") as handle:
        handle.truncate(26 * 1024 * 1024)
    code, _, body = raw(base, session, ids(base, session)["big.png"])
    assert code == 413 and json.loads(body) == {"error": "the file is too large"}


def test_a_busy_file_area_is_a_503_and_not_a_too_large_413(app, monkeypatch):
    # C3-04: files.Busy is a LimitError; the delivery caught it as "too large" and told the browser 413
    from personal_agent import files
    from personal_agent.filecatalog import FileService

    web, base, config, folder, session = app
    (folder / "a.png").write_bytes(PNG)
    fid = ids(base, session)["a.png"]

    def busy(self, *args, **kwargs):
        raise files.Busy("the catalog is busy")

    for method, extra in (("read", None), ("resolve", {"If-None-Match": '"anything"'})):
        monkeypatch.setattr(FileService, method, busy)
        code, headers, body = raw(base, session, fid, extra=extra)
        assert code == 503 and headers["Retry-After"] == "2", method
        assert json.loads(body) == {"error": "busy, try again"}, method
    monkeypatch.undo()
    assert raw(base, session, fid)[0] == 200  # once the area is free again the file comes out


# --- who may ask ------------------------------------------------------------------------------------------


def test_without_a_session_the_answer_is_401_and_without_the_module_404(app, tmp_path):
    web, base, config, folder, session = app
    (folder / "a.png").write_bytes(PNG)
    fid = ids(base, session)["a.png"]
    for route in ("raw", "download"):
        code, headers, body = fetch(f"{base}/api/files/{fid}/{route}")
        assert code == 401 and json.loads(body) == {"error": "unauthorized"} and "Content-Disposition" not in headers
        assert fetch(f"{base}/api/files/{fid}/{route}", {"Cookie": "pa_session=nope"})[0] == 401


def test_the_module_off_means_not_found(tmp_path):
    server, base, config, home, session = build(tmp_path, ())
    try:
        assert fetch(f"{base}/api/files/f_aaaaaaaaaaaaaaaa/raw", session)[0] == 404
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("role", ["office", "employee", "device"])
def test_only_the_owner_gets_content_in_d2(app, role):
    web, base, config, folder, session = app
    (folder / "a.png").write_bytes(PNG)
    fid = ids(base, session)["a.png"]
    auth.Accounts(config.state_dir).file.update(lambda data: data["users"]["marco"].update(role=role))
    for route in ("raw", "download"):
        code, headers, body = raw(base, session, fid, route)
        assert code == 403 and PNG not in body and "Content-Disposition" not in headers


def test_an_id_the_catalog_does_not_know_any_more_is_not_found(app):
    web, base, config, folder, session = app
    (folder / "a.png").write_bytes(PNG)
    fid = ids(base, session)["a.png"]
    assert raw(base, session, fid)[0] == 200
    (config.state_dir / "files.sqlite").unlink()  # the catalog is derived data: ids of the old one are gone
    assert raw(base, session, fid)[0] == 404
    assert ids(base, session)["a.png"] != fid


def test_a_range_request_is_refused_and_the_route_table_knows_the_two_routes(app):
    web, base, config, folder, session = app
    (folder / "a.png").write_bytes(PNG)
    fid = ids(base, session)["a.png"]
    code, headers, body = raw(base, session, fid, extra={"Range": "bytes=0-9"})
    assert code == 416 and PNG not in body
    rows = {(r.method, r.path): r.access for r in ROUTES}
    assert rows[("GET", "/api/files/<id>/raw")] == "session" and rows[("GET", "/api/files/<id>/download")] == "session"
    # D2 added no write route; D3 (ordering) adds these, D4 (upload) the PUT, D5 (trash) the trash routes; all session routes with CSRF and the write rate limit
    writes = {r.path for r in ROUTES if r.path.startswith("/api/files") and r.method != "GET"}
    assert writes == {"/api/files/<id>/labels", "/api/files/<id>/rename", "/api/files/<id>/move",
                      "/api/files/<id>/copy", "/api/files/folders", "/api/files/journal/<id>/undo",
                      "/api/files/folders/<id>/upload", "/api/files/<id>/trash", "/api/files/trash",
                      "/api/files/trash/<nr>", "/api/files/trash/<nr>/restore"}


# --- caching ----------------------------------------------------------------------------------------------


def test_if_none_match_gives_304_without_a_body_and_a_changed_file_does_not(app):
    web, base, config, folder, session = app
    (folder / "a.png").write_bytes(PNG)
    fid = ids(base, session)["a.png"]
    _, headers, _ = raw(base, session, fid)
    etag = headers["ETag"]
    code, h304, body = raw(base, session, fid, extra={"If-None-Match": etag})
    assert code == 304 and body == b"" and h304["ETag"] == etag and h304["Cache-Control"] == "private, no-cache"
    assert raw(base, session, fid, extra={"If-None-Match": '"nope"'})[0] == 200
    assert raw(base, session, fid, extra={"If-None-Match": "*"})[0] == 304
    (folder / "a.png").write_bytes(PNG + b"new")
    assert raw(base, session, fid, extra={"If-None-Match": etag})[0] == 409  # reload first, never a stale 304
    code, headers, body = raw(base, session, fid, extra={"If-None-Match": etag})
    assert code == 200 and body == PNG + b"new" and headers["ETag"] != etag


def test_etag_helpers():
    assert etag_header("abc") == '"abc"'
    assert etag_matches('"abc"', "abc") and etag_matches('W/"abc"', "abc") and etag_matches('"x", "abc"', "abc")
    assert not etag_matches('"abd"', "abc") and not etag_matches(None, "abc") and not etag_matches("abc", "abc")


# --- limits -----------------------------------------------------------------------------------------------


def test_the_read_rate_limit_counts_lists_and_content_alike(app):
    web, base, config, folder, session = app
    (folder / "a.png").write_bytes(PNG)
    fid = ids(base, session)["a.png"]  # one read
    now = [1000.0]
    web.file_rate = auth.RateLimit(clock=lambda: now[0], general=4)
    for _ in range(2):
        assert raw(base, session, fid)[0] == 200
    assert fetch(base + "/api/files", session)[0] == 200
    assert raw(base, session, fid, "download")[0] == 200
    code, headers, body = raw(base, session, fid)
    assert code == 429 and int(headers["Retry-After"]) >= 1 and PNG not in body
    assert fetch(base + "/api/files", session)[0] == 429
    now[0] += 61
    assert raw(base, session, fid)[0] == 200


def test_the_journal_and_the_trash_list_count_against_the_read_rate_too(app):
    web, base, config, folder, session = app  # F-06: both lists used to run past the limit
    now = [1000.0]
    web.file_rate = auth.RateLimit(clock=lambda: now[0], general=3)
    assert fetch(base + "/api/files/journal", session)[0] == 200
    assert fetch(base + "/api/files/trash", session)[0] == 200
    assert fetch(base + "/api/files", session)[0] == 200
    for path in ("/api/files/journal", "/api/files/trash", "/api/files"):
        code, headers, _ = fetch(base + path, session)
        assert code == 429 and int(headers["Retry-After"]) >= 1
    now[0] += 61
    assert fetch(base + "/api/files/trash", session)[0] == 200


def test_the_default_limit_is_120_reads_a_minute_per_session(app):
    web, base, config, folder, session = app
    assert web.file_rate.general == 120


def enters_soon(gate, seconds=3.0):
    """The server gives its place back just after the last byte left, so the test waits a moment for it."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if gate.try_enter():
            return True
        time.sleep(0.02)
    return False


def test_a_busy_gate_answers_503_and_frees_up_again(app):
    web, base, config, folder, session = app
    (folder / "a.png").write_bytes(PNG)
    fid = ids(base, session)["a.png"]
    web.transfers = TransferGate(1)
    assert web.transfers.try_enter()
    code, headers, body = raw(base, session, fid)
    assert code == 503 and headers["Retry-After"] == "2" and PNG not in body
    web.transfers.leave()
    assert raw(base, session, fid)[0] == 200
    assert enters_soon(web.transfers)  # the finished delivery gave its place back
    web.transfers.leave()
    assert raw(base, session, "f_aaaaaaaaaaaaaaaa")[0] == 404  # and so does a refused one
    assert enters_soon(web.transfers)


def test_the_default_gate_lets_four_through():
    gate = TransferGate()
    assert [gate.try_enter() for _ in range(5)] == [True, True, True, True, False]
    gate.leave()
    assert gate.try_enter()


def test_bulk_reading_leaves_one_audit_line_without_names(app):
    web, base, config, folder, session = app
    (folder / "Geheim Mia.png").write_bytes(PNG)
    fid = ids(base, session)["Geheim Mia.png"]
    web.file_bulk = BulkWatch(limit=3)
    for _ in range(6):
        assert raw(base, session, fid)[0] == 200
    lines = [e for e in read_audit(config.state_dir, 50) if e.get("area") == "files" and e.get("op") == "bulk_read"]
    assert len(lines) == 1 and lines[0]["person"] == "marco" and lines[0]["actor"] == "person"
    text = json.dumps(read_audit(config.state_dir, 50))
    assert "Geheim" not in text and fid not in text and "Nightporch-Dateien" not in text


def test_bulk_watch_flags_once_per_window_and_forgets_old_reads():
    now = [0.0]
    watch = BulkWatch(limit=3, window_s=60, clock=lambda: now[0])
    assert [watch.note("s") for _ in range(3)] == [False, False, False]
    assert watch.note("s") is True and watch.note("s") is False
    assert watch.note("other") is False
    now[0] = 30
    assert watch.note("s") is False
    now[0] = 200  # everything older than the window is forgotten, a new burst flags again
    assert [watch.note("s") for _ in range(3)] == [False, False, False]
    assert watch.note("s") is True


def test_slow_reads_never_count_as_bulk():
    now = [0.0]
    watch = BulkWatch(limit=3, window_s=60, clock=lambda: now[0])
    for i in range(20):
        now[0] = i * 30.0  # two a minute
        assert watch.note("s") is False


def test_listings_and_content_stay_free_of_paths_and_inodes(app):
    web, base, config, folder, session = app
    (folder / "a.png").write_bytes(PNG)
    fid = ids(base, session)["a.png"]
    _, headers, _ = raw(base, session, fid)
    text = "\n".join(f"{k}: {v}" for k, v in headers.items())
    assert str(folder) not in text and "Nightporch-Dateien" not in text
