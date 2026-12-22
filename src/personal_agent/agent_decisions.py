"""The assistant's own decision journal: what it suggested or did, on what grounds and why.

At this stage it only records suggestions. Nothing here decides, sends or changes anything: ``begin`` refuses every
area that is not on the allowlist in ``positive.py``, and that list is empty.

One row per decision, one journal per person (nobody reads another person's). The states:

    proposed                         shown to the person, nothing was done
    planned -> effective | failed    written down before an action, closed after it
    confirmed, objected, withdrawn   what the person made of it (a later stage)

An action is three steps: ``begin`` writes ``planned``, the caller acts, ``finish`` closes the row and fails loudly
when there was nothing to close. A crash in between leaves ``planned`` behind, which ``stuck`` finds for the watcher.

The rows live in the focus database next to the points they are about (table ``agent_decisions``, ``SCHEMA`` is a
migration there). They hold numbers, dates and fixed sentences, never the text of a point: a point can come from
a mail, and a copy here would outlive it.
"""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable

from . import positive

STATES = ("proposed", "planned", "effective", "failed", "confirmed", "objected", "withdrawn")
STUCK_AFTER_S = 600
KEEP_PROPOSED_DAYS = 365   # bare suggestions older than this are dropped, everything else stays

# Executed statement by statement, split at the semicolons: none inside a comment or a string.
SCHEMA = """
    CREATE TABLE agent_decisions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        person_id TEXT NOT NULL,
        decided_at REAL NOT NULL,
        topic TEXT NOT NULL,
        chosen TEXT NOT NULL,
        alternatives TEXT NOT NULL DEFAULT '[]',
        basis TEXT NOT NULL DEFAULT '[]',
        reason TEXT NOT NULL,
        confidence REAL CHECK (confidence IS NULL OR (confidence >= 0 AND confidence <= 1)),
        area TEXT NOT NULL,
        private INTEGER NOT NULL DEFAULT 0 CHECK (private IN (0, 1)),
        undo TEXT,
        undo_state TEXT,
        status TEXT NOT NULL CHECK (status IN
            ('proposed', 'planned', 'effective', 'failed', 'confirmed', 'objected', 'withdrawn')),
        closed_at REAL,
        dedupe_key TEXT,
        mirrored_at REAL
    );
    CREATE UNIQUE INDEX agent_decisions_dedupe ON agent_decisions (person_id, dedupe_key)
        WHERE dedupe_key IS NOT NULL;
    CREATE INDEX agent_decisions_status ON agent_decisions (status, decided_at);
"""


class JournalError(ValueError):
    """The journal refuses: the caller must not act, or must not report the action as done."""


@dataclass(frozen=True)
class Draft:
    """A decision before it is written down."""
    topic: str                          # what it is about, by number: "point 12"
    chosen: str
    reason: str                         # one sentence
    area: str
    basis: tuple[dict, ...] = ()        # {"ref": "point:12", "excerpt": "due 2026-12-16, 30 min"}
    alternatives: tuple[str, ...] = ()
    confidence: float | None = None     # None for a fixed rule: nothing was estimated
    private: bool = False
    undo: str | None = None             # how to take it back, None: cannot be undone
    undo_state: str | None = None       # the state before, never other people's content
    dedupe_key: str | None = None       # the same key is written once per person


@dataclass(frozen=True)
class AgentDecision:
    id: int
    person_id: str
    decided_at: float
    topic: str
    chosen: str
    alternatives: tuple[str, ...]
    basis: tuple[dict, ...]
    reason: str
    confidence: float | None
    area: str
    private: bool
    undo: str | None
    undo_state: str | None
    status: str
    closed_at: float | None


