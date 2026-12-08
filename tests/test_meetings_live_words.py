"""Live words (src/meetings/live.py): what is said, on the Meetings page
within a couple of seconds, as a draft beside the transcript.

What these hold to: words appear soon after speech and are finished at the
pause; nothing is written for silence, typing or a knock; a loop or a line
made up over little voice is never shown; a draft gives way when its stretch
of the transcript is written down, and is split where the recorder cut; the
meeting goes first (never while a piece of it waits for the same model or is
about to be cut, within a share of the time, catching up said plainly); it
rests on battery saver, under load and when the recording runs late; it
stops at once; the microphone hearing the other side is not shown twice;
live words with a key send little and rest when told to slow down; they are
never stored, and the recording and its transcript are the same with them
as without them.
"""
import sys
import threading
import time
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from _meeting_fakes import (FakeClock, FastSource, StepClock, ToneSide, isolate, run_stepped,  # noqa: E402
                            speech, tone_backend, wait_for, ME_HZ, THEM_HZ)
from meetings import live as lw  # noqa: E402
from meetings import recorder as rec  # noqa: E402
from meetings import transcribe as mt  # noqa: E402
from meetings.recorder import Recorder, Source  # noqa: E402
from meetings.service import Service  # noqa: E402

R = 16000


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    isolate(monkeypatch)
    monkeypatch.setattr(lw, "battery_saver", lambda: False)
    monkeypatch.setattr(lw._Load, "read", lambda self: 0.1)


class _Store:
    def __init__(self, **settings):
        self.s = {"live_words": True, **settings}

    def settings(self):
        return dict(self.s)


def _say(text="We move the launch to the twenty eighth."):
    calls = []

    def backend(audio, language):
        calls.append(len(audio) / R)
        return [{"start": 0.0, "end": len(audio) / R, "text": text if isinstance(text, str) else text(len(calls)),
                 "avg_logprob": -0.2, "no_speech_prob": 0.02}]
    backend.calls = calls
    return backend


SENTENCES = ("Morning everyone, shall we start with the launch?", "The review took nine days last time.",
             "Then we move it to the twenty eighth.", "I can have the draft ready by Friday.",
             "Both prices, pounds and dollars, please.", "Legal will look at the yearly plan.")


def _varied(n):
    return SENTENCES[(n - 1) % len(SENTENCES)]


def _silence(seconds):
    return np.zeros(int(seconds * R), dtype=np.float32)


def _play(live, clock, tracks: dict, block=0.2, on_block=None):
    """Feed every side `block` seconds at a time on the meeting's clock, the
    clock moving as it goes, and turn the worker after each block."""
    n = max(len(a) for a in tracks.values())
    step = int(block * R)
    t = 0.0
    for i in range(0, n, step):
        t = (i + step) / R
        clock.advance(block)
        for name, a in tracks.items():
            part = a[i:i + step]
            if len(part):
                live.feed(name, part, min(t, len(a) / R))
        live.step()
        st = live.state()                                    # the page asks, as it does 4 times a second
        if on_block is not None:
            on_block(t, st)
    return t


def _lines(live):
    return (live.state() or {}).get("lines", [])


def _live(store=None, backend=None, **kw):
    clock = FakeClock(1000.0)
    live = lw.LiveWords(store or _Store(), backend=backend or _say(), clock=clock, run=False, **kw)
    live.begin("n1", 1, 0.0, ["mic", "system"])
    return live, clock


# ── words, soon ─────────────────────────────────────────────────────────────

def test_words_show_about_a_second_after_speech_and_are_finished_at_the_pause():
    live, clock = _live()
    seen = {}

    def watch(t, st):
        if st["lines"] and "first" not in seen:
            seen["first"] = t
    _play(live, clock, {"mic": np.concatenate([speech(3.0), _silence(1.4)]), "system": _silence(4.4)},
          on_block=watch)
    assert seen["first"] <= 1.4, "the first words within about a second of speech"
    (line,) = _lines(live)
    assert line["source"] == "mic" and line["text"].startswith("We move") and line["open"] is False
    assert 2.6 <= line["end_s"] <= 3.4, "it ends where the voice did"


def test_nothing_is_written_for_silence_typing_or_a_knock():
    backend = _say()
    live, clock = _live(backend=backend)
    rng = np.random.default_rng(3)
    room = (rng.standard_normal(R * 12) * 1e-4).astype(np.float32)
    for at in (1.0, 3.5, 6.0, 8.5):                         # typing: loud, not pitched
        n = int(0.3 * R)
        room[int(at * R):int(at * R) + n] += (0.2 * rng.standard_normal(n) * np.exp(-np.arange(n) / 800)).astype(np.float32)
    knock = 0.3 * np.sin(2 * np.pi * 180 * np.arange(int(0.25 * R)) / R) * np.exp(-np.arange(int(0.25 * R)) / 400)
    room[int(10 * R):int(10 * R) + len(knock)] += knock.astype(np.float32)
    _play(live, clock, {"mic": room, "system": _silence(12)})
    assert backend.calls == [] and _lines(live) == []


