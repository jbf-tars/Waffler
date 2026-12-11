"""Speakers in a meeting (src/meetings/speakers.py): voices told apart chunk
by chunk, names given once for the whole meeting, suggestions that are only
offered, and sync with devices that know nothing of speakers."""
import json

import numpy as np
import pytest

from src.meetings import links, speakers as S, voices as V
from src.meetings.store import Store

RATE = 16000


class FakeVoice(V.Embedder):
    """A voice is a constant level in the audio: 0.1 is voice 1, 0.2 voice 2.
    Its voiceprint is that voice's direction plus a little noise; silence and
    clips under 0.8 s give none, as the real ones do."""
    name = "fake"

    def __init__(self, noise=0.05, seed=0):
        self.noise, self.rng = noise, np.random.default_rng(seed)

    def embed(self, audio):
        if audio is None or len(audio) < 0.8 * RATE or float(np.abs(audio).mean()) < 0.01:
            return None
        k = int(round(float(np.abs(audio).mean()) * 10))
        v = np.zeros(8, dtype=np.float32)
        v[k % 8] = 1.0
        v += self.rng.normal(0, self.noise, 8).astype(np.float32)
        return v / np.linalg.norm(v)


def talk(*turns):
    """[(voice, seconds)] -> (audio, lines with times from 0)."""
    pieces, lines, t = [], [], 0.0
    for voice, secs in turns:
        pieces.append(np.full(int(secs * RATE), voice / 10, dtype=np.float32))
        lines.append({"start_s": t, "end_s": t + secs, "text": f"voice {voice} talking", "source": "system",
                      "session_n": 1})
        t += secs
    return np.concatenate(pieces), lines


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "m.db")


def chunk(store, note_id, start, turns, source="system", emb=None, settings=None):
    audio, lines = talk(*turns)
    for ln in lines:
        ln["start_s"] += start
        ln["end_s"] += start
        ln["source"] = source
    S.label_chunk(store, note_id, {source: lines}, {source: [(start, audio)]},
                  settings=settings or {}, embedder_=emb or FakeVoice())
    store.add_segments(note_id, lines)
    return lines


def labels(store, note_id):
    return [s["who"] for s in store.segments(note_id)]


# ── telling voices apart ────────────────────────────────────────────────────

def test_two_voices_on_a_call_become_speaker_1_and_2_and_stay_so_across_chunks(store):
    note = store.create_note("Call")
    emb = FakeVoice()
    chunk(store, note["id"], 0, [(1, 5), (2, 6), (1, 4)], emb=emb)
    chunk(store, note["id"], 20, [(2, 5), (1, 3), (2, 8)], emb=emb)       # the next chunk
    S.settle(store, note["id"])
    assert labels(store, note["id"]) == ["Speaker 1", "Speaker 2", "Speaker 1",
                                         "Speaker 2", "Speaker 1", "Speaker 2"]


def test_voices_are_remembered_by_the_store_not_the_process(store, tmp_path):
    note = store.create_note("Call")
    chunk(store, note["id"], 0, [(1, 5), (2, 5)])
    again = Store(tmp_path / "m.db")                     # Waffler restarted mid-meeting
    chunk(again, note["id"], 20, [(2, 5), (1, 5)])
    assert labels(again, note["id"]) == ["Speaker 1", "Speaker 2", "Speaker 2", "Speaker 1"]


def test_a_short_line_after_another_voice_is_left_unassigned(store):
    note = store.create_note("Call")
    chunk(store, note["id"], 0, [(1, 5), (2, 5)])
    lines = chunk(store, note["id"], 20, [(2, 4), (1, 0.4)])       # "Yes." is too short to judge
    assert not lines[1].get("speaker")                             # a reply: could be anyone, so "Them"
    assert labels(store, note["id"])[-1] == "Them"


def test_a_chunk_with_nothing_to_judge_is_left_unassigned_when_two_voices_were_heard(store):
    note = store.create_note("Call")
    chunk(store, note["id"], 0, [(1, 5), (2, 5)])
    lines = chunk(store, note["id"], 20, [(1, 0.5)])
    assert not lines[0].get("speaker")


