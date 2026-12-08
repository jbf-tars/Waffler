"""A take is written to disk while it is being recorded, so a crash loses none of it.

Round two of the dictation audit (December 2026). A take lived only in memory
until the key came up: a crash, a power cut or a force quit in the middle of
a long dictation lost all of it, with nothing to say so (the take marker only
covers the time after the key comes up).

Now the recording goes to disk every couple of seconds in pieces that are each
written whole or not at all (src/take_spool.py). A take that ends the usual way
leaves nothing behind; one cut short by a crash comes back at the next start
as a Not sent card with its audio and Try again. Only with "Recent recordings"
on: with it off Waffler promises no recording is kept or recovered.

The real pipeline methods from app.py run against tests/_pipeline_harness.py:
no microphone, no network, no real data folder.
"""
import io
import json
import sys
import threading
import time
import wave
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

import _pipeline_harness as H  # noqa: E402
import take_marker  # noqa: E402
import take_spool  # noqa: E402
import unsent  # noqa: E402
from _pipeline_harness import history, make_pipeline, run_process, wait_for  # noqa: E402

RATE = 16000


def voice(seconds: float, rate: int = RATE) -> np.ndarray:
    t = np.arange(int(seconds * rate)) / rate
    v = 6000 * np.sin(2 * np.pi * 220 * t) * (0.6 + 0.4 * np.sin(2 * np.pi * 3 * t))
    return v.astype(np.int16)


def chunks_of(samples: np.ndarray, size: int = 1024) -> list:
    return [samples[i:i + size] for i in range(0, len(samples), size)]


def wav_frames(wav: bytes) -> bytes:
    with wave.open(io.BytesIO(wav), "rb") as w:
        return w.readframes(w.getnframes())


class Recorder:
    """What the recorder hands the spool: (session, chunks from ``start`` on)."""

    def __init__(self, chunks=(), session=7):
        self.chunks = list(chunks)
        self.session = session
        self.recording = True

    def read(self, start):
        if not self.recording:
            return None
        return self.session, self.chunks[start:]


# ── the spool on its own ────────────────────────────────────────────────────

def test_what_is_recorded_goes_to_disk_in_whole_pieces(tmp_path):
    rec = Recorder(chunks_of(voice(1.0)))
    spool = take_spool.TakeSpool(tmp_path, rec.read, info={"app": "Notes"})
    assert spool.prepare()
    assert spool.flush() == 2 * RATE                     # one second of 16-bit samples
    rec.chunks += chunks_of(voice(0.5))
    assert spool.flush() == RATE
    assert spool.flush() == 0                            # nothing new
    files = sorted(p.name for p in spool.path.iterdir())
    assert files == ["seg-000001.pcm", "seg-000002.pcm", "take.json"]
    assert not any(p.name.endswith(".part") for p in spool.path.iterdir())
    manifest = json.loads((spool.path / "take.json").read_text())
    assert manifest["sample_rate"] == RATE and manifest["app"] == "Notes"


def test_the_pieces_come_back_as_the_whole_take_in_order(tmp_path):
    audio = voice(2.3)
    rec = Recorder()
    spool = take_spool.TakeSpool(tmp_path, rec.read)
    spool.prepare()
    for piece in chunks_of(audio, 4000):                 # a piece at a time, as the take goes on
        rec.chunks.append(piece)
        spool.flush()
    wav, manifest = take_spool.assemble(tmp_path, spool.take_id)
    assert wav_frames(wav) == audio.tobytes()
    assert manifest["channels"] == 1


def test_a_piece_cut_short_by_the_crash_is_left_out(tmp_path):
    rec = Recorder(chunks_of(voice(1.0)))
    spool = take_spool.TakeSpool(tmp_path, rec.read)
    spool.prepare()
    spool.flush()
    (spool.path / "seg-000002.pcm.part").write_bytes(b"\x01\x02" * 500)   # the write the crash cut off
    wav, _m = take_spool.assemble(tmp_path, spool.take_id)
    assert wav_frames(wav) == voice(1.0).tobytes()


def test_a_newer_take_is_never_mixed_in(tmp_path):
    rec = Recorder(chunks_of(voice(0.5)), session=3)
    spool = take_spool.TakeSpool(tmp_path, rec.read)
    spool.prepare()
    assert spool.flush() > 0
    rec.session = 4                                     # the key came up and a new take began
    rec.chunks = chunks_of(voice(2.0))
    assert spool.flush() is None
    wav, _m = take_spool.assemble(tmp_path, spool.take_id)
    assert len(wav_frames(wav)) == RATE                 # half a second, the first take's only