def test_a_loop_or_words_made_up_over_little_voice_are_never_shown():
    live, clock = _live(backend=_say("I'm sorry. " * 12))
    _play(live, clock, {"mic": np.concatenate([speech(3.0), _silence(1.5)]), "system": _silence(4.5)})
    assert _lines(live) == [], "a decode that loops is never shown"

    long = "Nothing leaves your computer unless you choose a cloud service, and we say so plainly on the page."
    live, clock = _live(backend=_say(long))
    burst = np.concatenate([_silence(1.0), speech(0.7)[:int(0.45 * R)], _silence(2.0)])
    _play(live, clock, {"mic": burst, "system": _silence(len(burst) / R)})
    assert _lines(live) == [], "far more letters than the voice under them could carry"


# ── the transcript takes over ───────────────────────────────────────────────

def test_a_draft_gives_way_when_its_stretch_of_the_transcript_is_written_down():
    live, clock = _live(backend=_say(_varied))
    _play(live, clock, {"mic": np.concatenate([speech(2.5), _silence(1.0)]),
                        "system": np.concatenate([_silence(1.0), speech(2.0), _silence(0.5)])})
    assert {ln["source"] for ln in _lines(live)} == {"mic", "system"}
    live.written({"mic": 3.0})
    assert live.state()["written"]["mic"] == 3.0
    assert {ln["source"] for ln in _lines(live)} == {"mic", "system"}, "kept a moment, for the page to swap"
    clock.advance(lw.GRACE_S + 0.5)
    live.step()
    assert [ln["source"] for ln in _lines(live)] == ["system"], "the transcript has the microphone's stretch now"


def test_an_utterance_is_split_where_the_recorder_cut():
    live, clock = _live(backend=_say(lambda n: f"Part number {n} of what was said."))
    talk = speech(7.0)
    t = 0.0
    for i in range(0, len(talk), int(0.2 * R)):
        t = (i + int(0.2 * R)) / R
        clock.advance(0.2)
        live.feed("mic", talk[i:i + int(0.2 * R)], t)
        live.feed("system", _silence(0.2), t)
        if abs(t - 3.0) < 1e-6:
            live.cut({"mic": 3.0, "system": 3.0}, 3.0)
        live.step()
        live.state()                                         # the page asks
    first, *rest = _lines(live)
    assert first["end_s"] <= 3.05 and not first["open"], "the part before the cut is a line of its own"
    assert rest and all(ln["start_s"] >= 2.95 for ln in rest), "what follows begins at the cut"
    live.written({"mic": 3.0})
    clock.advance(lw.GRACE_S + 0.5)
    live.step()
    assert [ln["id"] for ln in _lines(live)] == [ln["id"] for ln in rest]


# ── the meeting first ───────────────────────────────────────────────────────

def test_the_meeting_goes_first_on_the_same_model():
    busy = {"on": True}
    backend = _say()
    live, clock = _live(_Store(transcribe_provider="local"), backend=backend, pending=lambda: busy["on"])
    _play(live, clock, {"mic": speech(3.0), "system": _silence(3.0)})
    assert backend.calls == [] and live.stats["skipped"] > 0, "a piece of the meeting waits: live words do not"
    busy["on"] = False
    live.cut({}, 3.0 - lw.CHUNK_EVERY_S + 0.5)               # the next cut is half a second away
    _play(live, clock, {"mic": speech(0.4), "system": _silence(0.4)})
    assert backend.calls == [], "a chunk is about to be cut: the model is left for it"
    live.cut({}, 3.0)
    _play(live, clock, {"mic": speech(2.0), "system": _silence(2.0)})
    assert backend.calls, "free again: written down"


def test_the_meeting_does_not_wait_when_its_transcript_goes_elsewhere():
    backend = _say()
    live, clock = _live(_Store(transcribe_provider="groq"), backend=backend, pending=lambda: True)
    _play(live, clock, {"mic": speech(3.0), "system": _silence(3.0)})
    assert backend.calls, "the transcript uses a provider: the model here is free for live words"


def test_live_words_keep_to_their_share_of_the_time():
    clock = FakeClock(1000.0)

    def slow(audio, language):
        clock.advance(1.0)                                   # a decode of a second
        return [{"start": 0.0, "end": len(audio) / R, "text": "Words said just now in the meeting.",
                 "avg_logprob": -0.2, "no_speech_prob": 0.02}]
    live = lw.LiveWords(_Store(), backend=slow, clock=clock, run=False)
    live.begin("n1", 1, 0.0, ["mic"])
    began = clock()
    _play(live, clock, {"mic": np.concatenate([speech(8.0), _silence(0.8)] * 4)})
    share = live.stats["decode_s"] / (clock() - began)
    assert live.stats["decodes"] >= 3 and share <= lw.DUTY["cpu"] + 0.05, share


def test_catching_up_is_said_while_speech_waits_and_goes_when_it_is_written():
    busy = {"on": True}
    live, clock = _live(_Store(transcribe_provider="local"), pending=lambda: busy["on"])
    _play(live, clock, {"mic": speech(7.0), "system": _silence(7.0)})
    assert live.state()["behind"] is True
    busy["on"] = False
    _play(live, clock, {"mic": speech(1.0), "system": _silence(1.0)})
    assert live.state()["behind"] is False and _lines(live)


