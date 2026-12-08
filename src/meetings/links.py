"""Where each line of a meeting's notes came from.

The notes' writer is given the transcript with a number and a time at the
start of each line ("[12 4:05] Them: ..."), and is asked to end each point
with the numbers of the lines it used ("[12, 14]"). Those numbers are then
taken out of the notes, so the notes read, copy, sync and reach other apps
exactly as they always have, and what each line points to is kept beside
them, in this computer's meetings database (table `note_links`).

A link is kept as a hash of the line's words (never the words) and the ids
of the transcript lines it came from. Segment ids never change (store.py:
segments are append-only; tidying the punctuation keeps the id), so a link
stays good after the transcript is tidied. A line edited by hand no longer
matches its hash and simply has no link; a meeting written before links
existed has none and shows as it always did. A deleted meeting's links go.

The page is given, with a meeting, {line's plain words: [{id, start_s,
source, text}]} for each line of its notes that has a link (for_note).
"""
from __future__ import annotations

import hashlib
import json
import re

from . import llm

# Told to the notes' writer after the transcript (the system prompt stays as it is).
CITE_RULE = ("Line numbers: each transcript line starts with its number and time in square brackets, "
             "like [12 4:05]. End every bullet point with the numbers of the lines it comes from, in "
             "square brackets, like [12] or [12, 14]: only numbers that are in the transcript, and no "
             "times. Headings and the title get no numbers. The numbers are taken out before anyone "
             "reads the notes, so never mention them in the words.")
# Told to the writer that condenses one part of a long transcript.
CONDENSE_KEEP = (" Each line of the transcript starts with its number in square brackets: end each of "
                 "your points with the numbers of the lines it comes from, in square brackets, like [12].")

# A run of lines by one voice is cut into several numbered lines once it has
# this many pieces or lasts this long, so a link points near the moment.
_TURN_PIECES = 4
_TURN_SECONDS = 60.0
_QUOTE_CHARS = 400

_REFS = re.compile(r"\s*\[(\d+(?:\s*(?:[-–,;]|and)\s*\d+)*)\]")
_MARKER = re.compile(r"^\s*(?:#{1,6}\s+|[-*•+]\s+|\d+[.)]\s+)")
_HEADING = re.compile(r"^\s*#{1,6}\s")


def clock(seconds: float) -> str:
    s = max(0, int(seconds))
    h, m, sec = s // 3600, (s % 3600) // 60, s % 60
    return (f"{h}:{m:02d}" if h else f"{m}") + f":{sec:02d}"


def numbered_transcript(segments: list[dict]) -> tuple[str, list[dict]]:
    """(text for the writer, turns). A turn is consecutive lines from one
    voice in one recording, as store.transcript_text joins them (a line's
    `who`, from store.segments, is its speaker's name), cut where
    it runs long; each has its number `n`, `start_s`, `source` and the ids
    of its `segments`."""
    lines: list[str] = []
    turns: list[dict] = []
    cur: dict | None = None
    last_sess = None

    def close():
        nonlocal cur
        if cur:
            who = cur["who"] or {"mic": "Me", "system": "Them"}.get(cur["source"], cur["source"])
            lines.append(f"[{cur['n']} {clock(cur['start_s'])}] {who}: {' '.join(cur['texts'])}")
            turns.append({k: cur[k] for k in ("n", "start_s", "source", "segments")})
        cur = None

    for s in segments:
        if last_sess is not None and s["session_n"] != last_sess:
            close()
            lines.append(f"--- recording resumed (part {s['session_n']}) ---")
        last_sess = s["session_n"]
        if cur and cur["source"] == s["source"] and cur["who"] == s.get("who", "") \
                and len(cur["segments"]) < _TURN_PIECES \
                and float(s["start_s"]) - cur["start_s"] < _TURN_SECONDS:
            cur["segments"].append(s["id"])
            cur["texts"].append(s["text"])
            continue
        close()
        cur = {"n": len(turns) + 1, "start_s": float(s["start_s"]), "source": s["source"],
               "who": s.get("who", ""), "segments": [s["id"]], "texts": [s["text"]]}
    close()
    return "\n".join(lines), turns


def line_key(text: str) -> str:
    """A line's plain words, the same whatever its Markdown, capitals and
    punctuation: lower case letters and digits only. The page makes the same
    key from each line it draws (md.tsx lineKey)."""
    text = re.sub(r"\[(\d+(?:\s*(?:[-–,;]|and)\s*\d+)*)\]", "", _MARKER.sub("", text or ""))
    return "".join(c for c in text.lower() if c.isalnum())


page_key = line_key


def _hash(key: str) -> str:
    return hashlib.sha256(("waffler-note-line\x00" + key).encode()).hexdigest()[:32]


