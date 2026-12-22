"""Focus lists, inbox, shopping list and joy island (module "focus").

The structure behind the day: every person has a focus list with at most three open items,
there is a shared list, an inbox for everything that comes to mind, a "later" list, a
shopping list and a joy island. The rules live here, in code, not in a prompt:

1. At most MAX_FOCUS open focus items per list (person or "shared"); a fourth goes to "later".
2. A private item is visible and editable for its owner only, whatever their role.
3. Done items stay (status "done" with a time), so the evening review can show them;
   "drop" only sets the status "dropped": the row stays, nothing is ever deleted here. The person takes
   "done" and "dropped" back with "/wieder <n>" (a point: "/punkt wieder P<n>"); the assistant has no
   such operation. A focus item can carry
   "waiting for <who or what> [until <date>]": it stays on the list and still counts to the three.
   The evening carry-over moves open focus items that stand for today or earlier to the next day
   (field "day"); nothing is deleted or dropped by it.
4. The assistant changes lists only through the focus tool of the approval broker (add, move,
   done, drop, matrix, highlight, good day): on the person's own and the shared lists without a
   prompt (a turn with vault notes, a skill or helper output always asks), on any other list only after
   the person approved it. Every change lands in the audit log (approval.py, Tiefen-Audit T-15).
5. The person's own shortcuts (tier 1, no model) start with "/": "/fokus ...", "/erledigt 3".
   A message without the leading "/" is never taken for a shortcut and goes to the assistant.

Storage is one SQLite file (stdlib, state_dir/focus.db, 0600), schema versioned with
PRAGMA user_version and migrations that only go forward. Every call opens its own short
connection, so the chat, Telegram, ntfy and a later web view can use it at the same time.
Rights come from roles.py; the caller (router) passes a trusted Person, never text.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import sqlite3
import stat
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable

import logging

from . import agent_decisions, audit, availability, steward
from .roles import Role, allowed
from .textsafe import strip_invisible

log = logging.getLogger(__name__)

DB_FILE = "focus.db"
MAX_FOCUS = 3
MAX_TEXT = 300
SHARED = "shared"
OWNER_ID = "me"  # the single person of an installation until channels are paired per person (M4)
LISTS = ("focus", "inbox", "later", "shopping", "joy")
SHARED_LISTS = ("shopping", "joy")  # one list for everybody, no personal owner
SHOW_LIMIT = 30
LOCK_TIMEOUT_S = 15  # a busy writer elsewhere (chat, Telegram, ntfy) is waited for

MIGRATIONS = (
    """
    CREATE TABLE items (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        text TEXT NOT NULL,
        list TEXT NOT NULL CHECK (list IN ('focus', 'inbox', 'later', 'shopping', 'joy')),
        owner TEXT NOT NULL,
        visibility TEXT NOT NULL CHECK (visibility IN ('team', 'private')),
        status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'done', 'dropped')),
        horizon TEXT CHECK (horizon IN ('day', 'week', 'month')),
        day TEXT,
        goal_id INTEGER,
        urgent INTEGER,
        important INTEGER,
        source TEXT,
        created_by TEXT NOT NULL,
        created_at REAL NOT NULL,
        done_at REAL,
        suggestion TEXT
    );
    CREATE INDEX items_owner ON items (owner, list, status);
    """,
    # 2: the evening review per person (or "shared") and day: 1-2 highlights, "good day" points.
    """
    CREATE TABLE reviews (
        owner TEXT NOT NULL,
        day TEXT NOT NULL,
        highlights TEXT NOT NULL DEFAULT '[]',
        good_day TEXT NOT NULL DEFAULT '[]',
        updated_at REAL NOT NULL,
        PRIMARY KEY (owner, day)
    );
    """,
    # 3: "waiting for <who or what> [until <ISO date>]" on an item (J3, MB356 1b).
    """
    ALTER TABLE items ADD COLUMN waiting_for TEXT;
    ALTER TABLE items ADD COLUMN waiting_until TEXT;
    """,
    # 4: open points with a deadline or a condition (steward V0) and the decision log (filled from V4 on).
    """
    CREATE TABLE points (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        text TEXT NOT NULL,
        owner TEXT NOT NULL,
        visibility TEXT NOT NULL CHECK (visibility IN ('team', 'private')),
        status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'done', 'dropped', 'parked')),
        due_iso TEXT,
        condition TEXT,
        minutes INTEGER NOT NULL DEFAULT 5,
        created_at REAL NOT NULL,
        done_at REAL,
        source TEXT NOT NULL DEFAULT 'person' CHECK (source IN ('person', 'agent', 'mail', 'import')),
        created_by TEXT NOT NULL,
        CHECK (due_iso IS NULL OR condition IS NULL)
    );
    CREATE INDEX points_owner ON points (owner, status);
    CREATE TABLE decisions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        point_id INTEGER,
        topic TEXT NOT NULL,
        choice TEXT NOT NULL,
        decided_by TEXT NOT NULL CHECK (decided_by IN ('person', 'agent-proposal')),
        decided_at REAL NOT NULL,
        scope TEXT,
        forwarded_to TEXT,
        forwarded_at REAL
    );
    """,
    # 5: a decision belongs to a person and is private when it is about a private point (steward V4).
    """
    ALTER TABLE decisions ADD COLUMN owner TEXT NOT NULL DEFAULT 'me';
    ALTER TABLE decisions ADD COLUMN visibility TEXT NOT NULL DEFAULT 'team' CHECK (visibility IN ('team', 'private'));
    """,
    # 6: the assistant's own decision journal (agent_decisions.py).
    agent_decisions.SCHEMA,
)
MAX_WAITING = 100
DEFAULT_MINUTES = 5
MAX_MINUTES = 480
DECISION_LIMIT = 10  # "/entscheidungen" shows the newest ten
PERSON_SOURCES = (None, "person")  # the channels of the person; the assistant, mail and the like are never among them
POINT_SOURCES = ("person", "agent", "mail", "import")
FOREIGN_SOURCES = ("mail", "import")  # text from outside: it may only park a suggestion, never change a point
MAX_HIGHLIGHTS = 2
# What makes a good day (the agency's answer, 16.11.2026): basics, time as a couple, time alone,
# sport, balance, progress at work.
GOOD_DAY = ("basics", "couple", "alone", "sport", "balance", "work")

_SPACES = re.compile(r"\s+")


class FocusError(RuntimeError):
    """A rule or a right says no; the message is safe to show."""


@dataclass(frozen=True)
class Person:
    """Who is asking. Built by trusted code (channel pairing), never from message text."""
    id: str
    role: Role | str = Role.OWNER


@dataclass(frozen=True)
class Item:
    id: int
    text: str
    list: str
    owner: str
    visibility: str
    status: str
    day: str | None
    created_by: str
    created_at: float
    done_at: float | None
    waiting_for: str | None = None
    waiting_until: str | None = None  # ISO date or None


@dataclass(frozen=True)
class Point:
    """An open point of the steward: a deadline (ISO date) or a condition (text), at most one of them."""
    id: int
    text: str
    owner: str
    visibility: str
    status: str            # open, done, dropped, parked (a suggestion from outside, not yet accepted)
    due: str | None
    condition: str | None
    minutes: int
    created_at: float
    done_at: float | None
    source: str
    created_by: str


@dataclass(frozen=True)
class Decision:
    """A decision the person stated in their own words (the verbatim text, a time, optionally the point it is about)."""
    id: int
    point_id: int | None
    text: str
    owner: str
    visibility: str
    decided_at: float
    forwarded_to: str | None   # a place the person passed it on to (a note only: nothing is ever sent)
    forwarded_at: float | None


_UNTIL_ISO = re.compile(r"(\d{4})-(\d{2})-(\d{2})")
_UNTIL_DE = re.compile(r"(\d{1,2})\.(\d{1,2})\.(?:(\d{4}))?")
_PAST_WINDOW_DAYS = 60  # a yearless date this far back or less is meant as overdue, further back as a coming year
_LEAP_GAP_YEARS = 8     # "29.02." exists again after at most eight years


def parse_until(raw: str, today: date, *, last_year: bool = True) -> str:
    """A date as ISO "YYYY-MM-DD", "TT.MM." or "TT.MM.JJJJ"; returns the ISO form, anything else is refused.

    Without a year it is the first such date that lies at most 60 days in the past: typed on 28 December,
    "05.01." is the coming January; typed on 5 January, "28.12." is a week ago and shows as overdue;
    "29.02." is the next one that exists. last_year=False (a plan looks forward) starts at 1 January.
    """
    text = (raw or "").strip()
    try:
        match = _UNTIL_ISO.fullmatch(text)
        if match:
            return date(int(match.group(1)), int(match.group(2)), int(match.group(3))).isoformat()
        match = _UNTIL_DE.fullmatch(text)
        if match:
            day, month, year = int(match.group(1)), int(match.group(2)), match.group(3)
            if year:
                return date(int(year), month, day).isoformat()
            earliest = today - timedelta(days=_PAST_WINDOW_DAYS)
            if not last_year:
                earliest = max(earliest, date(today.year, 1, 1))
            for candidate in range(earliest.year, today.year + _LEAP_GAP_YEARS + 1):
                try:
                    found = date(candidate, month, day)
                except ValueError:  # 29 February outside a leap year (or no date at all)
                    continue
                if found >= earliest:
                    return found.isoformat()
    except ValueError:
        pass
    raise FocusError("date as YYYY-MM-DD or DD.MM.")


def clean(text: str) -> str:
    text = _SPACES.sub(" ", strip_invisible(text or "")).strip()
    if not text:
        raise FocusError("empty text")
    if len(text) > MAX_TEXT:
        raise FocusError(f"text longer than {MAX_TEXT} characters")
    return text


class FocusStore:
    def __init__(self, state_dir: Path, clock: Callable[[], float] = time.time) -> None:
        self.path = Path(state_dir) / DB_FILE
        self.clock = clock
        self.journal = agent_decisions.AgentDecisions(self._connect, clock)

    # --- connection and schema ---------------------------------------------------

    def _connect(self) -> sqlite3.Connection:
        parent = self.path.parent
        if not parent.is_dir():
            raise FocusError("the state directory does not exist")
        try:
            info = os.lstat(self.path)
        except FileNotFoundError:
            try:
                fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                os.close(fd)
            except FileExistsError:
                pass  # another connection created it a moment ago
            info = os.lstat(self.path)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink > 1:
            raise FocusError("unsafe focus database path")
        conn = sqlite3.connect(self.path, timeout=LOCK_TIMEOUT_S, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        self._migrate(conn)
        return conn

    @staticmethod
    def _migrate(conn: sqlite3.Connection) -> None:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version > len(MIGRATIONS):
            conn.close()
            raise FocusError("the focus database is newer than this program")
        if version == len(MIGRATIONS):
            return
        conn.execute("BEGIN IMMEDIATE")
        try:
            version = conn.execute("PRAGMA user_version").fetchone()[0]  # another process may have migrated
            for number in range(version, len(MIGRATIONS)):
                for statement in MIGRATIONS[number].split(";"):
                    if statement.strip():
                        conn.execute(statement)
                conn.execute(f"PRAGMA user_version = {number + 1}")
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise

    def schema_version(self) -> int:
        conn = self._connect()
        try:
            return conn.execute("PRAGMA user_version").fetchone()[0]
        finally:
            conn.close()

    # --- rights ---------------------------------------------------------------------

    @staticmethod
    def _may_see(person: Person, item: Item) -> bool:
        if item.visibility == "private":
            return item.owner == person.id
        return allowed(person.role, "dashboard.view")

    @staticmethod
    def _check_edit(person: Person, list_name: str, owner: str, visibility: str) -> None:
        if visibility == "private":
            if owner != person.id:
                raise FocusError("private items belong to their owner")
            action = "inbox.add" if list_name == "inbox" else "focus.edit_own"
        elif list_name == "inbox" and owner in (person.id, SHARED):
            action = "inbox.add"
        elif owner in (person.id, SHARED):
            action = "focus.edit_own"
        else:
            action = "focus.edit_others"
        if not allowed(person.role, action):
            raise FocusError("your role may not change this list")

    # --- writes -------------------------------------------------------------------

    def add(self, person: Person, text: str, list_name: str, *, owner: str | None = None,
            private: bool = False, source: str | None = None) -> tuple[Item, str]:
        """Add an item; returns (item, list it landed in). A full focus list sends it to "later"."""
        if list_name not in LISTS:
            raise FocusError("unknown list")
        text = clean(text)
        owner = SHARED if list_name in SHARED_LISTS else (owner or person.id)
        if private and owner == SHARED:
            if list_name in SHARED_LISTS:
                owner = person.id  # a private shopping item (a surprise) belongs to its author
            else:
                raise FocusError("a shared item cannot be private")
        visibility = "private" if private else "team"
        self._check_edit(person, list_name, owner, visibility)
        now = self.clock()
        day = datetime.fromtimestamp(now).strftime("%Y-%m-%d")
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")  # the count and the insert must not interleave
            landed = list_name
            if list_name == "focus" and self._open_focus(conn, owner) >= MAX_FOCUS:
                landed = "later"
            cur = conn.execute(
                "INSERT INTO items (text, list, owner, visibility, day, source, created_by, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (text, landed, owner, visibility, day, source, person.id, now))
            conn.execute("COMMIT")
            item = self._get(conn, cur.lastrowid)
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()
        return item, landed

    @staticmethod
    def _open_focus(conn: sqlite3.Connection, owner: str) -> int:
        return conn.execute(
            "SELECT COUNT(*) FROM items WHERE list = 'focus' AND owner = ? AND status = 'open'",
            (owner,)).fetchone()[0]

    @staticmethod
    def _get(conn: sqlite3.Connection, item_id: int) -> Item:
        row = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
        if row is None:
            raise FocusError(f"no item #{item_id}")
        return _item(row)

    def _change(self, person: Person, item_id: int, apply: Callable[[sqlite3.Connection, Item], None]) -> Item:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
            item = _item(row) if row is not None else None
            if item is None or not self._may_see(person, item):
                raise FocusError(f"no item #{item_id}")  # the same answer: private items stay invisible
            self._check_edit(person, item.list, item.owner, item.visibility)
            apply(conn, item)
            conn.execute("COMMIT")
            return self._get(conn, item_id)
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def complete(self, person: Person, item_id: int) -> Item:
        def apply(conn: sqlite3.Connection, item: Item) -> None:
            if item.status != "open":
                raise FocusError(f"#{item_id} is already {item.status}")
            conn.execute("UPDATE items SET status = 'done', done_at = ? WHERE id = ?", (self.clock(), item_id))
        return self._change(person, item_id, apply)

    def drop(self, person: Person, item_id: int) -> Item:
        def apply(conn: sqlite3.Connection, item: Item) -> None:
            if item.status != "open":
                raise FocusError(f"#{item_id} is already {item.status}")
            conn.execute("UPDATE items SET status = 'dropped', done_at = ? WHERE id = ?", (self.clock(), item_id))
        return self._change(person, item_id, apply)

    def reopen(self, person: Person, item_id: int) -> Item:
        """Take "done" or "dropped" back: the item is open again in its list, on the focus list only with room."""
        def apply(conn: sqlite3.Connection, item: Item) -> None:
            if item.status == "open":
                raise FocusError(f"#{item_id} is already open")
            if item.list == "focus" and self._open_focus(conn, item.owner) >= MAX_FOCUS:
                raise FocusError(f"focus list is full ({MAX_FOCUS}); finish or move one first")
            conn.execute("UPDATE items SET status = 'open', done_at = NULL WHERE id = ?", (item_id,))
        return self._change(person, item_id, apply)

    def move(self, person: Person, item_id: int, list_name: str, owner: str | None = None) -> Item:
        """Move an open item to another list (and owner). Into a full focus list: refused."""
        if list_name not in LISTS:
            raise FocusError("unknown list")

        def apply(conn: sqlite3.Connection, item: Item) -> None:
            if item.status != "open":
                raise FocusError(f"#{item_id} is already {item.status}")
            if owner is not None:
                new_owner = owner
            elif list_name in SHARED_LISTS and item.visibility == "team":
                new_owner = SHARED
            elif item.list in SHARED_LISTS and item.owner == SHARED:
                new_owner = person.id  # from the shopping list or joy island to a personal list
            else:
                new_owner = item.owner
            if item.visibility == "private" and new_owner != item.owner:
                raise FocusError("private items belong to their owner")
            self._check_edit(person, list_name, new_owner, item.visibility)
            if list_name == "focus" and (item.list != "focus" or new_owner != item.owner) \
                    and self._open_focus(conn, new_owner) >= MAX_FOCUS:
                raise FocusError(f"focus list is full ({MAX_FOCUS}); finish or move one first")
            conn.execute("UPDATE items SET list = ?, owner = ? WHERE id = ?", (list_name, new_owner, item_id))
        return self._change(person, item_id, apply)

    def set_waiting(self, person: Person, item_id: int, who: str | None, until: str | None) -> Item:
        """Mark an open focus item as waiting for someone or something (until an ISO date), or clear it (None).

        The item keeps its list, its place and its count towards the three open focus items.
        """
        if who is not None:
            who = clean(who)
            if len(who) > MAX_WAITING:
                raise FocusError(f"waiting-for longer than {MAX_WAITING} characters")
        else:
            until = None

        def apply(conn: sqlite3.Connection, item: Item) -> None:
            if item.status != "open":
                raise FocusError(f"#{item_id} is already {item.status}")
            if who is not None and item.list != "focus":
                raise FocusError("only focus items can wait")
            conn.execute("UPDATE items SET waiting_for = ?, waiting_until = ? WHERE id = ?", (who, until, item_id))
        return self._change(person, item_id, apply)

    def carry_over(self, person: Person) -> list[Item]:
        """Move the person's open focus items (own list and the shared one) that stand for today or earlier to
        tomorrow. Only the field "day" changes: nothing is deleted, dropped or moved to another list, done items
        stay. Running it twice on one day carries nothing the second time."""
        if not allowed(person.role, "focus.edit_own"):
            raise FocusError("your role may not change this list")
        today = self.day_of()
        tomorrow = (datetime.fromtimestamp(self.clock()).date() + timedelta(days=1)).isoformat()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            ids = [r[0] for r in conn.execute(
                "SELECT id FROM items WHERE list = 'focus' AND status = 'open' AND owner IN (?, ?)"
                " AND (day IS NULL OR day <= ?) AND (visibility = 'team' OR owner = ?) ORDER BY id",
                (person.id, SHARED, today, person.id))]
            for item_id in ids:
                conn.execute("UPDATE items SET day = ? WHERE id = ?", (tomorrow, item_id))
            conn.execute("COMMIT")
            return [self._get(conn, i) for i in ids]
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    # --- open points (steward V0) ---------------------------------------------------

    def add_point(self, person: Person, text: str, *, due: str | None = None, condition: str | None = None,
                  minutes: int = DEFAULT_MINUTES, private: bool = False, source: str = "person") -> Point:
        """Add an open point for the person. Text from outside (mail, import) lands "parked" only."""
        if source not in POINT_SOURCES:
            raise FocusError("unknown source")
        text = clean(text)
        if due and condition:
            raise FocusError("a point has a deadline or a condition, not both")
        if condition:
            condition = clean(condition)
            if len(condition) > MAX_WAITING:
                raise FocusError(f"condition longer than {MAX_WAITING} characters")
        if isinstance(minutes, bool) or not isinstance(minutes, int) or not 1 <= minutes <= MAX_MINUTES:
            raise FocusError(f"minutes between 1 and {MAX_MINUTES}")
        visibility = "private" if private else "team"
        self._check_edit(person, "later", person.id, visibility)
        status = "parked" if source in FOREIGN_SOURCES else "open"
        conn = self._connect()
        try:
            cur = conn.execute(
                "INSERT INTO points (text, owner, visibility, status, due_iso, condition, minutes, created_at,"
                " source, created_by) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (text, person.id, visibility, status, due or None, condition or None, minutes, self.clock(),
                 source, person.id))
            return self._get_point(conn, cur.lastrowid)
        finally:
            conn.close()

    @staticmethod
    def _get_point(conn: sqlite3.Connection, point_id: int) -> Point:
        row = conn.execute("SELECT * FROM points WHERE id = ?", (point_id,)).fetchone()
        if row is None:
            raise FocusError(f"no point P{point_id}")
        return _point(row)

    def _change_point(self, person: Person, point_id: int, source: str,
                      apply: Callable[[sqlite3.Connection, Point], None]) -> Point:
        if source not in ("person", "agent"):  # text from outside never changes a point (concept section 4)
            raise FocusError("only the person's own input changes points")
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM points WHERE id = ?", (point_id,)).fetchone()
            point = _point(row) if row is not None else None
            if point is None or (point.visibility == "private" and point.owner != person.id) \
                    or not allowed(person.role, "dashboard.view"):
                raise FocusError(f"no point P{point_id}")
            if point.owner != person.id:
                raise FocusError("points belong to their owner")
            self._check_edit(person, "later", person.id, point.visibility)
            apply(conn, point)
            conn.execute("COMMIT")
            return self._get_point(conn, point_id)
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def complete_point(self, person: Person, point_id: int, source: str = "person") -> Point:
        def apply(conn: sqlite3.Connection, point: Point) -> None:
            if point.status != "open":
                raise FocusError(f"P{point_id} is {point.status}")
            conn.execute("UPDATE points SET status = 'done', done_at = ? WHERE id = ?", (self.clock(), point_id))
        return self._change_point(person, point_id, source, apply)

    def drop_point(self, person: Person, point_id: int, source: str = "person") -> Point:
        def apply(conn: sqlite3.Connection, point: Point) -> None:
            if point.status not in ("open", "parked"):
                raise FocusError(f"P{point_id} is {point.status}")
            conn.execute("UPDATE points SET status = 'dropped', done_at = ? WHERE id = ?", (self.clock(), point_id))
        return self._change_point(person, point_id, source, apply)

    def reopen_point(self, person: Person, point_id: int, source: str = "person") -> Point:
        """Take "done" or "dropped" back. A dropped suggestion from outside is a suggestion again, not an open point."""
        if source != "person":
            raise FocusError("only the person reopens a point")

        def apply(conn: sqlite3.Connection, point: Point) -> None:
            if point.status not in ("done", "dropped"):
                raise FocusError(f"P{point_id} is {point.status}")
            # Only an open point can be done, so a done one was accepted before; a dropped one may never have been.
            parked = point.status == "dropped" and point.source in FOREIGN_SOURCES
            conn.execute("UPDATE points SET status = ?, done_at = NULL WHERE id = ?",
                         ("parked" if parked else "open", point_id))
        return self._change_point(person, point_id, source, apply)

    def accept_point(self, person: Person, point_id: int, source: str = "person") -> Point:
        """A parked suggestion becomes an open point. Only the person's own input may do that."""
        if source != "person":
            raise FocusError("only the person accepts a suggestion")

        def apply(conn: sqlite3.Connection, point: Point) -> None:
            if point.status != "parked":
                raise FocusError(f"P{point_id} is {point.status}")
            conn.execute("UPDATE points SET status = 'open' WHERE id = ?", (point_id,))
        return self._change_point(person, point_id, source, apply)

    def set_point_due(self, person: Person, point_id: int, due: str, source: str = "person") -> Point:
        """Set the deadline of an open point (an ISO date, today or later): the person's own act, never a suggestion's."""
        if source != "person":
            raise FocusError("only the person's own input sets a deadline")
        today = self.day_of()

        def apply(conn: sqlite3.Connection, point: Point) -> None:
            if point.status != "open":
                raise FocusError(f"P{point_id} is {point.status}")
            if point.condition:
                raise FocusError(f"P{point_id} has a condition, not a deadline")
            if due < today:
                raise FocusError("that date is in the past")
            conn.execute("UPDATE points SET due_iso = ? WHERE id = ?", (due, point_id))
        return self._change_point(person, point_id, source, apply)

    # --- decision log (steward V4) ---------------------------------------------------------

    def add_decision(self, person: Person, text: str, *, point_id: int | None = None, private: bool = False,
                     source: str = "person") -> Decision:
        """Log a decision. Only the person's own input does that; a decision about a private point is private."""
        if source != "person":
            raise FocusError("only the person's own input records a decision")
        text = clean(text)
        conn = self._connect()
        try:
            if point_id is not None:
                row = conn.execute("SELECT * FROM points WHERE id = ?", (point_id,)).fetchone()
                point = _point(row) if row is not None else None
                if point is None or (point.visibility == "private" and point.owner != person.id) \
                        or not allowed(person.role, "dashboard.view"):
                    raise FocusError(f"no point P{point_id}")
                private = private or point.visibility == "private"
            visibility = "private" if private else "team"
            self._check_edit(person, "later", person.id, visibility)
            cur = conn.execute(
                "INSERT INTO decisions (point_id, topic, choice, decided_by, decided_at, owner, visibility)"
                " VALUES (?, '', ?, 'person', ?, ?, ?)", (point_id, text, self.clock(), person.id, visibility))
            return self._get_decision(conn, cur.lastrowid)
        finally:
            conn.close()

    @staticmethod
    def _get_decision(conn: sqlite3.Connection, decision_id: int) -> Decision:
        row = conn.execute("SELECT * FROM decisions WHERE id = ?", (decision_id,)).fetchone()
        if row is None:
            raise FocusError(f"no decision E{decision_id}")
        return _decision(row)

    def decisions(self, person: Person, limit: int = DECISION_LIMIT) -> list[Decision]:
        """The newest visible decisions, newest first."""
        if not allowed(person.role, "dashboard.view"):
            return []
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM decisions WHERE visibility = 'team' OR owner = ? ORDER BY id DESC LIMIT ?",
                (person.id, max(1, limit))).fetchall()
        finally:
            conn.close()
        return [_decision(r) for r in rows]

    def forward_decision(self, person: Person, decision_id: int, to: str, source: str = "person") -> Decision:
        """Note that the person passed a decision on to a place. Nothing is sent; once only."""
        if source != "person":
            raise FocusError("only the person's own input marks a decision as passed on")
        to = clean(to)
        if len(to) > MAX_WAITING:
            raise FocusError(f"place longer than {MAX_WAITING} characters")
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM decisions WHERE id = ?", (decision_id,)).fetchone()
            decision = _decision(row) if row is not None else None
            if decision is None or (decision.visibility == "private" and decision.owner != person.id) \
                    or not allowed(person.role, "dashboard.view"):
                raise FocusError(f"no decision E{decision_id}")
            if decision.owner != person.id:
                raise FocusError("decisions belong to their owner")
            self._check_edit(person, "later", person.id, decision.visibility)
            if decision.forwarded_to is not None:
                raise FocusError(f"E{decision_id} is already marked as passed on")
            conn.execute("UPDATE decisions SET forwarded_to = ?, forwarded_at = ? WHERE id = ?",
                         (to, self.clock(), decision_id))
            conn.execute("COMMIT")
            return self._get_decision(conn, decision_id)
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def _count(self, person: Person, table: str, where: str, args: list[object]) -> int:
        """Visible rows of a table (fixed names from this module only), without the limit of the lists."""
        if not allowed(person.role, "dashboard.view"):
            return 0
        conn = self._connect()
        try:
            return conn.execute("SELECT COUNT(*) FROM " + table + " WHERE " + where
                                + " AND (visibility = 'team' OR owner = ?)", [*args, person.id]).fetchone()[0]
        finally:
            conn.close()

    def count_points(self, person: Person, *, status: str = "open", due_before: str | None = None) -> int:
        """How many points of one status the person sees, optionally only those with a deadline before an ISO day."""
        if due_before is None:
            return self._count(person, "points", "status = ?", [status])
        return self._count(person, "points", "status = ? AND due_iso < ?", [status, due_before])

    def count_items(self, person: Person, list_name: str) -> int:
        """How many open items of one list the person sees."""
        return self._count(person, "items", "list = ? AND status = 'open'", [list_name])

    def count_done_since(self, person: Person, since: float) -> int:
        return self._count(person, "items", "status = 'done' AND done_at >= ?", [since])

    def points(self, person: Person, *, status: str = "open", limit: int = SHOW_LIMIT) -> list[Point]:
        """Visible points of one status in the order to look at them: overdue first, then by deadline, then by age."""
        if not allowed(person.role, "dashboard.view"):
            return []
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM points WHERE status = ? AND (visibility = 'team' OR owner = ?) ORDER BY id",
                (status, person.id)).fetchall()
        finally:
            conn.close()
        return order_points([_point(r) for r in rows])[:max(1, limit)]

    # --- reads --------------------------------------------------------------------

    def items(self, person: Person, list_name: str, *, owner: str | None = None,
              include_done_since: float | None = None, limit: int = SHOW_LIMIT) -> list[Item]:
        """Visible items of one list, open first (oldest first), then done since a time."""
        if list_name not in LISTS:
            raise FocusError("unknown list")
        if not allowed(person.role, "dashboard.view"):
            return []
        sql = "SELECT * FROM items WHERE list = ? AND (status = 'open'"
        args: list[object] = [list_name]
        if include_done_since is not None:
            sql += " OR (status = 'done' AND done_at >= ?)"
            args.append(include_done_since)
        sql += ") AND (visibility = 'team' OR owner = ?)"
        args.append(person.id)
        if owner is not None:
            sql += " AND owner = ?"
            args.append(owner)
        sql += " ORDER BY status = 'done', id LIMIT ?"
        args.append(max(1, limit))
        conn = self._connect()
        try:
            return [_item(row) for row in conn.execute(sql, args)]
        finally:
            conn.close()

    # --- evening review -------------------------------------------------------------

    def day_of(self, ts: float | None = None) -> str:
        return datetime.fromtimestamp(self.clock() if ts is None else ts).strftime("%Y-%m-%d")

    def review(self, person: Person, day: str | None = None) -> tuple[list[str], list[str]]:
        """(highlights, good-day points) of the person's review for a day (default today)."""
        conn = self._connect()
        try:
            row = conn.execute("SELECT highlights, good_day FROM reviews WHERE owner = ? AND day = ?",
                               (person.id, day or self.day_of())).fetchone()
        finally:
            conn.close()
        if row is None:
            return [], []
        return _json_list(row[0]), [k for k in _json_list(row[1]) if k in GOOD_DAY]

    def _save_review(self, person: Person, change: Callable[[list[str], list[str]], tuple[list[str], list[str]]]
                     ) -> tuple[list[str], list[str]]:
        if not allowed(person.role, "focus.edit_own"):
            raise FocusError("your role may not change this list")
        day = self.day_of()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT highlights, good_day FROM reviews WHERE owner = ? AND day = ?",
                               (person.id, day)).fetchone()
            current = (_json_list(row[0]), _json_list(row[1])) if row else ([], [])
            highlights, good = change(*current)
            conn.execute(
                "INSERT INTO reviews (owner, day, highlights, good_day, updated_at) VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT (owner, day) DO UPDATE SET highlights = excluded.highlights,"
                " good_day = excluded.good_day, updated_at = excluded.updated_at",
                (person.id, day, json.dumps(highlights, ensure_ascii=False), json.dumps(good), self.clock()))
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()
        return highlights, good

    def add_highlight(self, person: Person, text: str) -> tuple[list[str], list[str]]:
        text = clean(text)

        def change(highlights: list[str], good: list[str]) -> tuple[list[str], list[str]]:
            if len(highlights) >= MAX_HIGHLIGHTS:
                raise FocusError(f"already {MAX_HIGHLIGHTS} highlights today")
            return highlights + [text], good
        return self._save_review(person, change)

    def set_good_day(self, person: Person, points: list[str]) -> tuple[list[str], list[str]]:
        unknown = [p for p in points if p not in GOOD_DAY]
        if unknown or not points:
            raise FocusError("good-day points: " + ", ".join(GOOD_DAY))
        return self._save_review(person, lambda h, _g: (h, [k for k in GOOD_DAY if k in points]))

    def done_since(self, person: Person, since: float) -> list[Item]:
        """Visible items finished since a time, all lists, oldest first."""
        if not allowed(person.role, "dashboard.view"):
            return []
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM items WHERE status = 'done' AND done_at >= ? AND (visibility = 'team' OR owner = ?)"
                " ORDER BY done_at, id LIMIT ?", (since, person.id, SHOW_LIMIT)).fetchall()
        finally:
            conn.close()
        return [_item(row) for row in rows]

    def set_matrix(self, person: Person, item_id: int, urgent: bool, important: bool) -> Item:
        """Place an open item in the Eisenhower matrix (urgent/important), with the edit rights."""
        def apply(conn: sqlite3.Connection, item: Item) -> None:
            if item.status != "open":
                raise FocusError(f"#{item_id} is already {item.status}")
            conn.execute("UPDATE items SET urgent = ?, important = ? WHERE id = ?",
                         (int(urgent), int(important), item_id))
        return self._change(person, item_id, apply)

    def matrix_of(self, item_id: int) -> tuple[bool, bool] | None:
        """(urgent, important) of an item, None when it was never placed."""
        conn = self._connect()
        try:
            row = conn.execute("SELECT urgent, important FROM items WHERE id = ?", (item_id,)).fetchone()
        finally:
            conn.close()
        if row is None or row[0] is None or row[1] is None:
            return None
        return bool(row[0]), bool(row[1])

    def owner_of(self, person: Person, item_id: int) -> str | None:
        """The owner of an item the person may see, or None (missing or private to someone else)."""
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
        finally:
            conn.close()
        if row is None:
            return None
        item = _item(row)
        return item.owner if self._may_see(person, item) else None

    def focus_owners(self, person: Person) -> list[str]:
        """Owners with visible open or recent focus items: the person first, then shared, then others."""
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT DISTINCT owner FROM items WHERE list = 'focus' AND (visibility = 'team' OR owner = ?)",
                (person.id,)).fetchall()
        finally:
            conn.close()
        others = sorted(r[0] for r in rows if r[0] not in (person.id, SHARED))
        return [person.id, SHARED] + others


