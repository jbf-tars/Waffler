"""What a meeting says about itself is true at every moment.

Found by the trust audit (Dec 2026):
  * a chunk that failed during the meeting ("Couldn't reach the transcription
    service. This part will be retried.") was retried and written down when
    the meeting ended, but with notes switched off, or no key to write them,
    the meeting kept saying it had failed;
  * a recording in which nothing with a voice was ever heard (a muted
    microphone, the wrong one chosen) ended "ready" with nothing to say, and
    the page showed "Nothing recorded on this note yet";
  * a meeting resumed while Waffler was still finishing it (after a crash)
    was called "ready" in the middle of its new recording.
"""
import threading

from _meeting_fakes import FastSource, isolate, speech, wait_for
from meetings import audioproc
from meetings.paths import audio_dir
from meetings.recorder import chunk_name
from meetings.service import INTERRUPTED_START, NO_SPEECH, NO_WORDS, Service
from meetings.store import Store

import numpy as np

RATE = 16000


class Silent(FastSource):
    """A microphone that opens and sends only digital silence (muted)."""

    def pull(self):
        self.given += self.per_pull
        return np.zeros(int(self.per_pull * RATE), dtype=np.float32)


def _backend(fail_first=0):
    calls = {"n": 0}

    def backend(audio, provider, model, language):
        calls["n"] += 1
        if calls["n"] <= fail_first:
            e = RuntimeError("connection reset")
            e.status_code = 503
            raise e
        return [{"start": 0.2, "end": len(audio) / RATE - 0.2, "text": f"Line {calls['n']}."}]
    backend.calls = calls
    return backend


def test_a_chunk_retried_and_written_down_leaves_no_failure_behind(monkeypatch):
    isolate(monkeypatch)
    store = Store()
    store.set_settings({"auto_enhance": False})
    mic = FastSource("mic", per_pull=4.0)
    # Both providers fail for the first chunk, then everything works.
    svc = Service(store=store, source_factory=lambda s: [mic], transcribe_backend=_backend(fail_first=2))
    note = svc.start_recording()
    assert wait_for(lambda: store.get_note(note["id"])["error"] != "", timeout=20), "the failure is shown while it is true"
    assert wait_for(lambda: mic.given >= 80, timeout=20)
    svc.stop_recording()
    assert wait_for(lambda: store.get_note(note["id"])["status"] == "ready", timeout=30)
    got = store.get_note(note["id"])
    assert store.segments(note["id"]) and not list(audio_dir(note["id"]).glob("*.wait.flac")), "all written down"
    assert got["error"] == "", f"no failure is claimed once it is all written down: {got['error']!r}"


def test_with_no_key_for_notes_a_retried_chunk_leaves_only_the_notes_line(monkeypatch):
    isolate(monkeypatch)
    from meetings import llm
    store = Store()
    mic = FastSource("mic", per_pull=4.0)
    svc = Service(store=store, source_factory=lambda s: [mic], transcribe_backend=_backend(fail_first=2))
    monkeypatch.setattr(llm, "can_write", lambda settings=None: False)
    note = svc.start_recording()
    assert wait_for(lambda: mic.given >= 80, timeout=20)
    svc.stop_recording()
    assert wait_for(lambda: store.get_note(note["id"])["status"] == "ready", timeout=30)
    assert store.get_note(note["id"])["error"] == llm.NOTES_NEED_KEY


def test_a_crash_line_stays_after_the_rest_is_written_down(monkeypatch):
    """"Waffler closed while this was recording" is a fact about the meeting,
    not a failure that a retry puts right."""
    isolate(monkeypatch)
    store = Store()
    store.set_settings({"auto_enhance": False})
    note = store.create_note()
    store.start_session(note["id"])
    store.update_note(note["id"], status="recording")
    (audio_dir(note["id"]) / (chunk_name(1, 0.0, "mic") + ".wait.flac")).write_bytes(audioproc.to_flac(speech(20)))
    Service(store=store, transcribe_backend=_backend())
    assert wait_for(lambda: store.get_note(note["id"])["status"] == "ready", timeout=20)
    assert store.get_note(note["id"])["error"].startswith(INTERRUPTED_START)


def test_a_recording_with_no_voice_in_it_says_so(monkeypatch):
    isolate(monkeypatch)
    store = Store()
    store.set_settings({"auto_enhance": False})
    mic = Silent("mic", per_pull=4.0)
    svc = Service(store=store, source_factory=lambda s: [mic], transcribe_backend=_backend())
    note = svc.start_recording()
    assert wait_for(lambda: mic.given >= 40, timeout=20)
    svc.stop_recording()
    assert wait_for(lambda: store.get_note(note["id"])["status"] == "ready", timeout=20)
    got = store.get_note(note["id"])
    assert got["error"] == NO_SPEECH, f"the page would say 'Nothing recorded on this note yet': {got['error']!r}"