def _numbers(group: str) -> list[int]:
    out: list[int] = []
    for part in re.split(r"\s*(?:[,;]|and)\s*", group):
        m = re.fullmatch(r"(\d+)\s*[-–]\s*(\d+)", part.strip())
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            if 0 < b - a <= 50:
                out.extend(range(a, b + 1))
                continue
        if part.strip().isdigit():
            out.append(int(part))
    return out


def split_links(markdown: str, turns: list[dict]) -> tuple[str, dict[str, list[str]]]:
    """(the notes with the line numbers taken out, {line_key: segment ids}).
    Only numbers that are lines of the transcript are taken out; a bracket
    holding any other number is the writer's own words and stays."""
    by_n = {t["n"]: t["segments"] for t in turns}
    found: dict[str, list[str]] = {}
    out = []
    for line in (markdown or "").split("\n"):
        ids: list[str] = []

        def take(m: re.Match) -> str:
            nums = _numbers(m.group(1))
            if not nums or any(n not in by_n for n in nums):
                return m.group(0)
            for n in nums:
                ids.extend(i for i in by_n[n] if i not in ids)
            return ""
        clean = _REFS.sub(take, line).rstrip()
        if clean.strip() and ids and not _HEADING.match(clean):
            key = line_key(clean)
            if key:
                found.setdefault(key, [])
                found[key].extend(i for i in ids if i not in found[key])
        out.append(clean if ids else line)
    return "\n".join(out), found


# ── kept beside the notes ───────────────────────────────────────────────────

def _table(store) -> None:
    store.db.execute("CREATE TABLE IF NOT EXISTS note_links (note_id TEXT NOT NULL, line TEXT NOT NULL, "
                     "segments TEXT NOT NULL, PRIMARY KEY(note_id, line))")


def save(store, note_id: str, found: dict[str, list[str]]) -> None:
    """Keep a meeting's links, in place of any it had."""
    with store._write:
        _table(store)
        store.db.execute("DELETE FROM note_links WHERE note_id=?", (note_id,))
        for key, ids in found.items():
            if key and ids:
                store.db.execute("INSERT OR REPLACE INTO note_links(note_id,line,segments) VALUES(?,?,?)",
                                 (note_id, _hash(key), json.dumps(list(ids))))


def forget(store, note_id: str) -> None:
    with store._write:
        _table(store)
        store.db.execute("DELETE FROM note_links WHERE note_id=?", (note_id,))


def forget_orphans(store) -> int:
    """Links of meetings that are deleted or gone (deleted here, on another
    device, or by "Delete all my data")."""
    with store._write:
        _table(store)
        return store.db.execute("DELETE FROM note_links WHERE note_id NOT IN "
                                "(SELECT id FROM notes WHERE deleted=0)").rowcount


def for_note(store, note_id: str) -> dict[str, list[dict]]:
    """{line_key: [{id, start_s, source, who, text}]} for each line of the
    meeting's notes as they are now that has a link. {} for a meeting with
    none. Never raises."""
    try:
        note = store.get_note(note_id)
        if not note or note["deleted"] or not note["summary"]:
            return {}
        _table(store)
        rows = {r["line"]: r["segments"] for r in store.db.execute(
            "SELECT line, segments FROM note_links WHERE note_id=?", (note_id,))}
        if not rows:
            return {}
        segs = {s["id"]: s for s in store.segments(note_id)}
        out: dict[str, list[dict]] = {}
        for line in note["summary"].split("\n"):
            if _HEADING.match(line):
                continue
            key = line_key(line)
            raw = rows.get(_hash(key)) if key else None
            if not raw:
                continue
            found = [{"id": s["id"], "start_s": s["start_s"], "source": s["source"],
                      "who": s.get("who") or "", "text": s["text"][:_QUOTE_CHARS]} for i in json.loads(raw) if (s := segs.get(i))]
            if found:
                out[key] = found
        return out
    except Exception:  # noqa: BLE001
        return {}


# ── notes written with their links ──────────────────────────────────────────

def write_linked_notes(store, note_id: str, my_notes: str, template_prompt: str, settings: dict,
                       backend=None, when: str = "") -> tuple[str, str]:
    """llm.write_notes, from the numbered transcript: (title, notes with the
    numbers taken out). The links are kept (save) once the notes are
    written; a failure raises as write_notes does and keeps the old links."""
    from . import route, speakers          # a guessed name reads "Speaker 2 (maybe Sarah)" to the writer
    text, turns = numbered_transcript(speakers.for_writer(store, note_id, store.segments(note_id)))
    route.begin_notes()                    # who writes these notes is kept (route.py)
    title, notes = llm.write_notes(text, my_notes, template_prompt, settings, backend=backend,
                                   when=when, cite=bool(turns))
    route.keep_written(store, note_id)
    if not turns:
        return title, notes
    clean, found = split_links(notes, turns)
    save(store, note_id, found)
    return split_links(title, turns)[0].strip(), clean