def order_points(points: list[Point]) -> list[Point]:
    """Dated points by deadline (earliest, so overdue ones, first), then points without a date, oldest first."""
    return sorted(points, key=lambda p: (p.due is None, p.due or "", p.created_at, p.id))


def _point(row: sqlite3.Row) -> Point:
    return Point(row["id"], row["text"], row["owner"], row["visibility"], row["status"], row["due_iso"],
                 row["condition"], row["minutes"], row["created_at"], row["done_at"], row["source"],
                 row["created_by"])


def _decision(row: sqlite3.Row) -> Decision:
    return Decision(row["id"], row["point_id"], row["choice"], row["owner"], row["visibility"], row["decided_at"],
                    row["forwarded_to"], row["forwarded_at"])


def _json_list(raw: object) -> list[str]:
    try:
        value = json.loads(raw) if isinstance(raw, str) else []
    except ValueError:
        return []
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


def _item(row: sqlite3.Row) -> Item:
    return Item(row["id"], row["text"], row["list"], row["owner"], row["visibility"], row["status"],
                row["day"], row["created_by"], row["created_at"], row["done_at"],
                row["waiting_for"], row["waiting_until"])


# --- tier-1 commands ---------------------------------------------------------------

@dataclass(frozen=True)
class FocusCommand:
    kind: str           # show, add, done, drop, move, wait, wait_clear, carry, usage, point_add/show/done/drop/due/usage,
                        # decision_add/show/forward/usage
    list: str = ""
    arg: str = ""
    shared: bool = False
    private: bool = False
    item_id: int = 0    # an item, a point (P<n>) or a decision (E<n>); "decision_add": the point it is about, 0 = none
    until: str = ""     # "wait", "point_add", "point_due": the raw date text, checked by the service (it knows today)
    condition: str = ""  # "point_add": the condition text ("wenn ...")
    minutes: int = 0     # "point_add": 0 = the default
    end: str = ""       # "zeit_set"/"zeit_clear": the raw end date of a range ("until" holds the start)
    confirm: bool = False  # "decision_forward": the person said "ja"


