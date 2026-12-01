"""The person's own note templates, made of sections (src/meetings/note_templates.py).

A template is a name and a list of sections, each a heading and what goes
under it. It is kept as the plain instruction the notes' writer reads (the
templates table's `prompt`, which syncs as it always has), and read back
into sections for the page to edit. One template is used for new meetings,
whichever way they are started: "General" unless the person picks another."""
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.meetings import note_templates as nt  # noqa: E402
from src.meetings.store import Store  # noqa: E402

SECTIONS = [{"heading": "Decisions", "instruction": "What was agreed, and why."},
            {"heading": "Risks", "instruction": ""},
            {"heading": "Next steps", "instruction": "Each action with who will do it."}]


def test_sections_become_an_instruction_and_come_back_the_same():
    prompt = nt.to_prompt(SECTIONS)
    assert "### Decisions\nWhat was agreed, and why." in prompt and "### Next steps" in prompt
    assert prompt.index("Decisions") < prompt.index("Risks") < prompt.index("Next steps")
    assert nt.from_prompt(prompt) == SECTIONS


def test_a_plain_instruction_is_one_section_with_no_heading_and_stays_plain():
    plain = "Write short notes. End with next steps."
    assert nt.from_prompt(plain) == [{"heading": "", "instruction": plain}]
    assert nt.to_prompt(nt.from_prompt(plain)) == plain


def test_sections_are_tidied_and_limited():
    messy = [{"heading": "  ## Decisions  ", "instruction": "  Agreed.  "}, {"heading": "", "instruction": " "},
             {"heading": "x" * 500, "instruction": "y" * 5000}, "not a section", {"heading": 3}]
    got = nt.clean_sections(messy)
    assert got[0] == {"heading": "Decisions", "instruction": "Agreed."}
    assert len(got) == 2 and len(got[1]["heading"]) == nt.MAX_HEADING and len(got[1]["instruction"]) == nt.MAX_INSTRUCTION
    assert len(nt.clean_sections([{"heading": f"H{i}", "instruction": ""} for i in range(50)])) == nt.MAX_SECTIONS
    assert nt.clean_sections(None) == []


def test_a_heading_line_inside_an_instruction_cannot_split_it():
    got = nt.from_prompt(nt.to_prompt([{"heading": "Notes", "instruction": "Keep it short.\n### Not a heading"}]))
    assert len(got) == 1 and got[0]["heading"] == "Notes"


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "m.db")


def test_listing_gives_each_template_its_sections_and_says_which_is_used_for_new_meetings(store):
    store.save_template("Board", nt.to_prompt(SECTIONS), "board")
    listed = nt.listing(store)
    board = next(t for t in listed["templates"] if t["id"] == "board")
    assert board["sections"] == SECTIONS and board["builtin"] == 0
    general = next(t for t in listed["templates"] if t["id"] == "general")
    assert general["builtin"] == 1 and general["sections"][0]["heading"] == ""
    assert listed["default"] == "general"


def test_the_template_for_new_meetings_is_general_until_the_person_picks_one(store):
    assert nt.default_id(store) == "general"
    store.save_template("Board", nt.to_prompt(SECTIONS), "board")
    assert nt.set_default(store, "board") == "board" and nt.default_id(store) == "board"
    store.delete_template("board")
    assert nt.default_id(store) == "general"             # a deleted template is never used
    with pytest.raises(KeyError):
        nt.set_default(store, "nope")


# ── through the page's bridge, and every way of starting a meeting ──────────

@pytest.fixture()
def ctl(tmp_path, monkeypatch):
    monkeypatch.setenv("WAFFLER_MEETINGS_HOME", str(tmp_path / "meetings"))
    monkeypatch.setenv("NATTER_NO_KEYRING", "1")
    from src import meetings_ctl
    monkeypatch.setattr(meetings_ctl, "_share_waffler_keys", lambda: None)
    c = meetings_ctl.MeetingsController()
    yield c
    c.shutdown()


