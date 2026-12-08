"""A long take goes for text in parts while it is still being spoken.

Round two of the dictation audit (December 2026). Speech to text was asked
only after the key came up, for the whole take, so the wait grew with it:
about 0.85 s for two minutes, 1.6 s for five, before the clean-up began. Now a
take past 30 s is cut at a pause into parts while the person speaks
(src/transcribe_parts.py); each part goes for text at once, and at the key-up
only what was said since the last cut is sent. Cutting used to lose words, so
a part is cut only inside a real pause and must hold real speech, every part
is heard as a whole take is, and a part that fails or comes back too short
ends the parts: the whole take is then sent at the end, as before.

Fakes only: a provider that answers per request, a recorder fed in fast
forward, the real transcriber and the real pipeline methods.
"""
import io
import sys
import threading
import time
import types
import wave
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

import _pipeline_harness as H  # noqa: E402
import transcribe_parts as tp  # noqa: E402
import transcribe_whisper as tw  # noqa: E402
from _pipeline_harness import history, make_pipeline, wait_for  # noqa: E402

RATE = 16000


def speechy(seconds, seed=1, pause_every=6.0, voiced=5.2):
    """A voice-like signal: syllable bursts with a pause of 0.8 s every 6 s."""
    rng = np.random.default_rng(seed)
    t = np.arange(int(seconds * RATE)) / RATE
    env = (0.5 + 0.5 * np.sin(2 * np.pi * 4 * t)) * ((t % pause_every) < voiced)
    v = np.sin(2 * np.pi * 180 * t) * env * 0.1 + rng.normal(0, 0.002, len(t))
    return (np.clip(v, -1, 1) * 32767).astype(np.int16)


def wav_of(samples):
    return tp.to_wav(samples, RATE)


def chunks_of(samples, size=1024):
    return [samples[i:i + size] for i in range(0, len(samples), size)]


class Take:
    """What the recorder hands over: (session, chunks from ``start`` on)."""

    def __init__(self, samples=None):
        self.chunks = chunks_of(samples) if samples is not None else []
        self.recording = True

    def read(self, start):
        return (1, self.chunks[start:]) if self.recording else None


def session_of(read, hear):
    """A session whose parts are heard on its own thread, read by hand."""
    session = tp.PartsSession(read, hear, tw._speech_seconds)
    session.start(reader=False)
    return session


def hearer(log, fail_on=None, suspect_on=None, hang=None):
    def hear(wav):
        n = len(log)
        log.append(len(wav))
        if hang is not None:
            hang.wait()
        if fail_on == n:
            raise ConnectionError("no network")
        return f"part {n + 1}.", {"suspect": suspect_on == n, "provider": "groq"}
    return hear


# ── where a take is cut ─────────────────────────────────────────────────────

def test_a_cut_is_always_inside_a_pause_never_in_a_word():
    s = speechy(50)
    cut = tp.find_pause(s, RATE, int(30 * RATE))
    assert cut is not None and cut >= 30 * RATE
    t = cut / RATE
    assert (t % 6.0) > 5.2, "inside the 0.8 s pause after a burst"


def test_without_a_pause_nothing_is_cut():
    s = speechy(50, pause_every=1000.0, voiced=1000.0)    # a voice that never stops
    assert tp.find_pause(s, RATE, int(30 * RATE)) is None


def test_a_short_take_is_never_cut(monkeypatch):
    seen = []
    session = session_of(Take(speechy(25)).read, hearer(seen))
    session.poll()
    assert session.parts_cut == 0 and session.finish() is None and seen == []


def test_a_long_take_is_cut_at_pauses_as_it_goes(monkeypatch):
    seen = []
    take = Take()
    session = session_of(take.read, hearer(seen))
    audio = speechy(130)
    for i in range(0, len(audio), RATE):                 # a second at a time
        take.chunks += chunks_of(audio[i:i + RATE])
        session.poll()
    assert session.parts_cut == 2                        # ~30 s, then ~45 s later
    result = session.finish()
    assert result.texts == ["part 1.", "part 2."]
    assert 75 * RATE <= result.offset <= 95 * RATE
    assert result.matches(audio)
    assert not result.matches(speechy(130, seed=2))      # another take's samples


def test_a_mostly_quiet_stretch_is_not_cut_into_a_part(monkeypatch):
    quiet = (np.random.default_rng(3).normal(0, 60, 40 * RATE)).astype(np.int16)
    seen = []
    session = session_of(Take(np.concatenate([quiet, speechy(3)])).read, hearer(seen))
    session.poll()
    assert session.parts_cut == 0


def test_a_part_that_fails_means_the_whole_take_is_sent_at_the_end():
    seen = []
    session = session_of(Take(speechy(80)).read, hearer(seen, fail_on=0))
    session.poll()
    assert wait_for(lambda: session.failed, timeout=3)
    assert session.finish() is None


