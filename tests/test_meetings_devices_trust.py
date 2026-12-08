"""Devices that misbehave as a meeting starts or while it runs.

Found by the trust audit (Dec 2026):
  * a source that failed to open as the meeting started (the microphone
    helper slow to start after a cold boot, a device busy for a moment) was
    left out for the whole meeting: "Me" was missing from every line, with
    one warning at the start that was easy to miss. Now it is tried again,
    as a source lost mid-meeting is, unless it was refused for good (Screen
    Recording not allowed);
  * a microphone that opens and sends only digital silence (muted, or the
    microphone permission taken away: macOS then sends zeros) recorded an
    hour of nothing with no word said. Now the meeting says so while it runs;
  * on Windows, computer sound is the loopback of the output device chosen
    when the meeting started: plugging in headphones moved the sound to
    another device and "Them" went silent for the rest of the meeting. Now a
    change of the default output starts computer sound again on the new one.
"""
import sys
import types

import numpy as np

from _meeting_fakes import FastSource, isolate, wait_for
from meetings import recorder as rec
from meetings.paths import audio_dir
from meetings.service import Service
from meetings.store import Store

RATE = 16000


def _service(monkeypatch, sources):
    isolate(monkeypatch)
    monkeypatch.setattr(rec, "STALL_S", 1.0)
    monkeypatch.setattr(rec, "RESTART_AFTER_S", (0.2, 0.5, 1.0))
    store = Store()
    store.set_settings({"auto_enhance": False})
    svc = Service(store=store, source_factory=lambda s: sources,
                  transcribe_backend=lambda a, p, m, l: [{"start": 0.2, "end": len(a) / RATE - 0.2,
                                                          "text": "Said."}])
    return svc, store


class SlowFirstTime(FastSource):
    """Fails to open the first time (too slow), opens after that."""

    def start(self):
        if not self.starts:
            self.starts += 1
            raise RuntimeError("The microphone took too long to open for the meeting.")
        super().start()


def test_a_microphone_that_failed_to_open_at_the_start_is_tried_again(monkeypatch):
    mic = SlowFirstTime("mic", per_pull=1.0)
    system = FastSource("system", per_pull=1.0)
    svc, store = _service(monkeypatch, [mic, system])
    note = svc.start_recording()
    try:
        assert any("microphone" in w.lower() for w in svc.state()["warnings"]), "said at the start"
        assert wait_for(lambda: mic.starts >= 2, timeout=10), "the microphone is tried again"
        assert wait_for(lambda: mic.given >= 35, timeout=20)
        assert wait_for(lambda: not any("Couldn't open the microphone" in w for w in svc.state()["warnings"]),
                        timeout=5), svc.state()["warnings"]
    finally:
        svc.stop_recording()
    assert wait_for(lambda: store.get_note(note["id"])["status"] == "ready", timeout=20)
    assert any(f.name.endswith("_mic.flac") for f in audio_dir(note["id"]).iterdir()), \
        "the microphone's audio is in the meeting"


class Refused(FastSource):
    def start(self):
        self.starts += 1
        raise RuntimeError("permission: allow Waffler in System Settings → Privacy & Security → "
                           "Screen & System Audio Recording")


def test_computer_sound_refused_for_permission_is_not_tried_again_and_again(monkeypatch):
    mic = FastSource("mic", per_pull=1.0)
    system = Refused("system", per_pull=1.0)
    svc, _ = _service(monkeypatch, [mic, system])
    svc.start_recording()
    try:
        assert wait_for(lambda: mic.given >= 15, timeout=10)
        assert system.starts == 1, "a refusal for permission is not asked again every few seconds"
        assert any("permission" in w for w in svc.state()["warnings"])
    finally:
        svc.stop_recording()


class Muted(FastSource):
    """Opens and sends digital silence until `muted` is cleared."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.muted = True

    def pull(self):
        out = super().pull()
        return np.zeros_like(out) if self.muted else out


def test_a_microphone_sending_only_silence_is_said_while_the_meeting_runs(monkeypatch):
    monkeypatch.setattr(rec, "SILENT_MIC_S", 3.0, raising=False)
    mic = Muted("mic", per_pull=0.5)
    system = FastSource("system", per_pull=0.5)
    svc, _ = _service(monkeypatch, [mic, system])
    svc.start_recording()
    try:
        assert wait_for(lambda: rec.MIC_SILENT in svc.state()["warnings"], timeout=10), svc.state()["warnings"]
        mic.muted = False
        assert wait_for(lambda: rec.MIC_SILENT not in svc.state()["warnings"], timeout=10), \
            "the warning goes when sound comes"
    finally:
        svc.stop_recording()


def test_a_quiet_room_is_not_called_silent(monkeypatch):
    """A real microphone in a silent room still has its own faint noise."""
    monkeypatch.setattr(rec, "SILENT_MIC_S", 2.0, raising=False)

    class Room(FastSource):
        rng = np.random.default_rng(3)

        def pull(self):
            self.given += self.per_pull
            return (self.rng.standard_normal(int(self.per_pull * RATE)) * 10 ** (-80 / 20)).astype(np.float32)
    mic = Room("mic", per_pull=0.5)
    svc, _ = _service(monkeypatch, [mic])
    svc.start_recording()
    try:
        assert wait_for(lambda: mic.given >= 10, timeout=10)
        assert rec.MIC_SILENT not in svc.state()["warnings"]
    finally:
        svc.stop_recording()


# ── Windows: the default output changes mid-meeting ─────────────────────────

class FakePyAudio:
    """pyaudiowpatch, as far as SystemSource uses it. The default loopback is
    whichever output is the default when PyAudio() is made (PortAudio lists
    devices once, when it starts)."""
    default = {"name": "Speakers (Realtek(R) Audio) [Loopback]", "index": 7}
    opened = []

    paInt16 = 8
    paContinue = 0

    class PyAudio:
        def __init__(self):
            self.dev = dict(FakePyAudio.default)

        def get_default_wasapi_loopback(self):
            return {**self.dev, "defaultSampleRate": 48000, "maxInputChannels": 2}

        def open(self, **k):
            FakePyAudio.opened.append(self.dev["name"])
            return types.SimpleNamespace(is_active=lambda: True, stop_stream=lambda: None, close=lambda: None)

        def terminate(self):
            pass


def test_windows_computer_sound_follows_a_new_default_output(monkeypatch):
    FakePyAudio.opened = []
    FakePyAudio.default = {"name": "Speakers (Realtek(R) Audio) [Loopback]", "index": 7}
    monkeypatch.setitem(sys.modules, "pyaudiowpatch", FakePyAudio)
    now_default = {"name": "Speakers (Realtek(R) Audio)"}
    monkeypatch.setattr(rec.SystemSource, "_default_output", staticmethod(lambda: now_default["name"]))
    monkeypatch.setattr(rec, "OUTPUT_CHECK_S", 0.2, raising=False)
    system = rec.SystemSource()
    mic = FastSource("mic", per_pull=0.5)
    svc, _ = _service(monkeypatch, [mic, system])
    svc.start_recording()
    try:
        assert FakePyAudio.opened == ["Speakers (Realtek(R) Audio) [Loopback]"]
        # Headphones plugged in: Windows makes them the default output.
        FakePyAudio.default = {"name": "Headphones (USB Audio) [Loopback]", "index": 9}
        now_default["name"] = "Headphones (USB Audio)"
        assert wait_for(lambda: FakePyAudio.opened[-1:] == ["Headphones (USB Audio) [Loopback]"], timeout=10), \
            f"computer sound is recorded from the new output: {FakePyAudio.opened}"
    finally:
        svc.stop_recording()
