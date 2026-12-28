"""Audio held because the disk is full: half the room, a ceiling, never dropped.

Found by the trust audit (round two): audio that could not be saved (a full
disk) was held in memory as 32-bit floats, about 460 MB an hour for a
meeting's two sources, with no limit: a long meeting on a full disk could
fill the computer's memory. Now it is held as 16-bit samples (what its file
would hold anyway: half the room), and past a ceiling for this computer
the oldest of it goes to the system's temporary folder, and the person is
told so. From there it is saved with its meeting once there is room, or
found on the next start if Waffler closes first. With nowhere to put it,
it stays in memory: never dropped.
"""
import errno
import threading
import time

import numpy as np
import pytest
import soundfile as sf

from _meeting_fakes import FastSource, isolate, speech, wait_for
from meetings import audioproc
from meetings import recorder as rec
from meetings.paths import audio_dir
from meetings.recorder import chunk_name
from meetings.service import Service
from meetings.store import Store

RATE = 16000


class Heard:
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
    def __init__(self, real):
        self.real = real
        self.full = True

    def __call__(self, note_id):
        if self.full:
            raise OSError(errno.ENOSPC, "No space left on device")
        return self.real(note_id)


@pytest.fixture
def held(monkeypatch, tmp_path):
    """The temporary folder the held audio goes to, of this test's own."""
    folder = tmp_path / "held"
    monkeypatch.setenv("WAFFLER_HELD_DIR", str(folder))
    return folder


def _service(monkeypatch, backend, sources, **settings):
    isolate(monkeypatch)
    store = Store()
    store.set_settings({"auto_enhance": False, **settings})
    return Service(store=store, source_factory=lambda s: sources, transcribe_backend=backend), store


def _in_memory(r):
    with r._unsaved_lock:
        return [u for u in r._unsaved if u.samples is not None]


def _saved_seconds(note_id):
    # A chunk's file is renamed once it is written down (.wait.flac to .flac):
    # when one goes between the listing and the reading, count them all again.
    for _ in range(50):
        total = 0.0
        files = list(audio_dir(note_id).glob("*.flac"))
        try:
            for f in files:
                info = sf.info(str(f))
                total += info.frames / info.samplerate
            return total
        except sf.LibsndfileError:
            if all(f.exists() for f in files):
                raise                      # still there and not readable: a real fault
            time.sleep(0.02)
    raise AssertionError("the files never stopped changing")


def test_audio_held_in_memory_takes_half_the_room(monkeypatch, held):
    heard = Heard()
    heard.fail = True
    mic = FastSource("mic", per_pull=4.0)
    system = FastSource("system", per_pull=4.0)
    svc, store = _service(monkeypatch, heard, [mic, system])
    monkeypatch.setattr(rec, "audio_dir", FullDisk(rec.audio_dir))
    svc.start_recording()
    assert wait_for(lambda: mic.given >= 120, timeout=20)
    svc.stop_recording()
    assert wait_for(lambda: svc.recorder.state()["pending_chunks"] == 0, timeout=20)
    items = _in_memory(svc.recorder)
    assert items, "audio is held"
    assert all(u.samples.dtype == np.int16 for u in items), {str(u.samples.dtype) for u in items}
    samples = sum(len(u.samples) for u in items)
    assert sum(u.samples.nbytes for u in items) <= 2 * samples


def test_past_the_ceiling_the_oldest_goes_to_the_temporary_folder_and_is_saved_later(monkeypatch, held):
    heard = Heard()
    mic = FastSource("mic", per_pull=4.0)
    svc, store = _service(monkeypatch, heard, [mic])
    monkeypatch.setattr(rec, "held_ceiling", lambda: 2_000_000)          # about a minute of one source
    disk = FullDisk(rec.audio_dir)
    monkeypatch.setattr(rec, "audio_dir", disk)
    note = svc.start_recording()
    assert wait_for(lambda: mic.given >= 240, timeout=30)
    r = svc.recorder
    in_memory = sum(u.samples.nbytes for u in _in_memory(r))
    assert in_memory <= 2_000_000 + 28 * RATE * 2, f"{in_memory / 1e6:.1f} MB still in memory"
    spilled = sorted(held.glob(f"{note['id']}/*.flac"))
    assert spilled, "the oldest went to the temporary folder"
    warned = list(svc.state()["warnings"])
    assert any("temporary folder" in w for w in warned), warned
    svc.stop_recording()
    total = mic.given
    assert wait_for(lambda: heard.seconds >= total - 6, timeout=30), \
        f"only {heard.seconds:.0f} s of {total:.0f} s was written down while the disk was full"
    disk.full = False
    r.flush_unsaved()
    assert wait_for(lambda: store.get_note(note["id"])["status"] == "ready" and not r.unsaved(), timeout=30)
    assert not list(held.glob("*/*.flac")), "nothing is left in the temporary folder"
    assert _saved_seconds(note["id"]) >= total - 6, "all of it is with its meeting now"
    assert not any("temporary folder" in w for w in svc.state()["warnings"])


