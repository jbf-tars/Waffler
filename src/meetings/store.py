"""The notes database: SQLite (WAL) with full-text search.

One note = one recording or meeting. A note has sessions (the first recording
plus every resume) and transcript segments on one continuous timeline.
Segments are append-only, which is what makes sync simple: notes are merged
last-write-wins by `updated_at`, segments by id.

Deleting a note is final. Everything said or written in it goes at once (its
transcript, its notes, what was typed, its title, its sessions, its audio)
and what stays is a tombstone: the id, when it was made, when it went and
the deleted mark, which is all sync needs to tell the person's other devices.
There is no trash and no undo. A tombstone never takes content again.
"""
from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import line_edits, route, speakers
from .paths import data_dir, remove_audio, safe_note_id

SCHEMA = """
CREATE TABLE IF NOT EXISTS notes (
  id TEXT PRIMARY KEY,
  title TEXT NOT NULL DEFAULT '',
  title_locked INTEGER NOT NULL DEFAULT 0,
  my_notes TEXT NOT NULL DEFAULT '',
  summary TEXT NOT NULL DEFAULT '',
  template_id TEXT NOT NULL DEFAULT 'general',
  folder_id TEXT,
  status TEXT NOT NULL DEFAULT 'idle',
  error TEXT NOT NULL DEFAULT '',
  duration_s REAL NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  deleted INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS sessions (
  id TEXT PRIMARY KEY,
  note_id TEXT NOT NULL,
  n INTEGER NOT NULL,
  offset_s REAL NOT NULL DEFAULT 0,
  started_at TEXT NOT NULL,
  ended_at TEXT
);
CREATE TABLE IF NOT EXISTS segments (
  id TEXT PRIMARY KEY,
  note_id TEXT NOT NULL,
  session_n INTEGER NOT NULL DEFAULT 1,
  source TEXT NOT NULL DEFAULT 'mic',
  start_s REAL NOT NULL,
  end_s REAL NOT NULL,
  text TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS segments_note ON segments(note_id, start_s);
CREATE TABLE IF NOT EXISTS folders (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  deleted INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS templates (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  prompt TEXT NOT NULL,
  builtin INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL,
  deleted INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS dropped_segments (
  id TEXT PRIMARY KEY, note_id TEXT NOT NULL);
-- Chunks of audio whose lines are stored (recorder.py): stored with the
-- lines, so a chunk whose file was not yet marked written down when
-- Waffler closed is not written down a second time.
CREATE TABLE IF NOT EXISTS written_chunks (
  note_id TEXT NOT NULL, name TEXT NOT NULL, PRIMARY KEY(note_id, name));
CREATE TABLE IF NOT EXISTS retries (
  note_id TEXT PRIMARY KEY, attempts INTEGER NOT NULL DEFAULT 0, next_at REAL NOT NULL DEFAULT 0);
-- A transcript being made again whose old lines are gone (replace_transcript
-- with rewriting): Waffler closing before the new ones are all in leaves
-- this, so the next start writes down every chunk not yet back, in every
-- recording of the meeting. Never synced.
CREATE TABLE IF NOT EXISTS rewrites (note_id TEXT PRIMARY KEY);
-- Parts of a meeting set aside because the service refused them or answered
-- speech with no words (recorder._set_aside): their audio is kept as a plain
-- chunk and a line says which stretch is missing (`line_id`). "Try again"
-- sends just these again (recorder.retry_aside). Never synced.
CREATE TABLE IF NOT EXISTS aside_chunks (note_id TEXT NOT NULL, name TEXT NOT NULL,
  line_id TEXT NOT NULL DEFAULT '', PRIMARY KEY(note_id, name));
CREATE TABLE IF NOT EXISTS uploads (
  id TEXT PRIMARY KEY, note_id TEXT NOT NULL, created_at TEXT NOT NULL);
-- Where a meeting's words went (route.py): which engine heard it, who wrote
-- its notes, whether its audio arrived here and was kept. Kept from 7 Dec
-- 2026 on, on this computer only, never synced; older meetings have none.
CREATE TABLE IF NOT EXISTS note_route (
  note_id TEXT NOT NULL, step TEXT NOT NULL, way TEXT NOT NULL, at TEXT NOT NULL,
  PRIMARY KEY(note_id, step, way));
CREATE VIRTUAL TABLE IF NOT EXISTS notes_fts USING fts5(
  note_id UNINDEXED, title, my_notes, summary, tokenize='porter unicode61');
CREATE VIRTUAL TABLE IF NOT EXISTS segments_fts USING fts5(
  segment_id UNINDEXED, note_id UNINDEXED, text, tokenize='porter unicode61');
"""

BUILTIN_TEMPLATES = [
    ("general", "General", "Write clear notes with a short heading for each topic that was actually "
     "discussed, bullet points under each, a 'Decisions' section only if something was actually "
     "decided, and a final 'Next steps' section listing actions with an owner where one was "
     "named."),
    ("voice-note", "Voice note", "This is one person thinking out loud. Organise what they said into "
     "topics with bullet points, keep every concrete request, idea and decision, and end with "
     "'Next steps': the things they said they want done, as an actionable list."),
    ("one-to-one", "1:1", "Sections: 'Updates', 'Discussion', 'Feedback', 'Decisions', 'Next steps' "
     "(with owners). Leave out any section nothing was said about."),
    ("standup", "Stand-up", "For each person who spoke: what they did, what they are doing next, "
     "and anything blocking them. End with 'Blockers and follow-ups'."),
    ("discovery", "Customer call", "Sections: 'About them', 'Problems and needs' (their words where "
     "possible), 'What they use today', 'Reactions to what we showed', 'Objections and risks', "
     "'Next steps'."),
    ("interview", "Interview", "Sections: 'Background', 'Experience and examples', 'Strengths', "
     "'Concerns', 'Their questions', 'Next steps'. Report what was said; do not judge the person."),
    # A voice chat with an AI (src/meetings/ai_chat.py): notes to hand back to an AI.
    ("ai-chat", "AI chat", "This is a spoken conversation between the person ('Me') and an AI assistant, "
     "named in the transcript. Write notes the person can paste back to that AI, or to another one, so it "
     "can carry on where they left off. Start with 'Context for your AI': two to four sentences, written "
     "to an AI that has not seen this conversation, saying what it was about, what the person is trying "
     "to do and where it got to. Then 'Ideas' (what was suggested or thought of, by either side), "
     "'Decisions' (what the person settled on, and why), 'Things to do' (as a checklist, saying who does "
     "each where it was said) and 'Open questions' (what is still undecided or was left unanswered). Keep "
     "the exact words for anything specific: names, numbers, file names, commands, code. What the AI said "
     "is its suggestion, not a fact: write that the AI, by its name, suggested it, never 'it was found'. "
     "Leave "
     "out a section nothing was said about, but always write 'Context for your AI'."),
]

DEFAULT_SETTINGS = {
    "transcribe_provider": "groq",
    "transcribe_model": "whisper-large-v3",
    "language": "en",
    "llm_provider": "auto",
    "llm_model": "",
    "custom_base_url": "",
    "local_thinking": False,
    "capture_system_audio": True,
    "mic_device": "",
    "keep_audio": True,
    "auto_enhance": True,
    "theme": "auto",
    "hub_url": "",
    "phone_access": False,
    "device_name": "",
    "split_call_voices": True,     # speakers.py: the other side of a call as Speaker 1, 2, ...
    "split_room_voices": False,    # ... and several people at this computer's microphone, chunk by chunk
    "find_room_voices": True,      # ... or, when a meeting ends, only if others were heard in the room
    # people_memory.py: learn the voices of people the person names, recognise
    # them in later meetings, with the voice model (fetched when this is turned
    # on: voice_download.py). Off until the person turns it on.
    "recognise_voices": False,
    # Let them know (Waffler's src/meeting_notice.py): the person's own words
    # for the note that tells the others ("" for Waffler's), whether "Tell
    # them you're recording?" is offered when a meeting of a call starts, and
    # whether the page has explained it once, on the first meeting.
    "recording_notice": "",
    "notice_reminder": True,
    "notice_explained": False,
    # Live words (live.py): what is said shows on the Meetings page within a
    # couple of seconds, as a draft the transcript replaces; and, with no
    # speech model on this computer, whether the person's own key may write
    # them (it costs: off unless they turn it on).
    "live_words": True,
    "live_words_cloud": False,
}