LIST_WORDS = {
    "focus": ("fokus", "focus"),
    "inbox": ("inbox", "eingang"),
    "later": ("später", "spaeter", "later"),
    "shopping": ("einkauf", "einkaufsliste", "shopping"),
    "joy": ("freude", "freudeinsel", "joy"),
}
REVIEW_WORDS = ("rückblick", "rueckblick", "review")
GOOD_DAY_WORDS = {  # German and English words for the good-day points
    "basics": "basics", "paar": "couple", "couple": "couple", "allein": "alone", "alone": "alone",
    "sport": "sport", "balance": "balance", "beruf": "work", "arbeit": "work", "work": "work",
}
# Eisenhower: do (urgent+important), plan (important), hand over (urgent), drop (neither)
MATRIX_WORDS = ("matrix", "eisenhower")
QUADRANTS = {
    "sofort": (True, True), "do": (True, True),
    "planen": (False, True), "plan": (False, True),
    "abgeben": (True, False), "delegate": (True, False),
    "streichen": (False, False), "delete": (False, False),
}
QUADRANT_KEYS = {(True, True): "q_do", (False, True): "q_plan", (True, False): "q_delegate", (False, False): "q_drop"}
WAIT_WORDS = ("wartet", "waiting")
CARRY_WORDS = ("übertrag", "uebertrag", "carry")
_WAIT_ON = re.compile(r"#?(\d{1,9})\s+(.+)", re.S)
_WAIT_UNTIL = re.compile(r"(?:^|\s+)(?:bis|until)(?:\s+|$)", re.I)
ZEIT_WORDS = ("zeit", "availability")
ZEIT_CLEAR_WORDS = ("löschen", "loeschen", "clear", "delete")
_ZEIT_RANGE = re.compile(r"(\S+)\s+(?:bis|until|-|–)\s+(\S+)", re.I)
_ZEIT_DOT_RANGE = re.compile(r"(\d{1,2}\.\d{1,2}\.(?:\d{4})?)\s*[-–]\s*(\d{1,2}\.\d{1,2}\.(?:\d{4})?)")
POINTS_WORDS = ("punkte", "points")
POINT_WORDS = ("punkt", "point")
_POINT_MINUTES = re.compile(r"\s+(\d{1,3})\s*min$", re.I)
_POINT_WHEN = re.compile(r"(.+?)\s+(bis|until|wenn|when|if)\s+(.+)", re.I | re.S)
_POINT_BY = re.compile(r"(.+)\s+(?:bis|until)\s+(\d{4}-\d{2}-\d{2}|\d{1,2}\.\d{1,2}\.(?:\d{4})?)", re.I | re.S)
_POINT_ID = re.compile(r"[pP]?#?(\d{1,9})")
DUE_WORDS = ("frist", "due", "deadline")
ACCEPT_WORDS = ("annehmen", "accept")
_POINT_DUE = re.compile(r"[pP]?#?(\d{1,9})(?:\s+(\S.*))?", re.S)
DECIDE_WORDS = ("entscheiden", "decide")
DECISIONS_WORDS = ("entscheidungen", "decisions")
FORWARD_WORDS = ("weitergeben", "forward")
_DECIDE_POINT = re.compile(r"[pP]#?(\d{1,9})(?:\s+(\S.*))?", re.S)
_DECISION_FORWARD = re.compile(r"[eE]#?(\d{1,9})\s+(?:an|to)\s+(\S.*)", re.S)
YES_WORDS = ("ja", "yes")
DONE_WORDS = ("erledigt", "done")
DROP_WORDS = ("verwerfen", "drop")
REOPEN_WORDS = ("wieder", "reopen")
SHARED_WORDS = ("gemeinsam", "shared")
PRIVATE_WORDS = ("privat", "private")
_ID = re.compile(r"#?(\d{1,9})")
_WORD_TO_LIST = {word: name for name, words in LIST_WORDS.items() for word in words}


