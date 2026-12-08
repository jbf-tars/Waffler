"""A line that holds two people (the transcriber's lines do not follow turns:
one can hold the end of one person and the start of the next). Its voice
measurement would average the two into a third, phantom "speaker" (the
accuracy benchmark, 8 Dec 2026: in most meetings with one person too many,
the extra one was made of such lines). Now such a line is cut at a sentence
end where the voice changes, each part measured by itself; with no sentence
end near the change it is measured by its larger side only."""
import numpy as np
import pytest

from src.meetings import speakers as S, voices as V
from src.meetings.store import Store
from tests import _synth_voices as SV

RATE = V.RATE
A, B = SV.speaker(5), SV.speaker(12)          # two voices the built-in measurement tells apart


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "m.db")


def _call(parts):
    """[(voices, seconds each, text)] -> (audio, lines from 0 s). A part with
    two voices is one line holding both, 0.25 s apart."""
    audio, lines, t, seed = [], [], 0.0, 0
    for who, secs, text in parts:
        start = t
        for k, sp in enumerate(who):
            if k:
                audio.append(np.zeros(int(0.25 * RATE), dtype=np.float32))
                t += 0.25
            seed += 1
            audio.append(SV.say(sp, secs, seed=seed))
            t += secs
        lines.append({"start_s": round(start, 3), "end_s": round(t, 3), "text": text, "source": "system",
                      "session_n": 1, "logprob": -0.2})
        audio.append(np.zeros(int(0.4 * RATE), dtype=np.float32))
        t += 0.4
    return np.concatenate(audio), lines


def _label(store, nid, parts, source="system", settings=None):
    audio, lines = _call(parts)
    for ln in lines:
        ln["source"] = source
    per_source = {source: lines}
    S.label_chunk(store, nid, per_source, {source: [(0.0, audio)]}, settings=settings or {},
                  embedder_=V.SpectralEmbedder())
    store.add_chunk_lines(nid, [s for segs in per_source.values() for s in segs], [])
    return per_source[source]


TURNS = [((A,), 4.0, "Morning, shall we start with the numbers?"), ((B,), 4.0, "Yes, I have them here somewhere."),
         ((A,), 4.0, "Great, the first one is the delivery date."), ((B,), 4.0, "That moved to the end of March.")]


def test_the_measurement_finds_where_one_voice_hands_over_to_another():
    e = V.SpectralEmbedder()
    two = np.concatenate([SV.say(A, 2.5, seed=1), np.zeros(4000, np.float32), SV.say(B, 2.5, seed=2)])
    one = np.concatenate([SV.say(A, 2.5, seed=1), np.zeros(4000, np.float32), SV.say(A, 2.5, seed=3)])
    found = e.change(two)
    assert found is not None and found[0] < S.CHANGE_BAR
    assert 2.3 <= found[1] <= 2.9                                  # seconds into the line
    lone = e.change(one)
    assert lone is None or lone[0] >= S.CHANGE_BAR
    assert e.change(SV.say(A, 2.0, seed=4)) is None               # too short to hold two people


def test_a_line_holding_two_people_is_cut_where_the_voice_changes(store):
    nid = store.create_note("Call")["id"]
    lines = _label(store, nid, TURNS + [((A, B), 2.5, "We can ship it on Friday. Friday works for me.")])
    texts = [ln["text"] for ln in lines]
    assert texts[-2:] == ["We can ship it on Friday.", "Friday works for me."]
    first, second = lines[-2], lines[-1]
    assert abs(first["end_s"] - second["start_s"]) < 1e-6 and 20.0 <= first["end_s"] <= 20.5     # A ends at 20.1, B starts at 20.35
    assert first["speaker"] == lines[0]["speaker"] and second["speaker"] == lines[1]["speaker"]
    assert first["speaker"] != second["speaker"]
    S.settle(store, nid)
    page = S.for_page(store, nid)
    assert len([s for s in page["speakers"] if s["side"] == "system"]) == 2
    who = {s["text"]: s["who"] for s in store.segments(nid)}
    assert who["We can ship it on Friday."] == who["Morning, shall we start with the numbers?"]
    assert who["Friday works for me."] == who["Yes, I have them here somewhere."]


def test_with_no_sentence_end_near_the_change_the_line_is_measured_by_its_larger_side(store):
    nid = store.create_note("Call")["id"]
    lines = _label(store, nid, TURNS + [((A, B), 2.5, "we can ship it on friday friday works for me")])
    assert lines[-1]["text"] == "we can ship it on friday friday works for me"          # not cut
    assert lines[-1].get("speaker") in (lines[0]["speaker"], lines[1]["speaker"])
    S.settle(store, nid)
    assert len([s for s in S.for_page(store, nid)["speakers"] if s["side"] == "system"]) == 2


def test_one_voice_with_two_sentences_is_not_cut(store):
    nid = store.create_note("Call")["id"]
    lines = _label(store, nid, TURNS + [((A, A), 2.5, "We can ship it on Friday. Then the rest on Monday.")])
    assert lines[-1]["text"] == "We can ship it on Friday. Then the rest on Monday."
    assert lines[-1]["speaker"] == lines[0]["speaker"]


def test_the_owners_microphone_is_never_cut_when_the_room_is_not_split(store):
    nid = store.create_note("Call")["id"]
    lines = _label(store, nid, TURNS + [((A, B), 2.5, "We can ship it on Friday. Friday works for me.")],
                   source="mic")
    assert len(lines) == len(TURNS) + 1


def test_a_change_search_that_fails_leaves_the_line_whole_and_the_chunk_labelled(store):
    class Broken(V.SpectralEmbedder):
        def change(self, audio):
            raise RuntimeError("measurement failed")
    nid = store.create_note("Call")["id"]
    audio, lines = _call(TURNS)
    S.label_chunk(store, nid, {"system": lines}, {"system": [(0.0, audio)]}, settings={}, embedder_=Broken())
    assert len(lines) == len(TURNS) and all(ln.get("speaker") for ln in lines)
