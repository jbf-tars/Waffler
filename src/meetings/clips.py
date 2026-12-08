"""A moment of a meeting's kept audio, for the Meetings page to play: press a
line of the transcript, or the quote behind a line of the notes, and hear
what was really said there.

A meeting's audio is kept beside the database as chunks, one file a source
(recorder.py chunk_name: s<recording>_<start in ms>_<source>.flac, and
.wait.flac while a chunk is not yet written down), each placed on the
meeting's clock by its name. Silence was never kept, so a stretch with no
chunk is silence, and a line deleted by hand is already silent in its file
(line_edits.py). This module only reads those files: it never writes,
moves or deletes one.

What the page gets is a short WAV (16 kHz, mono), which every web view
plays, made louder up to four times when the whole stretch is quiet, so a
soft voice on a call can be heard. Nothing else is changed in it.
"""
from __future__ import annotations

import io
import re
import wave
from pathlib import Path

import numpy as np

from .paths import data_dir, safe_note_id

RATE = 16000
MAX_CLIP_S = 45.0          # the longest stretch one call returns
SOURCES = ("mic", "system")
_CHUNK = re.compile(r"s(\d+)_(\d+)_(mic|system)(?:\.wait)?\.flac$")
_FADE_S = 0.012            # in and out at the edges, so the stretch starts and ends without a click
_LOUDER_UP_TO = 4.0
_PEAK = 0.7


def _folder(note_id: str) -> Path:
    """The meeting's audio folder, without making one (paths.audio_dir would)."""
    return data_dir() / "audio" / safe_note_id(note_id)


# A chunk is never longer than this (recorder.CHUNK_MAX_S is 28 s): a file
# that starts earlier than this before a stretch cannot reach into it, so a
# long meeting's hundreds of files are not all opened for one moment.
_REACH_S = 120.0


def chunks(note_id: str, start_s: float | None = None,
           end_s: float | None = None) -> list[tuple[str, float, float, Path]]:
    """[(source, start_s, end_s, file)] for the meeting's kept audio, in
    order; with a stretch given, only the files that may reach into it. A
    file that cannot be read is left out."""
    try:
        folder = _folder(note_id)
    except ValueError:
        return []
    if not folder.is_dir():
        return []
    import soundfile as sf
    out = []
    for f in folder.glob("s*_*.flac"):
        m = _CHUNK.match(f.name)
        if not m:
            continue
        start = int(m.group(2)) / 1000.0
        if (end_s is not None and start >= end_s) or (start_s is not None and start < start_s - _REACH_S):
            continue
        try:
            info = sf.info(str(f))
            length = info.frames / float(info.samplerate or RATE)
        except Exception:  # noqa: BLE001
            continue
        out.append((m.group(3), start, start + length, f))
    return sorted(out, key=lambda c: (c[1], c[0]))


def any_kept(note_id: str) -> bool:
    """Is any of the meeting's audio kept here? Opens no file."""
    try:
        folder = _folder(note_id)
    except ValueError:
        return False
    return folder.is_dir() and any(_CHUNK.match(f.name) for f in folder.glob("s*_*.flac"))


def heard(note_id: str, start_s: float, end_s: float, found: list | None = None) -> dict:
    """{"mic": bool, "system": bool}: does each side have kept audio in this
    stretch? (A side with none was silent there, or was not recorded.)"""
    found = chunks(note_id, start_s, end_s) if found is None else found
    return {s: any(src == s and b > start_s and a < end_s for src, a, b, _ in found) for s in SOURCES}


def _read(path: Path) -> np.ndarray:
    from .audioproc import read_audio
    return read_audio(path)


def clip(note_id: str, source: str, start_s: float, end_s: float,
         found: list | None = None) -> np.ndarray | None:
    """One side's audio from start_s to end_s on the meeting's clock (at most
    MAX_CLIP_S), silence where nothing was kept; None when that side has no
    kept audio in the stretch at all."""
    if source not in SOURCES:
        raise ValueError("source")
    start_s = max(0.0, float(start_s))
    end_s = min(float(end_s), start_s + MAX_CLIP_S)
    if end_s <= start_s:
        return None
    n = int(round((end_s - start_s) * RATE))
    out = np.zeros(n, dtype=np.float32)
    took = False
    for src, a, b, path in (chunks(note_id, start_s, end_s) if found is None else found):
        if src != source or b <= start_s or a >= end_s:
            continue
        try:
            audio = _read(path)
        except Exception:  # noqa: BLE001 - a file that went: silence there
            continue
        skip = max(0, int(round((start_s - a) * RATE)))       # samples of the chunk before the stretch
        at = max(0, int(round((a - start_s) * RATE)))         # where the chunk starts in the stretch
        take = min(len(audio) - skip, n - at)
        if take > 0:
            out[at:at + take] = audio[skip:skip + take]
            took = True
    if not took:
        return None
    peak = float(np.max(np.abs(out))) if len(out) else 0.0
    if 0.0 < peak < _PEAK:
        out *= min(_LOUDER_UP_TO, _PEAK / peak)
    fade = min(int(_FADE_S * RATE), n // 2)
    if fade > 0:
        ramp = np.linspace(0.0, 1.0, fade, dtype=np.float32)
        out[:fade] *= ramp
        out[-fade:] *= ramp[::-1]
    return out


def wav(audio: np.ndarray) -> bytes:
    """16-bit mono WAV at RATE."""
    pcm = (np.clip(audio, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(pcm)
    return buf.getvalue()
