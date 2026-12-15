"""Test host for the browser end-to-end run (L1-9): the REAL web listener in a throw-away state folder.

Started by run.mjs as a child process (PYTHONPATH=src). It builds the same objects `serve` does (Config, Agent,
ApprovalInbox, make_web_server), but with a fake telephony provider and a fake notifier: no call, no mail, no model,
no network beyond loopback. It prints exactly one JSON line with the port and the one-time setup link token, then
serves until it gets SIGTERM.

  python3 web/e2e/server.py --state-dir DIR --port PORT [--locked] [--points none|few|many] [--files]

The test password comes from E2E_PASSWORD (set by run.mjs). `--locked` sets the account up in advance and fills the
daily cap of wrong codes (W-M2), so the browser meets the HTTP-423 answer without fifty failed attempts.
`--files` switches the file management module on and fills a made-up root folder (D7): two small pictures in a
sub-folder, a text, a PDF-named file and a file whose NAME is markup, which must stay plain text. The home folder
of the host is a fresh temporary folder that is removed again on SIGTERM; no real file is ever read.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import struct
import sys
import tempfile
import threading
import time
import zlib
from datetime import date, timedelta
from pathlib import Path

from personal_agent.config import MODULE_DEFAULTS, Config
from personal_agent.focus import OWNER_ID, FocusStore, Person
from personal_agent.remote import ApprovalInbox
from personal_agent.server import Agent
from personal_agent.telephony import FakeProvider
from personal_agent.web import auth
from personal_agent.web.listener import make_web_server

USER = "testnutzer"
# Open points (steward V0) in the throw-away state: the text of the first one is markup and must stay plain text.
MARKUP_POINT = "Rechnung <b>prüfen</b> <img src=x onerror=\"window.__pwned=1\">"
APPROVAL_SUMMARY = "file notes/a.md <script>window.__pwned = 1</script>"  # must be shown as plain text


MARKUP_NAME = "<b>fett<b> <img src=x onerror=window.__pwned=1>.txt"  # a file name that must stay plain text


def make_png(width: int, height: int, rgb: tuple[int, int, int]) -> bytes:
    """A valid, flat-coloured PNG made with the standard library only."""
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    row = b"\x00" + bytes(rgb) * width
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(row * height)) + chunk(b"IEND", b""))


def seed_files(home: Path) -> Path:
    """The made-up file root below `home` (decision a of 15.12.2026: it is called Nightporch-Dateien)."""
    root = home / "Nightporch-Dateien"
    (root / "Fotos").mkdir(parents=True)
    (root / "Archiv").mkdir()
    (root / "Fotos" / "Strand.png").write_bytes(make_png(96, 64, (60, 120, 170)))
    (root / "Fotos" / "Wiese.png").write_bytes(make_png(96, 64, (90, 150, 80)))
    (root / "Notizen.txt").write_text("Erste Zeile der Notiz.\n<b>Kein Markup</b> hier.\n", encoding="utf-8")
    (root / "Angebot.pdf").write_bytes(b"%PDF-1.4\n% made-up demo file\n")
    (root / MARKUP_NAME).write_text("harmlos\n", encoding="utf-8")
    return root


class FakeNotifier:
    def post(self, text: str) -> bool:  # noqa: ARG002 - nothing leaves the process
        return True


def seed_points(state_dir: Path, how: str) -> None:
    """few: 3 points (overdue, deadline, condition); many: 6 points (the app folds from five). none: nothing."""
    if how == "none":
        return
    store = FocusStore(state_dir)
    me = Person(OWNER_ID, "owner")
    today = date.today()
    store.add_point(me, MARKUP_POINT, due=(today - timedelta(days=2)).isoformat(), minutes=10)
    store.add_point(me, "Steuerunterlagen an die Beratung schicken", due=(today + timedelta(days=5)).isoformat(), minutes=25)
    store.add_point(me, "Vertrag unterschreiben", condition="wenn die Änderungen eingearbeitet sind", minutes=5)
    if how == "many":
        store.add_point(me, "Angebot für den Neukunden durchsehen und mit einem sehr langen Zusatz versehen, damit der Umbruch sichtbar wird",
                        due=(today + timedelta(days=9)).isoformat(), minutes=45)
        store.add_point(me, "Termin beim Zahnarzt verschieben", minutes=5)
        store.add_point(me, "Reifenwechsel buchen", due=(today + timedelta(days=30)).isoformat(), minutes=15)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--locked", action="store_true")
    parser.add_argument("--points", choices=("none", "few", "many"), default="none")
    parser.add_argument("--files", action="store_true")
    args = parser.parse_args()
    password = os.environ.get("E2E_PASSWORD", "")
    state_dir = Path(args.state_dir)
    origin = f"http://localhost:{args.port}"  # a hostname: WebAuthn does not accept an IP address as rp id
    home: Path | None = None
    extra: dict = {}
    if args.files:
        home = Path(tempfile.mkdtemp(prefix="pa-e2e-home-"))
        os.environ["PA_FILES_ROOT"] = str(seed_files(home))  # this host is its own process: the environment is ours
        extra["modules"] = (*MODULE_DEFAULTS, "files")
    config = Config(state_dir=state_dir, status_dir=state_dir / "sessions", port=0, web_port=args.port,
                    web_enabled=True, web_origin=origin, **extra)
    inbox = ApprovalInbox(FakeNotifier(), "https://agent.tailnet.example", pin="731946")
    agent = Agent(config, provider=FakeProvider(), approvals=inbox)
    accounts = auth.Accounts(state_dir)
    token = ""
    if args.locked:
        setup = accounts.start_setup(USER)
        secret = auth.new_totp_secret()
        accounts.finish_setup(setup, password, secret, auth.totp_code(secret, auth.totp_step(time.time())))
        for _ in range(auth.CODE_FAILS_PER_DAY):
            accounts.note_wrong_code(USER)
        assert accounts.code_locked(USER)
    else:
        token = accounts.start_setup(USER)
        inbox.register("Write", 2, APPROVAL_SUMMARY, 600)
    seed_points(state_dir, args.points)
    server = make_web_server(agent)
    if home is not None:
        server.RequestHandlerClass.web.files_home = home
    threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
    done = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: done.set())
    signal.signal(signal.SIGINT, lambda *_: done.set())
    print(json.dumps({"origin": origin, "token": token}), flush=True)
    done.wait()
    server.shutdown()
    server.server_close()
    if home is not None:
        shutil.rmtree(home, ignore_errors=True)  # only the temporary folder this host created
    return 0


if __name__ == "__main__":
    sys.exit(main())
