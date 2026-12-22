"""The web app build (web/ -> src/personal_agent/web/dist/) and the listener that serves it (L1-8 stage A)."""
import dataclasses
import hashlib
import json
import re
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from personal_agent.config import Config
from personal_agent.focus import OWNER_ID, SHARED, FocusStore, Person
from personal_agent.server import Agent
from personal_agent.telephony import FakeProvider
from personal_agent.web.listener import APP_CSP, DIST_DIR, make_web_server

ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "web"
ORIGIN = "https://agent.example.org:8788"

# keep in step with INPUTS in web/scripts/manifest.mjs
INPUT_DIRS = ("src", "public")
INPUT_FILES = ("index.html", "package.json", "package-lock.json", "vite.config.js", "svelte.config.js")

needs_dist = pytest.mark.skipif(not (DIST_DIR / "manifest.json").exists(), reason="web app not built")


def read_manifest() -> dict:
    return json.loads((DIST_DIR / "manifest.json").read_text())


def input_hash() -> str:
    paths = []
    for name in INPUT_DIRS:
        base = WEB / name
        # backups (*.bak*, gitignored) are not sources; keep in step with isBackup in manifest.mjs
        paths += [p for p in base.rglob("*") if p.is_file() and ".bak" not in p.name]
    paths += [WEB / name for name in INPUT_FILES]
    h = hashlib.sha256()
    for rel, path in sorted((p.relative_to(WEB).as_posix(), p) for p in paths):
        h.update((rel + "\0").encode())
        h.update((hashlib.sha256(path.read_bytes()).hexdigest() + "\n").encode())
    return h.hexdigest()


# --- the build output ---------------------------------------------------------------------------------------

@needs_dist
def test_manifest_lists_existing_files_with_matching_hashes():
    manifest = read_manifest()
    assert manifest["version"] == 1 and manifest["entry"] == "index.html"
    files = manifest["files"]
    assert "index.html" in files and "OFL-HankenGrotesk.txt" in files
    on_disk = {p.relative_to(DIST_DIR).as_posix() for p in DIST_DIR.rglob("*") if p.is_file()}
    assert on_disk - {"manifest.json"} == set(files)  # nothing missing, nothing stray
    for rel, meta in files.items():
        data = (DIST_DIR / rel).read_bytes()
        assert hashlib.sha256(data).hexdigest() == meta["sha256"], rel
        assert len(data) == meta["size"], rel


@needs_dist
def test_dist_matches_the_source_state():
    """A changed source without a rebuild fails here: run `npm ci && npm run build` in web/."""
    assert read_manifest()["input_hash"] == input_hash()


@needs_dist
def test_built_shell_has_no_inline_code_and_only_own_assets():
    html = (DIST_DIR / "index.html").read_text()
    assert "<noscript>" in html and "<h1>Anmelden</h1>" in html  # more than an empty frame without JS
    for script in re.findall(r"<script\b([^>]*)>(.*?)</script>", html, re.S):
        assert 'src="/app/assets/' in script[0] and script[1].strip() == ""
    assert "<style" not in html and "style=" not in html
    assert not re.search(r"\son[a-z]+=", html)  # no inline event handlers
    assert not re.search(r"(?:src|href)=\"(?:https?:)?//", html)  # nothing from another origin
    for ref in re.findall(r"(?:src|href)=\"(/app/[^\"]+)\"", html):
        assert (DIST_DIR / ref.removeprefix("/app/")).is_file(), ref


@needs_dist
def test_built_code_has_no_dynamic_code_execution():
    # innerHTML appears in the Svelte runtime for its own static templates; foreign text is checked in the sources
    for path in (DIST_DIR / "assets").glob("*.js"):
        code = path.read_text()
        assert "eval(" not in code and "new Function(" not in code, path.name


def test_sources_never_render_foreign_text_as_html():
    for path in (WEB / "src").rglob("*"):
        if path.suffix in {".svelte", ".js"}:
            text = path.read_text()
            assert "{@html" not in text and "innerHTML" not in text, path.name


def test_client_upload_limit_matches_the_server_limit():
    # The Files screen refuses oversized files before sending them; if its limit drifts above the server's,
    # users upload for minutes and only then get a 413 (and below it, files the server accepts are refused).
    from personal_agent import fileupload

    text = (WEB / "src" / "lib" / "files.js").read_text()
    match = re.search(r"export const MAX_UPLOAD_BYTES = (\d+) \* 1024 \* 1024;", text)
    assert match, "MAX_UPLOAD_BYTES not found in web/src/lib/files.js"
    assert int(match.group(1)) * 1024 * 1024 == fileupload.MAX_UPLOAD_BYTES


