"""An answer with no words for audio in which someone clearly speaks.

Found by the trust audit (Dec 2026, round two): a provider (or the model on
this computer) that answered a chunk with no words was taken at its word,
so whatever was said in it was missing from the transcript and nothing said
so. Whisper does this now and then (an empty answer, or one phrase looping
that the engine then rightly throws away). Now such a chunk is tried again
once, another way when there is one (the other provider, else the model on
this computer, else the same service again); still nothing, and it is
treated exactly as a chunk the service refused: it waits and is tried again
by itself, and after a few tries it is set aside with a line saying which
stretch couldn't be transcribed, its audio kept for "Transcribe again".

What counts as "clearly speaks" is the engine's own voice measures: enough
of the audio loud above its floor AND pitched as a voice is. Typing, taps,
a cough or a quiet room answered with no words are simply nothing, as
before; so is an answer the model gives as a sound and not words ([Music]).
"""
import threading

import numpy as np
import pytest

from _meeting_fakes import FastSource, isolate, speech, wait_for
from meetings import audioproc
from meetings import recorder as rec
from meetings import transcribe as mt
from meetings.paths import audio_dir
from meetings.recorder import chunk_name
from meetings import service
from meetings.service import Service
from meetings.store import Store

RATE = 16000


def clicks(seconds: float, every: float = 0.15, level: float = 0.5) -> np.ndarray:
    """Typing: short, loud bursts of noise with nothing pitched in them."""
    rng = np.random.default_rng(7)
    out = np.zeros(int(seconds * RATE), dtype=np.float32)
    step, width = int(every * RATE), int(0.008 * RATE)
    for at in range(0, len(out) - width, step):
        out[at:at + width] = rng.uniform(-level, level, width)
    out += rng.normal(0, 0.0005, len(out)).astype(np.float32)        # the room
    return out


class Answers:
    """A stand-in provider: `empty_for` providers answer with no words, the
    others with a line. Keeps who was asked."""

    def __init__(self, empty_for=("groq", "openai", "local"), text="Words were said here."):
        self.empty_for = set(empty_for)
        self.text = text
        self.asked = []
        self.lock = threading.Lock()

    def __call__(self, audio, provider, model, language):
        with self.lock:
            self.asked.append(provider)
        if provider in self.empty_for:
            return []
        return [{"start": 0.3, "end": len(audio) / RATE - 0.3, "text": self.text}]


@pytest.fixture
def cloud(monkeypatch):
    isolate(monkeypatch)
    monkeypatch.setattr(mt, "_local_model_ready", lambda: False)


# ── the voice measure ────────────────────────────────────────────────────────

def test_speech_is_measured_as_speech_and_typing_is_not():
    assert mt.speech_seconds(speech(10.0)) >= 4.0
    assert mt.speech_seconds(clicks(10.0)) < 0.5
    assert mt.speech_seconds(np.zeros(RATE * 5, dtype=np.float32)) == 0.0
    assert audioproc.voiced_seconds(clicks(10.0)) >= 0.3, "typing reaches a provider: the test means something"


# ── one chunk, one transcribe() ──────────────────────────────────────────────

def test_an_empty_answer_for_speech_is_tried_again_with_the_other_provider(cloud):
    answers = Answers(empty_for=("groq",))
    segs = mt.transcribe(speech(12.0), {}, backend=answers)
    assert [s["text"] for s in segs] == ["Words were said here."]
    assert answers.asked == ["groq", "openai"]


def test_an_empty_answer_for_speech_twice_is_not_taken_as_nothing_said(cloud):
    answers = Answers()
    with pytest.raises(mt.TranscribeError) as e:
        mt.transcribe(speech(12.0), {}, backend=answers)
    assert e.value.kind == "empty"
    assert str(e.value) in mt.FAILURE_MESSAGES, "the meeting's error goes once the transcript is whole"
    assert answers.asked == ["groq", "openai"], "tried again once, the other way"


