"""The installed mail worker holds only the modules the install script copies: nothing else may be imported."""
from __future__ import annotations

import ast
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "src" / "personal_agent"


def installed_modules():
    script = (ROOT / "scripts" / "install_mail_worker.sh").read_text(encoding="utf-8")
    return re.search(r'^MODULES="([^"]+)"', script, re.MULTILINE).group(1).split()


def test_every_import_of_an_installed_module_is_installed():
    names = {m.removesuffix(".py") for m in installed_modules()}
    for module in installed_modules():
        tree = ast.parse((PACKAGE / module).read_text(encoding="utf-8"))
        for node in ast.walk(tree):  # late imports inside functions too
            if isinstance(node, ast.ImportFrom) and (node.level or (node.module or "").startswith("personal_agent")):
                target = (node.module or "").removeprefix("personal_agent.").split(".")[0]
                assert target in names, f"{module} imports {target}, which the worker install does not copy"


def test_the_installed_copy_reads_a_mail_with_an_iban_and_a_link(tmp_path):
    copy = tmp_path / "personal_agent"
    copy.mkdir()
    for module in installed_modules():
        shutil.copy(PACKAGE / module, copy / module)
    code = (
        "import sys; sys.path.insert(0, sys.argv[1])\n"
        "from personal_agent.mailparse import extract_body\n"
        "raw = b'Content-Type: text/plain\\r\\n\\r\\nIBAN DE89370400440532013000 https://example.org/x TOKEN1234567890abcdef\\r\\n'\n"
        "print(extract_body(raw).text)\n"
    )
    out = subprocess.run([sys.executable, "-I", "-S", "-c", code, str(tmp_path)], capture_output=True, text=True,
                         timeout=30)
    assert out.returncode == 0, out.stderr
    assert "DE89370400440532013000" in out.stdout and "[link: example.org]" in out.stdout and "[code]" in out.stdout
