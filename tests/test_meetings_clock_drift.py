"""Me and Them stay in step over a long meeting, whatever each device's clock.

Found by the trust audit (round one measured it, round two fixed it): the
meeting's timeline was each source's own sample count, so it ran on each
device's own clock. A microphone 100 parts in a million fast put Me's lines
1.08 s after Them's at the end of a 3-hour meeting, enough to put a quick
answer before the question it answered. Now each source is kept on the
computer's own clock, which both share: when one has moved DRIFT_DEADBAND_S
from where it settled, it is played a touch faster or slower (a tenth of a
percent at most, smoothly) until it is back. A sudden jump (a gap filled with silence, a stall, a source that
lost a moment of audio) is not a clock running fast: it is left alone, and
so is a source that is on time (every sample of it kept as it was given:
tests/test_meetings_cut_per_source.py).
"""
import numpy as np

from _meeting_fakes import ME_HZ, THEM_HZ, ToneSide, VirtualClock, isolate, seconds_heard, tone_backend, wait_for
from meetings import recorder as rec
from meetings.paths import audio_dir
from meetings.service import Service
from meetings.store import Store
import soundfile as sf

RATE = 16000
SPEED = 60.0


def _meeting(monkeypatch, sides, seconds: float, at=None):
    isolate(monkeypatch)
    clock = sides[0].clock
    monkeypatch.setattr(rec, "time", clock)
    monkeypatch.setattr(rec, "_TICK_S", 0.2 / clock.speed)
    store = Store()
    store.set_settings({"auto_enhance": False, "split_call_voices": False})
    svc = Service(store=store, source_factory=lambda s: list(sides), transcribe_backend=tone_backend)
    note = svc.start_recording()
    began = clock.monotonic()
    for when, do in sorted(at or [], key=lambda x: x[0]):
        assert wait_for(lambda: clock.monotonic() >= began + when, timeout=when / clock.speed + 30)
        do()
    assert wait_for(lambda: clock.monotonic() >= began + seconds, timeout=seconds / clock.speed + 30)
    svc.stop_recording()
    assert wait_for(lambda: store.get_note(note["id"])["status"] == "ready", timeout=60)
    return store, note, svc


# Each side is kept within DRIFT_DEADBAND_S (20 ms) of the computer's clock,
# so the two within 40 ms of each other, and the tone reader places a line in
# steps of 30 ms: in step means within a tenth of a second here. Left alone,
# these clocks put the two sides half a second and more apart.
IN_STEP_S = 0.1


def _skew(lines, since: float) -> float:
    """Me's line against Them's for the same second said, after `since`
    (median, seconds; + is Me later)."""
    me, them = seconds_heard(lines, "me"), seconds_heard(lines, "them")
    both = sorted(me[j][0] - them[j][0] for j in me if j in them and j > since)
    assert len(both) > 30
    return both[len(both) // 2]


def test_a_microphone_clock_running_fast_stays_in_step_with_the_other_side(monkeypatch):
    clock = VirtualClock(SPEED)
    me = ToneSide("mic", clock, ME_HZ, ppm=600.0)       # 0.54 s ahead of Them after 15 minutes, left alone
    them = ToneSide("system", clock, THEM_HZ)
    store, note, _ = _meeting(monkeypatch, [me, them], 900.0)
    lines = store.segments(note["id"])
    skew = _skew(lines, 780.0)
    assert abs(skew) < IN_STEP_S, f"Me {skew:+.2f} s against Them after 13 minutes"
    early = _skew(lines, 0.0)
    assert abs(early) < IN_STEP_S


def test_both_clocks_off_the_other_way_too(monkeypatch):
    clock = VirtualClock(SPEED)
    me = ToneSide("mic", clock, ME_HZ, ppm=-500.0)
    them = ToneSide("system", clock, THEM_HZ, ppm=300.0)
    store, note, _ = _meeting(monkeypatch, [me, them], 900.0)
    skew = _skew(store.segments(note["id"]), 780.0)
    assert abs(skew) < IN_STEP_S, f"Me {skew:+.2f} s against Them"


def test_a_moment_of_audio_lost_at_once_is_not_taken_for_a_clock(monkeypatch):
    """A source that loses a second of audio at once (a hiccup) is not
    stretched to make up for it: every sample it gave is kept as given."""
    clock = VirtualClock(SPEED)
    me = ToneSide("mic", clock, ME_HZ)
    them = ToneSide("system", clock, THEM_HZ)
    store, note, svc = _meeting(monkeypatch, [me, them], 420.0, at=[(200.0, lambda: setattr(me, "drop_s", 1.0))])
    files = sorted(audio_dir(note["id"]).glob("s01_*_mic.flac"), key=lambda f: int(f.name.split("_")[1]))
    got = np.concatenate([sf.read(str(f), dtype="float32")[0] for f in files])
    given = np.concatenate(me.given)
    lead = int(np.argmax(np.abs(got) > 1e-3)) - int(np.argmax(np.abs(given) > 1e-3))
    assert 0 <= lead < RATE
    assert np.max(np.abs(got[lead:lead + len(given)] - given)) < 2e-3, "the rest was stretched"


def test_computer_sound_fills_no_gap_the_clock_keeper_has_already_filled():
    """Computer sound fills a gap in what it hears with silence, by the
    computer's clock (_fill_gap). Samples the recorder put in to keep a slow
    device in step count as heard: they are not filled a second time."""

    class Src:
        _rate = 48000
        _t0 = 0.0
        _received = 0
        clock_fix = 0
        _resampler = rec._Resampler(48000)
    src = Src()
    src._t0 = rec.time.monotonic() - 10.0            # ten seconds since it opened
    src._received = int(9.6 * 48000)                 # it has given 9.6 s: 0.4 s short ...
    src.clock_fix = int(0.4 * RATE)                  # ... which the recorder has added already
    out = rec._fill_gap(src, np.zeros(480, dtype=np.float32))
    assert len(out) <= 200, f"{len(out)} samples: a gap was filled twice"
    src.clock_fix = 0
    out = rec._fill_gap(src, np.zeros(480, dtype=np.float32))
    assert len(out) > 0.2 * RATE, "a real gap is still filled"
