"""Who was in a meeting, and which calendar event it was.

Kept beside the notes, in the same database, in two tables of this module's
own (so the notes table and its sync are not changed):

  note_people   note_id, position, name, email, me, source ("calendar",
                "Granola")
  note_events   note_id, event_id, starts_at: the calendar event a meeting
                was recorded for

A note that is deleted (or every note, "Delete all my data") takes its rows
with it: two triggers on the notes table remove them in the same statement,
so no name outlives its meeting. The tables are made the first time they are
needed (``ensure``); nothing here runs unless a meeting has people.

Names and addresses are the person's contacts: never logged.

Not synced to the account or the iPhone yet: they stay on this computer.
"""
from __future__ import annotations

MAX_PEOPLE = 100
MAX_NAME = 120
MAX_EMAIL = 200

SCHEMA = """
CREATE TABLE IF NOT EXISTS note_people (
  note_id TEXT NOT NULL,
  position INTEGER NOT NULL,
  name TEXT NOT NULL DEFAULT '',
  email TEXT NOT NULL DEFAULT '',
  me INTEGER NOT NULL DEFAULT 0,
  source TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (note_id, position)
);
CREATE TABLE IF NOT EXISTS note_events (
  note_id TEXT PRIMARY KEY,
  event_id TEXT NOT NULL DEFAULT '',
  starts_at REAL NOT NULL DEFAULT 0
);
CREATE TRIGGER IF NOT EXISTS note_people_on_delete AFTER UPDATE OF deleted ON notes
WHEN NEW.deleted = 1 BEGIN
  DELETE FROM note_people WHERE note_id = NEW.id;
  DELETE FROM note_events WHERE note_id = NEW.id;
END;
CREATE TRIGGER IF NOT EXISTS note_people_on_remove AFTER DELETE ON notes BEGIN
  DELETE FROM note_people WHERE note_id = OLD.id;
  DELETE FROM note_events WHERE note_id = OLD.id;
END;
"""


def ensure(store) -> None:
    with store._write:
        store.db.executescript(SCHEMA)


def _clean(value, limit: int) -> str:
    return " ".join(str(value).split())[:limit] if isinstance(value, str) else ""


def _rows(people) -> list:
    """[(name, email, me)] without blanks or repeats (by address, else by name)."""
    out, seen = [], set()
    for p in people or ():
        if isinstance(p, dict):
            name, email, me = p.get("name"), p.get("email"), p.get("me")
        else:
            name, email, me = getattr(p, "name", ""), getattr(p, "email", ""), getattr(p, "me", False)
        name, email = _clean(name, MAX_NAME), _clean(email, MAX_EMAIL)
        key = email.lower() or name.lower()
        if not key or key in seen:
            continue
        seen.add(key)
        out.append((name, email, 1 if me is True else 0))
        if len(out) >= MAX_PEOPLE:
            break
    return out


def set_people(store, note_id: str, people, source: str) -> int:
    """Replace a note's people. A deleted or missing note takes none.
    Returns how many were kept."""
    ensure(store)
    rows = _rows(people)
    with store._write:
        live = store.db.execute("SELECT 1 FROM notes WHERE id=? AND deleted=0", (note_id,)).fetchone()
        if not live:
            return 0
        store.db.execute("DELETE FROM note_people WHERE note_id=?", (note_id,))
        store.db.executemany(
            "INSERT INTO note_people(note_id, position, name, email, me, source) VALUES(?,?,?,?,?,?)",
            [(note_id, i, n, e, m, source) for i, (n, e, m) in enumerate(rows)])
    return len(rows)


def people(store, note_id: str) -> list:
    """[{"name", "email", "me", "source"}] in the order they were given."""
    ensure(store)
    return [{"name": r["name"], "email": r["email"], "me": bool(r["me"]), "source": r["source"]}
            for r in store.db.execute(
                "SELECT p.* FROM note_people p JOIN notes n ON n.id = p.note_id AND n.deleted = 0 "
                "WHERE p.note_id=? ORDER BY p.position", (note_id,))]


def link_event(store, note_id: str, event_id: str, starts_at: float) -> None:
    ensure(store)
    with store._write:
        if store.db.execute("SELECT 1 FROM notes WHERE id=? AND deleted=0", (note_id,)).fetchone():
            store.db.execute("INSERT OR REPLACE INTO note_events(note_id, event_id, starts_at) VALUES(?,?,?)",
                             (note_id, str(event_id or "")[:300], float(starts_at or 0)))


def event_of(store, note_id: str) -> dict | None:
    ensure(store)
    r = store.db.execute("SELECT event_id, starts_at FROM note_events WHERE note_id=?", (note_id,)).fetchone()
    return {"event_id": r["event_id"], "starts_at": r["starts_at"]} if r else None