def test_live_words_rest_on_battery_saver_under_load_and_when_the_recording_runs_late(monkeypatch):
    backend = _say()
    live, clock = _live(backend=backend)
    monkeypatch.setattr(lw, "battery_saver", lambda: True)
    _play(live, clock, {"mic": speech(4.0), "system": _silence(4.0)})
    st = live.state()
    assert st["state"] == "paused" and st["reason"] == "battery" and backend.calls == []
    monkeypatch.setattr(lw, "battery_saver", lambda: False)
    monkeypatch.setattr(lw._Load, "read", lambda self: 2.0)
    _play(live, clock, {"mic": speech(lw.CHECK_EVERY_S + 0.4), "system": _silence(lw.CHECK_EVERY_S + 0.4)})
    assert live.state()["reason"] == "load" and backend.calls == []
    monkeypatch.setattr(lw._Load, "read", lambda self: 0.1)
    _play(live, clock, {"mic": speech(lw.CHECK_EVERY_S + 2.0), "system": _silence(lw.CHECK_EVERY_S + 2.0)})
    assert live.state()["state"] == "on" and backend.calls
    calls = len(backend.calls)
    clock.advance(lw.LATE_FEED_S + 0.5)                      # the recording's own loop ran late
    _play(live, clock, {"mic": speech(3.0), "system": _silence(3.0)})
    assert live.state()["reason"] == "late" and len(backend.calls) == calls


def test_stopping_drops_every_live_word_at_once():
    held, called = threading.Event(), threading.Event()

    def blocked(audio, language):
        called.set()
        held.wait(10)
        return [{"start": 0.0, "end": 1.0, "text": "Words that come too late.", "avg_logprob": -0.1,
                 "no_speech_prob": 0.01}]
    live = lw.LiveWords(_Store(), backend=blocked)
    live.begin("n1", 1, 0.0, ["mic"])
    talk = speech(3.0)
    for i in range(0, len(talk), 3200):
        live.feed("mic", talk[i:i + 3200], (i + 3200) / R)
    assert called.wait(5), "a window is being written down"
    t0 = time.monotonic()
    live.feed("mic", speech(0.2), 3.2)                       # the recorder's thread never waits on it
    live.end()
    assert time.monotonic() - t0 < 0.1 and live.state() == {}
    held.set()
    time.sleep(0.4)
    assert live.state() == {}, "what it was writing is never kept"
    live.close()


# ── which way, and when there is none ───────────────────────────────────────

def test_off_or_nothing_to_write_with_says_so_and_runs_nothing(monkeypatch):
    live = lw.LiveWords(_Store(live_words=False), backend=_say())
    live.begin("n1", 1, 0.0, ["mic", "system"])
    assert live.state()["state"] == "off" and live.state()["lines"] == [] and live._thread is None
    live = lw.LiveWords(_Store())
    live.begin("n1", 1, 0.0, ["mic", "system"])
    assert live.state()["state"] == "setup" and live._thread is None


def test_the_model_here_first_then_a_key_only_when_asked_and_plus_only_when_it_says(monkeypatch):
    keys = {}
    monkeypatch.setattr(mt.keys, "get_key", lambda p: keys.get(p, ""))
    monkeypatch.setattr(mt, "_local_model_ready", lambda: False)
    assert lw.choose({"live_words": True}) == ("", "setup")
    assert lw.choose({"live_words": True, "live_words_cloud": True}) == ("", "setup"), "no key"
    keys["groq"] = "made-up"
    assert lw.choose({"live_words": True}) == ("", "setup"), "a key is used only when asked"
    assert lw.choose({"live_words": True, "live_words_cloud": True}) == ("cloud", "")
    monkeypatch.setattr(mt, "_local_model_ready", lambda: True)
    assert lw.choose({"live_words": True, "live_words_cloud": True}) == ("local", ""), "free and private first"
    assert lw.choose({"live_words": False}) == ("", "off")
    monkeypatch.setattr(mt, "_local_model_ready", lambda: False)
    monkeypatch.setattr(mt, "uses_plus", lambda: True)
    keys.clear()
    assert lw.plus_covers_live() is False
    assert lw.choose({"live_words": True}) == ("", "setup"), "Waffler Plus writes none until it says it covers them"


def test_live_words_with_a_key_send_little_note_where_it_went_and_rest_when_told_to_slow_down(monkeypatch):
    from meetings import route
    monkeypatch.setattr(mt.keys, "get_key", lambda p: "made-up" if p == "groq" else "")
    monkeypatch.setattr(mt, "_local_model_ready", lambda: False)
    sent = []

    def provider(audio, key, base_url, model, language, prompt=""):
        sent.append(len(audio) / R)
        return [{"start": 0.0, "end": len(audio) / R, "text": "Words from the provider.", "avg_logprob": -0.2,
                 "no_speech_prob": 0.02}]
    monkeypatch.setattr(mt, "_call_openai_compatible", provider)
    noted = []
    monkeypatch.setattr(route, "note", lambda store, note_id, step, *ways, **k: noted.append((note_id, step, ways)))
    clock = FakeClock(1000.0)
    live = lw.LiveWords(_Store(live_words_cloud=True, transcribe_provider="groq"), clock=clock, run=False)
    live.begin("n1", 1, 0.0, ["mic"])
    assert live.state()["engine"] == "cloud"
    talk = np.concatenate([np.concatenate([speech(4.0), _silence(1.0)])] * 12)       # a minute of talking
    _play(live, clock, {"mic": talk})
    assert 0 < len(sent) <= lw.CLOUD_PER_MIN, len(sent)
    # Where it went: the provider heard some of it, said once (its own step,
    # so "Transcribe again" never forgets it: tests/test_integration_live_words_privacy.py).
    assert noted == [("n1", route.LIVE, ("groq",))], "where it went: the provider heard some of it, said once"

    class TooMany(Exception):
        status_code = 429
    monkeypatch.setattr(mt, "_call_openai_compatible", lambda *a, **k: (_ for _ in ()).throw(TooMany()))
    _play(live, clock, {"mic": np.concatenate([_silence(61.0), speech(4.0), _silence(1.0)])})
    assert live.state()["state"] == "paused" and live.state()["reason"] == "limit"


