"""No writing model is told a Vocabulary word that is, or sounds like, an everyday word.

1004b4a (December 2026) kept such words ("Nour" is "our" with one letter added;
"Will", "Mark", "Rob", "May" are everyday words) out of what Waffler Plus's
clean-up and the meeting notes writer are told, after "our" was pasted as
"Nour". It left the speech-to-text hint alone, on the evidence that the model
on this computer (whisper.cpp / faster-whisper, a speech model with a small
text decoder) never turned "our" into the name and that the hint helped a
spoken "Nour" be heard.

The dictation audit (December 2026) checked every path a dictation's words
can take. One more reaches a writing model: OpenAI's speech to text is
gpt-transcribe, the successor to gpt-4o-mini-transcribe, a GPT language model
that reads the prompt as text to follow. It was sent the whole list. It now
gets the list without the everyday look-alikes, as Plus does. The paths after
speech to text never see the list: the clean-up is sent no vocabulary at all,
and the matcher on this computer never changes an everyday word.

Groq's whisper-large-v3 is sent no prompt (it derailed on one, v3.14.97), and
the model on this computer keeps the whole list, as 1004b4a decided.

No network, no keys.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import transcribe_whisper as tw  # noqa: E402

VOCAB = ["Zebra", "Nour", "Will", "quartz", "Mark", "COBieQC"]


class _Audio:
    def __init__(self):
        self.calls = []
        self.transcriptions = self

    def create(self, **kw):
        self.calls.append({k: v for k, v in kw.items() if k != "file"})
        return "hello there"


class _Client:
    def __init__(self):
        self.audio = _Audio()


@pytest.fixture
def vocab(monkeypatch):
    monkeypatch.setattr(tw, "load_vocab", lambda: list(VOCAB))
    monkeypatch.setattr(tw, "load_settings", lambda: {"language": "en"})
    monkeypatch.setattr(tw, "_vocab_usage_source", None)
    return VOCAB


def test_openai_speech_to_text_is_not_told_the_everyday_look_alikes(vocab):
    t = object.__new__(tw.WhisperTranscriber)
    t.model, t.client = "gpt-transcribe", _Client()
    t._transcribe_api(b"RIFF....WAVE")
    [sent] = t.client.audio.calls
    told = [w.strip() for w in sent["prompt"].split(",")]
    assert "Zebra" in told and "quartz" in told and "COBieQC" in told
    assert "Nour" not in told and "Will" not in told and "Mark" not in told


def test_a_list_of_only_look_alikes_sends_no_prompt(monkeypatch):
    monkeypatch.setattr(tw, "load_vocab", lambda: ["Nour", "Will"])
    monkeypatch.setattr(tw, "load_settings", lambda: {})
    t = object.__new__(tw.WhisperTranscriber)
    t.model, t.client = "gpt-transcribe", _Client()
    t._prompt_sent = False
    t._transcribe_api(b"RIFF....WAVE")
    [sent] = t.client.audio.calls
    assert "prompt" not in sent and t._prompt_sent is False


def test_the_model_on_this_computer_keeps_the_whole_list(vocab, monkeypatch):
    """1004b4a's decision, pinned: the speech model here is not a writer."""
    seen = {}

    def transcribe(audio, language=None, prompt=None):
        seen["prompt"] = prompt
        return "hello"
    monkeypatch.setattr(tw._local_stt, "transcribe", transcribe)
    t = object.__new__(tw.WhisperTranscriber)
    t._transcribe_local(b"RIFF....WAVE")
    assert "Nour" in seen["prompt"] and "Will" in seen["prompt"]


def test_plus_and_the_clean_up_are_covered_too():
    """Plus is told llm_safe_vocab (tests/test_plus_dictation.py); the clean-up
    is told no vocabulary at all (style_openai.style)."""
    src = (os.path.join(os.path.dirname(__file__), "..", "src", "transcribe_whisper.py"))
    text = open(src, encoding="utf-8").read()
    plus = text[text.index("    def _transcribe_plus("):text.index("    def _call_with_transient_retries(")]
    assert "words=llm_safe_vocab(load_vocab())" in plus
    style = open(os.path.join(os.path.dirname(__file__), "..", "src", "style_openai.py"),
                 encoding="utf-8").read()
    body = style[style.index("    def style(self, transcript"):style.index("    def _current_call(")]
    assert "load_vocab" not in body
