"""Where a meeting's words went: which engine heard it, who wrote its notes,
whether its audio is kept on this computer, and whether it went to the
account. The Meetings page says it in one quiet line.

Only what happened is kept, at the moment it happens, on this computer, in
the meetings database (table `note_route`, made when the store opens). A
meeting from before these facts were kept has none, and the page then says
nothing about them rather than guess. Whether the audio is here now, and
whether the meeting has been sent to the account, are read when asked.

How the engine is known without touching the recorder: the speech code
(transcribe.py) marks which way wrote a chunk down, on the thread that did
it (`heard_by`); when that thread stores the chunk's lines, the store keeps
the mark for that meeting (store.add_chunk_lines, add_segments ->
`keep_heard`). Each job starts by asking which of its chunks are written down
already (store.chunks_written -> `begin_job`), which clears a mark a failed
job may have left, so a mark is never given to another meeting. The notes
are the same: the writer (llm.complete) marks who answered (`written_by`),
and links.write_linked_notes keeps it once the notes are written.

Nothing here raises into its callers: a fact that cannot be kept is simply
not kept, and the meeting carries on as before.
"""
from __future__ import annotations

import threading
from datetime import datetime, timezone

# One statement (store.py's SCHEMA has it too): run with execute, never
# executescript, which would commit a transaction the store has open.
TABLE = ("CREATE TABLE IF NOT EXISTS note_route ("
         "note_id TEXT NOT NULL, step TEXT NOT NULL, way TEXT NOT NULL, at TEXT NOT NULL, "
         "PRIMARY KEY(note_id, step, way))")

# The steps, and the ways each can have.
HEARD = "heard"            # who wrote the words down: one of HEARD_WAYS
LIVE = "live"              # who wrote live words while it recorded (live.py): one of HEARD_WAYS.
                           # Kept apart, so "Transcribe again" (which forgets HEARD) never
                           # forgets audio that went somewhere while the meeting recorded.
WRITTEN = "written"        # who wrote the notes now shown: one of WRITERS
EDITED = "edited"          # the person changed the notes by hand ("you")
HERE = "here"              # audio arrived on this computer (recorded or imported here)
KEEP = "keep"              # "on" or "off": Keep the audio, as it was when that audio arrived
AUDIO = "audio"            # "deleted": the person deleted this meeting's audio

HEARD_WAYS = ("local", "groq", "openai", "plus")
WRITERS = ("plus", "local", "anthropic", "openai", "groq", "custom")

# The engine's settings key for how far account sync has got (meetings_ctl.py
# ACCOUNT_CURSORS; tests/test_trust_route.py keeps the two the same).
ACCOUNT_CURSORS = "account_sync_cursors"

_local = threading.local()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _marks() -> dict:
    m = getattr(_local, "marks", None)
    if m is None:
        m = _local.marks = {"note": None, "heard": [], "written": []}
    return m


# ── marks, on the thread doing the work ─────────────────────────────────────

# A thread that answers questions for months (Ask) marks every answer and
# never keeps them: only the last few marks are held.
_KEEP_MARKS = 8


def heard_by(way: str) -> None:
    """transcribe.py: this thread's last chunk was written down by `way`."""
    try:
        if way in HEARD_WAYS:
            m = _marks()
            m["heard"] = (m["heard"] + [way])[-_KEEP_MARKS:]
    except Exception:  # noqa: BLE001
        pass


def written_by(way: str) -> None:
    """llm.complete: this thread's last request was answered by `way`."""
    try:
        if way in WRITERS:
            m = _marks()
            m["written"] = (m["written"] + [way])[-_KEEP_MARKS:]
    except Exception:  # noqa: BLE001
        pass


def begin_job(note_id: str) -> None:
    """A job for this meeting starts on this thread (store.chunks_written):
    marks left by an earlier job that never stored its lines go."""
    try:
        m = _marks()
        m["note"], m["heard"] = note_id, []
    except Exception:  # noqa: BLE001
        pass


def keep_heard(store, note_id: str) -> None:
    """This thread has stored lines for `note_id` (store.add_chunk_lines,
    add_segments): the ways that wrote them down are kept for it. Marks are
    kept only for the meeting the job is for; with no job named (a thread
    made to remake one meeting's transcript) they belong to this meeting."""
    try:
        m = _marks()
        if not m["heard"] or m["note"] not in (None, note_id):
            return                                   # another meeting's lines: the marks wait for their own
        ways, m["heard"] = list(dict.fromkeys(m["heard"])), []
        note(store, note_id, HEARD, *ways)
    except Exception:  # noqa: BLE001
        pass


def begin_notes() -> None:
    """links.write_linked_notes is about to ask for notes."""
    try:
        _marks()["written"] = []
    except Exception:  # noqa: BLE001
        pass