def _parse_point(rest: str) -> FocusCommand:
    """"/punkt [privat] <text> [bis <date>|wenn <condition>] [<n> min]", "/punkt erledigt|verwerfen|annehmen <n>",
    "/punkt wieder P<n>".

    The deadline is the last "bis <date>" at the end, so "bis" and "wenn" may also occur in the text; the
    minutes may stand before or after it.
    """
    head, _, tail = rest.partition(" ")
    for words, kind in ((DONE_WORDS, "point_done"), (DROP_WORDS, "point_drop"), (ACCEPT_WORDS, "point_accept")):
        if head.lower() in words:
            match = _POINT_ID.fullmatch(tail.strip())
            return FocusCommand(kind, item_id=int(match.group(1))) if match else FocusCommand("point_usage")
    if head.lower() in REOPEN_WORDS:  # "/punkt wieder P<n>"; "/punkt wieder anrufen" is a point text
        found = _POINT_ID.fullmatch(tail.strip())
        if not tail.strip():
            return FocusCommand("point_usage")
        if found:
            return FocusCommand("point_reopen", item_id=int(found.group(1)))
    if head.lower() in DUE_WORDS:  # "/punkt frist P<n> <date>"; other text starting with the word is a point text
        found = _POINT_DUE.fullmatch(tail.strip())
        if not tail.strip():
            return FocusCommand("point_usage")
        if found:
            if not found.group(2):
                return FocusCommand("point_usage")
            return FocusCommand("point_due", item_id=int(found.group(1)), until=found.group(2).strip())
    private = head.lower() in PRIVATE_WORDS and bool(tail.strip())
    if private:
        rest = tail.strip()
    minutes = 0
    found = _POINT_MINUTES.search(rest)
    if found:
        minutes, rest = int(found.group(1)), rest[:found.start()].strip()
    until = condition = ""
    dated = _POINT_BY.fullmatch(rest)
    if dated:
        rest, until = dated.group(1).strip(), dated.group(2)
        found = None if minutes else _POINT_MINUTES.search(rest)
        if found:
            minutes, rest = int(found.group(1)), rest[:found.start()].strip()
    found = None if dated else _POINT_WHEN.fullmatch(rest)
    if found:
        rest = found.group(1).strip()
        if found.group(2).lower() in ("bis", "until"):
            until = found.group(3).strip()
        else:
            condition = found.group(3).strip()
    if not rest:
        return FocusCommand("point_usage")
    return FocusCommand("point_add", arg=rest, private=private, until=until, condition=condition, minutes=minutes)


def _parse_decide(rest: str) -> FocusCommand:
    """"/entscheiden [privat] [P<n>] <text>"."""
    head, _, tail = rest.partition(" ")
    private = head.lower() in PRIVATE_WORDS and bool(tail.strip())
    if private:
        rest = tail.strip()
    point_id = 0
    found = _DECIDE_POINT.fullmatch(rest)
    if found:
        if not found.group(2):
            return FocusCommand("decision_usage")
        point_id, rest = int(found.group(1)), found.group(2).strip()
    return FocusCommand("decision_add", arg=rest, private=private, item_id=point_id)


def _parse_decisions(rest: str) -> FocusCommand:
    """"/entscheidungen" or "/entscheidungen weitergeben E<n> an <place> [ja]"."""
    if not rest:
        return FocusCommand("decision_show")
    head, _, tail = rest.partition(" ")
    found = _DECISION_FORWARD.fullmatch(tail.strip()) if head.lower() in FORWARD_WORDS else None
    if not found:
        return FocusCommand("decision_usage")
    place, confirm = found.group(2).strip(), False
    words = place.rsplit(None, 1)
    if len(words) == 2 and words[1].lower() in YES_WORDS:
        place, confirm = words[0].strip(), True
    return FocusCommand("decision_forward", arg=place, item_id=int(found.group(1)), confirm=confirm)


def _zeit_span(text: str) -> tuple[str, str] | None:
    """(start, end) raw date texts of "<date>", "<date> bis <date>" or "TT.MM.-TT.MM."; end "" for a single date."""
    text = text.strip()
    found = _ZEIT_RANGE.fullmatch(text) or _ZEIT_DOT_RANGE.fullmatch(text)
    if found:
        return found.group(1), found.group(2)
    return (text, "") if text and " " not in text else None


def _parse_zeit(rest: str) -> FocusCommand:
    """"/zeit", "/zeit <date|range> frei|arbeit|wenig", "/zeit löschen <date|range>"."""
    if not rest:
        return FocusCommand("zeit_show")
    head, _, tail = rest.partition(" ")
    if head.lower() in ZEIT_CLEAR_WORDS:
        span = _zeit_span(tail)
        return FocusCommand("zeit_clear", until=span[0], end=span[1]) if span else FocusCommand("zeit_usage")
    dates, _, kind = rest.rpartition(" ")
    span = _zeit_span(dates)
    if not span or kind.lower() not in steward.KINDS:
        return FocusCommand("zeit_usage")
    return FocusCommand("zeit_set", arg=kind.lower(), until=span[0], end=span[1])


def parse_focus_command(text: str) -> FocusCommand | None:
    """The tier-1 focus command in text, or None.

    A command starts with "/" directly followed by its word: "/fokus Angebot schreiben",
    "/erledigt 7", "/rückblick ...". Everything else goes on to the assistant, so a sentence
    like "review the draft" or "done with the call" is never taken for a shortcut (Tiefen-Audit
    T-14, Marco 15.12.2026). "!/fokus ..." and "!fokus ..." always go to the assistant.
    """
    s = (text or "").strip()
    if not s.startswith("/"):
        return None
    s = s[1:]
    if not s or s[0].isspace():
        return None
    first, _, rest = s.partition(" ")
    word = first.lower()
    rest = rest.strip()
    if word in REVIEW_WORDS:
        return FocusCommand("review", arg=rest) if rest else FocusCommand("review_show")
    second, _, tail = rest.partition(" ")
    if (word, second.lower()) in (("guter", "tag"), ("good", "day")):
        words = [w.lower().strip(",") for w in tail.split()]
        points = [GOOD_DAY_WORDS.get(w, "?") for w in words if w]
        if not points or "?" in points:
            return FocusCommand("good_usage")
        return FocusCommand("good_day", arg=" ".join(points))
    if word in MATRIX_WORDS:
        match = re.fullmatch(r"#?(\d{1,9})\s+(\w+)", rest)
        if not match or match.group(2).lower() not in QUADRANTS:
            return FocusCommand("matrix_usage")
        return FocusCommand("matrix", arg=match.group(2).lower(), item_id=int(match.group(1)))
    if word in ZEIT_WORDS:
        return _parse_zeit(rest)
    if word in POINTS_WORDS:
        return FocusCommand("point_show") if not rest else FocusCommand("point_usage")
    if word in POINT_WORDS:
        return _parse_point(rest) if rest else FocusCommand("point_usage")
    if word in DECIDE_WORDS:
        return _parse_decide(rest) if rest else FocusCommand("decision_usage")
    if word in DECISIONS_WORDS:
        return _parse_decisions(rest)
    if word in CARRY_WORDS:
        return FocusCommand("carry") if not rest else FocusCommand("carry_usage")
    if word in WAIT_WORDS:
        match = _WAIT_ON.fullmatch(rest)
        if not match:
            return FocusCommand("wait_usage")
        item_id, tail = int(match.group(1)), match.group(2).strip()
        if tail.lower() in ("aus", "off", "clear"):
            return FocusCommand("wait_clear", item_id=item_id)
        on = re.fullmatch(r"(?:auf|for)\s+(.+)", tail, re.I | re.S)
        if not on:
            return FocusCommand("wait_usage")
        parts = _WAIT_UNTIL.split(on.group(1).strip())
        if len(parts) > 2 or not parts[0].strip() or (len(parts) == 2 and not parts[1].strip()):
            return FocusCommand("wait_usage")
        return FocusCommand("wait", arg=parts[0].strip(), item_id=item_id,
                            until=parts[1].strip() if len(parts) == 2 else "")
    if word in DONE_WORDS or word in DROP_WORDS or word in REOPEN_WORDS:
        match = _ID.fullmatch(rest)
        if not match:
            return FocusCommand("usage")
        kind = "done" if word in DONE_WORDS else "drop" if word in DROP_WORDS else "reopen"
        return FocusCommand(kind, item_id=int(match.group(1)))
    list_name = _WORD_TO_LIST.get(word)
    if list_name is None:
        return None
    if not rest:
        return FocusCommand("show", list_name)
    move = re.fullmatch(r"#(\d{1,9})(?:\s+(gemeinsam|shared))?", rest, re.I)
    if move:
        return FocusCommand("move", list_name, shared=bool(move.group(2)), item_id=int(move.group(1)))
    shared = private = False
    while True:
        head, _, tail = rest.partition(" ")
        if head.lower() in SHARED_WORDS and tail.strip():
            shared, rest = True, tail.strip()
        elif head.lower() in PRIVATE_WORDS and tail.strip():
            private, rest = True, tail.strip()
        else:
            break
    if shared and private:
        return FocusCommand("usage")
    return FocusCommand("add", list_name, rest, shared=shared, private=private)