def test_a_short_unlike_line_does_not_start_a_new_speaker(store):
    note = store.create_note("Call")
    chunk(store, note["id"], 0, [(1, 5)])
    lines = chunk(store, note["id"], 20, [(3, 1.2)])                # too short to be someone new
    assert lines[0]["speaker"] == "s1"


def test_one_voice_split_in_two_is_joined_when_the_meeting_ends(store):
    note = store.create_note("Call")
    chunk(store, note["id"], 0, [(1, 6)])
    # The same voice heard far off once (a bad line): it became a second speaker...
    with store._write:
        store.db.execute("INSERT INTO note_speakers(note_id,id,side,n,updated_at) VALUES(?,?,?,?,?)",
                         (note["id"], "s2", "system", 2, "x"))
        v = store.db.execute("SELECT voice FROM speaker_voices WHERE id='s1'").fetchone()["voice"]
        store.db.execute("INSERT INTO speaker_voices(note_id,id,side,voice,seconds) VALUES(?,?,?,?,?)",
                         (note["id"], "s2", "system", v, 3.0))
    store.add_segments(note["id"], [{"start_s": 7, "end_s": 9, "text": "more", "source": "system",
                                     "speaker": "s2"}])
    S.settle(store, note["id"])
    assert labels(store, note["id"]) == ["Speaker 1", "Speaker 1"]


def test_numbers_are_made_1_2_3_again_in_order_heard(store):
    note = store.create_note("Call")
    chunk(store, note["id"], 0, [(1, 5), (2, 5), (3, 5)])
    with store._write:
        store.db.execute("UPDATE note_speakers SET merged_into='s1' WHERE id='s2'")
    S.settle(store, note["id"])
    assert labels(store, note["id"]) == ["Speaker 1", "Speaker 1", "Speaker 2"]


def test_the_microphone_stays_me_unless_the_room_is_split(store):
    note = store.create_note("Room")
    lines = chunk(store, note["id"], 0, [(1, 5), (2, 5)], source="mic")
    assert all(not ln.get("speaker") for ln in lines)
    assert labels(store, note["id"]) == ["Me", "Me"]


def test_a_split_room_marks_the_voice_heard_most_as_me(store):
    note = store.create_note("Room")
    on = {"split_room_voices": True}
    chunk(store, note["id"], 0, [(2, 3), (1, 8), (2, 2)], source="mic", settings=on)
    chunk(store, note["id"], 20, [(1, 9)], source="mic", settings=on)
    S.settle(store, note["id"])
    assert labels(store, note["id"]) == ["Speaker 1", "Me", "Speaker 1", "Me"]


def test_splitting_the_call_can_be_turned_off(store):
    note = store.create_note("Call")
    lines = chunk(store, note["id"], 0, [(1, 5), (2, 5)], settings={"split_call_voices": False})
    assert all(not ln.get("speaker") for ln in lines)
    assert labels(store, note["id"]) == ["Them", "Them"]


def test_labelling_never_raises(store):
    class Broken(V.Embedder):
        def embed(self, audio):
            raise RuntimeError("no")
    note = store.create_note("Call")
    lines = chunk(store, note["id"], 0, [(1, 5)], emb=Broken())
    assert labels(store, note["id"]) == ["Them"] and not lines[0].get("speaker")


# ── meetings from before, and text for notes and Ask ────────────────────────

def test_a_meeting_from_before_still_reads_me_and_them(store):
    note = store.create_note("Old")
    store.add_segments(note["id"], [
        {"start_s": 0, "end_s": 2, "text": "Hello.", "source": "mic"},
        {"start_s": 2, "end_s": 4, "text": "Hi there.", "source": "system"}])
    assert store.transcript_text(note["id"]) == "Me: Hello.\nThem: Hi there."
    assert [s["speaker"] for s in store.segments(note["id"])] == ["", ""]
    assert S.for_page(store, note["id"]) == {"speakers": [], "speaker_picks": []}


