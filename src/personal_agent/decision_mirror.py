"""Copies the assistant's decision journal into a memory service on this machine, so other sessions can read it.

Off unless PA_JOURNAL_MIRROR_URL is set. The service is a local one with ``POST /api/memories`` (mcp-memory-service);
any address that is not loopback is refused, so the journal never leaves the machine this way.

    PA_JOURNAL_MIRROR_URL     http://127.0.0.1:<port>
    PA_JOURNAL_MIRROR_TOKEN   the API key of the service, sent as a bearer token
    PA_JOURNAL_MIRROR_TAGS    comma separated, default "agent-decision"

The database stays the truth, the memory is a copy: nothing is ever read back from it, and a copy stays when the
journal drops an old suggestion. Everything that can read the memory service can read the copies, so the caller passes
only the person whose service it is, and entries marked private are left out (``AgentDecisions.unmirrored``).
"""

from __future__ import annotations

import json
import logging
import time
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Mapping

from .agent_decisions import AgentDecision, AgentDecisions
from .focus import DB_FILE, OWNER_ID, FocusStore
from .mailsum import _NoRedirect, loopback_url

log = logging.getLogger(__name__)

DEFAULT_TAGS = ("agent-decision",)
TIMEOUT_S = 10
ANSWER_CAP = 65536
CONVERSATION = "agent-decisions"   # with one the service skips its "sounds similar" check, and journal entries do

_STATUS = {
    "proposed": "only suggested, nothing was changed",
    "effective": "done by the assistant",
    "failed": "tried by the assistant, failed",
    "confirmed": "confirmed by the person",
    "objected": "the person objected",
    "withdrawn": "taken back",
}


class MirrorError(RuntimeError):
    """The service did not take the copy. The text never holds the token or the entry."""


@dataclass(frozen=True)
class Target:
    url: str
    token: str = field(repr=False)
    tags: tuple[str, ...] = DEFAULT_TAGS


Post = Callable[[Target, bytes], bytes]


def target_from_env(env: Mapping[str, str]) -> Target | None:
    """None when switched off; ValueError for a setting that cannot work."""
    url = env.get("PA_JOURNAL_MIRROR_URL", "").strip()
    if not url:
        return None
    try:
        url = loopback_url(url)
    except ValueError as exc:
        raise ValueError(f"PA_JOURNAL_MIRROR_URL: {exc}") from None
    token = env.get("PA_JOURNAL_MIRROR_TOKEN", "").strip()
    if not token or not token.isascii() or not token.isprintable() or " " in token:
        raise ValueError("PA_JOURNAL_MIRROR_TOKEN must be the API key of the memory service")
    tags = tuple(tag.strip() for tag in env.get("PA_JOURNAL_MIRROR_TAGS", "").split(",") if tag.strip())
    return Target(url, token, tags or DEFAULT_TAGS)


def memory_text(entry: AgentDecision) -> str:
    """One entry, readable without the chat or the database."""
    when = datetime.fromtimestamp(entry.decided_at).strftime("%Y-%m-%d %H:%M")
    lines = [f"Decision {entry.id} of the assistant, {when} ({_STATUS.get(entry.status, entry.status)}).",
             f"About: {entry.topic}. Decision: {entry.chosen}."]
    if entry.alternatives:
        lines.append(f"Instead of: {'; '.join(entry.alternatives)}.")
    if entry.basis:
        grounds = "; ".join(f"{b.get('ref', '?')} ({b.get('excerpt', '')})" for b in entry.basis)
        lines.append(f"Based on: {grounds}.")
    lines.append(f"Reason: {entry.reason}")
    if entry.confidence is not None:
        lines.append(f"Confidence: {entry.confidence:.2f}.")
    if entry.undo:
        lines.append(f"To take it back: {entry.undo}")
    return "\n".join(lines)


def mirror_pending(journal: AgentDecisions, person_id: str, target: Target, limit: int = 20,
                   post: Post | None = None) -> int:
    """Copy what has no copy yet; returns how many. MirrorError at the first refusal, the rest waits for next time.

    An entry is marked only after the service took it. When the mark is lost, the next run sends the same text again
    and the service answers that it has it, which counts as copied.
    """
    post = post or _post
    done = 0
    for entry in journal.unmirrored(person_id, limit):
        body = {"content": memory_text(entry), "tags": list(target.tags), "memory_type": "decision",
                "metadata": {"decision": entry.id, "area": entry.area, "status": entry.status},
                "conversation_id": CONVERSATION}
        _check(_send(post, target, json.dumps(body, ensure_ascii=False).encode("utf-8")))
        journal.mark_mirrored(person_id, entry.id)
        done += 1
    return done


class MirrorScheduler:
    """The clock of `serve`: copies the owner's entries. A refusal is logged once until it changes or ends."""

    def __init__(self, state_dir: Path, target: Target, clock: Callable[[], float] = time.time,
                 post: Post | None = None) -> None:
        self.state_dir = Path(state_dir)
        self.target = target
        self.clock = clock
        self.post = post
        self._said = ""

    def tick(self) -> int:
        if not (self.state_dir / DB_FILE).is_file():   # nothing written yet; do not create the database for this
            return 0
        try:
            done = mirror_pending(FocusStore(self.state_dir, clock=self.clock).journal, OWNER_ID, self.target,
                                  post=self.post)
        except MirrorError as exc:
            if str(exc) != self._said:
                log.warning("decision journal not copied, will try again: %s", exc)
                self._said = str(exc)
            return 0
        self._said = ""
        return done


def _send(post: Post, target: Target, body: bytes) -> bytes:
    try:
        return post(target, body)
    except (OSError, ValueError) as exc:   # URLError and HTTPError are OSError
        code = getattr(exc, "code", None)
        raise MirrorError(f"memory service: {type(exc).__name__}{f' {code}' if code else ''}") from None


def _check(raw: bytes) -> None:
    """The service answers 200 for a refusal too: only ``success`` or "already there" counts."""
    try:
        answer = json.loads(raw)
    except ValueError:
        raise MirrorError("memory service: the answer is no JSON") from None
    if not isinstance(answer, dict):
        raise MirrorError("memory service: unexpected answer")
    if answer.get("success") is True or str(answer.get("message", "")).startswith("Duplicate content"):
        return
    raise MirrorError("memory service: not stored")


def _post(target: Target, body: bytes) -> bytes:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)
    request = urllib.request.Request(target.url + "/api/memories", data=body, headers={
        "Content-Type": "application/json", "Authorization": f"Bearer {target.token}"})
    with opener.open(request, timeout=TIMEOUT_S) as response:
        return response.read(ANSWER_CAP)