def test_the_end_of_the_take_stops_the_writing(tmp_path):
    rec = Recorder(chunks_of(voice(0.5)))
    spool = take_spool.TakeSpool(tmp_path, rec.read)
    spool.prepare()
    rec.recording = False
    assert spool.flush() is None


def test_discard_removes_the_folder_and_a_late_open_makes_none(tmp_path):
    rec = Recorder(chunks_of(voice(0.5)))
    spool = take_spool.TakeSpool(tmp_path, rec.read)
    spool.prepare()
    spool.flush()
    spool.discard()
    assert take_spool.pending(tmp_path) == []
    late = take_spool.TakeSpool(tmp_path, rec.read)
    late.discard()                                       # the key came up before the folder was made
    assert late.prepare() is False and take_spool.pending(tmp_path) == []


def test_the_writer_thread_writes_while_the_take_goes_on(tmp_path):
    rec = Recorder(chunks_of(voice(0.3)))
    spool = take_spool.TakeSpool(tmp_path, rec.read, interval=0.02)
    assert spool.start()
    assert wait_for(lambda: spool.bytes_written > 0, timeout=2)
    rec.chunks += chunks_of(voice(0.3))
    assert wait_for(lambda: spool.bytes_written >= 2 * int(0.6 * RATE) - 2048, timeout=2)
    spool.discard()


def test_a_folder_it_cannot_make_is_not_a_failed_take(tmp_path):
    take_spool.folder(tmp_path).parent.mkdir(parents=True)
    take_spool.folder(tmp_path).write_text("a file where the folder should be")
    logged = []
    spool = take_spool.TakeSpool(tmp_path, Recorder().read, log=logged.append)
    assert spool.prepare() is False
    assert spool.flush() is None
    assert any("not written to disk" in line for line in logged)


def test_a_full_disk_mid_take_stops_the_writing_quietly(tmp_path, monkeypatch):
    rec = Recorder(chunks_of(voice(0.5)))
    logged = []
    spool = take_spool.TakeSpool(tmp_path, rec.read, log=logged.append)
    spool.prepare()

    def full(path, data):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(take_spool, "_write_atomic", full)
    assert spool.flush() is None
    rec.chunks += chunks_of(voice(0.5))
    assert spool.flush() is None
    assert sum("stopped writing" in line for line in logged) == 1


def test_only_its_own_folders_are_ever_read_or_removed(tmp_path):
    assert take_spool.assemble(tmp_path, "../history.json") is None
    assert take_spool.remove(tmp_path, "../../etc") is False
    base = take_spool.folder(tmp_path)
    (base / "not-a-take").mkdir(parents=True)
    assert take_spool.pending(tmp_path) == []


# ── the recorder's side ─────────────────────────────────────────────────────

def test_the_recorder_hands_over_what_this_take_has_recorded():
    import audio
    r = audio.AudioRecorder()
    assert r.take_chunks(0) is None                       # no take
    a, b = np.zeros(4, np.int16), np.ones(4, np.int16)
    with r._lock:
        r._buffer = [a, b]
        r.is_recording = True
        r._session = 5
    session, chunks = r.take_chunks(1)
    assert session == 5 and len(chunks) == 1 and chunks[0] is b
    with r._lock:
        r.is_recording = False
    assert r.take_chunks(0) is None


# ── through the pipeline ────────────────────────────────────────────────────

class SpoolAudio(H.FakeAudio):
    """A recorder whose take grows while the key is held."""

    def __init__(self, samples):
        super().__init__(H.speech_wav(0.1))
        self._samples = samples
        self._chunks = []
        self._session = 0
        self.is_recording = False

    def start(self):
        super().start()
        self._session += 1
        self._chunks = []
        self.is_recording = True

    def speak(self, seconds):
        n = sum(len(c) for c in self._chunks)
        self._chunks += chunks_of(self._samples[n:n + int(seconds * RATE)])

    def take_chunks(self, start=0):
        if not self.is_recording:
            return None
        return self._session, self._chunks[start:]

    def stop(self):
        self.stops += 1
        self.is_recording = False
        self._session += 1
        pcm = b"".join(c.tobytes() for c in self._chunks)
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(RATE)
            w.writeframes(pcm)
        return buf.getvalue()


def _settings(tmp_path, **values):
    (tmp_path / "settings.json").write_text(json.dumps(values))


def _press(p):
    p.on_hotkey_press()
    assert wait_for(lambda: p.audio.is_recording, timeout=2)


