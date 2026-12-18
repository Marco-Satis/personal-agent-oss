"""C3-02: the shared live stream of the web app (web/src/lib/live.js), tested with Node's own test runner.

The app has no frontend test setup of its own; `node --test` ships with Node and needs no packages. The test is
skipped when Node is missing, so a plain `pytest` run on a machine without Node stays green.
"""

import shutil
import subprocess
from pathlib import Path

import pytest

WEB = Path(__file__).resolve().parent.parent / "web"
NODE = shutil.which("node")


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_live_js_node_tests_pass():
    result = subprocess.run(  # noqa: S603 - fixed argument list, no shell
        [NODE, "--test", str(WEB / "tests" / "live.test.mjs")],
        cwd=WEB, capture_output=True, text=True, timeout=120, check=False,
    )
    assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-1000:]
    assert "# fail 0" in result.stdout or "ℹ fail 0" in result.stdout