def test_transcript_text_and_numbered_transcript_use_names(store):
    note = store.create_note("Call")
    chunk(store, note["id"], 0, [(1, 5), (2, 5), (1, 3)])
    S.settle(store, note["id"])
    S.rename(store, note["id"], "s2", "Priya")
    text = store.transcript_text(note["id"])
    assert text.splitlines() == ["Speaker 1: voice 1 talking", "Priya: voice 2 talking",
                                 "Speaker 1: voice 1 talking"]
    numbered, turns = links.numbered_transcript(store.segments(note["id"]))
    assert "] Priya: voice 2 talking" in numbered and len(turns) == 3


# ── names ───────────────────────────────────────────────────────────────────

def test_renaming_applies_to_the_whole_meeting_and_the_notes(store):
    note = store.create_note("Call")
    chunk(store, note["id"], 0, [(1, 5), (2, 5)])
    chunk(store, note["id"], 20, [(2, 5)])
    S.settle(store, note["id"])
    store.update_note(note["id"], summary="### Next steps\n- Speaker 2 will send the deck.\n- Speaker 12 is not her.")
    page = S.rename(store, note["id"], "s2", "  Priya  ")
    assert labels(store, note["id"]) == ["Speaker 1", "Priya", "Priya"]
    assert [s["label"] for s in page["speakers"]] == ["Speaker 1", "Priya"]
    summary = store.get_note(note["id"])["summary"]
    assert "- Priya will send the deck." in summary and "Speaker 12 is not her" in summary
    S.rename(store, note["id"], "s2", "Priya Shah")             # a spelling fixed later
    assert "- Priya Shah will send the deck." in store.get_note(note["id"])["summary"]


def test_a_name_another_speaker_has_joins_the_two(store):
    note = store.create_note("Call")
    chunk(store, note["id"], 0, [(1, 5), (2, 5), (3, 5)])
    S.settle(store, note["id"])
    S.rename(store, note["id"], "s1", "Priya")
    page = S.rename(store, note["id"], "s3", "priya")
    assert labels(store, note["id"]) == ["Priya", "Speaker 2", "Priya"]
    assert [s["label"] for s in page["speakers"]] == ["Priya", "Speaker 2"]


def test_taking_a_name_off_goes_back_to_the_number(store):
    note = store.create_note("Call")
    chunk(store, note["id"], 0, [(1, 5)])
    S.settle(store, note["id"])
    S.rename(store, note["id"], "s1", "Priya")
    S.rename(store, note["id"], "s1", "")
    assert labels(store, note["id"]) == ["Speaker 1"]


def test_renaming_a_speaker_the_meeting_does_not_have(store):
    note = store.create_note("Call")
    with pytest.raises(KeyError):
        S.rename(store, note["id"], "s9", "Priya")


def test_a_named_voice_is_offered_in_a_later_meeting_and_never_applied(store, monkeypatch):
    from src.meetings import people_memory as PM                    # as a trained model's voiceprints,
    monkeypatch.setitem(PM.CALIBRATION, "fake",                     # with a calibration that only offers
                        {**PM.CALIBRATION["model"], "confident": None, "min_s": 5.0, "sample_min_s": 5.0})
    store.set_settings({PM.SETTING: True})                          # the person turned recognising on
    first = store.create_note("Monday")
    chunk(store, first["id"], 0, [(1, 5), (2, 6)], emb=FakeVoice(noise=0.01))
    S.settle(store, first["id"])
    S.rename(store, first["id"], "s2", "Priya")
    later = store.create_note("Tuesday")
    chunk(store, later["id"], 0, [(3, 5), (2, 6)], emb=FakeVoice(noise=0.01, seed=4))
    S.settle(store, later["id"])
    page = S.for_page(store, later["id"])
    two = next(s for s in page["speakers"] if s["id"] == "s2")
    assert two["label"] == "Speaker 2" and two["name"] == ""                   # not applied
    assert [h["name"] for h in two["hints"]] == ["Priya"] and two["hints"][0]["why"] == "voice"
    assert not next(s for s in page["speakers"] if s["id"] == "s1")["hints"]


