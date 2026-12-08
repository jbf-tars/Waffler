"""Delete all my data, against everything the merged branches keep.

Found by the integration check of one-app (8 Dec 2026). Meetings round two
holds a recording's audio in the system's temporary folder when the disk is
full (src/meetings/recorder.held_dir), to be saved with its meeting later;
"Delete all my data" never looked there. A meeting's held audio then stayed
in the temporary folder after the delete, and on the next start
(Service._take_held) it was moved into the meetings folder as the audio of a
meeting that no longer existed: kept on the disk for good, where nothing
shows it and nothing deletes it. A deleted meeting's held audio already went
(a tombstone); a wiped meeting has no row at all, and was missed.

The rest checks, in one place, that every table and file the merged branches
added goes with Delete all my data: where it went (note_route), the notes'
links (note_links), parts set aside (aside_chunks), people known by voice,
Loose Ends (loose_ends.json), the checks before a meeting
(meeting_checks.json), a dictation's take written to disk while it records
(debug_audio/spool) and live words (never kept: nothing to delete).

Temporary folders only: no real data, no network.
"""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import privacy_data as P                                                      # noqa: E402
from src.meetings import audioproc, recorder as rec                           # noqa: E402
from src.meetings.paths import audio_dir                                      # noqa: E402
from src.meetings.recorder import chunk_name                                  # noqa: E402
from src.meetings.store import Store                                          # noqa: E402

RATE = 16000


def _speech(seconds):
    import numpy as np
    t = np.arange(int(seconds * RATE)) / RATE
    return (0.2 * np.sin(2 * np.pi * 220 * t) * (np.sin(2 * np.pi * 0.8 * t) > -0.3)).astype(np.float32)


@pytest.fixture
def data(tmp_path, monkeypatch):
    d = tmp_path / "data"
    d.mkdir()
    monkeypatch.setenv("WAFFLER_DATA_DIR", str(d))
    monkeypatch.setenv("WAFFLER_MEETINGS_HOME", str(d / "meetings"))
    monkeypatch.setenv("NATTER_NO_KEYRING", "1")
    return d


@pytest.fixture
def held(tmp_path, monkeypatch):
    folder = tmp_path / "held"
    monkeypatch.setenv("WAFFLER_HELD_DIR", str(folder))
    return folder


def _held_file(held: Path, note_id: str, at: float = 0.0) -> Path:
    (held / note_id).mkdir(parents=True, exist_ok=True)
    f = held / note_id / (chunk_name(1, at, "mic") + ".wait.flac")
    f.write_bytes(audioproc.to_flac(_speech(5.0)))
    return f


# ── audio held in the temporary folder ──────────────────────────────────────

def test_audio_held_in_the_temporary_folder_goes_with_delete_all_my_data(data, held):
    store = Store()
    nid = store.create_note(title="Zanzibarbudget review")["id"]
    _held_file(held, nid)
    store.close()
    assert P.delete_my_data(data) == {"ok": True, "failed": []}
    assert not list(held.rglob("*.flac")), "a meeting's audio was left in the temporary folder"


def test_held_audio_of_a_meeting_that_is_gone_never_comes_back_on_the_next_start(data, held):
    """A wiped meeting has no row (no tombstone): its held audio must not be
    moved into the meetings folder as the audio of a meeting nobody has."""
    from src.meetings.service import Service
    store = Store()
    nid = store.create_note(title="Zanzibarbudget review")["id"]
    store.wipe()
    _held_file(held, nid)
    Service(store=store, source_factory=lambda *a, **k: None)
    assert not list(held.rglob("*.flac"))
    assert not list((data / "meetings" / "audio").rglob("*.flac")), "an orphan recording was kept"


def test_the_held_folder_found_for_a_data_folder_is_the_one_the_engine_uses(data, monkeypatch):
    monkeypatch.delenv("WAFFLER_HELD_DIR", raising=False)
    assert rec.held_dir(data / "meetings") == rec.held_dir()
    assert rec.held_dir(data.parent / "other" / "meetings") != rec.held_dir()


# ── every table and file the merged branches added ──────────────────────────

def test_every_new_table_and_file_goes(data, held):
    from src.meetings import route
    store = Store()
    nid = store.create_note(title="Zanzibarbudget review")["id"]
    store.start_session(nid)
    route.note(store, nid, route.HEARD, "groq")                              # where it went
    store.db.execute("CREATE TABLE IF NOT EXISTS note_links (note_id TEXT NOT NULL, line TEXT NOT NULL, "
                     "segments TEXT NOT NULL, PRIMARY KEY(note_id, line))")
    store.db.execute("INSERT INTO note_links VALUES(?,?,?)", (nid, "marmaladeforecast agreed", "[]"))
    store.mark_aside(nid, chunk_name(1, 0.0, "mic"), "")                     # a part set aside
    store.close()
    (data / "loose_ends.json").write_text(json.dumps({"items": [{"quote": "I'll send the pomegranatesecret"}]}))
    (data / "meeting_checks.json").write_text(json.dumps([{"verdict": "ready"}]))
    spool = data / "debug_audio" / "spool" / "take-1"
    spool.mkdir(parents=True)
    (spool / "seg-000001.pcm").write_bytes(b"\x01\x02" * 100)
    _held_file(held, nid)

    assert P.delete_my_data(data) == {"ok": True, "failed": []}

    after = Store()
    for table in ("note_route", "note_links", "aside_chunks", "notes", "segments", "sessions"):
        assert after.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0, table
    after.close()
    for name in ("loose_ends.json", "meeting_checks.json"):
        assert not (data / name).exists(), name
    assert not (data / "debug_audio").exists()
    assert not list(held.rglob("*.flac"))


def test_live_words_keep_nothing_to_delete():
    """Live words are held in memory only, never in a table or a file
    (src/meetings/live.py): the store's schema has no place for them."""
    src = (ROOT / "src" / "meetings" / "live.py").read_text()
    assert "INSERT" not in src and "open(" not in src and "write_text" not in src
