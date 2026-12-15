"""Others in the room (src/meetings/speakers.py, _find_room): the microphone
is not split chunk by chunk; its lines are measured and kept, and when the
meeting ends it is split only when another voice there is substantial and
takes turns with the owner. A meeting with the owner alone stays "Me". A
past meeting's speakers can be found again from its kept audio, on the
person's click, without touching its notes."""
import numpy as np
import pytest

from src.meetings import speakers as S
from src.meetings.store import Store

from test_meeting_speakers import FakeVoice, talk

RATE = 16000


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "m.db")


def mic(store, note_id, start, turns, emb, settings=None):
    audio, lines = talk(*turns)
    for ln in lines:
        ln["start_s"] += start
        ln["end_s"] += start
        ln["source"] = "mic"
    S.label_chunk(store, note_id, {"mic": lines}, {"mic": [(start, audio)]},
                  settings=settings or {}, embedder_=emb)
    store.add_segments(note_id, lines)
    return lines, audio


def meeting(store, chunks, emb=None, settings=None, title="Room"):
    """`chunks`: [[(voice, seconds)]], one after another (each about 20-30 s,
    as the recorder cuts them). Returns the note id."""
    emb = emb or FakeVoice()
    note = store.create_note(title)
    t = 0.0
    for turns in chunks:
        mic(store, note["id"], t, turns, emb, settings)
        t += sum(s for _, s in turns) + 1.0
    return note["id"]


def who(store, note_id):
    return [s["who"] for s in store.segments(note_id)]


def conversation(minutes=4):
    """The owner (voice 1) and a guest (voice 2) taking turns."""
    return [[(1, 8), (2, 6), (1, 7), (2, 5)] for _ in range(int(minutes * 60 / 27))]


# ── found when the meeting ends ─────────────────────────────────────────────

def test_an_in_person_meeting_reads_me_until_it_ends_then_me_and_speaker_1(store):
    nid = meeting(store, conversation())
    assert set(who(store, nid)) == {"Me"}, "nothing changes while it records"
    S.settle(store, nid)
    lines = store.segments(nid)
    assert {s["who"] for s in lines} == {"Me", "Speaker 1"}
    assert all(s["who"] == ("Me" if "voice 1" in s["text"] else "Speaker 1") for s in lines)


def test_the_owner_alone_stays_me(store):
    nid = meeting(store, [[(1, 9), (1, 8), (1, 7)] for _ in range(10)])
    S.settle(store, nid)
    assert set(who(store, nid)) == {"Me"}
    assert S.for_page(store, nid)["speakers"] == []


def test_a_stretch_where_the_owner_sounds_different_is_not_another_person(store):
    # Voice 3: the owner heard differently for four minutes (music on, say):
    # nobody takes turns with them, so it is the owner still.
    owner = [[(1, 9), (1, 8), (1, 7)] for _ in range(6)]
    other = [[(3, 9), (3, 8), (3, 7)] for _ in range(10)]
    nid = meeting(store, owner + other + owner)
    S.settle(store, nid)
    assert set(who(store, nid)) == {"Me"}


def test_a_voice_heard_a_little_is_not_enough(store):
    # A few words from someone passing: below the bars (ROOM_MIN_S).
    chunks = [[(1, 9), (1, 8), (1, 7)] for _ in range(10)]
    chunks[3] = [(1, 9), (2, 4), (1, 8)]
    chunks[6] = [(1, 9), (2, 3), (1, 8)]
    nid = meeting(store, chunks)
    S.settle(store, nid)
    assert set(who(store, nid)) == {"Me"}


def test_on_a_call_the_microphone_needs_much_more_to_be_split(store):
    # The other side speaks through the computer: a voice at the microphone
    # with a tenth of its speech is far more likely the owner heard oddly.
    note = store.create_note("Call")
    nid = note["id"]
    emb = FakeVoice()
    t = 0.0
    for i in range(10):
        turns = [(1, 9), (1, 8), (2, 3)] if i % 2 else [(1, 9), (1, 8), (1, 7)]
        mic(store, nid, t, turns, emb)
        audio, lines = talk((5, 10), (6, 10))
        for ln in lines:
            ln["start_s"] += t
            ln["end_s"] += t
        S.label_chunk(store, nid, {"system": lines}, {"system": [(t, audio)]}, settings={}, embedder_=emb)
        store.add_segments(nid, lines)
        t += 30.0
    S.settle(store, nid)
    assert {s["who"] for s in store.segments(nid) if s["source"] == "mic"} == {"Me"}
    assert {s["who"] for s in store.segments(nid) if s["source"] == "system"} == {"Speaker 1", "Speaker 2"}


