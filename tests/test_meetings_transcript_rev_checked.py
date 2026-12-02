"""A note's transcript_rev (when its transcript was last made again) is
checked like every other time sync brings. A device whose clock is far
ahead must not keep the other devices' lines out of a note: a rev more than
a day in the future is not used (the note itself still is), and one already
stored is not allowed to hide lines either."""
import uuid
from datetime import datetime, timedelta, timezone

from _meeting_fakes import isolate
from meetings.store import Store, now_iso
from meetings.sync import valid_rows


def _iso(days: float) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=days)).isoformat(timespec="milliseconds")


def _row(note_id: str, rev: str, lines=()) -> dict:
    ts = now_iso()
    return {"id": note_id, "title": "Meeting", "title_locked": 0, "my_notes": "", "summary": "",
            "template_id": "general", "folder_id": None, "status": "ready", "error": "",
            "duration_s": 60.0, "created_at": ts, "updated_at": ts, "deleted": 0, "transcript_rev": rev,
            "sessions": [], "segments": [
                {"id": uuid.uuid4().hex, "note_id": note_id, "session_n": 1, "source": "mic", "start_s": i,
                 "end_s": i + 1, "text": t, "created_at": ts} for i, t in enumerate(lines)]}


def test_a_rev_far_in_the_future_is_not_taken_but_the_note_is():
    ok, bad = valid_rows({"notes": [_row("abc123", _iso(30), ["Hello."])]})
    assert bad == 0 and len(ok["notes"]) == 1
    assert ok["notes"][0]["transcript_rev"] == ""


def test_a_rev_that_is_not_a_time_is_not_taken():
    for wrong in ("tomorrow", 5, ["x"], "9" * 50):
        ok, _ = valid_rows({"notes": [_row("abc123", wrong)]})
        assert ok["notes"][0]["transcript_rev"] == ""


def test_a_sound_rev_is_kept():
    rev = _iso(0)
    ok, _ = valid_rows({"notes": [_row("abc123", rev)]})
    assert ok["notes"][0]["transcript_rev"] == rev


def test_a_rev_far_ahead_never_hides_lines_from_other_devices(monkeypatch, tmp_path):
    isolate(monkeypatch)
    s = Store(tmp_path / "a.db")
    # Straight into the store, as a hub or an older path might hand it over.
    s.import_changes({"notes": [_row("abc123", _iso(365), ["From the fast clock."])]})
    s.import_changes({"notes": [_row("abc123", "", ["From the iPhone."])]})
    texts = [x["text"] for x in s.segments("abc123")]
    assert "From the iPhone." in texts


def test_a_bad_rev_already_stored_does_not_hide_lines(monkeypatch, tmp_path):
    isolate(monkeypatch)
    s = Store(tmp_path / "a.db")
    note = s.create_note()
    s.db.execute("UPDATE notes SET transcript_rev=? WHERE id=?", (_iso(365), note["id"]))
    s.import_changes({"notes": [_row(note["id"], "", ["Said today."])]})
    assert [x["text"] for x in s.segments(note["id"])] == ["Said today."]
    # ... and a real remake later still replaces the lines.
    s.import_changes({"notes": [_row(note["id"], _iso(0), ["Remade."])]})
    assert [x["text"] for x in s.segments(note["id"])] == ["Remade."]
