"""The on-device engines try again at a higher temperature when a decode goes
round in a loop or is very unsure, as Whisper is meant to.

Found by the accuracy benchmark (Dec 2026): the faster-whisper engine was
given one temperature, 0.0, which switches off Whisper's own retry; over a
chunk nearly all silence it went round in a loop ("I'm sorry. I'm sorry.
...", "Kofi, Kofi, Kofi ...") that the made-up-lines guard rightly removed,
taking the chunk's real words with it (5 looping decodes in the clean and
phone meetings, 0 with the ladder). Now it is given Whisper's usual ladder
with its own bars. whisper.cpp already had its ladder on by default
(pywhispercpp's temperature_inc is 0.2); its settings are now given every
time, as the engine's other settings are.
"""
import types

import numpy as np

import local_stt_ct2
import local_stt_whispercpp

LADDER = (0.0, 0.2, 0.4, 0.6, 0.8, 1.0)


def test_faster_whisper_is_given_the_temperature_ladder():
    asked = {}

    class Model:
        def transcribe(self, audio, **kw):
            asked.update(kw)
            return iter([]), None
    engine = types.SimpleNamespace(_open=lambda device, compute: Model(), device=None)
    local_stt_ct2.Ct2Engine._run(engine, "cpu", "int8", np.zeros(16000, dtype=np.float32), "en", "")
    assert tuple(asked["temperature"]) == LADDER
    assert asked["compression_ratio_threshold"] == 2.4 and asked["log_prob_threshold"] == -1.0
    assert asked["condition_on_previous_text"] is False, "unchanged: no carry-over between windows"


def test_whisper_cpp_is_given_its_ladder_every_time():
    asked = {}

    class Model:
        def transcribe(self, audio, **kw):
            asked.update(kw)
            return []
    engine = types.SimpleNamespace(_model=Model())
    local_stt_whispercpp.WhisperCppEngine.transcribe(engine, np.zeros(16000, dtype=np.float32), "en", "")
    assert asked["temperature"] == 0.0 and asked["temperature_inc"] == 0.2
    assert asked["entropy_thold"] == 2.4 and asked["logprob_thold"] == -1.0
