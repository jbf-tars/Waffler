"""Security review of what Waffler gained on 10-11 December 2026
(reports/security-11dec.md): the voice model's download and loading, Claude
reading a meeting while it is recorded, and the voice-print data. Each test
here failed before its fix. Fakes, made-up models and a temporary data folder
only: no network, no real data folder."""
import hashlib
import os
import subprocess
import sys
import threading
import time
import types

import numpy as np
import pytest

from src import claude_connector as cc
from src.meetings import onnx_lite as OL, people_memory as PM, speakers as S, voices as V
from tests.test_claude_live_meeting import LAST, call, home  # noqa: F401 - the fixture
from tests.test_onnx_lite import speaker_model
from tests.test_people_memory import meeting, speaker_of, store  # noqa: F401 - the fixture

posix_only = pytest.mark.skipif(os.name == "nt", reason="Windows keeps no process id in the lock file")


@pytest.fixture
def no_onnxruntime(monkeypatch):
    import builtins
    real = builtins.__import__

    def fake(name, *a, **k):
        if name == "onnxruntime":
            raise ImportError("not here")
        return real(name, *a, **k)
    monkeypatch.setattr(builtins, "__import__", fake)


def _tone():
    t = np.arange(2 * V.RATE) / V.RATE
    return (0.2 * np.sin(2 * np.pi * 150 * t) * (0.6 + 0.4 * np.sin(2 * np.pi * 4 * t) ** 2)).astype(np.float32)


# ── the voice model: the file whose digest was checked is the one parsed ────

def test_a_model_swapped_after_its_digest_was_taken_is_never_the_one_parsed(no_onnxruntime, monkeypatch):
    """voices.load_model took the SHA-256 of the file on one read and parsed
    the file again, by its path, on another: a file put in its place between
    the two was parsed unchecked. The model is now read once, and the bytes
    whose digest was checked are the bytes parsed."""
    monkeypatch.setattr(V, "MODEL_MIN_BYTES", 100)
    good, _ = speaker_model(seed=22)
    other, _ = speaker_model(seed=23)
    path = V.model_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(good)
    monkeypatch.setattr(V, "MODEL_SHA256", hashlib.sha256(good).hexdigest())

    class SwapOnceChecked:
        """A SHA-256 that, the moment its digest is read, has another model
        put where the checked one was."""

        def __init__(self, data=b""):
            self._h = hashlib.sha256(data)

        def update(self, data):
            self._h.update(data)

        def hexdigest(self):
            digest = self._h.hexdigest()
            path.write_bytes(other)
            return digest
    monkeypatch.setattr(V, "hashlib", types.SimpleNamespace(sha256=SwapOnceChecked))

    emb = V.load_model(path)
    want = V.OnnxEmbedder(OL.Session(good)).embed(_tone())
    swapped = V.OnnxEmbedder(OL.Session(other)).embed(_tone())
    assert not np.allclose(want, swapped, atol=1e-3)                 # the two models tell apart
    assert np.allclose(emb.embed(_tone()), want, atol=1e-5)


# ── Claude reading a meeting being recorded: is Waffler still open? ─────────

def _sleeper():
    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])


@posix_only
def test_a_process_number_reused_after_waffler_closed_does_not_make_a_meeting_live(home):
    """The lock file keeps the number of the Waffler that wrote it after that
    Waffler has gone; once another process has that number, Waffler was taken
    to be open, and a recording it was cut off from was "still being
    recorded" (for ever longer), and the latest meeting. A process that
    started after the lock was written is not the Waffler that wrote it."""
    lock = home["data"] / "single-instance.lock"
    other = _sleeper()
    try:
        lock.write_text(f"{other.pid}\n", encoding="utf-8")
        hour_ago = time.time() - 3600                             # Waffler wrote it an hour ago, then quit
        os.utime(lock, (hour_ago, hour_ago))
        assert cc._waffler_open() is False
        assert call("get_current_meeting")[0] == {"recording": False, "message": cc.NOT_RECORDING}
        m = call("get_latest_meeting")[0]["meeting"]
        assert m["id"] == home["live"] and m["recording"] is False and m["unfinished"] == cc.CLOSED_DURING
    finally:
        other.kill()
        other.wait()
    # The Waffler that wrote the lock (this process stands in for it) is still open.
    lock.write_text(f"{os.getpid()}\n", encoding="utf-8")
    assert cc._waffler_open() is True


@posix_only
def test_a_lock_file_number_too_large_for_a_process_breaks_nothing(home):
    """os.kill raises OverflowError (not OSError) for a number past a C int:
    every tool that reads meetings failed while a meeting was marked as
    being recorded."""
    (home["data"] / "single-instance.lock").write_text("99999999999999999999\n", encoding="utf-8")
    assert cc._waffler_open() is None                              # can't tell: the meeting's mark is believed
    body, err = call("get_current_meeting")
    assert not err and body["meeting"]["recording"] is True
    assert call("search_meetings")[1] is False


