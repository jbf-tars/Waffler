"""Speakers reach the transcript by every road a meeting's lines take: a
chunk written down during the recording, a transcript made again from the
audio, and the parts Waffler Plus writes down after the meeting. And when
the notes are written, names are suggested, never applied."""
import json

import numpy as np

from _meeting_fakes import isolate, wait_for
import meetings.speakers as S
from meetings import recorder, voices
from meetings.paths import audio_dir
from meetings.service import Service
from meetings.store import Store

RATE = 16000


class ByPitch(voices.Embedder):
    """A voice is its tone: 220 Hz is one person, 440 Hz another."""
    name = "fake"

    def embed(self, audio):
        if audio is None or len(audio) < 0.8 * RATE or float(np.abs(audio).max()) < 0.01:
            return None
        f = np.argmax(np.abs(np.fft.rfft(audio))) * RATE / len(audio)
        v = np.zeros(4, dtype=np.float32)
        v[0 if f < 330 else 1] = 1.0
        return v


def two_people(seconds=10.0):
    t = np.arange(int(seconds * RATE)) / RATE
    f = np.where(t < seconds / 2, 220.0, 440.0)
    gate = (np.sin(2 * np.pi * 0.8 * t) > -0.6).astype(np.float32)
    return (0.2 * np.sin(2 * np.pi * f * t) * gate).astype(np.float32)


def backend(audio, provider, model, language):
    half = len(audio) / RATE / 2
    return [{"start": 0.2, "end": half - 0.2, "text": "Morning all, Priya here."},
            {"start": half + 0.2, "end": 2 * half - 0.2, "text": "Hi Priya, Tom speaking."}]


def setup(monkeypatch):
    isolate(monkeypatch)
    monkeypatch.setattr(S, "_EMBEDDER", ByPitch())


def test_a_chunk_written_down_during_the_recording_has_its_speakers(monkeypatch):
    setup(monkeypatch)
    store = Store()
    store.set_settings({"auto_enhance": False})
    svc = Service(store=store, transcribe_backend=backend)
    note = store.create_note("Call")
    session = store.start_session(note["id"])
    rec = svc.recorder
    rec._finishing.add(note["id"])
    with rec._pending_lock:
        rec._pending += 1
    rec._jobs.put(recorder._Job(note["id"], session["n"], 0.0, audio={"system": two_people()}))
    store.end_session(session["id"], note["id"], 10.0)
    rec._jobs.put(("done", note["id"]))
    assert wait_for(lambda: store.get_note(note["id"])["status"] == "ready", timeout=20)
    assert [s["who"] for s in store.segments(note["id"])] == ["Speaker 1", "Speaker 2"]
    assert store.transcript_text(note["id"]) == "Speaker 1: Morning all, Priya here.\n" \
                                                "Speaker 2: Hi Priya, Tom speaking."


def _chunk_file(note_id, name="s01_000000000_system.flac"):
    from meetings.recorder import _save
    path = audio_dir(note_id) / name
    _save(path, two_people())
    return path


def test_a_transcript_made_again_tells_the_voices_apart_again(monkeypatch):
    setup(monkeypatch)
    store = Store()
    note = store.create_note("Call")
    _chunk_file(note["id"])
    recorder.retranscribe(store, note["id"], backend=backend)
    S.settle(store, note["id"])
    assert [s["who"] for s in store.segments(note["id"])] == ["Speaker 1", "Speaker 2"]
    recorder.retranscribe(store, note["id"], backend=backend)       # and again: new ids, same voices
    S.settle(store, note["id"])
    assert [s["who"] for s in store.segments(note["id"])] == ["Speaker 1", "Speaker 2"]


def test_parts_written_down_after_the_meeting_have_their_speakers(monkeypatch):
    setup(monkeypatch)
    store = Store()
    note = store.create_note("Call")
    _chunk_file(note["id"], "s01_000000000_system.wait.flac")
    assert recorder.finish_waiting(store, note["id"], backend=backend) == 2
    assert [s["speaker"] != "" for s in store.segments(note["id"])] == [True, True]
    assert len({s["speaker"] for s in store.segments(note["id"])}) == 2


