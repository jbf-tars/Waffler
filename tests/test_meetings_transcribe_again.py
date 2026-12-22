"""Transcribe again: clicked twice, or Waffler closing half way through.

Found by the trust audit (Dec 2026): two "Transcribe again" runs could
interleave their replacing and adding of lines and leave every line twice;
and Waffler closing after the old lines were removed but before the new ones
were in left only the meeting's last recording to be written down on the
next start: every earlier part of a resumed meeting was gone from its
transcript, with no error.
"""
import threading
import time

from _meeting_fakes import isolate, speech, wait_for
from meetings import audioproc
from meetings.paths import audio_dir
from meetings.recorder import chunk_name
from meetings.service import Service
from meetings.store import Store

RATE = 16000


def _service(monkeypatch, backend=None):
    isolate(monkeypatch)
    store = Store()
    store.set_settings({"auto_enhance": False})
    backend = backend or (lambda a, p, m, l: [{"start": 0.2, "end": len(a) / RATE - 0.2, "text": "Said."}])
    return Service(store=store, source_factory=lambda s: [], transcribe_backend=backend), store


def _note_with_chunks(store, sessions=2, chunks=3):
    """A meeting recorded in `sessions` parts (a resumed meeting), each with
    `chunks` chunks of speech already written down."""
    note = store.create_note()
    folder = audio_dir(note["id"])
    t = 0.0
    for n in range(1, sessions + 1):
        s = store.start_session(note["id"])
        for _ in range(chunks):
            stem = chunk_name(n, t, "mic")
            (folder / (stem + ".flac")).write_bytes(audioproc.to_flac(speech(20)))
            store.add_chunk_lines(note["id"], [{"start_s": t + 1, "end_s": t + 5, "text": f"Old {stem}.",
                                                "source": "mic", "session_n": n}], [stem])
            t += 20.0
        store.end_session(s["id"], note["id"], t)
    store.update_note(note["id"], status="ready")
    return note


def test_transcribe_again_clicked_twice_leaves_each_line_once(monkeypatch):
    calls = {"n": 0}
    lock = threading.Lock()

    def slow(audio, provider, model, language):
        with lock:
            calls["n"] += 1
        time.sleep(0.15)
        return [{"start": 0.5, "end": 3.0, "text": "Said again."}]
    svc, store = _service(monkeypatch, slow)
    note = _note_with_chunks(store)
    svc.retranscribe(note["id"])
    time.sleep(0.05)
    svc.retranscribe(note["id"])
    assert wait_for(lambda: calls["n"] >= 12, timeout=30)
    assert wait_for(lambda: store.get_note(note["id"])["status"] == "ready", timeout=30)
    time.sleep(0.5)
    segs = store.segments(note["id"])
    assert len(segs) == 6, f"{len(segs)} lines for 6 chunks"


def test_a_crash_while_transcribing_again_loses_no_part_of_a_resumed_meeting(monkeypatch):
    """Waffler closing after "Transcribe again" removed the old lines and
    before the new ones were all in: on the next start every part of the
    meeting is written down again, not only its last recording."""
    svc, store = _service(monkeypatch)
    note = _note_with_chunks(store)
    svc.close()
    # What the crash left: old lines gone (and what was written down with
    # them, the rewrite recorded in the same step), the meeting still being
    # worked on.
    store.replace_transcript(note["id"], rewriting=True)
    store.update_note(note["id"], status="processing")
    heard = []

    def backend(audio, provider, model, language):
        heard.append(len(audio))
        return [{"start": 0.5, "end": 3.0, "text": f"New {len(heard)}."}]
    Service(store=store, transcribe_backend=backend)
    assert wait_for(lambda: store.get_note(note["id"])["status"] == "ready", timeout=30)
    segs = store.segments(note["id"])
    assert {s["session_n"] for s in segs} == {1, 2}, \
        f"lines from recordings {sorted({s['session_n'] for s in segs})} of 1 and 2"
    assert len(segs) == 6, f"{len(segs)} lines for 6 chunks"


def test_transcribe_again_failing_half_way_finishes_by_itself(monkeypatch):
    """The old lines are gone and storing the new ones fails part way (the
    database refused): the chunks not back wait again and the retry loop
    finishes the transcript, instead of the meeting keeping half of it."""
    calls = {"n": 0}

    def backend(audio, provider, model, language):
        return [{"start": 0.5, "end": 3.0, "text": "Said again."}]
    svc, store = _service(monkeypatch, backend)
    note = _note_with_chunks(store)
    real = store.add_chunk_lines

    def refuse_third(note_id, segments, chunks):
        calls["n"] += 1
        if calls["n"] == 3:
            import sqlite3
            raise sqlite3.OperationalError("database is locked")
        return real(note_id, segments, chunks)
    monkeypatch.setattr(store, "add_chunk_lines", refuse_third)
    booked, update = [], store.update_note

    def told(note_id, **f):
        if f.get("status") == "ready":
            booked.append(note_id in store.retries() and not store.rewriting(note_id))
        return update(note_id, **f)
    monkeypatch.setattr(store, "update_note", told)       # the retry comes first, however slow the disk
    svc.retranscribe(note["id"])
    assert wait_for(lambda: store.get_note(note["id"])["status"] == "ready", timeout=20)
    assert booked and booked[0], "the retry is booked before the meeting is said to be over"
    assert note["id"] in store.retries(), "a retry is booked"
    assert not store.rewriting(note["id"])
    svc.retry_due(everything=True)
    assert wait_for(lambda: len(store.segments(note["id"])) == 6, timeout=20), len(store.segments(note["id"]))
    assert {s["session_n"] for s in store.segments(note["id"])} == {1, 2}


def test_a_crash_in_a_resumed_meeting_leaves_its_finished_recording_alone(monkeypatch):
    """Without a rewrite under way, only the last recording can hold a chunk
    never written down (tests/test_review_reliability.py has the echo case)."""
    svc, store = _service(monkeypatch)
    note = _note_with_chunks(store)
    svc.close()
    with store._write:
        store.db.execute("DELETE FROM written_chunks WHERE note_id=?", (note["id"],))   # a Waffler from before
        store.db.execute("DELETE FROM segments WHERE note_id=? AND session_n=1", (note["id"],))
    store.start_session(note["id"])
    store.update_note(note["id"], status="recording")
    heard = []

    def backend(audio, provider, model, language):
        heard.append(1)
        return [{"start": 0.5, "end": 3.0, "text": "Again."}]
    Service(store=store, transcribe_backend=backend)
    assert wait_for(lambda: store.get_note(note["id"])["status"] == "ready", timeout=20)
    assert not heard, "nothing from the finished recordings is sent again"