def test_with_one_provider_the_retry_is_the_model_on_this_computer_when_it_is_there(cloud, monkeypatch):
    monkeypatch.setattr(mt, "_local_model_ready", lambda: True)
    answers = Answers(empty_for=("groq",))
    segs = mt._transcribe(speech(12.0), {}, answers, True, providers=["groq"])
    assert [s["text"] for s in segs] == ["Words were said here."]
    assert answers.asked == ["groq", "local"]


def test_with_one_provider_and_no_model_here_the_same_service_is_asked_once_more(cloud):
    answers = Answers()
    with pytest.raises(mt.TranscribeError) as e:
        mt._transcribe(speech(12.0), {}, answers, True, providers=["groq"])
    assert e.value.kind == "empty"
    assert answers.asked == ["groq", "groq"]


def test_on_this_computer_only_the_retry_never_leaves_this_computer(cloud):
    answers = Answers()
    with pytest.raises(mt.TranscribeError) as e:
        mt.transcribe(speech(12.0), {"transcribe_provider": "local"}, backend=answers)
    assert e.value.kind == "empty"
    assert answers.asked == ["local", "local"]


def test_typing_answered_with_no_words_is_nothing_and_is_not_tried_again(cloud):
    answers = Answers()
    assert mt.transcribe(clicks(12.0), {}, backend=answers) == []
    assert answers.asked == ["groq"]


def test_a_cough_answered_with_no_words_is_nothing(cloud):
    a = np.zeros(RATE * 12, dtype=np.float32)
    a[RATE * 5:RATE * 5 + int(0.4 * RATE)] = speech(0.4)            # one short sound
    answers = Answers()
    assert mt.transcribe(a, {}, backend=answers) == []
    assert len(answers.asked) <= 1


@pytest.mark.parametrize("sound", ["[Music]", "(applause)", "♪ ♪", "[BLANK_AUDIO]"])
def test_an_answer_that_is_a_sound_not_words_is_taken_at_its_word(cloud, sound):
    """The model says it heard a sound and nobody speaking: believed, even
    when the engine then throws that line away (the model unsure, no_speech
    high), and never tried again or called a failure."""
    asked = []

    def music(audio, provider, model, language):
        asked.append(provider)
        return [{"start": 0.0, "end": 10.0, "text": sound, "no_speech_prob": 0.9, "avg_logprob": -0.7}]
    assert mt.transcribe(speech(12.0), {}, backend=music) == []
    assert asked == ["groq"]


def test_one_phrase_looping_over_real_speech_is_tried_again(cloud):
    """Whisper going round in a loop over real speech: the engine rightly
    throws the loop away, which left the chunk with nothing."""
    asked = []

    def loop_then_words(audio, provider, model, language):
        asked.append(provider)
        if provider == "groq":
            return [{"start": 0.0, "end": 11.0, "text": "I mean " * 40}]
        return [{"start": 0.3, "end": 11.0, "text": "What was really said."}]
    segs = mt.transcribe(speech(12.0), {}, backend=loop_then_words)
    assert [s["text"] for s in segs] == ["What was really said."]
    assert asked == ["groq", "openai"]


# ── a meeting ────────────────────────────────────────────────────────────────

def _waiting_meeting(store, lengths):
    note = store.create_note()
    s = store.start_session(note["id"])
    t = 0.0
    for n in lengths:
        (audio_dir(note["id"]) / (chunk_name(1, t, "mic") + ".wait.flac")).write_bytes(audioproc.to_flac(speech(n)))
        t += n
    store.end_session(s["id"], note["id"], t)
    store.update_note(note["id"], status="processing")
    return note


def _writer(system, messages):
    """A notes writer that answers at once."""
    if "<transcript>" in messages[-1]["content"]:
        return "TITLE: Weekly check-in\n\n### What was said\n- Chunks, in order."
    return "[]" if "label" in system.lower() else "OK"