def call(ctl, method, path, body=None):
    from src import meetings_bridge
    return meetings_bridge.handle(ctl, method, path, body, waffler_theme="dark")


def test_the_page_makes_edits_and_deletes_a_template_of_sections(ctl):
    made = call(ctl, "POST", "/templates", {"name": " Board ", "sections": SECTIONS})
    assert made["status"] == 200
    board = next(t for t in made["body"] if t["name"] == "Board")
    assert board["sections"] == SECTIONS and "### Decisions" in board["prompt"]
    edited = call(ctl, "PUT", f"/templates/{board['id']}", {"name": "Board meeting", "sections": SECTIONS[:1]})
    again = next(t for t in edited["body"] if t["id"] == board["id"])
    assert again["name"] == "Board meeting" and again["sections"] == SECTIONS[:1]
    assert all(t["id"] != board["id"] for t in call(ctl, "DELETE", f"/templates/{board['id']}")["body"])


def test_a_template_needs_a_name_and_something_to_say(ctl):
    assert call(ctl, "POST", "/templates", {"name": "", "sections": SECTIONS})["status"] == 400
    assert call(ctl, "POST", "/templates", {"name": "Empty", "sections": [{"heading": " ", "instruction": ""}]})["status"] == 400


def test_a_built_in_template_cannot_be_changed_or_deleted_from_the_page(ctl):
    r = call(ctl, "PUT", "/templates/general", {"name": "Mine now", "sections": SECTIONS})
    assert r["status"] == 400
    call(ctl, "DELETE", "/templates/general")
    assert any(t["id"] == "general" and t["name"] == "General" for t in call(ctl, "GET", "/templates")["body"])


def test_the_page_picks_the_template_for_new_meetings(ctl):
    board = next(t for t in call(ctl, "POST", "/templates", {"name": "Board", "sections": SECTIONS})["body"]
                 if t["name"] == "Board")
    assert call(ctl, "GET", "/app")["body"]["default_template"] == "general"
    assert call(ctl, "PUT", "/templates/default", {"id": board["id"]})["body"]["default"] == board["id"]
    assert call(ctl, "GET", "/app")["body"]["default_template"] == board["id"]
    assert call(ctl, "PUT", "/templates/default", {"id": "nope"})["status"] == 404


class FakeRecorder:
    """The recorder, with no microphone: it only notes what it was asked to record."""

    def __init__(self):
        self.started, self.progress = [], {}

    def state(self):
        return {"recording": False}

    def start(self, note_id):
        self.started.append(note_id)


def _no_microphone(ctl):
    svc = ctl._svc()
    svc.recorder = FakeRecorder()
    return svc


def test_every_way_of_starting_a_meeting_uses_the_same_template(ctl):
    svc = _no_microphone(ctl)
    # The Meetings page, with no template named.
    page = call(ctl, "POST", "/record/start", {})["body"]["note"]
    # The hotkey and Home's button.
    ctl.start()
    by_hotkey = svc.store.get_note(svc.recorder.started[-1])
    # The engine called with nothing at all.
    plain = svc.start_recording()
    assert page["template_id"] == by_hotkey["template_id"] == plain["template_id"] == "general"
    board = next(t for t in call(ctl, "POST", "/templates", {"name": "Board", "sections": SECTIONS})["body"]
                 if t["name"] == "Board")
    call(ctl, "PUT", "/templates/default", {"id": board["id"]})
    assert call(ctl, "POST", "/record/start", {})["body"]["note"]["template_id"] == board["id"]
    ctl.start()
    assert svc.store.get_note(svc.recorder.started[-1])["template_id"] == board["id"]
    # Picked on the page for this one meeting: that one.
    assert call(ctl, "POST", "/record/start", {"template_id": "interview"})["body"]["note"]["template_id"] == "interview"
