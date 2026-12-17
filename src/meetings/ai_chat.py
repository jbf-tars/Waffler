"""A recorded voice chat with an AI: "Me" and the AI by its name.

A meeting started from "Record this chat with Claude?" (src/meeting_assist.py)
is one of these. It is an ordinary meeting in every other way (recorded,
transcribed, kept and synced the same, readable through the Claude link), with
three differences:

* its notes use the built-in "AI chat" template (TEMPLATE_ID, in
  src/meetings/store.py): ideas, decisions, things to do and open questions,
  with "Context for your AI" first, written for handing back to an AI;
* its title starts as "Chat with Claude";
* the computer's sound is one speaker, named after the AI, from the start:
  every one of its lines reads "Claude", never "Them" or "Speaker 1". The
  voices on that side are not told apart (src/meetings/speakers.py
  label_chunk), as there is only the AI, and the room is not looked for when
  it ends (settle).

The AI's name is the speaker row's name, so it travels with the note to the
person's other devices like any name they give a speaker, and the person can
rename it like any other.

Nothing new leaves the computer.
"""
from __future__ import annotations

TEMPLATE_ID = "ai-chat"
MAX_NAME = 40


def _clean(app) -> str:
    name = " ".join(str(app or "").split())[:MAX_NAME]
    return name or "AI"


def begin(store, note_id: str, app: str) -> str:
    """Make ``note_id`` the chat with ``app``: its title (if it has none yet)
    and the AI's speaker. The speaker's id. Never raises for a missing note
    (KeyError)."""
    from . import speakers
    name = _clean(app)
    note = store.get_note(note_id)
    if not note:
        raise KeyError(note_id)
    if not note["title"] and not note["title_locked"]:
        store.update_note(note_id, title=f"Chat with {name}")
    speakers.ensure(store)
    with store._write:
        found = speaker_of(store, note_id)
        if found:
            return found
        sid = speakers._new_speaker(store, note_id, "system")
        store.db.execute("UPDATE note_speakers SET name=?, n=1, updated_at=? WHERE note_id=? AND id=?",
                         (name, speakers._now(), note_id, sid))
        speakers._touch(store, note_id)
    return sid


def _is_chat(store, note_id: str) -> bool:
    r = store.db.execute("SELECT template_id FROM notes WHERE id=?", (note_id,)).fetchone()
    return bool(r) and r["template_id"] == TEMPLATE_ID


def speaker_of(store, note_id: str) -> str:
    """The AI's speaker id in a chat, or "" (not a chat, or no AI named)."""
    try:
        if not _is_chat(store, note_id):
            return ""
        r = store.db.execute("SELECT id FROM note_speakers WHERE note_id=? AND side='system' AND name<>'' "
                             "AND (merged_into IS NULL OR merged_into='') ORDER BY rowid LIMIT 1",
                             (note_id,)).fetchone()
        return r["id"] if r else ""
    except Exception:  # noqa: BLE001
        return ""


def app_of(store, note_id: str) -> str:
    """The AI's name in a chat, or ""."""
    sid = speaker_of(store, note_id)
    if not sid:
        return ""
    r = store.db.execute("SELECT name FROM note_speakers WHERE note_id=? AND id=?", (note_id, sid)).fetchone()
    return r["name"] if r else ""
