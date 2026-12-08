"""A Vocabulary word said exactly like an everyday word is kept out of the speech hint.

From the accuracy benchmark on real speech (December 2026,
reports/accuracy.md): with the Vocabulary set, the everyday word "zero" was
typed as the name "Xero" in 7 of the 8 dictation conditions that had a
Vocabulary, and never without one. "Xero" is said "zero"; told the name as a
hint, the model wrote the name for the word. everyday_lookalike did not see it
(it only knew a changed first letter among the most common words).

Now a one-word entry whose first letters are said as other letters ("X" as
"Z", "K" as "C", "Ph" as "F", "Kn" as "N", "Wr" as "R", ...) and so sounds like
an everyday word is a look-alike: writing models are not told it
(llm_safe_vocab), and the dictation's speech hint leaves it out too. The other
look-alikes ("Nour", "Will") stay in the hint of the model on this computer, as
decided in 1004b4a (the benchmark saw "our" and "coffee" always stay).
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import transcribe_whisper as tw  # noqa: E402


def test_xero_is_said_like_zero():
    assert tw.sounds_like_everyday("Xero") == "zero"
    assert tw.everyday_lookalike("Xero") == "zero"


def test_other_letters_said_as_others():
    assert tw.sounds_like_everyday("Kool") == "cool"
    assert tw.sounds_like_everyday("Phat") == "fat"
    assert tw.sounds_like_everyday("Knight") == "night"
    assert tw.sounds_like_everyday("Wrap") == ""          # "rap": "wrap" is itself everyday
    assert tw.everyday_lookalike("Wrap") == "wrap"


def test_names_that_sound_like_no_everyday_word_are_left_alone():
    for name in ("Zainab", "Kofi", "Xavier", "Tomasz", "Kate", "COBieQC", "Zebra"):
        assert tw.sounds_like_everyday(name) == "", name


def test_only_single_words_are_judged_this_way():
    assert tw.sounds_like_everyday("Xero Accounting") == ""
    assert tw.sounds_like_everyday("") == "" and tw.sounds_like_everyday(None) == ""


def test_writers_are_not_told_it():
    assert tw.llm_safe_vocab(["Xero", "Zainab"]) == ["Zainab"]


def test_the_speech_hint_leaves_out_only_the_sound_alikes():
    assert tw.speech_safe_vocab(["Xero", "Nour", "Will", "Zainab", "Kool"]) == ["Nour", "Will", "Zainab"]


def test_the_model_on_this_computer_is_not_told_xero(monkeypatch):
    seen = {}

    def transcribe(audio, language=None, prompt=None):
        seen["prompt"] = prompt
        return "the balance should be zero"
    monkeypatch.setattr(tw._local_stt, "transcribe", transcribe)
    monkeypatch.setattr(tw, "load_vocab", lambda: ["Xero", "Nour", "Zainab"])
    monkeypatch.setattr(tw, "load_settings", lambda: {})
    t = object.__new__(tw.WhisperTranscriber)
    t._transcribe_local(b"RIFF....WAVE")
    told = [w.strip() for w in seen["prompt"].split(",")]
    assert "Xero" not in told and "Nour" in told and "Zainab" in told


def test_groq_with_the_owners_prompt_switch_is_not_told_xero(monkeypatch):
    sent = {}

    class Client:
        def __init__(self):
            self.audio = self
            self.transcriptions = self

        def create(self, **kw):
            sent.update(kw)
            return "the balance should be zero" if kw["response_format"] == "text" else \
                type("R", (), {"text": "the balance should be zero", "segments": None})()
    monkeypatch.setenv("WAFFLER_WHISPER_PROMPT", "1")
    monkeypatch.setattr(tw, "load_vocab", lambda: ["Xero", "Zainab"])
    monkeypatch.setattr(tw, "load_settings", lambda: {})
    t = object.__new__(tw.WhisperTranscriber)
    t._groq_client = Client()
    t._transcribe_groq(b"RIFF....WAVE")
    assert "Xero" not in sent["prompt"] and "Zainab" in sent["prompt"]
