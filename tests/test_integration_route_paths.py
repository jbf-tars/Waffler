"""Where it went, on every way a meeting's chunk is written down.

Found by the integration check of one-app (8 Dec 2026). Two branches met in
src/meetings/transcribe.py and the merge was resolved by hand: trust-ui's
"where it went" marks (route.heard_by, one at each answer) and meetings round
two's restructure (an answer with no words for speech is asked once more,
another way). After the merge, Waffler Plus and the model on this computer
were marked whenever they answered, but a provider asked with the person's
key only when its answer had words: a meeting that Groq answered with no
words and OpenAI (or the model here) then wrote down said "Heard by OpenAI"
alone, although its audio went to Groq too. Where it went is the person's
record of who received their meeting, so every way that answered is named.

A way that never answered (a refused request, Plus failing on its own side)
is not named, as before: that is how trust-ui kept it.
"""
import numpy as np
import pytest

from _meeting_fakes import isolate, speech
from meetings import route
from meetings import transcribe as mt
from meetings.store import Store

RATE = 16000
WORDS = "Words were said here."


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    isolate(monkeypatch)
    monkeypatch.setattr(mt, "_local_model_ready", lambda: False)
    monkeypatch.setattr(mt, "_rest_until", {})
    route._local.marks = {"note": None, "heard": [], "written": []}
    yield
    route._local.marks = {"note": None, "heard": [], "written": []}


def heard() -> list:
    return list(dict.fromkeys(route._local.marks["heard"]))


class Answers:
    """A stand-in for every way with a key or on this computer: `empty_for`
    answer speech with no words, `refuse` raise, the rest answer a line."""

    def __init__(self, empty_for=(), refuse=()):
        self.empty_for, self.refuse, self.asked = set(empty_for), set(refuse), []

    def __call__(self, audio, provider, model, language):
        self.asked.append(provider)
        if provider in self.refuse:
            raise RuntimeError("500 the service had a problem")
        if provider in self.empty_for:
            return []
        return [{"start": 0.3, "end": len(audio) / RATE - 0.3, "text": WORDS}]


class PlusAccount:
    """A stand-in for src/account.py's transcribe: `answer` is "words",
    "empty" or "down" (a fault on the service's side)."""
    FAILED = "Waffler Plus couldn't write this down."

    def __init__(self, answer):
        self.answer, self.asked = answer, 0

    def transcribe(self, flac, language="", words=None):
        self.asked += 1
        if self.answer == "down":
            return {"ok": False, "reason": "busy", "error": "Busy."}
        segs = [] if self.answer == "empty" else [{"start_s": 0.3, "end_s": 11.0, "text": WORDS}]
        return {"ok": True, "segments": segs}


def _plus(monkeypatch, answer, way):
    acct = PlusAccount(answer)
    monkeypatch.setattr(mt, "uses_plus", lambda: True)
    monkeypatch.setattr(mt, "_account", lambda: acct)
    monkeypatch.setattr(mt, "fallback_way", lambda settings=None: way)
    return acct


# ── with the person's key ───────────────────────────────────────────────────

def test_a_provider_that_wrote_it_down_is_named():
    answers = Answers()
    assert [s["text"] for s in mt.transcribe(speech(12.0), {}, backend=answers)] == [WORDS]
    assert heard() == ["groq"]


def test_a_provider_that_answered_with_no_words_is_named_beside_the_one_that_wrote_it():
    answers = Answers(empty_for=("groq",))
    assert [s["text"] for s in mt.transcribe(speech(12.0), {}, backend=answers)] == [WORDS]
    assert answers.asked == ["groq", "openai"]
    assert heard() == ["groq", "openai"], "the audio went to Groq as well as OpenAI"


def test_a_provider_that_answered_with_no_words_is_named_beside_the_model_here(monkeypatch):
    monkeypatch.setattr(mt, "_local_model_ready", lambda: True)
    answers = Answers(empty_for=("groq",))
    segs = mt._transcribe(speech(12.0), {}, answers, True, [], providers=["groq"])
    assert [s["text"] for s in segs] == [WORDS]
    assert answers.asked == ["groq", "local"]
    assert heard() == ["groq", "local"]


