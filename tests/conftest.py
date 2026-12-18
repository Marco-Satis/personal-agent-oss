"""Shared test setup."""

import pytest

from personal_agent import watch


@pytest.fixture(autouse=True)
def fresh_thread_marks(monkeypatch):
    """Every test starts without the process-wide marks of the background loops.

    `watch.tick_mark` keeps its marks in a module dictionary. A test that runs a real loop
    would otherwise leave a mark with the real clock behind, and a later test that checks
    the watcher against a made-up `now` would see a thread that "stopped" years ago.
    """
    monkeypatch.setattr(watch, "_TICKS", {})
