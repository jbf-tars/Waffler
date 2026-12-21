"""A part of a meeting that could not be written down, or notes that could not
be written, are tried again by themselves: soon, then less often, at the next
start, and when the network is back. Until then the meeting says what is
wrong, and its notes are never written from a transcript with a gap in it
(waffler-reliability.md, defect 4)."""
import hashlib

import numpy as np

from _meeting_fakes import FakeClock, isolate, speech, wait_for
from meetings import llm, store as store_mod
from meetings import transcribe as mt
from meetings.recorder import waiting_files
from meetings.service import Service
from meetings.store import Store


class Down(Exception):
    pass


def _meeting_audio():
    """A minute of speech that changes as it goes, so no two chunks are alike."""
    a = speech(70)
    return (a * np.linspace(0.4, 1.0, len(a))).astype(np.float32)


class Transcriber:
    """Fails the second chunk it ever sees, `times` requests in a row, then works."""

    def __init__(self, times):
        self.times = times
        self.seen = []

    def __call__(self, audio, provider, model, language):
        fp = hashlib.sha1(audio.tobytes()).hexdigest()
        if fp not in self.seen:
            self.seen.append(fp)
        n = self.seen.index(fp) + 1
        if n == 2 and self.times > 0:
            self.times -= 1
            e = Down("upstream")
            e.status_code = 503
            raise e
        return [{"start": 0.5, "end": 2.0, "text": f"Chunk {n} words."}]


class Writer:
    def __init__(self, fail=0):
        self.fail = fail
        self.notes_from = []

    def __call__(self, system, messages):
        content = messages[-1]["content"]
        if "<transcript>" not in content:
            raise RuntimeError("only notes here")
        if self.fail > 0:
            self.fail -= 1
            e = Down("server error")
            e.status_code = 500
            raise e
        self.notes_from.append(content)
        return "Title: Weekly sync\n\n- Everything was covered."


def _start(transcriber, writer, clock):
    svc = Service(store=Store(), transcribe_backend=transcriber, llm_backend=writer)
    svc.clock = clock
    svc.network_up = lambda: True
    return svc


def test_a_chunk_that_fails_is_retried_by_itself_and_notes_wait_for_it(monkeypatch):
    isolate(monkeypatch)
    clock = FakeClock()
    # 2 providers a try: fails in the recording, again when it ends, then works.
    transcriber, writer = Transcriber(times=4), Writer()
    svc = _start(transcriber, writer, clock)
    note = svc.store.create_note(template_id="general")
    svc.ingest_audio(note["id"], _meeting_audio())
    store = svc.store
    assert wait_for(lambda: store.get_note(note["id"])["status"] == "ready", timeout=20)
    stuck = store.get_note(note["id"], with_segments=True)
    assert stuck["error"] and "retried" in stuck["error"], stuck["error"]
    assert stuck["summary"] == "" and writer.notes_from == [], "no notes from a transcript with a gap"
    assert waiting_files(note["id"]), "the chunk still waits on disk"
    assert note["id"] in store.retries(), "and a retry is booked"

    svc.network_up = lambda: False        # no "the network is back": only what is due is tried
    svc.start_retry_loop(every_s=0.05)
    clock.advance(30)                     # not yet due
    assert not wait_for(lambda: store.get_note(note["id"])["summary"], timeout=0.5)
    clock.advance(40)                     # a minute on: due
    assert wait_for(lambda: store.get_note(note["id"])["summary"], timeout=20)
    done = store.get_note(note["id"], with_segments=True)
    texts = {s["text"] for s in done["segments"]}
    assert {"Chunk 1 words.", "Chunk 2 words.", "Chunk 3 words."} <= texts
    assert done["error"] == "" and done["status"] == "ready"
    assert len(writer.notes_from) == 1 and "Chunk 2 words." in writer.notes_from[0]
    assert waiting_files(note["id"]) == [] and note["id"] not in store.retries()


def test_a_retry_is_booked_before_the_meeting_is_said_to_be_over(monkeypatch):
    """Said first, a meeting could be finished with nothing booked (Windows, 21 Dec 2026)."""
    isolate(monkeypatch)
    svc = _start(Transcriber(times=10_000), Writer(), FakeClock())
    store, booked = svc.store, []
    real = store.update_note

    def update(note_id, **fields):
        if fields.get("error") and fields.get("status") == "ready":
            booked.append(note_id in store.retries())
        return real(note_id, **fields)
    monkeypatch.setattr(store, "update_note", update)
    note = store.create_note(template_id="general")
    svc.ingest_audio(note["id"], _meeting_audio())
    assert wait_for(lambda: store.get_note(note["id"])["error"] and store.retries(), timeout=20)
    assert booked and all(booked), booked


