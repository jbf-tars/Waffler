"""kill -9 for real: Waffler's meetings engine in a process of its own, killed
at a moment that matters, then started again on the same folder. Every
second said before the kill (less the few seconds a kill may cost: the audio
since the last tail) is in the transcript once, at its own time, and the
meeting says it was cut short.

The engine runs with stand-ins (scripts/soak_meetings.py: tones that carry
their own time, a transcriber that reads them back, a notes writer), in a
temporary folder of its own. Only the child processes this test starts are
killed. The whole fault matrix is `python scripts/soak_meetings.py`.
"""
import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("soak_meetings", ROOT / "scripts" / "soak_meetings.py")
soak = importlib.util.module_from_spec(_spec)
sys.modules.setdefault("soak_meetings", soak)          # its dataclasses look themselves up there
_spec.loader.exec_module(soak)


@pytest.fixture
def run(tmp_path):
    folder = tmp_path / "run"
    folder.mkdir()
    return soak.Run(folder, speed=5.0)


def test_killed_while_recording_loses_only_the_last_seconds(run):
    ok, detail = soak.s_kill_early(run)
    assert ok, detail


def test_killed_inside_stop_keeps_the_whole_meeting(run):
    ok, detail = soak.s_kill_stop(run)
    assert ok, detail


def test_killed_between_storing_lines_and_their_commit_writes_nothing_twice(run):
    ok, detail = soak.s_kill_commit(run)
    assert ok, detail
