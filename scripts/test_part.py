"""The test files of one part of the suite, for running it in parts at once.

    python -m pytest $(python scripts/test_part.py 1 4) -q      # the first of 4

Every tests/test_*.py is in exactly one part (tests/test_test_part.py), but for
the live scripts tests/conftest.py keeps out (`collect_ignore`): they want real
keys, and some versions of pytest collect a file named to them all the same. The
files are dealt out biggest first, each to the part with least so far, by how
many tests they define: no list to keep up when a test file is added."""
import ast
import re
import sys
from pathlib import Path

TESTS = Path(__file__).resolve().parent.parent / "tests"


def kept_out() -> set[str]:
    """conftest.py's `collect_ignore`, read without running it."""
    for node in ast.parse((TESTS / "conftest.py").read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == "collect_ignore":
            return set(ast.literal_eval(node.value))
    raise SystemExit("tests/conftest.py has no collect_ignore")


def parts(n: int) -> list[list[str]]:
    weights, out_of_it = {}, kept_out()
    for f in TESTS.glob("test_*.py"):
        if f.name in out_of_it:
            continue
        text = f.read_text(encoding="utf-8")
        weights[f"tests/{f.name}"] = 3 + len(re.findall(r"^\s*(?:async )?def test_", text, re.M))
    out, totals = [[] for _ in range(n)], [0] * n
    for name, weight in sorted(weights.items(), key=lambda x: (-x[1], x[0])):
        i = totals.index(min(totals))
        out[i].append(name)
        totals[i] += weight
    return [sorted(p) for p in out]


if __name__ == "__main__":
    part, of = int(sys.argv[1]), int(sys.argv[2])
    if not 1 <= part <= of:
        raise SystemExit(f"part {part} of {of}?")
    print(" ".join(parts(of)[part - 1]))