# Every field of a deleted note that could say what it was about, as it is
# kept and as it is sent: the same blanks the iPhone sends for a deletion,
# and the least the account service accepts (it wants each of them present).
TOMBSTONE = {"title": "", "title_locked": 0, "my_notes": "", "summary": "", "template_id": "general",
             "folder_id": None, "status": "ready", "error": "", "duration_s": 0}


# Team spaces (team_space.py): a meeting or folder is the person's own ("")
# or their team's ("team"). Sync says which space in the address and never
# sends these columns.
OWN, TEAM = "", "team"
LOCAL_ONLY = ("space", "added_by", "added_by_id")


def space_of(word) -> str | None:
    """The column's value for a space asked for by name: "" (own), "team",
    or None for both (nothing asked)."""
    if word is None:
        return None
    word = str(word).strip().lower()
    if word in ("", "own", "mine", "me", "my"):
        return OWN
    if word == TEAM:
        return TEAM
    raise ValueError("space must be mine or team")


def _bare(row) -> dict:
    """A row as sync sends it: without the columns this computer keeps to itself."""
    return {k: v for k, v in dict(row).items() if k not in LOCAL_ONLY}


def tombstone(note) -> dict:
    """A deleted note as sync sends it: no words, no sessions, no lines."""
    return {"id": note["id"], **TOMBSTONE, "created_at": note["created_at"],
            "updated_at": note["updated_at"], "deleted": 1, "sessions": [], "segments": []}


# What an import will take (import_external): one meeting's worth of text.
# The same sizes as the account service's import_meeting tool.
IMPORT_TITLE, IMPORT_NOTES, IMPORT_LINE, IMPORT_TRANSCRIPT = 300, 100_000, 4_000, 400_000
MAX_FOLDERS = 200

# How long a meeting that could not be finished (a part not written down,
# notes not written) waits before it is tried again: longer each time, then
# twice a day for as long as it takes. Kept on this computer only, never synced.
RETRY_AFTER_S = (60, 300, 1800, 7200, 43200)
IMPORT_DELETED = "deleted"            # import_external's reasons for answering ok: False
IMPORT_BAD_DATE = "bad_date"
IMPORT_NO_ID = "no_id"
IMPORT_NO_FOLDER = "no_folder"
IMPORT_TOO_LONG = "too_long"
IMPORT_OTHER_SPACE = "other_space"    # the same meeting is already in the other space


def import_id(source: str, external_id: str) -> str:
    """The id an imported meeting gets: made from where it came from, so
    importing it again finds the same meeting, here and through the account
    (whose service makes it the same way). An id made here for a recording is
    random, so the two never meet."""
    return hashlib.sha256(f"import\x00{source.lower()}\x00{external_id}".encode()).hexdigest()[:32]


def clean_text(text, limit: int) -> str:
    """Text as an import stores it: a string, no control characters but new
    lines and tabs, cut to size."""
    if not isinstance(text, str):
        return ""
    return "".join(c for c in text if c in "\n\t" or ord(c) >= 32)[:limit].strip()


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _after(previous) -> str:
    """Now, or just after `previous` when the clock is behind it (it was put
    back after running ahead): a note's own time never goes back, so a
    change made here is always newer than the copy synced before it, which
    sync (last write wins) would otherwise put back over it."""
    now = now_iso()
    when, at = _instant(previous), _instant(now)
    # One more than a day ahead is not believed (as sync and sane_rev do).
    if when is None or at > when or (when - at).total_seconds() > REV_AHEAD_S:
        return now
    return (when + timedelta(milliseconds=1)).astimezone(timezone.utc).isoformat(timespec="milliseconds")


