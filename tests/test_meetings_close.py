"""Service.close() and Recorder.close(): the meetings engine stops its own
threads, so none outlives the test that made it.

Traced on Windows (2 Dec 2026, d7ff55f): 23 retry loops from earlier tests
were still running when test_plus_meetings ran, and the transcriber worker of
an earlier test sent its backlog to that test's stand-in for Waffler Plus.
Everything an engine's threads touch (the data folder, Plus) follows the test
running at that moment, so a thread that outlives its test acts on the next.
tests/conftest.py closes every engine a test made when the test ends. The app
never calls close(): its own shutdown (MeetingsController.shutdown, through
src/safe_exit.py) deliberately does not wait for the transcriber.
"""
import threading
import time

from _meeting_fakes import FastSource, flaky_backend, isolate, speech, wait_for
from meetings.recorder import Recorder
from meetings.service import Service
from meetings.store import Store


def _new_threads(fn):
    before = set(threading.enumerate())
    fn()
    return [t for t in threading.enumerate() if t not in before]


def _service(monkeypatch, **kw):
    isolate(monkeypatch)
    store = Store()
    store.set_settings({"auto_enhance": False})
    started = []
    svc = None

    def make():
        nonlocal svc
        svc = Service(store=store, **kw)
    started = _new_threads(make)
    return svc, store, started


def test_close_stops_the_retry_loop(monkeypatch):
    svc, store, _ = _service(monkeypatch)
    loops = _new_threads(lambda: svc.start_retry_loop(every_s=0.05))
    assert [t.name for t in loops] == ["natter-retry"]
    svc.close()
    assert not loops[0].is_alive()


def test_close_stops_the_sync_loop(monkeypatch):
    svc, store, _ = _service(monkeypatch)
    loops = [t for t in _new_threads(lambda: svc.start_auto_sync(every_s=0.05)) if t.name == "natter-autosync"]
    assert loops
    svc.close()
    assert not any(t.is_alive() for t in loops)


def test_close_writes_down_what_waits_then_stops_the_worker(monkeypatch):
    hold = threading.Event()
    svc, store, started = _service(monkeypatch, transcribe_backend=flaky_backend(block=hold))
    worker = [t for t in started if t.name == "natter-transcribe"]
    assert worker
    note = store.create_note(template_id="general")
    svc.ingest_audio(note["id"], speech(40))                 # two chunks wait for the transcriber
    threading.Timer(0.3, hold.set).start()                  # which answers a moment later
    svc.close()
    assert not worker[0].is_alive()
    assert store.segments(note["id"]), "what waited was written down before the worker stopped"


def test_close_ends_a_recording_and_keeps_its_audio(monkeypatch):
    svc, store, _ = _service(monkeypatch, source_factory=lambda s: [FastSource("mic", per_pull=1.0)],
                             transcribe_backend=flaky_backend())
    note = svc.start_recording()
    assert wait_for(lambda: svc.state()["elapsed_s"] > 0.5, timeout=5)
    svc.close()
    assert not svc.recorder.state()["recording"]
    assert store.segments(note["id"]), "the recording was stopped and written down"


def test_close_twice_is_safe(monkeypatch):
    svc, store, _ = _service(monkeypatch)
    svc.start_retry_loop(every_s=0.05)
    svc.close()
    svc.close()


def test_close_returns_even_when_the_transcriber_never_answers(monkeypatch):
    """What waits is then left on disk, as when Waffler closes; the worker
    takes nothing more once its stuck job ends."""
    hold = threading.Event()
    svc, store, started = _service(monkeypatch, transcribe_backend=flaky_backend(block=hold))
    worker = [t for t in started if t.name == "natter-transcribe"][0]
    note = store.create_note(template_id="general")
    svc.ingest_audio(note["id"], speech(80))
    t = time.monotonic()
    svc.close(timeout=0.5)
    assert time.monotonic() - t < 5
    before = len(store.segments(note["id"]))
    hold.set()
    worker.join(5)
    assert not worker.is_alive()
    assert len(store.segments(note["id"])) <= before + 1, "at most the job it was stuck in, nothing queued after"


def test_a_recorder_made_on_its_own_closes_too(monkeypatch):
    isolate(monkeypatch)
    store = Store()
    started = []
    rec = None

    def make():
        nonlocal rec
        rec = Recorder(store)
    started = _new_threads(make)
    rec.close()
    assert not any(t.is_alive() for t in started if t.name == "natter-transcribe")


def test_the_fixture_closes_every_engine_a_test_made(monkeypatch):
    """tests/conftest.py's teardown: engines made in the test body, with
    loops running, are all closed, and their threads are gone."""
    from conftest import close_meeting_engines
    isolate(monkeypatch)
    made = _new_threads(lambda: (Service(store=Store()).start_retry_loop(every_s=0.05), Recorder(Store())))
    assert {t.name for t in made} >= {"natter-retry", "natter-transcribe"}
    close_meeting_engines()
    assert not [t.name for t in made if t.is_alive()]