def test_a_recording_with_audio_but_no_words_says_so_and_keeps_its_audio(monkeypatch):
    """17 Dec 2026: a dead microphone, a little computer sound: "Untitled", empty, and nothing said."""
    isolate(monkeypatch)
    store = Store()
    store.set_settings({"auto_enhance": False})
    # Sound worth keeping, but nothing in it that is clearly someone speaking.
    import meetings.recorder as recorder
    monkeypatch.setattr(recorder, "transcribe", lambda *a, **k: [])
    mic = FastSource("mic", per_pull=4.0)
    svc = Service(store=store, source_factory=lambda s: [mic], transcribe_backend=_backend())
    note = svc.start_recording()
    assert wait_for(lambda: mic.given >= 40, timeout=20)
    svc.stop_recording()
    assert wait_for(lambda: store.get_note(note["id"])["status"] == "ready", timeout=20)
    got = store.get_note(note["id"])
    assert not store.segments(note["id"])
    assert list(audio_dir(note["id"]).glob("*.flac")), "the audio is kept"
    assert got["error"] == NO_WORDS, "an empty meeting is never silent about it"


def test_a_meeting_that_ends_with_no_words_is_said_at_once():
    import meetings_ctl
    ctl = meetings_ctl.MeetingsController()
    said = []
    ctl.on_no_words = said.append
    for error in (NO_SPEECH, NO_WORDS, "", "Waffler closed while this was recording."):
        ctl._say_no_words({"id": "a" * 32, "error": error})
    ctl._say_no_words(None)
    assert [n["error"] for n in said] == [NO_SPEECH, NO_WORDS]


def test_a_meeting_with_only_the_others_in_it_says_so():
    import types
    import meetings_ctl
    store = Store()
    ctl = meetings_ctl.MeetingsController()
    ctl._service = types.SimpleNamespace(store=store)
    said = []
    ctl.on_no_voice = lambda note: said.append(note["id"])

    def meeting(*lines):
        note = store.create_note()
        sessions = max(n for n, *_ in lines)
        for n in range(1, sessions + 1):
            store.start_session(note["id"])
            store.add_segments(note["id"], [{"source": s, "start_s": a, "end_s": b, "text": "Words.", "session_n": n}
                                            for k, s, a, b in lines if k == n])
        ctl._say_no_words(store.get_note(note["id"]))
        return note["id"]
    theirs = meeting((1, "system", 0, 50), (1, "system", 50, 100))
    assert said == [theirs]
    meeting((1, "system", 0, 100), (1, "mic", 100, 101))
    meeting((1, "system", 0, 20))
    meeting((1, "mic", 0, 100))
    assert said == [theirs], "you were heard, or the others hardly spoke"
    added = meeting((1, "mic", 0, 100), (2, "system", 100, 200))
    assert said == [theirs, added], "the part just recorded is what counts"


def test_a_dead_microphone_is_said_out_loud_once_a_recording(monkeypatch):
    """17 Dec 2026: nothing from the microphone for a whole meeting, shown only as a colour on the bar."""
    import meetings.hearing as hearing
    import meetings_ctl
    now = [100.0]
    monkeypatch.setattr(hearing, "_shared", hearing.Hearing(clock=lambda: now[0]))
    monkeypatch.setattr(meetings_ctl, "_engine", lambda name: {"hearing": hearing}[name])

    class Svc:
        level, n, sources = 0.0, 1, ["mic", "system"]

        class store:
            settings = staticmethod(dict)

        def state(self):
            return {"recording": True, "note_id": "n", "session_n": self.n, "sources": self.sources,
                    "levels": {"mic": self.level, "system": 0.5}}
    logged, said = [], []
    ctl = meetings_ctl.MeetingsController(log=logged.append)
    ctl._service = svc = Svc()
    ctl.on_deaf_mic = lambda: said.append(now[0])

    def run(seconds):
        for _ in range(seconds):
            now[0] += 1
            ctl._say_deaf_mic(ctl.hearing())
    run(10)
    assert not said
    run(10)
    assert len(said) == 1 and said[0] <= 117 and any("microphone" in line for line in logged)
    run(120)
    assert len(said) == 1, "once a recording"
    svc.n, svc.level = 2, 0.5
    run(30)
    svc.level = 0.0
    run(120)
    assert len(said) == 1, "one that worked and went quiet is someone muted"
    svc.n, svc.sources = 3, ["system"]
    run(1)
    assert len(said) == 2, "one that never opened is said at once"


