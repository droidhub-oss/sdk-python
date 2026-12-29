"""The README's Python examples are whole programs, and its error table lists every code the SDK documents."""

from __future__ import annotations

import ast
import importlib.util
import re
import subprocess
import sys
from pathlib import Path
from typing import List, Set, Tuple

import pytest

import droidhub._errors

README = (Path(__file__).parent.parent / "README.md").read_text(encoding="utf-8")


def examples() -> List[Tuple[int, str]]:
    """Each ```python block, with the line it starts on."""
    return [
        (README[: match.start(1)].count("\n") + 1, match.group(1))
        for match in re.finditer(r"^```python\n(.*?)^```$", README, re.M | re.S)
    ]


@pytest.mark.parametrize("line, code", examples(), ids=lambda value: f"line-{value}" if isinstance(value, int) else "")
def test_example_is_a_program(line: int, code: str, tmp_path: Path) -> None:
    tree = ast.parse(code)
    compile(tree, f"README.md:{line}", "exec")  # refuses await outside a function
    runs = [node for node in tree.body if isinstance(node, ast.Expr) and ast.unparse(node) == "asyncio.run(main())"]
    assert runs or "Flask(__name__)" in code, "it does something when it's run"
    if importlib.util.find_spec("ruff") is None:
        pytest.skip("undefined names are checked where ruff is installed")
    file = tmp_path / "example.py"
    file.write_text(code, encoding="utf-8")
    check = [sys.executable, "-m", "ruff", "check", "--isolated", "--select", "F", str(file)]
    result = subprocess.run(check, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout


def test_error_codes_are_documented() -> None:
    source = Path(droidhub._errors.__file__).read_text(encoding="utf-8")
    listed = set(re.findall(r"^#   ([a-z_]+)(?: |$)", source, re.M))
    table = README[README.index("### Errors") : README.index("### Logging")]
    documented: Set[str] = set()
    for row in re.findall(r"^\| (`.*?) \|", table, re.M):
        documented.update(re.findall(r"`([a-z_]+)`", row))
    assert {"member_limit_reached", "publish_failed", "room_paused", "payload_too_large"} <= listed
    assert documented == listed