def test_a_part_that_came_back_too_short_means_the_whole_take_is_sent():
    seen = []
    session = session_of(Take(speechy(80)).read, hearer(seen, suspect_on=0))
    session.poll()
    assert wait_for(lambda: session.failed, timeout=3)
    assert session.finish() is None


def test_the_key_up_waits_for_a_part_still_being_heard(monkeypatch):
    hang = H.Hang(10)
    seen = []
    session = session_of(Take(speechy(40)).read, hearer(seen, hang=hang))
    session.poll()
    assert wait_for(lambda: hang.entered.is_set(), timeout=3)
    threading.Timer(0.2, hang.release.set).start()
    result = session.finish(wait_s=5)
    assert result is not None and result.texts == ["part 1."]


def test_a_part_still_not_heard_by_the_end_of_the_wait_is_given_up_on(monkeypatch):
    hang = H.Hang(10)
    session = session_of(Take(speechy(40)).read, hearer([], hang=hang))
    session.poll()
    assert wait_for(lambda: hang.entered.is_set(), timeout=3)
    assert session.finish(wait_s=0.2) is None
    hang.release.set()


def test_no_part_is_cut_after_the_key_comes_up():
    take = Take(speechy(20))
    seen = []
    session = session_of(take.read, hearer(seen))
    session.poll()
    assert session.finish() is None
    take.chunks += chunks_of(speechy(60, seed=4))
    assert session.poll() is False and seen == []


# ── the transcriber joins the parts with the rest ──────────────────────────

class Provider:
    """A Groq that answers each request in turn and remembers how much audio
    it was sent (seconds, read back from the upload)."""

    def __init__(self, answers):
        self.audio = self
        self.transcriptions = self
        self.answers = list(answers)
        self.seconds = []

    def create(self, **kw):
        name, data, mime = kw["file"]
        if name.endswith(".flac"):
            import soundfile as sf
            frames, rate = sf.read(io.BytesIO(data), dtype="int16")
            self.seconds.append(len(frames) / rate)
        else:
            with wave.open(io.BytesIO(data), "rb") as w:
                self.seconds.append(w.getnframes() / w.getframerate())
        text = self.answers.pop(0) if self.answers else "more words here"
        if kw["response_format"] == "verbose_json":
            return types.SimpleNamespace(text=text, segments=None)
        return text


def transcriber(provider):
    t = object.__new__(tw.WhisperTranscriber)
    t._backend = t._cloud_backend = "groq"
    t._cloud_order = ["groq", "openai"]
    t._groq_skip_until = 0.0
    t.client = None
    t._groq_client = provider
    t.plus_allowed = False
    t._plus_would_take_it = lambda: False
    return t


@pytest.fixture(autouse=True)
def quiet_settings(monkeypatch):
    monkeypatch.setattr(tw._local_stt, "mode_is_local", lambda *a, **k: False)
    monkeypatch.setattr(tw, "load_vocab", lambda: [])


def _parts_of(audio, t, upto_s):
    """Cut and hear the parts of the first ``upto_s`` seconds, as the session
    does while the take records."""
    take = Take(audio[:int(upto_s * RATE)])
    session = session_of(take.read, t.piece_hearer())
    session.poll()
    return session.finish()


def test_only_what_came_after_the_last_part_is_sent_at_the_end():
    words = " ".join(["word"] * 60)
    provider = Provider([words + " one.", words + " two.", words + " three."])
    t = transcriber(provider)
    audio = speechy(80)
    parts = _parts_of(audio, t, 60)
    assert parts is not None and len(parts.texts) == 1
    sent_during = list(provider.seconds)
    with tw.parts_heard(parts):
        text = t.transcribe_sync(wav_of(audio))
    assert text.startswith(words + " one.") and "two." in text
    assert len(provider.seconds) == len(sent_during) + 1
    tail = provider.seconds[-1]
    assert tail < 80 - parts.offset / RATE + 1.0, "the end, not the whole take"
    assert tail > 80 - parts.offset / RATE - 1.0


def test_parts_from_another_take_are_never_joined_to_this_one():
    provider = Provider([" ".join(["word"] * 60) + "."] * 3)
    t = transcriber(provider)
    parts = _parts_of(speechy(80, seed=7), t, 60)
    assert parts is not None
    with tw.parts_heard(parts):
        t.transcribe_sync(wav_of(speechy(80, seed=8)))
    assert provider.seconds[-1] > 79, "the whole take went"


def test_the_parts_are_handed_only_to_this_threads_transcription():
    provider = Provider([" ".join(["word"] * 60) + "."] * 4)
    t = transcriber(provider)
    audio = speechy(80)
    parts = _parts_of(audio, t, 60)
    with tw.parts_heard(parts):
        done = []
        other = threading.Thread(target=lambda: done.append(t.transcribe_sync(wav_of(audio))))
        other.start()
        other.join(10)
    assert provider.seconds[-1] > 79, "another thread's take never sees them"


