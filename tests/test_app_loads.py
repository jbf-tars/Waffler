"""app.py loads without an error.

No other test loaded app.py, so a line at the top level that used a name
defined further down (three of them used _log_to_file) stopped Waffler from
starting at all while every test still passed. This loads app.py in a
process of its own, with a throwaway data folder and no provider keys.
Loading opens no window: main() only runs when app.py is the program started.
"""

import ast
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_KEY_VARS = ("GROQ_API_KEY", "OPENAI_API_KEY", "CEREBRAS_API_KEY", "ANTHROPIC_API_KEY")


def test_top_level_lines_use_no_function_before_it_is_defined():
    tree = ast.parse((ROOT / "app.py").read_text(encoding="utf-8"))
    defined_at = {n.name: n.lineno for n in tree.body
                  if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))}

    def loads(node):
        # Names read when this statement RUNS: bodies of nested functions and
        # lambdas run later, so they are not walked.
        stack = [node]
        while stack:
            cur = stack.pop()
            if isinstance(cur, ast.Name) and isinstance(cur.ctx, ast.Load):
                yield cur
            for child in ast.iter_child_nodes(cur):
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                    continue
                stack.append(child)

    early = []
    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        for name in loads(stmt):
            line = defined_at.get(name.id)
            if line is not None and line > name.lineno:
                early.append(f"app.py:{name.lineno}: {name.id} is used here but defined at line {line}")
    assert not early, "\n".join(early)


def test_app_loads_in_its_own_process(tmp_path):
    env = {k: v for k, v in os.environ.items() if k not in _KEY_VARS}
    env["WAFFLER_DATA_DIR"] = str(tmp_path / "data")
    env["PYTHONPATH"] = str(ROOT / "src")
    env["PYTHONIOENCODING"] = "utf-8"
    done = subprocess.run(
        [sys.executable, "-c", "import app; print('app loaded')"],
        cwd=str(ROOT), env=env, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=180,
    )
    out = (done.stdout or "") + (done.stderr or "")
    assert done.returncode == 0 and "app loaded" in out, out[-3000:]


def test_load_check_flag_answers_and_exits_without_starting(tmp_path):
    """`app.py --load-check` is what scripts/check_built_app.py asks a built
    app: it must load everything, say so, and exit 0 without calling main()."""
    env = {k: v for k, v in os.environ.items() if k not in _KEY_VARS}
    env["WAFFLER_DATA_DIR"] = str(tmp_path / "data")
    env["PYTHONPATH"] = str(ROOT / "src")
    env["PYTHONIOENCODING"] = "utf-8"
    done = subprocess.run([sys.executable, str(ROOT / "app.py"), "--load-check"],
                          cwd=str(ROOT), env=env, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=180)
    out = (done.stdout or "") + (done.stderr or "")
    assert done.returncode == 0 and '{"loaded": true}' in out, out[-3000:]
    assert "Window closed." not in out          # main() never ran


def test_built_app_check_asks_for_the_load_check():
    text = (ROOT / "scripts" / "check_built_app.py").read_text(encoding="utf-8")
    assert '"--load-check"' in text


def test_built_app_check_reports_a_hung_build_instead_of_raising():
    """On Windows a build that fails while loading shows an error box and waits;
    the check must stop it and fail, not end in a TimeoutExpired traceback."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("check_built_app", ROOT / "scripts" / "check_built_app.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    slow = [sys.executable, "-c", "import time; time.sleep(30)"]
    for text in (False, True):
        done = mod.run(slow, timeout=1, capture_output=True, text=text)
        assert done.returncode is None
        err = done.stderr if text else done.stderr.decode("utf-8")
        assert "no answer within 1 s" in err
