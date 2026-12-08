"""Loose Ends' detector (src/loose_ends.py): the person's own promises, with the
exact words, a due date from the words of time, and who it was to. No model,
no file, nothing real: every sentence here is made up."""
import json
import sys
from datetime import datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import loose_ends as L  # noqa: E402

MONDAY = datetime(2026, 12, 7, 9, 30)          # a Monday morning


def one(text, said=MONDAY, source="dictation", lang="en"):
    found = L.find(text, said, lang, source)
    assert len(found) == 1, (text, found)
    return found[0]


# ── the quote ───────────────────────────────────────────────────────────────

def test_the_quote_is_the_exact_words_and_where_they_are():
    text = "Thanks for today. I’ll send you the deck by Friday. Speak soon!"
    f = one(text)
    assert f.quote == "I’ll send you the deck by Friday."
    assert text[f.start:f.end] == f.quote


def test_a_greeting_is_not_part_of_the_quote_but_names_the_person():
    f = one("Hi Sam, I'll send you the deck by Friday.")
    assert f.quote == "I'll send you the deck by Friday."
    assert f.person == "Sam"


def test_a_long_sentence_is_cut_around_the_promise_and_still_exact():
    text = ("So after we went through all of the options for the venue and the catering and the timings "
            "and talked about how many people might come and what the budget really is, I'll book the "
            "hall for the 21st and send everyone the details, and then we can see how it goes from there "
            "with the rest of the planning over the following weeks.")
    f = one(text)
    assert f.quote in text and len(f.quote) <= L.QUOTE_MAX
    assert f.cut_left or f.cut_right
    assert "I'll book the hall" in f.quote


def test_several_promises_in_one_dictation():
    found = L.find("I'll call the bank tomorrow. Also, let me send you the forms tonight.", MONDAY)
    assert [f.quote for f in found] == ["I'll call the bank tomorrow.", "Also, let me send you the forms tonight."]


# ── when it is due ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("words,day", [
    ("today", "2026-12-07"), ("tonight", "2026-12-07"), ("by end of day", "2026-12-07"),
    ("by EOD", "2026-12-07"), ("after lunch", "2026-12-07"), ("asap", "2026-12-07"),
    ("tomorrow", "2026-12-08"), ("first thing tomorrow", "2026-12-08"),
    ("the day after tomorrow", "2026-12-09"),
    ("by Friday", "2026-12-11"), ("on Wednesday", "2026-12-09"), ("by Monday", "2026-12-14"),
    ("this Monday", "2026-12-07"), ("next Friday", "2026-12-18"), ("Friday next week", "2026-12-18"),
    ("this week", "2026-12-11"), ("by the end of the week", "2026-12-11"), ("next week", "2026-12-14"),
    ("by the end of next week", "2026-12-18"), ("this weekend", "2026-12-12"),
    ("next weekend", "2026-12-19"), ("by the end of the month", "2026-12-31"),
    ("next month", "2027-01-01"), ("in three days", "2026-12-10"), ("in a couple of weeks", "2026-12-21"),
    ("within two working days", "2026-12-09"), ("in a fortnight", "2026-12-21"),
    ("by the 15th", "2026-12-15"), ("by the 2nd", "2027-01-02"), ("on 14 January", "2027-01-14"),
    ("by December 20th", "2026-12-20"), ("EOD Thursday", "2026-12-10"),
])
def test_due_dates_from_the_words(words, day):
    due, hint = L.due_from(f"I'll send it {words}.", MONDAY)
    assert due == day, words
    assert hint and hint.lower() in f"i'll send it {words}.".lower()


def test_no_time_said_is_no_date_and_vague_words_are_only_a_hint():
    assert L.due_from("I'll send it over.", MONDAY) == (None, "")
    assert L.due_from("I'll send it soon.", MONDAY) == (None, "soon")


def test_a_weekend_day_counts_from_the_weekend():
    saturday = datetime(2026, 12, 12, 10, 0)
    assert L.due_from("I'll do it this week", saturday)[0] == "2026-12-18"       # this week is over
    assert L.due_from("I'll do it by Monday", saturday)[0] == "2026-12-14"


def test_the_due_date_is_counted_from_when_it_was_said():
    f = one("I'll call you tomorrow.", said=datetime(2026, 11, 30, 18, 0))
    assert f.due == "2026-12-01"


