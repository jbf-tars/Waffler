"""Where each line of a meeting's notes came from (src/meetings/links.py).

The notes' writer is given the transcript with a number and a time on each
line, and puts the numbers of the lines it used after each point. Those
numbers are taken out of the notes (the notes stay as they always were) and
kept beside them, so the page can show the words a line came from and go to
that moment in the transcript. No model is asked in these tests."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.meetings import links, llm  # noqa: E402
from src.meetings.store import Store, wait_until  # noqa: E402


def seg(i, source, start, text, session=1):
    return {"id": f"s{i}", "session_n": session, "source": source, "start_s": float(start),
            "end_s": float(start) + 5, "text": text}


SEGS = [seg(1, "mic", 0, "Shall we move the launch?"), seg(2, "mic", 6, "I think April works."),
        seg(3, "system", 14, "April is fine by us."), seg(4, "mic", 75, "Then Priya sends the plan."),
        seg(5, "system", 80, "We'll check the budget first.", session=2)]


# ── the transcript the writer sees ──────────────────────────────────────────

def test_each_turn_gets_a_number_and_a_time_and_keeps_the_me_them_lines():
    text, turns = links.numbered_transcript(SEGS)
    lines = text.splitlines()
    assert lines[0] == "[1 0:00] Me: Shall we move the launch? I think April works."
    assert lines[1] == "[2 0:14] Them: April is fine by us."
    assert lines[2] == "[3 1:15] Me: Then Priya sends the plan."
    assert lines[3].startswith("--- recording resumed")
    assert lines[4] == "[4 1:20] Them: We'll check the budget first."
    assert [t["segments"] for t in turns] == [["s1", "s2"], ["s3"], ["s4"], ["s5"]]
    assert turns[0]["n"] == 1 and turns[0]["start_s"] == 0.0


def test_a_long_run_by_one_voice_is_cut_into_several_numbered_lines():
    long = [seg(i, "mic", i * 20, f"Point {i}.") for i in range(12)]
    text, turns = links.numbered_transcript(long)
    assert len(turns) > 2 and all(line.split("] ", 1)[1].startswith("Me: ") for line in text.splitlines())
    assert sum(len(t["segments"]) for t in turns) == 12


def test_nothing_said_is_an_empty_transcript():
    assert links.numbered_transcript([]) == ("", [])


# ── the numbers come out of the notes ───────────────────────────────────────

def test_numbers_are_taken_out_and_each_line_keeps_where_it_came_from():
    _, turns = links.numbered_transcript(SEGS)
    notes = ("### Launch\n- The launch moves to April [1, 2]\n- Priya sends the plan [3][4]\n"
             "  - Budget check first [4]\n\n### Next steps [3]\n- Nothing else")
    clean, found = links.split_links(notes, turns)
    assert "[" not in clean
    assert clean.splitlines()[0] == "### Launch"
    assert "- The launch moves to April" in clean and "### Next steps" in clean
    assert found[links.line_key("The launch moves to April")] == ["s1", "s2", "s3"]
    assert found[links.line_key("Priya sends the plan")] == ["s4", "s5"]
    assert found[links.line_key("Budget check first")] == ["s5"]
    assert links.line_key("Next steps") not in found          # a heading points nowhere
    assert links.line_key("Nothing else") not in found


def test_numbers_that_are_not_lines_are_left_alone_and_ranges_work():
    _, turns = links.numbered_transcript(SEGS)
    clean, found = links.split_links("- Revenue grew [99]\n- Agreed on dates [1-2]\n- See item [2–3]", turns)
    assert "- Revenue grew [99]" in clean                     # not a line number: the writer's own words
    assert found[links.line_key("Agreed on dates")] == ["s1", "s2", "s3"]
    assert found[links.line_key("See item")] == ["s3", "s4"]


def test_line_keys_ignore_markdown_case_and_punctuation():
    assert links.line_key("- **Budget**: check it.") == links.line_key("budget check it")
    assert links.line_key("1. Send the plan") == links.line_key("Send the plan")
    assert links.line_key("### Next steps") == links.line_key("Next steps")
    assert links.line_key("   ") == ""


# ── kept beside the notes, and what the page is given ───────────────────────

@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "meetings.db")


def _note_with_lines(store):
    note = store.create_note(template_id="general")
    store.add_segments(note["id"], [dict(s) for s in SEGS])
    return note["id"]


def test_links_are_kept_and_given_for_the_lines_the_notes_still_have(store):
    nid = _note_with_lines(store)
    summary = "### Launch\n- The launch moves to April\n- Priya sends the plan"
    store.update_note(nid, summary=summary)
    links.save(store, nid, {links.line_key("The launch moves to April"): ["s1", "s2"],
                            links.line_key("Priya sends the plan"): ["s4"]})
    got = links.for_note(store, nid)
    assert set(got) == {links.page_key("The launch moves to April"), links.page_key("Priya sends the plan")}
    first = got[links.page_key("The launch moves to April")]
    assert [m["id"] for m in first] == ["s1", "s2"] and first[0]["start_s"] == 0.0
    assert first[0]["source"] == "mic" and first[0]["text"] == "Shall we move the launch?"
    # A line edited by hand loses its link; the others keep theirs.
    store.update_note(nid, summary="### Launch\n- The launch moves to May\n- Priya sends the plan")
    assert set(links.for_note(store, nid)) == {links.page_key("Priya sends the plan")}


def test_no_words_from_the_notes_are_kept_in_the_links_table(store):
    nid = _note_with_lines(store)
    store.update_note(nid, summary="- A very particular secret phrase")
    links.save(store, nid, {links.line_key("A very particular secret phrase"): ["s1"]})
    rows = store.db.execute("SELECT * FROM note_links").fetchall()
    assert rows and "particular" not in " ".join(str(v) for r in rows for v in tuple(r))


def test_an_old_meeting_with_no_links_shows_as_it_always_did(store):
    nid = _note_with_lines(store)
    store.update_note(nid, summary="### Old\n- Written before links existed")
    assert links.for_note(store, nid) == {}


def test_a_deleted_meetings_links_go(store):
    nid = _note_with_lines(store)
    store.update_note(nid, summary="- Point")
    links.save(store, nid, {links.line_key("Point"): ["s1"]})
    store.delete_note(nid)
    assert links.for_note(store, nid) == {}
    links.forget_orphans(store)
    assert store.db.execute("SELECT count(*) FROM note_links").fetchone()[0] == 0


def test_a_segment_that_is_gone_is_simply_skipped(store):
    nid = _note_with_lines(store)
    store.update_note(nid, summary="- Point")
    links.save(store, nid, {links.line_key("Point"): ["s1", "nope"]})
    assert [m["id"] for m in links.for_note(store, nid)[links.page_key("Point")]] == ["s1"]


# ── the whole way: a meeting's notes are written with their links ───────────

class Writer:
    def __init__(self, reply):
        self.reply, self.calls = reply, []

    def __call__(self, system, messages):
        self.calls.append((system, messages[-1]["content"]))
        return self.reply


def test_write_notes_with_links_gives_clean_notes_and_stores_the_links(store):
    nid = _note_with_lines(store)
    writer = Writer("TITLE: Launch moves to April\n\n### Launch\n- Moved to April [1, 2]\n- Priya sends the plan [3]")
    title, notes = links.write_linked_notes(store, nid, "", "Plain notes.", {}, backend=writer, when="Monday")
    assert title == "Launch moves to April" and "[" not in notes
    system, user = writer.calls[-1]
    assert system == llm.NOTES_SYSTEM and user.endswith(links.CITE_RULE)
    assert "[1 0:00] Me: Shall we move the launch?" in user and "Plain notes." in user
    store.update_note(nid, summary=notes)
    got = links.for_note(store, nid)
    assert [m["id"] for m in got[links.page_key("Moved to April")]] == ["s1", "s2", "s3"]


def test_a_long_transcript_keeps_its_numbers_through_the_digest(store):
    nid = _note_with_lines(store)
    writer = Writer("- Digest point [2]")
    llm_parts = llm._PART_CHARS.get("custom")
    try:
        llm._PART_CHARS["custom"] = 60                 # forces the transcript into parts
        links.write_linked_notes(store, nid, "", "Plain notes.", {}, backend=writer)
    finally:
        llm._PART_CHARS["custom"] = llm_parts
    condense = [s for s, _ in writer.calls if s.startswith("Condense")]
    assert condense and all("square brackets" in s for s in condense)


def test_the_service_writes_linked_notes_when_a_meeting_is_written_up(tmp_path, monkeypatch):
    monkeypatch.setenv("NATTER_NO_KEYRING", "1")
    monkeypatch.setenv("WAFFLER_MEETINGS_HOME", str(tmp_path / "meetings"))
    from src.meetings.service import Service
    store = Store(tmp_path / "m.db")
    nid = _note_with_lines(store)
    writer = Writer("TITLE: Launch\n\n### Launch\n- Moved to April [1]")
    service = Service(store=store, llm_backend=writer)
    service.enhance(nid, wait=True)
    note = store.get_note(nid)
    assert note["summary"] == "### Launch\n- Moved to April" and note["error"] == ""
    assert links.page_key("Moved to April") in links.for_note(store, nid)


def test_the_page_gets_the_links_with_the_note(tmp_path, monkeypatch):
    monkeypatch.setenv("WAFFLER_MEETINGS_HOME", str(tmp_path / "meetings"))
    monkeypatch.setenv("NATTER_NO_KEYRING", "1")
    from src import meetings_bridge, meetings_ctl
    monkeypatch.setattr(meetings_ctl, "_share_waffler_keys", lambda: None)
    ctl = meetings_ctl.MeetingsController()
    try:
        store = ctl._svc().store
        nid = _note_with_lines(store)
        store.update_note(nid, summary="- Moved to April")
        assert meetings_bridge.handle(ctl, "GET", f"/notes/{nid}")["body"]["links"] == {}
        links.save(store, nid, {links.line_key("Moved to April"): ["s3"]})
        body = meetings_bridge.handle(ctl, "GET", f"/notes/{nid}")["body"]
        assert body["links"][links.page_key("Moved to April")][0]["text"] == "April is fine by us."
    finally:
        ctl.shutdown()


def test_a_quote_says_who_spoke_as_the_transcript_does(store):
    """Found end to end: the hover card on a line of the notes said "Them"
    while the transcript under it said "Speaker 1" (or the name given), so
    the two parts of one page disagreed about who spoke."""
    nid = _note_with_lines(store)
    store.update_note(nid, summary="- Priya sends the plan\n- April is fine")
    links.save(store, nid, {links.line_key("Priya sends the plan"): ["s4"],
                            links.line_key("April is fine"): ["s3"]})
    got = links.for_note(store, nid)
    whos = {s["id"]: s["who"] for s in store.segments(nid)}
    assert got[links.page_key("Priya sends the plan")][0]["who"] == whos["s4"] == "Me"
    assert got[links.page_key("April is fine")][0]["who"] == whos["s3"]
