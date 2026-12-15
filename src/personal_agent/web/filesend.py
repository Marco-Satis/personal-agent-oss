"""Delivery of file content to the browser (package D2 of the file management, design MB622 3.6).

Pure helpers, no I/O and no listener state beyond three small counters:

* `classify`: the Content-Type comes only from the table below, never from the client, never from
  `mimetypes`, never from the extension alone. The extension and the first bytes must agree, else
  the file is an anonymous download (`application/octet-stream`). Only PNG, JPEG, GIF and WebP are
  ever shown inline; HTML, SVG, XML, scripts and everything unknown are downloads, always.
* `content_disposition`: a quoted ASCII fallback plus an RFC 5987 `filename*`, with no way for a file
  name to end the header or add one (the name is foreign text).
* `TransferGate`: at most N deliveries at once (the listener has only 32 threads).
* `BulkWatch`: notices when one session reads far more files than a person would.
"""

from __future__ import annotations

import codecs
import os
import re
import threading
import time
import urllib.parse
from collections import OrderedDict, deque
from typing import Callable

MAX_TRANSFERS = 4                 # deliveries at once (design 3.5)
FILE_READS_PER_MINUTE = 120       # read requests per session and minute
BULK_FILES = 300                  # more than this many deliveries ...
BULK_WINDOW_S = 600               # ... within this many seconds is one audit line and one notice
MAX_BULK_SESSIONS = 1_000

OCTET_STREAM = "application/octet-stream"
# the answer headers of every delivery: nosniff, a CSP that lets nothing run even if a type were wrong
# (`sandbox` without allow-scripts or allow-same-origin), same-origin only, private caching with revalidation
FILE_CSP = "default-src 'none'; sandbox; frame-ancestors 'none'"
CACHE_CONTROL = "private, no-cache"

_TEXT = "text/plain; charset=utf-8"
_ZIP = b"PK\x03\x04"


def _starts(*prefixes: bytes) -> Callable[[bytes], bool]:
    return lambda data: any(data.startswith(p) for p in prefixes)


def _webp(data: bytes) -> bool:
    return data[:4] == b"RIFF" and data[8:12] == b"WEBP"


def _text(data: bytes) -> bool:
    """Valid UTF-8 without NUL: anything else is not text, whatever its name says."""
    if b"\x00" in data:
        return False
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


# extension -> (content type, magic check, may be shown inline)
# Text types are served as `text/plain` attachments for now: the viewer of D7 fetches the bytes itself
# and puts them into a text node, so nothing but a raster image has to be inline.
_TABLE: dict[str, tuple[str, Callable[[bytes], bool], bool]] = {
    ".png": ("image/png", _starts(b"\x89PNG\r\n\x1a\n"), True),
    ".jpg": ("image/jpeg", _starts(b"\xff\xd8\xff"), True),
    ".jpeg": ("image/jpeg", _starts(b"\xff\xd8\xff"), True),
    ".gif": ("image/gif", _starts(b"GIF87a", b"GIF89a"), True),
    ".webp": ("image/webp", _webp, True),
    ".txt": (_TEXT, _text, False),
    ".md": (_TEXT, _text, False),
    ".json": (_TEXT, _text, False),
    ".csv": (_TEXT, _text, False),
    ".log": (_TEXT, _text, False),
    ".pdf": ("application/pdf", _starts(b"%PDF-"), False),
    ".docx": ("application/vnd.openxmlformats-officedocument.wordprocessingml.document", _starts(_ZIP), False),
    ".xlsx": ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", _starts(_ZIP), False),
    ".pptx": ("application/vnd.openxmlformats-officedocument.presentationml.presentation", _starts(_ZIP), False),
    ".odt": ("application/vnd.oasis.opendocument.text", _starts(_ZIP), False),
    ".ods": ("application/vnd.oasis.opendocument.spreadsheet", _starts(_ZIP), False),
    ".zip": ("application/zip", _starts(_ZIP), False),
}
# Deliberately absent: .html .htm .xhtml .svg .xml .js .mjs .css .sh .py ... They fall through to OCTET_STREAM.


def classify(name: str, data: bytes) -> tuple[str, bool]:
    """(content type, may be shown inline) for a file name and its bytes.

    A file whose extension is unknown, or whose first bytes do not fit its extension, is an
    `application/octet-stream` download.
    """
    entry = _TABLE.get(os.path.splitext(name)[1].lower())
    if entry is None or not data or not entry[1](data):
        return OCTET_STREAM, False
    return entry[0], entry[2]


