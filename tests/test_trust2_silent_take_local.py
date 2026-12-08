"""A take with no voice in it is not sent to the model on this computer.

From the accuracy benchmark on real speech (December 2026): a silent or
near-silent dictation was typed as nothing (correct), but with a Vocabulary
set the model on this computer first read the Vocabulary back in a loop
("Zainab, Kofi, Kofi, Kofi ...") for 5 to 8 seconds before the filters threw
that away. transcribe_sync measures the take's voice before sending it; with
nothing voiced beyond doubt (_MIN_VOICED_S, the measure the filters use), the
model on this computer is no longer asked, and the result is what it was:
nothing. A take with a voice in it is sent as before, and the providers are
not affected.
"""
import io
import sys
import wave
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

import _pipeline_harness as H  # noqa: E402
import transcribe_whisper as tw  # noqa: E402


def _wav(samples):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(np.asarray(samples, dtype=np.int16).tobytes())
    return buf.getvalue()


def room(seconds=3.0):
    """A quiet room: hiss above the pipeline's silence check, no voice."""
    return _wav(np.random.default_rng(5).normal(0, 30, int(seconds * 16000)))


def local_transcriber(monkeypatch, said="hello there"):
    calls = []
    monkeypatch.setattr(tw._local_stt, "mode_is_local", lambda *a, **k: True)
    monkeypatch.setattr(tw._local_stt, "transcribe",
                        lambda audio, language=None, prompt=None: calls.append(prompt) or said)
    monkeypatch.setattr(tw, "load_vocab", lambda: ["Zainab", "Kofi"])
    monkeypatch.setattr(tw, "load_settings", lambda: {})
    t = object.__new__(tw.WhisperTranscriber)
    t._backend = t._cloud_backend = "groq"
    t._cloud_order = ["groq", "openai"]
    t._groq_client = None
    t.client = None
    t.plus_allowed = False
    return t, calls


def test_a_take_with_no_voice_is_not_sent_to_the_model_here(monkeypatch):
    t, calls = local_transcriber(monkeypatch, said="Zainab, Kofi, Kofi, Kofi, Kofi")
    assert t.transcribe_sync(room()) == ""
    assert calls == [], "the model was not asked"
    assert t.last_voiced_seconds is not None and t.last_voiced_seconds < tw._MIN_VOICED_S


def test_a_take_with_a_voice_is_sent_as_before(monkeypatch):
    t, calls = local_transcriber(monkeypatch)
    assert t.transcribe_sync(H.speech_wav(2.0)) == "hello there"
    assert len(calls) == 1


def test_the_providers_are_not_affected(monkeypatch):
    sent = []

    class Groq:
        def __init__(self):
            self.audio = self
            self.transcriptions = self

        def create(self, **kw):
            sent.append(kw["response_format"])
            return "" if kw["response_format"] == "text" else type("R", (), {"text": "", "segments": None})()
    monkeypatch.setattr(tw._local_stt, "mode_is_local", lambda *a, **k: False)
    monkeypatch.setattr(tw, "load_vocab", lambda: [])
    monkeypatch.setattr(tw, "load_settings", lambda: {})
    t = object.__new__(tw.WhisperTranscriber)
    t._backend = t._cloud_backend = "groq"
    t._cloud_order = ["groq", "openai"]
    t._groq_client = Groq()
    t.client = None
    t.plus_allowed = False
    t._groq_skip_until = 0.0
    t.transcribe_sync(room())
    assert sent, "a provider is still asked: its answer comes in well under a second"