def test_it_backs_off_and_the_error_stays_until_it_is_fixed(monkeypatch):
    isolate(monkeypatch)
    clock = FakeClock()
    transcriber, writer = Transcriber(times=10_000), Writer()
    svc = _start(transcriber, writer, clock)
    note = svc.store.create_note(template_id="general")
    svc.ingest_audio(note["id"], _meeting_audio())
    store = svc.store
    assert wait_for(lambda: note["id"] in store.retries(), timeout=20)
    first = store.retries()[note["id"]]
    assert first["next_at"] - clock() == store_mod.RETRY_AFTER_S[0]
    svc.start_retry_loop(every_s=0.05)
    clock.advance(61)
    assert wait_for(lambda: store.retries().get(note["id"], {}).get("attempts") == 2, timeout=20)
    second = store.retries()[note["id"]]
    assert second["next_at"] - clock() == store_mod.RETRY_AFTER_S[1], "longer each time"
    got = store.get_note(note["id"])
    assert got["error"] and got["summary"] == ""


def test_notes_that_failed_are_written_again_by_themselves(monkeypatch):
    isolate(monkeypatch)
    clock = FakeClock()
    writer = Writer(fail=1)
    svc = _start(Transcriber(times=0), writer, clock)
    note = svc.store.create_note(template_id="general")
    svc.ingest_audio(note["id"], speech(10))
    store = svc.store
    assert wait_for(lambda: store.get_note(note["id"])["error"] != "", timeout=20)
    assert store.get_note(note["id"])["summary"] == "" and note["id"] in store.retries()
    svc.start_retry_loop(every_s=0.05)
    clock.advance(61)
    assert wait_for(lambda: store.get_note(note["id"])["summary"], timeout=20)
    assert store.get_note(note["id"])["error"] == "" and note["id"] not in store.retries()


def test_what_failed_is_tried_again_at_the_next_start(monkeypatch):
    isolate(monkeypatch)
    clock = FakeClock()
    first = _start(Transcriber(times=10_000), Writer(), clock)
    note = first.store.create_note(template_id="general")
    first.ingest_audio(note["id"], _meeting_audio())
    assert wait_for(lambda: note["id"] in first.store.retries(), timeout=20)
    # Waffler starts again an hour later... no: a moment later, with the network fine.
    second = _start(Transcriber(times=0), Writer(), clock)
    second.start_retry_loop(every_s=0.05)
    assert wait_for(lambda: second.store.get_note(note["id"])["summary"], timeout=20), \
        "tried at start, not only when due"


def test_the_network_coming_back_tries_at_once(monkeypatch):
    isolate(monkeypatch)
    clock = FakeClock()
    transcriber = Transcriber(times=4)
    svc = _start(transcriber, Writer(), clock)
    online = {"up": False}
    svc.network_up = lambda: online["up"]
    note = svc.store.create_note(template_id="general")
    svc.ingest_audio(note["id"], _meeting_audio())
    assert wait_for(lambda: note["id"] in svc.store.retries(), timeout=20)
    svc.start_retry_loop(every_s=0.05)
    assert not wait_for(lambda: svc.store.get_note(note["id"])["summary"], timeout=0.5)
    online["up"] = True                   # not due for a minute, but the network is back
    assert wait_for(lambda: svc.store.get_note(note["id"])["summary"], timeout=20)


def test_a_server_fault_is_said_plainly_and_promised_a_retry(monkeypatch):
    def broken(audio, provider, model, language):
        e = Down("bad gateway")
        e.status_code = 502
        raise e
    try:
        mt.transcribe(speech(6), {"language": "en"}, backend=broken)
    except mt.TranscribeError as e:
        assert "retried" in str(e) and e.kind == "server"
    else:
        raise AssertionError("expected a TranscribeError")


def test_a_server_fault_writing_notes_is_tried_again_in_the_request(monkeypatch):
    calls = []

    class ServerError(Exception):
        status_code = 503

    def answer(system, messages, model, max_tokens):
        calls.append(1)
        if len(calls) < 3:
            raise ServerError("unavailable")
        return "ok"
    monkeypatch.setattr(llm, "resolve_provider", lambda settings: "anthropic")
    monkeypatch.setattr(llm, "resolve_model", lambda provider, settings: "m")
    monkeypatch.setattr(llm, "_anthropic_complete", answer)
    monkeypatch.setattr(llm.time, "sleep", lambda s: None)
    assert llm.complete("s", [{"role": "user", "content": "x"}], {}) == "ok" and len(calls) == 3
