"""The computer asleep in the middle of a meeting, and clocks that jump.

Found by the trust audit (Dec 2026): on Windows the clock the recorder keeps
time by goes on counting while the computer sleeps (on a Mac it stops). The
computer-sound source fills a gap in its sound with silence, to stay in step
with the microphone, and asked for the whole sleep at once: a lid closed for
twelve hours mid-meeting asked for twelve hours of silence at 48 kHz (8 GB)
in one go, and a microphone coming back with no other source to line up
with did the same at 16 kHz. Now a gap longer than a few minutes is not
filled whole: the meeting carries on after a short silence, and says that
nothing was recorded while the computer slept.

Also: sound a source gave after it was started again, but before the next
tick lined it up, was dropped when Stop came in between.

All with a stand-in clock; nothing sleeps for real.
"""
import time as real_time

import numpy as np

from _meeting_fakes import FastSource, isolate, speech, wait_for
from meetings import recorder as rec
from meetings.paths import audio_dir
from meetings.service import Service
from meetings.store import Store

RATE = 16000


class Clock:
    """The time module as the recorder sees it, with a monotonic clock that
    can jump forward (Windows: the computer slept)."""

    def __init__(self):
        self.jump = 0.0

    def monotonic(self):
        return real_time.monotonic() + self.jump

    def __getattr__(self, name):
        return getattr(real_time, name)


def _stalled_source(cls, clock, rate=48000):
    """A computer-sound source as it stands after `clock` jumped: started
    before, nothing arrived since."""
    src = rec.SystemSource() if cls is rec.SystemSource else rec.MacSystemSource(command=["unused"])
    src._rate = rate
    src._resampler = rec._Resampler(rate)
    src._t0 = clock.monotonic()
    src._received = 0
    return src


