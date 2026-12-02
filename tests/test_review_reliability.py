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


def test_recovery_leaves_alone_chunks_of_earlier_recordings(monkeypatch):
    """A meeting resumed and then cut short by a crash: a chunk of its first,
    finished recording that has no lines (the microphone only heard the call,
    so its words were dropped as echo, by a Waffler from before the
    written-chunk record) must not be written down again, or the other
    side's words come back as "Me"."""
    from meetings import audioproc
    from meetings.paths import audio_dir
    from meetings.recorder import chunk_name

    isolate(monkeypatch)
    store = Store()
    note = store.create_note(template_id="general")
    first = store.start_session(note["id"])
    folder = audio_dir(note["id"])
    (folder / (chunk_name(1, 0.0, "system") + ".flac")).write_bytes(audioproc.to_flac(speech(20)))
    (folder / (chunk_name(1, 0.0, "mic") + ".flac")).write_bytes(audioproc.to_flac(speech(20)))
    store.add_segments(note["id"], [{"start_s": 1.0, "end_s": 3.0, "text": "Their words.",
                                     "source": "system", "session_n": 1}])
    store.end_session(first["id"], note["id"], 20.0)
    store.start_session(note["id"])                 # resumed, then Waffler closed
    store.update_note(note["id"], status="recording")
    heard = []

    def backend(audio, provider, model, language):
        heard.append(len(audio))
        return [{"start": 0.5, "end": 2.0, "text": "Their words."}]
    Service(store=store, transcribe_backend=backend, llm_backend=_Writer())
    assert wait_for(lambda: store.get_note(note["id"])["status"] == "ready", timeout=20)
    texts = [s["text"] for s in store.segments(note["id"])]
    assert texts == ["Their words."], texts
    assert not heard, "nothing from the finished recording is sent again"


def test_a_rewrite_that_fails_half_way_is_tried_again_by_itself(monkeypatch):
    """With Waffler Plus, writing a meeting down again drops the old lines
    first and then sends the audio part by part. A failure there left the
    meeting with no (or half a) transcript and no retry booked: it waited
    for the next start or for the network to come back."""
    import meetings.recorder as rec
    from meetings import audioproc
    from meetings.paths import audio_dir
    from meetings.recorder import chunk_name

    isolate(monkeypatch)
    monkeypatch.setattr(rec, "part_seconds", lambda settings=None: 600.0)
    store = Store()
    note = store.create_note(template_id="general")
    (audio_dir(note["id"]) / (chunk_name(1, 0.0, "mic") + ".flac")).write_bytes(audioproc.to_flac(speech(20)))
    store.add_segments(note["id"], [{"start_s": 1.0, "end_s": 3.0, "text": "Old line.",
                                     "source": "mic", "session_n": 1}])
    store.update_note(note["id"], status="ready")

    class Down(Exception):
        pass

    def down(audio, provider, model, language):
        e = Down("connection reset")
        e.status_code = 503
        raise e
    svc = Service(store=store, transcribe_backend=down, llm_backend=_Writer())
    svc.clock = FakeClock()
    svc.retranscribe(note["id"])
    assert wait_for(lambda: store.get_note(note["id"])["status"] == "ready", timeout=20)
    assert waiting_files(note["id"]), "the audio waits"
    assert note["id"] in store.retries(), "and it is tried again by itself"
