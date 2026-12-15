"""L1-9: the browser end-to-end run (web/e2e/run.mjs) as an opt-in test: PA_E2E=1 starts it, otherwise it skips.

The run needs playwright-core and a Chromium that are not dependencies of this repository (see README, Development).
It starts the real web listener on loopback with a temporary state folder; nothing here touches a live instance.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.skipif(os.environ.get("PA_E2E") != "1", reason="browser end-to-end run: set PA_E2E=1")
@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_browser_end_to_end_against_the_real_listener():
    done = subprocess.run(["node", str(ROOT / "web" / "e2e" / "run.mjs")], cwd=ROOT, capture_output=True, text=True,
                          timeout=600)
    output = done.stdout + done.stderr
    if done.returncode == 0 and "E2E SKIP" in output:
        pytest.skip(output.strip().splitlines()[-1])
    assert done.returncode == 0, output[-3000:]
    assert "E2E OK" in output
