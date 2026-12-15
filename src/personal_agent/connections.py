"""Connections as swappable building blocks (M1/B1, MB630).

The connections page shows one state block per kind of connection (mail today; calendar, an accounting
connector or others later). A kind is one entry in this registry: a name, the permission that may see it and a
function that returns its state. The web listener asks the registry and knows no kind by name, so a new kind
is one `register(...)` call in its own module, without a change to the core, the routes or the roles.

The contract for a view function, which every kind must keep:
- it gets the configuration of ITS instance and the web server object, so two instances never share a block;
- it returns plain data: names, fixed state words and times, never a password, a token, an address or a path;
- it only reads: writing or removing a connection is deliberately not part of this registry (a secret must
  never pass through the web process; see the report of L1-6 part 2).

Nothing here is built for a kind that does not exist yet (no calendar or accounting logic).
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Callable

log = logging.getLogger(__name__)

KIND_RE = re.compile(r"[a-z][a-z0-9_]{0,23}")


@dataclass(frozen=True)
class Connection:
    kind: str                                  # key of the block in the answer, e.g. "mail"
    permission: str                            # roles.allowed(role, permission) must hold to see it
    view: Callable[[object, object], dict]     # (config, web) -> state block (see the contract above)


_REGISTRY: dict[str, Connection] = {}


def register(connection: Connection) -> Connection:
    """Add a kind. A bad name or a second entry for the same kind is a programming error (ValueError)."""
    if not KIND_RE.fullmatch(connection.kind):
        raise ValueError("a connection kind is 1-24 chars of a-z, 0-9 and _, starting with a letter")
    if connection.kind in _REGISTRY:
        raise ValueError(f"connection kind {connection.kind!r} is already registered")
    _REGISTRY[connection.kind] = connection
    return connection


def kinds() -> tuple[str, ...]:
    return tuple(_REGISTRY)


def view(kind: str, config, web, can: Callable[[str], bool]) -> dict | None:  # noqa: ANN001 - Config, web server
    """The state block of one kind, or None when the role may not see it (or the kind is unknown).

    A view that raises never takes the page down: the block says the kind is configured but not available."""
    connection = _REGISTRY.get(kind)
    if connection is None or not can(connection.permission):
        return None
    try:
        return connection.view(config, web)
    except Exception as exc:  # noqa: BLE001 - a broken connection state never breaks the system page
        log.warning("connection state %s unavailable: %s", kind, type(exc).__name__)
        return {"configured": True, "available": False}


def collect(config, web, can: Callable[[str], bool]) -> dict[str, dict]:  # noqa: ANN001
    """All blocks the role may see, by kind."""
    out: dict[str, dict] = {}
    for kind in _REGISTRY:
        block = view(kind, config, web, can)
        if block is not None:
            out[kind] = block
    return out


def _mail_view(config, web) -> dict:  # noqa: ANN001
    """Mail: names, state words and times of the accounts (MailService.connection_view)."""
    service = web.mail_service(config) if "mail" in config.modules else None
    if service is None:
        return {"configured": False, "available": False, "poll": False, "accounts": []}
    try:
        return service.connection_view()
    except Exception as exc:  # noqa: BLE001 - a broken mail state never takes the system page down
        log.warning("mail state unavailable: %s", type(exc).__name__)
        return {"configured": True, "available": False, "poll": False, "accounts": []}


register(Connection("mail", "mail.read", _mail_view))
