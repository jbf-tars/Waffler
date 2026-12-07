"""app.py can be imported, and nothing in it uses a name that does not exist.

No other test imports app.py, so a mistake in what it does at import (the
order of its module-level lines, a name used before it is made) was invisible
to the whole suite while the app could not start at all: `_safe_stop` was built
at module level from `_log_to_file`, which is defined 4,500 lines further down,
so `python app.py` ended in NameError before main().

Two checks:

  * pyflakes over app.py and src/ finds no "undefined name". The same gate CI
    runs (.github/workflows/ci.yml), here so it also runs on a developer's
    machine.
  * app.py is imported in a process of its own, with a temporary data folder
    and no provider keys. Importing it opens no window and starts no
    recording: main() only runs under `if __name__ == "__main__"`.
"""

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

# Names that only exist on the other platform. CI's macOS job leaves the same
# three out (.github/workflows/ci.yml).
_OTHER_PLATFORM = ("overlay_process_windows", "windows_hotkey", "wintypes")

_KEY_VARS = ("GROQ_API_KEY", "OPENAI_API_KEY", "CEREBRAS_API_KEY", "ANTHROPIC_API_KEY")


def _checked_files():
    files = [ROOT / "app.py"]
    files += sorted((ROOT / "src").glob("*.py"))
    files += sorted((ROOT / "src" / "meetings").glob("*.py"))
    return files


def test_no_undefined_names_in_app_or_src():
    pytest.importorskip("pyflakes")
    from pyflakes import api as flakes_api
    from pyflakes import messages
    from pyflakes import reporter as flakes_reporter

    class Collect(flakes_reporter.Reporter):
        def __init__(self):
            self.found = []
            self.errors = []

        def unexpectedError(self, filename, msg):
            self.errors.append(f"{filename}: {msg}")

        def syntaxError(self, filename, msg, lineno, offset, text):
            self.errors.append(f"{filename}:{lineno}: {msg}")

        def flake(self, message):
            if isinstance(message, messages.UndefinedName):
                self.found.append(message)

    files = _checked_files()
    assert len(files) > 50, "the list of files to check came out nearly empty"

    collect = Collect()
    for path in files:
        flakes_api.checkPath(str(path), collect)

    undefined = [f"{Path(m.filename).relative_to(ROOT).as_posix()}:{m.lineno}: {m}"
                 for m in collect.found]
    if sys.platform != "win32":
        undefined = [line for line in undefined
                     if not any(name in line for name in _OTHER_PLATFORM)]

    assert not collect.errors, "\n".join(collect.errors)
    assert not undefined, "undefined names (a NameError when that line runs):\n" + "\n".join(undefined)


def _missing_module(out):
    """The module a ModuleNotFoundError in `out` names, or None."""
    found = re.findall(r"ModuleNotFoundError: No module named '([^']+)'", out)
    return found[-1] if found else None


def _is_our_module(name):
    """True when `name` is a file or package of this repository."""
    top = name.split(".")[0]
    return any((base / (top + ".py")).is_file() or (base / top).is_dir()
               for base in (ROOT, ROOT / "src"))


def _may_skip(out, environ):
    """A failed import may be skipped only for a library that is not installed.

    Never on CI, where every library is installed, and never when the module
    that is missing is one of the repository's own: a src file that was
    renamed or removed while app.py still imports it is a startup failure.
    """
    missing = _missing_module(out)
    if missing is None or environ.get("CI"):
        return False
    return not _is_our_module(missing)


def test_missing_library_may_be_skipped_off_ci():
    out = "Traceback ...\nModuleNotFoundError: No module named 'webview'\n"
    assert _may_skip(out, {}) is True


def test_missing_library_is_a_failure_on_ci():
    out = "Traceback ...\nModuleNotFoundError: No module named 'webview'\n"
    assert _may_skip(out, {"CI": "true"}) is False


def test_missing_repo_module_is_never_skipped():
    for name in ("config", "meetings.paths", "meetings", "app"):
        out = f"Traceback ...\nModuleNotFoundError: No module named '{name}'\n"
        assert _may_skip(out, {}) is False, name


def test_other_errors_are_never_skipped():
    assert _may_skip("NameError: name '_log_to_file' is not defined", {}) is False


def test_app_module_imports(tmp_path):
    env = {k: v for k, v in os.environ.items() if k not in _KEY_VARS}
    env["WAFFLER_DATA_DIR"] = str(tmp_path / "data")
    env["PYTHONPATH"] = str(ROOT / "src")
    env["PYTHONIOENCODING"] = "utf-8"

    done = subprocess.run(
        [sys.executable, "-c", "import app; print('app imported')"],
        cwd=str(ROOT), env=env, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=180,
    )
    out = (done.stdout or "") + (done.stderr or "")

    if done.returncode != 0 and _may_skip(out, os.environ):
        # A library the app needs is not installed here (a machine with only
        # the test tools). That is not what this test is about.
        pytest.skip("app.py's libraries are not all installed: " + out.strip().splitlines()[-1])

    assert done.returncode == 0, "importing app.py failed:\n" + out[-3000:]
    assert "app imported" in done.stdout
