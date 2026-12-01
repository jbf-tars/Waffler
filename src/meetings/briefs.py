"""A short brief before a meeting, from the person's own past meetings with
the same people (people.py): when they last met, what was decided, and the
next steps still open. Read straight from the notes already written: no
model is asked, nothing is looked up on the web, no email is read.

Shown in "Meeting in a minute" (src/meeting_assist.py, only with "Use my
calendar" on) as one line, and on the page of a new meeting that came from a
calendar event, in full.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone

from . import people as _people

MAX_DECIDED = 4
MAX_OPEN = 6
MAX_MEETINGS = 10

_HEAD = re.compile(r"^\s*#{1,6}\s+(.*)$")
_BULLET = re.compile(r"^\s*(?:[-*•+]|\d+[.)])\s+(.*)$")
_DECIDED = re.compile(r"decision|decided|agreed|agreement", re.I)
_STEPS = re.compile(r"next step|action|follow.?up|to.?do", re.I)


def _attendee(p):
    if isinstance(p, dict):
        return p.get("name") or "", p.get("email") or "", p.get("me") is True
    return getattr(p, "name", "") or "", getattr(p, "email", "") or "", getattr(p, "me", False) is True


def _sections(summary: str) -> tuple[list[str], list[str]]:
    """(decisions, open next steps) from one meeting's notes."""
    decided, steps, kind = [], [], None
    for line in (summary or "").splitlines():
        h = _HEAD.match(line)
        if h:
            kind = "decided" if _DECIDED.search(h.group(1)) else "steps" if _STEPS.search(h.group(1)) else None
            continue
        b = _BULLET.match(line)
        if not b or not kind:
            continue
        text = b.group(1).strip()
        if re.match(r"^\[[xX]\]", text) or (text.startswith("~~") and text.endswith("~~")):
            continue                                   # ticked or struck out: not open
        text = re.sub(r"^\[ \]\s*", "", text).strip()
        if text:
            (decided if kind == "decided" else steps).append(text)
    return decided, steps


def brief(store, attendees, now: datetime | None = None, leave_out: str | None = None) -> dict | None:
    """{"people", "meetings", "last": {id, title, created_at}, "decided", "open"}
    or None when none of these people (the person themselves aside) was in
    an earlier meeting."""
    keys = {}
    for p in attendees or ():
        name, email, me = _attendee(p)
        k = _people.key_of(name, email)
        if k and not me:
            keys[k] = " ".join(name.split()) or email
    if not keys:
        return None
    _people.ensure(store)
    found: dict[str, set] = {}
    names: dict[str, str] = {}
    for r in store.db.execute("SELECT p.note_id, p.name, p.email FROM note_people p JOIN notes n "
                              "ON n.id=p.note_id AND n.deleted=0 WHERE p.me=0"):
        k = _people.key_of(r["name"], r["email"])
        name_key = _people.key_of(r["name"], "")
        hit = k if k in keys else name_key if name_key in keys else None
        if hit and r["note_id"] != leave_out:
            found.setdefault(r["note_id"], set()).add(hit)
            names.setdefault(hit, r["name"] or keys[hit])
    if not found:
        return None
    marks = ",".join("?" * len(found))
    rows = store.db.execute(f"SELECT id, title, created_at, summary FROM notes WHERE id IN ({marks}) "
                            "ORDER BY created_at DESC", list(found)).fetchall()
    if now is not None:
        rows = [r for r in rows if r["created_at"] <= now.astimezone(timezone.utc).isoformat()]
    if not rows:
        return None
    decided, open_steps = [], []
    for r in rows[:MAX_MEETINGS]:
        d, s = _sections(r["summary"])
        decided += [x for x in d if x not in decided]
        open_steps += [x for x in s if x not in open_steps]
    last = rows[0]
    who = [names[k] for k in keys if k in names]
    return {"people": who, "meetings": len(rows),
            "last": {"id": last["id"], "title": last["title"] or "Untitled", "created_at": last["created_at"]},
            "decided": decided[:MAX_DECIDED], "open": open_steps[:MAX_OPEN]}


def _ago(iso: str, now: datetime) -> str:
    try:
        then = datetime.fromisoformat(iso)
    except ValueError:
        return ""
    days = (now.astimezone(timezone.utc).date() - then.astimezone(timezone.utc).date()).days
    if days <= 0:
        return "today"
    if days == 1:
        return "yesterday"
    if days < 14:
        return f"{days} days ago"
    local = then.astimezone()
    return f"on {local.day} {local.strftime('%b')}"      # not %-d: Windows has no such code


def line(b: dict | None, now: datetime | None = None) -> str:
    """The brief in one short line, for the reminder."""
    if not b:
        return ""
    now = now or datetime.now(timezone.utc)
    title = b["last"]["title"]
    title = title if len(title) <= 30 else title[:29].rstrip() + "…"
    out = f"Last met {_ago(b['last']['created_at'], now)} ({title})."
    n = len(b["open"])
    if n:
        out += f" {n} next step{'s' if n != 1 else ''} open."
    return out