def test_turned_off_nothing_is_kept_and_everything_is_me(store):
    off = {S.FIND_ROOM: False}
    nid = meeting(store, conversation(), settings=off)
    S.settle(store, nid)
    assert set(who(store, nid)) == {"Me"}
    assert not store.db.execute("SELECT 1 FROM speaker_lines WHERE note_id=?", (nid,)).fetchone()


def test_the_voice_heard_most_is_me(store):
    # The guest (voice 2) takes turns but the owner talks more.
    nid = meeting(store, [[(2, 5), (1, 9), (2, 4), (1, 9)] for _ in range(9)])
    S.settle(store, nid)
    assert all(s["who"] == ("Me" if "voice 1" in s["text"] else "Speaker 1") for s in store.segments(nid))


def test_names_and_the_writer_work_on_people_found_in_the_room(store):
    nid = meeting(store, conversation())
    S.settle(store, nid)
    guest = next(s for s in S.for_page(store, nid)["speakers"] if not s["me"])
    assert guest["side"] == "mic" and guest["label"] == "Speaker 1"
    S.rename(store, nid, guest["id"], "Sarah")
    assert {s["who"] for s in store.segments(nid)} == {"Me", "Sarah"}
    text = store.transcript_text(nid)
    assert "Me: voice 1 talking" in text and "Sarah: voice 2 talking" in text
    for_writer = S.for_writer(store, nid, store.segments(nid))
    assert {s["who"] for s in for_writer} == {"Me", "Sarah"}


def test_a_meeting_resumed_after_others_were_found_keeps_them(store):
    emb = FakeVoice()
    nid = meeting(store, conversation(), emb=emb)
    S.settle(store, nid)
    lines, _ = mic(store, nid, 1000.0, [(2, 6), (1, 8)], emb)
    assert [ln.get("speaker") for ln in lines][0], "the guest is told apart at once now"
    S.settle(store, nid)
    assert who(store, nid)[-2:] == ["Speaker 1", "Me"]


def test_settling_again_changes_nothing(store):
    nid = meeting(store, conversation())
    S.settle(store, nid)
    before = [(s["id"], s["speaker"]) for s in store.segments(nid)]
    S.settle(store, nid)
    assert [(s["id"], s["speaker"]) for s in store.segments(nid)] == before


def test_the_old_setting_still_splits_chunk_by_chunk(store):
    on = {S.SPLIT_ROOM: True}
    note = store.create_note("Room")
    lines, _ = mic(store, note["id"], 0, [(1, 8), (2, 6)], FakeVoice(), on)
    assert all(ln.get("speaker") for ln in lines)


# ── found again, for a meeting recorded before ──────────────────────────────

def _old_meeting(store, chunks):
    """A meeting recorded before the room was looked at: its lines, no
    measurements, and its audio kept chunk by chunk."""
    note = store.create_note("Before")
    t, kept = 0.0, []
    for turns in chunks:
        audio, lines = talk(*turns)
        for ln in lines:
            ln["start_s"] += t
            ln["end_s"] += t
            ln["source"] = "mic"
        store.add_segments(note["id"], lines)
        kept.append((t, lambda a=audio: a))
        t += sum(s for _, s in turns) + 1.0
    return note["id"], kept


@pytest.fixture
def fake_voice():
    S._EMBEDDER = FakeVoice()
    yield
    S._EMBEDDER = None


