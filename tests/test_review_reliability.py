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


def test_a_source_restarted_after_its_meeting_ended_is_closed_even_if_another_meeting_began(monkeypatch):
    """A microphone being opened again when the meeting is finished, and a
    new meeting started before it opened: the old one was left open (the
    microphone light on, a helper process running) for as long as Waffler
    ran, because the check only asked "is anything recording?"."""
    import threading
    import meetings.recorder as rec
    from _meeting_fakes import FastSource, flaky_backend

    isolate(monkeypatch)
    monkeypatch.setattr(rec, "STALL_S", 0.5)
    monkeypatch.setattr(rec, "RESTART_AFTER_S", (0.1,))
    release = threading.Event()
    in_restart = threading.Event()

    class Slow(FastSource):
        running = False

        def start(self):
            super().start()
            self.running = True

        def stop(self):
            self.running = False

        def restart(self):
            in_restart.set()
            release.wait(10)
            self.start()
            return ""

    old = Slow("mic", per_pull=1.0, stop_after=3)
    new = FastSource("mic", per_pull=1.0)
    made = iter([[old], [new]])
    store = Store()
    store.set_settings({"auto_enhance": False})
    hold = threading.Event()
    svc = Service(store=store, source_factory=lambda s: next(made), transcribe_backend=flaky_backend(block=hold))
    try:
        svc.start_recording()
        assert in_restart.wait(10)
        svc.stop_recording()
        svc.start_recording()
        release.set()
        assert wait_for(lambda: old.starts >= 2, timeout=5), "the slow start finished"
        assert wait_for(lambda: not old.running, timeout=5), "the old microphone is closed"
    finally:
        release.set()
        svc.stop_recording()
        hold.set()


def test_two_finishes_of_one_meeting_at_once_never_store_a_chunk_twice(monkeypatch):
    """The retry loop, a rewrite and the end of a recording can each finish a
    meeting's waiting audio. Run at the same moment (a rewrite is not under
    the recorder's lock), the second could take a part that overlaps the
    first's: the first then failed on files taken from under it (the
    meeting marked failed), and a chunk in both parts could be stored twice."""
    import threading
    import meetings.recorder as rec
    from meetings import audioproc
    from meetings.paths import audio_dir
    from meetings.recorder import chunk_name, finish_waiting

    isolate(monkeypatch)
    monkeypatch.setattr(rec, "part_seconds", lambda settings=None: 60.0)
    store = Store()
    note = store.create_note(template_id="general")
    for i in range(6):
        (audio_dir(note["id"]) / (chunk_name(1, 20.0 * i, "mic") + ".wait.flac")).write_bytes(
            audioproc.to_flac(_audio(20)))
    calls = {"n": 0}

    def backend(audio, provider, model, language):
        calls["n"] += 1
        return [{"start": 0.5, "end": 2.0, "text": f"Part {calls['n']}."}]
    real = rec._written
    second: list = []

    def written(path, keep):
        real(path, keep)
        if not second:                      # half way through marking the first part
            t = threading.Thread(target=lambda: _quiet(finish_waiting, store, note["id"], backend))
            second.append(t)
            t.start()
            t.join(1.0)
    monkeypatch.setattr(rec, "_written", written)
    finish_waiting(store, note["id"], backend=backend)       # used to fail: its files taken from under it
    second[0].join(10)
    assert not waiting_files(note["id"])
    starts = sorted(s["start_s"] for s in store.segments(note["id"]))
    assert len(starts) == len(set(starts)), f"a chunk stored twice: {starts}"


def _quiet(fn, *a):
    try:
        fn(*a[:2], backend=a[2])
    except Exception:  # noqa: BLE001
        pass


def test_recording_carries_on_when_windows_holds_the_tail_file(monkeypatch):
    """On Windows a file another program has open (a virus scanner, the
    search indexer) can be neither replaced nor removed. A .tail that could
    not be saved over was then removed outside any guard: the error ended
    the recording thread, and the meeting looked as if it was recording
    while nothing more was kept."""
    import pathlib
    import threading
    import meetings.recorder as rec
    from _meeting_fakes import FastSource, flaky_backend

    isolate(monkeypatch)
    monkeypatch.setattr(rec, "TAIL_EVERY_S", 0.2)
    store = Store()
    store.set_settings({"auto_enhance": False})
    mic = FastSource("mic", per_pull=1.0)
    hold = threading.Event()
    svc = Service(store=store, source_factory=lambda s: [mic], transcribe_backend=flaky_backend(block=hold))
    real_save, real_unlink = rec._save, pathlib.Path.unlink
    saves = {"n": 0}

    def save(path, audio):
        if path.name.endswith(".tail"):
            saves["n"] += 1
            if saves["n"] >= 2:
                raise PermissionError(13, "Access is denied", str(path))
        return real_save(path, audio)

    def unlink(self, missing_ok=False):
        if self.name.endswith(".tail"):
            raise PermissionError(13, "Access is denied", str(self))
        return real_unlink(self, missing_ok=missing_ok)
    monkeypatch.setattr(rec, "_save", save)
    monkeypatch.setattr(pathlib.Path, "unlink", unlink)
    try:
        svc.start_recording()
        assert wait_for(lambda: saves["n"] >= 3, timeout=10), "the tail is still being saved"
        assert svc.recorder._thread.is_alive(), "the recording thread is still running"
    finally:
        svc.stop_recording()
        hold.set()


