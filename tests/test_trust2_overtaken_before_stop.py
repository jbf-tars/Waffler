"""A take overtaken before it was stopped keeps its words.

Round two of the dictation audit (December 2026), found in review. Press the
hotkey for the next take within a few hundred milliseconds of letting go, and
the earlier take was thrown away whole: its processing stopped at the first
check because a newer take had begun ("superseded"), before its recording was
even taken from the recorder; and the recorder handed the earlier take's
buffer to the new take, so a stop in the post-roll returned nothing. Nothing
was pasted, no card was made: only an unreferenced recording was left.

Now each take has its own session in the recorder (src/audio.py): a newer take
that begins while an earlier one is still capturing hands the earlier audio to
that take's stop, and its own pre-roll no longer repeats the earlier take's
last words. The earlier take is transcribed and pasted in its turn
(src/paste_order.py). The real recorder runs on a fake stream; the real
pipeline methods run against tests/_pipeline_harness.py.
"""
import io
import sys
import threading
import time
import wave
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

import _pipeline_harness as H  # noqa: E402
import audio as audio_mod  # noqa: E402
from _pipeline_harness import history, make_pipeline, run_process, wait_for  # noqa: E402


class _Stream:
    active = True

    def start(self):
        pass

    def stop(self):
        pass

    def close(self):
        pass

    def abort(self):
        pass


def _recorder():
    r = audio_mod.AudioRecorder()
    r._stream = _Stream()
    r._callback_active = True
    return r


def _chunk(v):
    return np.full((1024, 1), v, dtype=np.int16)


def _frames(wav):
    with wave.open(io.BytesIO(wav), "rb") as w:
        return np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)


def _feed(r, v):
    """What the audio callback does with one chunk."""
    c = _chunk(v)
    r._preroll.append(c)
    with r._lock:
        if r.is_recording:
            r._buffer.append(c)
    return c


# ── the recorder ────────────────────────────────────────────────────────────

def test_a_newer_take_hands_the_earlier_audio_to_its_own_stop(monkeypatch):
    monkeypatch.setattr(audio_mod.time, "sleep", lambda s: None)
    r = _recorder()
    a = r.start()
    for v in (1, 2, 3):
        _feed(r, v)
    b = r.start()                         # the next press, before A's stop
    _feed(r, 9)
    out_a = r.stop(session=a)
    assert set(_frames(out_a).tolist()) == {1, 2, 3}, "A's own words, all of them"
    assert r.is_recording, "B is still recording"
    out_b = r.stop(session=b)
    assert set(_frames(out_b).tolist()) == {9}, "B's words, with none of A's in front"


def test_a_take_started_straight_after_another_does_not_repeat_its_end(monkeypatch):
    monkeypatch.setattr(audio_mod.time, "sleep", lambda s: None)
    r = _recorder()
    a = r.start()
    for v in (1, 2, 3):
        _feed(r, v)
    r.stop(session=a)                     # A ends; its last chunks are still in the pre-roll
    _feed(r, 4)                           # a moment of room before the next press
    b = r.start()
    _feed(r, 5)
    assert set(_frames(r.stop(session=b)).tolist()) == {4, 5}, "nothing A already had"


def test_a_take_long_after_the_last_keeps_its_whole_pre_roll(monkeypatch):
    monkeypatch.setattr(audio_mod.time, "sleep", lambda s: None)
    r = _recorder()
    a = r.start()
    _feed(r, 1)
    r.stop(session=a)
    for v in range(10, 30):               # long enough for A's end to leave the pre-roll
        _feed(r, v)
    b = r.start()
    got = set(_frames(r.stop(session=b)).tolist())
    assert got and 1 not in got and max(got) == 29


def test_a_stop_without_a_session_stops_the_take_recording_as_before(monkeypatch):
    monkeypatch.setattr(audio_mod.time, "sleep", lambda s: None)
    r = _recorder()
    r.start()
    _feed(r, 7)
    assert set(_frames(r.stop()).tolist()) == {7} and not r.is_recording


# ── through the pipeline ────────────────────────────────────────────────────

class Sessions(H.FakeAudio):
    """A recorder with sessions: each take's own audio, whatever came after."""

    def __init__(self, takes):
        super().__init__(H.speech_wav(0.1))
        self.takes = list(takes)
        self.by_session = {}
        self.session = 0
        self.is_recording = False

    def start(self):
        super().start()
        self.session += 1
        self.by_session[self.session] = self.takes.pop(0)
        self.is_recording = True
        return self.session

    def stop(self, session=None):
        self.stops += 1
        s = self.session if session is None else session
        if s == self.session:
            self.is_recording = False
        return self.by_session.pop(s, b"")


class Words(H.FakeTranscriber):
    def __init__(self):
        super().__init__()
        self.lock = threading.Lock()

    def transcribe_sync(self, audio_bytes):
        with self.lock:
            self.calls += 1
            n = self.calls
        self.last_speech_seconds = 3.0
        return {1: "the first take", 2: "the second take"}[n]


class Plain(H.FakeStyler):
    def style(self, transcript, app_context=None):
        return transcript, {"input_tokens": 0, "output_tokens": 0, "api_used": False,
                            "provider": "groq"}


def test_a_press_before_the_earlier_take_was_stopped_keeps_and_pastes_it_in_order(tmp_path):
    p = make_pipeline(tmp_path, transcriber=Words(), styler=Plain())
    p.audio = Sessions([H.speech_wav(2.0), H.speech_wav(2.5)])
    p.is_recording, p._processing_id, p._current_press_id = False, 0, 0
    p.on_hotkey_press()                                   # take 1
    assert wait_for(lambda: p.audio.is_recording, timeout=2)
    p._recording_start_time = time.time() - 2.0
    with p._processing_lock:                              # its key comes up...
        p.is_recording = False
        first = p._current_press_id
    p._turns().begin(first)
    p.on_hotkey_press()                                   # ...and the next press lands before its stop
    worker = run_process(p, first)
    worker.join(5)
    assert history(p) and history(p)[0]["styled"] == "the first take", "kept, not thrown away"
    p._recording_start_time = time.time() - 2.5
    p.on_hotkey_release()                                 # take 2 ends
    assert wait_for(lambda: len(p.clipboard.pastes) == 2, timeout=5)
    assert p.clipboard.pastes == ["the first take", "the second take"]
