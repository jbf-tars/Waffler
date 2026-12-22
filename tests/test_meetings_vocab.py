"""Meetings use the same Vocabulary as dictation: the "sounds like"
corrections and the words the notes writer is told of, but never a speech
prompt: the list made the model lose speech (transcribe.NO_HINT). An empty
Vocabulary changes nothing. Read through transcribe_whisper.load_vocab, so a
test can replace the list."""
import json
import sys
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

import local_stt  # noqa: E402
import transcribe_whisper as tw  # noqa: E402
from meetings import llm, transcribe as mt, vocab as mv  # noqa: E402

RATE = 16000


def _speech(seconds=6.0):
    t = np.arange(int(seconds * RATE)) / RATE
    gate = (np.sin(2 * np.pi * 0.8 * t) > -0.3).astype(np.float32)
    return (0.2 * np.sin(2 * np.pi * 220 * t) * gate).astype(np.float32)


@pytest.fixture
def words(monkeypatch):
    """The Vocabulary, through the loader dictation uses."""
    state = {"list": ["Copilot Studio", "agent", "Waffler"], "sounds": {}}
    monkeypatch.setattr(tw, "load_vocab", lambda: list(state["list"]))
    monkeypatch.setattr(tw, "load_sounds_like", lambda w=None: dict(state["sounds"]))
    return state


@pytest.fixture
def local(monkeypatch, _isolated_data_dir):
    monkeypatch.setenv("NATTER_NO_KEYRING", "1")
    seen = []
    reply = {"text": " We use co-filer studio."}

    def segments(audio, language=None, prompt=None, background=False):
        seen.append(prompt)
        return [{"start": 0.2, "end": 2.0, "text": reply["text"], "avg_logprob": -0.1}]
    monkeypatch.setattr(local_stt, "transcribe_segments", segments)
    (_isolated_data_dir / "settings.json").write_text(json.dumps({"transcription_mode": "local"}),
                                                      encoding="utf-8")
    return {"seen": seen, "reply": reply}


# ── transcription ────────────────────────────────────────────────────────────

def test_no_way_of_writing_a_meeting_down_is_sent_the_vocabulary(local, words):
    """As a prompt the list made the model answer real speech with nothing
    (21 Dec 2026: 10 of 36 chunks, against 4 without it)."""
    words["list"] = [f"Name{i:03d}" for i in range(200)]
    mt.transcribe(_speech(), {"language": "en"})
    assert local["seen"] == [None]


def test_empty_vocabulary_sends_no_prompt_and_changes_nothing(local, words):
    words["list"] = []
    segs = mt.transcribe(_speech(), {"language": "en"})
    assert local["seen"] == [None]  # the call is exactly as before
    assert segs[0]["text"] == "We use co-filer studio."


def test_empty_vocabulary_calls_providers_exactly_as_before(monkeypatch, words, _isolated_data_dir):
    words["list"] = []
    monkeypatch.setenv("NATTER_NO_KEYRING", "1")
    monkeypatch.setenv("GROQ_API_KEY", "gsk_test_not_a_real_key")
    calls = []

    def cloud(audio, api_key, base_url, model, language):      # no prompt argument at all
        calls.append(model)
        return [{"start": 0.0, "end": 1.0, "text": "Plain."}]
    monkeypatch.setattr(mt, "_call_openai_compatible", cloud)
    assert mt.transcribe(_speech(), {"language": "en"})[0]["text"] == "Plain."
    assert calls == ["whisper-large-v3"]


def _cloud_prompts(monkeypatch, provider_key):
    monkeypatch.setenv("NATTER_NO_KEYRING", "1")
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv(provider_key, "test_not_a_real_key")
    got = []

    def cloud(audio, api_key, base_url, model, language, prompt=""):
        got.append((model, prompt))
        return [{"start": 0.0, "end": 1.0, "text": "Hello there."}]
    monkeypatch.setattr(mt, "_call_openai_compatible", cloud)
    return got


def test_openai_and_groq_get_no_prompt(monkeypatch, words, _isolated_data_dir):
    monkeypatch.setenv("WAFFLER_WHISPER_PROMPT", "1")            # dictation's switch, not a meeting's
    heard_by = []
    for service in ("OPENAI", "GROQ"):
        got = _cloud_prompts(monkeypatch, f"{service}_API_KEY")
        mt.transcribe(_speech(), {"language": "en"})
        heard_by += got
    assert heard_by == [("whisper-1", ""), ("whisper-large-v3", "")]


