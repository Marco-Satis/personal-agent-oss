"""The settings of an instance on the machine that runs the tests must not reach them (conftest.py)."""

import os
import subprocess
import sys
from pathlib import Path


def test_no_setting_of_the_host_is_visible():
    left = {name for name in os.environ if name.startswith("PA_") and not name.startswith("PA_E2E")}
    assert left == set()
    if "HOST_ENVIRONMENT_CHILD" in os.environ:  # started by the test below
        assert os.environ.get("PA_E2E_DARK") == "1"


def test_settings_of_the_host_are_dropped_and_the_browser_switches_stay():
    env = {**os.environ, "PA_STATE_DIR": "/nonexistent/live", "PA_WEB": "on", "PA_E2E_DARK": "1",
           "HOST_ENVIRONMENT_CHILD": "1"}
    done = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                           f"{Path(__file__).resolve()}::test_no_setting_of_the_host_is_visible"],
                          env=env, cwd=Path(__file__).resolve().parent.parent, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stdout + done.stderr
