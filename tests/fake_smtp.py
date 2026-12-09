"""A tiny in-process SMTP submission server for the send tests (127.0.0.1, test-only certificate).

It speaks just enough ESMTP for smtplib: EHLO, STARTTLS, AUTH PLAIN, MAIL, RCPT, DATA, QUIT.
It records the commands (never the AUTH payload) and whether AUTH came before TLS, so tests can
prove that the password only travels inside TLS. No test touches a real mail server.
"""

from __future__ import annotations

import base64
import socket
import ssl
import threading


class FakeSMTP:
    def __init__(self, cert: str, key: str, *, user: str, password: str, starttls: bool = True,
                 reject_rcpt: bool = False, offer_auth: bool = True, auth_fail: str = "535",
                 drop_after_data: bool = False) -> None:
        self.user = user
        self.offer_auth = offer_auth          # False: no AUTH after STARTTLS (no_auth)
        self.auth_fail = auth_fail            # the code for a refused login ("454" = temporary)
        self.drop_after_data = drop_after_data  # take the message, then hang up without an answer
        self.password = password
        self.offer_starttls = starttls
        self.reject_rcpt = reject_rcpt
        self.commands: list[str] = []
        self.messages: list[dict] = []
        self.auth_before_tls = False
        self._context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        self._context.load_cert_chain(cert, key)
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(4)
        self._sock.settimeout(0.2)
        self.port = self._sock.getsockname()[1]
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        self._thread.join(timeout=5)
        self._sock.close()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except (socket.timeout, OSError):
                continue
            try:
                conn.settimeout(5)
                self._session(conn)
            except (OSError, ssl.SSLError):
                pass
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

    def _session(self, conn: socket.socket) -> None:
        tls = False
        reader = conn.makefile("rb")

        def send(line: str) -> None:
            conn.sendall(line.encode("ascii") + b"\r\n")

        send("220 fake.test ESMTP")
        sender, recipients = None, []
        while True:
            raw = reader.readline(4096)
            if not raw:
                return
            line = raw.decode("ascii", "replace").rstrip("\r\n")
            verb = line.split(" ", 1)[0].upper()
            self.commands.append("AUTH" if verb == "AUTH" else line)
            if verb in ("EHLO", "HELO"):
                features = ["250-fake.test"]
                if self.offer_starttls and not tls:
                    features.append("250-STARTTLS")
                if tls and self.offer_auth:
                    features.append("250-AUTH PLAIN")
                features.append("250 8BITMIME")
                for feature in features:
                    send(feature)
            elif verb == "STARTTLS" and self.offer_starttls and not tls:
                send("220 go ahead")
                conn = self._context.wrap_socket(conn, server_side=True)
                reader = conn.makefile("rb")
                tls = True
            elif verb == "AUTH":
                if not tls:
                    self.auth_before_tls = True
                    send("530 must issue STARTTLS first")
                    continue
                parts = line.split(" ")
                try:
                    decoded = base64.b64decode(parts[2]).split(b"\0")
                    ok = decoded[1].decode() == self.user and decoded[2].decode() == self.password
                except (IndexError, ValueError):
                    ok = False
                send("235 ok" if ok else f"{self.auth_fail} authentication failed")
            elif verb == "MAIL":
                sender = line[10:].strip("<>")
                send("250 ok")
            elif verb == "RCPT":
                if self.reject_rcpt:
                    send("550 no such user")
                else:
                    recipients.append(line[8:].strip("<>"))
                    send("250 ok")
            elif verb == "DATA":
                send("354 end with .")
                data = b""
                while not data.endswith(b"\r\n.\r\n"):
                    chunk = reader.readline(65536)
                    if not chunk:
                        return
                    data += chunk
                self.messages.append({"from": sender, "to": list(recipients), "data": data[:-5], "tls": tls})
                if self.drop_after_data:  # the server took the mail, the answer is lost
                    reader.close()
                    conn.close()
                    return
                send("250 queued")
            elif verb == "QUIT":
                send("221 bye")
                return
            elif verb == "RSET":
                sender, recipients = None, []
                send("250 ok")
            else:
                send("502 not implemented")