def test_computer_sound_does_not_fill_a_long_sleep_with_silence_all_at_once(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(rec, "time", clock)
    for cls in (rec.SystemSource, rec.MacSystemSource):
        src = _stalled_source(cls, clock)
        clock.jump += 5 * 60                       # five minutes asleep (twelve hours is the same, larger)
        got = src.pull()
        assert len(got) / RATE <= rec.MAX_FILL_S + 1, \
            f"{cls.__name__} filled {len(got) / RATE:.0f} s of silence in one pull"
        # ... and carries on in step afterwards: the next pull is small.
        clock.jump += 1.0
        assert len(src.pull()) / RATE <= 1.5


def test_a_microphone_back_after_a_long_sleep_does_not_hold_the_whole_gap(monkeypatch):
    isolate(monkeypatch)
    clock = Clock()
    monkeypatch.setattr(rec, "time", clock)
    monkeypatch.setattr(rec, "STALL_S", 1.0)
    monkeypatch.setattr(rec, "RESTART_AFTER_S", (0.2, 0.5, 1.0))

    class Sleeper(FastSource):
        def __init__(self):
            super().__init__("mic", per_pull=0.5)
            self.asleep = False

        def pull(self):
            return np.zeros(0, dtype=np.float32) if self.asleep else super().pull()

        def start(self):
            self.asleep = False
            super().start()
    mic = Sleeper()
    store = Store()
    store.set_settings({"auto_enhance": False})
    svc = Service(store=store, source_factory=lambda s: [mic],
                  transcribe_backend=lambda a, p, m, l: [{"start": 0.2, "end": 1.0, "text": "Said."}])
    biggest = {"s": 0.0}
    cut = svc.recorder._cut

    def watch(n):
        biggest["s"] = max(biggest["s"], max(len(b) for b in svc.recorder._buffers.values()) / RATE)
        return cut(n)
    svc.recorder._cut = watch
    note = svc.start_recording()
    try:
        assert wait_for(lambda: mic.given >= 10, timeout=10)
        mic.asleep = True
        clock.jump += 20 * 60                      # twenty minutes asleep, as Windows counts it
        assert wait_for(lambda: mic.starts >= 2, timeout=10), "the microphone is opened again"
        assert wait_for(lambda: mic.given >= 20, timeout=10)
        assert wait_for(lambda: any("asleep" in w for w in svc.state()["warnings"]), timeout=10), \
            svc.state()["warnings"]
    finally:
        svc.stop_recording()
    assert biggest["s"] <= rec.MAX_GAP_S + rec.CHUNK_MAX_S + 5, \
        f"the recorder held {biggest['s']:.0f} s at once"
    assert store.get_note(note["id"])["duration_s"] <= rec.MAX_GAP_S + 120


def test_sound_held_for_a_source_coming_back_is_kept_when_stop_comes_first(monkeypatch):
    isolate(monkeypatch)
    heard = []
    mic = FastSource("mic", per_pull=0.5)
    system = FastSource("system", per_pull=0.5)
    store = Store()
    store.set_settings({"auto_enhance": False})

    def backend(audio, provider, model, language):
        heard.append(len(audio) / RATE)
        return [{"start": 0.2, "end": len(audio) / RATE - 0.2, "text": f"Line {len(heard)}."}]
    svc = Service(store=store, source_factory=lambda s: [mic, system], transcribe_backend=backend)
    note = svc.start_recording()
    assert wait_for(lambda: mic.given >= 5, timeout=10)
    r = svc.recorder
    with r._life:                                   # the record thread is stopped below; set the scene
        r._stop.set()
        r._thread.join(5)
        # The microphone was started again and has given 12 s of sound that
        # no tick has lined up yet.
        r._down["system"] = {"tries": 1, "next_at": 0, "busy": False, "back": "", "back_at": 0,
                             "since": 0, "told": False, "held": [speech(12.0)]}
    svc.stop_recording()
    assert wait_for(lambda: store.get_note(note["id"])["status"] == "ready", timeout=20)
    import soundfile as sf
    system_s = sum(sf.info(str(f)).frames / RATE for f in audio_dir(note["id"]).glob("*_system*.flac"))
    assert system_s >= 12, f"only {system_s:.1f} s of the system's sound was kept"


def test_an_edit_made_after_the_clock_went_back_is_not_undone_by_sync(monkeypatch):
    """The computer's clock ran ahead (a flat clock battery, a manual change),
    a meeting's notes were written and synced with that time, then the clock
    was put right and the notes were changed. Sync merges by when each copy
    was last changed: the account's older copy carried the later time and
    the change was undone at the next sync. A note's own time now never goes
    back, whatever the clock does."""
    isolate(monkeypatch)
    from datetime import datetime, timedelta, timezone
    from meetings import store as store_mod
    shift = {"s": 2 * 3600.0}
    monkeypatch.setattr(store_mod, "now_iso", lambda: (datetime.now(timezone.utc) + timedelta(seconds=shift["s"]))
                        .isoformat(timespec="milliseconds"))
    store = Store()
    note = store.create_note()
    store.update_note(note["id"], summary="Notes written while the clock was two hours ahead.")
    synced = store.export_changes("")                     # what the account now holds
    shift["s"] = 0.0                                      # the clock put right
    store.update_note(note["id"], summary="Notes changed after the clock was put right.")
    store.import_changes(synced)                          # the next sync's pull
    assert store.get_note(note["id"])["summary"] == "Notes changed after the clock was put right."


def test_the_last_seconds_of_a_source_ahead_of_the_other_are_kept_at_stop(monkeypatch):
    """At Stop the last chunk was cut at the length every source had, so
    whatever one source had beyond a slower one (computer sound arrives a
    little later than the microphone) was dropped: the last words of the
    meeting. Now the last chunk takes all of it."""
    isolate(monkeypatch)
    store = Store()
    store.set_settings({"auto_enhance": False})
    mic = FastSource("mic", per_pull=2.0)                  # blocks of 2 s: speech with pauses in it
    system = FastSource("system", per_pull=2.0)
    svc = Service(store=store, source_factory=lambda s: [mic, system],
                  transcribe_backend=lambda a, p, m, l: [{"start": 0.2, "end": len(a) / RATE - 0.2, "text": "Said."}])
    note = svc.start_recording()
    assert wait_for(lambda: mic.given >= 10, timeout=10)
    r = svc.recorder
    with r._life:
        r._stop.set()
        r._thread.join(5)
        r._buffers["mic"] = np.concatenate([r._buffers["mic"], speech(3.0)])      # 3 s ahead of the system's
        want = len(r._buffers["mic"]) / RATE
    real_cut, cuts = r._cut, []
    r._cut = lambda n: (cuts.append(n / RATE), real_cut(n))
    svc.stop_recording()
    assert cuts and cuts[-1] >= want - 0.1, f"the last chunk is {cuts[-1]:.1f} s of the microphone's {want:.1f} s"
