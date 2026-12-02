"""A meeting's audio is on disk as it is recorded, not held in memory until
the transcriber gets to it. Seen in code (waffler-reliability.md, defect 2):
each chunk waited in a queue as samples, and its file was written only when
the one transcription worker reached it, so a slow network plus a crash lost
minutes of the meeting. Now a chunk is a file first and a job second, and
stopping never waits for transcription."""
import threading
import time

import soundfile as sf

from _meeting_fakes import FastSource, flaky_backend, isolate, wait_for
from meetings.paths import audio_dir
from meetings.service import Service
from meetings.store import Store


def _seconds_on_disk(note_id):
    """Seconds of audio in the note's chunks and tails. A file the recorder
    is saving over or removing at that instant is not counted: on Windows it
    cannot be opened then (on a Mac it still can), and the callers look again
    (seen on Windows, 2 Dec 2026: the check itself failed in 2 runs of 8)."""
    total = 0.0
    for f in audio_dir(note_id).iterdir():
        if f.name.endswith(".flac") or f.name.endswith(".tail"):
            try:
                info = sf.info(str(f))
            except (OSError, RuntimeError):            # soundfile's LibsndfileError is a RuntimeError
                continue
            total += info.frames / info.samplerate
    return total


def test_audio_reaches_disk_while_the_transcriber_is_stuck(monkeypatch):
    isolate(monkeypatch)
    stuck = threading.Event()
    mic = FastSource("mic", per_pull=4.0)
    svc = Service(store=Store(), source_factory=lambda s: [mic],
                  transcribe_backend=flaky_backend(block=stuck))
    try:
        note = svc.start_recording()
        # 90 s of meeting, while the transcriber answers nothing.
        assert wait_for(lambda: mic.given >= 90, timeout=30)
        assert wait_for(lambda: _seconds_on_disk(note["id"]) >= 60, timeout=10), \
            f"only {_seconds_on_disk(note['id']):.0f} s of 90 s is on disk"
        # Stopping does not wait for the transcriber either.
        t = time.time()
        svc.stop_recording()
        assert time.time() - t < 5
        assert _seconds_on_disk(note["id"]) >= 85, "the rest is saved on stop"
    finally:
        stuck.set()
        # The chunks that waited are written down before this test ends: left
        # to its worker, they went on after it, under whatever the later tests
        # had set up, and one went to a later test's stand-in for Waffler Plus
        # (seen on Windows, 2 Dec 2026: test_plus_meetings counted two uploads).
        wait_for(lambda: not svc.recorder.busy_any(), timeout=30)


def test_audio_on_disk_does_not_depend_on_keep_audio(monkeypatch):
    isolate(monkeypatch)
    stuck = threading.Event()
    store = Store()
    store.set_settings({"keep_audio": False})
    mic = FastSource("mic", per_pull=4.0)
    svc = Service(store=store, source_factory=lambda s: [mic],
                  transcribe_backend=flaky_backend(block=stuck))
    try:
        note = svc.start_recording()
        assert wait_for(lambda: mic.given >= 60, timeout=30)
        assert wait_for(lambda: _seconds_on_disk(note["id"]) >= 30, timeout=10)
    finally:
        svc.stop_recording()
        stuck.set()


def test_written_chunks_stop_waiting_and_go_when_audio_is_not_kept(monkeypatch):
    isolate(monkeypatch)
    store = Store()
    store.set_settings({"keep_audio": False, "auto_enhance": False})
    mic = FastSource("mic", per_pull=4.0)
    svc = Service(store=store, source_factory=lambda s: [mic], transcribe_backend=flaky_backend())
    note = svc.start_recording()
    assert wait_for(lambda: mic.given >= 40, timeout=30)
    svc.stop_recording()
    assert wait_for(lambda: store.get_note(note["id"])["status"] == "ready", timeout=20)
    assert store.segments(note["id"])
    assert not list(audio_dir(note["id"]).iterdir()), "nothing left once it is written down"


def test_written_chunks_are_kept_as_plain_chunks(monkeypatch):
    isolate(monkeypatch)
    store = Store()
    store.set_settings({"auto_enhance": False})
    mic = FastSource("mic", per_pull=4.0)
    svc = Service(store=store, source_factory=lambda s: [mic], transcribe_backend=flaky_backend())
    note = svc.start_recording()
    assert wait_for(lambda: mic.given >= 40, timeout=30)
    svc.stop_recording()
    assert wait_for(lambda: store.get_note(note["id"])["status"] == "ready", timeout=20)
    names = [f.name for f in audio_dir(note["id"]).iterdir()]
    assert names and all(n.endswith(".flac") and ".wait" not in n for n in names), names
