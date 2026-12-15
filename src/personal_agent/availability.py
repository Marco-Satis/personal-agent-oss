"""The working plan file state_dir/availability.json (steward V2): the only I/O around steward.py.

Private (0600), size capped, atomic writes (statefiles). A missing file means the default plan without a
remark; a broken one (not JSON, wrong version, unknown key, wrong type, too large) means the default plan
plus the hint "invalid" and is never an error.
"""

from __future__ import annotations

from pathlib import Path

from .statefiles import file_lock, read_private_json, write_private_json
from .steward import Availability, availability_to_json, parse_availability

FILE = "availability.json"
MAX_BYTES = 32768
INVALID = "invalid"


def load(state_dir: Path | str) -> tuple[Availability, str | None]:
    """(availability, hint): hint is None for a good or missing file, INVALID for one that was refused."""
    directory = Path(state_dir)
    data = read_private_json(directory, FILE, MAX_BYTES, 1)
    if data is None:
        return Availability(), (INVALID if (directory / FILE).is_symlink() or (directory / FILE).exists() else None)
    try:
        return parse_availability(data), None
    except (ValueError, KeyError, TypeError):
        return Availability(), INVALID


def save(state_dir: Path | str, availability: Availability) -> bool:
    return write_private_json(Path(state_dir), FILE, availability_to_json(availability), prefix=".availability-")


def update(state_dir: Path | str, change) -> Availability:
    """Read, change (a function Availability -> Availability) and write under one lock; raises OSError on failure.

    A broken file is replaced by the default plus the change, so the person can repair it with /zeit.
    """
    directory = Path(state_dir)
    with file_lock(directory / FILE):
        current, _ = load(directory)
        new = change(current)
        if not save(directory, new):
            raise OSError("availability.json not written")
        return new
