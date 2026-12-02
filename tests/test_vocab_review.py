"""The Vocabulary's "To review" list (src/vocab_review.py).

Questions gathered from corrections in the Journal and in meeting transcripts,
from the names given to speakers and attendees, and from doubts about words
already listed. Nothing is ever added, changed or removed without the person's
tap; a dismissed question never comes back; one question per word, five at a
time. Kept in the data folder (vocab_review.json), off the dictation path.
"""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import vocab_review as vr  # noqa: E402


@pytest.fixture
def folder(_isolated_data_dir):
    return _isolated_data_dir


def ids(view):
    return [i["id"] for i in view["items"]]


# ── corrections ──────────────────────────────────────────────────────────────

def test_a_journal_correction_becomes_a_question(folder):
    entry = {"text": "ask shivon about it", "styled": "Ask shivon about it."}
    vr.after_journal_edit(entry, "Ask Siobhan about it.", [], {})
    view = vr.view([], {})
    assert view["count"] == 1
    item = view["items"][0]
    assert item["kind"] == "add" and item["word"] == "Siobhan" and item["sounds_like"] == ["shivon"]
    assert item["source"] == "journal"


def test_a_meeting_line_correction_becomes_a_question(folder):
    vr.after_line_edit("We use grock every day.", "We use Groq every day.", [], {})
    item = vr.view([], {})["items"][0]
    assert item["word"] == "Groq" and item["sounds_like"] == ["grock"] and item["source"] == "meeting"


def test_everyday_rewrites_are_not_questions(folder):
    vr.after_line_edit("We meet on Tuesday at noon.", "We meet on Thursday at noon.", [], {})
    vr.after_line_edit("their plan is fine", "there plan is fine", [], {})
    assert vr.view([], {})["count"] == 0


def test_a_word_already_listed_is_not_asked_about(folder):
    vr.after_journal_edit({"text": "ask shivon", "styled": "Ask shivon."}, "Ask Siobhan.", [], {})
    assert vr.view(["Siobhan"], {"Siobhan": ["shivon"]})["count"] == 0


def test_the_same_word_from_two_places_is_one_question_with_both_spellings(folder):
    vr.after_journal_edit({"text": "ask shivon", "styled": "Ask shivon."}, "Ask Siobhan.", [], {})
    vr.after_line_edit("then shevaun said no", "then Siobhan said no", [], {})
    view = vr.view([], {})
    assert view["count"] == 1 and view["items"][0]["sounds_like"] == ["shivon", "shevaun"]


# ── names ────────────────────────────────────────────────────────────────────

def test_a_speaker_name_the_transcript_spells_another_way_is_a_question(folder):
    vr.after_names(["Siobhan Kelly"], ["Thanks shivon, that helps.", "Yes I agree with that."], [], {})
    item = vr.view([], {})["items"][0]
    assert item["word"] == "Siobhan" and item["sounds_like"] == ["shivon"] and item["source"] == "names"


def test_names_are_only_offered_when_confident(folder):
    vr.after_names(["Mark", "Ana", "Siobhan"], ["the market is up", "an answer", "show me"], [], {})
    assert vr.view([], {})["count"] == 0


def test_a_name_spelt_right_in_the_transcript_is_not_a_question(folder):
    vr.after_names(["Siobhan"], ["Thanks Siobhan."], [], {})
    assert vr.view([], {})["count"] == 0


# ── doubts about listed words ────────────────────────────────────────────────

def test_a_listed_word_that_sounds_like_an_everyday_word_is_a_doubt(folder):
    item = vr.view(["Nour", "PostHog"], {})["items"][0]
    assert item["kind"] == "doubt" and item["word"] == "Nour" and item["heard"] == "our"
    assert item["why"] == "everyday"


def test_a_kept_everyday_spelling_is_a_doubt(folder):
    item = vr.view(["Nour"], {"Nour": ["your"]}, kept={"Nour": ["your"]})["items"][0]
    assert item["why"] == "kept" and item["heard"] == "your"


def test_a_word_changed_back_twice_is_a_doubt(folder):
    words, sounds = ["Morta"], {"Morta": ["mortar"]}
    vr.after_journal_edit({"text": "the Morta mix", "styled": "The Morta mix."}, "The mortar mix.", words, sounds)
    assert vr.view(words, sounds)["count"] == 0
    vr.after_line_edit("add Morta to the wall", "add mortar to the wall", words, sounds)
    item = vr.view(words, sounds)["items"][0]
    assert item["why"] == "reverted" and item["word"] == "Morta" and item["heard"] == "mortar"


def test_a_word_never_used_is_not_a_doubt(folder):
    assert vr.view(["PostHog", "Siobhán", "Copilot Studio"], {})["count"] == 0


# ── the rules ────────────────────────────────────────────────────────────────

def test_at_most_five_at_a_time_and_one_per_word(folder):
    words = ["Nour", "Will", "Mark", "Rob", "May", "Bour"]
    vr.after_names(["Nour"], ["nur said"], words, {})
    view = vr.view(words, {})
    assert len(view["items"]) == vr.SHOW == 5 and view["more"] == 1 and view["count"] == 6
    assert len({i["word"].casefold() for i in view["items"]}) == 5
    assert len(vr.view(words, {}, limit=50)["items"]) == 6


def test_a_dismissed_question_never_returns_even_reworded(folder):
    vr.after_journal_edit({"text": "ask shivon", "styled": "Ask shivon."}, "Ask Siobhan.", [], {})
    vr.dismiss(ids(vr.view([], {}))[0])
    assert vr.view([], {})["count"] == 0
    vr.after_journal_edit({"text": "ask shevon", "styled": "Ask shevon."}, "Ask SIOBHAN.", [], {})
    vr.after_names(["Siobhán"], ["thanks shivon"], [], {})
    assert vr.view([], {})["count"] == 0


