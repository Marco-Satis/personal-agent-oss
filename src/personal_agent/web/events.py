"""Live updates for the app over server-sent events (design gate G3).

Events carry only ids and short fixed words (`approval.new`, `approval.resolved`, later `warning`,
`settings.changed`, `files.changed` with the root id only); the app fetches details over /api after sign-in. A ring buffer keeps the last
RING events, so a browser that reconnects with `Last-Event-ID` gets what it missed; if that is older
than the buffer, it gets `reset` and reloads. At most MAX_STREAMS streams at once, a comment every
HEARTBEAT_S seconds keeps proxies and the 15 s socket timeout happy, and a stream ends after
MAX_STREAM_S so a browser reconnects instead of holding a thread forever.

Event ids are "<boot>-<n>": `boot` is random per start of serve, so a browser that reconnects after a
restart with an id of the old run gets `reset` instead of a silently wrong replay (review 02.12.2026).
"""

from __future__ import annotations

import collections
import secrets
import threading

RING = 200
MAX_STREAMS = 8
# One person cannot take every live slot (audit F14). 4 and not 2: the app now shares one stream per tab,
# and a second tab or the old stream of a screen that is still closing must not lock the person out (C3-02).
MAX_STREAMS_PER_PERSON = 4
HEARTBEAT_S = 15.0
MAX_STREAM_S = 30 * 60


class EventHub:
    def __init__(self, ring: int = RING, max_streams: int = MAX_STREAMS) -> None:
        self._events: collections.deque[tuple[int, str, dict]] = collections.deque(maxlen=ring)
        self._next = 1
        self.boot = secrets.token_hex(4)  # this run's id prefix
        self._changed = threading.Condition()
        self._streams = threading.BoundedSemaphore(max_streams)
        self._per_person: dict[str, int] = {}
        self._people = threading.Lock()

    def parse_last_id(self, header: str | None) -> int:
        """The number of a Last-Event-ID of this run; no header: now; anything else: -1 (reset)."""
        if not header:
            return self.last_id
        boot, _, number = header.partition("-")
        return int(number) if boot == self.boot and number.isascii() and number.isdigit() and len(number) < 12 else -1

    def publish(self, kind: str, data: dict) -> int:
        with self._changed:
            event_id = self._next
            self._next += 1
            self._events.append((event_id, kind, dict(data)))
            self._changed.notify_all()
            return event_id

    @property
    def last_id(self) -> int:
        with self._changed:
            return self._next - 1

    def since(self, last_id: int) -> list[tuple[int, str, dict]] | None:
        """Events after `last_id`; None when some of them already left the buffer (the app reloads)."""
        with self._changed:
            return self._since(last_id)

    def _since(self, last_id: int) -> list[tuple[int, str, dict]] | None:
        if last_id < 0 or last_id > self._next - 1:
            return None  # an id from another run or a negative one: the app reloads (T-26, review 02.12.)
        if last_id == self._next - 1:
            return []
        if self._events and last_id < self._events[0][0] - 1:
            return None
        return [e for e in self._events if e[0] > last_id]

    def wait(self, last_id: int, timeout_s: float) -> list[tuple[int, str, dict]] | None:
        with self._changed:
            self._changed.wait_for(lambda: self._next - 1 != last_id, timeout=timeout_s)
            return self._since(last_id)

    def open_stream(self, person: str = "") -> bool:
        with self._people:
            if self._per_person.get(person, 0) >= MAX_STREAMS_PER_PERSON:
                return False
            if not self._streams.acquire(blocking=False):
                return False
            self._per_person[person] = self._per_person.get(person, 0) + 1
            return True

    def close_stream(self, person: str = "") -> None:
        with self._people:
            left = self._per_person.get(person, 0) - 1
            if left > 0:
                self._per_person[person] = left
            else:
                self._per_person.pop(person, None)
            self._streams.release()

    # --- adapters ---

    def approval_listener(self, kind: str, entry) -> None:  # noqa: ANN001 - remote.PendingApproval
        """For ApprovalInbox.listeners: ids and levels only, never the summary."""
        if kind == "new":
            self.publish("approval.new", {"id": entry.id, "number": entry.sequence, "level": entry.level})
        else:
            self.publish("approval.resolved", {"id": entry.id, "state": entry.state})