# ── who it was to ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("text,person", [
    ("I'll send Kate the minutes.", "Kate"),
    ("I'll get back to Ahmed about the quote.", "Ahmed"),
    ("I'll call Mum on Sunday.", "Mum"),
    ("I'll forward it to Priya Shah tonight.", "Priya Shah"),
    ("Dear Laura, I will confirm the booking by Thursday.", "Laura"),
    ("Thanks Tom, I'll review the pull request this afternoon.", "Tom"),
    ("I'll buy a present for Ella's party.", "Ella"),
    ("I'll book a table for Friday.", ""),
    ("Sure, I'll bring the projector.", ""),
])
def test_who_it_was_to(text, person):
    assert one(text).person == person


def test_a_greeting_names_every_promise_in_the_dictation():
    found = L.find("Hey Jo,\n\nI'll get you the logo files by Wednesday. I'll also send the invoice.", MONDAY)
    assert [f.person for f in found] == ["Jo", "Jo"]


# ── what is never a loose end ───────────────────────────────────────────────

@pytest.mark.parametrize("text", [
    "Shall I call you tomorrow?",
    "Should I send the slides before the meeting",
    "I sent the slides yesterday.",
    "I said I'd send it, and I did.",
    "If I have time, I'll look at it tonight.",
    "Maybe I'll call her next week.",
    "I'll probably be late tomorrow.",
    "I'll try to make it to the party.",
    "I won't be able to make Friday.",
    "I'm not going to renew the subscription.",
    "Sam said he'll send the invoice tomorrow.",
    "\"I'll send it tomorrow,\" said Sam.",
    "My boss told me I'll need to redo the slides.",
    "I will always love you.",
    "Let me share my screen.",
    "Let me know if you need anything else.",
    "I'll let you go, I know you're busy.",
    "I'll have the salmon, please.",
    "I'll be there at six.",
    "I'll speak to you soon.",
    "I'll call it a day.",
    "We'll see how it goes.",
])
def test_never_a_loose_end(text):
    assert L.find(text, MONDAY) == []


def test_a_promise_kept_later_in_the_same_dictation_is_left_out():
    assert L.find("I'll send it now. Actually, I've just sent it.", MONDAY) == []
    # ...but only when the later words are about the same thing.
    assert len(L.find("I'll send the invoice tomorrow. I sent the quote last week.", MONDAY)) == 1


def test_quoting_yourself_still_counts():
    f = one("I told him \"I'll have the contract back to you by Friday\" and I meant it.")
    assert f.due == "2026-12-11"


def test_a_story_or_a_song_is_never_read_for_promises():
    story = ("Once upon a time there was a fox. “I'll find the golden apple,” said the fox. "
             "“I'll help you,” said the owl.")
    assert L.find(story, MONDAY) == []
    song = "\n".join(["I'll be waiting", "by the river", "I'll be waiting", "by the sea",
                      "I'll call your name", "I'll be waiting", "by the river"])
    assert L.find(song, MONDAY) == []


def test_in_a_meeting_we_and_in_the_moment_talk_are_left_out():
    assert L.find("We'll send the signed agreement by Friday.", MONDAY, "en", "dictation")
    assert L.find("We'll send the signed agreement by Friday.", MONDAY, "en", "meeting") == []
    assert L.find("Let me have a look.", MONDAY, "en", "meeting") == []
    assert L.find("Let me have a look and get back to you.", MONDAY, "en", "meeting")


# ── languages ───────────────────────────────────────────────────────────────

def test_a_language_with_no_rules_finds_nothing_rather_than_guessing():
    assert L.find("Je t'enverrai le document demain.", MONDAY, "fr") == []
    assert L.rules_for("fr") is None
    assert isinstance(L.rules_for("en-GB"), L.English)


def test_auto_language_reads_english_only_when_the_text_is_english():
    assert L.find("I'll send you the deck by Friday.", MONDAY, "auto")
    assert L.find("Ich schicke dir morgen die Unterlagen und rufe dich an.", MONDAY, "auto") == []


def test_find_never_raises():
    for bad in (None, 42, "", "   ", "?" * 10, "I'll" * 5000):
        assert isinstance(L.find(bad, MONDAY), list)


# ── a meeting's next steps ──────────────────────────────────────────────────

