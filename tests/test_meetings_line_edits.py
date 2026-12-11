"""Correcting and deleting transcript lines (src/meetings/line_edits.py).

A line's words can be corrected, and a line or a stretch of lines deleted
(something said off the record). Sync merges lines by id and keeps both
sides', so an edit carries its own time (`edited_at`) and wins over older
words line by line, and a deleted line's id travels with its note
(`dropped_lines`) so no device, and no side that still merges by id, brings
it back. The audio under a deleted stretch is silenced, so writing the
meeting down again cannot bring the words back either."""
import time

import numpy as np

from _meeting_fakes import isolate, speech
from meetings import audioproc, line_edits
from meetings.paths import audio_dir
from meetings.recorder import chunk_name
from meetings.store import Store
from meetings.sync import valid_rows


def _sync(a, b):
    b.import_changes(a.export_changes())
    a.import_changes(b.export_changes())


def _meeting(store, n=4):
    note = store.create_note(template_id="general")
    store.add_segments(note["id"], [
        {"start_s": i * 5.0, "end_s": i * 5.0 + 4, "text": f"Line {i}.", "source": "mic" if i % 2 else "system",
         "session_n": 1} for i in range(n)])
    return note


def _texts(store, note_id):
    return [s["text"] for s in store.segments(note_id)]


def test_a_line_can_be_corrected_and_search_follows(monkeypatch, tmp_path):
    isolate(monkeypatch)
    s = Store(tmp_path / "a.db")
    note = _meeting(s)
    seg = s.segments(note["id"])[1]
    before = s.get_note(note["id"])["updated_at"]
    time.sleep(0.01)
    assert line_edits.edit_line(s, note["id"], seg["id"], "  Priya said  yes. ") is True
    got = s.segments(note["id"])[1]
    assert got["id"] == seg["id"] and got["text"] == "Priya said yes."
    assert got["start_s"] == seg["start_s"] and got["edited_at"]
    assert s.get_note(note["id"])["updated_at"] > before
    assert [r["id"] for r in s.search_segments("Priya")] == [seg["id"]]
    assert s.search_segments("Line 1") == [] or all(r["id"] != seg["id"] for r in s.search_segments("Line 1"))


def test_an_empty_correction_or_an_unknown_line_changes_nothing(monkeypatch, tmp_path):
    isolate(monkeypatch)
    s = Store(tmp_path / "a.db")
    note = _meeting(s)
    seg = s.segments(note["id"])[0]
    assert line_edits.edit_line(s, note["id"], seg["id"], "   ") is False
    assert line_edits.edit_line(s, note["id"], "nope", "x") is False
    assert line_edits.edit_line(s, "other", seg["id"], "x") is False
    assert _texts(s, note["id"])[0] == "Line 0."


def test_lines_can_be_deleted_and_never_come_back(monkeypatch, tmp_path):
    isolate(monkeypatch)
    s = Store(tmp_path / "a.db")
    note = _meeting(s)
    segs = s.segments(note["id"])
    gone = line_edits.delete_lines(s, note["id"], [segs[1]["id"], segs[2]["id"], "not-a-line"])
    assert gone == 2
    assert _texts(s, note["id"]) == ["Line 0.", "Line 3."]
    assert s.search_segments("Line 2") == []
    s.add_segments(note["id"], [segs[1]])                       # a sync bringing it again
    assert _texts(s, note["id"]) == ["Line 0.", "Line 3."]


def test_a_correction_reaches_the_other_device_and_wins_over_its_later_edit(monkeypatch, tmp_path):
    isolate(monkeypatch)
    a, b = Store(tmp_path / "a.db"), Store(tmp_path / "b.db")
    note = _meeting(a)
    _sync(a, b)
    seg = a.segments(note["id"])[0]
    time.sleep(0.01)
    line_edits.edit_line(a, note["id"], seg["id"], "Corrected.")
    time.sleep(0.01)
    b.update_note(note["id"], title="Renamed on the other device")   # newer note, old words for the line
    b_changes = b.export_changes()
    a.import_changes(b_changes)                                   # it wins the note, not the line
    assert a.get_note(note["id"])["title"] == "Renamed on the other device"
    assert _texts(a, note["id"])[0] == "Corrected."
    _sync(a, b)
    assert _texts(b, note["id"])[0] == "Corrected."


def test_a_deletion_reaches_the_other_device(monkeypatch, tmp_path):
    isolate(monkeypatch)
    a, b = Store(tmp_path / "a.db"), Store(tmp_path / "b.db")
    note = _meeting(a)
    _sync(a, b)
    seg = a.segments(note["id"])[2]
    line_edits.delete_lines(a, note["id"], [seg["id"]])
    for _ in range(2):
        _sync(a, b)
    assert _texts(b, note["id"]) == ["Line 0.", "Line 1.", "Line 3."]
    assert _texts(a, note["id"]) == ["Line 0.", "Line 1.", "Line 3."]


