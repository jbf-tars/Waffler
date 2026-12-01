"""Speakers and transcript editing together, and two sync gaps closed.

* A line keeps its speaker when its words are corrected, here and on the
  other device; a deleted line takes its speaker with it, and a speaker
  with no lines left is no longer offered.
* Sync carries a line's speaker, its correction time and the note's
  deleted lines together, with the speakers' names.
* Copy, export and Ask across meetings use the speakers' names.
* A computer that first receives a note through the account after the
  transcript was made again shows only the new lines (the account keeps
  every line it was ever sent).
* A chunk whose lines were stored just before Waffler closed, before its
  file was marked written down, is not written down twice after restart.
"""
import time
from datetime import datetime, timedelta, timezone

import numpy as np

from _meeting_fakes import isolate
import meetings.speakers as S
from meetings import ask_all, export_md, line_edits, recorder, voices
from meetings.paths import audio_dir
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


CALLS = []


def backend(audio, provider, model, language):
    CALLS.append(len(audio))
    half = len(audio) / RATE / 2
    return [{"start": 0.2, "end": half - 0.2, "text": "Morning all, Priya here."},
            {"start": half + 0.2, "end": 2 * half - 0.2, "text": "Hi Priya, Tom speaking."}]


def setup(monkeypatch):
    isolate(monkeypatch)
    monkeypatch.setattr(S, "_EMBEDDER", ByPitch())
    CALLS.clear()


def _chunk_file(note_id, name="s01_000000000_system.wait.flac"):
    path = audio_dir(note_id) / name
    recorder._save(path, two_people())
    return path


def _meeting(store):
    """A call written down with two voices, the first named Priya."""
    note = store.create_note("Call")
    _chunk_file(note["id"])
    assert recorder.finish_waiting(store, note["id"], backend=backend) == 2
    segs = store.segments(note["id"])
    S.rename(store, note["id"], segs[0]["speaker"], "Priya")
    return note


def _sync(a, b):
    b.import_changes(a.export_changes())
    a.import_changes(b.export_changes())


# ── editing lines that have speakers ────────────────────────────────────────

def test_a_corrected_line_keeps_its_speaker(monkeypatch):
    setup(monkeypatch)
    store = Store()
    note = _meeting(store)
    first = store.segments(note["id"])[0]
    assert line_edits.edit_line(store, note["id"], first["id"], "Morning all, Priya speaking.")
    after = store.segments(note["id"])[0]
    assert after["text"] == "Morning all, Priya speaking."
    assert after["speaker"] == first["speaker"] and after["who"] == "Priya"
    assert after["edited_at"]


def test_a_deleted_line_takes_its_speaker_with_it(monkeypatch):
    setup(monkeypatch)
    store = Store()
    note = _meeting(store)
    segs = store.segments(note["id"])
    assert len(S.for_page(store, note["id"])["speakers"]) == 2
    assert line_edits.delete_lines(store, note["id"], [segs[1]["id"]], silence=False) == 1
    left = store.segments(note["id"])
    assert [s["who"] for s in left] == ["Priya"]
    offered = S.for_page(store, note["id"])["speakers"]
    assert [sp["name"] for sp in offered] == ["Priya"], "a speaker with no lines left is not offered"


def test_sync_carries_speaker_correction_and_deletion_together(monkeypatch, tmp_path):
    setup(monkeypatch)
    a, b = Store(tmp_path / "a.db"), Store(tmp_path / "b.db")
    note = _meeting(a)
    _sync(a, b)
    assert [s["who"] for s in b.segments(note["id"])] == ["Priya", "Speaker 2"]
    segs = a.segments(note["id"])
    time.sleep(0.01)
    line_edits.edit_line(a, note["id"], segs[0]["id"], "Morning everyone, Priya here.")
    line_edits.delete_lines(a, note["id"], [segs[1]["id"]], silence=False)
    for _ in range(2):
        _sync(a, b)
    got = b.segments(note["id"])
    assert [(s["text"], s["who"], s["speaker"]) for s in got] == \
        [("Morning everyone, Priya here.", "Priya", segs[0]["speaker"])]
    assert got[0]["edited_at"] == a.segments(note["id"])[0]["edited_at"]
    assert line_edits.dropped(b, note["id"]) == [segs[1]["id"]]


