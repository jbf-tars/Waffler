"""Quitting during a meeting is prompt, and nothing is lost.

Since a meeting's audio is on disk as it is recorded and a meeting Waffler
closed in the middle of is finished on the next start
(tests/test_meetings_crash_recovery.py), a quit no longer waits up to half a
minute for the transcriber. It stops the recording, which saves the last of
the audio to disk, and goes. The next start writes it down and writes the
notes. An update or a restart still waits while a meeting is recorded.

Also here: the recorder's public ``busy_any`` (what MeetingsController.busy
asks), and the meetings engine warmed up at start (app.py), so that finishing
and retrying start even if the Meetings tab is never opened.

Offline: fake audio sources, fake transcribers and writers, no devices.
"""
import ast
import threading
import time
from pathlib import Path

from _meeting_fakes import FastSource, isolate, wait_for
from meetings import recorder as rec_mod
from meetings.paths import audio_dir
from meetings.service import Service
from meetings.store import Store

ROOT = Path(__file__).resolve().parent.parent
APP_PY = (ROOT / "app.py").read_text(encoding="utf-8")
_TREE = ast.parse(APP_PY)


def _fn(name):
    return next(n for n in _TREE.body if isinstance(n, ast.FunctionDef) and n.name == name)


class _Store:
    def settings(self):
        return {}


# ── recorder.busy_any ───────────────────────────────────────────────────────

def test_busy_any_is_true_while_a_chunk_waits_or_a_note_is_finishing():
    r = rec_mod.Recorder(_Store())
    assert r.busy_any() is False
    with r._pending_lock:
        r._pending += 1
    assert r.busy_any() is True
    with r._pending_lock:
        r._pending -= 1
    r._finishing.add("n1")
    assert r.busy_any() is True
    r._finishing.discard("n1")
    assert r.busy_any() is False


def test_meetings_busy_asks_the_public_busy_any_not_a_private_field():
    from src import meetings_ctl

    class Rec:                                  # no _finishing at all
        def __init__(self):
            self.any = False

        def busy(self, note_id):
            return False

        def busy_any(self):
            return self.any

    class Svc:
        recorder = Rec()

        def state(self):
            return {"recording": False}

    c = meetings_ctl.MeetingsController()
    c._service = Svc()
    assert c.busy() == ""
    Svc.recorder.any = True
    assert c.busy() == meetings_ctl.MEETING_WRITING
    src = (ROOT / "src" / "meetings_ctl.py").read_text(encoding="utf-8")
    assert "_finishing" not in src


# ── a quit during a meeting: prompt, and finished on the next start ─────────

def _audio_files(note_id):
    return sorted(f.name for f in audio_dir(note_id).iterdir()
                  if f.name.endswith(".wait.flac") or f.name.endswith(".tail"))


def test_quit_during_a_meeting_saves_the_audio_and_goes_without_waiting_for_the_transcriber(monkeypatch):
    isolate(monkeypatch)
    from src import meetings_ctl
    stuck, release = threading.Event(), threading.Event()

    def slow_transcriber(audio, provider, model, language):
        stuck.set()
        release.wait(60)                         # a slow network: answers nothing
        raise ConnectionError("gone")

    def writer(system, messages):
        return "Title: Budget\n\n- The budget is agreed."

    mic = FastSource("mic", per_pull=4.0)
    store = Store()
    svc = Service(store=store, source_factory=lambda s: [mic],
                  transcribe_backend=slow_transcriber, llm_backend=writer)
    ctl = meetings_ctl.MeetingsController(log=lambda m: None)
    ctl._service = svc
    try:
        note = svc.start_recording()
        assert wait_for(lambda: mic.given >= 60, timeout=30)
        assert wait_for(stuck.is_set, timeout=10), "the transcriber has a chunk"
        assert ctl.busy() == meetings_ctl.MEETING_RECORDING

        t = time.monotonic()
        ctl.shutdown()
        took = time.monotonic() - t
        assert took < 5, f"the quit waited {took:.1f}s for the transcriber"
        assert svc.state()["recording"] is False
        assert store.get_note(note["id"])["status"] == "processing", "left to finish next time"
        assert _audio_files(note["id"]), "the audio is on disk"

        # The next start: the meeting is written down and gets its notes.
        def heard(audio, provider, model, language):
            return [{"start": 0.5, "end": 2.0, "text": "We agreed the budget."}]
        Service(store=Store(), transcribe_backend=heard, llm_backend=writer)
        assert wait_for(lambda: Store().get_note(note["id"])["summary"] != "", timeout=30)
        done = Store().get_note(note["id"], with_segments=True)
        assert done["status"] == "ready"
        assert done["segments"], "what was recorded before the quit is written down"
        assert not [n for n in _audio_files(note["id"]) if n.endswith(".wait.flac")]
    finally:
        release.set()