def test_a_part_that_always_comes_back_empty_does_not_hold_up_the_meeting_or_its_notes(cloud):
    """Asked twice, still no words: that part is set aside at once with a
    line saying which stretch couldn't be transcribed, and the meeting is
    finished (ready, with its notes) from what is there. It used to wait for
    three tries, minutes apart, with no notes meanwhile (an e2e run on
    Windows ended "not ready" because of it)."""
    store = Store()
    asked = []

    def backend(audio, provider, model, language):
        asked.append(round(len(audio) / RATE))
        if round(len(audio) / RATE) == 21:
            return []                                   # someone speaks; no words come back, every time
        return [{"start": 0.3, "end": len(audio) / RATE - 0.3, "text": f"Chunk of {len(audio) / RATE:.0f} s."}]
    note = _waiting_meeting(store, [21, 20, 22, 23])
    svc = Service(store=store, transcribe_backend=backend, llm_backend=_writer)
    assert wait_for(lambda: store.get_note(note["id"])["status"] == "ready" and store.get_note(note["id"])["summary"],
                    timeout=20), store.get_note(note["id"])
    texts = [s["text"] for s in store.segments(note["id"])]
    assert "0:00 to 0:21 couldn't be transcribed." in texts, texts
    assert len(texts) == 4
    assert asked.count(21) == 2, "asked once more, then set aside"
    assert not list(audio_dir(note["id"]).glob("*.wait.flac"))
    names = [f.name for f in audio_dir(note["id"]).iterdir()]
    assert chunk_name(1, 0.0, "mic") + ".flac" in names, f"its audio is kept: {names}"
    assert store.get_note(note["id"])["error"] == service.PART_SET_ASIDE


def test_try_again_sends_only_the_part_that_was_set_aside(cloud):
    store = Store()
    asked = []
    empty = {"on": True}

    def backend(audio, provider, model, language):
        asked.append(round(len(audio) / RATE))
        if round(len(audio) / RATE) == 21 and empty["on"]:
            return []
        return [{"start": 0.3, "end": len(audio) / RATE - 0.3, "text": f"Chunk of {len(audio) / RATE:.0f} s."}]
    note = _waiting_meeting(store, [21, 20, 22])
    svc = Service(store=store, transcribe_backend=backend, llm_backend=_writer)
    assert wait_for(lambda: store.get_note(note["id"])["error"] == service.PART_SET_ASIDE, timeout=20)
    sent_before = {n: asked.count(n) for n in (20, 22)}
    empty["on"] = False
    svc.enhance(note["id"], wait=True)                  # the page's "Try again"
    texts = [s["text"] for s in store.segments(note["id"])]
    assert texts == ["Chunk of 21 s.", "Chunk of 20 s.", "Chunk of 22 s."], texts
    assert {n: asked.count(n) for n in (20, 22)} == sent_before, "only the part set aside is sent again"
    got = store.get_note(note["id"])
    assert got["error"] == "" and got["status"] == "ready" and got["summary"]


def test_try_again_pressed_while_the_notes_are_being_written_is_not_lost(cloud):
    """The part is said to be missing before the notes of the rest are written. "Try again"
    pressed in between was dropped without a word: it waits for those notes, then is done."""
    store = Store()
    empty, writing, go_on = {"on": True}, threading.Event(), threading.Event()

    def backend(audio, provider, model, language):
        if round(len(audio) / RATE) == 21 and empty["on"]:
            return []
        return [{"start": 0.3, "end": len(audio) / RATE - 0.3, "text": f"Chunk of {len(audio) / RATE:.0f} s."}]

    def writer(*args, **kwargs):
        writing.set()
        assert go_on.wait(20)
        return _writer(*args, **kwargs)
    note = _waiting_meeting(store, [21, 20, 22])
    svc = Service(store=store, transcribe_backend=backend, llm_backend=writer)
    assert writing.wait(20) and store.get_note(note["id"])["error"] == service.PART_SET_ASIDE
    empty["on"] = False
    svc.enhance(note["id"])                             # pressed, and pressed again
    svc.enhance(note["id"])
    go_on.set()

    def whole():
        got = store.get_note(note["id"])
        return got["status"] == "ready" and not got["error"] and not svc._enhancing and got["summary"]
    assert wait_for(whole, timeout=20), store.get_note(note["id"])["error"]
    assert [s["text"] for s in store.segments(note["id"])] == ["Chunk of 21 s.", "Chunk of 20 s.", "Chunk of 22 s."]