@posix_only
def test_a_lock_that_is_not_a_plain_file_never_holds_the_connector_up(home):
    """Reading a named pipe put where the lock file was waited for a writer
    for ever, and with it every tool that reads meetings."""
    lock = home["data"] / "single-instance.lock"
    lock.unlink()
    os.mkfifo(lock)
    got = []
    worker = threading.Thread(target=lambda: got.append(cc._waffler_open()), daemon=True)
    worker.start()
    worker.join(3)
    in_time = not worker.is_alive()
    if not in_time:                                                # let the old way's read go
        os.close(os.open(lock, os.O_WRONLY | os.O_NONBLOCK))
        worker.join(5)
    assert in_time and got == [None]


# ── Claude reading a meeting being recorded: how much one answer carries ────

def test_the_latest_meeting_while_it_is_recorded_carries_only_its_newest_words(home, monkeypatch):
    """get_latest_meeting answers with the meeting being recorded now, and
    gave all of its transcript however long it had run; get_current_meeting
    gives at most CURRENT_MAX_CHARS of the newest words. Both do now."""
    monkeypatch.setattr(cc, "CURRENT_MAX_CHARS", 200)
    m = call("get_latest_meeting")[0]["meeting"]
    assert m["id"] == home["live"] and m["recording"] is True
    assert len(m["transcript"]) <= 200 and m["transcript"].endswith(LAST)
    assert "get_meeting_transcript" in m["earlier_words_left_out"]
    home["store"].update_note(home["live"], status="ready")      # finished: the whole transcript, as before
    m = call("get_latest_meeting")[0]["meeting"]
    assert m["transcript"].startswith("Me: Point number 0") and "earlier_words_left_out" not in m


# ── the voice-print data: nothing learned while recognising is off ──────────

def test_turned_off_moving_a_line_teaches_the_named_voice_nothing(store):
    """Moving a line re-measured the voice of every person named in the
    meeting and stored it as their sample (people_memory.relearn), with
    "Recognise people by voice" off as well as on."""
    note = meeting(store, "Call", [(1, 6), (2, 6), (1, 5), (2, 5)])
    a = speaker_of(store, note, 0)
    S.rename(store, note, a, "Sarah")
    pid = PM.find(store, "Sarah")
    store.set_settings({PM.SETTING: False})

    def kept():
        return [tuple(r) for r in store.db.execute(
            "SELECT note_id, speaker_id, vec, seconds FROM people_samples WHERE person_id=? ORDER BY note_id",
            (pid,))]
    before = kept()
    assert before
    S.move_line(store, note, store.segments(note)[1]["id"], a)
    assert kept() == before


# ── the voice-print data: Forget ────────────────────────────────────────────

def test_a_forgotten_voice_is_not_left_in_the_write_ahead_log(store):
    """Forget deleted the prints from the database, and its checkpoint wrote
    that through to the database file, but the earlier copies of the prints
    stayed in the meetings.db-wal file beside it for as long as Waffler ran."""
    named = meeting(store, "Monday", [(1, 6), (2, 6), (1, 5), (2, 5)])
    S.rename(store, named, speaker_of(store, named, 0), "Sarah")
    pid = PM.find(store, "Sarah")
    sample = store.db.execute("SELECT vec FROM people_samples WHERE person_id=?", (pid,)).fetchone()["vec"]
    needle = sample[1:60].encode()
    wal = store.path.with_name(store.path.name + "-wal")
    assert needle in wal.read_bytes()
    assert PM.forget(store, pid)
    left = {p.name: p.read_bytes().count(needle) for p in (store.path, wal) if p.exists()}
    assert set(left.values()) <= {0}, left


def test_forgetting_yourself_takes_your_voice_from_the_meetings_it_was_learned_from(store):
    """The owner's print is learned from the "Me" speaker when the room is
    split into voices, with no link from that speaker to the owner, so Forget
    left those speakers' voice measurements in every such meeting."""
    meeting(store, "Mine", [(2, 6), (2, 6)], mic=[(1, 8), (1, 9), (1, 8)])
    room = meeting(store, "Room", [], mic=[(3, 9), (1, 6), (3, 9), (1, 4), (1, 9), (1, 8)],
                   settings={"split_room_voices": True}, seed=5)
    me = next(p for p in PM.everyone(store) if p["me"])
    mine = [r["id"] for r in store.db.execute("SELECT id FROM note_speakers WHERE note_id=? AND me=1", (room,))]
    learned = {r["speaker_id"] for r in store.db.execute("SELECT speaker_id FROM people_samples WHERE note_id=?",
                                                         (room,))}
    assert mine and set(mine) <= learned                           # the print came from these speakers
    assert PM.forget(store, me["id"])
    for sid in mine:
        assert store.db.execute("SELECT COUNT(*) FROM speaker_voices WHERE note_id=? AND id=?",
                                (room, sid)).fetchone()[0] == 0
        assert store.db.execute("SELECT COUNT(*) FROM speaker_lines WHERE note_id=? AND speaker=?",
                                (room, sid)).fetchone()[0] == 0
    assert store.db.execute("SELECT COUNT(*) FROM owner_samples").fetchone()[0] == 0