NOTES = """### Budget
- The numbers are due on Friday.

### Next steps
- Me: Send Sam the deck by Friday
- Sam: book the room for the offsite
- Send the revised quote (Me)
- [x] Me: call the venue
- Priya and Me: write up the brief next week
- James to chase procurement on Monday
"""


def test_only_my_own_open_next_steps():
    found = L.my_next_steps(NOTES, my_names=["James Farr"], said_at=MONDAY)
    quotes = [f.quote for f in found]
    assert quotes == ["Send Sam the deck by Friday", "Send the revised quote",
                      "write up the brief next week", "chase procurement on Monday"]
    assert all(f.kind == "next_step" for f in found)
    first = found[0]
    assert (first.due, first.person) == ("2026-12-11", "Sam")


@pytest.mark.parametrize("step,who,what", [
    ("Me: send the deck", "Me", "send the deck"),
    ("**Me** — send the deck", "Me", "send the deck"),
    ("Send the deck (Me)", "Me", "Send the deck"),
    ("Sam to book the room", "Sam", "book the room"),
    ("Book the room", "", "Book the room"),
])
def test_who_owns_a_next_step(step, who, what):
    assert L.owner_of(step) == (who, what)


# ── same promise, and what "Not a promise" remembers ────────────────────────

def test_the_same_promise_in_other_words_has_a_matching_key():
    said = one("I'll send you the deck by Friday.")
    noted = L.my_next_steps("### Next steps\n- Me: Send Sam the deck by Friday", said_at=MONDAY)[0]
    assert L.same_promise(said.key, noted.key)
    other = one("I'll send you the invoice by Friday.")
    assert not L.same_promise(said.key, other.key)
    assert not L.same_promise("deck|send@sam", "deck|send@priya")


def test_pattern_is_the_first_words_from_the_verb_without_names():
    assert L.pattern_of("send Sam the deck") == "send <name> the"
    assert L.pattern_of("check") == "check"


# ── kept later? ─────────────────────────────────────────────────────────────

def test_a_later_text_that_keeps_the_promise_is_found():
    assert L.looks_done("send you the deck", "Sam", "Hi Sam, here's the deck we talked about.") == \
        "Hi Sam, here's the deck we talked about."
    assert L.looks_done("call Mum", "Mum", "I called Mum this morning, all fine.")
    # Not when it is about something else, or someone else, or still to do.
    assert L.looks_done("send you the deck", "Sam", "Here's the invoice.") == ""
    assert L.looks_done("send you the deck", "Sam", "Hi Priya, here's the deck.") == ""
    assert L.looks_done("send you the deck", "Sam", "I'll send the deck tomorrow.") == ""
    assert L.looks_done("send you the deck", "Sam", "Have you got the deck?") == ""


# ── the optional check by the person's own writing model ────────────────────

def _two():
    return L.find("I'll call the bank tomorrow. I'll send you the forms tonight.", MONDAY)


def test_the_model_can_reject_a_promise_only_by_quoting_it_exactly():
    found = _two()
    reply = json.dumps([{"n": 1, "promise": False, "line": "I'll call the bank tomorrow."},
                        {"n": 2, "promise": True, "line": "I'll send you the forms tonight."}])
    kept = L.model_check(found, lambda system, user: reply)
    assert [f.quote for f in kept] == ["I'll send you the forms tonight."]
    assert kept[0].extra.get("checked") == "model"


def test_an_answer_that_does_not_quote_the_words_is_thrown_away():
    found = _two()
    reply = json.dumps([{"n": 1, "promise": False, "line": "I will phone my bank"},
                        {"n": 2, "promise": False, "line": "forms"}])
    kept = L.model_check(found, lambda system, user: reply)
    assert [f.quote for f in kept] == [f.quote for f in found]


def test_the_model_can_never_add_a_promise_and_a_failure_changes_nothing():
    found = _two()
    reply = json.dumps([{"n": 3, "promise": True, "line": "I'll buy a boat."}])
    assert len(L.model_check(found, lambda s, u: reply)) == 2

    def broken(system, user):
        raise RuntimeError("no connection")
    assert len(L.model_check(_two(), broken)) == 2
    assert len(L.model_check(_two(), lambda s, u: "not json at all")) == 2
    assert len(L.model_check(_two(), None)) == 2