def test_the_same_service_asked_once_more_is_named_once():
    calls = {"n": 0}

    def second_time(audio, provider, model, language):
        calls["n"] += 1
        return [] if calls["n"] == 1 else [{"start": 0.3, "end": 11.0, "text": WORDS}]
    segs = mt._transcribe(speech(12.0), {}, second_time, True, [], providers=["groq"])
    assert [s["text"] for s in segs] == [WORDS] and calls["n"] == 2
    assert heard() == ["groq"]


def test_a_provider_that_refused_is_not_named():
    answers = Answers(refuse=("groq",))
    mt.transcribe(speech(12.0), {}, backend=answers)
    assert answers.asked == ["groq", "openai"]
    assert heard() == ["openai"]


def test_two_empty_answers_are_both_named_though_the_chunk_waits():
    answers = Answers(empty_for=("groq", "openai"))
    with pytest.raises(mt.TranscribeError) as e:
        mt.transcribe(speech(12.0), {}, backend=answers)
    assert e.value.kind == "empty"
    assert heard() == ["groq", "openai"]


# ── Waffler Plus ────────────────────────────────────────────────────────────

def test_plus_that_wrote_it_down_is_named(monkeypatch):
    _plus(monkeypatch, "words", "")
    assert [s["text"] for s in mt.transcribe(speech(12.0), {})] == [WORDS]
    assert heard() == ["plus"]


def test_plus_with_no_words_then_the_model_here(monkeypatch):
    _plus(monkeypatch, "empty", "local")
    answers = Answers()
    assert [s["text"] for s in mt.transcribe(speech(12.0), {}, backend=answers)] == [WORDS]
    assert answers.asked == ["local"]
    assert heard() == ["plus", "local"]


def test_plus_with_no_words_then_the_key(monkeypatch):
    _plus(monkeypatch, "empty", "key")
    answers = Answers()
    assert [s["text"] for s in mt.transcribe(speech(12.0), {}, backend=answers)] == [WORDS]
    assert answers.asked == ["groq"]
    assert heard() == ["plus", "groq"]


def test_plus_failing_on_its_side_is_not_named_and_the_way_it_went_is(monkeypatch):
    acct = _plus(monkeypatch, "down", "local")
    answers = Answers()
    assert [s["text"] for s in mt.transcribe(speech(12.0), {}, backend=answers)] == [WORDS]
    assert acct.asked == 1 and answers.asked == ["local"]
    assert heard() == ["local"]


# ── on this computer ────────────────────────────────────────────────────────

def test_the_model_here_asked_twice_is_named_once():
    calls = {"n": 0}

    def second_time(audio, provider, model, language):
        calls["n"] += 1
        return [] if calls["n"] == 1 else [{"start": 0.3, "end": 11.0, "text": WORDS}]
    segs = mt.transcribe(speech(12.0), {"transcribe_provider": "local"}, backend=second_time)
    assert [s["text"] for s in segs] == [WORDS] and calls["n"] == 2
    assert heard() == ["local"]


# ── kept for the meeting ────────────────────────────────────────────────────

def test_the_meeting_keeps_every_way_its_chunk_went(tmp_path):
    store = Store(tmp_path / "m.db")
    try:
        nid = store.create_note(title="A meeting")["id"]
        store.chunks_written(nid, ["s01_000000000_mic"])         # the job starts
        segs = mt.transcribe(speech(12.0), {}, backend=Answers(empty_for=("groq",)))
        store.add_chunk_lines(nid, [{"session_n": 1, "source": "mic", "start_s": s["start_s"],
                                     "end_s": s["end_s"], "text": s["text"]} for s in segs],
                              ["s01_000000000_mic"])
        assert route.facts(store, nid)["heard"] == ["groq", "openai"]
    finally:
        store.close()


def test_typing_answered_with_no_words_is_named_as_heard_once():
    """Not speech: never asked again; the one way that answered is named."""
    rng = np.random.default_rng(7)                       # as test_meetings_empty_answers.clicks
    a = np.zeros(RATE * 12, dtype=np.float32)
    step, width = int(0.15 * RATE), int(0.008 * RATE)
    for at in range(0, len(a) - width, step):
        a[at:at + width] = rng.uniform(-0.5, 0.5, width)
    a += rng.normal(0, 0.0005, len(a)).astype(np.float32)
    answers = Answers(empty_for=("groq", "openai"))
    assert mt.transcribe(a, {}, backend=answers) == []
    assert answers.asked == ["groq"]
    assert heard() == ["groq"]
