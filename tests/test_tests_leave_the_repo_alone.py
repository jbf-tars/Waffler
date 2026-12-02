"""Running the tests leaves the repository as it was: a picture or file a test
makes goes in its tmp_path.

tests/test_tray_icon.py saved its renders over eight tracked pictures in
tests/ (and only when run from the repository's folder), so every run of the
suite left six of them changed (seen on Windows, 2 Dec 2026).
"""
import ast
from pathlib import Path

TESTS = Path(__file__).resolve().parent
_IN_THE_REPO = ("tests/", "src/", "ui/", "docs/", "scripts/", "installer/", "mac/")
_WRITERS = {"save", "savefig", "write_text", "write_bytes"}


def _literal(node):
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _writes_into_the_repo(node) -> bool:
    """A call that writes to a path written out as a string inside the
    repository: `img.save("tests/x.png")`, `open("tests/x", "w")`."""
    if not (isinstance(node, ast.Call) and node.args):
        return False
    path = _literal(node.args[0])
    if path is None or not path.replace("\\", "/").startswith(_IN_THE_REPO):
        return False
    func = node.func
    name = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""
    if name in _WRITERS:
        return True
    if name == "open":
        mode = node.args[1] if len(node.args) > 1 else next(
            (k.value for k in node.keywords if k.arg == "mode"), None)
        return any(c in (_literal(mode) or "") for c in "wax+")
    return False


def test_the_check_finds_a_write_into_the_repository():
    tree = ast.parse('img.save("tests/x.png")\nopen("tests/y.txt", "w")\nopen("tests/z.txt")\n'
                     'img.save(tmp_path / "x.png")')
    assert [n.lineno for n in ast.walk(tree) if _writes_into_the_repo(n)] == [1, 2]


def test_no_test_writes_into_the_repository():
    found = [f"{path.name}:{node.lineno}"
             for path in sorted(TESTS.glob("test_*.py"))
             for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
             if _writes_into_the_repo(node)]
    assert not found, "write to tmp_path instead: " + ", ".join(found)
