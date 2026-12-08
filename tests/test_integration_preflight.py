"""The check before a meeting never opens microphones in a meeting.

Found by the integration check of one-app (8 Dec 2026). A meeting starting
makes a running check give way (preflight.yield_to_meeting, called by
meetings_ctl.before_recording just before the recorder opens its sources),
and a check refuses to start while a meeting records. But a recording says
it records only once all its sources are open, which takes a moment and can
take seconds (each capture helper starting). A check started in that moment
passed both guards: it opened the meeting's microphone helper a second time
and up to two other microphones while the meeting began (its sound was
still held back: it looks again just before playing). Now a meeting
starting closes that gap: no check starts for a while after one has begun
to start, and the two steps never interleave.
"""
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

import preflight as pf  # noqa: E402
from test_preflight import Mic, make, voice, _no_real_devices_or_network, _quick  # noqa: E402,F401
from _meeting_fakes import wait_for  # noqa: E402


def test_no_check_starts_while_a_meeting_is_starting(monkeypatch):
    w = make(monkeypatch)                      # the recorder is still opening its sources: not "recording" yet
    pf.yield_to_meeting(wait_s=0.1)            # meetings_ctl.before_recording: a meeting is starting
    out = pf.start(w.deps)
    assert out["ok"] is False and out["error"] == pf.BUSY_MEETING
    assert not w.mic.started and w.made == {}, "a microphone was opened as the meeting began"


def test_a_check_can_start_again_once_that_moment_has_passed(monkeypatch):
    w = make(monkeypatch)
    pf.yield_to_meeting(wait_s=0.1)
    monkeypatch.setattr(pf, "_meeting_at", pf._meeting_at - pf.MEETING_START_S - 1)
    out = pf.start(w.deps)
    assert out.get("ok") is not False, out
    assert wait_for(lambda: pf._current.phase != "running", timeout=20)


def test_a_meeting_that_failed_to_start_never_holds_a_check_back(monkeypatch):
    """No microphone could be opened, say: the person may well want the check
    then, to find out why."""
    w = make(monkeypatch)
    pf.yield_to_meeting(wait_s=0.1)
    pf.meeting_start_over()                    # meetings_ctl.after_recording_start: it did not start
    out = pf.start(w.deps)
    assert out.get("ok") is not False, out
    assert wait_for(lambda: pf._current.phase != "running", timeout=20)


def test_every_way_a_meeting_starts_ends_the_moment_started_or_not(monkeypatch):
    import meetings_bridge
    import meetings_ctl
    src = Path(meetings_bridge.__file__).read_text()
    route = src[src.index('if seg == ["record", "start"]'):src.index('if seg == ["record", "stop"]')]
    assert route.index('"before_recording"') < route.index("svc.start_recording(") < route.index(
        '"after_recording_start"'), "the page's record button"
    calls = []
    monkeypatch.setattr(pf, "yield_to_meeting", lambda *a, **k: calls.append("starting"))
    monkeypatch.setattr(pf, "meeting_start_over", lambda: calls.append("over"))

    class Svc:
        store = None

        def state(self):
            return {"recording": False}

        def start_recording(self, **k):
            calls.append("start")
            raise RuntimeError("No audio input could be opened. Check your microphone.")
    c = meetings_ctl.MeetingsController.__new__(meetings_ctl.MeetingsController)
    monkeypatch.setattr(c, "_engine_or_reason", lambda: (Svc(), ""), raising=False)
    monkeypatch.setattr(c, "_log", lambda *a: None, raising=False)
    monkeypatch.setattr(c, "state", lambda: {}, raising=False)
    import types
    monkeypatch.setitem(sys.modules, "meetings.note_templates", types.SimpleNamespace(default_id=lambda s: "general"))
    out = c.start()
    assert out["ok"] is False and calls == ["starting", "start", "over"], calls


def test_a_check_and_a_meeting_starting_at_once_never_both_go_on(monkeypatch):
    """Started together, either the check gives way or it never starts."""
    gate = threading.Event()
    w = make(monkeypatch, mic=Mic(voice(), hang=gate))
    for _ in range(20):
        monkeypatch.setattr(pf, "_current", None)
        monkeypatch.setattr(pf, "_meeting_at", 0.0)
        go = threading.Barrier(2)
        out = {}

        def check():
            go.wait()
            out["check"] = pf.start(w.deps)

        def meeting():
            go.wait()
            pf.yield_to_meeting(wait_s=0.05)
        threads = [threading.Thread(target=check), threading.Thread(target=meeting)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(5)
        current = pf._current
        if out["check"].get("ok") is not False:
            assert current is not None and current._cancel.is_set(), "a check went on as the meeting began"
    gate.set()
