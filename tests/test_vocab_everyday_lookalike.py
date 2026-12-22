"""A Vocabulary word that is, or sounds very like, an everyday word ("Nour"
and "our", "Will" and "will") must never turn the everyday word into the name.

Where that could still happen (Dec 2026, "our" pasted as "Nour"):

* Waffler Plus dictation sends the Vocabulary with the take, and the service's
  clean-up model is told "where a word was heard as something close to one of
  those, use that spelling" (natter/hosted.py DICTATION_PROMPT). "our" is one
  letter from "Nour": a model told that may well write the name. Nothing on this
  computer checks what comes back from that step.
* The meeting notes writer, Ask and Plus writing are told the same of the list
  (meetings/vocab.writer_note).
* The matcher took two everyday words that spell a name exactly ("rob in" for
  Robin) without the everyday-word check the step before it has.

Now such words are left out of what any writing model is told, and the matcher
refuses that join. The speech-to-text hint still has them: tried with the local
speech model on spoken sentences full of "our", the hint never made it write
"Nour", and without it a spoken "Nour" came out as "No." (see the report).
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

import transcribe_whisper as tw  # noqa: E402
from meetings import vocab as mv  # noqa: E402


def test_names_that_are_or_sound_like_everyday_words_are_known():
    assert tw.everyday_lookalike("Nour") == "our"
    assert tw.everyday_lookalike("Will") == "will"
    assert tw.everyday_lookalike("Mark") == "mark"
    assert tw.everyday_lookalike("Rob") == "rob"
    assert tw.everyday_lookalike("May") == "may"
    assert tw.everyday_lookalike("  nour ") == "our"


def test_a_name_one_first_letter_from_a_very_common_word_is_known():
    # "your", "hour", "four", "tour": the words "Nour" was mistaken for.
    assert tw.everyday_lookalike("Hour") == "hour"
    assert tw.everyday_lookalike("Bour") == "our"
    assert tw.everyday_lookalike("Zour") == "our"
    assert tw.everyday_lookalike("Yhis") in ("his", "this")


def test_ordinary_names_and_terms_are_not():
    for word in ("Siobhán", "Waffler", "PostHog", "Ashkan", "Copilot Studio", "COBie", "GPT-4o",
                 "Sinéad", "Aidan", "Morta", "Groq", ""):
        assert tw.everyday_lookalike(word) == "", word
    assert tw.everyday_lookalike(None) == ""


def test_writing_models_are_never_told_such_words():
    words = ["Nour", "Siobhán", "Will", "Copilot Studio", "May", "Waffler"]
    assert tw.llm_safe_vocab(words) == ["Siobhán", "Copilot Studio", "Waffler"]
    assert tw.llm_safe_vocab([]) == [] and tw.llm_safe_vocab(None) == []


def test_the_notes_writer_is_not_told_them(monkeypatch):
    monkeypatch.setattr(tw, "load_vocab", lambda: ["Nour", "Copilot Studio", "Will"])
    note = mv.writer_note("Nour will use Copilot Studio")
    assert "Copilot Studio" in note
    assert "Nour" not in note and "Will" not in note


def test_the_notes_writer_says_nothing_when_only_such_words_are_listed(monkeypatch):
    monkeypatch.setattr(tw, "load_vocab", lambda: ["Nour", "Mark"])
    assert mv.writer_note("Nour and Mark") == ""


def test_the_speech_hint_still_has_them():
    # Kept on purpose: it helps the name be heard, and was not seen to cause harm.
    assert "Nour" in tw.vocab_prompt_hint(["Nour", "Siobhán"])


def test_the_matcher_never_joins_two_everyday_words_into_a_name():
    for text, entry in (("they rob in daylight", "Robin"), ("so i one day left", "Ione")):
        assert tw.apply_vocab_changes(text, [entry])[0] == text, (text, entry)


def test_a_split_name_is_still_joined():
    assert tw.apply_vocab_changes("pay with the club card", ["Clubcard"])[0] == "pay with the Clubcard"
    assert tw.apply_vocab_changes("ask nash can about it", ["Ashkan"])[0] == "ask Ashkan about it"


def test_the_name_is_kept_where_it_is_clearly_meant():
    assert tw.apply_vocab_changes("ask nour about our plan", ["Nour"])[0] == "ask Nour about our plan"
    assert tw.apply_vocab_changes("our team and your time", ["Nour"])[0] == "our team and your time"
