"""A newer copy of a note from another device (an edit on the iPhone, say)
must not reset this computer's own work on it. While the note is being
written down here ("processing"), or has a try booked to finish it, its
status and error are this computer's; the title, notes and the rest still
come from whichever side edited last."""
import time

from _meeting_fakes import isolate
from meetings.store import Store, now_iso


def _later(n: dict, **fields) -> dict:
    time.sleep(0.005)
    return {**n, **fields, "updated_at": now_iso(), "sessions": [], "segments": []}


def test_a_newer_copy_does_not_reset_a_note_being_written_down(monkeypatch, tmp_path):
    isolate(monkeypatch)
    s = Store(tmp_path / "a.db")
    note = s.create_note(title="Old title")
    s.update_note(note["id"], status="processing", error="Part 2 of 5")
    phone = _later(s.get_note(note["id"]), title="Edited on the phone", status="ready", error="")
    s.import_changes({"notes": [phone]})
    got = s.get_note(note["id"])
    assert got["title"] == "Edited on the phone", "content still merges"
    assert got["status"] == "processing"
    assert got["error"] == "Part 2 of 5"


def test_a_newer_copy_keeps_the_error_of_a_note_with_a_try_booked(monkeypatch, tmp_path):
    isolate(monkeypatch)
    s = Store(tmp_path / "a.db")
    note = s.create_note(title="Meeting")
    s.update_note(note["id"], status="ready", error="Couldn't reach the transcriber.")
    s.schedule_retry(note["id"], time.time())
    phone = _later(s.get_note(note["id"]), my_notes="typed on the phone", error="")
    s.import_changes({"notes": [phone]})
    got = s.get_note(note["id"])
    assert got["my_notes"] == "typed on the phone"
    assert got["error"] == "Couldn't reach the transcriber."
    assert s.retries()[note["id"]]["attempts"] == 1


def test_a_note_with_no_work_pending_takes_the_other_sides_status(monkeypatch, tmp_path):
    isolate(monkeypatch)
    s = Store(tmp_path / "a.db")
    note = s.create_note(title="Meeting")
    s.update_note(note["id"], status="ready", error="Old error")
    phone = _later(s.get_note(note["id"]), error="")
    s.import_changes({"notes": [phone]})
    assert s.get_note(note["id"])["error"] == ""


def test_a_deletion_elsewhere_still_wins_over_a_note_being_written_down(monkeypatch, tmp_path):
    isolate(monkeypatch)
    s = Store(tmp_path / "a.db")
    note = s.create_note(title="Meeting")
    s.update_note(note["id"], status="processing")
    gone = _later(s.get_note(note["id"]), deleted=1)
    s.import_changes({"notes": [gone]})
    assert s.get_note(note["id"])["deleted"] == 1