# ── echo ────────────────────────────────────────────────────────────────────

def test_the_microphone_hearing_the_other_side_is_not_shown_twice():
    live, clock = _live(backend=_say("We move the launch to the twenty eighth."))
    them = np.concatenate([speech(3.0), _silence(4.0)])
    me = 0.3 * them                                          # the speakers, heard by the microphone
    _play(live, clock, {"mic": me, "system": them})
    assert [ln["source"] for ln in _lines(live)] == ["system"]

    def words(n):
        return "Sorry, which launch?" if n % 2 else "We move the launch to the twenty eighth."
    live, clock = _live(backend=_say(lambda n: "We move the launch to the twenty eighth."))
    reply = np.concatenate([_silence(4.0), speech(1.5), _silence(1.5)])
    live.backend = lambda audio, language: [{"start": 0.0, "end": len(audio) / R, "avg_logprob": -0.2,
                                             "no_speech_prob": 0.02,
                                             "text": "Sorry, the twenty eighth of which month?"}]
    _play(live, clock, {"mic": reply, "system": np.concatenate([speech(3.0), _silence(4.0)])})
    assert "mic" in [ln["source"] for ln in _lines(live)], "a reply said after them is shown"


# ── through the engine: never stored, never in the way ──────────────────────

class Paced(Source):
    """A side played in real time."""

    def __init__(self, name, audio):
        self.name, self.audio, self.pos, self.t0, self.problem = name, audio, 0, None, ""

    def start(self):
        self.t0 = time.monotonic()

    def stop(self):
        pass

    def pull(self):
        due = min(len(self.audio), int((time.monotonic() - self.t0) * R))
        out, self.pos = self.audio[self.pos:due], max(self.pos, due)
        return out


def test_live_words_are_shown_while_recording_and_never_stored_or_kept(monkeypatch):
    monkeypatch.setattr(rec, "STALL_S", 60.0)
    live_backend = _say("These words are only a draft.")
    sources = [Paced("mic", np.concatenate([speech(3.0), _silence(2.0)])), Paced("system", _silence(5.0))]
    svc = Service(source_factory=lambda s: sources, transcribe_backend=lambda *a: [
        {"start": 0.5, "end": 2.5, "text": "The transcript's own words.", "avg_logprob": -0.1, "no_speech_prob": 0.01}],
        live_backend=live_backend)
    try:
        note = svc.start_recording()
        assert wait_for(lambda: svc.live.state().get("lines"), timeout=6), svc.live.state()
        assert svc.store.segments(note["id"]) == [], "a draft is never stored"
        svc.stop_recording()
        assert svc.live.state() == {}, "nothing of it is kept after the meeting"
        assert wait_for(lambda: svc.store.get_note(note["id"])["status"] != "processing", timeout=10)
        texts = [s["text"] for s in svc.store.segments(note["id"])]
        assert texts and all("draft" not in t for t in texts)
    finally:
        svc.close()


def test_a_broken_live_words_never_stops_the_recording(monkeypatch):
    class Broken:
        def __getattr__(self, name):
            def boom(*a, **k):
                raise RuntimeError("live words broke")
            return boom
    from meetings.store import Store
    store = Store()
    r = Recorder(store, source_factory=lambda s: [FastSource("mic"), FastSource("system")],
                 transcribe_backend=lambda *a: [{"start": 0.2, "end": 1.0, "text": "Still written down."}])
    r.live = Broken()
    try:
        note = store.create_note()
        r.start(note["id"])
        assert wait_for(lambda: store.segments(note["id"]), timeout=15)
        r.stop()
        assert any(s["text"] == "Still written down." for s in store.segments(note["id"]))
    finally:
        r.close()


def _stepped_meeting(monkeypatch, with_live: bool) -> list:
    clock = StepClock()
    monkeypatch.setattr(rec, "time", clock)
    monkeypatch.setattr(rec, "_TICK_S", 3600.0)
    sides = [ToneSide("mic", clock, ME_HZ), ToneSide("system", clock, THEM_HZ, phase_s=0.4)]
    svc = Service(source_factory=lambda s: sides, transcribe_backend=tone_backend,
                  live_backend=_say(lambda n: f"Draft number {n} of the meeting.") if with_live else None)
    svc.store.set_settings({"live_words": with_live})        # one database for both runs
    svc.live._run_thread = False                             # turned here, between the recorder's ticks
    try:
        note = svc.start_recording()
        run_stepped(svc.recorder, clock, 95.0, at=[(k * 0.4, lambda: (svc.live.state(), svc.live.step()))
                                                   for k in range(1, 238)])
        svc.stop_recording()
        assert wait_for(lambda: svc.store.get_note(note["id"])["status"] != "processing", timeout=20)
        if with_live:
            assert svc.live.stats["decodes"] > 0, "live words ran alongside"
        return [(s["source"], round(s["start_s"], 3), round(s["end_s"], 3), s["text"])
                for s in svc.store.segments(note["id"])]
    finally:
        svc.close()


def test_the_transcript_is_the_same_with_live_words_as_without(monkeypatch):
    without = _stepped_meeting(monkeypatch, with_live=False)
    with_live = _stepped_meeting(monkeypatch, with_live=True)
    assert without and with_live == without


