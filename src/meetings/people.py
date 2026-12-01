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


# ── by hand, on the Meetings page ───────────────────────────────────────────

def key_of(name: str, email: str) -> str:
    """One person, whatever the meeting: their address, else their name."""
    return (email or "").strip().lower() or " ".join((name or "").split()).lower()


def add_person(store, note_id: str, name, email="") -> bool:
    """Add one person to a meeting (source "added"). False when the name is
    empty, they are already there, or the meeting is gone or full."""
    ensure(store)
    rows = _rows([{"name": name, "email": email}])
    if not rows:
        return False
    n, e, _ = rows[0]
    with store._write:
        if not store.db.execute("SELECT 1 FROM notes WHERE id=? AND deleted=0", (note_id,)).fetchone():
            return False
        have = store.db.execute("SELECT name, email, position FROM note_people WHERE note_id=?", (note_id,)).fetchall()
        if any(key_of(r["name"], r["email"]) == key_of(n, e) or (e and r["email"].lower() == e.lower())
               for r in have) or len(have) >= MAX_PEOPLE:
            return False
        store.db.execute("INSERT INTO note_people(note_id, position, name, email, me, source) VALUES(?,?,?,?,0,?)",
                         (note_id, max([r["position"] for r in have] or [-1]) + 1, n, e, "added"))
    return True


def remove_person(store, note_id: str, key: str) -> bool:
    """Remove one person from a meeting, by key_of (or their address or name)."""
    ensure(store)
    want = " ".join(str(key or "").split()).lower()
    if not want:
        return False
    with store._write:
        for r in store.db.execute("SELECT name, email, position FROM note_people WHERE note_id=?",
                                  (note_id,)).fetchall():
            if want in (key_of(r["name"], r["email"]), r["name"].lower(), r["email"].lower()):
                store.db.execute("DELETE FROM note_people WHERE note_id=? AND position=?", (note_id, r["position"]))
                return True
    return False


def everyone(store) -> list:
    """[{"key", "name", "count"}]: each person in the meetings (not the
    person themselves), with how many meetings, most first."""
    ensure(store)
    seen: dict[str, dict] = {}
    for r in store.db.execute("SELECT p.note_id, p.name, p.email FROM note_people p JOIN notes n "
                              "ON n.id=p.note_id AND n.deleted=0 WHERE p.me=0"):
        k = key_of(r["name"], r["email"])
        if not k:
            continue
        p = seen.setdefault(k, {"key": k, "name": r["name"] or r["email"], "notes": set()})
        if len(r["name"]) > len(p["name"]):
            p["name"] = r["name"]
        p["notes"].add(r["note_id"])
    out = [{"key": p["key"], "name": p["name"], "count": len(p["notes"])} for p in seen.values()]
    return sorted(out, key=lambda p: (-p["count"], p["name"].lower()))


def note_ids_with(store, key: str) -> list:
    """The live meetings this person (key_of) was in."""
    ensure(store)
    want = " ".join(str(key or "").split()).lower()
    return sorted({r["note_id"] for r in store.db.execute(
        "SELECT p.note_id, p.name, p.email FROM note_people p JOIN notes n ON n.id=p.note_id AND n.deleted=0")
        if key_of(r["name"], r["email"]) == want})


def names_by_note(store, note_ids) -> dict:
    """{note id: [names]} for the list, the person themselves left out."""
    ensure(store)
    ids = list(note_ids)
    out: dict[str, list] = {}
    for i in range(0, len(ids), 500):
        part = ids[i:i + 500]
        for r in store.db.execute(f"SELECT note_id, name, email FROM note_people WHERE me=0 AND note_id IN "
                                  f"({','.join('?' * len(part))}) ORDER BY note_id, position", part):
            out.setdefault(r["note_id"], []).append(r["name"] or r["email"])
    return out