def magic_ok(name: str, head: bytes, complete: bool) -> bool:
    """Whether the first bytes of an upload fit the extension of its name (package D4).

    `head` is the start of the file, `complete` says it is the whole file. A known type must fit its
    extension (a `.png` that is HTML is refused); an unknown extension is allowed, because such a file
    is never shown inline (`classify` makes it an anonymous download). Text is judged on the head only,
    so a character cut by the end of the head does not count as a fault unless the file is complete.
    """
    entry = _TABLE.get(os.path.splitext(name)[1].lower())
    if entry is None:
        return True
    if entry[1] is _text:
        if b"\x00" in head:
            return False
        decoder = codecs.getincrementaldecoder("utf-8")()
        try:
            decoder.decode(head, final=complete)
        except UnicodeDecodeError:
            return False
        return True
    return bool(head) and entry[1](head)


def _fallback_name(name: str) -> str:
    out = []
    for ch in name:
        code = ord(ch)
        out.append(ch if 0x20 <= code < 0x7F and ch not in '"\\%;' else "_")
    return ("".join(out).strip() or "download")[:120]


def content_disposition(disposition: str, name: str) -> str:
    """`inline` or `attachment` with the name as quoted ASCII and as RFC 5987 `filename*`.

    The percent-encoding leaves only letters, digits and `_.-~`, and the fallback keeps printable
    ASCII without quote, backslash, percent or semicolon, so CR, LF and quotes in a name can neither
    close the value nor start a new header.
    """
    if disposition not in ("inline", "attachment"):
        disposition = "attachment"
    encoded = urllib.parse.quote_from_bytes(name.encode("utf-8", "replace"), safe="")
    return f"{disposition}; filename=\"{_fallback_name(name)}\"; filename*=UTF-8''{encoded}"


def etag_header(etag: str) -> str:
    return f'"{etag}"'


def etag_matches(header: str | None, etag: str) -> bool:
    """Whether an `If-None-Match` value names this ETag (weak validators count, `*` matches)."""
    if not header:
        return False
    for part in header.split(","):
        part = part.strip()
        if part == "*":
            return True
        if part.startswith("W/"):
            part = part[2:]
        if part == etag_header(etag):
            return True
    return False


_STRICT_ETAG = re.compile(r'"([0-9a-f]{16})"')


def strict_if_match(header: str | None) -> str | None:
    """The ETag named by an `If-Match` header: exactly one quoted 16-hex value, else None.

    Unlike `etag_matches` this takes no `*`, no weak validator and no list: a write must name
    the exact version it saw.
    """
    if header is None:
        return None
    found = _STRICT_ETAG.fullmatch(header.strip())
    return found.group(1) if found else None


class TransferGate:
    """At most `limit` deliveries at once; a request over the limit is refused, not queued."""

    def __init__(self, limit: int = MAX_TRANSFERS) -> None:
        self._sem = threading.BoundedSemaphore(limit)

    def try_enter(self) -> bool:
        return self._sem.acquire(blocking=False)

    def leave(self) -> None:
        self._sem.release()


class BulkWatch:
    """Counts the deliveries of each session; `note` says True once per window when the count passes `limit`."""

    def __init__(self, limit: int = BULK_FILES, window_s: int = BULK_WINDOW_S,
                 clock: Callable[[], float] = time.time) -> None:
        self.limit, self.window_s, self.clock = limit, window_s, clock
        self._seen: OrderedDict[str, deque[float]] = OrderedDict()
        self._flagged: dict[str, float] = {}
        self._lock = threading.Lock()

    def note(self, key: str) -> bool:
        now = self.clock()
        with self._lock:
            times = self._seen.pop(key, None)
            if times is None:
                times = deque(maxlen=self.limit + 1)
            self._seen[key] = times  # most recent last
            while len(self._seen) > MAX_BULK_SESSIONS:
                old, _ = self._seen.popitem(last=False)
                self._flagged.pop(old, None)
            times.append(now)
            if len(times) <= self.limit or now - times[0] >= self.window_s:
                return False
            if now - self._flagged.get(key, -self.window_s) < self.window_s:
                return False
            self._flagged[key] = now
            return True
