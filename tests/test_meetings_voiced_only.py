"""Only the voiced part of a chunk goes to the model; a misdated line is moved,
not deleted.

Found by the accuracy benchmark (Dec 2026, real speech from the Mac's voices
through the real engine): a chunk was sent to the model whole, silence and
all. On a side that was mostly quiet in that chunk the model dated a line
that starts after the silence from 0.0 s ("0.0 to 7.0 s") although the words
start seconds later, so the made-up-lines guard found no voice under the
stated time and deleted a real line; or, over a chunk that was nearly all
silence, it went round in a loop that the guard rightly removed, taking the
real line with it (553 real words in 50 lines over 55 meetings, against 33
lines that really were made up). Now only the voiced stretches (with 0.3 s
either side, at most a second of silence between them) are sent, and the
model's times are put back where the words were said. And as a safety net,
whatever the engine: a line the guard would drop only for having no voice
under its time is moved onto voice in the chunk that no kept line covers,
when its letters fit that voice. A line over silence with no such voice,
a loop, or a lone sign-off is still dropped: nothing is invented.
"""
import numpy as np
import pytest

from _meeting_fakes import isolate, speech
from meetings import transcribe as mt

RATE = 16000


def chunk(*spans, seconds=20.0):
    """`seconds` of silence (a quiet room) with speech over each (start, end)."""
    rng = np.random.default_rng(3)
    a = rng.normal(0, 0.0004, int(seconds * RATE)).astype(np.float32)
    for s, e in spans:
        a[int(s * RATE):int(e * RATE)] += speech(e - s)
    return a


class LikeTheModel:
    """What the model does with the audio it is given: the words are there,
    and their line is dated from the start of that audio."""

    def __init__(self, text="Already on my list, I'll send it over tonight."):
        self.text = text
        self.got = []

    def __call__(self, audio, language=None, prompt=None, background=False):
        self.got.append(len(audio) / RATE)
        return [{"start": 0.0, "end": min(len(audio) / RATE, 7.0), "text": self.text,
                 "avg_logprob": -0.2, "no_speech_prob": 0.05}]


@pytest.fixture
def local(monkeypatch):
    isolate(monkeypatch)
    model = LikeTheModel()
    monkeypatch.setattr(mt.local_stt, "transcribe_segments", model)
    return model


def test_a_line_after_a_silence_reaches_the_transcript_at_its_own_time(local):
    segs = mt.transcribe(chunk((8.0, 12.0)), {"transcribe_provider": "local"})
    assert [s["text"] for s in segs] == [local.text]
    assert 7.5 <= segs[0]["start_s"] <= 8.2, segs[0]
    assert segs[0]["end_s"] <= 12.5
    assert local.got[0] < 5.0, f"the model was sent {local.got[0]:.1f} s of a chunk with 4 s of speech in it"


def test_two_stretches_go_with_at_most_a_second_between_them(local):
    mt.transcribe(chunk((2.0, 4.0), (14.0, 16.0)), {"transcribe_provider": "local"})
    assert 5.5 <= local.got[0] <= 6.6, local.got[0]          # 2.6 s + 1 s + 2.6 s


def test_a_chunk_of_steady_speech_goes_whole(local):
    a = chunk((0.0, 20.0))
    mt.transcribe(a, {"transcribe_provider": "local"})
    assert abs(local.got[0] - 20.0) < 0.05


def test_with_a_key_the_provider_is_sent_the_voiced_part_too(monkeypatch):
    isolate(monkeypatch)
    sent = []

    def call(audio, api_key, base_url, model, language, prompt=""):
        sent.append(len(audio) / RATE)
        return [{"start": 0.0, "end": min(len(audio) / RATE, 7.0), "text": "Already on my list.",
                 "avg_logprob": -0.2, "no_speech_prob": 0.05}]
    monkeypatch.setattr(mt, "_call_openai_compatible", call)
    monkeypatch.setattr(mt.keys, "get_key", lambda p: "test-not-a-real-key" if p == "groq" else None)
    segs = mt.transcribe(chunk((8.0, 12.0)), {})
    assert sent and sent[0] < 5.0
    assert [s["text"] for s in segs] == ["Already on my list."] and segs[0]["start_s"] >= 7.5


def test_packing_and_its_times_round_trip():
    a = chunk((3.0, 5.0), (12.0, 13.0))
    sent, spans = mt._voiced_only(a)
    # Where a moment of the second stretch went, and back again.
    packed_at = spans[1][0] + 0.5
    assert abs(mt.unpacked(packed_at, spans) - (spans[1][1] + 0.5)) < 1e-6
    assert len(sent) < len(a)


# ── the guard's safety net ───────────────────────────────────────────────────

def test_a_line_dated_from_the_start_of_the_chunk_is_moved_onto_its_voice():
    a = chunk((8.0, 11.0))
    raw = [{"start": 0.0, "end": 7.0, "text": "Already on my list, I'll send it over tonight.",
            "avg_logprob": -0.2, "no_speech_prob": 0.05}]
    segs = mt.clean_segments(raw, a)
    assert [s["text"] for s in segs] == [raw[0]["text"]]
    assert 7.5 <= segs[0]["start_s"] <= 8.3 and segs[0]["end_s"] <= 11.6


def test_a_line_over_silence_with_no_free_voice_is_still_dropped():
    a = chunk((8.0, 11.0))
    raw = [{"start": 8.0, "end": 11.0, "text": "Already on my list.", "avg_logprob": -0.2},
           {"start": 14.0, "end": 18.0, "text": "And then we will go through the remaining items one by one.",
            "avg_logprob": -0.2}]
    assert [s["text"] for s in mt.clean_segments(raw, a)] == ["Already on my list."]


def test_a_loop_or_a_lone_sign_off_is_never_moved():
    a = chunk((8.0, 11.0))
    loop = [{"start": 0.0, "end": 7.0, "text": "I'm sorry. " * 20, "avg_logprob": -0.2}]
    assert mt.clean_segments(loop, a) == []
    outro = [{"start": 0.0, "end": 2.0, "text": "Thank you.", "avg_logprob": -0.2, "no_speech_prob": 0.9}]
    assert mt.clean_segments(outro, a) == []


def test_a_long_line_does_not_fit_a_cough():
    a = chunk((8.0, 8.25))                                    # a quarter of a second of sound
    raw = [{"start": 0.0, "end": 7.0, "text": "We agreed the budget for the next quarter is forty thousand pounds.",
            "avg_logprob": -0.2}]
    assert mt.clean_segments(raw, a) == []


def test_an_invented_line_is_not_put_on_speech_another_line_already_holds():
    """A line the model invented over the silence at the start (a subtitle
    credit, in Norwegian) with real speech after it, written down: the
    voice left over at the edges of that speech is not a home for it."""
    a = chunk((5.0, 9.0), (9.6, 11.0))
    raw = [{"start": 0.0, "end": 2.0, "text": "Teksting av Nicolai Winther", "avg_logprob": -0.3},
           {"start": 5.0, "end": 9.0, "text": "The cabinets arrive on the fourteenth.", "avg_logprob": -0.2}]
    assert [s["text"] for s in mt.clean_segments(raw, a)] == ["The cabinets arrive on the fourteenth."]


def test_a_short_invented_line_is_not_put_on_a_long_stretch_of_speech():
    a = chunk((6.0, 16.0))
    raw = [{"start": 0.0, "end": 2.0, "text": "Teksting av Nicolai Winther", "avg_logprob": -0.3}]
    assert mt.clean_segments(raw, a) == []