# ── the model here: live windows never wait for it, never load it ───────────

def test_live_windows_never_wait_for_the_model_nor_load_it(monkeypatch):
    from src import local_stt as L
    monkeypatch.setattr(L, "is_available", lambda: True)
    monkeypatch.setattr(L, "_is_ready", lambda name: True)
    monkeypatch.setattr(L, "selected_model", lambda stored=None: "small")
    monkeypatch.setattr(L, "_load_engine", lambda name: (_ for _ in ()).throw(AssertionError("loaded")))
    monkeypatch.setattr(L, "_engine", None)
    monkeypatch.setattr(L, "_engine_key", None)
    with pytest.raises(L.LocalSTTError) as e:
        L.transcribe_live(speech(1.0))
    assert e.value.kind == "cold", "never loaded for a live window"

    class Engine:
        device = "cpu"

        def __init__(self):
            self.quick, self.usual = 0, 0

        def transcribe_quick(self, audio, language):
            self.quick += 1
            return [{"start": 0.0, "end": 1.0, "text": "quick"}]

        def transcribe(self, audio, language, prompt):
            self.usual += 1
            return [{"start": 0.0, "end": 1.0, "text": "usual"}]
    eng = Engine()
    monkeypatch.setattr(L, "_engine", eng)
    monkeypatch.setattr(L, "_engine_key", "small")
    before = dict(L._last)
    assert L.transcribe_live(speech(1.0))[0]["text"] == "quick" and eng.quick == 1
    assert L._last == before, "a live window is not 'the last transcription'"
    assert L._gate.acquire(background=True)                  # a piece of the meeting has the model
    try:
        t0 = time.monotonic()
        with pytest.raises(L.LocalSTTError) as e:
            L.transcribe_live(speech(1.0))
        assert e.value.kind == "busy" and time.monotonic() - t0 < 0.1, "it never waits"
    finally:
        L._gate.release()


def test_live_windows_give_way_to_anyone_waiting_for_the_model():
    from src import local_stt as L
    gate = L._Gate()
    assert gate.acquire_idle()
    waiter = threading.Thread(target=lambda: (gate.acquire(background=True), gate.release()))
    waiter.start()
    assert wait_for(lambda: gate._background_waiting == 1, timeout=2)
    gate.release()
    waiter.join(2)
    assert gate.acquire_idle(), "free again"
    gate.release()
    gate._background_waiting = 1                             # someone is waiting
    assert not gate.acquire_idle(), "a piece of the meeting waiting goes first"
    gate._background_waiting, gate._foreground_waiting = 0, 1
    assert not gate.acquire_idle(), "a dictation waiting goes first"


def test_the_processor_engine_writes_a_live_window_greedily_with_the_model_it_has():
    from src import local_stt_ct2 as C
    asked = {}

    class Model:
        def transcribe(self, audio, **kw):
            asked.update(kw)

            class Seg:
                start, end, text, avg_logprob, no_speech_prob = 0.0, 1.0, " Hello.", -0.2, 0.01
            return iter([Seg()]), None
    eng = C.Ct2Engine.__new__(C.Ct2Engine)
    eng._folder, eng._name, eng.device = Path("."), "small", None
    eng._models = {("cpu", "int8"): Model()}
    eng._open = lambda *a: (_ for _ in ()).throw(AssertionError("opened"))
    out = eng.transcribe_quick(speech(1.0), "en")
    assert out[0]["text"] == " Hello." and eng.device == "cpu"
    if asked:                                                # the library's quick way was not there: the usual, greedy
        assert asked["beam_size"] == 1 and asked["temperature"] == 0.0


# ── the page ────────────────────────────────────────────────────────────────

def test_the_page_state_carries_live_words_and_the_switches_are_on_or_off(monkeypatch):
    from test_free_meetings import call  # noqa: F401
    import meetings_ctl
    monkeypatch.setattr(meetings_ctl, "_share_waffler_keys", lambda: None)
    c = meetings_ctl.MeetingsController()
    try:
        svc = c._svc()
        monkeypatch.setattr(svc.recorder, "state", lambda: {
            "recording": True, "note_id": "n1", "session_n": 1, "elapsed_s": 3.0, "note_elapsed_s": 3.0,
            "levels": {"mic": 0.5, "system": 0.0}, "pending_chunks": 0, "error": "", "warnings": [],
            "sources": ["mic", "system"], "sources_down": []})
        monkeypatch.setattr(svc.live, "state", lambda: {"state": "on", "lines": [{"id": "1-m1", "text": "Hi"}]})
        body = call(c, "GET", "/state")["body"]
        assert body["live"]["lines"][0]["text"] == "Hi"
        app = call(c, "GET", "/app")["body"]
        assert app["live"] == {"local": False, "provider": "", "cost": "", "plus": False}
        assert app["settings"]["live_words"] is True and app["settings"]["live_words_cloud"] is False
        assert call(c, "PUT", "/settings", {"live_words": "yes"})["status"] == 400
        assert call(c, "PUT", "/settings", {"live_words": False, "live_words_cloud": True})["body"]["live_words"] is False
        monkeypatch.setattr(svc.recorder, "state", lambda: {"recording": False})
        assert "live" not in call(c, "GET", "/state")["body"]
    finally:
        c.shutdown()