def _instant(iso):
    """An ISO time as a moment, or None. "Z" or an offset; no zone is UTC."""
    if not isinstance(iso, str) or not iso:
        return None
    try:
        t = datetime.fromisoformat(iso.strip().replace("Z", "+00:00").replace("z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _since(segments, rev: str) -> list:
    """The lines made at or after `rev` (a note's transcript_rev). A line
    with no time of its own is kept, and with no rev every line is."""
    if not isinstance(segments, list):
        return []
    cut = _instant(rev)
    if cut is None:
        return segments
    out = []
    for s in segments:
        made = _instant(s.get("created_at")) if isinstance(s, dict) else None
        if made is None or made >= cut:
            out.append(s)
    return out


# A transcript_rev more than this far ahead of now is not used: a device
# whose clock is far ahead would otherwise keep every other device's lines
# out of the note (_since) until that day came. The same day sync allows.
REV_AHEAD_S = 86_400


def sane_rev(rev) -> str:
    """A transcript_rev as it may be used, or "" for none."""
    when = _instant(rev)
    if when is None or (when - datetime.now(timezone.utc)).total_seconds() > REV_AHEAD_S:
        return ""
    return rev


def _busy(e: Exception) -> bool:
    """SQLite's answer when another connection holds the database."""
    text = str(e).lower()
    return "locked" in text or "busy" in text


def new_id() -> str:
    return uuid.uuid4().hex


def _fts_query(q: str) -> str:
    """User text as a safe FTS5 query: every word must match, as a prefix."""
    words = [w for w in "".join(c if c.isalnum() else " " for c in q).split() if w]
    return " ".join(f'"{w}"*' for w in words)


class Store:
    def __init__(self, path: Path | str | None = None):
        self.path = Path(path) if path else data_dir() / "meetings.db"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.audio_root = self.path.parent / "audio"   # beside the database: each note's recordings
        self._local = threading.local()
        self._write = threading.RLock()
        try:
            with self._write:
                self.db.executescript(SCHEMA)
                self._migrate()
                self._seed()
                for index in ("notes_fts", "segments_fts"):
                    try:                               # a deleted note's words leave the search index too
                        self.db.execute(f"INSERT INTO {index}({index}, rank) VALUES('secure-delete', 1)")
                    except sqlite3.Error:
                        pass                           # an SQLite from before 3.42 has no such setting
        except BaseException:
            # A damaged file: closed now, so it can be moved or deleted
            # (Windows cannot move an open file).
            self.close()
            raise
        self.purge_deleted()

    @property
    def db(self) -> sqlite3.Connection:
        con = getattr(self._local, "con", None)
        if con is None:
            con = sqlite3.connect(self.path, timeout=30, isolation_level=None)
            try:
                con.row_factory = sqlite3.Row
                for attempt in range(6):
                    # Turning on WAL wants the database to itself: another
                    # opener at the same moment answers "locked" at once.
                    try:
                        con.execute("PRAGMA journal_mode=WAL")
                        break
                    except sqlite3.OperationalError as e:
                        if attempt == 5 or not _busy(e):
                            raise
                        time.sleep(0.2 * (attempt + 1))
                con.execute("PRAGMA synchronous=NORMAL")
                con.execute("PRAGMA secure_delete=ON")     # what is deleted is overwritten, not left in free pages
            except BaseException:
                # A file that is not a database: closed now, not whenever the
                # garbage collector gets to it. Windows cannot delete an open
                # file, so "Delete all my data" could not remove it.
                con.close()
                raise
            self._local.con = con
        return con

    def close(self) -> None:
        con = getattr(self._local, "con", None)
        if con is not None:
            con.close()
            self._local.con = None

    # Columns added since a database was made: (table, column, definition).
    # `transcript_rev`: when the note's transcript was last made again from
    # its audio (retranscribe), "" for one never remade; sync carries it
    # (import_changes). `edited_at` on a line: when its words were corrected
    # by hand (line_edits.py). `speaker`: who said a line (speakers.py), ""
    # for none: Me/Them.
    # `space` (team spaces, team_space.py): "" for the person's own meetings
    # and folders, "team" for their team's; `added_by` and `added_by_id` say
    # who added a team meeting. All three are this computer's to keep: they
    # are never sent by sync (LOCAL_ONLY), which says the space in the
    # address instead.
    COLUMNS = (("notes", "transcript_rev", "TEXT NOT NULL DEFAULT ''"),
               ("segments", "edited_at", "TEXT NOT NULL DEFAULT ''"),
               ("segments", "speaker", "TEXT NOT NULL DEFAULT ''"),
               ("notes", "space", "TEXT NOT NULL DEFAULT ''"),
               ("notes", "added_by", "TEXT NOT NULL DEFAULT ''"),
               ("notes", "added_by_id", "TEXT NOT NULL DEFAULT ''"),
               ("folders", "space", "TEXT NOT NULL DEFAULT ''"))

    def _columns(self, table: str) -> set:
        return {r["name"] for r in self.db.execute(f"PRAGMA table_info({table})")}

    def _migrate(self) -> None:
        """Add the columns a database made by an older Waffler lacks. Waffler
        and the Claude connector can open the database at the same moment the
        first time after an update: the look and the change are one write
        transaction, a column the other added meanwhile is no error, and a
        database busy with the other opener is tried again."""
        for attempt in range(6):
            try:
                self.db.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as e:
                if attempt == 5 or not _busy(e):
                    raise
                time.sleep(0.2 * (attempt + 1))
                continue
            try:
                for table, column, definition in self.COLUMNS:
                    if column not in self._columns(table):
                        try:
                            self.db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
                        except sqlite3.OperationalError as e:
                            if "duplicate column" not in str(e).lower():
                                raise
                self.db.execute("COMMIT")
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
            return

    def _seed(self) -> None:
        for tid, name, prompt in BUILTIN_TEMPLATES:
            self.db.execute(
                "INSERT INTO templates(id,name,prompt,builtin,updated_at) VALUES(?,?,?,1,?) "
                "ON CONFLICT(id) DO UPDATE SET name=excluded.name, prompt=excluded.prompt "
                "WHERE templates.builtin=1", (tid, name, prompt, "1970-01-01T00:00:00+00:00"))

    # ── settings ────────────────────────────────────────────────────────────
    def settings(self) -> dict:
        out = dict(DEFAULT_SETTINGS)
        for r in self.db.execute("SELECT key,value FROM settings"):
            try:
                out[r["key"]] = json.loads(r["value"])
            except ValueError:
                pass
        return out

    def set_settings(self, values: dict) -> dict:
        with self._write:
            for k, v in values.items():
                self.db.execute("INSERT INTO settings(key,value) VALUES(?,?) "
                                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                                (k, json.dumps(v)))
        return self.settings()

    # ── notes ───────────────────────────────────────────────────────────────
    def _reindex(self, note_id: str) -> None:
        self.db.execute("DELETE FROM notes_fts WHERE note_id=?", (note_id,))
        r = self.db.execute("SELECT title,my_notes,summary,deleted FROM notes WHERE id=?",
                            (note_id,)).fetchone()
        if r and not r["deleted"]:
            self.db.execute("INSERT INTO notes_fts(note_id,title,my_notes,summary) VALUES(?,?,?,?)",
                            (note_id, r["title"], r["my_notes"], r["summary"]))

    def create_note(self, title: str = "", template_id: str = "general",
                    folder_id: str | None = None, note_id: str | None = None,
                    space: str = OWN, added_by: str = "", added_by_id: str = "") -> dict:
        """A new note in the person's own space, or (`space` "team") in their
        team's, added by `added_by` (a name) whose account is `added_by_id`.
        Made in its space in one write, so no sync round sees it elsewhere."""
        nid, ts = note_id or new_id(), now_iso()
        if space != TEAM:
            space, added_by, added_by_id = OWN, "", ""
        with self._write:
            self.db.execute("INSERT INTO notes(id,title,template_id,folder_id,created_at,updated_at,"
                            "space,added_by,added_by_id) VALUES(?,?,?,?,?,?,?,?,?)",
                            (nid, title, template_id, folder_id, ts, ts, space, added_by or "", added_by_id or ""))
            self._reindex(nid)
        return self.get_note(nid)

    def update_note(self, note_id: str, touch: bool = True, **fields) -> dict | None:
        allowed = {"title", "title_locked", "my_notes", "summary", "template_id", "folder_id",
                   "status", "error", "duration_s", "deleted"}
        fields = {k: v for k, v in fields.items() if k in allowed}
        if fields.get("deleted"):
            self.delete_note(note_id)
            return self.get_note(note_id)
        if not fields or self._is_deleted(note_id):    # a tombstone takes nothing (notes still being written, say)
            return self.get_note(note_id)
        if touch:
            fields["updated_at"] = self._touched(note_id)
        sets = ", ".join(f"{k}=?" for k in fields)
        with self._write:
            self.db.execute(f"UPDATE notes SET {sets} WHERE id=?", (*fields.values(), note_id))
            self._reindex(note_id)
        return self.get_note(note_id)

    def _touched(self, note_id: str) -> str:
        """The time a change to this note is stamped with: now, never before
        its last change (_after)."""
        r = self.db.execute("SELECT updated_at FROM notes WHERE id=?", (note_id,)).fetchone()
        return _after(r["updated_at"] if r else "")

    def _is_deleted(self, note_id: str) -> bool:
        r = self.db.execute("SELECT deleted FROM notes WHERE id=?", (note_id,)).fetchone()
        return bool(r and r["deleted"])

    def _is_live(self, note_id: str) -> bool:
        r = self.db.execute("SELECT deleted FROM notes WHERE id=?", (note_id,)).fetchone()
        return bool(r and not r["deleted"])

    def _empty(self, note_id: str) -> None:
        """Remove everything said in a note: its transcript, its sessions,
        what search knows of it, and its audio. The note's own row is the
        caller's business. Call with _write held."""
        for table in ("segments_fts", "segments", "sessions", "notes_fts", "retries", "dropped_segments",
                      "written_chunks", "rewrites", "note_route", "aside_chunks"):
            self.db.execute(f"DELETE FROM {table} WHERE note_id=?", (note_id,))
        try:
            remove_audio(note_id, self.audio_root)
        except ValueError:
            pass                                       # not an id a folder was ever made from

    def _entomb(self, note_id: str, when: str) -> None:
        """Leave only a note's tombstone, dated `when`. Call with _write held."""
        sets = ", ".join(f"{k}=?" for k in TOMBSTONE)
        self.db.execute(f"UPDATE notes SET {sets}, deleted=1, updated_at=? WHERE id=?",
                        (*TOMBSTONE.values(), when, note_id))
        self._empty(note_id)

    def delete_note(self, note_id: str) -> None:
        """Delete a note for good: see the top of this file for what goes."""
        with self._write:
            self._entomb(note_id, self._touched(note_id))
        self._settle()

    def _settle(self) -> None:
        """Write what was just removed through to the database file. Until a
        checkpoint the emptied pages sit in the write-ahead log, and the words
        are still in the main file; this makes a delete complete at once.
        PASSIVE never waits for a reader, and a checkpoint that cannot run is
        simply the next one's work."""
        try:
            self.db.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchall()
        except sqlite3.Error:
            pass

    def _empty_log(self, wait_ms: int = 250) -> bool:
        """Empty the write-ahead log file itself. _settle writes the newest
        pages into the database file, but the log keeps the earlier copies of
        what was deleted (the frames written when it was stored) until they
        happen to be written over, for as long as Waffler runs (security
        review, 11 Dec 2026: a forgotten voice's prints). Waits at most
        `wait_ms` for a reader or a writer to finish, so a recording is never
        held up for longer; True when the log is empty now. Never raises."""
        con = self.db
        try:
            con.execute(f"PRAGMA busy_timeout={int(wait_ms)}")
            busy = con.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
            return not busy
        except sqlite3.Error:
            return False
        finally:
            try:
                con.execute("PRAGMA busy_timeout=30000")    # as opened (Store.db: timeout=30)
            except sqlite3.Error:
                pass

    def purge_deleted(self) -> int:
        """Notes deleted before deleting removed anything (they were only
        marked and hidden) lose their content now, and are dated now so the
        account and the other devices are told again, this time with nothing
        in them. Audio left behind for any deleted note goes too. Runs when
        the store opens; a second run finds nothing. Returns notes emptied."""
        with self._write:
            old = [r["id"] for r in self.db.execute(
                "SELECT id FROM notes n WHERE deleted=1 AND (title<>'' OR my_notes<>'' OR summary<>'' "
                "OR error<>'' OR folder_id IS NOT NULL OR duration_s<>0 "
                "OR EXISTS(SELECT 1 FROM segments s WHERE s.note_id=n.id) "
                "OR EXISTS(SELECT 1 FROM sessions s WHERE s.note_id=n.id))").fetchall()]
            for note_id in old:
                self._entomb(note_id, now_iso())
            try:
                left = [p.name for p in self.audio_root.iterdir() if p.is_dir()]
            except OSError:
                left = []
            for name in left:
                if self._is_deleted(name):
                    try:
                        remove_audio(name, self.audio_root)
                    except ValueError:
                        pass
        if old:
            self._settle()
        return len(old)

    def wipe(self) -> None:
        """Delete every meeting, with no tombstones ("Delete all my data"):
        notes, transcripts, sessions, uploads, the notes' links to their lines,
        the search index and all the audio. The engine's settings (how far sync has got among them), the
        folders' names and the person's own templates stay, as Waffler's
        settings and snippets do. The file is then packed, so nothing deleted
        is left inside it."""
        with self._write:
            # The notes' links (links.py) are made when first used: made here
            # if missing, so a database that never had any wipes the same.
            self.db.execute("CREATE TABLE IF NOT EXISTS note_links (note_id TEXT NOT NULL, line TEXT NOT NULL, "
                            "segments TEXT NOT NULL, PRIMARY KEY(note_id, line))")
            for table in ("segments_fts", "notes_fts", "segments", "sessions", "uploads", "retries",
                          "dropped_segments", "written_chunks", "rewrites", "note_route", "note_links", "aside_chunks",
                          "notes"):
                self.db.execute(f"DELETE FROM {table}")
            try:                                       # the people known by voice go too (people_memory.py)
                from . import people_memory
                people_memory.wipe(self)
            except Exception:  # noqa: BLE001
                pass
            for statement in ("INSERT INTO segments_fts(segments_fts) VALUES('rebuild')",
                              "INSERT INTO notes_fts(notes_fts) VALUES('rebuild')",
                              "PRAGMA wal_checkpoint(TRUNCATE)", "VACUUM", "PRAGMA wal_checkpoint(TRUNCATE)"):
                try:
                    self.db.execute(statement).fetchall()
                except sqlite3.Error:
                    pass                               # a reader is busy: the rows are gone all the same
        shutil.rmtree(self.audio_root, ignore_errors=True)

    def get_note(self, note_id: str, with_segments: bool = False) -> dict | None:
        r = self.db.execute("SELECT * FROM notes WHERE id=?", (note_id,)).fetchone()
        if not r:
            return None
        note = dict(r)
        note["sessions"] = [dict(s) for s in self.db.execute(
            "SELECT * FROM sessions WHERE note_id=? ORDER BY n", (note_id,))]
        if with_segments:
            note["segments"] = self.segments(note_id)
        return note

    def list_notes(self, query: str = "", folder_id: str | None = None, limit: int = 200,
                   from_date: str | None = None, to_date: str | None = None,
                   space: str | None = None, by_last: bool = False) -> list[dict]:
        """The newest notes first: by when each began, or with `by_last` by when
        each was last recorded into. `space`: "" (own) or "team" for one space
        only (space_of), None for both."""
        where, args = ["n.deleted=0"], []
        if space is not None:
            where.append("n.space=?")
            args.append(space)
        if folder_id:
            where.append("n.folder_id=?")
            args.append(folder_id)
        if from_date or to_date:
            # The day it began, or a day more was recorded into it ("Add more"):
            # a call added to an older meeting is found on the day of the call.
            began, more, when = [], [], []
            if from_date:
                began.append("n.created_at>=?")
                more.append("x.started_at>=?")
                when.append(from_date)
            if to_date:
                began.append("n.created_at<=?")
                more.append("x.started_at<=?")
                when.append(to_date if "T" in to_date else to_date + "T23:59:59.999+00:00")
            where.append(f"(({' AND '.join(began)}) OR EXISTS (SELECT 1 FROM sessions x "
                         f"WHERE x.note_id=n.id AND {' AND '.join(more)}))")
            args += when + when
        order = "last_recorded_at" if by_last else "n.created_at"
        fts = _fts_query(query) if query else ""
        if fts:
            where.append("(n.id IN (SELECT note_id FROM notes_fts WHERE notes_fts MATCH ?) "
                         "OR n.id IN (SELECT note_id FROM segments_fts WHERE segments_fts MATCH ?))")
            args += [fts, fts]
        rows = self.db.execute(
            "SELECT n.id,n.title,n.status,n.folder_id,n.template_id,n.duration_s,n.created_at,"
            "n.updated_at,n.space,n.added_by,n.added_by_id,substr(n.summary,1,240) AS preview,"
            "(SELECT count(*) FROM segments s WHERE s.note_id=n.id) AS segment_count, "
            "max(n.created_at,coalesce((SELECT max(y.started_at) FROM sessions y WHERE y.note_id=n.id),'')) AS last_recorded_at "
            f"FROM notes n WHERE {' AND '.join(where)} ORDER BY {order} DESC LIMIT ?",
            (*args, limit)).fetchall()
        return [dict(r) for r in rows]

    # ── sessions and segments ───────────────────────────────────────────────
    def start_session(self, note_id: str) -> dict:
        """A new recording on this note. Its timeline starts where the note's
        transcript and earlier sessions end, so a resumed note reads as one."""
        with self._write:
            n = self.db.execute("SELECT coalesce(max(n),0)+1 FROM sessions WHERE note_id=?",
                                (note_id,)).fetchone()[0]
            offset = self.db.execute("SELECT duration_s FROM notes WHERE id=?",
                                     (note_id,)).fetchone()[0]
            sid = new_id()
            self.db.execute("INSERT INTO sessions(id,note_id,n,offset_s,started_at) VALUES(?,?,?,?,?)",
                            (sid, note_id, n, offset, now_iso()))
        # Where it went (route.py): this meeting's audio arrives on this
        # computer now (a recording, or a file imported here), kept or not
        # as Keep the audio says at this moment.
        route.note(self, note_id, route.HERE, "recorded")
        route.note(self, note_id, route.KEEP, "on" if self.settings().get("keep_audio", True) else "off",
                   replace=True)
        return {"id": sid, "note_id": note_id, "n": n, "offset_s": offset}

    def end_session(self, session_id: str, note_id: str, duration_s: float) -> None:
        with self._write:
            self.db.execute("UPDATE sessions SET ended_at=? WHERE id=?", (now_iso(), session_id))
        self.update_note(note_id, duration_s=duration_s)

    def replace_transcript(self, note_id: str, rewriting: bool = False) -> None:
        """The note's transcript is about to be made again from its audio:
        its lines go, their ids are remembered so sync never brings them back
        (a side that still merges lines by id holds them), and the note's
        `transcript_rev` says the new lines replace the old everywhere.
        `rewriting`: recorded in the same step (rewrites), until rewrite_done."""
        with self._write:
            self.db.execute("BEGIN")
            try:
                self._drop_lines(note_id)
                if rewriting:
                    self.db.execute("INSERT OR IGNORE INTO rewrites(note_id) VALUES(?)", (note_id,))
                ts = self._touched(note_id)
                self.db.execute("UPDATE notes SET transcript_rev=?, updated_at=? WHERE id=?",
                                (ts, ts, note_id))
                self.db.execute("COMMIT")
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
        route.forget(self, note_id, route.HEARD)       # the new lines say who heard them (route.py)

    def rewriting(self, note_id: str) -> bool:
        """Is this note's transcript being made again, its old lines gone?"""
        return self.db.execute("SELECT 1 FROM rewrites WHERE note_id=?", (note_id,)).fetchone() is not None

    def rewrite_done(self, note_id: str) -> None:
        with self._write:
            self.db.execute("DELETE FROM rewrites WHERE note_id=?", (note_id,))

    def mark_aside(self, note_id: str, name: str, line_id: str) -> None:
        """A chunk set aside, with the id of the line that says so."""
        with self._write:
            self.db.execute("INSERT OR REPLACE INTO aside_chunks(note_id,name,line_id) VALUES(?,?,?)",
                            (note_id, name, line_id or ""))

    def aside(self, note_id: str) -> list[tuple[str, str]]:
        """[(chunk name, its line's id)] of the parts set aside in a meeting."""
        return [(r[0], r[1]) for r in self.db.execute(
            "SELECT name, line_id FROM aside_chunks WHERE note_id=? ORDER BY name", (note_id,))]

    def unmark_aside(self, note_id: str, names) -> None:
        """These chunks are no longer set aside, nor recorded as written down."""
        names = [n for n in names or [] if isinstance(n, str)]
        with self._write:
            for name in names:
                self.db.execute("DELETE FROM aside_chunks WHERE note_id=? AND name=?", (note_id, name))
                self.db.execute("DELETE FROM written_chunks WHERE note_id=? AND name=?", (note_id, name))

    def _drop_lines(self, note_id: str) -> None:
        """Call with _write held."""
        self.db.execute("INSERT OR IGNORE INTO dropped_segments(id,note_id) "
                        "SELECT id,note_id FROM segments WHERE note_id=?", (note_id,))
        self.db.execute("DELETE FROM segments WHERE note_id=?", (note_id,))
        self.db.execute("DELETE FROM segments_fts WHERE note_id=?", (note_id,))
        self.db.execute("DELETE FROM written_chunks WHERE note_id=?", (note_id,))
        self.db.execute("DELETE FROM aside_chunks WHERE note_id=?", (note_id,))

    def add_segments(self, note_id: str, segments: list[dict], touch: bool = True,
                     new_text: bool = False, new_speaker: bool = False) -> list[dict]:
        """Store lines; one whose id is already here is left as it is, or with
        `new_text` (sync, the other side's copy is newer) given that text, and
        with `new_speaker` (... and that side knows speakers) its speaker.
        A line dropped when the transcript was made again never returns."""
        out = []
        with self._write:
            if not self._is_live(note_id):             # a line still being written down when the note went
                return out
            dropped = None
            for s in segments:
                text = " ".join(str(s.get("text", "")).split())
                if not text:
                    continue
                sid = s.get("id") or new_id()
                if s.get("id"):
                    if dropped is None:
                        dropped = {r[0] for r in self.db.execute(
                            "SELECT id FROM dropped_segments WHERE note_id=?", (note_id,))}
                    if sid in dropped:
                        continue
                    # Words corrected by hand win line by line, by when (line_edits.py);
                    # words never corrected follow the newer note (`new_text`).
                    edited = s.get("edited_at") if isinstance(s.get("edited_at"), str) else ""
                    if new_speaker and "speaker" in s:
                        # Who said it follows the newer note too, from a device
                        # that knows speakers: a meeting's lines are regrouped
                        # when it ends (speakers.settle).
                        who = speakers.clean_id(s.get("speaker"))
                        self.db.execute("UPDATE segments SET speaker=? WHERE id=? AND note_id=? AND speaker<>?",
                                        (who, sid, note_id, who))
                    if (edited and self.db.execute(
                            "UPDATE segments SET text=?, edited_at=? WHERE id=? AND note_id=? AND edited_at<?",
                            (text, edited, sid, note_id, edited)).rowcount) or (
                            not edited and new_text and self.db.execute(
                                "UPDATE segments SET text=? WHERE id=? AND note_id=? AND text<>? AND edited_at=''",
                                (text, sid, note_id, text)).rowcount):
                        self.db.execute("UPDATE segments_fts SET text=? WHERE segment_id=?", (text, sid))
                        continue
                cur = self.db.execute(
                    "INSERT OR IGNORE INTO segments(id,note_id,session_n,source,start_s,end_s,text,"
                    "created_at,edited_at,speaker) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (sid, note_id, int(s.get("session_n", 1)), s.get("source", "mic"),
                     float(s["start_s"]), float(s["end_s"]), text, s.get("created_at") or now_iso(),
                     s.get("edited_at") if isinstance(s.get("edited_at"), str) else "",
                     speakers.clean_id(s.get("speaker"))))
                if cur.rowcount:
                    self.db.execute("INSERT INTO segments_fts(segment_id,note_id,text) VALUES(?,?,?)",
                                    (sid, note_id, text))
                    out.append({**s, "id": sid, "text": text})
            if out and touch:
                self.db.execute("UPDATE notes SET updated_at=? WHERE id=?", (self._touched(note_id), note_id))
        if not self.db.in_transaction:                 # (add_chunk_lines keeps it once its lines are in)
            route.keep_heard(self, note_id)            # who wrote these lines down (route.py)
        return out

    def chunks_written(self, note_id: str, names) -> set[str]:
        """Which of these chunks (recorder.chunk_name) already have their
        lines stored. A job for this meeting starts with this question, so
        where it went (route.py) starts afresh for it on this thread."""
        route.begin_job(note_id)
        return self._chunks_written(note_id, names)

    def _chunks_written(self, note_id: str, names) -> set[str]:
        names = [n for n in names if isinstance(n, str)]
        if not names:
            return set()
        marks = ",".join("?" * len(names))
        return {r[0] for r in self.db.execute(
            f"SELECT name FROM written_chunks WHERE note_id=? AND name IN ({marks})", (note_id, *names))}

    def add_chunk_lines(self, note_id: str, segments: list[dict], chunks) -> list[dict]:
        """A chunk's (or a part's) lines, stored with the record that those
        chunks are written down, all or nothing. Lines for chunks already
        recorded are not stored again: a quit between storing them and
        marking the files leaves nothing twice."""
        chunks = [c for c in dict.fromkeys(chunks or []) if isinstance(c, str)]
        with self._write:
            if chunks and len(self._chunks_written(note_id, chunks)) == len(chunks):
                return []
            own = not self.db.in_transaction
            if own:
                self.db.execute("BEGIN")
            try:
                out = self.add_segments(note_id, segments)
                if self._is_live(note_id):
                    self.db.executemany("INSERT OR IGNORE INTO written_chunks(note_id, name) VALUES(?,?)",
                                        [(note_id, c) for c in chunks])
                if own:
                    self.db.execute("COMMIT")
            except BaseException:
                if own:
                    self.db.execute("ROLLBACK")
                raise
        if self._is_live(note_id):
            route.keep_heard(self, note_id)            # who wrote these lines down (route.py)
        return out

    def retext_segments(self, note_id: str, changes: list[tuple[str, str, str]],
                        touch: bool = True) -> int:
        """New text for lines already stored (a transcript's capitals and
        punctuation, tidy_lines.py): [(segment id, the text it has, the text
        to give it)]. A line is changed only if it still says what the caller
        checked. Its id, times and source are never touched, and search
        follows the new text. All of them or none. Returns lines changed."""
        done = 0
        with self._write:
            rows = None
            self.db.execute("BEGIN")
            try:
                for sid, old, new in changes:
                    new = " ".join(str(new).split())
                    if not new or not self.db.execute(
                            "UPDATE segments SET text=? WHERE id=? AND note_id=? AND text=?",
                            (new, sid, note_id, old)).rowcount:
                        continue
                    if rows is None:               # one pass over the index, not one per line
                        rows = {r["segment_id"]: r["rowid"] for r in self.db.execute(
                            "SELECT rowid, segment_id FROM segments_fts WHERE note_id=?", (note_id,))}
                    if sid in rows:
                        self.db.execute("UPDATE segments_fts SET text=? WHERE rowid=?", (new, rows[sid]))
                    else:
                        self.db.execute("INSERT INTO segments_fts(segment_id,note_id,text) VALUES(?,?,?)",
                                        (sid, note_id, new))
                    done += 1
                if done and touch:
                    self.db.execute("UPDATE notes SET updated_at=? WHERE id=?", (self._touched(note_id), note_id))
                self.db.execute("COMMIT")
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
        return done

    def segments(self, note_id: str) -> list[dict]:
        """Each line with `speaker` (its id or ""), `who` (speakers.py:
        the name, "Speaker 2", or Me/Them) and `edited_at` (line_edits.py)."""
        return speakers.with_labels(self, note_id, [dict(r) for r in self.db.execute(
            "SELECT id,session_n,source,speaker,start_s,end_s,text,created_at,edited_at FROM segments "
            "WHERE note_id=? ORDER BY start_s, source", (note_id,))])

    def transcript_text(self, note_id: str, labels: bool = True) -> str:
        """The transcript as plain text. Consecutive lines from one source are
        joined; a resumed session is marked."""
        lines, last_src, last_sess = [], None, None
        for s in self.segments(note_id):
            if last_sess is not None and s["session_n"] != last_sess:
                lines.append(f"--- recording resumed (part {s['session_n']}) ---")
                last_src = None
            last_sess = s["session_n"]
            if (s["source"], s["who"]) == last_src and lines:
                lines[-1] += " " + s["text"]
            else:
                lines.append(f"{s['who']}: {s['text']}" if labels else s["text"])
                last_src = (s["source"], s["who"])
        return "\n".join(lines)

    def search_segments(self, query: str, note_ids: list[str] | None = None,
                        limit: int = 20, space: str | None = None) -> list[dict]:
        fts = _fts_query(query)
        if not fts:
            return []
        sql = ("SELECT s.id,s.note_id,s.source,s.start_s,s.end_s,s.text,n.title,n.created_at,"
               "n.space,n.added_by,n.added_by_id "
               "FROM segments_fts f JOIN segments s ON s.id=f.segment_id "
               "JOIN notes n ON n.id=s.note_id WHERE segments_fts MATCH ? AND n.deleted=0")
        args: list = [fts]
        if space is not None:
            sql += " AND n.space=?"
            args.append(space)
        if note_ids:
            sql += f" AND s.note_id IN ({','.join('?' * len(note_ids))})"
            args += note_ids
        sql += " ORDER BY n.created_at DESC, s.start_s LIMIT ?"
        return [dict(r) for r in self.db.execute(sql, (*args, limit))]

    # ── uploads ─────────────────────────────────────────────────────────────
    def claim_upload(self, upload_id: str, note_id: str) -> bool:
        """True the first time an upload id is seen. A phone retries an upload
        whose reply it never received; the audio must not be added twice."""
        with self._write:
            cur = self.db.execute("INSERT OR IGNORE INTO uploads(id,note_id,created_at) VALUES(?,?,?)",
                                  (upload_id, note_id, now_iso()))
        return cur.rowcount == 1

    def release_upload(self, upload_id: str) -> None:
        with self._write:
            self.db.execute("DELETE FROM uploads WHERE id=?", (upload_id,))

    # ── folders and templates ───────────────────────────────────────────────
    def folders(self, space: str | None = None) -> list[dict]:
        """The folders, by name. `space`: "" (own) or "team" for one space's
        only, None for both (each then says its `space`)."""
        where, args = "f.deleted=0", ()
        if space is not None:
            where, args = "f.deleted=0 AND f.space=?", (space,)
        rows = [dict(r) for r in self.db.execute(
            "SELECT f.id,f.name,(SELECT count(*) FROM notes n WHERE n.folder_id=f.id AND n.deleted=0)"
            f" AS note_count, f.space FROM folders f WHERE {where} ORDER BY f.name COLLATE NOCASE", args)]
        if space is not None:
            for r in rows:
                r.pop("space")
        return rows

    def save_folder(self, name: str, folder_id: str | None = None, space: str = OWN) -> dict:
        """Make a folder in `space`, or rename one (it stays in its space)."""
        fid = folder_id or new_id()
        with self._write:
            self.db.execute("INSERT INTO folders(id,name,updated_at,space) VALUES(?,?,?,?) ON CONFLICT(id) "
                            "DO UPDATE SET name=excluded.name, updated_at=excluded.updated_at",
                            (fid, name.strip() or "Untitled", now_iso(), TEAM if space == TEAM else OWN))
        return {"id": fid, "name": name}

    def delete_folder(self, folder_id: str) -> None:
        with self._write:
            self.db.execute("UPDATE folders SET deleted=1, updated_at=? WHERE id=?",
                            (now_iso(), folder_id))
            for r in self.db.execute("SELECT id FROM notes WHERE folder_id=?", (folder_id,)).fetchall():
                self.update_note(r["id"], folder_id=None)

    def folder_named(self, name: str, limit: int = MAX_FOLDERS, *, space: str = OWN) -> dict | None:
        """The folder with this name in `space`, whatever its capitals; made
        if there is none. None when the name is empty or there are already
        `limit` folders. `made` says which happened."""
        name = " ".join(str(name or "").split())
        if not name:
            return None
        with self._write:
            folders = self.folders(space)
            same = next((f for f in folders if f["name"].casefold() == name.casefold()), None)
            if same:
                return {**same, "made": False}
            if len(folders) >= limit:
                return None
            made = self.save_folder(name, space=space)
        return {"id": made["id"], "name": name, "note_count": 0, "made": True}

    # ── a meeting from another app ──────────────────────────────────────────
    def import_external(self, source: str, external_id: str, *, title: str, meeting_at: str,
                        summary: str = "", my_notes: str = "", lines: list[dict] | None = None,
                        part: int = 1, duration_s: float | None = None, folder_id: str | None = None,
                        folder_name: str | None = None, whole_parts_only: bool = False,
                        space: str = OWN, added_by: str = "", added_by_id: str = "") -> dict:
        """Bring in one meeting from another notes app, as an ordinary meeting.
        "Import from Granola" and the Claude link's import_meeting both end
        here, and the account service's import_meeting follows the same rules,
        so one meeting imported three ways is one meeting.

        Its id comes from `source` and `external_id` (import_id), so a second
        import finds the first: the title and notes are brought up to date and
        no line is stored twice. A transcript arrives whole (`part` 1) or in
        numbered parts; a part whose first line is already here is skipped.
        `lines` are {"source": "mic" or "system", "text", "start_s" or None};
        a line with no time follows the one before, and lasts as long as it
        would take to say.

        A meeting the person deleted is not brought back. Titles, notes and
        lines are cut to IMPORT_TITLE, IMPORT_NOTES and IMPORT_LINE. Past
        IMPORT_TRANSCRIPT characters no more lines are stored and the answer
        says `transcript_truncated` (with `whole_parts_only`, the part is
        refused instead and none of it is stored). `folder_name` files it in
        the folder of that name, made if need be (folder_named).

        Answers {"ok": True, "id", "created", "lines_added", "part_already_stored",
        "transcript_truncated"} or {"ok": False, "reason", "id"}."""
        source = " ".join(clean_text(source, 40).split())
        external_id = clean_text(external_id, 200)
        if not source or not external_id:
            return {"ok": False, "reason": IMPORT_NO_ID, "id": ""}
        try:
            when = datetime.fromisoformat(str(meeting_at).replace("Z", "+00:00"))
        except ValueError:
            return {"ok": False, "reason": IMPORT_BAD_DATE, "id": ""}
        if when.tzinfo is None:
            when = when.astimezone()
        when_iso = when.astimezone(timezone.utc).isoformat(timespec="milliseconds")
        title = " ".join(clean_text(title, IMPORT_TITLE).split()) or "Untitled"
        summary, my_notes = clean_text(summary, IMPORT_NOTES), clean_text(my_notes, IMPORT_NOTES)
        try:
            part = max(1, min(int(part or 1), 99))
        except (TypeError, ValueError):
            part = 1
        said = []
        for line in lines or []:
            text = " ".join(clean_text(line.get("text"), IMPORT_LINE).split())
            if text:
                said.append({"source": "system" if line.get("source") == "system" else "mic",
                             "text": text, "start_s": line.get("start_s")})

        nid = import_id(source, external_id)
        space = TEAM if space == TEAM else OWN
        with self._write:
            if folder_id is not None and not any(f["id"] == folder_id for f in self.folders(space)):
                return {"ok": False, "reason": IMPORT_NO_FOLDER, "id": nid}
            note = self.get_note(nid)
            if note is not None and note["deleted"]:
                return {"ok": False, "reason": IMPORT_DELETED, "id": nid}
            if note is not None and (note.get("space") or OWN) != space:
                return {"ok": False, "reason": IMPORT_OTHER_SPACE, "id": nid}
            if folder_id is None and folder_name:
                folder_id = (self.folder_named(folder_name, space=space) or {}).get("id")
            created = note is None
            if created:
                self.create_note(title=title, folder_id=folder_id, note_id=nid, space=space,
                                 added_by=added_by, added_by_id=added_by_id)
                self.db.execute("UPDATE notes SET created_at=?, title_locked=1 WHERE id=?", (when_iso, nid))
            fields: dict = {}
            if part == 1:
                fields["title"] = title
                if summary:
                    fields["summary"] = summary
                if my_notes:
                    fields["my_notes"] = my_notes
                if folder_id is not None:
                    fields["folder_id"] = folder_id

            have = self.db.execute("SELECT coalesce(sum(length(text)),0), coalesce(max(end_s),0) "
                                   "FROM segments WHERE note_id=?", (nid,)).fetchone()
            stored, clock = int(have[0]), float(have[1])
            already = bool(self.db.execute("SELECT 1 FROM segments WHERE id=?",
                                           (import_id(nid, f"{part}:0"),)).fetchone())
            added, truncated = 0, False
            if said and not already:
                if whole_parts_only and stored + sum(len(line["text"]) for line in said) > IMPORT_TRANSCRIPT:
                    return {"ok": False, "reason": IMPORT_TOO_LONG, "id": nid}
                rows = []
                for i, line in enumerate(said):
                    if stored + len(line["text"]) > IMPORT_TRANSCRIPT:
                        truncated = True
                        break
                    stored += len(line["text"])
                    start = line["start_s"]
                    if not isinstance(start, (int, float)) or isinstance(start, bool) \
                            or not 0 <= start < 86_400 * 2:
                        start = clock                  # no time given: it follows the line before
                    # A line takes as long as it would to say (15 characters a second).
                    end = max(start + 0.5, start + len(line["text"]) / 15)
                    clock = max(clock, end)
                    rows.append({"id": import_id(nid, f"{part}:{i}"), "source": line["source"],
                                 "start_s": round(start, 2), "end_s": round(end, 2),
                                 "text": line["text"], "created_at": when_iso})
                added = len(self.add_segments(nid, rows, touch=False))
            length = float(self.db.execute("SELECT coalesce(max(end_s),0) FROM segments WHERE note_id=?",
                                           (nid,)).fetchone()[0])
            if isinstance(duration_s, (int, float)) and not isinstance(duration_s, bool) \
                    and 0 < duration_s < 86_400:
                length = max(length, float(duration_s))
            self.update_note(nid, **fields, duration_s=length, status="ready")
        return {"ok": True, "id": nid, "created": created, "lines_added": added,
                "part_already_stored": already and bool(said), "transcript_truncated": truncated}

    def templates(self) -> list[dict]:
        return [dict(r) for r in self.db.execute(
            "SELECT id,name,prompt,builtin FROM templates WHERE deleted=0 "
            "ORDER BY builtin DESC, name COLLATE NOCASE")]

    def template(self, template_id: str) -> dict:
        r = self.db.execute("SELECT id,name,prompt,builtin FROM templates WHERE id=? AND deleted=0",
                            (template_id,)).fetchone()
        return dict(r) if r else self.template("general")

    def save_template(self, name: str, prompt: str, template_id: str | None = None) -> dict:
        tid = template_id or new_id()
        with self._write:
            self.db.execute(
                "INSERT INTO templates(id,name,prompt,builtin,updated_at) VALUES(?,?,?,0,?) "
                "ON CONFLICT(id) DO UPDATE SET name=excluded.name, prompt=excluded.prompt, "
                "updated_at=excluded.updated_at, deleted=0 WHERE templates.builtin=0",
                (tid, name.strip() or "Untitled", prompt, now_iso()))
        return self.template(tid)

    def delete_template(self, template_id: str) -> None:
        with self._write:
            self.db.execute("UPDATE templates SET deleted=1, updated_at=? WHERE id=? AND builtin=0",
                            (now_iso(), template_id))

    # ── sync ────────────────────────────────────────────────────────────────
    def export_changes(self, since: str = "", space: str = OWN) -> dict:
        """Everything in `space` changed after `since` (an ISO time), for
        sync: the person's own space unless "team" is asked for, which has no
        templates of its own here. A deleted note goes as its tombstone and
        nothing else, whatever the row holds."""
        space = TEAM if space == TEAM else OWN
        notes = []
        for r in self.db.execute("SELECT * FROM notes WHERE updated_at>? AND space=? ORDER BY updated_at",
                                 (since, space)).fetchall():
            if r["deleted"]:
                notes.append(tombstone(r))
                continue
            n = _bare(r)
            n["sessions"] = [dict(s) for s in self.db.execute(
                "SELECT * FROM sessions WHERE note_id=?", (n["id"],))]
            n["segments"] = [dict(s) for s in self.db.execute(
                "SELECT * FROM segments WHERE note_id=?", (n["id"],))]
            n["dropped_lines"] = line_edits.dropped(self, n["id"])     # lines deleted: never brought back
            n["speakers"] = speakers.export_rows(self, n["id"])
            notes.append(n)
        folders = [_bare(r) for r in self.db.execute(
            "SELECT * FROM folders WHERE updated_at>? AND space=?", (since, space))]
        templates = [] if space == TEAM else [dict(r) for r in self.db.execute(
            "SELECT * FROM templates WHERE builtin=0 AND updated_at>?", (since,))]
        return {"notes": notes, "folders": folders, "templates": templates, "now": now_iso()}

    def import_changes(self, changes: dict, space: str = OWN) -> dict:
        """Merge another device's changes: a note's fields from whichever side
        edited it last, its segments and sessions from both.

        `space` is the space they came from: the person's own unless "team".
        A note or folder new here is kept in that space; one this computer
        holds in the other space is left alone (a meeting is in one space
        only, and a move gives it a new id). A team's note says who added it
        (`added_by`: {"id", "name"}). The team's templates are not taken.

        A note deleted somewhere else arrives marked `deleted`. If that is
        the last word on it (it is newer than this computer's copy, and the
        note is not being recorded here), this computer's copy goes the same
        way as one deleted here: content and audio removed, a tombstone left.
        Whatever came with it is not stored: an older service still sends a
        deleted note's transcript. A note that is a tombstone here takes no
        transcript either, unless a newer edit elsewhere brings it back."""
        applied = 0
        space = TEAM if space == TEAM else OWN
        with self._write:
            for n in changes.get("notes", []):
                mine = self.db.execute("SELECT updated_at,status,error,deleted,duration_s,transcript_rev,space "
                                       "FROM notes WHERE id=?", (n["id"],)).fetchone()
                if mine is not None and mine["space"] != space:
                    continue                           # the other space's: never touched from this one
                by = n.get("added_by") if space == TEAM and isinstance(n.get("added_by"), dict) else {}
                by_name = by.get("name") if isinstance(by.get("name"), str) else ""
                by_id = by.get("id") if isinstance(by.get("id"), str) else ""
                cols = ["title", "title_locked", "my_notes", "summary", "template_id", "folder_id",
                        "status", "error", "duration_s", "created_at", "updated_at", "deleted"]
                gone = bool(n.get("deleted"))
                vals = {c: n.get(c) for c in cols}
                # A note being recorded elsewhere arrives as simply "ready" here.
                if vals["status"] in ("recording", "processing"):
                    vals["status"] = "ready"
                if gone:
                    vals.update(TOMBSTONE, deleted=1)
                taken = False
                if mine is None:
                    self.db.execute(
                        f"INSERT INTO notes(id,{','.join(cols)},space,added_by,added_by_id) "
                        f"VALUES(?{',?' * len(cols)},?,?,?)",
                        (n["id"], *[vals[c] for c in cols], space, by_name[:200], by_id[:64]))
                    taken = True
                elif n["updated_at"] > mine["updated_at"] and mine["status"] != "recording":
                    if not gone:
                        vals["duration_s"] = max(vals["duration_s"] or 0, mine["duration_s"])
                        if self._working_on(n["id"], mine["status"]):
                            # Being written down here, or a try booked to finish
                            # it: how that stands is this computer's to say.
                            vals["status"], vals["error"] = mine["status"], mine["error"]
                    self.db.execute(f"UPDATE notes SET {','.join(c + '=?' for c in cols)} WHERE id=?",
                                    (*[vals[c] for c in cols], n["id"]))
                    taken = True
                if space == TEAM and by_name and not gone:     # who added it, as the team now names them
                    self.db.execute("UPDATE notes SET added_by=?, added_by_id=? WHERE id=?",
                                    (by_name[:200], by_id[:64], n["id"]))
                applied += taken
                if gone and taken and mine is not None and not mine["deleted"]:
                    self._empty(n["id"])               # (a tombstone, or a note never held, has nothing to remove)
                if gone or (not taken and mine["deleted"]):
                    continue                           # nothing is added to, or taken from, a deleted note
                for s in n.get("sessions", []):
                    self.db.execute(
                        "INSERT OR IGNORE INTO sessions(id,note_id,n,offset_s,started_at,ended_at) "
                        "VALUES(?,?,?,?,?,?)", (s["id"], s["note_id"], s["n"], s["offset_s"],
                                                s["started_at"], s.get("ended_at")))
                # The transcript was made again over there, after any remake
                # here: its lines replace these instead of joining them.
                rev = sane_rev(n.get("transcript_rev"))
                mine_rev = sane_rev(mine["transcript_rev"]) if mine is not None else ""
                if mine is not None and mine["transcript_rev"] and not mine_rev:
                    # One taken before it was checked: it hides no lines from now on.
                    self.db.execute("UPDATE notes SET transcript_rev='' WHERE id=?", (n["id"],))
                if rev and (mine is None or (rev > mine_rev and mine["status"] != "recording")):
                    if mine is not None:
                        self._drop_lines(n["id"])
                    self.db.execute("UPDATE notes SET transcript_rev=? WHERE id=?", (rev, n["id"]))
                if line_edits.take_dropped(self, n["id"], n.get("dropped_lines")):
                    self.db.execute("UPDATE notes SET updated_at=? WHERE id=?", (self._touched(n["id"]), n["id"]))
                # Lines made before the transcript was last made again are the
                # old transcript's (the account keeps every line it was sent):
                # a computer that never held them must not take them now.
                held = self.db.execute("SELECT transcript_rev FROM notes WHERE id=?", (n["id"],)).fetchone()
                segs = _since(n.get("segments", []), sane_rev(held["transcript_rev"]) if held else "")
                self.add_segments(n["id"], segs, touch=False, new_text=taken,
                                  new_speaker=taken and isinstance(n.get("speakers"), list))
                speakers.take_rows(self, n["id"], n.get("speakers"))
                self._reindex(n["id"])
            for f in changes.get("folders", []):
                self.db.execute(
                    "INSERT INTO folders(id,name,updated_at,deleted,space) VALUES(?,?,?,?,?) "
                    "ON CONFLICT(id) DO UPDATE SET name=excluded.name, updated_at=excluded.updated_at,"
                    " deleted=excluded.deleted WHERE excluded.updated_at>folders.updated_at"
                    " AND folders.space=excluded.space",
                    (f["id"], f["name"], f["updated_at"], f.get("deleted", 0), space))
            for t in (changes.get("templates", []) if space == OWN else []):
                self.db.execute(
                    "INSERT INTO templates(id,name,prompt,builtin,updated_at,deleted) "
                    "VALUES(?,?,?,0,?,?) ON CONFLICT(id) DO UPDATE SET name=excluded.name, "
                    "prompt=excluded.prompt, updated_at=excluded.updated_at, deleted=excluded.deleted "
                    "WHERE excluded.updated_at>templates.updated_at AND templates.builtin=0",
                    (t["id"], t["name"], t["prompt"], t["updated_at"], t.get("deleted", 0)))
        return {"applied": applied}

    # ── team spaces: forgetting the team's copy, a meeting moved ────────────
    def _note_tables(self) -> list[str]:
        """Every table that keeps something of a note by its id."""
        names = [r["name"] for r in self.db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        return [t for t in names if t != "notes" and "note_id" in self._columns(t)]

    def drop_note(self, note_id: str) -> None:
        """Remove a note from this computer and leave nothing, not even a
        tombstone: for a note that is not this computer's to keep (the
        team's, once the person is no longer in it) or one that moved and
        lives on under a new id. Nothing is sent anywhere because of it.
        Call with _write held, or on its own."""
        with self._write:
            for table in self._note_tables():
                self.db.execute(f"DELETE FROM {table} WHERE note_id=?", (note_id,))
            self.db.execute("DELETE FROM notes WHERE id=?", (note_id,))
            try:
                remove_audio(note_id, self.audio_root)
            except ValueError:
                pass

    def _make_own(self, note_id: str) -> None:
        self.db.execute("UPDATE notes SET space='', added_by='', added_by_id='', folder_id=NULL, "
                        "updated_at=? WHERE id=?", (self._touched(note_id), note_id))

    def make_own(self, note_id: str) -> bool:
        """A meeting marked as the team's that the team never had: the
        person's own from now on, sent with their own at the next round."""
        with self._write:
            row = self.db.execute("SELECT space, deleted FROM notes WHERE id=?", (note_id,)).fetchone()
            if row is None or row["deleted"] or row["space"] != TEAM:
                return False
            self._make_own(note_id)
        return True

    def recorded_here(self, note_id: str) -> bool:
        """Whether this computer holds a recording of the note. Recordings are
        never synced, so one that is here was made or imported here, and there
        is no other copy of it."""
        try:
            folder = self.audio_root / safe_note_id(note_id)
        except ValueError:
            return False
        return folder.is_dir() and any(p.is_file() for p in folder.rglob("*"))

    def forget_space(self, space: str, keep=()) -> dict:
        """Remove everything of `space` ("team") from this computer: its
        notes, their transcripts and audio, and its folders, with no
        tombstones (nothing is sent anywhere because of it). The notes in
        `keep`, and every one whose recording is on this computer
        (recorded_here), stay, as the person's own from now on: in no folder,
        no one named as adding them, and dated now so their own space's sync
        sends them. {"dropped": n, "kept": n}."""
        if space != TEAM:
            raise ValueError("only the team's space is ever forgotten")
        keep = set(keep or ())
        with self._write:
            rows = self.db.execute("SELECT id, deleted FROM notes WHERE space=?", (space,)).fetchall()
            dropped = kept = 0
            for nid, deleted in [(r["id"], r["deleted"]) for r in rows]:
                if nid in keep or (not deleted and self.recorded_here(nid)):
                    self._make_own(nid)
                    kept += 1
                else:
                    self.drop_note(nid)
                    dropped += 1
            self.db.execute("DELETE FROM folders WHERE space=?", (space,))
        if dropped:
            self._settle()
            self._empty_log()
        return {"dropped": dropped, "kept": kept}

    def move_audio(self, from_id: str, to_id: str) -> bool:
        """A meeting moved to the other space under a new id: its audio on
        this computer goes with it. True when there was audio to move."""
        try:
            old = self.audio_root / safe_note_id(from_id)
            new = self.audio_root / safe_note_id(to_id)
        except ValueError:
            return False
        if not old.is_dir() or new.exists():
            return False
        old.rename(new)
        return True

    # ── retries (this computer's own work, never synced) ─────────────────────
    def _working_on(self, note_id: str, status: str) -> bool:
        """This computer has work pending on the note: it is being recorded or
        written down here, or a try is booked to finish it. Its status and
        error are then this computer's own, whatever sync brings."""
        if status in ("recording", "processing"):
            return True
        return self.db.execute("SELECT 1 FROM retries WHERE note_id=?", (note_id,)).fetchone() is not None

    def schedule_retry(self, note_id: str, now: float) -> float:
        """Book another try for a note that could not be finished. Returns when."""
        with self._write:
            r = self.db.execute("SELECT attempts FROM retries WHERE note_id=?", (note_id,)).fetchone()
            attempts = (r["attempts"] if r else 0) + 1
            when = now + RETRY_AFTER_S[min(attempts, len(RETRY_AFTER_S)) - 1]
            self.db.execute("INSERT INTO retries(note_id,attempts,next_at) VALUES(?,?,?) "
                            "ON CONFLICT(note_id) DO UPDATE SET attempts=excluded.attempts, "
                            "next_at=excluded.next_at", (note_id, attempts, when))
        return when

    def clear_retry(self, note_id: str) -> None:
        with self._write:
            self.db.execute("DELETE FROM retries WHERE note_id=?", (note_id,))

    def retries(self) -> dict:
        """{note id: {"attempts", "next_at"}} for every try booked."""
        return {r["note_id"]: {"attempts": r["attempts"], "next_at": r["next_at"]}
                for r in self.db.execute("SELECT * FROM retries")}

    def interrupted_notes(self) -> list[tuple[str, str]]:
        """[(id, status)] of the notes Waffler closed in the middle of:
        still 'recording' or 'processing'."""
        return [(r["id"], r["status"]) for r in self.db.execute(
            "SELECT id,status FROM notes WHERE status IN ('recording','processing') AND deleted=0")]

    def open_sessions(self, note_id: str) -> list[str]:
        """A note's recordings that were never ended (Waffler closed during them)."""
        return [r["id"] for r in self.db.execute(
            "SELECT id FROM sessions WHERE note_id=? AND ended_at IS NULL", (note_id,))]

    def recover_interrupted(self) -> int:
        """Notes left 'recording' or 'processing' by a crash become ready again."""
        with self._write:
            cur = self.db.execute("UPDATE notes SET status='ready' "
                                  "WHERE status IN ('recording','processing')")
        return cur.rowcount


def wait_until(predicate, timeout: float = 10.0, step: float = 0.05) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if predicate():
            return True
        time.sleep(step)
    return bool(predicate())
