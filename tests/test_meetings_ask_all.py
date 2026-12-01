"""Asking across all meetings (src/meetings/ask_all.py): finding the right
meetings by their words, by dates ("last week"), by who was there and by
folder; reading enough of them within the writer's room, notes first and
then the parts of the transcripts that matter; and answers that point at
the meeting and the moment each point came from. No model is called: a
fake writer stands in and records what it was given."""
from datetime import datetime, timedelta, timezone

import pytest

from _meeting_fakes import isolate
from meetings import ask_all, people
from meetings.service import Service
from meetings.store import Store

NOW = datetime(2026, 12, 2, 10, 0).astimezone()          # a Wednesday


def _at(store, note_id, when: datetime):
    with store._write:
        store.db.execute("UPDATE notes SET created_at=? WHERE id=?", (when.astimezone(timezone.utc).isoformat(timespec="milliseconds"), note_id))


def _note(store, title, when, summary="", lines=(), who=(), folder=None):
    n = store.create_note(title=title, folder_id=folder)
    _at(store, n["id"], when)
    store.update_note(n["id"], summary=summary, status="ready")
    store.add_segments(n["id"], [{"start_s": i * 10.0, "end_s": i * 10.0 + 8, "text": t,
                                  "source": "mic" if i % 2 == 0 else "system"} for i, t in enumerate(lines)])
    if who:
        people.set_people(store, n["id"], [{"name": a, "email": b} for a, b in who], "calendar")
    return n


@pytest.fixture
def store(monkeypatch, tmp_path):
    isolate(monkeypatch)
    return Store(tmp_path / "m.db")


# ── reading the question ────────────────────────────────────────────────────

@pytest.mark.parametrize("words, start, end", [
    ("what happened today", "2026-12-02", "2026-12-02"),
    ("what did we say yesterday", "2026-12-01", "2026-12-01"),
    ("anything this week", "2026-11-30", "2026-12-06"),
    ("what was decided last week", "2026-11-23", "2026-11-29"),
    ("last month's meetings", "2026-11-01", "2026-11-30"),
    ("in the last 3 days", "2026-11-30", "2026-12-02"),
    ("over the past two weeks", "2026-11-19", "2026-12-02"),
    ("on Monday", "2026-11-30", "2026-11-30"),
    ("last Thursday", "2026-11-26", "2026-11-26"),
    ("in March", "2026-03-01", "2026-03-31"),
])
def test_dates_in_a_question(words, start, end):
    got = ask_all.date_range(words, NOW)
    assert got is not None
    assert (got[0].date().isoformat(), got[1].date().isoformat()) == (start, end)


def test_no_date_is_no_range():
    assert ask_all.date_range("what did Priya say about pricing", NOW) is None


# ── finding the meetings ────────────────────────────────────────────────────

def test_finds_meetings_by_words_beyond_the_old_six(store):
    for i in range(12):
        _note(store, f"Stand-up {i}", NOW - timedelta(days=i), "### Updates\n- Nothing new")
    old = _note(store, "Supplier call", NOW - timedelta(days=200), lines=["The warehouse lease ends in June."])
    found = ask_all.find(store, "when does the warehouse lease end", NOW)
    assert found.notes[0]["id"] == old["id"]


def test_a_date_range_keeps_to_it(store):
    inside = _note(store, "Budget", NOW - timedelta(days=8), "- Budget agreed")
    _note(store, "Budget again", NOW - timedelta(days=30), "- Budget agreed")
    found = ask_all.find(store, "what about the budget last week", NOW)
    assert [n["id"] for n in found.notes] == [inside["id"]]
    assert found.scope["from"] == "2026-11-23" and found.scope["to"] == "2026-11-29"


def test_a_person_from_the_attendees(store):
    with_priya = _note(store, "Pricing", NOW - timedelta(days=2), "- Price set", who=[("Priya Shah", "p@x.com")])
    _note(store, "Pricing too", NOW - timedelta(days=1), "- Price set", who=[("Tom Reed", "t@x.com")])
    found = ask_all.find(store, "what did I agree with Priya", NOW)
    assert [n["id"] for n in found.notes] == [with_priya["id"]]
    assert found.scope["people"] == ["Priya Shah"]