def test_a_dismissed_doubt_never_returns(folder):
    vr.dismiss(ids(vr.view(["Nour"], {}))[0])
    assert vr.view(["NOUR"], {})["count"] == 0


def test_the_journal_dismiss_also_dismisses_here(folder):
    vr.after_journal_edit({"text": "ask shivon", "styled": "Ask shivon."}, "Ask Siobhan.", [], {})
    vr.dismiss_suggestion("Siobhan", ["shivon"])
    assert vr.view([], {})["count"] == 0


def test_it_survives_a_restart_and_says_its_version(folder):
    vr.after_journal_edit({"text": "ask shivon", "styled": "Ask shivon."}, "Ask Siobhan.", [], {})
    vr.dismiss(ids(vr.view(["Nour"], {}))[0])
    saved = json.loads((folder / vr.FILE).read_text(encoding="utf-8"))
    assert saved["version"] == vr.VERSION
    vr._cache.clear()
    assert [i["word"] for i in vr.view(["Nour"], {})["items"]] == ["Siobhan"]


def test_a_broken_file_is_an_empty_list_and_never_raises(folder):
    (folder / vr.FILE).write_text("{not json", encoding="utf-8")
    vr._cache.clear()
    assert vr.view([], {})["count"] == 0
    vr.after_journal_edit({"text": "ask shivon", "styled": "Ask shivon."}, "Ask Siobhan.", [], {})
    assert vr.view([], {})["count"] == 1


def test_producers_never_raise(folder):
    vr.after_journal_edit(None, None, None, None)
    vr.after_line_edit(None, 5, [], {})
    vr.after_names("x", None, [], {})


# ── accepting ────────────────────────────────────────────────────────────────

def test_accept_adds_the_word_with_what_it_sounds_like(folder):
    vr.after_journal_edit({"text": "ask shivon", "styled": "Ask shivon."}, "Ask Siobhan.", [], {})
    plan = vr.plan_answer(ids(vr.view([], {}))[0], "accept", ["PostHog"], {}, [])
    assert plan["ok"] and plan["words"] == ["PostHog", "Siobhan"] and plan["sounds"] == {"Siobhan": ["shivon"]}


def test_edit_changes_the_word_and_spelling_then_adds(folder):
    vr.after_journal_edit({"text": "ask shivon", "styled": "Ask shivon."}, "Ask Siobhan.", [], {})
    plan = vr.plan_answer(ids(vr.view([], {}))[0], "edit", [], {}, [], word="Siobhán",
                          sounds_like=["shivon", "shevaun"])
    assert plan["words"] == ["Siobhán"] and plan["sounds"] == {"Siobhán": ["shivon", "shevaun"]}


def test_accept_follows_the_page_rules(folder):
    vr.after_journal_edit({"text": "ask shivon", "styled": "Ask shivon."}, "Ask Siobhan.", [], {})
    full = [f"Word{i}" for i in range(500)]
    plan = vr.plan_answer(ids(vr.view(full, {}))[0], "accept", full, {}, [])
    assert not plan["ok"] and "full" in plan["error"]


def test_keep_changes_nothing_and_remove_takes_the_word_out(folder):
    item = ids(vr.view(["Nour", "PostHog"], {}))[0]
    keep = vr.plan_answer(item, "keep", ["Nour", "PostHog"], {}, ["Nour"])
    assert keep["ok"] and keep["words"] is None
    item = ids(vr.view(["Will", "PostHog"], {}))[0]
    gone = vr.plan_answer(item, "remove", ["Will", "PostHog"], {"PostHog": ["post hog"]}, ["Will"])
    assert gone["words"] == ["PostHog"] and gone["starred"] == [] and gone["sounds"] == {"PostHog": ["post hog"]}


def test_remove_on_a_kept_spelling_takes_only_the_spelling(folder):
    words, sounds, kept = ["Nour"], {"Nour": ["your", "noor"]}, {"Nour": ["your"]}
    item = ids(vr.view(words, sounds, kept=kept))[0]
    plan = vr.plan_answer(item, "remove", words, sounds, [], kept=kept)
    assert plan["words"] == ["Nour"] and plan["sounds"] == {"Nour": ["noor"]}


def test_an_answered_question_is_not_asked_again(folder):
    vr.after_journal_edit({"text": "ask shivon", "styled": "Ask shivon."}, "Ask Siobhan.", [], {})
    vr.answered(ids(vr.view([], {}))[0])
    assert vr.view([], {})["count"] == 0


def test_an_unknown_question_is_refused(folder):
    assert not vr.plan_answer("add|nobody", "accept", [], {}, [])["ok"]
    assert not vr.plan_answer("x", "explode", [], {}, [])["ok"]


# ── off the dictation path ───────────────────────────────────────────────────

def test_work_runs_in_the_background_and_a_failure_is_only_logged(folder, monkeypatch):
    seen = []
    vr.set_log(seen.append)

    def boom():
        raise RuntimeError("no")
    vr.soon(boom)
    vr.soon(vr.after_journal_edit, {"text": "ask shivon", "styled": "Ask shivon."}, "Ask Siobhan.", [], {})
    assert vr.wait_idle(5)
    assert vr.view([], {})["count"] == 1
    assert any("RuntimeError" in s for s in seen) and not any("shivon" in s for s in seen)