def test_a_name_given_on_one_computer_and_a_correction_on_the_other_both_land(monkeypatch, tmp_path):
    setup(monkeypatch)
    a, b = Store(tmp_path / "a.db"), Store(tmp_path / "b.db")
    note = _meeting(a)
    _sync(a, b)
    segs = b.segments(note["id"])
    time.sleep(0.01)
    line_edits.edit_line(b, note["id"], segs[1]["id"], "Hi Priya, Tom here.")
    time.sleep(0.01)
    S.rename(a, note["id"], segs[1]["speaker"], "Tom")
    for _ in range(2):
        _sync(a, b)
    for store in (a, b):
        assert [(s["text"], s["who"]) for s in store.segments(note["id"])] == \
            [("Morning all, Priya here.", "Priya"), ("Hi Priya, Tom here.", "Tom")]


# ── speakers' names wherever the transcript goes ────────────────────────────

def test_copy_and_export_use_speakers_names(monkeypatch):
    setup(monkeypatch)
    store = Store()
    note = _meeting(store)
    text = export_md.transcript_text(store, note["id"])
    assert "Priya (0:00): Morning all" in text and "Speaker 2 (" in text
    assert "Them" not in text
    md = export_md.markdown(store, note["id"])
    assert "**Priya** 0:00" in md and "**Speaker 2**" in md
    assert "Priya: Morning all" in store.transcript_text(note["id"])


def test_ask_across_meetings_quotes_speakers_by_name(monkeypatch):
    setup(monkeypatch)
    store = Store()
    _meeting(store)
    found = ask_all.find(store, "What did Priya say on the call?")
    for cite in (True, False):
        text, turns, _ = ask_all.material(store, found, 20000, cite=cite)
        assert "Priya" in text and "Speaker 2" in text
        assert "Them:" not in text and "Them (" not in text


# ── the account sends old lines beside the new ──────────────────────────────

def _iso(dt):
    return dt.isoformat(timespec="milliseconds")


def test_a_computer_new_to_a_remade_note_shows_only_the_new_lines(tmp_path, monkeypatch):
    isolate(monkeypatch)
    c = Store(tmp_path / "c.db")
    now = datetime.now(timezone.utc)
    old, rev, new = _iso(now - timedelta(hours=2)), _iso(now - timedelta(hours=1)), _iso(now - timedelta(minutes=50))
    nid = "n-remade"

    def line(i, text, made, speaker=""):
        return {"id": f"seg-{i}", "note_id": nid, "session_n": 1, "source": "system", "start_s": float(i),
                "end_s": float(i) + 1, "text": text, "created_at": made, "edited_at": "", "speaker": speaker}

    row = {"id": nid, "title": "Remade", "title_locked": 0, "my_notes": "", "summary": "", "template_id": "general",
           "folder_id": None, "status": "ready", "error": "", "duration_s": 4.0, "created_at": old,
           "updated_at": new, "deleted": 0, "transcript_rev": rev, "sessions": [], "dropped_lines": [],
           "speakers": [],
           # What the account holds: the first transcript's lines, never removed, beside the new ones.
           "segments": [line(0, "Old words.", old), line(1, "More old words.", old),
                        line(2, "New words.", new), line(3, "More new words.", new)]}
    c.import_changes({"notes": [row], "folders": [], "templates": []})
    assert [s["text"] for s in c.segments(nid)] == ["New words.", "More new words."]
    # And again, later: the old lines still do not come in.
    c.import_changes({"notes": [dict(row, updated_at=_iso(now - timedelta(minutes=10)))],
                      "folders": [], "templates": []})
    assert [s["text"] for s in c.segments(nid)] == ["New words.", "More new words."]


def test_a_remade_note_with_z_times_from_the_phone_drops_the_old_lines(tmp_path, monkeypatch):
    isolate(monkeypatch)
    c = Store(tmp_path / "c.db")
    nid = "n-phone"
    seg = {"note_id": nid, "session_n": 1, "source": "mic", "start_s": 0.0, "end_s": 1.0, "edited_at": ""}
    row = {"id": nid, "title": "Phone", "title_locked": 0, "my_notes": "", "summary": "", "template_id": "general",
           "folder_id": None, "status": "ready", "error": "", "duration_s": 1.0,
           "created_at": "2026-11-30T09:00:00.000Z", "updated_at": "2026-11-30T11:00:00.000Z", "deleted": 0,
           "transcript_rev": "2026-11-30T10:00:00.000Z", "sessions": [],
           "segments": [dict(seg, id="a", text="Before.", created_at="2026-11-30T09:00:01.000Z"),
                        dict(seg, id="b", text="After.", created_at="2026-11-30T10:00:05+00:00")]}
    c.import_changes({"notes": [row], "folders": [], "templates": []})
    assert [s["text"] for s in c.segments(nid)] == ["After."]


