"""Pressing record opens the microphone and the computer sound at the same
time, and their audio lines up on the meeting's clock.

Found running the real recorder end to end (scripts/e2e_meeting_check.py):
the sources were opened one after the other, so pressing record waited for
the sum of both (up to 8 s each), and the one opened second started its
audio later than the first. Each source's sample 0 was taken as the same
moment, so everything "Them" said was placed earlier than it was said, by
however long the second helper took to open (0.3 s measured with the
stand-in helpers; a real Screen Recording helper can take longer). A quick
"Yes" could then sit above the question it answered."""
import threading
import time

import numpy as np

from _meeting_fakes import isolate
from meetings.audioproc import RATE
from meetings.service import Service
from meetings.store import Store
from meetings.recorder import Source


class Clocked(Source):
    """Opens in `delay` seconds, then gives what a device would have heard
    since it opened: one sample per 1/RATE s of wall time."""

    def __init__(self, name, delay):
        self.name, self.delay, self.problem = name, delay, ""
        self.opened_at = None
        self.given = 0

    def start(self):
        time.sleep(self.delay)
        self.opened_at = time.monotonic()

    def stop(self):
        pass

    def pull(self):
        due = int((time.monotonic() - self.opened_at) * RATE)
        n, self.given = due - self.given, due
        return np.full(n, 0.01, dtype=np.float32)


def _svc(monkeypatch, sources):
    isolate(monkeypatch)
    store = Store()
    store.set_settings({"auto_enhance": False})
    return Service(store=store, source_factory=lambda s: sources,
                   transcribe_backend=lambda *a: [])


def test_pressing_record_waits_for_the_slowest_source_not_the_sum(monkeypatch):
    svc = _svc(monkeypatch, [Clocked("mic", 0.6), Clocked("system", 0.6)])
    t = time.monotonic()
    svc.start_recording()
    took = time.monotonic() - t
    svc.stop_recording()
    assert took < 1.0, f"record took {took:.2f}s to start; the sources were opened one after the other"


def test_a_source_that_opens_later_is_placed_later_on_the_clock(monkeypatch):
    mic, system = Clocked("mic", 0.1), Clocked("system", 0.9)
    svc = _svc(monkeypatch, [mic, system])
    svc.start_recording()
    time.sleep(0.5)
    rec = svc.recorder
    with threading.Lock():
        rec._collect()
    gap = system.opened_at - mic.opened_at
    b = rec._buffers
    behind = (len(b["mic"]) - len(b["system"])) / RATE
    svc.stop_recording()
    assert gap > 0.3, gap
    # Both buffers measure the same stretch of time from the first open: the
    # later source starts with silence for the time it was not yet open.
    assert abs(behind) < 0.1, f"system audio is {behind:.2f}s out of step with the microphone"
