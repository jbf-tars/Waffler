"""A meeting's .tail files while another program has one open (Windows).

On Windows a file another program holds open without sharing delete (a
backup tool, a sync client, an editor; a virus scanner usually shares
delete) can be neither saved over, renamed nor deleted. Checked on a
Windows 11 PC (10.0.26200, NTFS) with real handles on 2 Dec 2026, one-app
3b46abf:
  * while the microphone's .tail was held, saving it failed, which skipped
    the system audio's tail and deleted the one on disk: until the hold
    ended, a crash lost the other side of the call since the last chunk;
  * the held tail's .tmp (written, then not allowed over it) stayed in the
    meeting's folder for good;
  * after a crash, a held .tail made the next start's recovery give up:
    no tail was written down, the recording was never ended, nothing said
    the meeting was cut short, and later starts left the tail for good.
The first tests act out Windows' rules on any computer; the last two hold
the file open for real and run on Windows only.
"""
import pathlib
import subprocess
import sys

import pytest
import soundfile as sf

from _meeting_fakes import FastSource, flaky_backend, isolate, speech, wait_for
from meetings import audioproc
from meetings.paths import audio_dir
from meetings.recorder import chunk_name
from meetings.service import INTERRUPTED_START, Service
from meetings.store import Store

HOLDER = "import sys; f = open(sys.argv[1], 'rb'); print('held', flush=True); sys.stdin.read()"


def _hold(monkeypatch, path):
    """`path` as Windows treats a file another program has open: it cannot
    be saved over, renamed or deleted. Set held["on"] False to let go."""
    held = {"on": True}
    real_replace, real_unlink = pathlib.Path.replace, pathlib.Path.unlink

    def replace(self, target):
        if held["on"] and path in (self, pathlib.Path(target)):
            raise PermissionError(13, "Access is denied", str(path))
        return real_replace(self, target)

    def unlink(self, missing_ok=False):
        if held["on"] and self == path:
            raise PermissionError(32, "The process cannot access the file", str(path))
        return real_unlink(self, missing_ok=missing_ok)
    monkeypatch.setattr(pathlib.Path, "replace", replace)
    monkeypatch.setattr(pathlib.Path, "unlink", unlink)
    return held


def _hold_sharing_delete(monkeypatch, path):
    """`path` held open the way a virus scanner or the indexer holds a file:
    it cannot be saved over, but it can be deleted, which frees its name."""
    real_replace = pathlib.Path.replace

    def replace(self, target):
        if pathlib.Path(target) == path and path.exists():
            raise PermissionError(13, "Access is denied", str(path))
        return real_replace(self, target)
    monkeypatch.setattr(pathlib.Path, "replace", replace)


# Opens the file sharing read, write and delete, as a scanner does (CPython's
# open() does not share delete).
HOLDER_SHARING_DELETE = (
    "import ctypes, sys; from ctypes import wintypes as w; k = ctypes.WinDLL('kernel32');"
    "k.CreateFileW.restype = w.HANDLE;"
    "k.CreateFileW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, w.LPVOID, w.DWORD, w.DWORD, w.HANDLE];"
    "h = k.CreateFileW(sys.argv[1], 0x80000000, 7, None, 3, 0x80, None);"
    "print('held' if h not in (None, ctypes.c_void_p(-1).value) else 'failed', flush=True); sys.stdin.read()")


class _Held:
    """`path` held open by another process, as Windows sees it."""

    def __init__(self, path, holder=HOLDER):
        self.proc = subprocess.Popen([sys.executable, "-c", holder, str(path)], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, text=True)
        assert self.proc.stdout.readline().strip() == "held"

    def release(self):
        if self.proc.poll() is None:
            self.proc.stdin.close()
            self.proc.wait(5)


def _recording(monkeypatch, names):
    """A recording ticked by hand: _collect() takes a second of speech from
    each source, _save_tail() saves the tails."""
    isolate(monkeypatch)
    store = Store()
    store.set_settings({"auto_enhance": False})
    sources = [FastSource(n, per_pull=1.0) for n in names]
    svc = Service(store=store, source_factory=lambda s: sources, transcribe_backend=flaky_backend())
    svc.recorder._run = lambda: None
    note = svc.start_recording()
    return svc, svc.recorder, audio_dir(note["id"])