TOOL_KEYS = frozenset({"op", "list", "text", "item_id", "shared", "private", "quadrant", "points", "who", "until"})
AGENT_SOURCE = "agent"


def clean_who(who: str) -> str:
    """The "who" of a wait, whitespace-normalized; "" when empty or longer than MAX_WAITING."""
    who = _SPACES.sub(" ", strip_invisible(who)).strip()
    return who if len(who) <= MAX_WAITING else ""


def tool_command(tool_input: object) -> tuple[FocusCommand | None, str | None]:
    """(command, problem) for an input of the assistant's focus tool. Checked again on every call."""
    if not isinstance(tool_input, dict) or not set(tool_input) <= TOOL_KEYS:
        return None, "invalid focus request"
    op = tool_input.get("op")
    list_name = tool_input.get("list", "")
    text = tool_input.get("text", "")
    item_id = tool_input.get("item_id", 0)
    shared = tool_input.get("shared", False)
    private = tool_input.get("private", False)
    who = tool_input.get("who", "")
    until = tool_input.get("until", "")
    if not isinstance(shared, bool) or not isinstance(private, bool) or not isinstance(text, str) \
            or not isinstance(list_name, str) or isinstance(item_id, bool) or not isinstance(item_id, int) \
            or not isinstance(who, str) or not isinstance(until, str):
        return None, "invalid focus request"
    if list_name and list_name not in LISTS:
        return None, "unknown list"
    if op == "show":
        return FocusCommand("show", list_name or "focus"), None
    if op == "add":
        if not list_name or not text.strip() or len(text) > MAX_TEXT or (shared and private):
            return None, f"add needs list and 1 to {MAX_TEXT} characters of text, not shared and private at once"
        return FocusCommand("add", list_name, text, shared=shared, private=private), None
    if op == "matrix":
        quadrant = tool_input.get("quadrant")
        if item_id < 1 or quadrant not in ("do", "plan", "delegate", "drop"):
            return None, "matrix needs item_id and quadrant (do, plan, delegate, drop)"
        return FocusCommand("matrix", arg={"drop": "delete"}.get(quadrant, quadrant), item_id=item_id), None
    if op == "highlight":
        if not text.strip() or len(text) > MAX_TEXT:
            return None, f"highlight needs 1 to {MAX_TEXT} characters of text"
        return FocusCommand("review", arg=text), None
    if op == "good_day":
        points = tool_input.get("points")
        if not isinstance(points, list) or not points or not all(p in GOOD_DAY for p in points):
            return None, "good_day needs points: " + ", ".join(GOOD_DAY)
        return FocusCommand("good_day", arg=" ".join(points)), None
    if op in ("move", "done", "drop"):
        if item_id < 1:
            return None, f"{op} needs item_id"
        if op == "move" and not list_name:
            return None, "move needs list"
        return FocusCommand(op, list_name if op == "move" else "", shared=shared, item_id=item_id), None
    if op == "wait":
        who = clean_who(who)
        if item_id < 1 or not who or len(until) > 20:
            return None, f"wait needs item_id and who (1 to {MAX_WAITING} characters), until optional (date)"
        return FocusCommand("wait", arg=who, item_id=item_id, until=until.strip()), None
    if op == "wait_clear":
        if item_id < 1:
            return None, "wait_clear needs item_id"
        return FocusCommand("wait_clear", item_id=item_id), None
    if op == "carry":
        return FocusCommand("carry"), None
    return None, "unknown op"


TEXTS = {
    "en": {
        "focus": "Focus", "inbox": "Inbox", "later": "Later", "shopping": "Shopping list", "joy": "Joy island",
        "you": "you", "shared": "shared", "empty": "(empty)", "added": "added #{id} to {list}",
        "full": "focus list full ({max}): #{id} went to Later",
        "done": "#{id} done: {text}", "dropped": "#{id} dropped: {text}", "moved": "#{id} moved to {list}",
        "reopened": "#{id} open again: {text}",
        "usage": "usage: /fokus [gemeinsam|privat] <text> · /fokus #<n> [gemeinsam] · /erledigt <n> · "
                 "/verwerfen <n> · /wieder <n> · /inbox|/später|/einkauf|/freude [privat] [<text>] · /rückblick [<highlight>] · "
                 "/guter tag basics|paar|allein|sport|balance|beruf",
        "good_usage": "usage: /guter tag <points> (basics, paar, allein, sport, balance, beruf)",
        "review": "Review {day}", "highlights": "Highlights", "good_day": "Good day",
        "finished": "Done today", "highlight_added": "highlight saved ({n}/{max})",
        "good_saved": "good day: {points}",
        "points": {"basics": "basics", "couple": "time as a couple", "alone": "time alone", "sport": "sport",
                   "balance": "balance", "work": "progress at work"},
        "brief_counts": "your focus {own}/{max} open · shared {shared} · inbox {inbox} · shopping {shopping}",
        "evening_done": "Done today: {n}", "evening_open": "Still open in your focus: {items}",
        "evening_hint": "Review: /rückblick <highlight> (1-2) · /guter tag sport paar … · "
                        "open items: /matrix <n> sofort|planen|abgeben|streichen, /später #<n>",
        "joy_today": "Joy island: {text}",
        "matrix_usage": "usage: /matrix <n> sofort|planen|abgeben|streichen (Eisenhower)",
        "matrix_set": "#{id}: {quadrant}",
        "q_do": "do now", "q_plan": "plan", "q_delegate": "hand over", "q_drop": "drop",
        "wait_usage": "usage: /wartet <n> auf <who or what> [bis <date>] · /wartet <n> aus (date: YYYY-MM-DD or DD.MM.)",
        "carry_usage": "usage: /übertrag (no further words)",
        "waiting": "waiting for {who}", "waiting_until": "waiting for {who} until {date}",
        "overdue": "overdue", "wait_set": "#{id}: {waiting}", "wait_cleared": "#{id}: no longer waiting",
        "carried": "Carried to tomorrow: {items}", "carried_none": "Nothing to carry over",
        "note_title": "Day note {day}", "note_done": "Done", "note_highlights": "Highlights",
        "note_carried": "Carried to tomorrow", "note_private": "(+{n} private, not listed)",
        "point_usage": "usage: /punkt [privat] <text> [bis <date>|wenn <condition>] [<n> min] · "
                       "/punkt erledigt|verwerfen|annehmen|wieder P<n> · /punkt frist P<n> <date> · /punkte · /zeit · "
                       "/entscheiden · /entscheidungen",
        "points_title": "Open points", "points_empty": "(no open points)",
        "points_parked": "Suggestions from outside, not accepted yet ({n}) · /punkt annehmen P<n> or /punkt verwerfen P<n>",
        "point_accepted": "P{id} accepted",
        "point_reopened": "P{id} open again",
        "point_reparked": "P{id} is a suggestion again; it counts after /punkt annehmen P{id}",
        "point_added": "P{id} added", "point_done": "P{id} done: {text}", "point_dropped": "P{id} dropped: {text}",
        "point_until": "until {date}", "point_when": "when {condition}", "point_min": "{n} min",
        "brief_points": "Open points ({n}): {items}", "brief_points_more": "+{n} more",
        "evening_points": "Open points: {n}, overdue: {late}",
        "zeit_usage": "usage: /zeit · /zeit <date>|<date> bis <date> frei|arbeit|wenig · /zeit löschen <date>",
        "zeit_title": "Plan for the next 7 days", "zeit_block": "block {n}",
        "zeit_invalid": "availability.json is not valid, the default plan applies (set exceptions again with /zeit)",
        "zeit_nothing_new": "nothing new", "zeit_not_saved": "availability not saved",
        "zeit_set": "{span}: {kind} ({minutes} min)", "zeit_cleared": "{span}: {n} exception(s) removed",
        "zeit_clear_none": "{span}: no exception to remove",
        "kind_frei": "free", "kind_arbeit": "work", "kind_wenig": "little time", "kind_default": "standard",
        "weekdays": ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"),
        "proposal_title": "Proposal (you decide)",
        "proposal_capacity": "P{id}: deadline {due} is not enough, suggested: {day}",
        "proposal_overdue": "P{id}: overdue (deadline {due}), earliest free day: {day}",
        "proposal_none": "P{id}: deadline {due}, no free day in {days} days",
        "proposal_full": "P{id}: no free day in {days} days",
        "proposal_too_big": "P{id}: {n} min fit into no day, please split it",
        "proposal_no_time": "P{id}: the working plan has no free minutes in the next {days} days, so no day is suggested",
        "question": "P{id}: has this happened - {condition}? ({text})",
        "plan_today": "Today ({min} min): {items}", "plan_blocks_more": "more blocks: {n}",
        "plan_little": "Little time today, {n} overdue point(s)",
        "plan_proposals": "Proposals ({n}): {items}", "plan_questions": "Questions ({n}): {items}",
        "plan_question": "P{id}: {condition}?", "plan_more": "+{n} more",
        "plan_tomorrow": "Tomorrow ({min} min): {items}", "plan_tomorrow_little": "Tomorrow little time, nothing new planned",
        "plan_overdue": "overdue: {n}",
        "plan_evening_off": "The evening summary is off (PA_RHYTHM_EVENING)",
        "point_due_set": "P{id}: deadline {date}", "proposal_apply": "take it: /punkt frist P{id} {day}",
        "person_only": "only your own input does this",
        "decision_usage": "usage: /entscheiden [privat] [P<n>] <text> · /entscheidungen · "
                          "/entscheidungen weitergeben E<n> an <place> [ja]",
        "decision_recorded": "E{id} recorded", "decision_recorded_point": "E{id} recorded (about P{point})",
        "decisions_title": "Decisions (newest first)", "decisions_empty": "(no decisions yet)",
        "decisions_more": "older ones exist (the newest {n} are shown)", "decision_passed": "passed on to {to} on {when}",
        "decision_forward_ask": "Note E{id} as passed on to {to}? Nothing is sent. Confirm with: "
                                "/entscheidungen weitergeben E{id} an {to} ja",
        "decision_forwarded": "E{id}: noted as passed on to {to} (nothing was sent)",
    },
    "de": {
        "focus": "Fokus", "inbox": "Inbox", "later": "Später", "shopping": "Einkaufsliste", "joy": "Freudeinsel",
        "you": "du", "shared": "gemeinsam", "empty": "(leer)", "added": "#{id} in {list} eingetragen",
        "full": "Fokusliste voll ({max}): #{id} liegt unter Später",
        "done": "#{id} erledigt: {text}", "dropped": "#{id} verworfen: {text}", "moved": "#{id} nach {list} verschoben",
        "reopened": "#{id} wieder offen: {text}",
        "usage": "So geht es: /fokus [gemeinsam|privat] <Text> · /fokus #<n> [gemeinsam] · /erledigt <n> · "
                 "/verwerfen <n> · /wieder <n> · /inbox|/später|/einkauf|/freude [privat] [<Text>] · /rückblick [<Highlight>] · "
                 "/guter tag basics|paar|allein|sport|balance|beruf",
        "good_usage": "So geht es: /guter tag <Punkte> (basics, paar, allein, sport, balance, beruf)",
        "review": "Rückblick {day}", "highlights": "Highlights", "good_day": "Guter Tag",
        "finished": "Heute erledigt", "highlight_added": "Highlight gespeichert ({n}/{max})",
        "good_saved": "Guter Tag: {points}",
        "points": {"basics": "Basics", "couple": "Zeit als Paar", "alone": "Zeit allein", "sport": "Sport",
                   "balance": "Balance", "work": "beruflicher Fortschritt"},
        "brief_counts": "dein Fokus {own}/{max} offen · gemeinsam {shared} · Inbox {inbox} · Einkauf {shopping}",
        "evening_done": "Heute erledigt: {n}", "evening_open": "Noch offen in deinem Fokus: {items}",
        "evening_hint": "Rückblick: /rückblick <Highlight> (1–2) · /guter tag sport paar … · "
                        "Offenes einplanen: /matrix <n> sofort|planen|abgeben|streichen, /später #<n>",
        "joy_today": "Freudeinsel: {text}",
        "matrix_usage": "So geht es: /matrix <n> sofort|planen|abgeben|streichen (Eisenhower)",
        "matrix_set": "#{id}: {quadrant}",
        "q_do": "sofort", "q_plan": "planen", "q_delegate": "abgeben", "q_drop": "streichen",
        "wait_usage": "So geht es: /wartet <n> auf <wen oder was> [bis <Datum>] · /wartet <n> aus "
                      "(Datum: JJJJ-MM-TT oder TT.MM.)",
        "carry_usage": "So geht es: /übertrag (ohne weitere Wörter)",
        "waiting": "wartet auf {who}", "waiting_until": "wartet auf {who} bis {date}",
        "overdue": "überfällig", "wait_set": "#{id}: {waiting}", "wait_cleared": "#{id}: wartet nicht mehr",
        "carried": "Auf morgen übertragen: {items}", "carried_none": "Nichts zu übertragen",
        "note_title": "Tagesnotiz {day}", "note_done": "Erledigt", "note_highlights": "Highlights",
        "note_carried": "Auf morgen übertragen", "note_private": "(+{n} privat, nicht aufgeführt)",
        "point_usage": "So geht es: /punkt [privat] <Text> [bis <Datum>|wenn <Bedingung>] [<n> min] · "
                       "/punkt erledigt|verwerfen|annehmen|wieder P<n> · /punkt frist P<n> <Datum> · /punkte · /zeit · "
                       "/entscheiden · /entscheidungen",
        "points_title": "Offene Punkte", "points_empty": "(keine offenen Punkte)",
        "points_parked": "Vorschläge von außen, noch nicht angenommen ({n}) · /punkt annehmen P<n> oder "
                         "/punkt verwerfen P<n>",
        "point_accepted": "P{id} angenommen",
        "point_reopened": "P{id} wieder offen",
        "point_reparked": "P{id} ist wieder ein Vorschlag, er gilt erst mit /punkt annehmen P{id}",
        "point_added": "P{id} eingetragen", "point_done": "P{id} erledigt: {text}",
        "point_dropped": "P{id} verworfen: {text}",
        "point_until": "bis {date}", "point_when": "wenn {condition}", "point_min": "{n} min",
        "brief_points": "Offene Punkte ({n}): {items}", "brief_points_more": "+{n} weitere",
        "evening_points": "Offene Punkte: {n}, überfällig: {late}",
        "zeit_usage": "So geht es: /zeit · /zeit <Datum>|<Datum> bis <Datum> frei|arbeit|wenig · /zeit löschen <Datum>",
        "zeit_title": "Plan der nächsten 7 Tage", "zeit_block": "Block {n}",
        "zeit_invalid": "availability.json ist ungültig, es gilt der Standardplan (Ausnahmen neu setzen mit /zeit)",
        "zeit_nothing_new": "nichts Neues", "zeit_not_saved": "Arbeitsplan nicht gespeichert",
        "zeit_set": "{span}: {kind} ({minutes} min)", "zeit_cleared": "{span}: {n} Ausnahme(n) entfernt",
        "zeit_clear_none": "{span}: keine Ausnahme zu entfernen",
        "kind_frei": "frei", "kind_arbeit": "Arbeit", "kind_wenig": "wenig Zeit", "kind_default": "Standard",
        "weekdays": ("Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"),
        "proposal_title": "Vorschlag (du entscheidest)",
        "proposal_capacity": "P{id}: Frist {due} reicht nicht, Vorschlag: {day}",
        "proposal_overdue": "P{id}: überfällig (Frist {due}), frühester freier Tag: {day}",
        "proposal_none": "P{id}: Frist {due}, kein freier Tag in {days} Tagen",
        "proposal_too_big": "P{id}: {n} min passen in keinen Tag, bitte aufteilen",
        "proposal_no_time": "P{id}: im Arbeitsplan sind die nächsten {days} Tage ohne freie Minuten, daher kein Vorschlag",
        "proposal_full": "P{id}: kein freier Tag in {days} Tagen",
        "question": "P{id}: ist das eingetreten - {condition}? ({text})",
        "plan_today": "Heute ({min} min): {items}", "plan_blocks_more": "weitere Blöcke: {n}",
        "plan_little": "Heute wenig Zeit, {n} Punkt(e) überfällig",
        "plan_proposals": "Vorschläge ({n}): {items}", "plan_questions": "Rückfragen ({n}): {items}",
        "plan_question": "P{id}: {condition}?", "plan_more": "+{n} weitere",
        "plan_tomorrow": "Morgen ({min} min): {items}", "plan_tomorrow_little": "Morgen wenig Zeit, nichts Neues geplant",
        "plan_overdue": "überfällig: {n}",
        "plan_evening_off": "Die Abend-Zusammenfassung ist aus (PA_RHYTHM_EVENING)",
        "point_due_set": "P{id}: Frist {date}", "proposal_apply": "übernehmen: /punkt frist P{id} {day}",
        "person_only": "Das trägt nur deine eigene Eingabe ein",
        "decision_usage": "So geht es: /entscheiden [privat] [P<n>] <Text> · /entscheidungen · "
                          "/entscheidungen weitergeben E<n> an <Stelle> [ja]",
        "decision_recorded": "E{id} festgehalten", "decision_recorded_point": "E{id} festgehalten (zu P{point})",
        "decisions_title": "Entscheidungen (neueste zuerst)", "decisions_empty": "(noch keine Entscheidungen)",
        "decisions_more": "ältere vorhanden (angezeigt: die neuesten {n})", "decision_passed": "weitergegeben an {to} am {when}",
        "decision_forward_ask": "E{id} als weitergegeben an {to} vormerken? Es wird nichts gesendet. "
                                "Bestätigen mit: /entscheidungen weitergeben E{id} an {to} ja",
        "decision_forwarded": "E{id}: als weitergegeben an {to} vorgemerkt (es wurde nichts gesendet)",
    },
}