def test_a_past_meeting_finds_its_people_from_its_audio_and_keeps_its_notes(store, fake_voice):
    nid, kept = _old_meeting(store, conversation())
    store.update_note(nid, summary="### Plan\n- Me to send the deck")
    assert set(who(store, nid)) == {"Me"}
    assert S.find_again(store, nid, kept, settings={}) == 2
    assert {s["who"] for s in store.segments(nid)} == {"Me", "Speaker 1"}
    assert store.get_note(nid)["summary"] == "### Plan\n- Me to send the deck"


def test_a_past_meeting_with_the_owner_alone_stays_me(store, fake_voice):
    nid, kept = _old_meeting(store, [[(1, 9), (1, 8), (1, 7)] for _ in range(10)])
    assert S.find_again(store, nid, kept, settings={}) == 1
    assert set(who(store, nid)) == {"Me"}


def test_finding_again_keeps_names_already_given(store, fake_voice):
    nid, kept = _old_meeting(store, conversation())
    S.find_again(store, nid, kept, settings={})
    guest = next(s for s in S.for_page(store, nid)["speakers"] if not s["me"])
    S.rename(store, nid, guest["id"], "Sarah")
    assert S.find_again(store, nid, kept, settings={}) == 2
    assert {s["who"] for s in store.segments(nid)} == {"Me", "Sarah"}


def test_find_speakers_again_reads_the_kept_microphone_chunks(store, tmp_path, monkeypatch, fake_voice):
    from src.meetings import audioproc, recorder
    nid, kept = _old_meeting(store, conversation())
    folder = tmp_path / "audio"
    folder.mkdir()
    for start, load in kept:
        (folder / f"s01_{int(round(start * 1000)):09d}_mic.flac").write_bytes(audioproc.to_flac(load()))
    (folder / "s01_000000000_system.flac").write_bytes(audioproc.to_flac(np.zeros(RATE, dtype=np.float32)))
    monkeypatch.setattr(recorder, "audio_dir", lambda _id: folder)
    assert recorder.find_speakers_again(store, nid) == 2
    assert {s["who"] for s in store.segments(nid)} == {"Me", "Speaker 1"}


def test_find_speakers_again_without_audio_says_so(store, tmp_path, monkeypatch):
    from src.meetings import recorder
    nid, _ = _old_meeting(store, conversation(1))
    monkeypatch.setattr(recorder, "audio_dir", lambda _id: tmp_path)
    with pytest.raises(FileNotFoundError):
        recorder.find_speakers_again(store, nid)


# ── the page's call ─────────────────────────────────────────────────────────

def test_the_page_finds_speakers_on_its_click_and_the_notes_stay(tmp_path, monkeypatch, fake_voice):
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
    import meetings_ctl
    from src import meetings_bridge
    from src.meetings import audioproc, recorder
    monkeypatch.setenv("WAFFLER_MEETINGS_HOME", str(tmp_path / "meetings"))
    monkeypatch.setenv("WAFFLER_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(meetings_ctl, "_share_waffler_keys", lambda: None)
    ctl = meetings_ctl.MeetingsController()
    try:
        store = ctl._svc().store
        nid, kept = _old_meeting(store, conversation())
        store.update_note(nid, summary="### Plan\n- Me to send the deck")
        folder = recorder.audio_dir(nid)
        for start, load in kept:
            (folder / f"s01_{int(round(start * 1000)):09d}_mic.flac").write_bytes(audioproc.to_flac(load()))
        r = meetings_bridge.handle(ctl, "POST", f"/notes/{nid}/find-speakers", {}, waffler_theme="dark")
        assert r["status"] == 200, r
        assert r["body"]["room_people"] == 2
        assert {s["label"] for s in r["body"]["speakers"]} == {"Me", "Speaker 1"}
        assert r["body"]["summary"] == "### Plan\n- Me to send the deck", "rewriting the notes is the person's choice"
        for f in folder.glob("*.flac"):
            f.unlink()
        r = meetings_bridge.handle(ctl, "POST", f"/notes/{nid}/find-speakers", {}, waffler_theme="dark")
        assert r["status"] == 400 and "deleted" in r["body"]["detail"]
        store.update_note(nid, status="processing")
        r = meetings_bridge.handle(ctl, "POST", f"/notes/{nid}/find-speakers", {}, waffler_theme="dark")
        assert r["status"] == 409
    finally:
        ctl.shutdown()