def _one(folder, pattern):
    found = sorted(folder.glob(pattern))
    assert len(found) == 1, (pattern, sorted(p.name for p in folder.iterdir()))
    return found[0]


def _seconds(path):
    info = sf.info(str(path))
    return info.frames / info.samplerate


def _crashed(store):
    """Left by a crash: a chunk written down, then the microphone's .tail."""
    note = store.create_note(template_id="general")
    session = store.start_session(note["id"])
    store.update_note(note["id"], status="recording")
    folder = audio_dir(note["id"])
    (folder / (chunk_name(1, 0.0, "mic") + ".flac")).write_bytes(audioproc.to_flac(speech(20)))
    store.add_segments(note["id"], [{"start_s": 1.0, "end_s": 3.0, "text": "Before the crash.",
                                     "source": "mic", "session_n": 1}])
    tail = folder / (chunk_name(1, 20.0, "mic") + ".tail")
    tail.write_bytes(audioproc.to_flac(speech(6)))
    return note, session, tail


def _heard(audio, provider, model, language):
    return [{"start": 0.5, "end": 2.0, "text": "Heard after the last chunk."}]


def _recovered(store, note, session):
    got = store.get_note(note["id"], with_segments=True)
    texts = [s["text"] for s in got["segments"]]
    ended = store.db.execute("SELECT ended_at FROM sessions WHERE id=?", (session["id"],)).fetchone()[0]
    return got, texts, ended


# ── while recording ─────────────────────────────────────────────────────────

def test_a_held_tail_does_not_cost_the_other_sources_tail(monkeypatch):
    svc, r, folder = _recording(monkeypatch, ["mic", "system"])
    try:
        for _ in range(3):
            r._collect()
        r._save_tail()
        mic, system = _one(folder, "*_mic.tail"), _one(folder, "*_system.tail")
        before = _seconds(system)
        _hold(monkeypatch, mic)
        for _ in range(3):
            r._collect()
        r._save_tail()
        assert system.exists(), "the system audio's tail is still on disk"
        assert _seconds(system) > before, "and saved again with what came since"
        assert mic.exists(), "the microphone's last tail is kept"
    finally:
        svc.stop_recording()


def test_a_held_tail_leaves_no_tmp_file_once_its_audio_is_in_a_chunk(monkeypatch):
    svc, r, folder = _recording(monkeypatch, ["mic"])
    try:
        for _ in range(3):
            r._collect()
        r._save_tail()
        tail = _one(folder, "*_mic.tail")
        held = _hold(monkeypatch, tail)
        r._collect()
        r._save_tail()
        assert tail.with_name(tail.name + ".tmp").exists(), "what Windows leaves"
        r._cut(r._available())                         # that audio is in a chunk now
        held["on"] = False
        r._collect()
        r._save_tail()
        assert not tail.exists()
        assert not list(folder.glob("*.tmp")), sorted(p.name for p in folder.iterdir())
    finally:
        svc.stop_recording()


def test_a_held_tail_that_can_be_deleted_gives_way_to_the_new_one_at_once(monkeypatch):
    """A scanner or the indexer shares delete: saving over the tail still
    fails, but it can be deleted, so the tail just written as .tmp takes its
    place at once. Kept instead (the fix for holds that share nothing), the
    tail stayed as it was for the whole hold, the newest audio only in the
    .tmp, which recovery deletes (seen on Windows, 2 Dec 2026, d7ff55f)."""
    svc, r, folder = _recording(monkeypatch, ["mic"])
    try:
        for _ in range(3):
            r._collect()
        r._save_tail()
        tail = _one(folder, "*_mic.tail")
        before = _seconds(tail)
        _hold_sharing_delete(monkeypatch, tail)
        for _ in range(3):
            r._collect()
        r._save_tail()
        assert tail.exists() and _seconds(tail) > before, "the newest audio is in the tail"
        assert not tail.with_name(tail.name + ".tmp").exists()
    finally:
        svc.stop_recording()