def test_a_chunk_that_cannot_be_read_is_set_aside_and_the_rest_written_down(monkeypatch):
    """A corrupt or unreadable waiting chunk used to stop the rest of its
    meeting being written down, tried again for ever. After a few tries it
    is set aside (kept, renamed, in case it can be recovered), the
    transcript says plainly which stretch is missing, and the rest goes on."""
    from meetings import audioproc
    from meetings.paths import audio_dir
    from meetings.recorder import chunk_name, finish_waiting

    isolate(monkeypatch)
    store = Store()
    note = store.create_note(template_id="general")
    folder = audio_dir(note["id"])
    for i in range(3):
        path = folder / (chunk_name(1, 260.0 + 25.0 * i, "mic") + ".wait.flac")
        path.write_bytes(audioproc.to_flac(_audio(25)) if i != 1 else b"not audio at all" * 100)
    tries = 0
    for _ in range(10):
        tries += 1
        try:
            finish_waiting(store, note["id"], backend=_words)
            break
        except Exception:  # noqa: BLE001 - tried again, as the retry loop would
            continue
    assert tries <= 5, "it stops trying after a few goes"
    assert not waiting_files(note["id"]), "nothing waits for ever"
    kept = [p.name for p in folder.iterdir() if "285000" in p.name]
    assert kept and not kept[0].endswith(".flac"), f"the bad piece is kept, set aside: {kept}"
    texts = [s["text"] for s in store.segments(note["id"])]
    assert "4:45 to 5:10 couldn't be transcribed." in texts, texts
    assert texts.count("Some words.") == 2, "the pieces either side are written down"


def test_delete_all_my_data_clears_the_record_of_chunks_written_down(monkeypatch):
    isolate(monkeypatch)
    store = Store()
    note = store.create_note(template_id="general")
    store.add_chunk_lines(note["id"], [{"start_s": 1.0, "end_s": 2.0, "text": "Hi.", "source": "mic",
                                        "session_n": 1}], ["s1_000000_mic"])
    store.wipe()
    assert store.db.execute("SELECT COUNT(*) FROM written_chunks").fetchone()[0] == 0


def test_a_tail_windows_would_not_delete_is_removed_later(monkeypatch):
    """A .tail Windows refused to delete (a scanner had it open) was
    forgotten and stayed on disk for good."""
    import pathlib
    from meetings.paths import audio_dir
    from meetings.recorder import Recorder

    isolate(monkeypatch)
    store = Store()
    note = store.create_note(template_id="general")
    tail = audio_dir(note["id"]) / "s1_000000_mic.tail"
    tail.write_bytes(b"x")
    rec = Recorder(store)
    rec._tails = {tail}
    real_unlink = pathlib.Path.unlink
    held = {"on": True}

    def unlink(self, missing_ok=False):
        if held["on"] and self.name.endswith(".tail"):
            raise PermissionError(13, "Access is denied", str(self))
        return real_unlink(self, missing_ok=missing_ok)
    monkeypatch.setattr(pathlib.Path, "unlink", unlink)
    rec._drop_tails()
    assert tail.exists()
    held["on"] = False
    rec._drop_tails()                                  # the next chunk
    assert not tail.exists(), "tried again, and gone"


def test_a_tail_left_from_an_earlier_run_is_removed_at_start(monkeypatch):
    from meetings import audioproc
    from meetings.paths import audio_dir

    isolate(monkeypatch)
    store = Store()
    note = store.create_note(template_id="general")
    store.update_note(note["id"], status="ready")
    folder = audio_dir(note["id"])
    (folder / "s1_000000_mic.flac").write_bytes(audioproc.to_flac(speech(5)))
    (folder / "s1_000000_mic.tail").write_bytes(audioproc.to_flac(speech(3)))
    Service(store=store, transcribe_backend=_words, llm_backend=_Writer())
    assert not (folder / "s1_000000_mic.tail").exists()
    assert (folder / "s1_000000_mic.flac").exists()