class FocusService:
    """Tier-1 focus commands for one trusted person; no model, no quota."""

    def __init__(self, store: FocusStore, person: Person, language: str = "en") -> None:
        self.store = store
        self.person = person
        self.t = TEXTS.get(language, TEXTS["en"])
        self.landed: str | None = None  # where the last "add" of this service landed (set by the same write)
        # Called with the carried items after "/übertrag" (the day note into the vault, MB-Entscheid 15.12. 18:58);
        # it must never fail the command.
        self.after_carry: Callable[[list[Item]], None] | None = None

    def help_line(self) -> str:
        return ("Focus lists (at most 3 open per person and shared), inbox, later, shopping list, joy island: "
                + self.t["usage"])

    def own_change(self, cmd: FocusCommand) -> bool:
        """Whether the command only reads or touches the person's own or the shared lists.

        Those changes the assistant may make without asking (Marco 17.11.2026); a change to
        another person's list needs the person's approval. Unknown or invisible items count
        as not own, so the asking path gives the usual "no item" answer.
        """
        if cmd.kind in ("show", "usage", "wait_usage", "carry_usage", "point_show", "point_usage",
                        "zeit_show", "zeit_usage", "zeit_set", "zeit_clear", "decision_show", "decision_usage"):
            return True
        if cmd.kind in ("add", "review", "good_day", "carry"):
            return True  # never names another owner; reviews are the person's own; carry-over takes own and shared
        owner = self.store.owner_of(self.person, cmd.item_id)
        return owner in (self.person.id, SHARED)

    def command(self, cmd: FocusCommand, source: str | None = None) -> tuple[str, bool]:
        try:
            text, change = self._run(cmd, source)
        except FocusError as exc:
            return str(exc), True
        except (OSError, sqlite3.Error) as exc:
            return f"focus unavailable: {type(exc).__name__}", True
        if change is not None:
            self._audit(cmd.kind, change, source)
        return text, False

    def _audit(self, op: str, target: str, source: str | None) -> None:
        """One audit line per change: ids and fixed words, never the item text (B9 part 2, W1).

        Best effort: a full disk or an unwritable log never undoes or fails the change itself.
        """
        try:
            audit.record_change(self.store.path.parent, person=self.person.id,
                                actor="assistant" if source == AGENT_SOURCE else "person",
                                area="availability" if target == "availability"
                                else "point" if (target or "").startswith("point:")
                                else "decision" if (target or "").startswith("decision:") else "focus",
                                op={"decision_add": "log", "decision_forward": "forward"}.get(
                                    op, op.removeprefix("point_").removeprefix("zeit_")),
                                target=None if target == "availability" else (target or None),
                                now=self.store.clock())
        except OSError as exc:
            log.warning("audit log write failed for a focus change: %s", type(exc).__name__)  # T-28

    def _run(self, cmd: FocusCommand, source: str | None = None) -> tuple[str, str | None]:
        """The reply and what changed: None for reads, "item:<id>" for an item, "" for the day's review."""
        t, store, person = self.t, self.store, self.person
        if cmd.kind == "usage":
            return t["usage"], None
        if cmd.kind == "good_usage":
            return t["good_usage"], None
        if cmd.kind == "matrix_usage":
            return t["matrix_usage"], None
        if cmd.kind in ("wait_usage", "carry_usage"):
            return t[cmd.kind], None
        if cmd.kind.startswith("point_"):
            return self._run_point(cmd, source)
        if cmd.kind.startswith("zeit_"):
            return self._run_zeit(cmd)
        if cmd.kind.startswith("decision_"):
            return self._run_decision(cmd, source)
        if cmd.kind == "wait":
            until = parse_until(cmd.until, self._today()) if cmd.until else None
            item = store.set_waiting(person, cmd.item_id, cmd.arg, until)
            return t["wait_set"].format(id=item.id, waiting=self._waiting(item)), f"item:{item.id}"
        if cmd.kind == "wait_clear":
            item = store.set_waiting(person, cmd.item_id, None, None)
            return t["wait_cleared"].format(id=item.id), f"item:{item.id}"
        if cmd.kind == "carry":
            carried = self.carry_over(source)
            if self.after_carry is not None:
                try:
                    self.after_carry(carried)
                except Exception:  # noqa: BLE001 - the day note never fails the command
                    pass
            return (t["carried"].format(items=self._items_text(carried)) if carried else t["carried_none"]), None
        if cmd.kind == "matrix":
            urgent, important = QUADRANTS[cmd.arg]
            item = store.set_matrix(person, cmd.item_id, urgent, important)
            return t["matrix_set"].format(id=item.id, quadrant=t[QUADRANT_KEYS[(urgent, important)]]), f"item:{item.id}"
        if cmd.kind == "review":
            highlights, _ = store.add_highlight(person, cmd.arg)
            return t["highlight_added"].format(n=len(highlights), max=MAX_HIGHLIGHTS), ""
        if cmd.kind == "good_day":
            _, good = store.set_good_day(person, cmd.arg.split())
            return t["good_saved"].format(points=", ".join(t["points"][k] for k in good)), ""
        if cmd.kind == "review_show":
            return self._review(), None
        if cmd.kind == "done":
            item = store.complete(person, cmd.item_id)
            return t["done"].format(id=item.id, text=item.text), f"item:{item.id}"
        if cmd.kind == "drop":
            item = store.drop(person, cmd.item_id)
            return t["dropped"].format(id=item.id, text=item.text), f"item:{item.id}"
        if cmd.kind == "reopen":
            self._person_only(source)  # taking something back is the person's own act
            item = store.reopen(person, cmd.item_id)
            return t["reopened"].format(id=item.id, text=item.text), f"item:{item.id}"
        if cmd.kind == "move":
            item = store.move(person, cmd.item_id, cmd.list, SHARED if cmd.shared else None)
            return t["moved"].format(id=item.id, list=t[item.list]), f"item:{item.id}"
        if cmd.kind == "add":
            owner = SHARED if cmd.shared else None
            item, landed = store.add(person, cmd.arg, cmd.list, owner=owner, private=cmd.private, source=source)
            self.landed = landed
            if landed != cmd.list:
                return t["full"].format(max=MAX_FOCUS, id=item.id), f"item:{item.id}"
            return t["added"].format(id=item.id, list=t[landed]), f"item:{item.id}"
        if cmd.list == "focus":
            return self._board(), None
        return self._render(t[cmd.list], store.items(person, cmd.list)), None

    def _run_point(self, cmd: FocusCommand, source: str | None) -> tuple[str, str | None]:
        t, store, person = self.t, self.store, self.person
        src = source or "person"
        if cmd.kind == "point_usage":
            return t["point_usage"], None
        if cmd.kind == "point_show":
            return self._points_text(), None
        if cmd.kind == "point_add":
            due = parse_until(cmd.until, self._today()) if cmd.until else None
            point = store.add_point(person, cmd.arg, due=due, condition=cmd.condition or None,
                                    minutes=cmd.minutes or DEFAULT_MINUTES, private=cmd.private, source=src)
            return t["point_added"].format(id=point.id) + ": " + self._point_text(point), f"point:{point.id}"
        if cmd.kind == "point_due":
            self._person_only(source)  # a proposal never applies itself: this is the person's own act
            point = store.set_point_due(person, cmd.item_id, parse_until(cmd.until, self._today()), "person")
            return t["point_due_set"].format(id=point.id, date=self._date_text(point.due or "")), f"point:{point.id}"
        if cmd.kind == "point_accept":
            self._person_only(source)  # text from outside becomes an open point only by the person's own act
            point = store.accept_point(person, cmd.item_id, "person")
            return t["point_accepted"].format(id=point.id) + ": " + self._point_text(point), f"point:{point.id}"
        if cmd.kind == "point_done":
            point = store.complete_point(person, cmd.item_id, src)
            return t["point_done"].format(id=point.id, text=point.text), f"point:{point.id}"
        if cmd.kind == "point_reopen":
            self._person_only(source)
            point = store.reopen_point(person, cmd.item_id, "person")
            key = "point_reparked" if point.status == "parked" else "point_reopened"
            return t[key].format(id=point.id) + ": " + self._point_text(point), f"point:{point.id}"
        point = store.drop_point(person, cmd.item_id, src)
        return t["point_dropped"].format(id=point.id, text=point.text), f"point:{point.id}"

    def _person_only(self, source: str | None) -> None:
        """Decisions and deadlines come from the person's own channels, never from the assistant, mail or a helper."""
        if source not in PERSON_SOURCES:
            raise FocusError(self.t["person_only"])

    def _run_decision(self, cmd: FocusCommand, source: str | None) -> tuple[str, str | None]:
        """The decision log: record, list, note a passing-on. Nothing here sends anything anywhere."""
        t, store, person = self.t, self.store, self.person
        if cmd.kind == "decision_usage":
            return t["decision_usage"], None
        if cmd.kind == "decision_show":
            return self._decisions_text(), None
        self._person_only(source)
        if cmd.kind == "decision_add":
            d = store.add_decision(person, cmd.arg, point_id=cmd.item_id or None, private=cmd.private, source="person")
            key = "decision_recorded_point" if d.point_id else "decision_recorded"
            return t[key].format(id=d.id, point=d.point_id), f"decision:{d.id}"
        if not cmd.confirm:  # without the person's "ja" only a question comes back and nothing is written
            visible = [d for d in store.decisions(person, 500) if d.id == cmd.item_id]
            if not visible:
                raise FocusError(f"no decision E{cmd.item_id}")
            if visible[0].forwarded_to is not None:
                raise FocusError(f"E{cmd.item_id} is already marked as passed on")
            return t["decision_forward_ask"].format(id=cmd.item_id, to=clean(cmd.arg)), None
        d = store.forward_decision(person, cmd.item_id, cmd.arg, "person")
        return t["decision_forwarded"].format(id=d.id, to=d.forwarded_to), f"decision:{d.id}"

    def _decisions_text(self) -> str:
        t = self.t
        found = self.store.decisions(self.person, DECISION_LIMIT + 1)
        lines = [t["decisions_title"]]
        for d in found[:DECISION_LIMIT]:
            when = self._when_text(d.decided_at)
            head = f"  · E{d.id} {when}" + (f" · P{d.point_id}" if d.point_id else "")
            line = f"{head} · {d.text}" + (" 🔒" if d.visibility == "private" else "")
            if d.forwarded_to is not None and d.forwarded_at is not None:
                line += " → " + t["decision_passed"].format(to=d.forwarded_to, when=self._when_text(d.forwarded_at))
            lines.append(line)
        if len(lines) == 1:
            lines.append(f"  {t['decisions_empty']}")
        if len(found) > DECISION_LIMIT:
            lines.append("  " + t["decisions_more"].format(n=DECISION_LIMIT))
        return "\n".join(lines)

    def _when_text(self, ts: float) -> str:
        moment = datetime.fromtimestamp(ts)
        return f"{self._date_text(moment.date().isoformat())} {moment:%H:%M}"

    def _run_zeit(self, cmd: FocusCommand) -> tuple[str, str | None]:
        """"/zeit": the plan of the next 7 days; set or delete an exception of the availability (the person's input only)."""
        t, state_dir = self.t, self.store.path.parent
        if cmd.kind == "zeit_usage":
            return t["zeit_usage"], None
        if cmd.kind == "zeit_show":
            return self._zeit_text(), None
        today = self._today()
        start = parse_until(cmd.until, today, last_year=False)
        first = date.fromisoformat(start)
        end = parse_until(cmd.end, first, last_year=False) if cmd.end else start
        last = date.fromisoformat(end)
        if last < first:
            raise FocusError(t["zeit_usage"])
        span = self._date_text(start) + (f"–{self._date_text(end)}" if end != start else "")
        try:
            if cmd.kind == "zeit_set":
                new = availability.update(state_dir, lambda av: steward.with_exception(av, first, last, cmd.arg, today))
                return t["zeit_set"].format(span=span, kind=t["kind_" + cmd.arg],
                                            minutes=new.minutes_on(first)), "availability"
            removed = [0]

            def drop(av: steward.Availability) -> steward.Availability:
                new_av, removed[0] = steward.without_exception(av, first, last)
                return new_av
            current, _ = availability.load(state_dir)
            if steward.without_exception(current, first, last)[1] == 0:
                return t["zeit_clear_none"].format(span=span), None
            availability.update(state_dir, drop)
            return t["zeit_cleared"].format(span=span, n=removed[0]), "availability"
        except ValueError as exc:
            raise FocusError(str(exc)) from None
        except OSError:
            raise FocusError(t["zeit_not_saved"]) from None

    def _plan(self, day: date | None = None) -> tuple[steward.Plan, steward.Availability, str | None]:
        av, hint = availability.load(self.store.path.parent)
        points = self.store.points(self.person, limit=500)
        return steward.plan_full(points, av, day or self._today()), av, hint

    def _block_items(self, block: steward.Block) -> str:
        return "; ".join(f"P{p.id} {p.text} ({p.minutes} min)" for p in block.points)

    def _overdue_count(self) -> int:
        return self.store.count_points(self.person, due_before=self._today().isoformat())

    def _plan_part(self, plan: steward.Plan, key: str, day: date) -> str:
        blocks = plan.days.get(day.isoformat(), [])
        if not blocks:
            return ""
        text = self.t[key].format(min=blocks[0].minutes, items=self._block_items(blocks[0]))
        if len(blocks) > 1:
            text += " (" + self.t["plan_blocks_more"].format(n=len(blocks) - 1) + ")"
        return text

    def _shown(self, lines: list[str]) -> str:
        """The first two entries, then "+n more"; the caller has checked that there is at least one."""
        text = "; ".join(lines[:2])
        return text + (" (" + self.t["plan_more"].format(n=len(lines) - 2) + ")" if len(lines) > 2 else "")

    def plan_brief_line(self) -> str:
        """One line for the morning brief: today's first block, the proposals and the questions. No model.

        A day of the type "little time" (0 minutes) stays silent, except for one sentence when points are overdue.
        Any error in the steward gives "": the brief goes on without the plan line.
        """
        t = self.t
        try:
            today = self._today()
            plan, av, _hint = self._plan(today)
            if av.minutes_on(today) == 0:
                late = self._overdue_count()
                return t["plan_little"].format(n=late) if late else ""
            parts = [self._plan_part(plan, "plan_today", today)]
            if plan.proposals:
                self._journal_proposals(plan.proposals)
                parts.append(t["plan_proposals"].format(
                    n=len(plan.proposals), items=self._shown([self._proposal_line(p) for p in plan.proposals])))
            if plan.questions:
                parts.append(t["plan_questions"].format(
                    n=len(plan.questions),
                    items=self._shown([t["plan_question"].format(id=p.id, condition=p.condition) for p in plan.questions])))
            return " | ".join(p for p in parts if p)
        except Exception as exc:  # noqa: BLE001 - the steward never stops the brief
            log.warning("focus: plan line failed (%s)", type(exc).__name__)
            return ""

    def plan_evening_line(self) -> str:
        """One line for the evening update: tomorrow's first block and the number of overdue points. No model."""
        t = self.t
        try:
            if not self.store.points(self.person, limit=1):
                return ""
            tomorrow = self._today() + timedelta(days=1)
            plan, av, _hint = self._plan(tomorrow)   # planned from tomorrow on: what is left today moves into it
            parts = [t["plan_tomorrow_little"] if av.minutes_on(tomorrow) == 0
                     else self._plan_part(plan, "plan_tomorrow", tomorrow)]
            late = self._overdue_count()
            if late:
                parts.append(t["plan_overdue"].format(n=late))
            return " | ".join(p for p in parts if p)
        except Exception as exc:  # noqa: BLE001 - the steward never stops the evening update
            log.warning("focus: evening plan line failed (%s)", type(exc).__name__)
            return ""

    def talk_prompt(self, message: str, nonce: str | None = None) -> str | None:
        """The model prompt for "going through the open points" (steward V5), or None when nothing is open.

        Read-only: the first block, the plan of today and the open questions as an escaped data block in front
        of the person's message (steward.render_talk). A store or plan that cannot be read never stops the
        conversation: it runs with a notice instead of that part. The model changes nothing through this.
        """
        today = self._today()
        nonce = nonce or secrets.token_hex(4)
        try:
            points = self.store.points(self.person, limit=500)
        except Exception as exc:  # noqa: BLE001 - a broken store must not end the conversation
            log.warning("focus: points for the conversation failed (%s)", type(exc).__name__)
            return steward.render_talk(today, message, block=[], nonce=nonce,
                                       notices=[f"The open points could not be read ({type(exc).__name__}). "
                                                "Say so and do not make points up."])
        if not any(p.status == "open" for p in points):
            return None
        notices: list[str] = []
        day, plan_blocks, proposals, questions = None, [], [], []
        try:
            av, hint = availability.load(self.store.path.parent)
            plan = steward.plan_full(points, av, today)
            day = (av.kind_on(today), av.minutes_on(today))
            plan_blocks, proposals, questions = plan.days.get(today.isoformat(), []), plan.proposals, plan.questions
            if hint:
                notices.append("availability.json is invalid: the default working plan was used.")
        except Exception as exc:  # noqa: BLE001 - the plan is optional
            log.warning("focus: plan for the conversation failed (%s)", type(exc).__name__)
            notices.append(f"The plan could not be calculated ({type(exc).__name__}).")
        self._journal_proposals(proposals)
        return steward.render_talk(today, message, block=steward.talk_block(points, today), day=day,
                                   plan_blocks=plan_blocks, proposals=proposals, questions=questions,
                                   notices=notices, nonce=nonce)

    def points_empty_text(self) -> str:
        return self.t["points_empty"]

    def _proposal_line(self, proposal: steward.Proposal) -> str:
        t, p = self.t, proposal.point
        due = self._date_text(proposal.due) if proposal.due else ""
        if proposal.reason == "no_time":
            return t["proposal_no_time"].format(id=p.id, days=steward.HORIZON_DAYS)
        if proposal.reason == "too_big":
            return t["proposal_too_big"].format(id=p.id, n=p.minutes)
        if proposal.suggested is None:
            return t["proposal_none" if due else "proposal_full"].format(id=p.id, due=due, days=steward.HORIZON_DAYS)
        key = "proposal_overdue" if proposal.reason == "overdue" else "proposal_capacity"
        return t[key].format(id=p.id, due=due, day=self._date_text(proposal.suggested))

    def _journal_proposals(self, proposals: list[steward.Proposal]) -> None:
        """Write the shown suggestions into the assistant's journal, the same one only once. Never stops what is shown."""
        try:
            self.store.journal.propose(self.person.id, [steward.journal_draft(p) for p in proposals])
        except Exception as exc:  # noqa: BLE001 - the list, the brief and the conversation go on without the journal
            log.warning("focus: suggestions not written to the journal (%s)", type(exc).__name__)

    def _apply_hint(self, proposal: steward.Proposal) -> str:
        """How the person takes a suggested day over: the proposal itself changes nothing."""
        if proposal.suggested is None or proposal.reason == "too_big":
            return ""
        return " → " + self.t["proposal_apply"].format(id=proposal.point.id, day=self._date_text(proposal.suggested))

    def _zeit_text(self) -> str:
        t, today = self.t, self._today()
        plan, av, hint = self._plan()
        lines = [t["zeit_title"]]
        if hint:
            lines.append(f"  ⚠ {t['zeit_invalid']}")
        for offset in range(7):
            day = today + timedelta(days=offset)
            kind = av.kind_on(day)
            minutes = av.minutes_on(day)
            head = (f"  {t['weekdays'][day.weekday()]} {self._date_text(day.isoformat())} · "
                    f"{t['kind_' + kind] if kind else t['kind_default']} · {minutes} min")
            lines.append(head + (f" · {t['zeit_nothing_new']}" if minutes == 0 else ""))
            for number, block in enumerate(plan.days.get(day.isoformat(), []), 1):
                text = " · ".join(f"P{p.id} {p.text} ({p.minutes} min)" for p in block.points)
                lines.append(f"    {t['zeit_block'].format(n=number)}: {text}")
        self._journal_proposals(plan.proposals)
        lines += [f"  ? {t['proposal_title']}: {self._proposal_line(p)}{self._apply_hint(p)}" for p in plan.proposals]
        lines += [f"  ? {t['question'].format(id=p.id, condition=p.condition, text=p.text)}" for p in plan.questions]
        return "\n".join(lines)

    def _point_text(self, point: Point) -> str:
        t = self.t
        parts = [f"P{point.id} {point.text}"]
        if point.due:
            late = f" ⚠ {t['overdue']}" if point.due < self._today().isoformat() else ""
            parts.append(t["point_until"].format(date=self._date_text(point.due)) + late)
        elif point.condition:
            parts.append(t["point_when"].format(condition=point.condition))
        parts.append(t["point_min"].format(n=point.minutes))
        return " · ".join(parts)

    def _points_text(self) -> str:
        lines = [self.t["points_title"]] + (self._listed_points("open", "·") or [f"  {self.t['points_empty']}"])
        try:  # the deadline proposals are only shown; a failing plan never breaks the list
            proposals = self._plan()[0].proposals
            lines += [f"  ? {self.t['proposal_title']}: {self._proposal_line(p)}{self._apply_hint(p)}"
                      for p in proposals]
            self._journal_proposals(proposals)
        except (OSError, sqlite3.Error, ValueError, KeyError):
            pass
        parked = self._listed_points("parked", "?")
        if parked:
            total = self.store.count_points(self.person, status="parked")
            lines += [self.t["points_parked"].format(n=total)] + parked
        return "\n".join(lines)

    def _listed_points(self, status: str, mark: str) -> list[str]:
        """One line per visible point of a status, at most SHOW_LIMIT, then "+n more" with the real rest."""
        points = self.store.points(self.person, status=status)
        lines = [f"  {mark} {self._point_text(p)}" + (" 🔒" if p.visibility == "private" else "") for p in points]
        rest = self.store.count_points(self.person, status=status) - len(points) if len(points) >= SHOW_LIMIT else 0
        return lines + ([f"  {self.t['brief_points_more'].format(n=rest)}"] if rest > 0 else [])

    def points_brief_line(self) -> str:
        """One line with the first three open points (overdue first), "" without any. No model."""
        total = self.store.count_points(self.person)
        if not total:
            return ""
        t = self.t
        points = self.store.points(self.person, limit=3)
        items = "; ".join(self._point_text(p) for p in points)
        if total > 3:
            items += " (" + t["brief_points_more"].format(n=total - 3) + ")"
        return t["brief_points"].format(n=total, items=items)

    def points_evening_line(self) -> str:
        total = self.store.count_points(self.person)
        return self.t["evening_points"].format(n=total, late=self._overdue_count()) if total else ""

    def _today(self) -> date:
        return datetime.fromtimestamp(self.store.clock()).date()

    def _date_text(self, iso: str) -> str:
        """The date as the person reads it: DD.MM. (with the year when it is not this year) in German, ISO in English."""
        if self.t is not TEXTS["de"]:
            return iso
        try:
            d = date.fromisoformat(iso)
        except ValueError:
            return iso
        return f"{d.day:02d}.{d.month:02d}." + ("" if d.year == self._today().year else str(d.year))

    def _waiting(self, item: Item) -> str:
        """"waiting for X until D" with the word "overdue" when D is before today; "" when the item is not waiting."""
        if not item.waiting_for:
            return ""
        t = self.t
        if not item.waiting_until:
            return t["waiting"].format(who=item.waiting_for)
        text = t["waiting_until"].format(who=item.waiting_for, date=self._date_text(item.waiting_until))
        return f"{text} ⚠ {t['overdue']}" if item.waiting_until < self._today().isoformat() else text

    def _suffix(self, item: Item) -> str:
        waiting = self._waiting(item)
        return f" ⏳ {waiting}" if waiting else ""

    def _items_text(self, items: list[Item]) -> str:
        return "; ".join(f"#{i.id} {i.text}{self._suffix(i)}" for i in items)

    def carry_over(self, source: str | None = None) -> list[Item]:
        """Carry the open focus items of today or earlier to tomorrow (own and shared list); one audit line each."""
        carried = self.store.carry_over(self.person)
        for item in carried:
            self._audit("carry", f"item:{item.id}", source)
        return carried

    def waiting_for_tomorrow(self) -> list[Item]:
        """The focus items (own and shared list) that already stand for tomorrow: carried earlier today by
        "/übertrag" or by an evening update whose delivery failed. Lists of other people are not among them."""
        tomorrow = (self._today() + timedelta(days=1)).isoformat()
        return [i for owner in (self.person.id, SHARED) for i in self.store.items(self.person, "focus", owner=owner)
                if i.day == tomorrow]

    def day_note(self, carried: list[Item]) -> tuple[str, str]:
        """(file name, markdown) of the day note: done today, highlights and the carry-over. No model.

        Private items are counted, never listed: the vault is shared by everybody of an installation.
        """
        t, person = self.t, self.person
        day = self.store.day_of()
        # the note is rewritten each time: it also keeps what was carried earlier today
        known = {i.id for i in carried}
        carried = carried + [i for i in self.waiting_for_tomorrow() if i.id not in known]
        done = self.store.done_since(person, self._midnight())
        highlights, _good = self.store.review(person)
        lines = [f"# {t['note_title'].format(day=day)}", "", f"## {t['note_done']}"]

        def listed(items: list[Item], show_waiting: bool) -> list[str]:
            public = [i for i in items if i.visibility != "private"]
            out = [f"- #{i.id} {i.text}" + (self._suffix(i) if show_waiting else "") for i in public] or [f"- {t['empty']}"]
            hidden = len(items) - len(public)
            return out + ([f"- {t['note_private'].format(n=hidden)}"] if hidden else [])

        lines += listed(done, False)
        lines += ["", f"## {t['note_highlights']}"] + ([f"- {h}" for h in highlights] or [f"- {t['empty']}"])
        lines += ["", f"## {t['note_carried']}"] + listed(carried, True)
        return f"tag-{day}.md", "\n".join(lines) + "\n"

    def _midnight(self) -> float:
        now = datetime.fromtimestamp(self.store.clock())
        return now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()

    def _review(self) -> str:
        t = self.t
        highlights, good = self.store.review(self.person)
        done = self.store.done_since(self.person, self._midnight())
        lines = [t["review"].format(day=self.store.day_of()), f"{t['finished']}:"]
        lines += [f"  ✓ #{i.id} {i.text}" for i in done] or [f"  {t['empty']}"]
        lines.append(f"{t['highlights']}:")
        lines += [f"  ★ {h}" for h in highlights] or [f"  {t['empty']}"]
        lines.append(f"{t['good_day']}: " + (", ".join(t["points"][k] for k in good) or t["empty"]))
        return "\n".join(lines)

    # --- views for the brief and the evening update (no model) -----------------------

    def brief_view(self) -> tuple[str, list[str]]:
        """(one line of counts, the lines with item texts) for the morning brief."""
        t, store, person = self.t, self.store, self.person
        own = store.items(person, "focus", owner=person.id)
        shared = store.items(person, "focus", owner=SHARED)
        joy = store.items(person, "joy")
        counts = t["brief_counts"].format(own=len(own), max=MAX_FOCUS, shared=len(shared),
                                          inbox=store.count_items(person, "inbox"),
                                          shopping=store.count_items(person, "shopping"))
        lines = []
        for title, items in ((f"{t['focus']} · {t['you']}", own), (f"{t['focus']} · {t['shared']}", shared)):
            lines.append(f"{title}: " + (self._items_text(items) or t["empty"]))
        if joy:
            lines.append(t["joy_today"].format(text=joy[0].text))
        points = self.points_brief_line()
        if points:
            lines.append(points)
        return counts, lines

    def evening_lines(self) -> list[str]:
        """What went well today and what is still open, plus how to do the review."""
        t, store, person = self.t, self.store, self.person
        done = store.done_since(person, self._midnight())
        shown_done = "; ".join(i.text for i in done[:5])
        count = store.count_done_since(person, self._midnight())
        lines = [t["evening_done"].format(n=count) + (f": {shown_done}" if done else "")]
        still = store.items(person, "focus", owner=person.id)
        if still:
            order = ["q_do", "q_plan", "q_delegate", "q_drop"]
            placed = [(store.matrix_of(i.id), i) for i in still]
            placed.sort(key=lambda pair: order.index(QUADRANT_KEYS[pair[0]]) if pair[0] else len(order))
            shown = [f"#{i.id} {i.text}" + (f" ({t[QUADRANT_KEYS[m]]})" if m else "") + self._suffix(i)
                     for m, i in placed]
            lines.append(t["evening_open"].format(items="; ".join(shown)))
        points = self.points_evening_line()
        if points:
            lines.append(points)
        lines.append(t["evening_hint"])
        return lines

    def _owner_label(self, owner: str) -> str:
        if owner == self.person.id:
            return self.t["you"]
        if owner == SHARED:
            return self.t["shared"]
        return owner

    def _board(self) -> str:
        since = self._midnight()
        blocks = []
        for owner in self.store.focus_owners(self.person):
            items = self.store.items(self.person, "focus", owner=owner, include_done_since=since)
            blocks.append(self._render(f"{self.t['focus']} · {self._owner_label(owner)}", items))
        return "\n\n".join(blocks)

    def _render(self, title: str, items: list[Item]) -> str:
        lines = [title]
        if not items:
            lines.append(f"  {self.t['empty']}")
        for item in items:
            mark = "✓" if item.status == "done" else "·"
            lock = " 🔒" if item.visibility == "private" else ""
            lines.append(f"  {mark} #{item.id} {item.text}{lock}{self._suffix(item) if item.status == 'open' else ''}")
        return "\n".join(lines)


__all__ = [
    "DECISION_LIMIT", "Decision", "DB_FILE", "GOOD_DAY", "MAX_FOCUS", "MAX_HIGHLIGHTS", "OWNER_ID", "SHARED", "FocusCommand", "FocusError", "FocusService", "FocusStore", "Item",
    "Person", "Point", "order_points", "parse_focus_command", "parse_until", "tool_command",
]
