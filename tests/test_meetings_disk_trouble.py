"""A full disk, a folder that cannot be written, a database that refuses a
write: none of them may lose a meeting's audio while Waffler is open, and the
person is told what happened, during the meeting and after it.

Found by the trust audit (Dec 2026, branch trust-meetings):
  * the note's audio folder could not be made (a full disk refuses even a new
    folder): every chunk cut from then on was dropped, with no warning, and
    nothing was sent to be written down either;
  * audio held in memory because it could not be saved was dropped when its
    transcription failed (or at once with Waffler Plus, which only takes
    chunks from the disk);
  * the database refusing the last write at stop left the recorder saying
    "recording" for ever, with no audio coming in.
"""
import errno
import threading

import numpy as np

from _meeting_fakes import FastSource, isolate, wait_for
from meetings import recorder as rec
from meetings.paths import audio_dir
from meetings.service import Service
from meetings.store import Store

RATE = 16000


class Heard:
    """A transcriber that keeps how much audio it was given, and can fail."""

    def __init__(self):
        self.seconds = 0.0
        self.fail = False
        self.lock = threading.Lock()

    def __call__(self, audio, provider, model, language):
        if self.fail:
            e = RuntimeError("connection reset")
            e.status_code = 503
            raise e
        with self.lock:
            self.seconds += len(audio) / RATE
        return [{"start": 0.2, "end": len(audio) / RATE - 0.2, "text": "Words were said here."}]


class FullDisk:
    """audio_dir as on a disk with no room for a new folder, while `full`."""

    def __init__(self, real):
        self.real = real
        self.full = True

    def __call__(self, note_id):
        if self.full:
            raise OSError(errno.ENOSPC, "No space left on device")
        return self.real(note_id)


def _service(monkeypatch, backend, sources, **settings):
    isolate(monkeypatch)
    store = Store()
    store.set_settings({"auto_enhance": False, **settings})
    return Service(store=store, source_factory=lambda s: sources, transcribe_backend=backend), store


def test_a_disk_too_full_for_the_notes_folder_loses_nothing_and_says_so(monkeypatch):
    heard = Heard()
    mic = FastSource("mic", per_pull=4.0)
    svc, store = _service(monkeypatch, heard, [mic])
    disk = FullDisk(rec.audio_dir)
    monkeypatch.setattr(rec, "audio_dir", disk)
    note = svc.start_recording()
    assert wait_for(lambda: mic.given >= 60, timeout=20)
    warned = list(svc.state()["warnings"])
    disk.full = False
    assert wait_for(lambda: mic.given >= 120, timeout=20)
    svc.stop_recording()
    total = mic.given
    assert wait_for(lambda: store.get_note(note["id"])["status"] == "ready", timeout=30)
    assert any("save" in w.lower() for w in warned), f"the person is told while it happens: {warned}"
    assert heard.seconds >= total - 6, f"only {heard.seconds:.0f} s of {total:.0f} s reached the transcriber"


def test_audio_that_cannot_be_saved_is_kept_until_it_can_be(monkeypatch):
    """The disk is full and the transcriber is down: the audio stays in
    memory, is saved once there is room, and is then written down."""
    heard = Heard()
    heard.fail = True
    mic = FastSource("mic", per_pull=4.0)
    svc, store = _service(monkeypatch, heard, [mic])
    disk = FullDisk(rec.audio_dir)
    monkeypatch.setattr(rec, "audio_dir", disk)
    note = svc.start_recording()
    assert wait_for(lambda: mic.given >= 80, timeout=20)
    svc.stop_recording()
    total = mic.given
    assert wait_for(lambda: not svc.recorder.busy(note["id"]), timeout=30)
    got = store.get_note(note["id"])
    assert "disk" in got["error"].lower() or "space" in got["error"].lower(), \
        f"the meeting says its audio is not on disk yet: {got['error']!r}"
    # Room again, and the transcriber is back.
    disk.full = False
    heard.fail = False
    svc.recorder.flush_unsaved()
    assert wait_for(lambda: list(rec.waiting_files(note["id"])) or heard.seconds > 0, timeout=10)
    svc.retry_due(everything=True)
    assert wait_for(lambda: heard.seconds >= total - 6, timeout=30), \
        f"only {heard.seconds:.0f} s of {total:.0f} s was written down"
    # The error goes once the last part is stored, a moment after the transcriber heard it.
    def cleared():
        e = store.get_note(note["id"])["error"].lower()
        return "disk" not in e and "space" not in e
    assert wait_for(cleared, timeout=10), store.get_note(note["id"])["error"]


