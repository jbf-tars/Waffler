"""Independent review of the overnight meeting-reliability work: each test
here failed before its fix."""
import sqlite3

import numpy as np

from _meeting_fakes import FakeClock, isolate, speech, wait_for
from meetings.recorder import waiting_files
from meetings.service import Service
from meetings.store import Store


def _audio(seconds=70):
    a = speech(seconds)
    return (a * np.linspace(0.4, 1.0, len(a))).astype(np.float32)


def _words(audio, provider, model, language):
    return [{"start": 0.5, "end": 2.0, "text": "Some words."}]


class _Writer:
    def __call__(self, system, messages):
        if "<transcript>" in messages[-1]["content"]:
            return "Title: Sync\n\n- Covered."
        raise RuntimeError("only notes here")


def test_the_transcriber_thread_survives_an_unexpected_error(monkeypatch):
    """A chunk whose lines could not be stored (the disk full, the database
    busy) used to end the transcription thread: every later chunk waited for
    ever, the meeting stayed 'processing' and updates waited for ever."""
    isolate(monkeypatch)
    store = Store()
    svc = Service(store=store, transcribe_backend=_words, llm_backend=_Writer())
    svc.clock = FakeClock()
    svc.network_up = lambda: True
    real = store.add_chunk_lines
    calls = {"n": 0}

    def flaky(*a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            raise sqlite3.OperationalError("database or disk is full")
        return real(*a, **k)
    monkeypatch.setattr(store, "add_chunk_lines", flaky)
    note = store.create_note(template_id="general")
    svc.ingest_audio(note["id"], _audio())
    assert wait_for(lambda: not svc.recorder.busy_any(), timeout=20), "the worker is still alive"
    assert wait_for(lambda: store.get_note(note["id"])["status"] == "ready", timeout=20)
    assert not waiting_files(note["id"]), "the chunk that failed is written down at the end"
    # A second meeting is still written down by the same thread.
    other = store.create_note(template_id="general")
    svc.ingest_audio(other["id"], _audio(20))
    assert wait_for(lambda: store.get_note(other["id"])["status"] == "ready", timeout=20)