def test_a_folder_by_name(store):
    f = store.save_folder("Clients")
    mine = _note(store, "Acme kickoff", NOW - timedelta(days=3), "- Kickoff done", folder=f["id"])
    _note(store, "Lunch", NOW - timedelta(days=1), "- Ate")
    found = ask_all.find(store, "summarise my clients folder", NOW)
    assert [n["id"] for n in found.notes] == [mine["id"]]
    assert found.scope["folder"] == "Clients"


def test_nothing_matched_falls_back_to_the_newest(store):
    a = _note(store, "One", NOW - timedelta(days=1), "- a")
    found = ask_all.find(store, "zzzz qqqq", NOW)
    assert [n["id"] for n in found.notes] == [a["id"]]


def test_a_range_with_nothing_in_it_says_so(store):
    _note(store, "One", NOW - timedelta(days=60), "- a")
    found = ask_all.find(store, "what happened yesterday", NOW)
    assert found.notes == [] and found.scope["from"] == "2026-12-01"


# ── reading enough of them ──────────────────────────────────────────────────

def test_notes_first_then_the_transcript_parts_that_matter_within_the_room(store):
    filler = [f"We talked about item {i} for a while." for i in range(400)]
    lines = filler[:200] + ["The warehouse lease ends in June."] + filler[200:]
    n = _note(store, "Supplier call", NOW - timedelta(days=1), "### Lease\n- Lease discussed", lines=lines)
    for i in range(30):
        _note(store, f"Lease meeting {i}", NOW - timedelta(days=2 + i), "- The lease came up again")
    text, turns, used = ask_all.material(store, ask_all.find(store, "warehouse lease", NOW), room=12000)
    assert len(text) <= 12000
    assert "Lease discussed" in text and "The warehouse lease ends in June." in text
    assert "item 5 for a while" not in text, "only the parts of a long transcript that matter"
    assert len(used) > 6
    t = [x for x in turns if any("warehouse" in s for s in x.get("texts", []))]
    assert t and t[0]["note_id"] == n["id"]


def test_numbers_run_on_across_meetings(store):
    _note(store, "A", NOW - timedelta(days=1), lines=["Budget one.", "Budget two."])
    _note(store, "B", NOW - timedelta(days=2), lines=["Budget three."])
    text, turns, _ = ask_all.material(store, ask_all.find(store, "budget", NOW), room=50000)
    assert [t["n"] for t in turns] == list(range(1, len(turns) + 1))
    assert len({t["note_id"] for t in turns}) == 2
    assert "[1 0:00]" in text


# ── the answer ──────────────────────────────────────────────────────────────

def test_the_answer_points_at_the_meeting_and_moment(store):
    a = _note(store, "Supplier call", NOW - timedelta(days=1), lines=["Hello.", "The lease ends in June."])
    seen = {}

    def writer(system, messages):
        seen["system"], seen["material"] = system, messages[0]["content"]
        return "The lease ends in June [2]."
    svc = Service(store=store, llm_backend=writer)
    r = svc.ask("when does the lease end", None, cite=True)
    assert r["answer"] == "The lease ends in June [2]."
    ref = r["refs"]["2"]
    assert ref["note_id"] == a["id"] and ref["title"] == "Supplier call" and ref["start_s"] == 10.0
    assert r["sources"][0]["id"] == a["id"]
    assert "square brackets" in seen["system"]


def test_without_citations_no_numbers_are_sent(store):
    _note(store, "Supplier call", NOW - timedelta(days=1), lines=["The lease ends in June."])
    seen = {}

    def writer(system, messages):
        seen["material"] = messages[0]["content"]
        return "June."
    r = Service(store=store, llm_backend=writer).ask("when does the lease end", None)
    assert "[1 0:00]" not in seen["material"] and "The lease ends in June." in seen["material"]
    assert r["refs"] == {}