def test_shutdown_does_not_wait_for_transcription_after_the_stop():
    from src import meetings_ctl

    class Rec:
        def busy(self, note_id):
            return True                         # chunks queued for the transcriber, for ever

        def busy_any(self):
            return True

    class Svc:
        recorder = Rec()
        recording = True

        def state(self):
            return {"recording": self.recording}

        def stop_recording(self):
            self.recording = False

    c = meetings_ctl.MeetingsController(log=lambda m: None)
    c._service = Svc()
    t = time.monotonic()
    c.shutdown(timeout=30)
    assert time.monotonic() - t < 1
    assert c._service.recording is False


def test_shutdown_never_waits_longer_than_its_timeout_even_if_the_stop_hangs():
    from src import meetings_ctl
    hang = threading.Event()
    logs = []

    class Svc:
        recorder = None

        def state(self):
            return {"recording": True}

        def stop_recording(self):
            hang.wait(30)

    c = meetings_ctl.MeetingsController(log=logs.append)
    c._service = Svc()
    try:
        t = time.monotonic()
        c.shutdown(timeout=0.3)
        assert time.monotonic() - t < 2
        assert any("still being saved" in m for m in logs)
    finally:
        hang.set()


def test_the_quit_timers_are_short_now():
    import safe_exit
    from src import meetings_ctl
    assert meetings_ctl.SHUTDOWN_SAVE_S <= 12
    assert safe_exit.MEETING_SAVE_S >= meetings_ctl.SHUTDOWN_SAVE_S
    assert safe_exit.MEETING_SAVE_S <= 15
    assert safe_exit.MEETING_GRACE_S <= 20
    assert safe_exit.MEETING_GRACE_S > safe_exit.MEETING_SAVE_S


def test_the_quit_message_says_it_is_finished_next_time_in_plain_words():
    import user_messages as um
    for text in (um.MEETING_SAVING_HEADING, um.MEETING_SAVING_BODY):
        assert "!" not in text and "Natter" not in text
    assert "next" in um.MEETING_SAVING_BODY.lower()
    assert "Waffler" in um.MEETING_SAVING_BODY


# ── the engine starts by itself at Waffler's start ──────────────────────────

def test_app_warms_up_the_meetings_engine_at_start_off_the_main_thread():
    body = ast.get_source_segment(APP_PY, _fn("_warm_up_meetings"))
    assert ".warm_up()" in body and "threading.Thread(" in body and "daemon=True" in body
    assert "_warm_up_meetings(" in ast.get_source_segment(APP_PY, _fn("main"))


def test_warm_up_returns_at_once_and_starts_the_engine(monkeypatch):
    from src import meetings_ctl
    made = threading.Event()
    c = meetings_ctl.MeetingsController(log=lambda m: None)

    def slow_svc():
        time.sleep(0.5)
        made.set()
    monkeypatch.setattr(c, "_svc", slow_svc)
    t = time.monotonic()
    c.warm_up()
    assert time.monotonic() - t < 0.2
    assert made.wait(5)