def test_a_tmp_file_left_beside_a_chunk_is_removed_at_start(monkeypatch):
    isolate(monkeypatch)
    store = Store()
    note = store.create_note(template_id="general")
    store.update_note(note["id"], status="ready")
    folder = audio_dir(note["id"])
    (folder / "s01_000000000_mic.flac").write_bytes(audioproc.to_flac(speech(5)))
    (folder / "s01_000000000_mic.tail.tmp").write_bytes(audioproc.to_flac(speech(3)))
    Service(store=store, transcribe_backend=_heard)
    assert not (folder / "s01_000000000_mic.tail.tmp").exists()
    assert (folder / "s01_000000000_mic.flac").exists()


# ── the start after a crash ─────────────────────────────────────────────────

def test_after_a_crash_a_held_tail_is_still_written_down(monkeypatch):
    isolate(monkeypatch)
    store = Store()
    store.set_settings({"auto_enhance": False})
    note, session, tail = _crashed(store)
    held = _hold(monkeypatch, tail)
    svc = Service(store=store, transcribe_backend=_heard)
    assert wait_for(lambda: not svc.recorder.busy_any() and store.get_note(note["id"])["status"] == "ready",
                    timeout=20)
    got, texts, ended = _recovered(store, note, session)
    assert "Heard after the last chunk." in texts, "the tail's audio is written down"
    assert ended, "the recording is ended"
    assert got["error"].startswith(INTERRUPTED_START), "the person is told the meeting was cut short"
    held["on"] = False
    Service(store=store, transcribe_backend=_heard)
    assert not tail.exists(), "the held copy goes at the next start, beside its chunk"


# ── with the file really held open (Windows) ────────────────────────────────

windows = pytest.mark.skipif(sys.platform != "win32", reason="Windows' rules for files held open")


@windows
def test_on_windows_a_tail_really_held_open_does_not_cost_the_other(monkeypatch):
    svc, r, folder = _recording(monkeypatch, ["mic", "system"])
    held = None
    try:
        for _ in range(3):
            r._collect()
        r._save_tail()
        mic, system = _one(folder, "*_mic.tail"), _one(folder, "*_system.tail")
        before = _seconds(system)
        held = _Held(mic)
        for _ in range(3):
            r._collect()
        r._save_tail()
        assert system.exists() and _seconds(system) > before
        assert mic.exists()
    finally:
        if held:
            held.release()
        svc.stop_recording()


@windows
def test_on_windows_a_tail_held_by_a_scanner_gives_way_to_the_new_one(monkeypatch):
    svc, r, folder = _recording(monkeypatch, ["mic"])
    held = None
    try:
        for _ in range(3):
            r._collect()
        r._save_tail()
        tail = _one(folder, "*_mic.tail")
        before = _seconds(tail)
        held = _Held(tail, HOLDER_SHARING_DELETE)
        for _ in range(3):
            r._collect()
        r._save_tail()
        assert tail.exists() and _seconds(tail) > before
        assert not tail.with_name(tail.name + ".tmp").exists()
    finally:
        if held:
            held.release()
        svc.stop_recording()


@windows
def test_on_windows_after_a_crash_a_tail_really_held_open_is_written_down(monkeypatch):
    isolate(monkeypatch)
    store = Store()
    store.set_settings({"auto_enhance": False})
    note, session, tail = _crashed(store)
    held = _Held(tail)
    try:
        svc = Service(store=store, transcribe_backend=_heard)
        assert wait_for(lambda: not svc.recorder.busy_any()
                        and store.get_note(note["id"])["status"] == "ready", timeout=20)
        got, texts, ended = _recovered(store, note, session)
        assert "Heard after the last chunk." in texts
        assert ended and got["error"].startswith(INTERRUPTED_START)
    finally:
        held.release()
    Service(store=store, transcribe_backend=_heard)
    assert not tail.exists()
