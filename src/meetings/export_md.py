"""A meeting as a Markdown file (notes, what was typed, the transcript), and
its transcript as plain text to copy. The file goes to the Desktop, as the
Journal's export does (src/history_export.py), named from the title, and
never over another file.
"""
from __future__ import annotations

import os
import re
import tempfile
from datetime import datetime
from pathlib import Path


def _clock(s: float) -> str:
    s = max(0, int(s))
    h, m, sec = s // 3600, s // 60 % 60, s % 60
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"


def _length(s: float) -> str:
    if s < 60:
        return f"{round(s)} sec"
    m = round(s / 60)
    return f"{m} min" if m < 60 else f"{m // 60} h {m % 60} min"


def _note(store, note_id: str) -> dict:
    note = store.get_note(note_id)
    if not note or note["deleted"]:
        raise KeyError(note_id)
    return note


def _turns(store, note_id: str) -> list[tuple[str, float, str]]:
    """(who, start, words): lines from one voice in a row joined, as the page shows them."""
    out: list[list] = []
    for s in store.segments(note_id):
        who = s.get("who") or {"mic": "Me", "system": "Them"}.get(s["source"], s["source"])
        if out and out[-1][0] == who and out[-1][3] == s["session_n"] and s["start_s"] - out[-1][1] < 90:
            out[-1][2] += " " + s["text"]
        else:
            out.append([who, s["start_s"], s["text"], s["session_n"]])
    return [(w, t, x) for w, t, x, _ in out]


def transcript_text(store, note_id: str) -> str:
    _note(store, note_id)
    return "\n\n".join(f"{who} ({_clock(t)}): {words}" for who, t, words in _turns(store, note_id))


def markdown(store, note_id: str) -> str:
    from . import people
    note = _note(store, note_id)
    lines = [f"# {note['title'] or 'Untitled'}", ""]
    try:
        when = datetime.fromisoformat(note["created_at"]).astimezone()
        meta = f"{when.strftime('%A')} {when.day} {when.strftime('%B %Y, %H:%M')}"
    except ValueError:
        meta = ""
    if note["duration_s"]:
        meta += (" · " if meta else "") + _length(note["duration_s"])
    if meta:
        lines += [meta, ""]
    who = [p["name"] or p["email"] for p in people.people(store, note_id) if not p["me"]]
    if who:
        lines += ["With: " + ", ".join(who), ""]
    if note["summary"].strip():
        lines += ["## Notes", "", note["summary"].strip(), ""]
    if note["my_notes"].strip():
        lines += ["## My notes", "", note["my_notes"].strip(), ""]
    turns = _turns(store, note_id)
    if turns:
        lines += ["## Transcript", ""]
        for who_, t, words in turns:
            lines += [f"**{who_}** {_clock(t)}  \n{words}", ""]
    return "\n".join(lines).rstrip() + "\n"


def folder() -> Path:
    try:
        from src.history_export import desktop_folder
    except ImportError:
        from history_export import desktop_folder
    return desktop_folder()


def reveal(path: Path) -> None:
    import platform
    try:
        from src.history_export import reveal_in_folder
    except ImportError:
        from history_export import reveal_in_folder
    reveal_in_folder(path, platform.system())


def save(store, note_id: str, where: Path) -> Path:
    """Write the meeting's Markdown into `where`; returns the file."""
    text = markdown(store, note_id)
    title = _note(store, note_id)["title"] or "Meeting"
    stem = " ".join(re.sub(r"[^\w\s-]", " ", title).split())[:80] or "Meeting"
    path = Path(where) / f"{stem}.md"
    n = 2
    while path.exists() and n < 1000:
        path = Path(where) / f"{stem} {n}.md"
        n += 1
    fd, tmp = tempfile.mkstemp(dir=Path(where), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return path