def test_a_short_sound_with_no_words_back_is_nothing_not_a_part_missing(cloud):
    """The end of a word at the start of a chunk (cut at the other side's
    pause), or a short "mm": a provider can rightly answer nothing. Under
    EMPTY_SPEECH_S of voice that is simply nothing, never asked again and
    never a part set aside."""
    a = np.zeros(RATE * 20, dtype=np.float32)
    a[:int(0.7 * RATE)] = speech(0.7)                    # the tail of a word, then quiet
    a[int(9.0 * RATE):int(9.6 * RATE)] = speech(0.6)    # an "mm" later on
    answers = Answers()
    assert mt.transcribe(a, {}, backend=answers) == []
    assert answers.asked == ["groq"]
    assert mt.speech_seconds(a) < mt.EMPTY_SPEECH_S


def test_a_live_chunk_that_came_back_empty_waits_and_is_written_down_later(cloud):
    """During the meeting the first chunk comes back empty twice: it is not
    marked written down, the meeting says so, and at Stop it is tried again
    and its words are in."""
    store = Store()
    store.set_settings({"auto_enhance": False})
    calls = {"n": 0}
    said = []

    def backend(audio, provider, model, language):
        calls["n"] += 1
        if calls["n"] <= 2:
            return []
        said.append(len(audio))
        return [{"start": 0.3, "end": len(audio) / RATE - 0.3, "text": f"Said in call {calls['n']}."}]
    mic = FastSource("mic", per_pull=4.0)
    svc = Service(store=store, source_factory=lambda s: [mic], transcribe_backend=backend)
    note = svc.start_recording()
    assert wait_for(lambda: calls["n"] >= 2, timeout=20)
    assert wait_for(lambda: store.get_note(note["id"])["error"] == mt.EMPTY_ANSWER, timeout=5), \
        store.get_note(note["id"])["error"]
    assert wait_for(lambda: mic.given >= 80, timeout=20)
    svc.stop_recording()
    assert wait_for(lambda: store.get_note(note["id"])["status"] == "ready"
                    and not list(audio_dir(note["id"]).glob("*.wait.flac")), timeout=30)
    segs = store.segments(note["id"])
    assert segs and segs[0]["start_s"] < 1.0, f"the first chunk's words are in: {[s['start_s'] for s in segs]}"
    assert store.get_note(note["id"])["error"] == ""


def test_transcribe_again_that_comes_back_empty_keeps_the_transcript_and_says_so_truly(cloud):
    """"Transcribe again" asked of a meeting whose audio now comes back with
    no words: the transcript stays as it was (its lines are not swapped for
    nothing) and the meeting says so, without promising a retry nobody
    books."""
    store = Store()
    store.set_settings({"auto_enhance": False})
    note = store.create_note()
    (audio_dir(note["id"]) / (chunk_name(1, 0.0, "mic") + ".flac")).write_bytes(audioproc.to_flac(speech(20.0)))
    store.add_chunk_lines(note["id"], [{"start_s": 1.0, "end_s": 4.0, "text": "What was said the first time.",
                                        "source": "mic", "session_n": 1}], [chunk_name(1, 0.0, "mic")])
    svc = Service(store=store, transcribe_backend=Answers())
    svc.retranscribe(note["id"])
    assert wait_for(lambda: store.get_note(note["id"])["status"] == "ready", timeout=20)
    assert [s["text"] for s in store.segments(note["id"])] == ["What was said the first time."]
    error = store.get_note(note["id"])["error"]
    assert error and "by itself" not in error, error
    assert "as it was" in error, error


# ── one "Thank you." written over a whole stretch ────────────────────────────

