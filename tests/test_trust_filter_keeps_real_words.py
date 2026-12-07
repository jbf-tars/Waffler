"""The speech filter must not delete words the person said.

Two ways it did, found in the dictation audit (December 2026), both silent:

1. A closing "Thank you." or "Thanks." after a full stop was taken off EVERY
   dictation, whatever the audio said: "Please send me the report by Friday.
   Thank you." was pasted as "Please send me the report by Friday." The rule
   predates the audio evidence 3.16.3 added (Groq's segments with a voice
   under the thanks, and the measured silent end of the take), and it never
   asked either. An invented thanks is written over the silent end of a take;
   one with a voice under it, or at the end of a take that ended on speech,
   was said. It now goes only on evidence of a silent end, as the join
   artefact rule already does.

2. A short reply ("OK.", "Thank you.", "Yes, thank you.", "Love you.") said in
   a take of a second or so came back as nothing, and the person was told
   "We couldn't hear you". The loose speech measure cannot reach 1.5 s on a
   take that short, so the take counted as near silence and the stock-phrase
   rules blanked it, although the strict measure (_voiced_seconds) showed a
   clear voice for the whole word. The strict measure now vouches for it, as
   it already did on longer takes.

Room noise that came back as "Thank you." (the 27 October take) is still
nothing, and a lone "you" over a short sound still goes.

Synthetic audio and fake providers: no network, no keys.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.dirname(__file__))

import transcribe_whisper as tw  # noqa: E402
from transcribe_whisper import _strip_hallucinations  # noqa: E402
import test_join_artefact as j  # noqa: E402  (its synthetic speech, noise and transcriber)


CLOSINGS = [
    "Please send me the report by Friday. Thank you.",
    "Can you check this for me? Thanks.",
    "Great work today. Thank you!",
    "I've attached the slides for tomorrow. Thank you.",
]


# ── 1. a closing thanks that was said ───────────────────────────────────────

@pytest.mark.parametrize("text", CLOSINGS)
def test_a_said_closing_thanks_is_kept(text):
    assert _strip_hallucinations(text, speech_seconds=12.0, voiced_seconds=5.0,
                                 end_said=True) == text


@pytest.mark.parametrize("text", CLOSINGS)
def test_without_evidence_the_old_rule_is_unchanged(text):
    """Callers that pass no evidence (the meetings engine, pieces of a long
    take read by OpenAI) get exactly what they got before."""
    assert _strip_hallucinations(text, speech_seconds=12.0) != text


def test_said_does_not_protect_the_channel_outros_or_list_completions():
    """Only a thanks (or a bare "you") is vouched for by a voiced ending. A
    decoder that derailed into a list completion writes it over the very
    voice it replaced, and nobody dictates "Thanks for watching!"."""
    assert _strip_hallucinations("That is the plan. Thanks for watching!", speech_seconds=12.0,
                                 end_said=True) == "That is the plan."
    assert _strip_hallucinations("Send it to Karin. And the rest of the team.", speech_seconds=12.0,
                                 end_said=True) == "Send it to Karin."


@pytest.mark.parametrize("text", CLOSINGS)
def test_groq_heard_the_thanks_said_so_it_is_pasted(monkeypatch, text):
    """Groq's segments showed a voice under the thanks (end_verified): it was
    said, and the transcriber keeps it."""
    heard = tw._Heard(text)
    heard.end_verified = True
    t = j._transcriber(monkeypatch, heard)
    assert t.transcribe_sync(j._wav(*j.SILENT_END)) == text


@pytest.mark.parametrize("text", CLOSINGS)
def test_a_take_that_ended_on_speech_keeps_its_thanks(monkeypatch, text):
    """No segments (OpenAI, the model on this computer), but the take ended
    on the voice: nothing was invented over a silent end."""
    t = j._transcriber(monkeypatch, text)
    assert t.transcribe_sync(j._wav(*j.NO_SILENT_END)) == text


def test_an_unverified_thanks_after_a_silent_end_still_goes(monkeypatch):
    """The invented ending this rule exists for: a thanks with no segment to
    vouch for it, after a second of silence at the end of the take."""
    t = j._transcriber(monkeypatch, CLOSINGS[0])
    assert t.transcribe_sync(j._wav(*j.SILENT_END)) == "Please send me the report by Friday."
    assert t.last_asr_response == CLOSINGS[0]          # the provider's words stay recoverable
    assert t.last_asr_filtered is True


def test_a_long_take_keeps_a_thanks_groq_verified_in_its_last_piece(monkeypatch):
    """A take sent in pieces: the piece's own filter used to take the thanks
    off before the take's filter could see the evidence."""
    text = "So that is everything for the quarterly review. Thank you."
    heard = tw._Heard(text)
    heard.end_verified = True
    t = j._transcriber(monkeypatch, heard)
    out = t._dispatch_pieces([j._wav(*j.NO_SILENT_END)])
    assert str(out) == text
    assert out.end_verified is True


# ── 2. a short reply ────────────────────────────────────────────────────────

SHORT_REPLIES = ["OK.", "Okay.", "Thank you.", "Thanks.", "Yeah.", "Bye.",
                 "Yes, thank you.", "OK, thanks.", "Great, thank you!", "Sounds good, thanks.",
                 "No thank you.", "Love you.", "See you."]


def _short_take(seconds=0.6):
    """About a second in all: a quick reply, with a clear voice for most of it."""
    return j._wav(j._noise(0.25, -70, 4), j._speech(seconds, -30), j._noise(0.25, -70, 6),
                  floor_db=None)


@pytest.mark.parametrize("text", SHORT_REPLIES)
def test_a_short_reply_that_was_said_is_pasted(monkeypatch, text):
    t = j._transcriber(monkeypatch, text)
    take = _short_take()
    assert tw._voiced_seconds(take) >= tw._MIN_VOICED_S      # a clear voice...
    assert t.transcribe_sync(take) == text
    assert t.last_speech_seconds < tw._NEAR_SILENCE_S         # ...in a take the loose measure calls short


@pytest.mark.parametrize("text", ["Thank you.", "Yes, thank you.", "OK."])
def test_the_strict_measure_vouches_for_a_short_take(text):
    assert _strip_hallucinations(text, speech_seconds=1.1, voiced_seconds=0.6) == text


@pytest.mark.parametrize("text", ["Thank you.", "Yes, thank you.", "Thanks."])
def test_with_no_voice_beyond_doubt_a_short_take_is_still_near_silence(text):
    assert _strip_hallucinations(text, speech_seconds=1.1, voiced_seconds=0.1) == ""
    assert _strip_hallucinations(text, speech_seconds=1.1) == ""       # no strict measure: as before


def test_room_noise_that_came_back_as_thank_you_is_still_nothing(monkeypatch):
    """The 27 October take: 2.1 s of room noise, no voice beyond doubt."""
    t = j._transcriber(monkeypatch, "Thank you.")
    assert t.transcribe_sync(j._wav(j._noise(2.1, -62, 4), floor_db=None)) == ""


@pytest.mark.parametrize("text", ["you", "Um.", "Thanks for watching!", "Subtitles by the Amara.org community"])
def test_noise_words_and_channel_outros_on_a_short_take_still_go(monkeypatch, text):
    """A lone "you" or a filler is Whisper's word for a short sound, and
    nobody dictates a channel outro: a voice under them does not keep them."""
    t = j._transcriber(monkeypatch, text)
    assert t.transcribe_sync(_short_take()) == ""
