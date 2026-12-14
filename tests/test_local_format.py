"""Paragraphs for a long dictation tidied by the model on this computer
(src/local_format.py), the longer budget it is given on a slow processor, and
what survives from the model's answer to the paste. The model is a stub."""
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import local_format  # noqa: E402
import local_llm  # noqa: E402
import pipeline_watchdog as pw  # noqa: E402
import style_openai  # noqa: E402
from style_openai import OpenAIStyler  # noqa: E402

S = ["I spent most of the morning going through the onboarding flow again.",
     "The first screen asks for far too much before anybody has seen the product.",
     "I think we should cut the form down to an email address and nothing else.",
     "Everything else can wait until they have actually used it for a day.",
     "That alone should lift the number of people who get past the first step.",
     "Anyway, the other thing is the pricing page, which is still a mess.",
     "Nobody can tell what the free plan includes and what it leaves out.",
     "I would like a simple table with three columns and no footnotes at all.",
     "Finally, we need to decide who owns the weekly report.",
     "Dave has offered but he is already stretched across two other projects.",
     "Maybe Priya could take it on if we take the release notes off her plate."]
LONG = " ".join(S)


def words(t):
    return re.findall(r"\S+", t)


def test_a_long_block_gets_paragraphs_and_not_one_word_changes():
    out = local_format.paragraphise(LONG)
    paras = out.split("\n\n")
    assert 2 <= len(paras) <= 4
    assert words(out) == words(LONG), "only whitespace between sentences may change"
    for p in paras:
        assert len(re.findall(r"[.!?](?:\s|$)", p)) >= 2, "never one sentence on its own"
    assert paras[1].startswith("Anyway") or paras[2].startswith("Anyway") or "Anyway" in out


def test_a_marker_that_is_only_how_people_speak_is_not_a_break():
    text = " ".join(f"So {s[0].lower() + s[1:]}" for s in S[:5]) + " " + " ".join(S[6:9])
    out = local_format.paragraphise(text)
    assert words(out) == words(text)
    assert all(len(p.split()) >= 25 for p in out.split("\n\n"))


@pytest.mark.parametrize("text", [
    "Short take. Two sentences only.",
    "- one\n- two\n- three " + LONG,
    "Hi Sam,\n" + LONG,                       # already has a line break: the model's layout stands
    "1. " + LONG,
    "",
])
def test_short_structured_or_odd_text_is_left_exactly_as_it_is(text):
    assert local_format.paragraphise(text) == text


def test_an_email_keeps_its_greeting_and_sign_off_and_only_the_body_is_split():
    mail = "Hi Sam,\n\n" + LONG + "\n\nThanks,\nJames"
    out = local_format.paragraphise(mail)
    assert out.startswith("Hi Sam,\n\n") and out.endswith("\n\nThanks,\nJames")
    assert out.count("\n\n") >= 3


def test_abbreviations_and_decimals_do_not_end_a_sentence():
    text = ("Dr. Patel said the rate is 3.5 percent, e.g. much higher than last year. " * 3
            + "We should plan for that. " * 2 + "It matters a great deal to the budget we set. " * 4
            + "I will send the numbers on Monday afternoon. " * 2)
    out = local_format.paragraphise(text.strip())
    assert "Dr.\n\n" not in out and "e.g.\n\n" not in out and "3.\n\n" not in out


# ── through the styler ───────────────────────────────────────────────────────

class FakeLocal:
    def __init__(self, text):
        self.text, self.calls = text, []

    def __call__(self, system, messages, **kw):
        self.calls.append(kw)
        return {"text": self.text, "input_tokens": 5700, "output_tokens": 300, "finish_reason": "stop"}


@pytest.fixture
def here(monkeypatch):
    for name in ("GROQ_API_KEY", "OPENAI_API_KEY", "CEREBRAS_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(local_llm, "is_available", lambda: True)
    monkeypatch.setattr(local_llm, "is_ready", lambda: True)
    fake = FakeLocal(LONG)
    monkeypatch.setattr(local_llm, "chat", fake)
    return fake


def test_a_one_block_answer_from_the_model_here_reaches_the_paste_in_paragraphs(here):
    raw = "um " + LONG.lower().replace(".", "")
    styled, usage = OpenAIStyler().style(raw)
    assert usage["provider"] == "ondevice"
    assert "\n\n" in styled and words(styled) == words(LONG)


def test_a_long_dictation_gets_a_budget_that_a_slow_processor_can_meet(here):
    # 300 words used to get 17 s (the budget sized for a provider): a Windows
    # processor needs longer than that, and the take was pasted as said.
    assert style_openai._style_deadline_for(300) < 20
    assert style_openai._local_style_deadline_for(300) >= 50
    assert style_openai._local_style_deadline_for(5) >= style_openai._STYLE_DEADLINE_FLOOR_S
    assert style_openai._local_style_deadline_for(100000) == style_openai._LOCAL_DEADLINE_CAP_S
    OpenAIStyler().style("um " + " ".join(["word"] * 300))
    assert here.calls and here.calls[0]["deadline"] is not None


def test_the_watchdog_backstop_is_above_what_the_model_may_take():
    assert pw.style_deadline_s(False) == pw.STYLE_DEADLINE_S
    assert pw.style_deadline_s(True) > style_openai._LOCAL_DEADLINE_CAP_S
    run = pw.DictationRun("x")
    assert run.stage_limit(pw.STYLING) == pw.STYLE_DEADLINE_S
    run.local_llm = True
    assert run.stage_limit(pw.STYLING) == pw.STYLE_DEADLINE_LOCAL_S