def murmur(seconds: float, voice: float) -> np.ndarray:
    """A quiet room with `voice` seconds of someone speaking in the middle."""
    a = np.random.default_rng(3).normal(0, 0.0005, int(seconds * RATE)).astype(np.float32)
    v = speech(voice)
    at = (len(a) - len(v)) // 2
    a[at:at + len(v)] += v
    return a


def line(text, start, end, **more):
    return {"start": start, "end": end, "text": text, **more}


@pytest.mark.parametrize("text", ["Thank you.", "Thank you for watching!", "Thanks for watching", "Bye.", "you", "Thank you. Bye."])
def test_a_sign_off_over_a_whole_stretch_was_not_said(text):
    assert mt.clean_segments([line(text, 0.0, 26.4)], murmur(26.4, 4.0)) == []


@pytest.mark.parametrize("text, start, end", [
    ("Thank you.", 11.0, 13.0),                                              # as long as saying it takes
    ("Thank you. Bye.", 10.0, 15.0),
    ("I don't know.", 0.0, 26.4),                                            # not a sign-off: never judged this way
    ("Okay, thank you everyone for that. See you tomorrow. Bye bye.", 8.0, 17.0),
])
def test_what_someone_may_have_said_stays(text, start, end):
    assert [s["text"] for s in mt.clean_segments([line(text, start, end)], murmur(26.4, 6.0))] == [text]


def test_the_lines_around_it_stay():
    a = np.concatenate([speech(6.0), murmur(20.0, 2.0), speech(6.0)])
    got = mt.clean_segments([line("The survey is booked for Monday.", 0.2, 5.8), line("Thank you.", 6.0, 26.0),
                             line("Then we send the drawings.", 26.2, 31.8)], a)
    assert [s["text"] for s in got] == ["The survey is booked for Monday.", "Then we send the drawings."]


def whole_signoff(audio, provider, model, language):
    return [line("Thank you.", 0.0, len(audio) / RATE)]


def test_speech_hidden_under_a_sign_off_is_asked_for_again(cloud):
    asked = []

    def answers(audio, provider, model, language):
        asked.append(provider)
        return whole_signoff(audio, provider, model, language) if provider == "groq" else \
            [line("Bring the ladder on Tuesday.", 0.3, len(audio) / RATE - 0.3)]
    segs = mt.transcribe(speech(12.0), {}, backend=answers)
    assert [s["text"] for s in segs] == ["Bring the ladder on Tuesday."] and asked == ["groq", "openai"]


@pytest.mark.parametrize("settings, providers", [({}, None), ({}, ["groq"]), ({"transcribe_provider": "local"}, None)])
def test_a_sign_off_twice_says_something_is_missing_only_when_someone_clearly_spoke(cloud, settings, providers):
    with pytest.raises(mt.TranscribeError) as e:
        mt._transcribe(speech(20.0), settings, whole_signoff, True, providers=providers)
    assert e.value.kind == "empty"
    far = murmur(26.0, 5.0)
    assert mt.EMPTY_SPEECH_S <= mt.speech_seconds(far) < mt.SIGNOFF_SPEECH_S
    assert mt._transcribe(far, settings, whole_signoff, True, providers=providers) == []


def test_one_side_of_a_call_with_no_words_does_not_take_the_other_with_it(cloud, monkeypatch):
    """Both sides of the same twenty seconds wait together: one blank, one not."""
    store = Store()
    note = store.create_note()
    for source, seconds in (("mic", 4.0), ("system", 20.0)):
        rec._save(audio_dir(note["id"]) / (chunk_name(1, 0.0, source) + ".wait.flac"), speech(seconds))

    def backend(audio, provider, model, language):
        return [] if len(audio) < 6 * RATE else [{"start": 1.0, "end": 15.0, "text": "Everything they said."}]
    rec.finish_waiting(store, note["id"], backend=backend)
    lines = [(s["source"], s["text"]) for s in store.get_note(note["id"], with_segments=True)["segments"]]
    assert ("system", "Everything they said.") in lines
    assert [s for s, t in lines if "couldn't be transcribed" in t] == ["mic"]