def test_the_cost_line_says_what_a_key_costs_beside_the_transcript():
    line = lw.cloud_cost_line("groq")
    assert "Groq" in line and "transcript" in line
    assert "OpenAI" in lw.cloud_cost_line("openai")


def test_a_window_that_says_its_last_sentence_again_is_shown_saying_it_once():
    # Seen with the quick way on a benchmark meeting (a 2.5 s window).
    assert lw._once("Sure, shall I start with right war? Sure, shall I start with right war?") == \
        "Sure, shall I start with right war?"
    assert lw._once("Sure. Shall I start with Brightwater, since that one has a deadline? Sure. Shall I start "
                    "with Brightwater, since that") == "Sure. Shall I start with Brightwater, since that one has a deadline?"
    assert lw._once("Test how we don't have that much traffic yet Test how we don't have that much traffic yet "
                    "Test how") == "Test how we don't have that much traffic yet", "without the full stops too"
    for real in ("No. No. No.", "I think so. I think so, yes.", "Thanks. Thanks very much.",
                 "I said no, and then I said no.", "We can, we can do it on Friday.", "Bye bye."):
        assert lw._once(real) == real


def test_on_windows_a_busy_processor_is_read_as_its_busy_share(monkeypatch):
    backend = _say()
    live, clock = _live(backend=backend)
    live._load.share = True                                  # Windows: the processor's busy share, 0..1
    busy = {"now": 0.95}
    monkeypatch.setattr(lw._Load, "read", lambda self: busy["now"])
    _play(live, clock, {"mic": speech(lw.CHECK_EVERY_S + 0.4), "system": _silence(lw.CHECK_EVERY_S + 0.4)})
    assert live.state()["reason"] == "load" and backend.calls == []
    busy["now"] = 0.85
    _play(live, clock, {"mic": speech(lw.CHECK_EVERY_S + 0.2), "system": _silence(lw.CHECK_EVERY_S + 0.2)})
    assert live.state()["reason"] == "load", "still busy enough: it waits until clearly less"
    busy["now"] = 0.7
    _play(live, clock, {"mic": speech(lw.CHECK_EVERY_S + 2.0), "system": _silence(lw.CHECK_EVERY_S + 2.0)})
    assert live.state()["state"] == "on" and backend.calls


def test_a_split_waits_for_the_model_so_no_word_before_the_cut_is_lost_and_what_follows_is_its_own_line():
    busy = {"on": False}
    backend = _say(_varied)
    live, clock = _live(_Store(transcribe_provider="local"), backend=backend, pending=lambda: busy["on"])
    talk = speech(8.0)
    for i in range(0, len(talk), int(0.2 * R)):
        t = (i + int(0.2 * R)) / R
        clock.advance(0.2)
        live.feed("mic", talk[i:i + int(0.2 * R)], t)
        live.feed("system", _silence(0.2), t)
        if abs(t - 3.0) < 1e-6:
            live.cut({"mic": 3.0, "system": 3.0}, 3.0)
            busy["on"] = True                                # the chunk is being written down on the model
        if abs(t - 6.0) < 1e-6:
            busy["on"] = False
        live.step()
        live.state()                                         # the page asks
    lines = _lines(live)
    assert lines[0]["start_s"] < 3.0 and not lines[0]["open"] and abs(lines[0]["end_s"] - 3.0) < 0.05
    assert any(abs(c - 3.0) < 0.3 for c in backend.calls), "once the model was free, written down to the cut"
    assert any(ln["start_s"] >= 2.95 for ln in lines[1:]), "the words after the cut are a line of their own"
    live.written({"mic": 3.0})
    clock.advance(lw.GRACE_S + 0.5)
    live.step()
    assert _lines(live) and all(ln["start_s"] >= 2.95 for ln in _lines(live))


def test_a_line_ended_at_a_pause_waits_for_its_last_words_while_the_model_is_busy():
    busy = {"on": False}
    backend = _say(_varied)
    live, clock = _live(_Store(transcribe_provider="local"), backend=backend, pending=lambda: busy["on"])
    talk = np.concatenate([speech(2.0), _silence(5.0)])
    for i in range(0, len(talk), int(0.2 * R)):
        t = (i + int(0.2 * R)) / R
        clock.advance(0.2)
        live.feed("mic", talk[i:i + int(0.2 * R)], t)
        busy["on"] = 1.9 < t < 5.6                           # a chunk on the model from just before the pause
        live.step()
        live.state()                                         # the page asks
        live.state()                                         # the page asks
    (line,) = _lines(live)
    assert not line["open"] and line["end_s"] >= 1.9, "its last decode ran once the model was free"
    assert backend.calls[-1] >= 1.8, "over the whole utterance"


def test_what_the_recorder_works_out_for_live_words_can_never_raise_into_it():
    from meetings.store import Store
    r = Recorder(Store(), source_factory=lambda s: [FastSource("mic")])
    try:
        got = []

        class Live:
            def cut(self, ends, shared):
                got.append((ends, shared))
        r.live = Live()
        r._live("cut", build=lambda: ({"mic": 1 / 0}, 0.0))          # anything going wrong in working it out
        r._live("nothing_of_the_kind")
        r._live("cut", build=lambda: ({"mic": 3.0}, 3.0))
        assert got == [({"mic": 3.0}, 3.0)]
    finally:
        r.close()


