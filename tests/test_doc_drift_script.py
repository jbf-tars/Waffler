"""scripts/check_doc_drift.py runs where the console is not UTF-8.

Its result line starts with a tick or a cross. On a Windows console (cp1252)
printing either raised UnicodeEncodeError, so the guard ended in a traceback
there, exit code 1, whatever it had found.
"""

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_the_guard_reports_on_a_cp1252_console():
    env = dict(os.environ, PYTHONIOENCODING="cp1252")
    env.pop("PYTHONUTF8", None)
    done = subprocess.run([sys.executable, str(ROOT / "scripts" / "check_doc_drift.py")],
                          cwd=str(ROOT), env=env, capture_output=True, timeout=300)
    out = done.stdout.decode("cp1252", "replace") + done.stderr.decode("cp1252", "replace")
    assert "UnicodeEncodeError" not in out, out[-1500:]
    assert "Doc-drift guard" in out
    assert done.returncode == 0, out[-1500:]
