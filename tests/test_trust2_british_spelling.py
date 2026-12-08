"""British spelling, when it is the person's choice, also where no AI clean-up ran.

From the accuracy benchmark on real speech (December 2026): Spelling (Settings)
was applied only by the AI clean-up (style_openai._dialect_instruction). With
the model on this computer and the clean-up off, every UK word in the
dictations came back American ("organize", "color", "center", "neighbors").
Now, with Spelling set to British and the language English, the words that
went in without the AI clean-up (clean-up off, no key, or the clean-up
failed) get British spelling from a plain word list (src/spelling.py), kept
small and unambiguous: "program", "license", "meter", "check", "tire" and the
like are left alone, and so is anything that looks like code.
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

import _pipeline_harness as H  # noqa: E402
import spelling  # noqa: E402
from _pipeline_harness import history, make_pipeline, run_process  # noqa: E402

UK = {"dialect": "en-GB", "language": "en"}
SAID = ("We need to organize the program for the open day, finalize the color scheme for "
        "the visitor center, and apologize to the neighbors.")
BRITISH = ("We need to organise the program for the open day, finalise the colour scheme for "
           "the visitor centre, and apologise to the neighbours.")


def test_the_benchmark_sentence_comes_out_british():
    assert spelling.british(SAID) == BRITISH


def test_capitals_are_kept():
    assert spelling.british("Color. COLOR. color.") == "Colour. COLOUR. colour."


def test_ambiguous_words_are_left_alone():
    text = "Check the program license, the parking meter, the tire size and the draft."
    assert spelling.british(text) == text


def test_code_and_addresses_are_left_alone():
    for text in ("background-color: red", "set color.red", "#color", "set_color(x)",
                 "colorful_theme", "https://example.com/color", "color@example.com",
                 "theme.colorize()"):
        assert spelling.british(text) == text, text


def test_only_british_english_is_asked_for():
    assert spelling.wanted(UK)
    assert not spelling.wanted({"dialect": "en-US", "language": "en"})
    assert not spelling.wanted({"dialect": "auto", "language": "en"})
    assert not spelling.wanted({"dialect": "en-GB", "language": "fr"})
    assert spelling.apply(SAID, {"dialect": "auto"}) == SAID
    assert spelling.apply(SAID, UK) == BRITISH


# ── in the pipeline ─────────────────────────────────────────────────────────

def _pipe(tmp_path, settings, **kw):
    (tmp_path / "settings.json").write_text(json.dumps(settings))
    return make_pipeline(tmp_path, transcriber=H.FakeTranscriber(SAID.lower()), **kw)


def test_with_the_clean_up_off_a_british_person_gets_british_spelling(tmp_path):
    p = _pipe(tmp_path, dict(UK, cleanup="off"))
    run_process(p).join(5)
    assert p.clipboard.pastes == [BRITISH.lower()]


def test_with_no_clean_up_and_no_british_choice_nothing_changes(tmp_path):
    p = _pipe(tmp_path, {"cleanup": "off", "dialect": "auto"})
    run_process(p).join(5)
    assert p.clipboard.pastes == [SAID.lower()]


def test_when_the_clean_up_fails_the_words_as_said_are_british_too(tmp_path):
    p = _pipe(tmp_path, UK, styler=H.FakeStyler(error=RuntimeError("down")))
    run_process(p).join(5)
    assert "colour" in p.clipboard.pastes[0] and "organise" in p.clipboard.pastes[0]


def test_the_ai_clean_ups_own_words_are_left_to_it(tmp_path):
    class American(H.FakeStyler):
        def style(self, transcript, app_context=None):
            return "The color is fine.", {"input_tokens": 1, "output_tokens": 1,
                                          "api_used": True, "provider": "groq"}
    p = _pipe(tmp_path, UK, styler=American())
    run_process(p).join(5)
    assert p.clipboard.pastes == ["The color is fine."]
    assert history(p)[0]["styled"] == "The color is fine."