def test_a_cut_behind_the_last_decode_is_written_down_again_to_the_cut_so_no_word_shows_twice():
    backend = _say(_varied)
    live, clock = _live(backend=backend)
    talk = speech(7.0)
    for i in range(0, len(talk), int(0.2 * R)):
        t = (i + int(0.2 * R)) / R
        clock.advance(0.2)
        live.feed("mic", talk[i:i + int(0.2 * R)], t)
        live.feed("system", _silence(0.2), t)
        if abs(t - 4.6) < 1e-6:
            assert max(backend.calls) > 3.2, "a decode already went past where the cut will be"
            live.cut({"mic": 3.0, "system": 3.0}, 3.0)       # the recorder's cut, behind it
        live.step()
        live.state()                                         # the page asks
    first = _lines(live)[0]
    assert abs(first["end_s"] - 3.0) < 0.05 and not first["open"], "the line ends at the cut"
    assert any(abs(c - 3.0) < 0.3 for c in backend.calls), "written down again, to the cut"


def test_a_split_the_transcript_has_already_taken_is_not_written_down_again():
    busy = {"on": False}
    backend = _say(_varied)
    live, clock = _live(_Store(transcribe_provider="local"), backend=backend, pending=lambda: busy["on"])
    talk = speech(8.0)
    before = None
    for i in range(0, len(talk), int(0.2 * R)):
        t = (i + int(0.2 * R)) / R
        clock.advance(0.2)
        live.feed("mic", talk[i:i + int(0.2 * R)], t)
        live.feed("system", _silence(0.2), t)
        if abs(t - 3.0) < 1e-6:
            live.cut({"mic": 3.0, "system": 3.0}, 3.0)
            busy["on"] = True                                # the chunk on the model...
            before = dict(_lines(live)[0])
        if abs(t - 5.0) < 1e-6:
            live.written({"mic": 3.0, "system": 3.0})       # ... written down, and the model free
            busy["on"] = False
        live.step()
        live.state()                                         # the page asks
    old = next(ln for ln in live._session.lines if ln.id == before["id"])
    assert old.text == before["text"], "the transcript had its stretch: no decode was spent on it"
    assert any(ln["start_s"] >= 2.95 for ln in _lines(live)), "the words after the cut went on at once"


def test_with_nobody_looking_none_are_made_and_they_come_back_when_someone_looks():
    backend = _say(_varied)
    live, clock = _live(backend=backend)
    talk = speech(30.0)
    for i in range(0, len(talk), int(0.2 * R)):
        t = (i + int(0.2 * R)) / R
        clock.advance(0.2)
        live.feed("mic", talk[i:i + int(0.2 * R)], t)
        live.feed("system", _silence(0.2), t)
        live.step()                                          # the Meetings page closed: nobody asks
    made = len(backend.calls)
    assert made <= 8, "only in the first moments, before anyone could ask"
    _play(live, clock, {"mic": speech(3.0), "system": _silence(3.0)})
    assert len(backend.calls) > made and _lines(live), "the page open again: words again"


def test_live_words_are_paced_evenly_so_long_speech_never_waits_seconds_for_its_next_words():
    clock = FakeClock(1000.0)
    at = []

    def decode(audio, language):
        at.append(clock())
        clock.advance(0.4)                                   # a quick decode on a processor
        return [{"start": 0.0, "end": len(audio) / R, "text": SENTENCES[len(at) % len(SENTENCES)],
                 "avg_logprob": -0.2, "no_speech_prob": 0.02}]
    live = lw.LiveWords(_Store(), backend=decode, clock=clock, run=False)
    live.begin("n1", 1, 0.0, ["mic"])
    began = clock()
    _play(live, clock, {"mic": speech(40.0)})
    gaps = [b - a for a, b in zip(at, at[1:])]
    assert max(gaps) < 2.6, max(gaps)                        # bursts then a stall gave gaps of 5 s and more
    assert len(at) * 0.4 / (clock() - began) <= lw.DUTY["cpu"] + 0.03


def test_a_new_turns_first_words_go_ahead_of_writing_a_shown_line_again():
    clock = FakeClock(1000.0)

    def decode(audio, language):
        clock.advance(0.3)                                   # a quick decode on a processor
        decode.n += 1
        return [{"start": 0.0, "end": len(audio) / R, "text": SENTENCES[decode.n % len(SENTENCES)],
                 "avg_logprob": -0.2, "no_speech_prob": 0.02}]
    decode.n = 0
    live = lw.LiveWords(_Store(), backend=decode, clock=clock, run=False)
    live.begin("n1", 1, 0.0, ["mic", "system"])
    seen = {}

    def watch(t, st):
        if "mic" not in seen and any(ln["source"] == "mic" for ln in st["lines"]):
            seen["mic"] = t
    them = speech(9.0)                                       # they talk on...
    me = np.concatenate([_silence(4.0), speech(5.0)])        # ... and Me starts while they do
    _play(live, clock, {"mic": me, "system": them}, on_block=watch)
    assert seen["mic"] - 4.0 <= 1.6, seen                    # behind their line, or their refreshes, it waited


def test_a_new_turn_does_not_sit_out_the_rest_that_paces_the_other_sides_line():
    clock = FakeClock(1000.0)

    def slow(audio, language):
        clock.advance(1.0)                                   # a slow machine: the rest after it is 3 s
        slow.n += 1
        return [{"start": 0.0, "end": len(audio) / R, "text": SENTENCES[slow.n % len(SENTENCES)],
                 "avg_logprob": -0.2, "no_speech_prob": 0.02}]
    slow.n = 0
    live = lw.LiveWords(_Store(), backend=slow, clock=clock, run=False)
    live.begin("n1", 1, 0.0, ["mic", "system"])
    seen = {}

    def watch(t, st):
        if "mic" not in seen and any(ln["source"] == "mic" for ln in st["lines"]):
            seen["mic"] = t
    _play(live, clock, {"mic": np.concatenate([_silence(5.0), speech(6.0)]), "system": speech(11.0)}, on_block=watch)
    assert seen["mic"] - 5.0 <= 1.3, seen                    # it waited out their rest: about 2 s


