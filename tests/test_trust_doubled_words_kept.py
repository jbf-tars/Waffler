"""The light tidy-up only takes out a stutter, never a word said twice on purpose.

Found in the dictation audit (December 2026). _basic_clean, which every take
of up to ten words goes through instead of the clean-up model (and every take
the model fails or the guards refuse), collapsed ANY word said twice in a row:
"npm install dash dash save dev" lost a "dash", "bye bye" became "bye", "I had
had enough" became "I had enough", "very very good" lost its emphasis, and
"testing testing one two three" lost a "testing". A stutter is a short
function word caught on ("I I think", "the the report", "we we need"); only
those are collapsed now, and "had had" and "that that", which English uses
twice on purpose, are left alone.

No network, no keys.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from style_openai import OpenAIStyler  # noqa: E402

S = object.__new__(OpenAIStyler)


@pytest.mark.parametrize("raw, wanted", [
    ("I I think we we should go", "I think we should go"),
    ("the the report is late", "the report is late"),
    ("can you you send it to to me", "can you send it to me"),
    ("and and then it it broke", "and then it broke"),
])
def test_a_stutter_is_still_taken_out(raw, wanted):
    assert S._basic_clean(raw, language="en") == wanted


@pytest.mark.parametrize("text", [
    "run npm install dash dash save dev",
    "bye bye",
    "I had had enough of it",
    "I think that that is right",
    "that was very very good",
    "testing testing one two three",
    "no no no not that one",
    "it was so so to be honest",
    "we flew to Bora Bora",
])
def test_a_word_said_twice_on_purpose_stays(text):
    assert S._basic_clean(text, language="en") == text