def test_names_are_suggested_after_the_notes_and_never_applied(monkeypatch):
    setup(monkeypatch)
    asked = []

    def writer(system, messages):
        asked.append(system)
        if system == S.SUGGEST_SYSTEM:
            return json.dumps([{"speaker": "Speaker 1", "name": "Priya", "line": "Priya here"}])
        return "TITLE: Call\n\n### Points\n- Speaker 2 will send the deck."
    store = Store()
    svc = Service(store=store, transcribe_backend=backend, llm_backend=writer)
    note = store.create_note("Call")
    _chunk_file(note["id"])
    recorder.retranscribe(store, note["id"], backend=backend)
    svc._after_recording(note["id"])
    assert wait_for(lambda: store.get_note(note["id"])["status"] == "ready", timeout=20)
    assert S.SUGGEST_SYSTEM in asked
    page = S.for_page(store, note["id"])
    assert page["speakers"][0]["hints"][0]["name"] == "Priya"
    assert [s["label"] for s in page["speakers"]] == ["Speaker 1", "Speaker 2"]
    S.rename(store, note["id"], page["speakers"][1]["id"], "Tom")
    assert "- Tom will send the deck." in store.get_note(note["id"])["summary"]


def test_a_meeting_with_no_numbered_voices_asks_for_no_names(monkeypatch):
    setup(monkeypatch)
    asked = []

    def writer(system, messages):
        asked.append(system)
        return "TITLE: Call\n\n- Notes."
    store = Store()
    svc = Service(store=store, llm_backend=writer)
    note = store.create_note("Old")
    store.add_segments(note["id"], [{"start_s": 0, "end_s": 2, "text": "Hello.", "source": "system"}])
    svc._enhance(note["id"])
    assert asked and S.SUGGEST_SYSTEM not in asked


# ── the page's calls ────────────────────────────────────────────────────────

def test_the_page_gets_speakers_and_can_name_one(tmp_path, monkeypatch):
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    monkeypatch.setenv("WAFFLER_MEETINGS_HOME", str(tmp_path / "meetings"))
    monkeypatch.setenv("NATTER_NO_KEYRING", "1")
    from src import meetings_bridge, meetings_ctl
    from src.meetings import speakers as SP
    monkeypatch.setattr(meetings_ctl, "_share_waffler_keys", lambda: None)
    ctl = meetings_ctl.MeetingsController()
    try:
        store = ctl._svc().store
        note = store.create_note("Call")
        SP.take_rows(store, note["id"], [{"id": "s1", "n": 1, "side": "system", "updated_at": "2026-01-01"}])
        store.add_segments(note["id"], [{"start_s": 0, "end_s": 3, "text": "Hello.", "source": "system",
                                         "speaker": "s1"}])
        got = meetings_bridge.handle(ctl, "GET", f"/notes/{note['id']}")["body"]
        assert got["speakers"][0]["label"] == "Speaker 1" and got["speaker_picks"] == []
        assert got["segments"][0]["speaker"] == "s1"
        got = meetings_bridge.handle(ctl, "POST", f"/notes/{note['id']}/speakers",
                                     {"speaker_id": "s1", "name": "Priya"})["body"]
        assert got["speakers"][0]["label"] == "Priya" and got["segments"][0]["who"] == "Priya"
        r = meetings_bridge.handle(ctl, "POST", f"/notes/{note['id']}/speakers", {"speaker_id": "s7", "name": "X"})
        assert r["status"] == 404 and r["body"]["detail"] == "That speaker is not in this meeting."
        assert meetings_bridge.handle(ctl, "POST", "/notes/nope/speakers", {"speaker_id": "s1"})["status"] == 404
    finally:
        ctl.shutdown()
