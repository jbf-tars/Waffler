"""The transcription service failing in the ways services fail: down, slow,
rate-limiting, refusing one piece of audio, answering nonsense.

Found by the trust audit (Dec 2026):
  * while the service was down, every chunk of the meeting still went
    through the full round of tries (two providers, a retry each; with the
    real client up to sixteen minutes a chunk when it hangs), so the chunks
    queued behind each other and the meeting was finished hours after it
    ended. Now one failure rests live transcription for a while: the chunks
    wait on disk and are written down together when the meeting ends;
  * one chunk the service refused every time (an answer it could not use)
    held up every chunk after it for ever: finish_waiting stopped at the
    first failure. Now the rest of the meeting is written down past it, and
    after a few tries it is set aside with a line saying which stretch is
    missing, its audio kept for "Transcribe again".
"""
import threading
import time

from _meeting_fakes import FastSource, isolate, speech, wait_for
from meetings import audioproc
from meetings import recorder as rec
from meetings.paths import audio_dir
from meetings.recorder import chunk_name
from meetings.service import Service
from meetings.store import Store

RATE = 16000


class Service_:
    """A stand-in transcription service."""

    def __init__(self):
        self.down = False
        self.calls = 0
        self.refuse = set()          # chunk lengths (rounded seconds) it refuses every time
        self.lock = threading.Lock()

    def __call__(self, audio, provider, model, language):
        with self.lock:
            self.calls += 1
        if self.down:
            time.sleep(0.05)
            e = TimeoutError("Request timed out.")
            raise e
        if round(len(audio) / RATE) in self.refuse:
            e = RuntimeError("400 could not process the audio")
            e.status_code = 400
            raise e
        return [{"start": 0.2, "end": len(audio) / RATE - 0.2, "text": f"Chunk of {len(audio) / RATE:.1f} s."}]


def test_a_service_that_is_down_is_not_asked_for_every_chunk(monkeypatch):
    isolate(monkeypatch)
    store = Store()
    store.set_settings({"auto_enhance": False})
    svc_ = Service_()
    svc_.down = True
    mic = FastSource("mic", per_pull=4.0)
    svc = Service(store=store, source_factory=lambda s: [mic], transcribe_backend=svc_)
    note = svc.start_recording()
    assert wait_for(lambda: mic.given >= 300, timeout=40)       # ten or so chunks
    asked = svc_.calls
    chunks = len(list(audio_dir(note["id"]).glob("*.wait.flac")))
    assert chunks >= 8
    assert asked <= 8, f"the service was asked {asked} times for {chunks} chunks while it was down"
    assert "transcription service" in store.get_note(note["id"])["error"].lower() \
        or "reach" in store.get_note(note["id"])["error"].lower(), store.get_note(note["id"])["error"]
    svc_.down = False
    svc.stop_recording()
    total = mic.given
    assert wait_for(lambda: store.get_note(note["id"])["status"] == "ready"
                    and not list(audio_dir(note["id"]).glob("*.wait.flac")), timeout=40)
    seconds = sum(s["end_s"] - s["start_s"] + 0.4 for s in store.segments(note["id"]))
    assert seconds >= total - 10, f"{seconds:.0f} s written down of {total:.0f} s"
    texts = [(s["start_s"], s["text"]) for s in store.segments(note["id"])]
    assert len(texts) == len(set(texts)), "no line twice"
    assert store.get_note(note["id"])["error"] == ""


def _waiting_meeting(store, lengths):
    """A meeting that ended with these chunks still waiting to be written
    down (a long outage, or Waffler Plus)."""
    note = store.create_note()
    s = store.start_session(note["id"])
    t = 0.0
    for n in lengths:
        (audio_dir(note["id"]) / (chunk_name(1, t, "mic") + ".wait.flac")).write_bytes(audioproc.to_flac(speech(n)))
        t += n
    store.end_session(s["id"], note["id"], t)
    store.update_note(note["id"], status="processing")
    return note


def test_one_chunk_refused_every_time_does_not_hold_up_the_rest(monkeypatch):
    isolate(monkeypatch)
    monkeypatch.setattr(rec, "_unreadable_tries", {})
    store = Store()
    store.set_settings({"auto_enhance": False})
    svc_ = Service_()
    svc_.refuse = {21}                                  # the first chunk (21 s) is refused, always
    note = _waiting_meeting(store, [21, 20, 22, 23])
    svc = Service(store=store, transcribe_backend=svc_)
    assert wait_for(lambda: len(store.segments(note["id"])) >= 3, timeout=20), \
        "the chunks after the refused one are written down"
    # Tried again later (the retry loop), it is set aside after a few tries.
    for _ in range(rec.UNREADABLE_TRIES + 1):
        svc.retry_due(everything=True)
    assert wait_for(lambda: store.get_note(note["id"])["status"] == "ready"
                    and not list(audio_dir(note["id"]).glob("*.wait.flac")), timeout=20)
    texts = [s["text"] for s in store.segments(note["id"])]
    assert any("couldn't be transcribed" in t for t in texts), texts
    assert len(texts) == 4
    names = [f.name for f in audio_dir(note["id"]).iterdir()]
    assert chunk_name(1, 0.0, "mic") + ".flac" in names, f"its audio is kept for Transcribe again: {names}"


def test_a_service_refusing_everything_sets_nothing_aside(monkeypatch):
    """Every chunk refused (a wrong model in Settings, say) is the service,
    not the audio: nothing is set aside, the meeting waits and says why."""
    isolate(monkeypatch)
    monkeypatch.setattr(rec, "_unreadable_tries", {})
    store = Store()
    store.set_settings({"auto_enhance": False})
    svc_ = Service_()
    svc_.refuse = {20, 21, 22}
    note = _waiting_meeting(store, [21, 20, 22])
    svc = Service(store=store, transcribe_backend=svc_)
    for _ in range(rec.UNREADABLE_TRIES + 2):
        svc.retry_due(everything=True)
    assert wait_for(lambda: store.get_note(note["id"])["status"] == "ready", timeout=20)
    assert len(list(audio_dir(note["id"]).glob("*.wait.flac"))) == 3, "all of it still waits"
    assert store.segments(note["id"]) == []
    assert store.get_note(note["id"])["error"].startswith("Transcription failed")
