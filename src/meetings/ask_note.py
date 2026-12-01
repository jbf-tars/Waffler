"""Ask about one meeting: after it, or while it is still being recorded.

The model is given the meeting's notes, what the person typed and the
transcript with a number and time on each line (links.numbered_transcript),
and may point at the lines it used ("[3]"). The answer keeps those numbers;
`refs` says which transcript line each one is, so the page can show it as a
time that goes to that moment. A number that is not a line is left as it is
and has no ref.

While the meeting is being recorded the transcript is the part written down
so far (about twenty seconds behind), and the model is told so: "just now"
means the end of it. Asking across all meetings stays with Service.ask.
"""
from __future__ import annotations

import re
from datetime import datetime

from . import links, llm

CITE = ("Each transcript line starts with its number and time in square brackets, like [12 4:05]. "
        "When a point comes from particular lines, put their numbers after it in square brackets, "
        "like [12] or [12, 14]: only numbers that are in the transcript, never the times.")
LIVE = ("The meeting is still going on. The transcript stops about twenty seconds before now, so "
        "\"just now\" and \"the last few minutes\" mean its last lines. Keep answers short enough to "
        "read at a glance during a meeting.")

# One tap during a meeting: what the button says, and what is asked.
LIVE_STARTERS = [
    {"label": "Catch me up", "prompt": "Catch me up on the last few minutes: what was said, in a few short points."},
    {"label": "What was just decided?", "prompt": "What has just been decided or agreed, and by whom? "
                                                  "If nothing has been, say so."},
    {"label": "What should I ask next?", "prompt": "Suggest two or three useful questions I could ask next, "
                                                   "based on what has been said and what is still unclear."},
]

_REFS = re.compile(r"\[(\d+(?:\s*(?:[-–,;]|and)\s*\d+)*)\]")


def _when(iso: str) -> str:
    try:
        return datetime.fromisoformat(iso).astimezone().strftime("%A %d %B %Y, %H:%M")
    except ValueError:
        return ""


def refs_in(answer: str, turns: list[dict]) -> dict[str, dict]:
    """{"12": {id, start_s, source}} for each line number the answer used."""
    by_n = {t["n"]: t for t in turns}
    out: dict[str, dict] = {}
    for m in _REFS.finditer(answer or ""):
        nums = links._numbers(m.group(1))
        if not nums or any(n not in by_n for n in nums):
            continue
        for n in nums:
            t = by_n[n]
            out[str(n)] = {"id": t["segments"][0], "start_s": t["start_s"], "source": t["source"]}
    return out


def ask(svc, question: str, note_id: str, history: list | None = None, on_text=None) -> dict:
    """{"answer", "sources", "refs", "live"}. Raises KeyError for a meeting
    that is not there and llm.LLMError when nothing here can answer."""
    store = svc.store
    note = store.get_note(note_id)
    if not note or note["deleted"]:
        raise KeyError(note_id)
    settings = store.settings()
    if svc.llm_backend is None and not llm.can_write(settings):
        raise llm.LLMError(llm.ASK_NEEDS_KEY, "no_key")
    try:
        state = svc.state() or {}
    except Exception:  # noqa: BLE001
        state = {}
    live = bool(state.get("recording")) and state.get("note_id") == note_id
    text, turns = links.numbered_transcript(store.segments(note_id))

    parts = [f"## Note: {note['title'] or 'Untitled'} ({_when(note['created_at'])})"]
    if live:
        parts.append(f"This meeting is still being recorded: {links.clock(state.get('note_elapsed_s') or 0)} "
                     "so far.")
    if note["summary"]:
        parts.append("Notes:\n" + note["summary"])
    if note["my_notes"].strip():
        parts.append("Typed by me:\n" + note["my_notes"])
    if text:
        parts.append("Transcript:\n" + text)
    system = llm.ASK_SYSTEM + ("\n\n" + CITE if turns else "") + ("\n\n" + LIVE if live else "")
    answer = llm.ask(question, "\n\n".join(parts), history or [], settings,
                     backend=svc.llm_backend, on_text=on_text, system=system)
    return {"answer": answer, "sources": [{"id": note["id"], "title": note["title"]}],
            "refs": refs_in(answer, turns), "live": live}
