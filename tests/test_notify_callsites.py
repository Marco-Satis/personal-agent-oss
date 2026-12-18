"""Call-site rule for the notifier (review ML-A, 17.12.2026).

`Notifier.send_now` answers whether a channel took the message. A caller that drops the answer cannot tell a
delivered message from a lost one: it marks the work as done and never tries again. So every call either uses
the answer (assignment, `if`, `return`, argument) or says on its line why it does not:
`# notify: fire-and-forget (<reason>)`.
"""

from __future__ import annotations

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src" / "personal_agent"
MARK = "# notify: fire-and-forget ("


def _discarded_send_now(source: str) -> list[int]:
    """Line numbers of `x.send_now(...)` statements whose result is thrown away."""
    lines = source.splitlines()
    found = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Expr):
            continue
        call = node.value
        if isinstance(call, ast.Await):
            call = call.value
        if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute) and call.func.attr == "send_now"):
            continue
        span = lines[node.lineno - 1:(node.end_lineno or node.lineno)]
        if not any(MARK in line for line in span):
            found.append(node.lineno)
    return found


def test_the_checker_flags_a_dropped_answer_and_accepts_the_other_forms():
    dropped = "def f(n):\n    n.send_now('info', build)\n"
    assert _discarded_send_now(dropped) == [2]
    marked = "def f(n):\n    n.send_now('info', build)  # notify: fire-and-forget (best effort hint)\n"
    assert _discarded_send_now(marked) == []
    used = (
        "def f(n):\n"
        "    ok = n.send_now('info', build)\n"
        "    if n.send_now('info', build):\n"
        "        return n.send_now('info', build)\n"
    )
    assert _discarded_send_now(used) == []


def test_no_call_site_drops_the_answer_of_send_now():
    checked = 0
    problems = []
    for path in sorted(SRC.rglob("*.py")):
        if "dist" in path.parts:
            continue
        source = path.read_text(encoding="utf-8")
        if "send_now" not in source:
            continue
        checked += 1
        problems += [f"{path.relative_to(SRC)}:{line}" for line in _discarded_send_now(source)]
    assert checked >= 4  # notify.py, brief.py, mailpoll.py, rhythm.py, spend.py, watch.py: the rule really looked
    assert not problems, (
        "send_now answer dropped (use it, or add '# notify: fire-and-forget (<reason>)'): " + ", ".join(problems)
    )