def test_stage_b_screens_are_routed_and_hide_the_telegram_settings():
    from personal_agent.settings import GROUPS

    routes = (WEB / "src" / "routes.js").read_text()
    for route_id in ("freigaben", "einstellungen", "system"):
        assert f"id: '{route_id}'" in routes, route_id
    meta = (WEB / "src" / "lib" / "settingsMeta.js").read_text()
    for _, keys, _ in GROUPS:
        for key in keys:
            if "TELEGRAM" in key:
                assert key in meta.split("GROUP_TEXT")[0], key  # listed under HIDDEN
    for name in ("Approvals", "Settings", "System", "ConfirmDialog"):
        src = next((WEB / "src").rglob(name + ".svelte")).read_text()
        assert "{@html" not in src and "innerHTML" not in src and "localStorage" not in src, name


@needs_dist
def test_focus_goes_to_a_field_only_after_it_is_enabled_again():
    """A field that is still disabled takes no focus: after `busy` ends the page has to be updated first."""
    for name in ("AddForm", "ConfirmDialog", "FeedbackDialog", "FileDetail"):
        src = (WEB / "src" / "components" / f"{name}.svelte").read_text(encoding="utf-8")
        assert re.search(r"busy = false;(?:\n[^\n]*){1,3}await tick\(\);[^\n]*\n[^\n]*focus\(", src), name


def test_the_file_screen_writes_only_into_the_folder_it_shows():
    src = (WEB / "src" / "screens" / "Files.svelte").read_text(encoding="utf-8")
    assert "target: shownFolder || root.id" in src and "folderParent = shownFolder" in src
    assert "parent: folder," not in src and "target: folder" not in src
    assert "location.replace('#/dateien')" in src  # a folder that is gone leaves no entry for "back"
    pump = src[src.index("async function pump()"):src.index("async function send(item)")]
    assert "working +=" not in pump  # a running upload holds back no other reload
    assert "addEventListener('drop', beside)" in src and "scrollPaddingBottom" in src


def test_built_app_contains_the_stage_b_screens():
    code = "".join(p.read_text() for p in (DIST_DIR / "assets").glob("*.js"))
    for needle in ("/api/approvals", "/api/settings", "/api/system", "/api/confirm", "one-time-code"):
        assert needle in code, needle


@needs_dist
def test_font_licence_ships_with_the_build():
    assert "SIL OPEN FONT LICENSE" in (DIST_DIR / "OFL-HankenGrotesk.txt").read_text().upper()


def test_csp_allows_no_inline_code_and_no_other_origin():
    assert "unsafe-inline" not in APP_CSP and "unsafe-eval" not in APP_CSP
    directives = dict(part.strip().split(" ", 1) for part in APP_CSP.split(";") if part.strip())
    assert directives["default-src"] == "'self'" and directives["frame-ancestors"] == "'none'"
    assert "script-src" not in directives and "style-src" not in directives  # both fall back to 'self'
    assert "http" not in APP_CSP


# --- served by the listener -----------------------------------------------------------------------------------

def make_config(tmp_path, **extra):
    return Config(state_dir=tmp_path / "state", status_dir=tmp_path / "sessions", port=0, web_port=0,
                  web_enabled=True, web_origin=ORIGIN, **extra)


@pytest.fixture
def web(tmp_path):
    config = make_config(tmp_path)
    server = make_web_server(Agent(config, provider=FakeProvider()))
    threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
    yield server, f"http://127.0.0.1:{server.server_address[1]}", config
    server.shutdown()
    server.server_close()


def fetch(url):
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            return r.status, r.headers, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e.read()


@needs_dist
def test_listener_serves_the_shell_and_every_asset_with_type_and_cache(web):
    _, base, _ = web
    code, headers, body = fetch(base + "/app/")
    assert code == 200 and body == (DIST_DIR / "index.html").read_bytes()
    assert headers["Content-Type"] == "text/html; charset=utf-8" and headers["Cache-Control"] == "no-cache"
    assert headers["Content-Security-Policy"] == APP_CSP
    types = {".js": "text/javascript", ".css": "text/css", ".woff2": "font/woff2", ".txt": "text/plain"}
    for rel in read_manifest()["files"]:
        if rel == "index.html":
            continue
        code, headers, body = fetch(base + "/app/" + rel)
        assert code == 200 and body == (DIST_DIR / rel).read_bytes(), rel
        suffix = "." + rel.rsplit(".", 1)[1]
        assert headers["Content-Type"].startswith(types[suffix]), rel
        assert headers["Content-Security-Policy"] == APP_CSP
        if rel.startswith("assets/"):
            assert "immutable" in headers["Cache-Control"] and "max-age=31536000" in headers["Cache-Control"], rel
        else:
            assert headers["Cache-Control"] == "no-cache", rel
    assert fetch(base + "/app/assets/missing.js")[0] == 404


