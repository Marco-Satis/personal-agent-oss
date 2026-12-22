"""Shared test setup."""

import os

import pytest

from personal_agent import watch


@pytest.fixture(autouse=True)
def no_settings_of_the_host(monkeypatch):
    """The settings of an instance on this machine (PA_*) must not reach a test; it sets what it needs itself.

    PA_E2E* stays: these variables switch and steer the browser tests from outside.
    """
    for name in list(os.environ):
        if name.startswith("PA_") and not name.startswith("PA_E2E"):
            monkeypatch.delenv(name)


@pytest.fixture(autouse=True)
def fresh_thread_marks(monkeypatch):
    """Every test starts without the process-wide marks of the background loops.

    `watch.tick_mark` keeps its marks in a module dictionary. A test that runs a real loop
    would otherwise leave a mark with the real clock behind, and a later test that checks
    the watcher against a made-up `now` would see a thread that "stopped" years ago.
    """
    monkeypatch.setattr(watch, "_TICKS", {})


@pytest.fixture(autouse=True)
def private_default_state(monkeypatch, tmp_path):
    """A test that builds a Config without PA_STATE_DIR must not touch the real state folder.

    The default state folder follows XDG_STATE_HOME. `Notifier.from_config` keeps its delivery
    counters there (ML-C), so a test run would otherwise add its numbers to the production file.
    """
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg-state"))


@pytest.fixture(autouse=True)
def roomy_disk(monkeypatch):
    """The watcher measures the real volume (O-07); a full runner must not fail tests that ask about other findings.

    Tests of the disk finding itself replace `watch._disk_usage` again.
    """
    monkeypatch.setattr(watch, "_disk_usage", lambda path: (1000 << 30, 100 << 30, 900 << 30))
