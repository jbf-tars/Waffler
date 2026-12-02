"""Telling voices apart over the whole meeting (src/meetings/diarize.py and
speakers.py): voices that are alike in absolute terms but unlike each other
in this meeting, one voice never split, lines regrouped when the meeting
ends with the numbers and names kept, unsure lines left unassigned, and
voice names offered only when one name is clearly closest."""
import json
from datetime import datetime, timedelta, timezone

import numpy as np
import pytest

from src.meetings import diarize as D, speakers as S, voices as V
from src.meetings.store import Store
from tests.test_meeting_speakers import FakeVoice, chunk, labels

RATE = 16000


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "m.db")


def _lines(rng, centre, n, noise=0.02):
    return [centre + rng.normal(0, noise, len(centre)) for _ in range(n)]


# ── grouping ────────────────────────────────────────────────────────────────

def test_two_voices_alike_overall_but_unlike_each_other_are_two():
    rng = np.random.default_rng(1)
    common = rng.normal(0, 1, 30)
    a, b = common + rng.normal(0, 0.15, 30), common + rng.normal(0, 0.15, 30)
    assert V.similarity(a, b) > 0.9                 # the old fixed thresholds took them for one
    feats = _lines(rng, a, 8) + _lines(rng, b, 8)
    got = D.cluster(np.array(feats), np.full(16, 4.0))
    assert len(set(got[:8])) == 1 and len(set(got[8:])) == 1 and got[0] != got[8]


def test_one_voice_is_never_split():
    for seed in range(5):
        rng = np.random.default_rng(seed)
        feats = _lines(rng, rng.normal(0, 1, 30), 40, noise=0.1)
        got = D.cluster(np.array(feats), rng.uniform(1, 8, 40), usual_spread=np.full(30, 1.0))
        assert set(got) == {0}, seed


def test_three_voices_are_three():
    rng = np.random.default_rng(3)
    cs = [rng.normal(0, 1, 20) for _ in range(3)]
    feats = sum((_lines(rng, c, 6, noise=0.1) for c in cs), [])
    got = D.cluster(np.array(feats), np.full(18, 3.0))
    assert [len(set(got[i:i + 6])) for i in (0, 6, 12)] == [1, 1, 1] and len(set(got)) == 3


def test_a_short_odd_group_joins_the_voice_it_is_most_like():
    rng = np.random.default_rng(4)
    a, b = rng.normal(0, 1, 20), rng.normal(0, 1, 20)
    feats = _lines(rng, a, 8) + _lines(rng, b, 8) + [a + rng.normal(0, 0.6, 20)]
    secs = np.array([4.0] * 16 + [1.5])
    got = D.cluster(np.array(feats), secs)
    assert len(set(got)) == 2 and got[16] == got[0]


def test_grouping_handles_no_lines_and_one_line():
    assert list(D.cluster(np.zeros((0, 5)), [])) == []
    assert list(D.cluster(np.ones((1, 5)), [3.0])) == [0]


# ── the meeting ─────────────────────────────────────────────────────────────

def _relabel(store, note_id, start, sid):
    with store._write:
        store.db.execute("UPDATE segments SET speaker=? WHERE note_id=? AND start_s=?", (sid, note_id, start))
        store.db.execute("UPDATE speaker_lines SET speaker=? WHERE note_id=? AND start_s=?", (sid, note_id, start))


def test_a_line_given_the_wrong_voice_is_put_right_when_the_meeting_ends(store):
    note = store.create_note("Call")
    chunk(store, note["id"], 0, [(1, 5), (2, 5), (1, 5), (2, 5)])
    _relabel(store, note["id"], 10.0, "s2")          # live, the third line went to the wrong voice
    S.settle(store, note["id"])
    assert labels(store, note["id"]) == ["Speaker 1", "Speaker 2", "Speaker 1", "Speaker 2"]


def test_numbers_and_names_survive_the_regrouping_and_a_resume(store):
    note = store.create_note("Call")
    emb = FakeVoice()
    chunk(store, note["id"], 0, [(1, 5), (2, 5)], emb=emb)
    S.settle(store, note["id"])
    S.rename(store, note["id"], "s2", "Priya")
    chunk(store, note["id"], 20, [(2, 5), (1, 5), (2, 4)], emb=emb)     # the meeting goes on
    S.settle(store, note["id"])
    assert labels(store, note["id"]) == ["Speaker 1", "Priya", "Priya", "Speaker 1", "Priya"]
    assert [s["id"] for s in S.for_page(store, note["id"])["speakers"]] == ["s1", "s2"]


def test_a_short_line_between_two_voices_is_left_unassigned(store):
    note = store.create_note("Call")
    lines = chunk(store, note["id"], 0, [(1, 5), (2, 0.4), (2, 5), (1, 5)])
    assert lines[1].get("speaker", "") == ""          # "Yes." between two people: could be either
    assert labels(store, note["id"])[1] == "Them"


def test_a_short_line_inside_one_voice_goes_with_it(store):
    note = store.create_note("Call")
    lines = chunk(store, note["id"], 0, [(1, 5), (1, 0.4), (1, 5), (2, 5)])
    assert lines[1]["speaker"] == lines[0]["speaker"] == lines[2]["speaker"] != lines[3]["speaker"]


def test_with_one_voice_so_far_a_short_line_is_that_voice(store):
    note = store.create_note("Call")
    chunk(store, note["id"], 0, [(1, 5)])
    lines = chunk(store, note["id"], 20, [(1, 0.5)])
    assert lines[0]["speaker"] == "s1"


