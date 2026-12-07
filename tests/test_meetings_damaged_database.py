"""A damaged meetings database must not stop meetings for good, and the
person is told in plain words.

Found by the trust audit (Dec 2026): with meetings.db damaged (not a
database any more, or "malformed"), the engine could not start. Two quick
taps on the hotkey raised out of MeetingsController.toggle (the hotkey's
handler does not catch it), so nothing at all was said, and the window said
only "Try again.", which never helps. No meeting could be recorded until
someone found and deleted the file by hand.

Now the damaged file is kept beside a new one (meetings.db.damaged-<time>,
with its -wal and -shm), meetings record again, and the person is told once.
A database that is merely busy is never moved.
"""
import sqlite3

from _meeting_fakes import FastSource, isolate, wait_for
from meetings import paths
from meetings.service import Service

import meetings_ctl


def _ctl(monkeypatch):
    monkeypatch.setattr(meetings_ctl, "_share_waffler_keys", lambda: None)
    logged = []
    ctl = meetings_ctl.MeetingsController(log=logged.append)
    return ctl, logged


def test_a_damaged_database_is_set_aside_and_meetings_record_again(monkeypatch):
    isolate(monkeypatch)
    folder = paths.data_dir()
    rubbish = b"SQLite format 3\x00" + b"\x13" * 4000                              # a header and rubbish
    (folder / "meetings.db").write_bytes(rubbish)
    svc = Service(source_factory=lambda s: [FastSource("mic", per_pull=2.0)],
                  transcribe_backend=lambda a, p, m, l: [{"start": 0.2, "end": 1.0, "text": "Said."}])
    kept = sorted(p for p in folder.iterdir() if ".damaged-" in p.name)
    assert [p.read_bytes() for p in kept if not p.name.endswith(("-wal", "-shm"))] == [rubbish], \
        "the damaged file is kept as it was"
    assert any("damaged" in w for w in svc.state()["warnings"]), svc.state()["warnings"]
    note = svc.start_recording()
    svc.stop_recording()
    assert wait_for(lambda: svc.store.get_note(note["id"])["status"] == "ready", timeout=20)


def test_a_busy_database_is_never_moved(monkeypatch):
    isolate(monkeypatch)
    import meetings.service as service
    folder = paths.data_dir()

    class Busy:
        def __init__(self, *a, **k):
            raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(service, "Store", Busy)
    try:
        Service()
    except sqlite3.OperationalError:
        pass
    assert not [p for p in folder.iterdir() if ".damaged-" in p.name]


def test_the_hotkey_never_raises_when_the_engine_cannot_start(monkeypatch):
    isolate(monkeypatch)
    ctl, logged = _ctl(monkeypatch)

    def broken():
        raise sqlite3.OperationalError("disk I/O error")
    monkeypatch.setattr(ctl, "_svc", broken)
    result = ctl.toggle()                      # two quick taps
    assert result["ok"] is False
    assert "Try again" != result["error"] and "meeting" in result["error"].lower(), result["error"]
    assert "ok" in ctl.stop(), "Stop never raises either"
