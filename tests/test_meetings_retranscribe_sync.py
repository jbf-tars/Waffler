"""Writing a meeting down again does not double its transcript on the other
devices after sync. Sync merges lines by id and keeps both sides', so the
old lines, under their old ids, stayed beside the new ones everywhere
(waffler-reliability.md, defect 10). Now a note carries `transcript_rev`:
a pulled note with a newer one replaces its lines instead of merging, and a
device that dropped lines never takes them back. Notes without it (every
note synced so far, and what older devices send) merge as before."""
import time

from _meeting_fakes import isolate, speech
from meetings import audioproc
from meetings.paths import audio_dir
from meetings.recorder import chunk_name, retranscribe
from meetings.store import Store


def _sync(a, b, strip=False):
    """Both ways, as through a hub. `strip`: the other side does not know
    transcript_rev yet (an older account service or device)."""
    def carry(changes):
        if strip:
            for n in changes["notes"]:
                n.pop("transcript_rev", None)
        return changes
    b.import_changes(carry(a.export_changes()))
    a.import_changes(carry(b.export_changes()))


def _meeting(a):
    note = a.create_note(template_id="general")
    for i, start in enumerate((0.0, 20.0)):
        (audio_dir(note["id"]) / (chunk_name(1, start, "mic") + ".flac")).write_bytes(
            audioproc.to_flac(speech(20)))
        a.add_segments(note["id"], [{"start_s": start + 1, "end_s": start + 3, "text": f"Old line {i}.",
                                     "source": "mic", "session_n": 1}])
    return note


def again(audio, provider, model, language):
    return [{"start": 0.5, "end": 2.0, "text": "New line."}]


def test_writing_it_down_again_does_not_double_it_elsewhere(monkeypatch, tmp_path):
    isolate(monkeypatch)
    a, b = Store(tmp_path / "a.db"), Store(tmp_path / "b.db")
    note = _meeting(a)
    _sync(a, b)
    assert len(b.segments(note["id"])) == 2
    retranscribe(a, note["id"], backend=again)
    for _ in range(2):
        _sync(a, b)
        _sync(a, b)
    texts_a = [s["text"] for s in a.segments(note["id"])]
    texts_b = [s["text"] for s in b.segments(note["id"])]
    assert texts_a == ["New line.", "New line."]
    assert texts_b == texts_a, "the other device has the new transcript and only that"


def test_the_old_lines_never_come_back_through_a_side_that_still_merges(monkeypatch, tmp_path):
    isolate(monkeypatch)
    a, hub = Store(tmp_path / "a.db"), Store(tmp_path / "hub.db")
    note = _meeting(a)
    _sync(a, hub, strip=True)
    retranscribe(a, note["id"], backend=again)
    for _ in range(3):
        _sync(a, hub, strip=True)
    assert [s["text"] for s in a.segments(note["id"])] == ["New line.", "New line."], \
        "the old lines the hub still holds are not taken back"


def test_tidied_lines_reach_the_other_device(monkeypatch, tmp_path):
    isolate(monkeypatch)
    a, b = Store(tmp_path / "a.db"), Store(tmp_path / "b.db")
    note = _meeting(a)
    _sync(a, b)
    seg = a.segments(note["id"])[0]
    time.sleep(0.01)                  # an edit a moment later: times are kept to the millisecond
    assert a.retext_segments(note["id"], [(seg["id"], seg["text"], "Old line zero, tidied.")]) == 1
    _sync(a, b)
    assert [s["text"] for s in b.segments(note["id"])][0] == "Old line zero, tidied."
    assert [h["note_id"] for h in b.search_segments("tidied")] == [note["id"]], "search follows"


def test_notes_synced_before_this_still_merge_as_before(monkeypatch, tmp_path):
    isolate(monkeypatch)
    a, b = Store(tmp_path / "a.db"), Store(tmp_path / "b.db")
    note = _meeting(a)
    changes = a.export_changes()
    for n in changes["notes"]:
        n.pop("transcript_rev", None)                 # as an older device sends it
    b.import_changes(changes)
    b.add_segments(note["id"], [{"start_s": 50, "end_s": 51, "text": "From the phone.", "source": "mic"}])
    _sync(a, b)
    assert len(a.segments(note["id"])) == 3 and len(b.segments(note["id"])) == 3


def test_an_old_database_gains_the_column(tmp_path):
    import sqlite3
    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.executescript("""CREATE TABLE notes (id TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '',
      title_locked INTEGER NOT NULL DEFAULT 0, my_notes TEXT NOT NULL DEFAULT '',
      summary TEXT NOT NULL DEFAULT '', template_id TEXT NOT NULL DEFAULT 'general', folder_id TEXT,
      status TEXT NOT NULL DEFAULT 'idle', error TEXT NOT NULL DEFAULT '',
      duration_s REAL NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
      deleted INTEGER NOT NULL DEFAULT 0);
      INSERT INTO notes(id,created_at,updated_at) VALUES('0123456789abcdef0123456789abcdef','2026-01-01','2026-01-01');""")
    con.commit()
    con.close()
    s = Store(path)
    assert s.get_note("0123456789abcdef0123456789abcdef")["transcript_rev"] == ""
