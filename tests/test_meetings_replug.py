"""A microphone unplugged mid-meeting and plugged back in.

Found by the soak run (scripts/soak_meetings.py, Dec 2026): a source that
stayed gone was tried again at 1, 2, 5, 10 and then every 30 seconds, so a
microphone plugged back in could wait half a minute more before "Me" was
recorded again (17 s of the meeting lost after it was back, in the run).
Now the longest wait is 10 seconds, and a change in the computer's list of
microphones (src/audio_device_monitor.py, every 2 s) tries a lost source at
once.
"""
import numpy as np

from _meeting_fakes import FastSource, isolate, wait_for
from meetings import recorder as rec
from meetings.service import Service
from meetings.store import Store

import meetings_ctl


class Unpluggable(FastSource):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.plugged = True

    def pull(self):
        return super().pull() if self.plugged else np.zeros(0, dtype=np.float32)

    def start(self):
        if not self.plugged:
            raise RuntimeError("no device")
        super().start()


def test_the_longest_wait_between_tries_is_ten_seconds():
    assert max(rec.RESTART_AFTER_S) <= 10.0


def test_a_microphone_plugged_back_in_is_tried_at_once(monkeypatch):
    isolate(monkeypatch)
    monkeypatch.setattr(rec, "STALL_S", 0.5)
    monkeypatch.setattr(rec, "RESTART_AFTER_S", (0.2, 30.0))      # a long wait: only the plug-in can end it
    store = Store()
    store.set_settings({"auto_enhance": False})
    mic = Unpluggable("mic", per_pull=0.5)
    system = FastSource("system", per_pull=0.5)
    svc = Service(store=store, source_factory=lambda s: [mic, system],
                  transcribe_backend=lambda a, p, m, l: [{"start": 0.2, "end": 1.0, "text": "Said."}])
    ctl = meetings_ctl.MeetingsController()
    ctl._service = svc
    svc.start_recording()
    try:
        assert wait_for(lambda: mic.given >= 5, timeout=10)
        mic.plugged = False
        assert wait_for(lambda: svc.recorder._down.get("mic", {}).get("tries", 0) >= 2, timeout=10), \
            "tried and failed, now waiting long"
        starts = mic.starts
        mic.plugged = True
        ctl.on_input_devices([{"name": "USB Microphone"}, {"name": "MacBook Pro Microphone"}])
        assert wait_for(lambda: mic.starts > starts, timeout=3), "a change in the list of microphones tries at once"
        assert wait_for(lambda: "mic" not in svc.recorder._down, timeout=5)
    finally:
        svc.stop_recording()


def test_the_same_list_again_tries_nothing():
    ctl = meetings_ctl.MeetingsController()
    called = []

    class Rec:
        def devices_changed(self):
            called.append(1)

    class Svc:
        recorder = Rec()
    ctl._service = Svc()
    ctl.on_input_devices([{"name": "A"}])
    ctl.on_input_devices([{"name": "A"}])
    ctl.on_input_devices([type("Device", (), {"name": "A"})()])     # mic_devices.Device objects too
    assert called == [1]
    ctl.on_input_devices([{"name": "A"}, {"name": "B"}])
    assert called == [1, 1]