class AgentDecisions:
    """``connect`` returns an open connection to the migrated focus database (FocusStore._connect)."""

    def __init__(self, connect: Callable[[], sqlite3.Connection], clock: Callable[[], float] = time.time) -> None:
        self._connect = connect
        self.clock = clock

    # --- writing ---------------------------------------------------------------------

    def propose(self, person_id: str, drafts: Iterable[Draft]) -> int:
        """Write suggestions down that were shown to the person; returns how many were new.

        A suggestion that is already there costs one read and no write lock, so showing a list again is cheap.
        """
        drafts = list(drafts)
        if not drafts:
            return 0
        with closing(self._connect()) as conn:
            fresh = [d for d in drafts if d.dedupe_key is None or not self._known(conn, person_id, d.dedupe_key)]
            if not fresh:
                return 0
            return self._write(conn, lambda: self._add_proposed(conn, person_id, fresh))

    def begin(self, person_id: str, draft: Draft) -> int:
        """Write an action down before it starts. Refused unless its area is on the allowlist."""
        if not positive.is_allowed(draft.area):
            raise JournalError(f"the assistant may not decide on its own in the area {draft.area!r}")
        with closing(self._connect()) as conn:
            number = self._write(conn, lambda: self._insert(conn, person_id, draft, "planned"))
        if number is None:
            raise JournalError("this decision is already in the journal")
        return number

    def finish(self, person_id: str, number: int, ok: bool) -> None:
        """Close a planned action. An error means: it is not on record as done, so do not report it as done."""
        with closing(self._connect()) as conn:
            closed = self._write(conn, lambda: conn.execute(
                "UPDATE agent_decisions SET status = ?, closed_at = ? "
                "WHERE id = ? AND person_id = ? AND status = 'planned'",
                ("effective" if ok else "failed", self.clock(), number, person_id)).rowcount)
        if closed != 1:
            raise JournalError(f"no planned decision {number} to close")

    # --- reading ---------------------------------------------------------------------

    def entries(self, person_id: str, limit: int = 20) -> list[AgentDecision]:
        """The newest entries of this person only."""
        with closing(self._connect()) as conn:
            rows = conn.execute("SELECT * FROM agent_decisions WHERE person_id = ? ORDER BY id DESC LIMIT ?",
                                (person_id, limit)).fetchall()
        return [_entry(row) for row in rows]

    def unmirrored(self, person_id: str, limit: int = 20) -> list[AgentDecision]:
        """Entries of this person without a copy in the memory service, oldest first.

        Private ones are never copied, and an action that is still planned waits until it is closed.
        """
        with closing(self._connect()) as conn:
            rows = conn.execute("SELECT * FROM agent_decisions WHERE person_id = ? AND mirrored_at IS NULL "
                                "AND private = 0 AND status != 'planned' ORDER BY id LIMIT ?",
                                (person_id, limit)).fetchall()
        return [_entry(row) for row in rows]

    def mark_mirrored(self, person_id: str, number: int) -> None:
        with closing(self._connect()) as conn:
            self._write(conn, lambda: conn.execute(
                "UPDATE agent_decisions SET mirrored_at = ? WHERE id = ? AND person_id = ?",
                (self.clock(), number, person_id)))

    # --- internals -------------------------------------------------------------------

    @staticmethod
    def _write(conn: sqlite3.Connection, work: Callable):
        conn.execute("BEGIN IMMEDIATE")
        try:
            result = work()
            conn.execute("COMMIT")
            return result
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

    @staticmethod
    def _known(conn: sqlite3.Connection, person_id: str, key: str) -> bool:
        return conn.execute("SELECT 1 FROM agent_decisions WHERE person_id = ? AND dedupe_key = ?",
                            (person_id, key)).fetchone() is not None

    def _add_proposed(self, conn: sqlite3.Connection, person_id: str, drafts: list[Draft]) -> int:
        conn.execute("DELETE FROM agent_decisions WHERE status = 'proposed' AND decided_at < ?",
                     (self.clock() - KEEP_PROPOSED_DAYS * 86400,))
        return sum(self._insert(conn, person_id, d, "proposed") is not None for d in drafts)

    def _insert(self, conn: sqlite3.Connection, person_id: str, draft: Draft, status: str) -> int | None:
        """The new number, or None when the key exists. Only that is ignored, a bad value still raises."""
        cursor = conn.execute(
            "INSERT INTO agent_decisions (person_id, decided_at, topic, chosen, alternatives, basis, reason, "
            "confidence, area, private, undo, undo_state, status, dedupe_key) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING",
            (person_id, self.clock(), draft.topic, draft.chosen,
             json.dumps(list(draft.alternatives), ensure_ascii=False), json.dumps(list(draft.basis), ensure_ascii=False),
             draft.reason, draft.confidence, draft.area, int(draft.private), draft.undo, draft.undo_state, status,
             draft.dedupe_key))
        return cursor.lastrowid if cursor.rowcount == 1 else None


def _entry(row: sqlite3.Row) -> AgentDecision:
    return AgentDecision(
        id=row["id"], person_id=row["person_id"], decided_at=row["decided_at"], topic=row["topic"],
        chosen=row["chosen"], alternatives=tuple(json.loads(row["alternatives"])),
        basis=tuple(json.loads(row["basis"])), reason=row["reason"], confidence=row["confidence"], area=row["area"],
        private=bool(row["private"]), undo=row["undo"], undo_state=row["undo_state"], status=row["status"],
        closed_at=row["closed_at"])


def stuck(path: Path, now: float, older_than: float = STUCK_AFTER_S) -> int:
    """How many actions, of anyone, were begun and never closed. For the watcher: opens the file read-only.

    It neither creates nor migrates the database. No file or no table yet means 0, an unreadable file raises
    sqlite3.Error.
    """
    if not Path(path).exists():
        return 0
    with closing(sqlite3.connect(Path(path).absolute().as_uri() + "?mode=ro", uri=True, timeout=5)) as conn:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'agent_decisions'"
                        ).fetchone() is None:
            return 0
        return conn.execute("SELECT COUNT(*) FROM agent_decisions WHERE status = 'planned' AND decided_at < ?",
                            (now - older_than,)).fetchone()[0]