def test_a_part_does_not_touch_what_the_take_being_processed_records():
    provider = Provider([" ".join(["word"] * 60) + "."] * 3)
    t = transcriber(provider)
    t.last_failovers = [{"provider": "x"}]
    t._last_cloud_provider = "openai"
    hear = t.piece_hearer()
    hear(wav_of(speechy(40)))
    assert t.last_failovers == [{"provider": "x"}] and t._last_cloud_provider == "openai"


def test_a_take_that_ended_at_the_last_cut_sends_nothing_more():
    provider = Provider([" ".join(["word"] * 60) + " one."])
    t = transcriber(provider)
    audio = speechy(36)
    parts = _parts_of(audio, t, 36)
    assert parts is not None
    n = len(provider.seconds)
    with tw.parts_heard(parts):
        text = t.transcribe_sync(wav_of(audio[:parts.offset + 2000]))
    assert len(provider.seconds) == n and text.endswith("one.")


# ── through the pipeline ────────────────────────────────────────────────────

class LongAudio(H.FakeAudio):
    """A recorder whose take grows in fast forward."""

    def __init__(self, samples):
        super().__init__(H.speech_wav(0.1))
        self._samples = samples
        self._chunks = []
        self._session = 0
        self.is_recording = False

    def start(self):
        super().start()
        self._session += 1
        self._chunks = []
        self.is_recording = True

    def speak(self, seconds):
        n = sum(len(c) for c in self._chunks)
        self._chunks += chunks_of(self._samples[n:n + int(seconds * RATE)])

    def take_chunks(self, start=0):
        if not self.is_recording:
            return None
        return self._session, self._chunks[start:]

    def stop(self):
        self.stops += 1
        self.is_recording = False
        self._session += 1
        return wav_of(np.concatenate(self._chunks))


def test_a_long_dictation_is_heard_while_spoken_and_pasted_whole(tmp_path, monkeypatch):
    monkeypatch.setattr(tp, "READ_EVERY_S", 0.01)
    words = " ".join(["word"] * 60)
    provider = Provider([words + " one.", words + " two.", words + " three."])
    p = make_pipeline(tmp_path, transcriber=transcriber(provider), styler=H.FakeStyler())
    p.audio = LongAudio(speechy(100))
    p.is_recording, p._processing_id, p._current_press_id = False, 0, 0
    p.on_hotkey_press()
    assert wait_for(lambda: p.audio.is_recording, timeout=2)
    for _ in range(100):
        p.audio.speak(1.0)
        time.sleep(0.01)
    assert wait_for(lambda: len(provider.seconds) == 2, timeout=5), "two parts went while speaking"
    p._recording_start_time = time.time() - 100
    p.on_hotkey_release()
    assert wait_for(lambda: history(p), timeout=10)
    assert len(provider.seconds) == 3 and provider.seconds[-1] < 40
    pasted = p.clipboard.pastes[0]
    assert pasted.lower().count("word") == 180 and "one." in pasted and "three" in pasted.lower()


def test_a_cancelled_long_take_sends_no_more_parts(tmp_path, monkeypatch):
    monkeypatch.setattr(tp, "READ_EVERY_S", 0.01)
    provider = Provider([" ".join(["word"] * 60) + "."] * 5)
    p = make_pipeline(tmp_path, transcriber=transcriber(provider))
    p.audio = LongAudio(speechy(100))
    p.is_recording, p._processing_id, p._current_press_id = False, 0, 0
    p.on_hotkey_press()
    assert wait_for(lambda: p.audio.is_recording, timeout=2)
    p.audio.speak(20)
    p._on_overlay_cancel()
    p.audio.is_recording = True                     # the recorder still delivering, as it may
    p.audio.speak(60)
    time.sleep(0.3)
    assert provider.seconds == []


def test_short_takes_never_start_a_part(tmp_path, monkeypatch):
    monkeypatch.setattr(tp, "READ_EVERY_S", 0.01)
    provider = Provider(["ok so ship it on monday"])
    p = make_pipeline(tmp_path, transcriber=transcriber(provider))
    p.audio = LongAudio(speechy(10))
    p.is_recording, p._processing_id, p._current_press_id = False, 0, 0
    p.on_hotkey_press()
    assert wait_for(lambda: p.audio.is_recording, timeout=2)
    p.audio.speak(8)
    time.sleep(0.1)
    p._recording_start_time = time.time() - 8
    p.on_hotkey_release()
    assert wait_for(lambda: history(p), timeout=5)
    assert len(provider.seconds) == 1, "one request, for the whole take, as always"
