"""The clean-up prompt must ask for paragraphs at topic shifts, lists on an
enumeration, and never for a long ramble to stay one block (December 2026
audit: every long dictation came back as one paragraph because the prompt said
"DEFAULT TO ONE PARAGRAPH" and "if you are about to emit more than 3 paragraphs
merge"). The fixtures are the realistic dictations used by
scripts/format_cloud_check.py for the live check."""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PROMPT = (ROOT / "prompts" / "normal.txt").read_text(encoding="utf-8")
FIXTURES = json.loads((ROOT / "tests" / "fixtures" / "format_cloud_transcripts.json")
                      .read_text(encoding="utf-8"))


def test_prompt_no_longer_defaults_to_one_paragraph():
    assert "DEFAULT TO ONE PARAGRAPH" not in PROMPT
    assert "you have almost certainly over-split" not in PROMPT
    assert "BREAK AT TOPIC SHIFTS" in PROMPT
    assert "MUST be split" in PROMPT


def test_prompt_keeps_the_one_per_sentence_ban():
    assert "NEVER one paragraph per sentence" in PROMPT


def test_prompt_covers_spoken_ordinals_and_unpunctuated_item_runs():
    assert "the first one is" in PROMPT
    assert "with or without commas" in PROMPT
    assert "DICTATED REQUESTS AND PROMPTS" in PROMPT


def test_prompt_still_formats():
    # the template keeps its two slots
    PROMPT.format(transcript="x", dialect_instruction="y")


def test_fixture_set_is_realistic():
    assert len(FIXTURES) >= 30
    assert {f["kind"] for f in FIXTURES} >= {"ramble", "list", "email", "slack", "ai_prompt", "note"}
    assert len({f["id"] for f in FIXTURES}) == len(FIXTURES)
    assert all(len(f["raw"].split()) >= 30 for f in FIXTURES)