def test_calendar_offers_the_one_other_person_for_the_one_voice(store):
    from src.meetings import people
    note = store.create_note("1:1")
    people.set_people(store, note["id"], [{"name": "Priya Shah", "email": "p@example.com"},
                                          {"name": "James", "email": "j@example.com", "me": True}], "calendar")
    chunk(store, note["id"], 0, [(1, 5)])
    S.settle(store, note["id"])
    page = S.for_page(store, note["id"])
    assert page["speaker_picks"] == ["Priya Shah"]
    assert page["speakers"][0]["hints"] == [{"name": "Priya Shah", "why": "calendar",
                                             "evidence": "The only other person invited.", "segment_id": ""}]
    S.dismiss(store, note["id"], "s1", "Priya Shah")
    assert S.for_page(store, note["id"])["speakers"][0]["hints"] == []
    S.settle(store, note["id"])                                   # not offered again
    assert S.for_page(store, note["id"])["speakers"][0]["hints"] == []


def test_names_from_what_was_said_need_a_real_quote(store):
    note = store.create_note("Call")
    audio, lines = talk((1, 5), (2, 5), (3, 5))
    lines[0]["text"] = "Morning all, Priya here from finance."
    lines[1]["text"] = "Thanks. Tom, can you start?"
    lines[2]["text"] = "Sure, the numbers are in."
    S.label_chunk(store, note["id"], {"system": lines}, {"system": [(0, audio)]}, settings={},
                  embedder_=FakeVoice())
    store.add_segments(note["id"], lines)
    S.settle(store, note["id"])
    asked = {}

    def ask(system, user):
        asked["user"] = user
        return json.dumps([
            {"speaker": "Speaker 1", "name": "Priya", "line": "Priya here from finance"},
            {"speaker": "Speaker 3", "name": "Tom", "line": "Tom, can you start? Sure, the numbers are in"},
            {"speaker": "Speaker 2", "name": "Sam", "line": "Sam speaking"},              # not said
            {"speaker": "Me", "name": "James", "line": "Morning all"}])
    assert S.suggest_from_transcript(store, note["id"], ask) == 2
    assert "Speaker 1: Morning all, Priya here from finance." in asked["user"]
    page = {s["id"]: s for s in S.for_page(store, note["id"])["speakers"]}
    assert page["s1"]["hints"][0]["name"] == "Priya" and page["s1"]["hints"][0]["why"] == "said"
    assert page["s1"]["hints"][0]["segment_id"] == store.segments(note["id"])[0]["id"]
    assert page["s3"]["hints"][0]["name"] == "Tom"
    assert page["s2"]["hints"] == []
    assert all(s["name"] == "" for s in page.values())                              # only offered


def test_a_reply_that_is_not_json_offers_nothing(store):
    note = store.create_note("Call")
    chunk(store, note["id"], 0, [(1, 5)])
    assert S.suggest_from_transcript(store, note["id"], lambda s, u: "I am not sure.") == 0


# ── stored, synced, deleted ─────────────────────────────────────────────────

def test_sync_carries_speakers_and_names_to_another_device(store, tmp_path):
    note = store.create_note("Call")
    chunk(store, note["id"], 0, [(1, 5), (2, 5)])
    S.settle(store, note["id"])
    S.rename(store, note["id"], "s2", "Priya")
    other = Store(tmp_path / "other.db")
    other.import_changes(store.export_changes(""))
    assert labels(other, note["id"]) == ["Speaker 1", "Priya"]
    S.rename(other, note["id"], "s1", "Tom")                       # named over there, later
    store.import_changes(other.export_changes(""))
    assert labels(store, note["id"]) == ["Tom", "Priya"]


def test_a_device_that_knows_nothing_of_speakers_still_syncs(store, tmp_path):
    note = store.create_note("Call")
    chunk(store, note["id"], 0, [(1, 5), (2, 5)])
    changes = store.export_changes("")
    for n in changes["notes"]:                                    # an old device's copy
        n.pop("speakers")
        for s in n["segments"]:
            s.pop("speaker")
    other = Store(tmp_path / "other.db")
    other.import_changes(changes)
    assert labels(other, note["id"]) == ["Them", "Them"]
    # ... and what this device sends back is the same note, with its speakers.
    store.import_changes(other.export_changes(""))
    assert labels(store, note["id"]) == ["Speaker 1", "Speaker 2"]