def _spool_of(p):
    return p._take_spool_for(p._current_press_id)


@pytest.fixture
def pipe(tmp_path, monkeypatch):
    monkeypatch.setattr(take_spool, "SEGMENT_S", 0.02)
    p = make_pipeline(tmp_path)
    p.audio = SpoolAudio(voice(10.0))
    p.is_recording = False
    p._processing_id = 0
    p._current_press_id = 0
    return p


def test_a_take_is_on_disk_while_the_key_is_held(pipe, tmp_path):
    _press(pipe)
    pipe.audio.speak(1.0)
    assert wait_for(lambda: _spool_of(pipe) is not None and _spool_of(pipe).bytes_written >= 2 * RATE,
                    timeout=3)
    assert len(take_spool.pending(tmp_path)) == 1


def test_a_take_that_ends_the_usual_way_leaves_nothing_behind(pipe, tmp_path):
    _press(pipe)
    pipe.audio.speak(2.0)
    assert wait_for(lambda: take_spool.pending(tmp_path), timeout=3)
    pipe._recording_start_time = time.time() - 2.0
    pipe.on_hotkey_release()
    assert wait_for(lambda: history(pipe), timeout=5)
    assert wait_for(lambda: take_spool.pending(tmp_path) == [], timeout=3)
    assert pipe.clipboard.pastes == ["Ok so ship it on monday."]


def test_a_cancelled_take_leaves_nothing_behind(pipe, tmp_path):
    _press(pipe)
    pipe.audio.speak(1.0)
    assert wait_for(lambda: take_spool.pending(tmp_path), timeout=3)
    pipe._on_overlay_cancel()
    assert wait_for(lambda: take_spool.pending(tmp_path) == [], timeout=3)


def test_a_crash_mid_take_comes_back_as_a_not_sent_card_with_its_audio(pipe, tmp_path):
    _press(pipe)
    pipe.audio.speak(3.0)
    assert wait_for(lambda: _spool_of(pipe) is not None and _spool_of(pipe).bytes_written >= 6 * RATE,
                    timeout=3)
    spooled = take_spool.pending(tmp_path)
    # The process dies here: nothing else runs. Next start:
    entries = pipe.ns["_recover_spooled_takes"]()
    [card] = history(pipe)
    assert card["failed"] and card["not_sent_reason"] == unsent.REASON_INTERRUPTED
    assert card["will_retry"] is False                    # waits for Try again
    path = unsent.resolve_file(tmp_path / unsent.UNSENT_DIRNAME, card["unsent_id"])
    assert path is not None
    assert wav_frames(path.read_bytes())[:6 * RATE] == voice(10.0).tobytes()[:6 * RATE]
    assert card["duration_s"] >= 2.9
    assert take_spool.pending(tmp_path) == [] and entries == 1 and spooled
    # Try again sends it like any other card.
    assert pipe.resend_unsent(card["unsent_id"])["ok"] is True
    assert history(pipe)[0]["styled"] == "Ok so ship it on monday."


def test_a_crash_right_after_the_press_makes_no_card(pipe, tmp_path):
    rec = Recorder([np.zeros(1024, np.int16)])           # the pre-roll's quiet, nothing said
    spool = take_spool.TakeSpool(tmp_path, rec.read)
    spool.prepare()
    spool.flush()
    assert pipe.ns["_recover_spooled_takes"]() == 0
    assert history(pipe) == [] and take_spool.pending(tmp_path) == []


def test_with_recent_recordings_off_nothing_is_written(pipe, tmp_path):
    _settings(tmp_path, keep_recent_audio=False)
    _press(pipe)
    pipe.audio.speak(1.0)
    time.sleep(0.2)
    assert take_spool.pending(tmp_path) == [] and _spool_of(pipe) is None


def test_with_recent_recordings_turned_off_since_a_left_take_is_deleted_not_recovered(pipe, tmp_path):
    rec = Recorder(chunks_of(voice(2.0)))
    spool = take_spool.TakeSpool(tmp_path, rec.read)
    spool.prepare()
    spool.flush()
    _settings(tmp_path, keep_recent_audio=False)
    assert pipe.ns["_recover_spooled_takes"]() == 0
    assert history(pipe) == [] and take_spool.pending(tmp_path) == []


