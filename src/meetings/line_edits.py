"""Correcting and deleting a meeting's transcript lines.

Sync merges a note's lines by id and keeps both sides' (store.py), so a
line that is changed or removed here would simply come back from another
device, or from the account service, which keeps every line it was sent.
Two things stop that:

* A corrected line carries the time it was corrected (`edited_at` on the
  segment). When lines merge, the words with the later correction win, line
  by line, whichever side edited the note last; words never corrected
  follow the note as before.
* A deleted line's id is remembered (the store's `dropped_segments`, which
  writing a meeting down again also uses) and travels with its note as
  `dropped_lines`. A device that is told drops the line too and never takes
  it again, whatever else still sends it. A device that sees a newer copy
  of the note without its own list (edited elsewhere before the deletion
  reached it) sends the note again, list and all.

The audio under a deleted stretch is silenced, on whichever device holds it
(here, or later on the computer that recorded it when the deletion arrives),
so writing the meeting down again cannot bring the words back. Both sides
of that moment are silenced: a microphone with no headphones hears the
other side too. A chunk with nothing left in it is removed.
"""
from __future__ import annotations

import os
import re

import numpy as np

MAX_DROPPED = 200_000          # ids in one note's list, as sync accepts it

_CHUNK = re.compile(r"s(\d+)_(\d+)_(\w+?)(\.wait)?\.flac$")


def _now() -> str:
    from .store import now_iso
    return now_iso()


def edit_line(store, note_id: str, segment_id: str, text: str) -> bool:
    """New words for one line. Its id, times and source stay. False when
    the words are empty or the line is not this note's."""
    text = " ".join(str(text or "").split())
    if not text or not isinstance(segment_id, str):
        return False
    with store._write:
        if not store._is_live(note_id):
            return False
        ts = _now()
        if not store.db.execute("UPDATE segments SET text=?, edited_at=? WHERE id=? AND note_id=?",
                                (text, ts, segment_id, note_id)).rowcount:
            return False
        store.db.execute("DELETE FROM segments_fts WHERE segment_id=?", (segment_id,))
        store.db.execute("INSERT INTO segments_fts(segment_id,note_id,text) VALUES(?,?,?)",
                         (segment_id, note_id, text))
        store.db.execute("UPDATE notes SET updated_at=? WHERE id=?", (store._touched(note_id), note_id))
    return True


def delete_lines(store, note_id: str, segment_ids, silence: bool = True) -> int:
    """Remove these lines from the note for good. Returns how many went.
    `silence`: the audio under them is silenced too (tests turn it off to
    play two devices on one disk)."""
    ids = [i for i in dict.fromkeys(segment_ids or []) if isinstance(i, str)]
    if not ids:
        return 0
    with store._write:
        if not store._is_live(note_id):
            return 0
        spans = _drop(store, note_id, ids)
        if spans:
            store.db.execute("UPDATE notes SET updated_at=? WHERE id=?", (store._touched(note_id), note_id))
    store._settle()
    if silence and spans:
        silence_audio(note_id, spans)
    return len(spans)


def _drop(store, note_id: str, ids: list[str]) -> list[tuple[float, float]]:
    """Remove the lines that are here and remember every id. Call with
    _write held. Returns the time spans of the lines removed."""
    spans = []
    for i in range(0, len(ids), 500):
        part = ids[i:i + 500]
        marks = ",".join("?" * len(part))
        spans += [(float(r["start_s"]), float(r["end_s"])) for r in store.db.execute(
            f"SELECT start_s,end_s FROM segments WHERE note_id=? AND id IN ({marks})", (note_id, *part))]
        store.db.execute(f"DELETE FROM segments WHERE note_id=? AND id IN ({marks})", (note_id, *part))
        store.db.execute(f"DELETE FROM segments_fts WHERE note_id=? AND segment_id IN ({marks})",
                         (note_id, *part))
        store.db.executemany("INSERT OR IGNORE INTO dropped_segments(id,note_id) VALUES(?,?)",
                             [(x, note_id) for x in part])
    return spans


def dropped(store, note_id: str) -> list[str]:
    return [r[0] for r in store.db.execute(
        "SELECT id FROM dropped_segments WHERE note_id=? ORDER BY id", (note_id,))]


def take_dropped(store, note_id: str, incoming) -> bool:
    """Another device's list of a note's deleted lines (`dropped_lines`, or
    None when it sent none). Those lines go here too, audio and all. True
    when this computer knows of deletions the list lacks, so the note must
    be sent again. Call with _write held."""
    if not isinstance(incoming, list):
        return False
    theirs = {i for i in incoming if isinstance(i, str)}
    mine = set(dropped(store, note_id))
    new = sorted(theirs - mine)
    if new:
        spans = _drop(store, note_id, new)
        if spans:
            silence_audio(note_id, spans)
    return bool(mine - theirs)


def silence_audio(note_id: str, spans: list[tuple[float, float]]) -> None:
    """Silence every kept chunk of the note's audio over these spans (on the
    note's clock). Never raises: the lines are gone whatever happens here."""
    try:
        import soundfile as sf

        from .paths import data_dir, safe_note_id
        from .audioproc import RATE, to_flac
        folder = data_dir() / "audio" / safe_note_id(note_id)
        if not folder.is_dir():
            return
        for f in sorted(folder.iterdir()):
            m = _CHUNK.match(f.name)
            if not m:
                continue
            start = int(m.group(2)) / 1000
            try:
                info = sf.info(str(f))
                length = info.frames / info.samplerate
                if not any(a < start + length and b > start for a, b in spans):
                    continue
                audio, rate = sf.read(str(f), dtype="float32", always_2d=False)
                if audio.ndim > 1:
                    audio = audio.mean(axis=1)
                for a, b in spans:
                    lo, hi = max(0, int((a - start) * rate)), min(len(audio), int(np.ceil((b - start) * rate)))
                    if hi > lo:
                        audio[lo:hi] = 0.0
                if not np.any(np.abs(audio) > 1e-4):
                    f.unlink(missing_ok=True)
                    continue
                if rate != RATE:
                    from .audioproc import resample
                    audio = resample(audio, rate)
                tmp = f.with_name(f.name + ".tmp")
                with open(tmp, "wb") as fh:
                    fh.write(to_flac(audio))
                    fh.flush()
                    os.fsync(fh.fileno())
                tmp.replace(f)
            except Exception:  # noqa: BLE001 - one chunk that cannot be read stops nothing else
                continue
    except Exception:  # noqa: BLE001
        pass