def test_bad_speaker_rows_from_sync_are_skipped(store):
    note = store.create_note("Call")
    n = S.take_rows(store, note["id"], [
        {"id": "s1", "name": "Priya", "updated_at": "2026-12-01T10:00:00+00:00", "side": "system", "n": 1},
        {"id": "../x", "name": "bad", "updated_at": "2026-12-01T10:00:00+00:00"},
        {"id": "s2", "name": "x", "updated_at": 5},
        {"id": "s3", "merged_into": "s3", "updated_at": "2026-12-01T10:00:00+00:00"},
        "nonsense"])
    assert n == 1 and list(S.rows(store, note["id"])) == ["s1"]
    assert S.take_rows(store, note["id"], "nonsense") == 0
    store.add_segments(note["id"], [{"start_s": 0, "end_s": 1, "text": "x", "source": "system",
                                     "speaker": "'; DROP"}])
    assert store.segments(note["id"])[0]["speaker"] == ""


def test_deleting_a_meeting_takes_its_speakers_voices_and_hints(store):
    note = store.create_note("Call")
    chunk(store, note["id"], 0, [(1, 5), (2, 5)])
    S.settle(store, note["id"])
    S.rename(store, note["id"], "s1", "Priya")
    store.delete_note(note["id"])
    for table in ("note_speakers", "speaker_voices", "speaker_hints", "known_voices"):
        assert store.db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0, table
    assert store.export_changes("")["notes"][0].get("speakers") is None   # a tombstone says nothing


def test_delete_all_my_data_takes_every_voice(store):
    note = store.create_note("Call")
    chunk(store, note["id"], 0, [(1, 5)])
    S.settle(store, note["id"])
    S.rename(store, note["id"], "s1", "Priya")
    store.wipe()
    for table in ("note_speakers", "speaker_voices", "known_voices"):
        assert store.db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0, table


def test_a_transcript_made_again_starts_the_voices_over_with_new_ids(store):
    note = store.create_note("Call")
    chunk(store, note["id"], 0, [(1, 5), (2, 5)])
    S.settle(store, note["id"])
    S.rename(store, note["id"], "s1", "Priya")
    store.replace_transcript(note["id"])
    S.reset(store, note["id"])
    chunk(store, note["id"], 0, [(2, 5), (1, 5)])
    S.settle(store, note["id"])
    assert labels(store, note["id"]) == ["Speaker 1", "Speaker 2"]     # no old name on a new voice
    assert [s["id"] for s in S.for_page(store, note["id"])["speakers"]] == ["s3", "s4"]


# ── the real voiceprint ─────────────────────────────────────────────────────

def _voice(f0, formant, seconds=3.0, seed=0):
    """A buzzy vowel-like sound: a pitch and a resonance, like a voice."""
    rng = np.random.default_rng(seed)
    t = np.arange(int(seconds * RATE)) / RATE
    wave = sum(np.sin(2 * np.pi * f0 * k * t) / k for k in range(1, 30) if f0 * k < 7000)
    # A two-pole resonator at the formant, y[n] = x[n] - a1*y[n-1] - a2*y[n-2].
    # Written out here (it is what scipy.signal.lfilter([1], [1, a1, a2], x)
    # computes) so the suite needs nothing the requirements files do not install.
    r, w = 0.97, 2 * np.pi * formant / RATE
    a1, a2 = -2 * r * np.cos(w), r * r
    out = np.empty(len(wave), dtype=np.float64)
    y1 = y2 = 0.0
    for n, x in enumerate(wave.tolist()):
        y = x - a1 * y1 - a2 * y2
        out[n] = y
        y2, y1 = y1, y
    out = out / np.abs(out).max() * 0.3 * (0.6 + 0.4 * np.sin(2 * np.pi * 3 * t) ** 2)
    return (out + rng.normal(0, 0.002, len(t))).astype(np.float32)


