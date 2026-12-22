"""The suite in parts (scripts/test_part.py, used by .github/workflows/ci.yml):
together the parts are every test file but the live scripts, each once, and CI
runs every part."""
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import test_part  # noqa: E402


@pytest.mark.parametrize("n", [1, 2, 4, 7])
def test_every_test_file_is_in_exactly_one_part(n):
    parts = test_part.parts(n)
    named = [f for p in parts for f in p]
    assert len(parts) == n and all(parts)
    live = {"test_e2e_real.py", "test_model_bakeoff.py"}
    assert test_part.kept_out() == live, "a script kept out of the suite: is that meant?"
    assert sorted(named) == sorted(f"tests/{f.name}" for f in (ROOT / "tests").glob("test_*.py") if f.name not in live)


def test_ci_runs_every_part_on_both_systems():
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    asked = re.findall(r"scripts/test_part\.py \$\{\{ matrix\.part \}\} (\d+)", ci)
    listed = re.findall(r"^\s+part: \[([\d, ]+)\]", ci, re.M)
    assert len(asked) == len(listed) == 2, "one for macOS, one for Windows"
    for n, parts in zip(asked, listed):
        assert [int(p) for p in parts.split(",")] == list(range(1, int(n) + 1))
    assert ci.count("fail-fast: false") == 2, "a failure in one part does not hide the others'"