def test_a_deleted_line_stays_gone_through_a_side_that_merges_lines_by_id(monkeypatch, tmp_path):
    """The account service keeps every line it was ever sent. It sends the
    deleted line again with the note; the note's list of dropped lines keeps
    it out on every device, including one that never had the meeting."""
    isolate(monkeypatch)
    a, b = Store(tmp_path / "a.db"), Store(tmp_path / "b.db")
    note = _meeting(a)
    held = {"segments": {}, "row": None}

    def push(store):
        for n in store.export_changes()["notes"]:
            for s in n["segments"]:
                held["segments"].setdefault(s["id"], s)
            if held["row"] is None or n["updated_at"] >= held["row"]["updated_at"]:
                held["row"] = n

    def pull(store):
        row = dict(held["row"], segments=list(held["segments"].values()))
        store.import_changes({"notes": [row]})

    push(a)
    seg = a.segments(note["id"])[1]
    line_edits.delete_lines(a, note["id"], [seg["id"]])
    push(a)
    pull(a)
    pull(b)                                                       # a device new to the meeting
    assert seg["id"] in held["segments"], "the service still has it"
    assert _texts(a, note["id"]) == ["Line 0.", "Line 2.", "Line 3."]
    assert _texts(b, note["id"]) == ["Line 0.", "Line 2.", "Line 3."]


def test_a_device_that_lost_the_list_sends_it_again(monkeypatch, tmp_path):
    """Another device edited the note before it heard of the deletion: its
    newer note carries no record of it. The device that deleted the line
    sees that and sends its list again."""
    isolate(monkeypatch)
    a, b = Store(tmp_path / "a.db"), Store(tmp_path / "b.db")
    note = _meeting(a)
    _sync(a, b)
    seg = a.segments(note["id"])[1]
    line_edits.delete_lines(a, note["id"], [seg["id"]])
    since = a.export_changes()["now"]
    time.sleep(0.01)
    b.update_note(note["id"], title="Edited before hearing")
    a.import_changes(b.export_changes())
    resent = [n for n in a.export_changes(since)["notes"] if n["id"] == note["id"]]
    assert resent and seg["id"] in resent[0]["dropped_lines"]


def test_dropped_lines_are_checked_when_pulled(monkeypatch, tmp_path):
    isolate(monkeypatch)
    a = Store(tmp_path / "a.db")
    note = _meeting(a)
    row = a.export_changes()["notes"][0]
    assert row["dropped_lines"] == []
    ok, bad = valid_rows({"notes": [dict(row, dropped_lines=["abc123"])]})
    assert bad == 0
    for wrong in ("abc", ["../x"], [1], ["a"] * 200_001):
        ok, bad = valid_rows({"notes": [dict(row, dropped_lines=wrong)]})
        assert bad == 1, wrong


def test_the_audio_under_a_deleted_stretch_is_silenced(monkeypatch, tmp_path):
    isolate(monkeypatch)
    s = Store(tmp_path / "a.db")
    note = s.create_note()
    folder = audio_dir(note["id"])
    for source in ("mic", "system"):
        (folder / (chunk_name(1, 0.0, source) + ".flac")).write_bytes(audioproc.to_flac(speech(20)))
    (folder / (chunk_name(1, 20.0, "mic") + ".flac")).write_bytes(audioproc.to_flac(speech(4)))
    s.add_segments(note["id"], [
        {"start_s": 1.0, "end_s": 4.0, "text": "Keep this.", "source": "mic"},
        {"start_s": 6.0, "end_s": 9.0, "text": "Off the record.", "source": "system"},
        {"start_s": 20.0, "end_s": 24.0, "text": "Also off the record.", "source": "mic"}])
    segs = s.segments(note["id"])
    line_edits.delete_lines(s, note["id"], [segs[1]["id"], segs[2]["id"]])
    for source in ("mic", "system"):                             # both sides of that moment
        audio = audioproc.read_audio(folder / (chunk_name(1, 0.0, source) + ".flac"))
        assert np.abs(audio[int(6.0 * 16000):int(9.0 * 16000)]).max() == 0
        assert np.abs(audio[int(1.0 * 16000):int(4.0 * 16000)]).max() > 0.05
    assert not (folder / (chunk_name(1, 20.0, "mic") + ".flac")).exists(), \
        "a chunk with nothing left in it goes"