def test_spectral_voiceprint_tells_a_low_voice_from_a_high_one():
    e = V.SpectralEmbedder()
    low1, low2 = e.embed(_voice(110, 700, seed=1)), e.embed(_voice(112, 700, seed=2))
    high = e.embed(_voice(230, 1400, seed=3))
    # Made-up tones are far from real speech, so only the order is checked
    # here; the thresholds were set on speech (voices.py).
    assert V.similarity(low1, low2) > S.JOIN
    assert V.similarity(low1, high) < V.similarity(low1, low2) - 0.15
    assert abs(float(np.linalg.norm(low1)) - 1.0) < 1e-4


def test_spectral_voiceprint_needs_some_speech():
    e = V.SpectralEmbedder()
    assert e.embed(np.zeros(RATE * 3, dtype=np.float32)) is None
    assert e.embed(_voice(120, 700, seconds=0.5)) is None
    assert e.embed(np.zeros(10, dtype=np.float32)) is None


def test_a_trained_model_is_used_through_the_same_interface():
    class Session:
        def __init__(self):
            self.seen = None

        def get_inputs(self):
            return [type("I", (), {"name": "feats"})()]

        def run(self, _, feeds):
            self.seen = feeds["feats"]
            return [np.array([[3.0, 4.0]])]
    s = Session()
    out = V.OnnxEmbedder(s).embed(_voice(120, 700))
    assert s.seen.shape[0] == 1 and s.seen.shape[2] == 80
    assert np.allclose(out, [0.6, 0.8])


def test_without_a_model_file_the_spectral_voiceprint_is_used(monkeypatch, tmp_path):
    monkeypatch.setattr(V, "model_path", lambda: tmp_path / "none.onnx")
    assert isinstance(V.default_embedder(), V.SpectralEmbedder)


def test_a_renamed_line_of_the_notes_keeps_its_link_to_the_transcript(store):
    note = store.create_note("Call")
    chunk(store, note["id"], 0, [(1, 5), (2, 5)])
    S.settle(store, note["id"])
    segs = store.segments(note["id"])
    links.save(store, note["id"], {links.line_key("- Speaker 2 will send the deck."): [segs[1]["id"]]})
    store.update_note(note["id"], summary="### Next\n- Speaker 2 will send the deck.")
    assert list(links.for_note(store, note["id"])) == [links.line_key("Speaker 2 will send the deck.")]
    S.rename(store, note["id"], "s2", "Priya")
    got = links.for_note(store, note["id"])
    assert list(got) == [links.line_key("Priya will send the deck.")] and got[list(got)[0]][0]["id"] == segs[1]["id"]


def test_a_voice_that_says_a_name_is_not_offered_as_that_person(store):
    """"Thanks Tom" is said TO Tom: the voice saying it is not Tom, and a
    voice that names someone is only that person when it introduces itself
    (8 Dec 2026: a made-up picture showed the mistake the code allowed)."""
    note = store.create_note("Call")
    audio, lines = talk((1, 5), (2, 5), (3, 5), (2, 5))
    lines[0]["text"] = "So can we still launch on the fourteenth?"
    lines[1]["text"] = "Thanks Tom. It gives us room to plan."
    lines[2]["text"] = "Priya, what do you need from design?"
    lines[3]["text"] = "Just the final copy by Friday."
    S.label_chunk(store, note["id"], {"system": lines}, {"system": [(0, audio)]}, settings={},
                  embedder_=FakeVoice())
    store.add_segments(note["id"], lines)
    S.settle(store, note["id"])

    def ask(system, user):
        return json.dumps([
            {"speaker": "Speaker 2", "name": "Tom", "line": "Thanks Tom. It gives us room"},     # says it TO Tom
            {"speaker": "Speaker 3", "name": "Priya", "line": "Priya, what do you need"},        # asks Priya
            {"speaker": "Speaker 2", "name": "Priya", "line": "Priya, what do you need from design? Just the final copy"}])
    assert S.suggest_from_transcript(store, note["id"], ask) == 1
    page = {s["id"]: s for s in S.for_page(store, note["id"])["speakers"]}
    assert [h["name"] for h in page["s2"]["hints"]] == ["Priya"]       # answered straight after being asked
    assert page["s2"]["hints"][0]["segment_id"] == store.segments(note["id"])[2]["id"]
    assert page["s3"]["hints"] == []
    assert all(h["name"] != "Tom" for s in page.values() for h in s["hints"])
