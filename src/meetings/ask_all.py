"""Asking across all meetings.

Three steps, none of which calls a model:

1. Find the meetings the question is about (`find`). A question can name
   dates ("yesterday", "last week", "in the last 3 days", "on Monday", "in
   March"), people who were there (the attendees people.py keeps), and a
   folder by name; each of those narrows the meetings to look at. Its other
   words rank what is left, by how often they come up in each meeting's
   title, notes and transcript. With no words that match, the newest come
   first.
2. Read enough of them (`material`), within what the writer can take: the
   meetings' notes first, as many meetings as fit in half the room, then the
   parts of their transcripts the question's words appear in, with a line
   either side, best meetings first, until the room is used.
3. Ask, and say where each point came from (`ask`): transcript lines carry a
   number and a time, numbered on across meetings, and the answer's "[12]"
   becomes a ref to that meeting and moment, drawn as a time that opens it
   (the page's md.tsx, as for one meeting).

Home's Ask has nowhere to show a ref, so without `cite` no numbers are sent.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from . import ask_note, links, llm

MAX_MEETINGS = 40            # meetings that can be looked at for one question
MAX_CANDIDATES = 2000        # meetings ranked before the best are kept
SUMMARY_CHARS = 2500         # one meeting's notes, at most
SPARE = 2000                 # left for the question, the history and the wrapping

CITE_ALL = ("The material holds several meetings, each under a heading with its title and date. Transcript "
            "lines start with a number and a time in square brackets, like [12 4:05]; the numbers run on "
            "from one meeting to the next. After each point, put the numbers of the lines it comes from in "
            "square brackets, like [12] or [12, 31], and never the times. A point taken from a meeting's "
            "notes rather than its transcript names that meeting instead. Use only numbers that are in "
            "the material.")

_WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
_MONTHS = ["january", "february", "march", "april", "may", "june", "july", "august", "september",
           "october", "november", "december"]
_NUMBERS = {"one": 1, "a": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
            "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "few": 3, "couple": 2}
_STOP = set("""a an the and or but if of in on at to for from by with about as into over under is are was were
be been being do does did done have has had i me my mine we us our you your he she they them their it its this
that these those what which who whom whose when where why how all any some each every no not only own same so
than too very can could will would should shall may might must just also there here out up down off again
further then once more most other such tell show give list say said says please meeting meetings note notes
recording recordings call calls talk talked discuss discussed anything something everything nothing happen
happened today yesterday week weeks month months year years last past this next ago days day recent recently
folder agree agreed get got make made let lets know want need""".split())


def _day(d: datetime) -> datetime:
    return d.replace(hour=0, minute=0, second=0, microsecond=0)


def _end(d: datetime) -> datetime:
    return d.replace(hour=23, minute=59, second=59, microsecond=999000)


def _count(word: str) -> int | None:
    return int(word) if word.isdigit() else _NUMBERS.get(word)


def date_range(question: str, now: datetime) -> tuple[datetime, datetime] | None:
    """(first moment, last moment) of the dates the question names, in local
    time, or None when it names none."""
    q = " ".join(re.sub(r"[^\w\s]", " ", (question or "").lower()).split())
    today = _day(now)
    if re.search(r"\btoday\b", q):
        return today, _end(today)
    if re.search(r"\byesterday\b", q):
        d = today - timedelta(days=1)
        return d, _end(d)
    m = re.search(r"\b(?:last|past)\s+(\d+|\w+)?\s*(day|week|month)s?\b", q)
    if m and m.group(1) and _count(m.group(1)):
        n = _count(m.group(1))
        days = n * {"day": 1, "week": 7, "month": 30}[m.group(2)]
        return today - timedelta(days=days - 1), _end(today)
    monday = today - timedelta(days=today.weekday())
    if re.search(r"\bthis week\b", q):
        return monday, _end(monday + timedelta(days=6))
    if re.search(r"\b(?:last|previous) week\b", q):
        return monday - timedelta(days=7), _end(monday - timedelta(days=1))
    first = today.replace(day=1)
    if re.search(r"\bthis month\b", q):
        nxt = (first + timedelta(days=32)).replace(day=1)
        return first, _end(nxt - timedelta(days=1))
    if re.search(r"\b(?:last|previous) month\b", q):
        end = first - timedelta(days=1)
        return end.replace(day=1), _end(end)
    if re.search(r"\bthis year\b", q):
        return today.replace(month=1, day=1), _end(today)
    if re.search(r"\blast year\b", q):
        y = today.year - 1
        return today.replace(year=y, month=1, day=1), _end(today.replace(year=y, month=12, day=31))
    for i, name in enumerate(_WEEKDAYS):
        if re.search(rf"\b{name}s?\b", q):
            back = (today.weekday() - i) % 7 or (7 if re.search(rf"\blast {name}\b", q) else 0)
            d = today - timedelta(days=back)
            return d, _end(d)
    for i, name in enumerate(_MONTHS):
        if name == "may" and not re.search(r"\bin may\b", q):
            continue                                   # "may" is usually not the month
        if re.search(rf"\b{name}\b", q):
            year = today.year if i + 1 <= today.month else today.year - 1
            start = today.replace(year=year, month=i + 1, day=1)
            nxt = (start + timedelta(days=32)).replace(day=1)
            return start, _end(nxt - timedelta(days=1))
    return None


@dataclass
class Found:
    notes: list = field(default_factory=list)       # full notes, best first
    words: list = field(default_factory=list)       # the question's words that were looked for
    scope: dict = field(default_factory=dict)       # {"from", "to", "people", "folder"} as narrowed


def _people_named(store, q: str) -> list[str]:
    from . import people
    people.ensure(store)
    names = {r[0] for r in store.db.execute(
        "SELECT DISTINCT p.name FROM note_people p JOIN notes n ON n.id=p.note_id AND n.deleted=0 "
        "WHERE p.me=0 AND p.name<>''")}
    out = []
    for name in sorted(names):
        full = name.casefold()
        first = full.split()[0] if full.split() else ""
        if re.search(rf"\b{re.escape(full)}\b", q) or (len(first) >= 3 and re.search(rf"\b{re.escape(first)}\b", q)):
            out.append(name)
    return out


def _words(q: str, skip: set[str]) -> list[str]:
    out = []
    for w in re.findall(r"[\w']+", q):
        w = w.strip("'").removesuffix("'s")
        if len(w) >= 3 and w not in _STOP and w not in skip and not w.isdigit() and w not in out:
            out.append(w)
    return out[:12]


def find(store, question: str, now: datetime | None = None) -> Found:
    now = now or datetime.now().astimezone()
    q = (question or "").casefold()
    found = Found()
    skip: set[str] = set(_WEEKDAYS) | set(_MONTHS)
    where, args = ["n.deleted=0"], []
    span = date_range(q, now)
    if span:
        found.scope["from"], found.scope["to"] = span[0].date().isoformat(), span[1].date().isoformat()
        where.append("n.created_at>=? AND n.created_at<=?")
        args += [x.astimezone(timezone.utc).isoformat(timespec="milliseconds") for x in span]
    who = _people_named(store, q)
    if who:
        found.scope["people"] = who
        marks = ",".join("?" * len(who))
        where.append(f"n.id IN (SELECT note_id FROM note_people WHERE name IN ({marks}))")
        args += who
        for name in who:
            skip |= set(name.casefold().split())
    for f in store.folders():
        name = f["name"].casefold()
        if name and re.search(rf"\b{re.escape(name)}\b", q):
            found.scope["folder"] = f["name"]
            where.append("n.folder_id=?")
            args.append(f["id"])
            skip |= set(name.split())
            break
    rows = store.db.execute(
        f"SELECT n.id, n.created_at FROM notes n WHERE {' AND '.join(where)} "
        "ORDER BY n.created_at DESC LIMIT ?", (*args, MAX_CANDIDATES)).fetchall()
    order = {r["id"]: i for i, r in enumerate(rows)}
    found.words = _words(q, skip)
    score: dict[str, float] = {}
    for w in found.words:
        term = f'"{w}"*'
        try:
            for r in store.db.execute("SELECT note_id FROM notes_fts WHERE notes_fts MATCH ?", (term,)):
                if r[0] in order:
                    score[r[0]] = score.get(r[0], 0) + 3
            for r in store.db.execute("SELECT note_id, count(*) FROM segments_fts WHERE segments_fts MATCH ? "
                                      "GROUP BY note_id", (term,)):
                if r[0] in order:
                    score[r[0]] = score.get(r[0], 0) + min(5, r[1])
        except Exception:  # noqa: BLE001 - a word the index cannot take is simply not looked for
            continue
    narrowed = bool(found.scope)
    if score:
        ids = sorted(score, key=lambda i: (-score[i], order[i]))
        if narrowed:                                   # the rest of the narrowed meetings follow, newest first
            ids += [r["id"] for r in rows if r["id"] not in score]
    else:
        ids = [r["id"] for r in rows]
    found.notes = [n for i in ids[:MAX_MEETINGS] if (n := store.get_note(i))]
    return found


def _when(iso: str) -> str:
    try:
        return datetime.fromisoformat(iso).astimezone().strftime("%A %d %B %Y, %H:%M")
    except ValueError:
        return ""


def _scope_line(found: Found) -> str:
    bits = []
    if found.scope.get("from"):
        a, b = found.scope["from"], found.scope["to"]
        bits.append(f"meetings on {a}" if a == b else f"meetings from {a} to {b}")
    if found.scope.get("people"):
        bits.append("with " + ", ".join(found.scope["people"]))
    if found.scope.get("folder"):
        bits.append(f"in the folder {found.scope['folder']}")
    if not bits:
        return ""
    line = "Looked for: " + "; ".join(bits) + "."
    return line + ("" if found.notes else " No meetings match that.")


def material(store, found: Found, room: int, cite: bool = True) -> tuple[str, list[dict], list[dict]]:
    """(text for the writer, turns, the meetings used). Each turn is
    {n, note_id, title, start_s, source, segments, texts}; `n` runs on
    across meetings. Never longer than `room`."""
    from . import people
    head = _scope_line(found)
    total = len(head) + 2
    blocks: list[dict] = []
    for note in found.notes:                           # 1: the notes, in half the room
        who = [p["name"] for p in people.people(store, note["id"]) if p["name"] and not p["me"]]
        top = f"## Meeting: {note['title'] or 'Untitled'} ({_when(note['created_at'])})"
        if who:
            top += "\nWith: " + ", ".join(who[:12])
        summary = note["summary"].strip()
        if len(summary) > SUMMARY_CHARS:
            summary = summary[:SUMMARY_CHARS] + " [...]"
        if summary:
            top += "\nNotes:\n" + summary
        if note["my_notes"].strip():
            top += "\nTyped by me:\n" + note["my_notes"].strip()[:1000]
        if blocks and total + len(top) + 2 > room // 2:
            break
        blocks.append({"note": note, "text": top[:room // 2], "lines": []})
        total += len(blocks[-1]["text"]) + 2

    turns: list[dict] = []
    words = [w.lower() for w in found.words]
    for b in blocks:                                   # 2: the transcript parts that matter
        note = b["note"]
        segs = store.segments(note["id"])
        if not segs:
            continue
        texts = {s["id"]: s["text"] for s in segs}
        names = {s["id"]: s.get("who") or "" for s in segs}      # a speaker's name, when it has one
        _, mine = links.numbered_transcript(segs)
        hits = [i for i, t in enumerate(mine)
                if words and any(re.search(rf"\b{re.escape(w)}", texts[x].lower()) for x in t["segments"] for w in words)]
        if hits:
            keep = sorted({j for i in hits for j in (i - 1, i, i + 1) if 0 <= j < len(mine)})
        elif not note["summary"].strip():
            keep = list(range(len(mine)))              # nothing else says what it was about
        else:
            continue
        lines, last = [], None
        for j in keep:
            t = mine[j]
            who = names.get(t["segments"][0]) or {"mic": "Me", "system": "Them"}.get(t["source"], t["source"])
            said = " ".join(texts[x] for x in t["segments"])
            n = len(turns) + 1
            line = f"[{n} {links.clock(t['start_s'])}] {who}: {said}" if cite else \
                f"{who} ({links.clock(t['start_s'])}): {said}"
            extra = len(line) + 1 + (4 if last is not None and j != last + 1 else 0) + (40 if not lines else 0)
            if total + extra > room:
                break
            if last is not None and j != last + 1:
                lines.append("...")
            lines.append(line)
            total += extra
            last = j
            turns.append({"n": n, "note_id": note["id"], "title": note["title"], "start_s": t["start_s"],
                          "source": t["source"], "segments": t["segments"],
                          "texts": [texts[x] for x in t["segments"]]})
        if lines:
            label = "Transcript:" if len(keep) == len(mine) and len(lines) == len(mine) else \
                "Transcript, the parts that matter:"
            b["lines"] = [label] + lines
        if total >= room - 40:
            break
    parts = ([head] if head else []) + [b["text"] + ("\n" + "\n".join(b["lines"]) if b["lines"] else "")
                                        for b in blocks]
    text = "\n\n".join(parts)
    return text[:room], turns, [b["note"] for b in blocks]


def room_for(svc, extra: str = "") -> int:
    settings = svc.store.settings()
    provider = "custom" if svc.llm_backend else llm.resolve_provider(settings)
    size = llm._PART_CHARS.get(provider, 60000)
    return max(4000, size - len((extra or "")[:size // 2]) - SPARE)


def ask(svc, question: str, history: list | None = None, extra: str = "", on_text=None,
        cite: bool = False, now: datetime | None = None) -> dict:
    """{"answer", "sources", "refs", "scope"}."""
    store = svc.store
    settings = store.settings()
    if svc.llm_backend is None and not llm.can_write(settings):
        raise llm.LLMError(llm.ASK_NEEDS_KEY, "no_key")
    found = find(store, question, now)
    text, turns, used = material(store, found, room_for(svc, extra), cite=cite)
    system = llm.ASK_SYSTEM + ("\n\n" + CITE_ALL if cite and turns else "")
    answer = llm.ask(question, text or "No meetings yet.", history or [], settings,
                     backend=svc.llm_backend, extra=extra, on_text=on_text, system=system)
    refs = {}
    if cite:
        by = {t["n"]: t for t in turns}
        for k, r in ask_note.refs_in(answer, turns).items():
            t = by[int(k)]
            refs[k] = {**r, "note_id": t["note_id"], "title": t["title"] or "Untitled"}
    return {"answer": answer, "sources": [{"id": n["id"], "title": n["title"]} for n in used],
            "refs": refs, "scope": found.scope}
