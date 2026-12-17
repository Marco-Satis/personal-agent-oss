"""persist_or_warn: a failed state write is loud, and no code drops write_private_json's result silently."""

from __future__ import annotations

import ast
import logging
import os
from pathlib import Path

import pytest

from personal_agent import statefiles
from personal_agent.statefiles import persist_or_warn, read_private_json

SRC = Path(__file__).resolve().parent.parent / "src" / "personal_agent"


def test_persist_or_warn_writes_and_returns_true(tmp_path):
    assert persist_or_warn(tmp_path, "x.json", {"version": 1, "a": 1}, what="test state") is True
    assert read_private_json(tmp_path, "x.json", 1024, 1) == {"version": 1, "a": 1}
    assert (os.stat(tmp_path / "x.json").st_mode & 0o777) == 0o600


def test_persist_or_warn_logs_error_with_consequence_when_write_fails(tmp_path, caplog):
    missing = tmp_path / "does-not-exist"
    with caplog.at_level(logging.ERROR, logger=statefiles.log.name):
        assert persist_or_warn(missing, "x.json", {"version": 1}, what="PIN lock is memory-only") is False
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1
    assert "PIN lock is memory-only" in errors[0].getMessage()
    assert "x.json" in errors[0].getMessage()


def test_persist_or_warn_never_logs_the_payload(tmp_path, caplog):
    marker = "payload-marker-4711"
    with caplog.at_level(logging.DEBUG, logger=statefiles.log.name):
        persist_or_warn(tmp_path / "gone", "x.json", {"version": 1, "k": marker}, what="test state")
    assert marker not in caplog.text


def _dropped_writes(root: Path = SRC) -> list[str]:
    """Every `write_private_json(...)` used as a bare statement (result dropped) under root."""
    found: list[str] = []
    for path in sorted(root.rglob("*.py")):
        if path.name == "statefiles.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)):
                continue
            func = node.value.func
            name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""
            if name == "write_private_json":
                found.append(f"{path.name}:{node.lineno}")
    return found


def test_scan_sees_the_sources():
    # a scan that sees no module proves nothing
    assert len(list(SRC.rglob("*.py"))) > 50


def test_no_write_private_json_result_is_dropped():
    dropped = _dropped_writes()
    assert dropped == [], (
        "write_private_json returns False on a failed write; use persist_or_warn(..., what=...) "
        "or evaluate the result: " + ", ".join(dropped))


def test_the_scan_catches_a_dropped_result(tmp_path):
    (tmp_path / "bad.py").write_text(
        "from x import write_private_json\n\ndef f(d):\n    write_private_json(d, 'a', {})\n", encoding="utf-8")
    (tmp_path / "ok.py").write_text(
        "from x import write_private_json\n\ndef f(d):\n    return write_private_json(d, 'a', {})\n"
        "\ndef g(d):\n    if not write_private_json(d, 'a', {}):\n        raise OSError\n", encoding="utf-8")
    assert _dropped_writes(tmp_path) == ["bad.py:4"]


@pytest.mark.parametrize("module, needle", [
    ("remote.py", "PIN lock"),
    ("router.py", "safety stop"),
])
def test_security_state_uses_persist_or_warn(module, needle):
    text = (SRC / module).read_text(encoding="utf-8")
    assert "persist_or_warn(" in text and needle in text
