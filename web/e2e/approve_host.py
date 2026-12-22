"""Test host for the approval-link browser run: the REAL approval server in a throw-away state folder.

Started by approve.mjs as a child process (PYTHONPATH=src). It builds the same objects `serve` does (Config, Agent,
ApprovalInbox, make_server), but with a fake telephony provider and a fake notifier: no call, no mail, no model, no
network beyond loopback. It registers a few open approvals, prints exactly one JSON line with the origin, the ids and a
random test token for the internal status endpoint, then serves until it gets SIGTERM.

  python3 web/e2e/approve_host.py --state-dir DIR --port PORT [--count N] [--no-referrer]

`--no-referrer` is a test switch for this process only: it sets `Referrer-Policy: no-referrer` on the pages, so the
browser sends `Origin: null` on the form POST. That is what a browser does when the real header is stricter than the
default, and the server must answer it with 403 and leave the approval open. There is no such setting in the product.
"""

from __future__ import annotations

import argparse
import json
import secrets
import signal
import sys
import threading
from pathlib import Path

import personal_agent.server as server_module
from personal_agent.config import Config
from personal_agent.remote import ApprovalInbox
from personal_agent.server import Agent, make_server
from personal_agent.telephony import FakeProvider

SUMMARY = "write notes/a.md <script>window.__pwned = 1</script>"  # must be shown as plain text


class FakeNotifier:
    def post(self, text: str) -> bool:  # noqa: ARG002 - nothing leaves the process
        return True


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--count", type=int, default=1)
    parser.add_argument("--no-referrer", action="store_true")
    args = parser.parse_args()
    if not 1 <= args.count <= 5:  # ApprovalInbox.MAX_PENDING
        parser.error("--count must be between 1 and 5")
    if args.no_referrer:
        server_module.PAGE_HEADERS["Referrer-Policy"] = "no-referrer"  # this host is its own process
    state_dir = Path(args.state_dir)
    origin = f"http://localhost:{args.port}"  # the browser sends exactly this as Origin on a same-origin POST
    token = secrets.token_urlsafe(32)
    config = Config(state_dir=state_dir, status_dir=state_dir / "sessions", port=args.port, api_token=token,
                    call_to="+447700900123", call_pin=str(secrets.randbelow(900000) + 100000),
                    public_approval_url=origin, language="de")
    inbox = ApprovalInbox(FakeNotifier(), origin, pin=str(secrets.randbelow(900000) + 100000))
    agent = Agent(config, provider=FakeProvider(), approvals=inbox)
    ids = [inbox.register("Write", 2, SUMMARY, 600).id for _ in range(args.count)]
    server = make_server(agent)
    threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
    done = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: done.set())
    signal.signal(signal.SIGINT, lambda *_: done.set())
    print(json.dumps({"origin": origin, "loopback": f"http://127.0.0.1:{args.port}", "ids": ids, "token": token}), flush=True)
    done.wait()
    server.shutdown()
    server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
