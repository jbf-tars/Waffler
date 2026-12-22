"""A long take that came back as only a sign-off or a subtitle credit.

21 November 2026: 15.6 s of speech was pasted as "Subtitles by the Amara.org
community". The other provider was asked, and whatever it heard was refused
because it shared no words with the credit. An invented line is no evidence
of what was said: another provider's words replace it, and when nobody hears
any the take is kept (no words, a clear voice: a Not sent card), not pasted.
"""
import os
import sys

import numpy as np
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.dirname(__file__))
import transcribe_whisper as tw  # noqa: E402
import unsent as _unsent  # noqa: E402
from test_dictation_invented_lines import _quiet_room, _voice, _wav_of  # noqa: E402

REAL = "Please book the survey for Monday and send the drawings to the builder so he can price it."
INVENTED = ["Subtitles by the Amara.org community", "Thank you for watching!", "Thank you.", "you", "Bye.",
            "Teksting av Nicolai Winther", "Sous-titres réalisés par la communauté d'Amara.org"]


def _take(voice_s=15.0):
    return _wav_of(np.concatenate([_quiet_room(0.5), _voice(voice_s), _quiet_room(0.5)]))


@pytest.fixture
def ask(monkeypatch):
    monkeypatch.setattr(tw, "load_vocab", lambda: [])

    def run(first, second, take=None, backend="groq"):
        class T(tw.WhisperTranscriber):
            def __init__(self):
                self._backend, self.asked = backend, []

            def _refresh_backend(self):
                pass

            def _dispatch_one(self, audio, exclude=None):
                self.asked.append(exclude)
                self._last_cloud_provider = "openai" if exclude else "groq"
                return second if exclude else first

        t = T()
        return t, t.transcribe_sync(take or _take())
    return run


@pytest.mark.parametrize("first", INVENTED)
def test_the_other_providers_words_replace_an_invented_line(ask, first):
    t, out = ask(first, REAL)
    assert out == REAL
    assert t.asked == [None, "groq"] and t.last_retry_rejected is False


@pytest.mark.parametrize("first", INVENTED)
@pytest.mark.parametrize("second", ["", "Thank you.", "Subtitles by the Amara.org community"])
def test_when_nobody_hears_words_nothing_is_pasted_and_the_take_is_kept(ask, first, second):
    t, out = ask(first, second)
    assert out == "" and t.last_asr_filtered is True
    assert t.last_voiced_seconds >= _unsent.NO_WORDS_MIN_VOICED_S       # app.py keeps such a take


def test_segments_that_cover_the_voice_do_not_vouch_for_an_invented_line(ask):
    """Whisper gives the invented line the times of the speech it replaced."""
    heard = tw._Heard("Thank you.")
    heard.spans = [(0.0, 17.0)]
    t, out = ask(heard, REAL)
    assert out == REAL


def test_the_model_on_this_computer_is_judged_the_same(ask):
    t, out = ask("Subtitles by the Amara.org community", REAL, backend=tw.BACKEND_LOCAL)
    assert out == "" and t.asked == [None]


@pytest.mark.parametrize("text", ["Thank you.", "Thanks for watching!", "Bye."])
def test_a_sign_off_said_in_the_time_it_takes_stays(ask, text):
    t, out = ask(text, REAL, take=_take(2.0))
    assert out == text and t.asked == [None]


@pytest.mark.parametrize("text", ["Thank you.", "Bye."])
def test_a_sign_off_in_a_long_take_with_little_voice_stays(ask, text):
    """The key held in a room with a fan: the loose measure counts the fan."""
    fan = np.concatenate([_quiet_room(0.5), _quiet_room(14.0, dbfs=-48.0), _voice(1.2), _quiet_room(0.5)])
    t, out = ask(text, text, take=_wav_of(fan))
    assert out == text


def test_a_real_answer_is_still_never_swapped_for_different_words(ask):
    t, out = ask("Do not send it.", REAL)
    assert out == "Do not send it." and t.last_retry_rejected is True


@pytest.mark.parametrize("text", [
    "Subtitles by the end of the week please, and tell the team that the second episode still has none of them.",
    "Thank you for letting me know about the survey, I will call them back on Monday and sort it all out."])
def test_a_dictation_about_subtitles_or_with_thanks_in_it_stays(ask, text):
    t, out = ask(text, REAL, take=_take(9.0))
    assert out == text