def test_the_microphone_is_watched_without_the_meeting_bar(monkeypatch):
    """The bar is on the Mac only: on Windows starting the recording is enough."""
    import meetings.hearing as hearing
    import meetings.recorder as recorder
    import meetings_ctl
    isolate(monkeypatch)
    monkeypatch.setattr(hearing, "DEAD_MIC_S", 1.0)
    monkeypatch.setattr(hearing, "_shared", hearing.Hearing())
    monkeypatch.setattr(meetings_ctl, "MIC_LOOK_S", 0.1)
    monkeypatch.setattr(meetings_ctl, "_engine", lambda name: {"hearing": hearing, "recorder": recorder}[name])
    svc = Service(store=Store(), source_factory=lambda s: [Silent("mic", per_pull=0.2)], transcribe_backend=_backend())
    ctl = meetings_ctl.MeetingsController()
    said = []
    ctl._service, ctl.on_deaf_mic = svc, lambda: said.append(1)
    svc.start_recording()
    try:
        ctl.after_recording_start()
        assert wait_for(lambda: said, timeout=10)
        assert said == [1]
    finally:
        svc.stop_recording()
    assert wait_for(lambda: not ctl._mic_watch.is_alive(), timeout=10), "the watch ends with the recording"


def test_a_microphone_dead_from_the_start_is_shown_within_seconds():
    from meetings.hearing import Hearing
    now = [100.0]
    hearing = Hearing(clock=lambda: now[0])

    def after(seconds, level):
        for _ in range(int(seconds)):
            now[0] += 1
            out = hearing.read({"recording": True, "note_id": "n", "session_n": 1, "sources": ["mic"],
                                "levels": {"mic": level}})
        return out["mic"]["state"]
    assert after(10, 0.0) == "ok"
    assert after(8, 0.0) == "quiet"
    assert after(1, 0.4) == "ok"
    assert after(30, 0.0) == "ok", "once it has given sound, a pause is only a pause"
    assert after(40, 0.0) == "quiet"


def test_a_moment_of_silence_is_not_called_a_problem(monkeypatch):
    """Record pressed and stopped at once: nothing to report."""
    isolate(monkeypatch)
    store = Store()
    store.set_settings({"auto_enhance": False})
    mic = Silent("mic", per_pull=0.2)
    svc = Service(store=store, source_factory=lambda s: [mic], transcribe_backend=_backend())
    note = svc.start_recording()
    svc.stop_recording()
    assert wait_for(lambda: store.get_note(note["id"])["status"] == "ready", timeout=20)
    assert store.get_note(note["id"])["error"] == ""


def test_a_meeting_resumed_while_it_is_still_being_finished_is_not_called_ready(monkeypatch):
    isolate(monkeypatch)
    store = Store()
    store.set_settings({"auto_enhance": False})
    note = store.create_note()
    store.start_session(note["id"])
    store.update_note(note["id"], status="recording")
    (audio_dir(note["id"]) / (chunk_name(1, 0.0, "mic") + ".wait.flac")).write_bytes(audioproc.to_flac(speech(20)))
    hold = threading.Event()

    def slow(audio, provider, model, language):
        hold.wait(20)
        return [{"start": 0.2, "end": 2.0, "text": "From before."}]
    mic = FastSource("mic", per_pull=1.0)
    svc = Service(store=store, source_factory=lambda s: [mic], transcribe_backend=slow)
    try:
        svc.start_recording(note["id"])             # resumed while the crash recovery writes it down
        hold.set()
        assert wait_for(lambda: store.segments(note["id"]), timeout=20)
        threading.Event().wait(1.0)
        assert store.get_note(note["id"])["status"] == "recording", "still recording, not 'ready'"
    finally:
        hold.set()
        svc.stop_recording()
    assert wait_for(lambda: store.get_note(note["id"])["status"] == "ready", timeout=20)


def test_a_recording_loop_that_keeps_failing_says_so(monkeypatch):
    """The loop that cuts the audio carries on through a bad moment, but one
    that fails every time (here: choosing where to cut) is said, not hidden."""
    isolate(monkeypatch)
    from meetings import recorder as rec
    store = Store()
    store.set_settings({"auto_enhance": False})
    mic = FastSource("mic", per_pull=4.0)
    svc = Service(store=store, source_factory=lambda s: [mic], transcribe_backend=_backend())

    real, bad = rec.audioproc.quiet_cut, {"on": True}

    def broken(*a, **k):
        if bad["on"]:
            raise ValueError("bad moment")
        return real(*a, **k)
    monkeypatch.setattr(rec.audioproc, "quiet_cut", broken)
    svc.start_recording()
    try:
        assert wait_for(lambda: rec.RECORDING_TROUBLE in svc.state()["warnings"], timeout=15), \
            svc.state()["warnings"]
    finally:
        bad["on"] = False
        svc.stop_recording()