def test_lines_without_a_time_and_notes_never_remade_are_kept(tmp_path, monkeypatch):
    isolate(monkeypatch)
    c = Store(tmp_path / "c.db")
    nid = "n-plain"
    seg = {"note_id": nid, "session_n": 1, "source": "mic", "start_s": 0.0, "end_s": 1.0}
    row = {"id": nid, "title": "Plain", "title_locked": 0, "my_notes": "", "summary": "", "template_id": "general",
           "folder_id": None, "status": "ready", "error": "", "duration_s": 1.0,
           "created_at": "2026-11-30T09:00:00.000+00:00", "updated_at": "2026-11-30T11:00:00.000+00:00",
           "deleted": 0, "transcript_rev": "", "sessions": [],
           "segments": [dict(seg, id="a", text="One.", created_at="2026-11-30T09:00:01.000+00:00"),
                        dict(seg, id="b", text="Two.")]}
    c.import_changes({"notes": [row], "folders": [], "templates": []})
    assert [s["text"] for s in c.segments(nid)] == ["One.", "Two."]


# ── a quit between a chunk's lines and its file ─────────────────────────────

def test_a_part_stored_but_not_marked_is_not_written_down_twice(monkeypatch):
    setup(monkeypatch)
    store = Store()
    note = store.create_note("Call")
    path = _chunk_file(note["id"])
    real = recorder._written

    def quit_now(p, keep):
        raise SystemExit("Waffler closed")

    monkeypatch.setattr(recorder, "_written", quit_now)
    try:
        recorder.finish_waiting(store, note["id"], backend=backend)
    except SystemExit:
        pass
    assert path.exists(), "the file still says it is waiting"
    assert len(store.segments(note["id"])) == 2
    monkeypatch.setattr(recorder, "_written", real)
    calls = len(CALLS)
    recorder.finish_waiting(store, note["id"], backend=backend)          # after restart
    assert len(store.segments(note["id"])) == 2, "the lines are there once"
    assert len(CALLS) == calls, "the part is not sent again"
    assert not path.exists() and path.with_name(path.name.replace(".wait.flac", ".flac")).exists()


def test_a_chunk_stored_during_the_recording_but_not_marked_is_not_written_down_twice(monkeypatch):
    setup(monkeypatch)
    store = Store()
    note = store.create_note("Call")
    path = _chunk_file(note["id"])
    rec = recorder.Recorder(store, transcribe_backend=backend)
    job = recorder._Job(note_id=note["id"], session_n=1, start_s=0.0, files={"system": path})
    real = recorder._written

    def quit_now(p, keep):
        raise SystemExit("Waffler closed")

    monkeypatch.setattr(recorder, "_written", quit_now)
    try:
        rec._transcribe_job(job)
    except SystemExit:
        pass
    assert path.exists() and len(store.segments(note["id"])) == 2
    monkeypatch.setattr(recorder, "_written", real)
    # After restart the chunk is found waiting: by the next job, or by finish_waiting.
    rec._transcribe_job(job)
    assert len(store.segments(note["id"])) == 2
    recorder.finish_waiting(store, note["id"], backend=backend)
    assert len(store.segments(note["id"])) == 2
    assert recorder.waiting_files(note["id"]) == []


def test_writing_it_down_again_still_writes_every_chunk(monkeypatch):
    setup(monkeypatch)
    store = Store()
    note = store.create_note("Call")
    _chunk_file(note["id"])
    recorder.finish_waiting(store, note["id"], backend=backend)
    first = {s["id"] for s in store.segments(note["id"])}
    calls = len(CALLS)
    recorder.retranscribe(store, note["id"], backend=backend)
    assert len(CALLS) > calls, "the audio is sent again"
    now = store.segments(note["id"])
    assert len(now) == 2 and not first & {s["id"] for s in now}


def test_a_deleted_note_forgets_its_chunks(monkeypatch):
    setup(monkeypatch)
    store = Store()
    note = store.create_note("Call")
    _chunk_file(note["id"])
    recorder.finish_waiting(store, note["id"], backend=backend)
    assert store.db.execute("SELECT COUNT(*) FROM written_chunks WHERE note_id=?", (note["id"],)).fetchone()[0]
    store.delete_note(note["id"])
    assert not store.db.execute("SELECT COUNT(*) FROM written_chunks WHERE note_id=?",
                                (note["id"],)).fetchone()[0]
