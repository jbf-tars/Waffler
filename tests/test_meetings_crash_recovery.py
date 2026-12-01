"""A meeting Waffler closed in the middle of (a crash, a forced quit, a power
cut) is finished on the next start: the audio saved but never written down
is written down, the notes are written, its recording is ended, and it is
never quietly called "ready" while part of it is missing
(waffler-reliability.md, defect 3)."""
import json

from _meeting_fakes import isolate, speech, wait_for
from meetings import audioproc
from meetings.paths import audio_dir
from meetings.recorder import chunk_name
from meetings.service import INTERRUPTED_START, Service
from meetings.store import Store


class Writer:
    def __init__(self):
        self.asked = []

    def __call__(self, system, messages):
        self.asked.append(messages[-1]["content"])
        if "<transcript>" in messages[-1]["content"]:
            return "Title: Budget review\n\n- The budget is agreed."
        raise RuntimeError("only notes in this test")


def heard(audio, provider, model, language):
    return [{"start": 0.5, "end": 2.0, "text": "Second half of the meeting."}]


def _left_by_a_crash(store, wait_name=".wait.flac"):
    """A note Waffler closed while recording: two chunks saved, only the
    first written down; and the few seconds after them in a .tail."""
    note = store.create_note(template_id="general")
    session = store.start_session(note["id"])
    store.update_note(note["id"], status="recording")
    folder = audio_dir(note["id"])
    (folder / (chunk_name(1, 0.0, "mic") + ".flac")).write_bytes(audioproc.to_flac(speech(20)))
    store.add_segments(note["id"], [{"start_s": 1.0, "end_s": 3.0, "text": "First half.",
                                     "source": "mic", "session_n": 1}])
    (folder / (chunk_name(1, 20.0, "mic") + wait_name)).write_bytes(audioproc.to_flac(speech(20)))
    (folder / (chunk_name(1, 40.0, "mic") + ".tail")).write_bytes(audioproc.to_flac(speech(6)))
    return note, session


def test_a_meeting_cut_short_by_a_crash_is_written_down_and_gets_its_notes(monkeypatch):
    isolate(monkeypatch)
    store = Store()
    note, session = _left_by_a_crash(store)
    writer = Writer()
    svc = Service(store=store, transcribe_backend=heard, llm_backend=writer)
    assert wait_for(lambda: store.get_note(note["id"])["summary"] != "", timeout=20)
    got = store.get_note(note["id"], with_segments=True)
    assert got["status"] == "ready"
    texts = [s["text"] for s in got["segments"]]
    assert texts.count("Second half of the meeting.") == 2, "the waiting chunk and the tail"
    assert "First half." in texts
    assert "The budget is agreed." in got["summary"] and got["title"] == "Budget review"
    ended = store.db.execute("SELECT ended_at FROM sessions WHERE id=?", (session["id"],)).fetchone()[0]
    assert ended, "the recording is ended"
    assert got["duration_s"] >= 45, "its length is the audio that was saved"
    assert got["error"].startswith(INTERRUPTED_START), "the person is told the meeting was cut short"
    assert "0:46" in got["error"]
    assert not [f for f in audio_dir(note["id"]).iterdir() if ".wait" in f.name or f.suffix == ".tail"]
    assert svc.recorder.state()["recording"] is False


def test_an_old_chunk_saved_before_it_was_written_down_is_found(monkeypatch):
    """Before this fix a chunk was saved as a plain .flac before it was sent:
    one with no lines in its time is written down on recovery."""
    isolate(monkeypatch)
    store = Store()
    note, _ = _left_by_a_crash(store, wait_name=".flac")
    svc = Service(store=store, transcribe_backend=heard, llm_backend=Writer())
    assert wait_for(lambda: store.get_note(note["id"])["summary"] != "", timeout=20)
    texts = [s["text"] for s in store.segments(note["id"])]
    assert texts.count("Second half of the meeting.") == 2 and texts.count("First half.") == 1
    assert svc


def test_while_it_is_being_finished_it_is_not_called_ready(monkeypatch):
    isolate(monkeypatch)
    import threading
    store = Store()
    note, _ = _left_by_a_crash(store)
    hold = threading.Event()

    def slow(audio, provider, model, language):
        hold.wait(20)
        return heard(audio, provider, model, language)
    Service(store=store, transcribe_backend=slow, llm_backend=Writer())
    try:
        got = store.get_note(note["id"])
        assert got["status"] == "processing" and got["error"].startswith(INTERRUPTED_START)
    finally:
        hold.set()
    assert wait_for(lambda: store.get_note(note["id"])["status"] == "ready", timeout=20)


def test_a_failed_recovery_says_so_and_keeps_the_audio(monkeypatch):
    isolate(monkeypatch)
    store = Store()
    note, _ = _left_by_a_crash(store)

    class Down(Exception):
        pass

    def down(audio, provider, model, language):
        raise Down("no network")
    Service(store=store, transcribe_backend=down, llm_backend=Writer())
    assert wait_for(lambda: store.get_note(note["id"])["status"] == "ready", timeout=20)
    got = store.get_note(note["id"])
    assert got["error"] and got["summary"] == "", "no notes from half a transcript"
    assert any(".wait" in f.name for f in audio_dir(note["id"]).iterdir()), "the audio still waits"


def test_a_note_that_was_only_writing_notes_is_finished_without_the_crash_line(monkeypatch):
    isolate(monkeypatch)
    store = Store()
    note = store.create_note(template_id="general")
    s = store.start_session(note["id"])
    store.add_segments(note["id"], [{"start_s": 1, "end_s": 2, "text": "Hello.", "source": "mic"}])
    store.end_session(s["id"], note["id"], 10.0)
    store.update_note(note["id"], status="processing")
    Service(store=store, transcribe_backend=heard, llm_backend=Writer())
    assert wait_for(lambda: store.get_note(note["id"])["summary"] != "", timeout=20)
    got = store.get_note(note["id"])
    assert got["status"] == "ready" and got["error"] == ""
    assert json.dumps(got)