def test_a_take_the_marker_already_brought_back_is_not_brought_back_twice(pipe, tmp_path):
    # The crash came after the key went up: the recording was kept and marked,
    # and the spool was still there for that instant.
    rec = Recorder(chunks_of(voice(2.0)))
    spool = take_spool.TakeSpool(tmp_path, rec.read)
    spool.prepare()
    spool.flush()
    import recent_audio
    kept = recent_audio.keep(tmp_path, H.speech_wav(2.0), {})
    take_marker.note(tmp_path, kept.name, spool=spool.take_id)
    for entry in take_marker.recover(tmp_path, history(pipe)):
        pipe.ns["append_history"](entry)
    assert pipe.ns["_recover_spooled_takes"](take_marker.spools(tmp_path)) == 0
    assert len(history(pipe)) == 1 and take_spool.pending(tmp_path) == []


def test_delete_them_now_takes_the_spool_too(pipe, tmp_path):
    rec = Recorder(chunks_of(voice(1.0)))
    spool = take_spool.TakeSpool(tmp_path, rec.read)
    spool.prepare()
    spool.flush()
    assert take_spool.delete_all(tmp_path) == 1
    # It lives in the recent recordings' folder, so "Delete all my data"
    # (which removes that folder whole) and the logs bundle (which never
    # reads it) treat it as they treat them.
    import privacy_data
    import recent_audio
    assert take_spool.folder(tmp_path).parent == recent_audio.folder(tmp_path)
    assert recent_audio.DIRNAME in privacy_data.DATA_FOLDERS


def test_delete_them_now_in_settings_removes_a_left_take(pipe, tmp_path):
    rec = Recorder(chunks_of(voice(1.0)))
    spool = take_spool.TakeSpool(tmp_path, rec.read)
    spool.prepare()
    spool.flush()
    assert pipe._delete_spooled_takes() == 1
    assert take_spool.pending(tmp_path) == []


def test_a_spool_folder_does_not_count_as_a_recent_recording(tmp_path):
    import recent_audio
    recent_audio.keep(tmp_path, H.speech_wav(0.5), {})
    rec = Recorder(chunks_of(voice(1.0)))
    spool = take_spool.TakeSpool(tmp_path, rec.read)
    spool.prepare()
    spool.flush()
    assert len(recent_audio.files(tmp_path)) == 1
    assert recent_audio.summary(tmp_path, {})["count"] == 1


def test_no_spool_is_made_for_a_take_the_key_already_ended(pipe, tmp_path):
    # The key came up while the recorder was starting: processing has begun
    # and will not look for a spool made after it.
    pipe._current_press_id = 4
    pipe.is_recording = False
    assert pipe._start_take_spool(4) is None
    time.sleep(0.1)
    assert take_spool.pending(tmp_path) == []


def test_a_slow_stop_keeps_the_spool_until_the_recording_is_kept(pipe, tmp_path, monkeypatch):
    H.fast_limits(monkeypatch, PREPARE_DEADLINE_S=0.3, WEDGE_DEADLINE_S=0.3)
    _press(pipe)
    pipe.audio.speak(2.0)
    assert wait_for(lambda: take_spool.pending(tmp_path), timeout=3)
    hang = H.Hang(10)
    real_stop = pipe.audio.stop

    def slow_stop():
        hang.wait()
        return real_stop()
    pipe.audio.stop = slow_stop
    pipe._recording_start_time = time.time() - 2.0
    pipe.on_hotkey_release()
    assert wait_for(lambda: pipe.page.statuses and pipe.page.statuses[-1] == "error", timeout=5)
    assert take_spool.pending(tmp_path), "the stop has not returned: the copy on disk is all there is"
    hang.release.set()
    assert wait_for(lambda: take_spool.pending(tmp_path) == [], timeout=5)
    # Kept as Not sent once the stop came back (and sent from there by itself).
    assert wait_for(lambda: len(history(pipe)) == 1, timeout=3)
    assert any("slow stop's recording is kept" in m for m in pipe.logged)


def test_a_wedged_take_kept_as_not_sent_is_not_brought_back_again(pipe, tmp_path):
    _press(pipe)
    pipe.audio.speak(2.0)
    assert wait_for(lambda: take_spool.pending(tmp_path), timeout=3)
    assert pipe._keep_wedged_take(H.speech_wav(2.0)) is True
    assert take_spool.pending(tmp_path) == []
    assert pipe.ns["_recover_spooled_takes"]() == 0
    assert len(history(pipe)) == 1