def test_a_transcript_made_again_forgets_the_lines_voices(store):
    note = store.create_note("Call")
    chunk(store, note["id"], 0, [(1, 5), (2, 5)])
    assert store.db.execute("SELECT COUNT(*) FROM speaker_lines").fetchone()[0] == 2
    store.replace_transcript(note["id"])
    S.reset(store, note["id"])
    assert store.db.execute("SELECT COUNT(*) FROM speaker_lines").fetchone()[0] == 0


def test_deleting_a_meeting_takes_its_lines_voices(store):
    note = store.create_note("Call")
    chunk(store, note["id"], 0, [(1, 5), (2, 5)])
    store.delete_note(note["id"])
    assert store.db.execute("SELECT COUNT(*) FROM speaker_lines").fetchone()[0] == 0


def test_a_meeting_labelled_before_lines_were_kept_still_settles(store):
    note = store.create_note("Call")
    chunk(store, note["id"], 0, [(1, 5), (2, 5)])
    with store._write:
        store.db.execute("DELETE FROM speaker_lines")
    S.settle(store, note["id"])
    assert labels(store, note["id"]) == ["Speaker 1", "Speaker 2"]


def test_a_regrouped_line_reaches_another_device(store, tmp_path):
    note = store.create_note("Call")
    chunk(store, note["id"], 0, [(1, 5), (2, 5), (1, 5)])
    _relabel(store, note["id"], 10.0, "s2")          # live, the third line went to the wrong voice ...
    other = Store(tmp_path / "other.db")
    other.import_changes(store.export_changes(""))   # ... and the other device has it so
    assert [s["speaker"] for s in other.segments(note["id"])] == ["s1", "s2", "s2"]
    S.settle(store, note["id"])                      # put right here
    other.import_changes(store.export_changes(""))
    assert [s["speaker"] for s in other.segments(note["id"])] == ["s1", "s2", "s1"]


# ── voice memory ────────────────────────────────────────────────────────────

def _named(store, title, vec, name):
    S.ensure(store)
    n = store.create_note(title)
    with store._write:
        store.db.execute("INSERT INTO known_voices(note_id, id, name, voice) VALUES(?,?,?,?)",
                         (n["id"], "s1", name, json.dumps([float(x) for x in vec])))


def _one_voice_meeting(store, vec):
    note = store.create_note("Now")
    S.ensure(store)
    with store._write:
        store.db.execute("INSERT INTO note_speakers(note_id,id,side,n,updated_at) VALUES(?,?,?,?,?)",
                         (note["id"], "s1", "system", 1, "x"))
        store.db.execute("INSERT INTO speaker_voices(note_id,id,side,voice,seconds) VALUES(?,?,?,?,?)",
                         (note["id"], "s1", "system", json.dumps([float(x) for x in vec]), 60.0))
    store.add_segments(note["id"], [{"start_s": 0, "end_s": 5, "text": "hi", "source": "system", "speaker": "s1"}])
    S.settle(store, note["id"])
    return [h["name"] for h in S.for_page(store, note["id"])["speakers"][0]["hints"]]


@pytest.fixture
def trusted(monkeypatch):
    monkeypatch.setattr(S, "MEMORY_KINDS", {""})       # these voices are given straight, with no lines


def test_a_voice_close_to_two_named_people_is_offered_neither(store, trusted):
    v = np.zeros(8, dtype=np.float32)
    v[0] = 1.0
    tom, ann = v.copy(), v.copy()
    tom[1], ann[2] = 0.12, 0.12
    _named(store, "Mon", tom / np.linalg.norm(tom), "Tom")
    _named(store, "Tue", ann / np.linalg.norm(ann), "Ann")
    assert _one_voice_meeting(store, v) == []


def test_a_voice_named_the_same_in_several_meetings_is_offered(store, trusted):
    v = np.zeros(8, dtype=np.float32)
    v[0] = 1.0
    _named(store, "Mon", v, "Tom")
    _named(store, "Tue", v, "Tom")
    other = np.zeros(8, dtype=np.float32)
    other[3] = 1.0
    _named(store, "Wed", other, "Ann")
    assert _one_voice_meeting(store, v) == ["Tom"]


def test_the_spectral_voiceprint_never_offers_a_name_from_another_meeting(store):
    v = np.zeros(8, dtype=np.float32)
    v[0] = 1.0
    _named(store, "Mon", v, "Tom")
    assert _one_voice_meeting(store, v) == []          # measured, not trained: too often wrong


def test_a_voice_heard_only_briefly_is_offered_no_name(store, trusted, monkeypatch):
    v = np.zeros(8, dtype=np.float32)
    v[0] = 1.0
    _named(store, "Mon", v, "Tom")
    monkeypatch.setattr(S, "KNOWN_MIN_S", 120.0)
    assert _one_voice_meeting(store, v) == []


def test_a_device_that_knows_nothing_of_speakers_never_changes_who_said_a_line(store, tmp_path):
    note = store.create_note("Call")
    chunk(store, note["id"], 0, [(1, 5), (2, 5)])
    S.settle(store, note["id"])
    changes = store.export_changes("")
    for n in changes["notes"]:
        n.pop("speakers", None)                       # an older phone: lines, but no speakers
        n["updated_at"] = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(timespec="milliseconds")
        for s in n.get("segments", []):
            s["speaker"] = "s1"
    store.import_changes(changes)
    assert [s["speaker"] for s in store.segments(note["id"])] == ["s1", "s2"]
    changes["notes"][0]["speakers"] = S.export_rows(store, note["id"])     # one that knows them is followed
    changes["notes"][0]["updated_at"] = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(
        timespec="milliseconds")
    store.import_changes(changes)
    assert [s["speaker"] for s in store.segments(note["id"])] == ["s1", "s1"]