def keep_written(store, note_id: str) -> None:
    """The notes are written: who wrote them is kept, in place of who wrote
    the ones before, and a hand edit of the old notes no longer applies."""
    try:
        m = _marks()
        ways, m["written"] = m["written"], []
        if not ways:
            return
        with store._write:
            ensure(store)
            store.db.execute("DELETE FROM note_route WHERE note_id=? AND step IN (?, ?)",
                             (note_id, WRITTEN, EDITED))
        note(store, note_id, WRITTEN, ways[-1])
    except Exception:  # noqa: BLE001
        pass


# ── the facts ───────────────────────────────────────────────────────────────

def ensure(store) -> None:
    """The table, for a store opened before it was part of the schema."""
    store.db.execute(TABLE)


def note(store, note_id: str, step: str, *ways: str, replace: bool = False) -> None:
    """Keep a fact. `replace`: the step's earlier ways go (a setting that
    changed, the notes written again). Never raises."""
    try:
        with store._write:
            ensure(store)
            if replace:
                store.db.execute("DELETE FROM note_route WHERE note_id=? AND step=?", (note_id, step))
            for way in ways:
                store.db.execute("INSERT OR IGNORE INTO note_route(note_id, step, way, at) VALUES(?,?,?,?)",
                                 (note_id, step, str(way), _now()))
    except Exception:  # noqa: BLE001
        pass


def forget(store, note_id: str, step: str | None = None) -> None:
    """A meeting's facts go (the meeting was deleted), or one step's (its
    transcript was made again). Never raises."""
    try:
        with store._write:
            ensure(store)
            if step is None:
                store.db.execute("DELETE FROM note_route WHERE note_id=?", (note_id,))
            else:
                store.db.execute("DELETE FROM note_route WHERE note_id=? AND step=?", (note_id, step))
    except Exception:  # noqa: BLE001
        pass


def facts(store, note_id: str) -> dict:
    """What was kept for one meeting: {"heard": [ways, first first],
    "written": way or "", "edited", "here", "keep": "on"/"off"/"",
    "audio_deleted"}."""
    out = {"heard": [], "written": "", "edited": False, "here": False, "keep": "", "audio_deleted": False}
    try:
        ensure(store)
        rows = store.db.execute("SELECT step, way FROM note_route WHERE note_id=? ORDER BY at, rowid",
                                (note_id,)).fetchall()
    except Exception:  # noqa: BLE001
        return out
    for step, way in rows:
        if step in (HEARD, LIVE) and way in HEARD_WAYS and way not in out["heard"]:
            out["heard"].append(way)
        elif step == WRITTEN and way in WRITERS:
            out["written"] = way
        elif step == EDITED:
            out["edited"] = True
        elif step == HERE:
            out["here"] = True
        elif step == KEEP and way in ("on", "off"):
            out["keep"] = way
        elif step == AUDIO and way == "deleted":
            out["audio_deleted"] = True
    return out


def _instant(iso):
    if not isinstance(iso, str) or not iso:
        return None
    try:
        t = datetime.fromisoformat(iso.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def sync_state(store, note: dict, scope: str) -> str:
    """Has this version of the meeting gone to the account? "synced" (it was
    in a push that went through), "waiting" (signed in, not sent yet),
    "not_synced" (not signed in, and nothing was ever sent from here), or ""
    when that cannot be said for sure (signed out after syncing; a hub set).
    `scope` is the account this computer is signed in to ("" for none)."""
    try:
        settings = store.settings()
        if settings.get("hub_url"):
            return ""
        cursors = settings.get(ACCOUNT_CURSORS) or {}
        pushed = _instant(cursors.get("pushed")) if isinstance(cursors, dict) else None
        if scope:
            changed = _instant(note.get("updated_at"))
            if pushed is not None and changed is not None and cursors.get("scope") == scope and changed <= pushed:
                return "synced"
            return "waiting"
        return "not_synced" if pushed is None else ""
    except Exception:  # noqa: BLE001
        return ""


def for_page(store, note: dict, has_audio: bool, scope: str = "") -> dict:
    """The page's line, as facts: {"heard": [ways], "written": way, "edited":
    bool, "audio": "kept" | "deleted" | "not_kept" | "none", "sync":
    "synced" | "waiting" | "not_synced" | ""}. "none": no audio is on this
    computer, for a reason that was not kept (a meeting from another
    device, an import of words, or from before these facts)."""
    f = facts(store, note["id"])
    if has_audio:
        audio = "kept"
    elif f["audio_deleted"]:
        audio = "deleted"
    elif f["here"] and f["keep"] == "off":
        audio = "not_kept"
    else:
        audio = "none"
    return {"heard": f["heard"], "written": f["written"], "edited": f["edited"], "audio": audio,
            "sync": sync_state(store, note, scope)}
