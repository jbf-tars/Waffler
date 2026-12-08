"""A short reply after a pause keeps its own time when only the voiced part
of a chunk goes to the model.

Found by the integration check of one-app (8 Dec 2026), on the accuracy
benchmark. Meetings round two sends the model only the voiced stretches of a
chunk, at most a second of silence between them, and puts the model's times
back where the words were said (transcribe._voiced_only, unpacked). Whisper
starts a line where the line before it ended, so a reply said after a pause
starts in the second of silence that stands for that pause; a start there
was put at the end of the stretch before it. "Exactly." said at 60.8 s was
dated from 54.6 s, a line of 6.7 s with half a second of voice. Speakers
round two (tuned on lines from whole chunks) then measured that line's voice
as mostly the room around it, and made it a speaker of its own: in the
combined benchmark one too many people in four calls the branches had right
(two and three people with office noise or on a phone line, six with music).

A line's start in the silence between two stretches now belongs to the
stretch after it, where its words are; an end there still belongs to the
stretch before it.
"""
import numpy as np
import pytest

from _meeting_fakes import isolate, speech
from meetings import transcribe as mt

RATE = 16000


def chunk(*spans, seconds=20.0):
    rng = np.random.default_rng(3)
    a = rng.normal(0, 0.0004, int(seconds * RATE)).astype(np.float32)
    for s, e in spans:
        a[int(s * RATE):int(e * RATE)] += speech(e - s)
    return a


# Voice said 1.0-6.0 s and 14.0-14.6 s, packed as _voiced_only packs it: each
# stretch with 0.3 s of room either side, a second of silence between them.
SPANS = [(0.0, 0.7, 5.6), (6.6, 13.7, 1.2)]


def seg(start, end, text="x"):
    return {"start": start, "end": end, "text": text}


def test_a_line_starting_after_the_voice_of_one_stretch_begins_where_its_words_are():
    in_room = mt._times_back([seg(5.35, 7.4)], SPANS)[0]       # just after the voice, in its 0.3 s of room
    in_pause = mt._times_back([seg(6.2, 7.4)], SPANS)[0]       # in the second that stands for the pause
    for line in (in_room, in_pause):
        assert line["start"] == pytest.approx(13.7) and line["end"] == pytest.approx(14.5)


def test_lines_inside_one_stretch_and_ends_keep_their_times():
    a, b = mt._times_back([seg(0.4, 5.3), seg(6.9, 7.6)], SPANS)
    assert (a["start"], a["end"]) == (pytest.approx(1.1), pytest.approx(6.0))
    assert (b["start"], b["end"]) == (pytest.approx(14.0), pytest.approx(14.7))
    whole = mt._times_back([seg(0.4, 7.6)], SPANS)[0]           # a line over both: begins in the first
    assert whole["start"] == pytest.approx(1.1)
    ends_in_pause = mt._times_back([seg(3.0, 6.2)], SPANS)[0]   # an end in the pause: the stretch before
    assert ends_in_pause["end"] == pytest.approx(6.3)


def test_a_line_after_the_last_stretch_or_within_the_room_is_left_alone():
    assert mt._times_back([seg(7.7, 7.8)], SPANS)[0]["start"] == pytest.approx(14.8)
    room_only = mt._times_back([seg(5.4, 5.55)], SPANS)[0]      # starts and ends in the room: not moved
    assert room_only["start"] == pytest.approx(6.1)


def test_plus_parts_keep_their_own_rule():
    """Plus packs whole chunks (recorder._packed), no room around voice:
    its mapping (unpacked) is as it was."""
    assert mt.unpacked(6.2, SPANS) == pytest.approx(6.3)


class ContiguousModel:
    """As Whisper writes lines: each starts where the one before it ended."""

    def __call__(self, audio, language=None, prompt=None, background=False):
        mask = mt.voiced_mask(audio)
        idx = np.flatnonzero(mask)
        # the two voiced runs of what was sent, in its own time
        w = 0.03
        runs, start = [], idx[0]
        for a, b in zip(idx, idx[1:]):
            if (b - a) * w > 1.0:                       # the pause, not the gaps inside a line
                runs.append((start * w, (a + 1) * w))
                start = b
        runs.append((start * w, (idx[-1] + 1) * w))
        first, second = runs[0], runs[-1]
        return [{"start": first[0], "end": first[1], "text": "Their finance director said anything over twenty "
                 "thousand needs board approval.", "avg_logprob": -0.2, "no_speech_prob": 0.05},
                {"start": first[1], "end": second[1], "text": "Exactly.", "avg_logprob": -0.2,
                 "no_speech_prob": 0.05}]


@pytest.fixture
def local(monkeypatch):
    isolate(monkeypatch)
    monkeypatch.setattr(mt.local_stt, "transcribe_segments", ContiguousModel())


def test_a_reply_after_a_pause_is_dated_where_it_was_said(local):
    segs = mt.transcribe(chunk((1.0, 6.0), (14.0, 14.5)), {"transcribe_provider": "local"})
    reply = next(s for s in segs if s["text"] == "Exactly.")
    assert reply["start_s"] >= 13.5, f"dated from {reply['start_s']:.1f} s, said at 14.0 s"
    assert reply["end_s"] - reply["start_s"] < 2.0
    first = segs[0]
    assert 0.5 <= first["start_s"] <= 1.1 and first["end_s"] <= 6.5


def test_with_a_key_too(monkeypatch):
    isolate(monkeypatch)
    model = ContiguousModel()
    monkeypatch.setattr(mt, "_call_openai_compatible",
                        lambda audio, key, base, m, lang, prompt="": model(audio))
    monkeypatch.setattr(mt.keys, "get_key", lambda p: "test-not-a-real-key" if p == "groq" else None)
    segs = mt.transcribe(chunk((1.0, 6.0), (14.0, 14.5)), {})
    reply = next(s for s in segs if s["text"] == "Exactly.")
    assert reply["start_s"] >= 13.5