def test_a_folder_windows_will_not_let_go_of_never_comes_back_as_a_cut_short_take(pipe, tmp_path, monkeypatch):
    import shutil as _shutil
    rec = Recorder(chunks_of(voice(2.0)))
    spool = take_spool.TakeSpool(tmp_path, rec.read)
    spool.prepare()
    spool.flush()
    real = _shutil.rmtree
    monkeypatch.setattr(take_spool.shutil, "rmtree", lambda path, ignore_errors=False: None)
    spool.discard()                                      # the words went; the folder is held
    assert take_spool.pending(tmp_path) == [], "renamed out of the takes at once"
    monkeypatch.setattr(take_spool.shutil, "rmtree", real)
    assert pipe.ns["_recover_spooled_takes"]() == 0
    assert history(pipe) == []
    assert list(take_spool.folder(tmp_path).iterdir()) == [], "and tidied away at the next start"


# ── the take marker and the spool, together at start-up (review findings) ──

def _marked_take_with_spool(tmp_path, kept_seconds=2.0, spool_seconds=2.0):
    import recent_audio
    rec = Recorder(chunks_of(voice(spool_seconds)))
    spool = take_spool.TakeSpool(tmp_path, rec.read)
    spool.prepare()
    spool.flush()
    kept = recent_audio.keep(tmp_path, H.speech_wav(kept_seconds), {})
    take_marker.note(tmp_path, kept.name, spool=spool.take_id)
    return kept, spool


def _start_up(pipe):
    return pipe.ns["_recover_spooled_takes"](pipe.ns["_recover_interrupted_takes"]())


def test_a_marked_take_that_could_not_be_copied_keeps_its_mark_and_its_spool(pipe, tmp_path, monkeypatch):
    kept, spool = _marked_take_with_spool(tmp_path)
    real = take_marker.shutil.copyfile

    def full_disk(*a, **k):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(take_marker.shutil, "copyfile", full_disk)
    monkeypatch.setattr(take_spool, "recovery_card", lambda *a, **k: None)   # nor can the spool be kept
    _start_up(pipe)
    assert history(pipe) == []
    assert take_marker.pending(tmp_path), "the mark stays for the next start"
    assert take_spool.pending(tmp_path) == [spool.take_id], "and so does the spooled copy"
    monkeypatch.setattr(take_marker.shutil, "copyfile", real)
    monkeypatch.undo()
    _start_up(pipe)                                       # the next start, with room again
    assert [h["not_sent_reason"] for h in history(pipe)] == [unsent.REASON_INTERRUPTED]
    assert take_marker.pending(tmp_path) == [] and take_spool.pending(tmp_path) == []


def test_a_marked_take_whose_recording_is_gone_comes_back_from_its_spool(pipe, tmp_path):
    kept, spool = _marked_take_with_spool(tmp_path)
    kept.unlink()                                         # "Delete them now", or rotated out
    assert _start_up(pipe) == 1
    [card] = history(pipe)
    assert card["not_sent_reason"] == unsent.REASON_INTERRUPTED and "audio" not in card
    assert take_marker.pending(tmp_path) == []


def test_a_kept_recording_cut_short_by_a_power_cut_gives_way_to_the_fuller_spool(pipe, tmp_path):
    kept, spool = _marked_take_with_spool(tmp_path, kept_seconds=0.5, spool_seconds=4.0)
    assert _start_up(pipe) == 1
    [card] = history(pipe)
    path = unsent.resolve_file(tmp_path / unsent.UNSENT_DIRNAME, card["unsent_id"])
    assert card["duration_s"] >= 3.9 and path.stat().st_size > 4 * 32000


def test_a_marked_take_and_its_spool_come_back_once(pipe, tmp_path):
    _marked_take_with_spool(tmp_path)
    _start_up(pipe)
    assert len(history(pipe)) == 1 and take_spool.pending(tmp_path) == []
    _start_up(pipe)
    assert len(history(pipe)) == 1


def test_the_spool_stays_while_the_take_is_being_turned_into_text(pipe, tmp_path):
    hang = H.Hang(10)
    pipe.transcriber.hang = hang
    _press(pipe)
    pipe.audio.speak(2.0)
    assert wait_for(lambda: take_spool.pending(tmp_path), timeout=3)
    pipe._recording_start_time = time.time() - 2.0
    pipe.on_hotkey_release()
    assert wait_for(lambda: hang.entered.is_set(), timeout=3)
    assert take_spool.pending(tmp_path), "kept, made durable piece by piece, until the words are in"
    assert take_marker.spools(tmp_path), "and the mark names it"
    hang.release.set()
    assert wait_for(lambda: take_spool.pending(tmp_path) == [], timeout=5)