def test_the_second_try_is_not_the_first_one_again(monkeypatch, words, _isolated_data_dir):
    """Speech answered with nothing is asked again with all of its audio, the
    silence too: the same request again would get the same answer."""
    monkeypatch.setenv("NATTER_NO_KEYRING", "1")
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "test_not_a_real_key")
    monkeypatch.setattr(mt, "_local_model_ready", lambda: False)
    monkeypatch.setattr(mt, "_heard_nothing", lambda raw, segs, audio: not segs)
    sent = []

    def cloud(audio, api_key, base_url, model, language):
        sent.append(len(audio))
        return [] if len(sent) == 1 else [{"start": 8.5, "end": 9.5, "text": "Now it has them."}]
    monkeypatch.setattr(mt, "_call_openai_compatible", cloud)
    audio = np.concatenate([_speech(3.0), np.zeros(RATE * 5, dtype=np.float32), _speech(3.0)])
    assert [s["text"] for s in mt.transcribe(audio, {"language": "en"})] == ["Now it has them."]
    assert len(sent) == 2 and sent[0] < sent[1] == len(audio)


def test_the_cloud_call_sends_the_prompt_to_the_provider(monkeypatch):
    sent = {}

    class Fake:
        def __init__(self, **k):
            self.audio = type("A", (), {"transcriptions": type("T", (), {"create": staticmethod(
                lambda **kw: sent.update(kw) or {"segments": []})})()})()
    import openai
    monkeypatch.setattr(openai, "OpenAI", Fake)
    mt._call_openai_compatible(_speech(1), "k", None, "whisper-1", "en", "A, B")
    assert sent["prompt"] == "A, B"
    sent.clear()
    mt._call_openai_compatible(_speech(1), "k", None, "whisper-1", "en")
    assert "prompt" not in sent


def test_plus_is_sent_no_words(monkeypatch, words):
    asked = []

    class Acct:
        FAILED = "x"

        @staticmethod
        def transcribe(flac, **kw):
            asked.append(kw)
            return {"ok": True, "segments": [{"start_s": 0.0, "end_s": 1.0, "text": "Hi there."}]}
    monkeypatch.setattr(mt, "_account", lambda: Acct)
    monkeypatch.setattr(mt, "uses_plus", lambda: True)
    monkeypatch.setattr(mt, "fallback_way", lambda s=None: "")
    mt.transcribe(_speech(), {"language": "en"})
    assert len(asked) == 1 and "words" not in asked[0]


# ── corrections ──────────────────────────────────────────────────────────────

def test_sounds_like_corrections_apply_to_new_lines(local, words):
    words["sounds"] = {"Copilot Studio": ["co-filer studio"], "agent": ["Asian"]}
    local["reply"]["text"] = " We built an Asian in co-filer studio."
    segs = mt.transcribe(_speech(), {"language": "en"})
    assert segs[0]["text"] == tw.apply_vocab_corrections(
        "We built an Asian in co-filer studio.", words["list"], words["sounds"])[0]
    assert "Copilot Studio" in segs[0]["text"]


def test_everyday_words_are_left_exactly_as_dictation_leaves_them(local, words):
    words["list"] = ["Nour", "Morta"]
    text = "I really appreciate your time and your help."
    local["reply"]["text"] = " " + text
    segs = mt.transcribe(_speech(), {"language": "en"})
    assert segs[0]["text"] == tw.apply_vocab_corrections(text, words["list"], {})[0] == text


def test_empty_vocabulary_leaves_lines_untouched(local, words):
    words["list"] = []
    words["sounds"] = {"Copilot Studio": ["co-filer studio"]}
    assert mt.transcribe(_speech(), {"language": "en"})[0]["text"] == "We use co-filer studio."


def test_a_line_the_person_corrected_always_wins():
    segs = [{"text": "co-filer studio", "edited_at": "2026-12-01T10:00:00Z"},
            {"text": "co-filer studio", "edited_at": ""}]
    import transcribe_whisper
    orig = transcribe_whisper.load_sounds_like
    transcribe_whisper.load_sounds_like = lambda w=None: {"Copilot Studio": ["co-filer studio"]}
    try:
        out = mv.correct(segs, ["Copilot Studio"])
    finally:
        transcribe_whisper.load_sounds_like = orig
    assert out[0]["text"] == "co-filer studio" and out[1]["text"] == "Copilot Studio"


