"""The areas in which the assistant may decide something on its own. The list is empty on purpose.

This is the only such list: code that wants to act without asking goes through ``agent_decisions.begin``, which
refuses every area not named here. Deleting, money, accounts, sending to others, contracts, security and other
people's data never belong on it. An area is added only after the owner has agreed to exactly that area.
"""

from __future__ import annotations

AREAS: frozenset[str] = frozenset()


def is_allowed(area: str) -> bool:
    return area in AREAS