def test_the_other_device_silences_its_audio_too(monkeypatch, tmp_path):
    """The meeting was recorded here and the stretch deleted on the phone."""
    isolate(monkeypatch)
    a, b = Store(tmp_path / "a.db"), Store(tmp_path / "b.db")
    note = _meeting(a)
    folder = audio_dir(note["id"])
    (folder / (chunk_name(1, 0.0, "mic") + ".flac")).write_bytes(audioproc.to_flac(speech(20)))
    _sync(a, b)
    seg = b.segments(note["id"])[2]                              # 10 to 14 s
    line_edits.delete_lines(b, note["id"], [seg["id"]], silence=False)
    _sync(b, a)
    audio = audioproc.read_audio(folder / (chunk_name(1, 0.0, "mic") + ".flac"))
    assert np.abs(audio[int(10.0 * 16000):int(14.0 * 16000)]).max() == 0


def test_a_deleted_meeting_takes_its_dropped_lines(monkeypatch, tmp_path):
    isolate(monkeypatch)
    s = Store(tmp_path / "a.db")
    note = _meeting(s)
    line_edits.delete_lines(s, note["id"], [s.segments(note["id"])[0]["id"]])
    s.delete_note(note["id"])
    row = [n for n in s.export_changes()["notes"] if n["id"] == note["id"]][0]
    assert row.get("dropped_lines", []) == []


# ── the Meetings page's calls ──────────────────────────────────────────────

import pytest  # noqa: E402


@pytest.fixture()
def ctl(tmp_path, monkeypatch):
    monkeypatch.setenv("WAFFLER_MEETINGS_HOME", str(tmp_path / "meetings"))
    monkeypatch.setenv("NATTER_NO_KEYRING", "1")
    for name in ("GROQ_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    from src import meetings_ctl
    monkeypatch.setattr(meetings_ctl, "_share_waffler_keys", lambda: None)
    c = meetings_ctl.MeetingsController()
    yield c
    c.shutdown()


def _call(ctl, method, path, body=None):
    from src import meetings_bridge
    return meetings_bridge.handle(ctl, method, path, body, waffler_theme="dark")


def test_the_page_can_correct_and_delete_lines(ctl):
    store = ctl._svc().store
    note = _meeting(store)
    segs = store.segments(note["id"])
    r = _call(ctl, "PATCH", f"/notes/{note['id']}/segments/{segs[0]['id']}", {"text": "Fixed."})
    assert r["status"] == 200 and r["body"]["segments"][0]["text"] == "Fixed."
    assert _call(ctl, "PATCH", f"/notes/{note['id']}/segments/{segs[0]['id']}", {"text": " "})["status"] == 400
    assert _call(ctl, "PATCH", f"/notes/{note['id']}/segments/nope", {"text": "x"})["status"] == 404
    r = _call(ctl, "POST", f"/notes/{note['id']}/segments/delete", {"ids": [segs[1]["id"], segs[2]["id"]]})
    assert r["status"] == 200 and [s["text"] for s in r["body"]["segments"]] == ["Fixed.", "Line 3."]
    assert _call(ctl, "POST", f"/notes/{note['id']}/segments/delete", {"ids": "x"})["status"] == 400
    assert _call(ctl, "POST", "/notes/missing/segments/delete", {"ids": ["a"]})["status"] == 404


def test_lines_are_not_deleted_while_that_meeting_records(ctl, monkeypatch):
    svc = ctl._svc()
    note = _meeting(svc.store)
    monkeypatch.setattr(svc, "state", lambda: {"recording": True, "note_id": note["id"]})
    seg = svc.store.segments(note["id"])[0]
    r = _call(ctl, "POST", f"/notes/{note['id']}/segments/delete", {"ids": [seg["id"]]})
    assert r["status"] == 409 and "recording" in r["body"]["detail"].lower()
    assert len(svc.store.segments(note["id"])) == 4


def test_a_deletion_is_never_stamped_older_than_the_note_it_follows(monkeypatch, tmp_path):
    """Sync keeps the newer copy of a note. Lines added to a note stamp it a
    millisecond ahead when the clock has not moved; a deletion made in that
    same millisecond must still be stamped after them, or the copy synced
    before it wins and the deleted line comes back. (The clock is held still
    here; on a real computer it sometimes is, for a millisecond.)"""
    isolate(monkeypatch)
    from meetings import store as store_module
    monkeypatch.setattr(store_module, "now_iso", lambda: "2026-10-02T08:30:00.000+00:00")
    s = Store(tmp_path / "a.db")
    note = _meeting(s)
    before = s.export_changes()["notes"][0]["updated_at"]
    line_edits.delete_lines(s, note["id"], [s.segments(note["id"])[1]["id"]])
    assert s.export_changes()["notes"][0]["updated_at"] > before
    before = s.export_changes()["notes"][0]["updated_at"]
    assert line_edits.edit_line(s, note["id"], s.segments(note["id"])[0]["id"], "Changed.")
    assert s.export_changes()["notes"][0]["updated_at"] > before
