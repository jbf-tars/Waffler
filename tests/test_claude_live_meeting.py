"""Claude reading a meeting that is still being recorded (src/claude_connector.py).

The connector is a process of its own, apart from the Waffler that records,
so it can only read what that Waffler has stored so far: the meeting marked
as recording, its open recording, and the transcript's lines written down
about every half minute. These tests put such a meeting in a store of their
own, the way the recorder leaves it, and read it through the tools. They also
hold the connector to only reading: it never writes to the meetings database
and never waits for a Waffler that is writing to it.
"""
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src import claude_connector as cc          # noqa: E402
from src.meetings.store import Store            # noqa: E402

LAST = "So the launch moves to the ninth of March."


def call(name, **arguments):
    reply = cc.call_tool(name, arguments)
    return json.loads(reply["content"][0]["text"]), reply["isError"]


def ago(minutes: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat(timespec="milliseconds")


def waffler_is_open(data: Path, pid: int | None = None) -> None:
    """Waffler's one-copy lock file, with the process id it writes there."""
    (data / "single-instance.lock").write_text(f"{pid or os.getpid()}\n", encoding="utf-8")


def gone_pid() -> int:
    """The number of a process that has ended."""
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    return child.pid


def begin_recording(store: Store, note_id: str, minutes_ago: float) -> dict:
    """What the recorder does when a recording starts (recorder.py _start),
    with the recording begun `minutes_ago`."""
    session = store.start_session(note_id)
    store.update_note(note_id, status="recording", error="")
    store.db.execute("UPDATE sessions SET started_at=? WHERE id=?", (ago(minutes_ago), session["id"]))
    return session


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A finished meeting from yesterday, and a meeting being recorded for
    12.5 minutes whose words are written down up to 11:30. Waffler is open."""
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setenv("WAFFLER_DATA_DIR", str(data))
    monkeypatch.delenv("WAFFLER_MEETINGS_HOME", raising=False)
    store = Store()
    done = store.create_note(title="Supplier call")["id"]
    store.add_segments(done, [{"source": "mic", "start_s": 0.0, "end_s": 3.0, "text": "When does the quote come?"}])
    store.update_note(done, summary="## Quote\n- Tuesday.", status="ready", duration_s=300)
    store.db.execute("UPDATE notes SET created_at=? WHERE id=?", (ago(24 * 60), done))

    live = store.create_note()["id"]
    begin_recording(store, live, 12.5)
    lines = []
    for i in range(23):
        lines.append({"source": "mic", "start_s": i * 30.0, "end_s": i * 30.0 + 5, "text": f"Point number {i} from me."})
        lines.append({"source": "system", "start_s": i * 30.0 + 10, "end_s": i * 30.0 + 15,
                      "text": f"Answer number {i} from them."})
    lines.append({"source": "system", "start_s": 685.0, "end_s": 690.0, "text": LAST})
    store.add_segments(live, lines)
    store.update_note(live, my_notes="ask about the date")
    waffler_is_open(data)
    yield {"data": data, "store": store, "live": live, "done": done}
    store.close()


# ── the meeting being recorded ──────────────────────────────────────────────

def test_the_meeting_being_recorded_comes_with_its_words_so_far(home):
    body, err = call("get_current_meeting")
    assert not err and "data" in body["content_advisory"]
    m = body["meeting"]
    assert m["id"] == home["live"] and m["recording"] is True and m["status"] == "recording"
    assert 12.4 <= m["recorded_so_far_minutes"] <= 13.0
    assert m["transcript_reaches_minutes"] == 11.5
    assert "duration_minutes" not in m                     # it is still growing
    assert m["unfinished"].startswith("Still being recorded")
    assert "11:30" in m["unfinished"] and "only when the recording ends" in m["unfinished"]
    assert m["ai_notes"] == "" and m["my_notes"] == "ask about the date"
    lines = m["transcript"].splitlines()
    assert lines[0] == "[00:00] Me: Point number 0 from me."
    assert lines[-1] == f"[11:25] Them: {LAST}"            # newest last
    assert "earlier_words_left_out" not in m


def test_words_stored_a_moment_ago_are_there_at_once(home):
    first, _ = call("get_current_meeting")
    home["store"].add_segments(home["live"], [
        {"source": "mic", "start_s": 700.0, "end_s": 704.0, "text": "Fine by me, the ninth it is."}])
    then, _ = call("get_current_meeting")
    assert "the ninth it is" not in first["meeting"]["transcript"]
    assert then["meeting"]["transcript"].splitlines()[-1] == "[11:40] Me: Fine by me, the ninth it is."
    assert then["meeting"]["transcript_reaches_minutes"] > first["meeting"]["transcript_reaches_minutes"]


def test_last_minutes_gives_the_newest_words_written_down(home):
    """Counted back from the newest words (11:30), not from now (12:30): the
    last half minute or so is not written down yet, and "the last minute"
    must not come back empty because of it."""
    body, err = call("get_current_meeting", last_minutes=2)
    m = body["meeting"]
    assert not err and m["transcript_from"] == "09:30"
    assert LAST in m["transcript"] and "Point number 5 from me" not in m["transcript"]
    assert m["transcript"].splitlines()[0] == "[09:30] Me: Point number 19 from me."
    assert call("get_current_meeting", last_minutes=0.1)[0]["meeting"]["transcript"] == f"[11:25] Them: {LAST}"
    assert call("get_current_meeting", last_minutes="soon")[1] is True       # not a number: said so
    assert "Point number 0" in call("get_current_meeting", last_minutes=0)[0]["meeting"]["transcript"]


def test_a_long_meeting_keeps_its_newest_words(home, monkeypatch):
    monkeypatch.setattr(cc, "CURRENT_MAX_CHARS", 200)
    m = call("get_current_meeting")[0]["meeting"]
    assert len(m["transcript"]) <= 200 and m["transcript"].endswith(LAST)
    assert "get_meeting_transcript" in m["earlier_words_left_out"]


def test_the_other_tools_mark_it_and_give_its_words_so_far(home):
    latest = call("get_latest_meeting")[0]["meeting"]
    assert latest["id"] == home["live"] and latest["recording"] is True
    assert latest["transcript"].endswith(LAST) and latest["unfinished"].startswith("Still being recorded")

    found = call("search_meetings")[0]["meetings"]
    assert [f["id"] for f in found] == [home["live"], home["done"]]
    assert found[0]["recording"] is True and "recorded_so_far_minutes" in found[0]
    assert "recording" not in found[1] and found[1]["duration_minutes"] == 5.0    # finished: as before
    assert [f["id"] for f in call("search_meetings", keywords=["ninth march"])[0]["meetings"]] == [home["live"]]

    read = call("get_meetings", meeting_ids=[home["live"], home["done"]])[0]["meetings"]
    assert read[0]["recording"] is True and read[0]["has_transcript"] is True
    assert "unfinished" not in read[1]

    page, err = call("get_meeting_transcript", meeting_id=home["live"], include_timestamps=True)
    assert not err and page["recording"] is True and page["transcript"].endswith(LAST)
    assert page["unfinished"].startswith("Still being recorded") and "transcript_unavailable" not in page

    said = call("search_transcripts", keywords=["ninth", "quote"])[0]["passages"]
    by_meeting = {p["meeting_id"]: p for p in said}
    assert by_meeting[home["live"]]["recording"] is True and by_meeting[home["live"]]["at"] == "11:25"
    assert "recording" not in by_meeting[home["done"]]


def test_a_meeting_with_nothing_written_down_yet_says_why(home):
    store = home["store"]
    store.update_note(home["live"], status="ready")
    fresh = store.create_note()["id"]
    begin_recording(store, fresh, 0.3)
    m = call("get_current_meeting")[0]["meeting"]
    assert m["id"] == fresh and m["recording"] is True and m["transcript"] == ""
    assert "Nothing is written down yet" in m["unfinished"] and "under a minute" in m["unfinished"]
    page = call("get_meeting_transcript", meeting_id=fresh)[0]
    assert page["transcript_unavailable"] == "recording_in_progress" and page["recording"] is True


def test_trouble_writing_it_down_is_passed_on(home):
    home["store"].update_note(home["live"], touch=False, error="The transcription service didn't answer.")
    m = call("get_current_meeting")[0]["meeting"]
    assert m["problem"] == "The transcription service didn't answer."


def test_a_resumed_meeting_being_recorded_is_the_latest_one(home):
    store = home["store"]
    store.update_note(home["live"], status="ready")
    old = store.create_note(title="Planning")["id"]
    store.db.execute("UPDATE notes SET created_at=? WHERE id=?", (ago(3 * 24 * 60), old))
    first = store.start_session(old)
    store.add_segments(old, [{"source": "mic", "start_s": 0.0, "end_s": 290.0, "text": "The first part."}])
    store.end_session(first["id"], old, 300.0)
    store.update_note(old, status="ready", summary="## First part\n- Done.")
    again = begin_recording(store, old, 2.0)
    assert again["n"] == 2 and again["offset_s"] == 300.0
    store.add_segments(old, [{"source": "mic", "start_s": 310.0, "end_s": 315.0, "text": "And now part two.", "session_n": 2}])
    latest = call("get_latest_meeting")[0]["meeting"]
    assert latest["id"] == old and latest["recording"] is True
    assert 6.9 <= latest["recorded_so_far_minutes"] <= 7.5          # both recordings of it
    assert latest["unfinished"].endswith(cc.OLD_NOTES.strip())
    assert latest["transcript"].endswith("And now part two.")


def test_nothing_being_recorded_is_said_plainly(home):
    home["store"].update_note(home["live"], status="ready")
    body, err = call("get_current_meeting")
    assert not err and body == {"recording": False, "message": cc.NOT_RECORDING}
    assert call("get_latest_meeting")[0]["meeting"].get("recording") is None


def test_a_meeting_whose_notes_are_being_written_says_so(home):
    home["store"].update_note(home["live"], status="processing")
    m = call("get_meetings", meeting_ids=[home["live"]])[0]["meetings"][0]
    assert m["unfinished"] == cc.FINISHING and "recording" not in m
    assert call("get_current_meeting")[0]["recording"] is False


@pytest.mark.skipif(os.name == "nt", reason="Windows keeps no process id in the lock file")
def test_a_recording_waffler_closed_during_is_not_called_live(home):
    waffler_is_open(home["data"], gone_pid())                     # Waffler quit hard mid-meeting
    assert call("get_current_meeting")[0] == {"recording": False, "message": cc.NOT_RECORDING}
    m = call("get_latest_meeting")[0]["meeting"]
    assert m["id"] == home["live"] and m["recording"] is False
    assert m["unfinished"] == cc.CLOSED_DURING and m["duration_minutes"] == 11.5
    assert "recorded_so_far_minutes" not in m
    assert call("search_transcripts", keywords=["ninth"])[0]["passages"][0].get("recording") is None
    home["store"].update_note(home["done"], status="recording")   # one with no words, also cut short
    page = call("get_meeting_transcript", meeting_id=home["done"])[0]
    assert page["unfinished"] == cc.CLOSED_DURING
    blank = home["store"].create_note()["id"]
    begin_recording(home["store"], blank, 5)
    assert call("get_meeting_transcript", meeting_id=blank)[0]["transcript_unavailable"] == "no_transcript"


@pytest.mark.skipif(os.name == "nt", reason="Windows keeps no process id in the lock file")
def test_whether_waffler_is_open_comes_from_its_lock_file_alone(home):
    lock = home["data"] / "single-instance.lock"
    assert cc._waffler_open() is True                              # this process stands in for it
    lock.write_text(f"{gone_pid()}\n")
    assert cc._waffler_open() is False
    lock.write_text("not a number")
    assert cc._waffler_open() is None                              # can't tell: the meeting's mark is believed
    lock.unlink()
    assert cc._waffler_open() is None
    assert call("get_current_meeting")[0]["meeting"]["recording"] is True


# ── privacy ─────────────────────────────────────────────────────────────────

def test_a_meeting_deleted_while_recording_gives_nothing(home):
    home["store"].delete_note(home["live"])
    assert call("get_current_meeting")[0] == {"recording": False, "message": cc.NOT_RECORDING}
    assert call("get_meeting_transcript", meeting_id=home["live"])[0] == {"error": "Meeting not found."}
    assert call("get_meetings", meeting_ids=[home["live"]])[0]["not_found"] == [home["live"]]
    assert call("search_transcripts", keywords=["ninth"])[0]["count"] == 0
    assert call("get_latest_meeting")[0]["meeting"]["id"] == home["done"]


def test_no_audio_and_the_advisory_on_everything_it_says(home):
    body = call("get_current_meeting")[0]
    assert body["content_advisory"] == cc.ADVISORY
    text = json.dumps(body)
    assert ".flac" not in text and "audio" not in json.dumps(body["meeting"]).lower()


# ── only reading, never in the way of a recording ───────────────────────────

def _fingerprint(data: Path) -> dict:
    folder = data / "meetings"
    return {name: hashlib.sha256((folder / name).read_bytes()).hexdigest()
            for name in ("meetings.db", "meetings.db-wal") if (folder / name).exists()}


def test_the_tools_that_read_never_write_to_the_database(home):
    store = home["store"]
    store.db.execute("SELECT 1").fetchone()                        # Waffler holds it open, as when it records
    before = _fingerprint(home["data"])
    assert "meetings.db-wal" in before
    for name, args in (("get_current_meeting", {}), ("get_current_meeting", {"last_minutes": 1}),
                       ("get_latest_meeting", {}), ("search_meetings", {}),
                       ("search_meetings", {"keywords": ["march"]}),
                       ("get_meetings", {"meeting_ids": [home["live"], home["done"]]}),
                       ("get_meeting_transcript", {"meeting_id": home["live"]}),
                       ("get_meeting_transcript", {"meeting_id": home["live"], "include_timestamps": True}),
                       ("search_transcripts", {"keywords": ["ninth"]}), ("list_meeting_folders", {})):
        assert cc.call_tool(name, args)["isError"] is False, name
    assert _fingerprint(home["data"]) == before
    # The check can see a write: opening it as Waffler does (templates, columns) changes it.
    cc._store().close()
    assert _fingerprint(home["data"]) != before


def test_waffler_writing_at_that_moment_is_never_waited_for(home):
    writer = sqlite3.connect(home["store"].path, timeout=1, isolation_level=None)
    writer.execute("BEGIN IMMEDIATE")                              # the recorder storing a chunk's lines
    writer.execute("INSERT INTO segments(id,note_id,session_n,source,start_s,end_s,text,created_at) "
                   "VALUES('new1',?,1,'mic',720,724,'Not stored yet.','x')", (home["live"],))
    started = time.monotonic()
    body, err = call("get_current_meeting")
    assert not err and time.monotonic() - started < 2.0
    assert "Not stored yet." not in body["meeting"]["transcript"]   # half-written: not seen
    writer.execute("COMMIT")
    writer.close()
    assert call("get_current_meeting")[0]["meeting"]["transcript"].endswith("Not stored yet.")


def test_as_claude_starts_it_while_waffler_holds_the_database(home):
    """The real thing: `app.py --mcp` in a process of its own, while this
    process (standing in for the Waffler that records) is in the middle of
    storing lines. The old way of opening waited on that write lock for up to
    30 seconds and then failed."""
    writer = sqlite3.connect(home["store"].path, timeout=1, isolation_level=None)
    writer.execute("BEGIN IMMEDIATE")
    try:
        env = {**os.environ, "WAFFLER_DATA_DIR": str(home["data"])}
        msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                 "params": {"name": "get_current_meeting", "arguments": {"last_minutes": 1}}}]
        started = time.monotonic()
        done = subprocess.run([sys.executable, str(ROOT / "app.py"), "--mcp"],
                              input="".join(json.dumps(m) + "\n" for m in msgs).encode(),
                              capture_output=True, env=env, timeout=60)
        took = time.monotonic() - started
    finally:
        writer.execute("ROLLBACK")
        writer.close()
    assert done.returncode == 0
    reply = json.loads(done.stdout.splitlines()[1])
    assert reply["result"]["isError"] is False
    body = json.loads(reply["result"]["content"][0]["text"])
    assert body["meeting"]["recording"] is True and body["meeting"]["transcript"].endswith(LAST)
    assert took < 25


def test_with_no_database_yet_there_is_simply_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("WAFFLER_DATA_DIR", str(tmp_path / "empty"))
    monkeypatch.delenv("WAFFLER_MEETINGS_HOME", raising=False)
    assert call("get_current_meeting")[0] == {"recording": False, "message": cc.NOT_RECORDING}
    assert call("search_meetings")[0]["count"] == 0


def test_a_database_an_update_has_not_opened_yet_is_brought_up_to_date_first(home):
    """A column this Waffler reads that the database lacks (Waffler not yet
    opened since an update): opened as Waffler opens it, which adds it."""
    store = home["store"]
    store.db.execute("ALTER TABLE segments DROP COLUMN speaker")
    page, err = call("get_meeting_transcript", meeting_id=home["live"])
    assert not err and page["transcript"].endswith(LAST)
    assert "speaker" in store._columns("segments")