def test_a_turn_of_me_that_also_holds_their_echo_shows_only_what_i_said():
    them_words = "The train was cancelled at Crewe so I got home at half past eleven."

    def decode(audio, language):
        secs = len(audio) / R
        if secs > 5.0 and decode.mic(audio):             # Me's window: my words, then their echo
            return [{"start": 0.0, "end": 2.0, "text": "Morning, how was the trip?", "avg_logprob": -0.2,
                     "no_speech_prob": 0.02},
                    {"start": 2.4, "end": secs, "text": them_words, "avg_logprob": -0.4, "no_speech_prob": 0.05}]
        return [{"start": 0.0, "end": secs, "text": them_words if not decode.mic(audio) else "Morning, how was the trip?",
                 "avg_logprob": -0.2, "no_speech_prob": 0.02}]
    me_part = speech(2.0)
    them = np.concatenate([_silence(2.4), speech(4.0), _silence(1.6)])
    me = np.concatenate([me_part, _silence(0.4), 0.3 * speech(4.0), _silence(1.6)])  # their words through the speakers
    decode.mic = lambda audio: float(np.abs(audio[:1000]).mean()) > 0.02    # starts with my voice (theirs with a pad of quiet)
    live, clock = _live(backend=decode)
    _play(live, clock, {"mic": me, "system": them})
    mine = [ln["text"] for ln in _lines(live) if ln["source"] == "mic"]
    assert mine and all("Crewe" not in t for t in mine), mine
    assert any("Morning" in t for t in mine)


def test_a_quick_window_with_times_splits_into_its_lines_as_faster_whisper_does():
    from src import local_stt_ct2 as C
    TS, EOT = 50364, 50257                                   # Whisper's first time token and end of text
    seq = [TS + 0, 11, 12, TS + 120, TS + 120, 13, 14, TS + 250, EOT]
    assert C._by_times(seq, TS, EOT, 6.0) == [(0.0, 2.4, [11, 12]), (2.4, 5.0, [13, 14])]
    assert C._by_times([11, 12, EOT], TS, EOT, 3.0) == [(0.0, 3.0, [11, 12])], "no times: one line to the end"
    assert C._by_times([TS + 0, 11, TS + 900], TS, EOT, 4.0) == [(0.0, 4.0, [11])], "never past the window"


def test_an_echo_line_written_before_their_draft_had_those_words_goes_once_it_does():
    words = "We move the launch to the twenty eighth of March."
    calls = {"system": 0}

    def decode(audio, language):
        mine = float(np.abs(audio[:1000]).mean()) < 0.05      # the echo is quieter than their own side
        if not mine:
            calls["system"] += 1
            if calls["system"] <= 2:                         # their first decodes come back with nothing
                return []
        return [{"start": 0.0, "end": len(audio) / R, "text": words, "avg_logprob": -0.2, "no_speech_prob": 0.02}]
    live, clock = _live(backend=decode)
    them = np.concatenate([speech(4.0), _silence(2.0)])
    shown_as_me = {"n": 0}

    def watch(t, st):
        shown_as_me["n"] += sum(1 for ln in st["lines"] if ln["source"] == "mic")
    _play(live, clock, {"mic": 0.2 * them, "system": them}, on_block=watch)
    assert [ln["source"] for ln in _lines(live)] == ["system"], _lines(live)


def test_my_line_loses_its_echo_half_once_their_draft_has_those_words():
    them_words = "The train was cancelled at Crewe so I got home at half past eleven."
    calls = {"system": 0}

    def decode(audio, language):
        secs = len(audio) / R
        if float(np.abs(audio[:1000]).mean()) <= 0.02:      # theirs (it begins with a pad of quiet)
            calls["system"] += 1
            if calls["system"] <= 3:                         # their first decodes come back with nothing
                return []
            return [{"start": 0.0, "end": secs, "text": them_words, "avg_logprob": -0.2, "no_speech_prob": 0.02}]
        if secs > 5.0:                                       # mine: my words, then their echo
            return [{"start": 0.0, "end": 2.0, "text": "Morning, how was the trip?", "avg_logprob": -0.2,
                     "no_speech_prob": 0.02},
                    {"start": 2.4, "end": secs, "text": them_words, "avg_logprob": -0.4, "no_speech_prob": 0.05}]
        return [{"start": 0.0, "end": secs, "text": "Morning, how was the trip?", "avg_logprob": -0.2,
                 "no_speech_prob": 0.02}]
    them = np.concatenate([_silence(2.4), speech(4.0), _silence(2.6)])
    me = np.concatenate([speech(2.0), _silence(0.4), 0.3 * speech(4.0), _silence(2.6)])
    live, clock = _live(backend=decode)
    _play(live, clock, {"mic": me, "system": them})
    mine = [ln["text"] for ln in _lines(live) if ln["source"] == "mic"]
    assert mine and all("Crewe" not in t for t in mine) and any("Morning" in t for t in mine), mine