def test_with_nowhere_to_put_it_nothing_is_dropped_and_the_person_is_told(monkeypatch, held):
    heard = Heard()
    heard.fail = True
    mic = FastSource("mic", per_pull=4.0)
    svc, store = _service(monkeypatch, heard, [mic])
    monkeypatch.setattr(rec, "held_ceiling", lambda: 1_000_000)
    disk = FullDisk(rec.audio_dir)
    monkeypatch.setattr(rec, "audio_dir", disk)
    held.mkdir(parents=True)
    monkeypatch.setattr(rec, "held_dir", lambda: (_ for _ in ()).throw(OSError(errno.ENOSPC, "full too")))
    note = svc.start_recording()
    assert wait_for(lambda: mic.given >= 160, timeout=30)
    warned = list(svc.state()["warnings"])
    svc.stop_recording()
    total = mic.given
    in_memory = sum(len(u.samples) for u in _in_memory(svc.recorder)) / RATE
    assert in_memory >= total - 6, f"{in_memory:.0f} s of {total:.0f} s kept: none dropped"
    assert any("memory" in w.lower() for w in warned), warned
    disk.full = False
    heard.fail = False
    svc.recorder.flush_unsaved()
    svc.retry_due(everything=True)
    assert wait_for(lambda: heard.seconds >= total - 6, timeout=30)
    assert _saved_seconds(note["id"]) >= total - 6


def test_audio_in_the_temporary_folder_when_waffler_closed_is_found_on_the_next_start(monkeypatch, held):
    isolate(monkeypatch)
    store = Store()
    store.set_settings({"auto_enhance": False})
    note = store.create_note()
    s = store.start_session(note["id"])
    store.end_session(s["id"], note["id"], 40.0)
    store.update_note(note["id"], status="processing")
    (audio_dir(note["id"]) / (chunk_name(1, 0.0, "mic") + ".wait.flac")).write_bytes(audioproc.to_flac(speech(20.0)))
    (held / note["id"]).mkdir(parents=True)
    (held / note["id"] / (chunk_name(1, 20.0, "mic") + ".wait.flac")).write_bytes(audioproc.to_flac(speech(20.0)))
    heard = Heard()
    Service(store=store, transcribe_backend=heard)
    assert wait_for(lambda: store.get_note(note["id"])["status"] == "ready", timeout=20)
    assert heard.seconds >= 39, f"{heard.seconds:.0f} s written down of 40 s"
    assert not list(held.glob("*/*.flac"))
    names = sorted(f.name for f in audio_dir(note["id"]).glob("*.flac"))
    assert names == [chunk_name(1, 0.0, "mic") + ".flac", chunk_name(1, 20.0, "mic") + ".flac"], names


def test_audio_in_the_temporary_folder_already_with_its_meeting_is_not_written_twice(monkeypatch, held):
    """Waffler closed after copying it to the meeting and before removing the
    temporary copy: the copy goes, nothing is written down twice."""
    isolate(monkeypatch)
    store = Store()
    store.set_settings({"auto_enhance": False})
    note = store.create_note()
    stem = chunk_name(1, 0.0, "mic")
    (audio_dir(note["id"]) / (stem + ".flac")).write_bytes(audioproc.to_flac(speech(20.0)))
    (held / note["id"]).mkdir(parents=True)
    (held / note["id"] / (stem + ".wait.flac")).write_bytes(audioproc.to_flac(speech(20.0)))
    heard = Heard()
    Service(store=store, transcribe_backend=heard)
    assert not list(held.glob("*/*.flac"))
    assert not list(audio_dir(note["id"]).glob("*.wait.flac"))
    assert heard.seconds == 0


def test_a_deleted_meetings_audio_in_the_temporary_folder_goes_with_it(monkeypatch, held):
    isolate(monkeypatch)
    store = Store()
    note = store.create_note()
    store.delete_note(note["id"])
    (held / note["id"]).mkdir(parents=True)
    (held / note["id"] / (chunk_name(1, 0.0, "mic") + ".wait.flac")).write_bytes(audioproc.to_flac(speech(5.0)))
    Service(store=store, transcribe_backend=Heard())
    assert not list(held.glob("*/*.flac"))


def test_the_ceiling_suits_the_computer():
    c = rec.held_ceiling()
    assert 128e6 <= c <= 1e9
