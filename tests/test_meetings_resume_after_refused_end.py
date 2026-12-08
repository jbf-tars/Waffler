"""A meeting resumed while the end of its last recording is still to be stored.

Found by the trust audit (round two, a second look at start, stop and
resume): when the database refused the end of a recording at Stop (locked
for a moment), the end was put right later, on the worker's next quiet
moment. Resumed before that, the new recording took its place on the
meeting's timeline from the length stored so far (nothing, for a new
meeting), so its lines were laid over the first recording's, out of order.
Now a resume puts the waiting end right first; if the database still
refuses, the resume says so and records nothing out of place.
"""
import sqlite3

from _meeting_fakes import FastSource, isolate, wait_for
from meetings.service import Service
from meetings.store import Store

RATE = 16000


def _said(audio, provider, model, language):
    return [{"start": 0.3, "end": len(audio) / RATE - 0.3, "text": "Words were said here."}]


def _service(monkeypatch):
    isolate(monkeypatch)
    store = Store()
    store.set_settings({"auto_enhance": False})
    mics = [FastSource("mic", per_pull=4.0)]
    svc = Service(store=store, source_factory=lambda s: [mics[-1]], transcribe_backend=_said)
    real = store.end_session
    locked = {"on": False}

    def end_session(*a, **k):
        if locked["on"]:
            raise sqlite3.OperationalError("database is locked")
        return real(*a, **k)
    monkeypatch.setattr(store, "end_session", end_session)
    return svc, store, mics, locked


def test_a_resume_puts_the_waiting_end_right_first(monkeypatch):
    svc, store, mics, locked = _service(monkeypatch)
    note = svc.start_recording()
    assert wait_for(lambda: mics[-1].given >= 60, timeout=20)
    locked["on"] = True
    svc.stop_recording()
    first = svc.recorder._end_later.get(note["id"], (None, 0.0))[1] or store.get_note(note["id"])["duration_s"]
    assert first >= 50
    locked["on"] = False                                   # the database takes writes again ...
    mics.append(FastSource("mic", per_pull=4.0))
    svc.start_recording(note["id"])                        # ... and the person resumes at once
    offset = store.db.execute("SELECT offset_s FROM sessions WHERE note_id=? AND n=2",
                              (note["id"],)).fetchone()[0]
    assert offset >= first - 0.01, f"the second recording begins at {offset:.1f} s, inside the first ({first:.1f} s)"
    svc.stop_recording()
    assert wait_for(lambda: store.get_note(note["id"])["status"] == "ready", timeout=30)


def test_a_resume_while_the_database_still_refuses_records_nothing_out_of_place(monkeypatch):
    svc, store, mics, locked = _service(monkeypatch)
    note = svc.start_recording()
    assert wait_for(lambda: mics[-1].given >= 40, timeout=20)
    locked["on"] = True
    svc.stop_recording()
    mics.append(FastSource("mic", per_pull=4.0))
    try:
        svc.start_recording(note["id"])
        started = True
    except RuntimeError as e:
        started = False
        assert "busy" in str(e).lower(), str(e)
    assert not started, "it said the database is busy instead"
    assert not svc.state()["recording"]
    sessions = store.db.execute("SELECT count(*) FROM sessions WHERE note_id=?", (note["id"],)).fetchone()[0]
    assert sessions == 1
    locked["on"] = False
    assert wait_for(lambda: store.get_note(note["id"])["status"] == "ready", timeout=30)