# --- /api/today: the focus view -------------------------------------------------------------------------------

def sign_in(base, config, user="marco"):
    from test_web_auth import call, jar, set_up
    _, _, done, headers = set_up(base, config, user=user)
    return {"Cookie": jar(headers), "X-CSRF-Token": done["csrf"]}, call


def seed(config):
    store = FocusStore(config.state_dir)
    me = Person(OWNER_ID)
    store.add(me, "Angebot schreiben", "focus")
    done, _ = store.add(me, "Rechnung prüfen", "focus")
    store.complete(me, done.id)
    store.add(me, "Geheimes Geschenk", "focus", private=True)
    store.add(me, "<b>Mail</b> an Mia", "inbox")
    store.add(me, "Spaziergang mit Ben", "joy")
    store.add(me, "Milch", "shopping")
    store.add(Person("mia"), "Fremde Aufgabe", "focus", owner=SHARED)


def test_today_has_no_focus_data_when_the_module_is_off(tmp_path):
    from test_web_auth import call, jar, set_up
    config = dataclasses.replace(make_config(tmp_path), modules=tuple(m for m in make_config(tmp_path).modules
                                                                      if m != "focus"))
    server = make_web_server(Agent(config, provider=FakeProvider()))
    threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        _, _, done, headers = set_up(base, config)
        head = {"Cookie": jar(headers), "X-CSRF-Token": done["csrf"]}
        code, _, body = call(base + "/api/today", headers=head)
        assert code == 200 and body["focus"] is None and body["goal"] is None
    finally:
        server.shutdown()
        server.server_close()


def test_today_needs_a_sign_in(web):
    from test_web_auth import call
    _, base, _ = web
    assert call(base + "/api/today")[0] == 401


def test_today_shows_the_focus_lists_of_the_sole_owner(web):
    _, base, config = web
    head, call = sign_in(base, config)
    seed(config)
    code, _, body = call(base + "/api/today", headers=head)
    assert code == 200 and body["goal"] is None  # no revenue source exists: the app says "keine Daten"
    focus = body["focus"]
    kinds = {entry["kind"]: entry for entry in focus["lists"]}
    own = kinds["own"]["items"]
    assert {(i["text"], i["done"]) for i in own} >= {("Angebot schreiben", False), ("Rechnung prüfen", True)}
    assert "Geheimes Geschenk" in {i["text"] for i in own}  # the owner's own private item
    assert [i["text"] for i in focus["inbox"]] == ["<b>Mail</b> an Mia"]  # text stays text: the app escapes it
    assert [i["text"] for i in focus["joy"]] == ["Spaziergang mit Ben"]
    assert "shared" in kinds and "Fremde Aufgabe" in {i["text"] for i in kinds["shared"]["items"]}
    for entry in focus["lists"]:
        assert set(entry) == {"kind", "name", "items"}
        for item in entry["items"]:
            assert set(item) == {"id", "text", "done"}


def test_today_keeps_private_items_of_others_private(web):
    _, base, config = web
    head, call = sign_in(base, config)
    store = FocusStore(config.state_dir)
    store.add(Person("mia"), "Nur für Mia", "focus", owner="mia", private=True)
    store.add(Person("mia"), "Für alle sichtbar", "focus", owner="mia")
    code, _, body = call(base + "/api/today", headers=head)
    texts = {i["text"] for entry in body["focus"]["lists"] for i in entry["items"]}
    assert code == 200
    assert "Für alle sichtbar" in texts
    assert "Nur für Mia" not in texts


def test_today_cuts_long_texts_and_survives_a_broken_store(web):
    _, base, config = web
    head, call = sign_in(base, config)
    FocusStore(config.state_dir).add(Person(OWNER_ID), "x" * 290, "inbox")
    assert len(call(base + "/api/today", headers=head)[2]["focus"]["inbox"][0]["text"]) <= 300
    (config.state_dir / "focus.db").write_bytes(b"not a database" * 100)
    code, _, body = call(base + "/api/today", headers=head)
    assert code == 200 and body["focus"] == {"unavailable": True}