# ── the writers ──────────────────────────────────────────────────────────────

def test_writer_note_is_short_ranked_and_never_invents(words, monkeypatch):
    note = mv.writer_note("The agent in Copilot Studio, then Waffler.")
    # "agent" is an everyday word: a writer is never told it (test_vocab_everyday_lookalike.py).
    assert "Copilot Studio, Waffler" in note and "agent" not in note.split(".")[0]
    assert "sounds like" in note and "never add" in note
    words["list"] = [f"Name{i:03d}" for i in range(300)]
    note = mv.writer_note(" ".join(words["list"]))
    assert note.count("Name0") <= mv.NOTES_MAX_ENTRIES and len(note) < 1000


def test_empty_vocabulary_writer_prompts_are_byte_identical(words):
    words["list"] = []
    assert mv.writer_note("Waffler") == ""
    seen = []
    llm_backend = lambda system, messages, **k: seen.append(system) or "Title\n\nNotes"  # noqa: E731
    llm.write_notes("Me: hi", "", "tpl", {}, backend=llm_backend)
    llm.ask("q?", "ctx", [], {}, backend=llm_backend)
    assert seen[0] == llm.notes_system("custom") and seen[1] == llm.ASK_SYSTEM


def test_notes_and_ask_are_told_the_vocabulary(words):
    seen = []
    backend = lambda system, messages, **k: seen.append(system) or "Title\n\nNotes"  # noqa: E731
    llm.write_notes("Me: we moved to copilot studios", "", "tpl", {}, backend=backend)
    llm.ask("What about the co pilot studio?", "ctx", [], {}, backend=backend)
    told = mv.writer_note("copilot studio")
    assert "Copilot Studio" in told and "Waffler" not in told          # only what the material gives a reason for
    assert seen == [llm.notes_system("custom") + told, llm.ASK_SYSTEM + told]


# A two-second recording with three short lines in it came back with a heading for eighteen words of
# the list and eighteen next steps ("use Kubernetes"): 16 Dec 2026. The iPhone's VocabularyHeardTests
# has the same words and the same cases.
LISTED = ["AnyDesk", "RustDesk", "Tailscale", "Kubernetes", "Fargate", "pywebview", "SharePoint", "Waffler", "Grafana",
          "Wispr Flow", "Sonnet", "Jira", "Harland Wolff", "MLX", "Zapier", "Figma", "Haiku", "Opus"]


def test_a_writer_never_sees_words_nobody_said(words):
    words["list"] = LISTED
    seen = []
    said = "Me: It's not recording.\nMe: But you can record.\nMe: It's not the same."
    llm.write_notes(said, "", "tpl", {}, backend=lambda system, messages, **k: seen.append(system + str(messages)) or "T\n\n- x")
    assert not [w for w in LISTED if w in seen[0]]
    llm.write_notes(said, "ask about Fargate", "tpl", {}, backend=lambda system, messages, **k: seen.append(system) or "T\n\n- x")
    assert [w for w in LISTED if w in seen[1]] == ["Fargate"]          # typed counts as said


@pytest.mark.parametrize("word, said", [
    ("Tailscale", "we use tail scale here"), ("Kubernetes", "put it on cooper netties"), ("Fargate", "run it on far gate"),
    ("Waffler", "I use woffler daily"), ("Waffler", "the waffle app"), ("Wispr Flow", "I tried whisper flow"),
    ("Harland Wolff", "for har land wolf"), ("Figma", "the fig ma file"), ("Grafana", "open graph anna"), ("MLX", "with M L X"),
    ("RustDesk", "a rusty desk"), ("pywebview", "a pie web view"), ("Siobhán", "and Siobhan said"), ("Opus", "OPUS's best"),
    ("Łukasz", "with Łukasz"), ("東京", "東京 で"), ("GPT-4o", "in GPT 4o")])
def test_a_word_is_known_by_how_it_was_heard(word, said):
    assert mv.heard([word], said) == [word]


@pytest.mark.parametrize("said", ["", "Okay, see you on Monday then.", "The invoice went out this morning and she paid it."])
def test_a_word_nothing_sounds_like_is_not(said):
    assert mv.heard(LISTED, said) == []