def test_with_waffler_plus_audio_that_cannot_be_saved_is_not_dropped(monkeypatch):
    """Plus takes a meeting from its files once it has ended, so audio held
    in memory must reach the disk later, not be dropped."""
    heard = Heard()
    mic = FastSource("mic", per_pull=4.0)
    svc, store = _service(monkeypatch, heard, [mic])
    monkeypatch.setattr(rec, "uses_plus", lambda: True)
    disk = FullDisk(rec.audio_dir)
    monkeypatch.setattr(rec, "audio_dir", disk)
    note = svc.start_recording()
    assert wait_for(lambda: mic.given >= 60, timeout=20)
    assert wait_for(lambda: svc.recorder.state()["pending_chunks"] == 0, timeout=10)
    disk.full = False
    svc.recorder.flush_unsaved()
    svc.stop_recording()
    total = mic.given
    saved = 0.0
    import soundfile as sf
    for f in audio_dir(note["id"]).glob("*.flac"):
        info = sf.info(str(f))
        saved += info.frames / info.samplerate
    assert saved >= total - 6, f"only {saved:.0f} s of {total:.0f} s reached the disk"


def test_the_database_refusing_the_last_write_does_not_leave_a_ghost_recording(monkeypatch):
    heard = Heard()
    mic = FastSource("mic", per_pull=4.0)
    svc, store = _service(monkeypatch, heard, [mic])
    note = svc.start_recording()
    assert wait_for(lambda: mic.given >= 40, timeout=20)
    real = store.end_session
    calls = {"n": 0}

    def locked(*a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            import sqlite3
            raise sqlite3.OperationalError("database is locked")
        return real(*a, **k)
    monkeypatch.setattr(store, "end_session", locked)
    try:
        svc.stop_recording()
    except Exception:  # noqa: BLE001 - saying so is fine; staying "recording" is not
        pass
    assert svc.state()["recording"] is False, "the recorder is not left recording with nothing coming in"
    assert svc.recorder._thread is None or not svc.recorder._thread.is_alive()
    # A new meeting can start.
    mic2 = FastSource("mic", per_pull=4.0)
    svc.recorder._source_factory = lambda s: [mic2]
    second = svc.start_recording()
    assert second["id"] != note["id"]
    svc.stop_recording()
    assert wait_for(lambda: store.get_note(note["id"])["status"] == "ready", timeout=20), \
        "the first meeting is finished once the database takes writes again, not stuck"
    ended = store.db.execute("SELECT ended_at FROM sessions WHERE note_id=?", (note["id"],)).fetchone()[0]
    assert ended, "its recording is ended"
    assert store.get_note(note["id"])["duration_s"] >= 30


def test_a_tail_is_saved_before_the_old_one_goes(monkeypatch):
    """After each chunk the audio left over is saved as a new tail before the
    old one is removed, so a crash at that moment loses nothing."""
    isolate(monkeypatch)
    store = Store()
    order = []
    r = rec.Recorder(store, source_factory=lambda s: [FastSource("mic", per_pull=4.0)])
    real_save, real_drop = rec._save, r._drop_tails

    def save(path, audio):
        order.append(("save", path.name))
        return real_save(path, audio)

    def drop():
        order.append(("drop", None))
        return real_drop()
    monkeypatch.setattr(rec, "_save", save)
    monkeypatch.setattr(r, "_drop_tails", drop)
    note = store.create_note()
    r.start(note["id"])
    try:
        assert wait_for(lambda: any(n == "save" and p.endswith(".wait.flac") for n, p in order)
                        and any(n == "save" and p.endswith(".tail") for n, p in order[1:]), timeout=20)
    finally:
        r.stop()
        r.close()
    chunk = next(i for i, (n, p) in enumerate(order) if n == "save" and p and p.endswith(".wait.flac"))
    after = order[chunk + 1:]
    tail = next((i for i, (n, p) in enumerate(after) if n == "save" and p and p.endswith(".tail")), None)
    drops = [i for i, (n, _) in enumerate(after) if n == "drop"]
    assert tail is not None and (not drops or tail < drops[0]), \
        f"the new tail is saved before the old one is removed: {after[:6]}"
    assert np is not None


def test_an_update_or_restart_waits_while_audio_is_only_in_memory(monkeypatch):
    """Ending the process would lose audio held because the disk was full:
    the controller says a meeting is still being written up, which is what
    an update or a restart waits for (src/safe_exit.py)."""
    import meetings_ctl
    heard = Heard()
    heard.fail = True
    mic = FastSource("mic", per_pull=4.0)
    svc, store = _service(monkeypatch, heard, [mic])
    disk = FullDisk(rec.audio_dir)
    monkeypatch.setattr(rec, "audio_dir", disk)
    ctl = meetings_ctl.MeetingsController()
    ctl._service = svc
    svc.start_recording()
    assert wait_for(lambda: mic.given >= 60, timeout=20)
    svc.stop_recording()
    assert wait_for(lambda: not svc.recorder._finishing and svc.recorder.state()["pending_chunks"] == 0, timeout=20)
    assert svc.recorder.unsaved() > 0
    assert ctl.busy() == meetings_ctl.MEETING_WRITING
    disk.full = False
    heard.fail = False
    svc.recorder.flush_unsaved()
    assert wait_for(lambda: ctl.busy() == "", timeout=30)
