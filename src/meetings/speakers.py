"""Who said each line: "Speaker 1", "Speaker 2" instead of one "Them", and
the names the person gives them.

How a line gets its speaker
---------------------------
Waffler's speech providers (Groq and OpenAI Whisper, Waffler Plus, the model
on this computer) return words and times, never who spoke, so voices are
told apart here, on this computer, from the audio of each line
(voices.py makes a voiceprint of it). Each meeting keeps one voiceprint per
speaker heard so far (`speaker_voices`), so a voice keeps its number from
one 15-28 second chunk to the next, across a resume and after Waffler
restarts. A line close to a known voice is that speaker; one clearly unlike
every voice so far, and long enough to judge, is a new speaker; anything in
between, or too short to judge, goes with the nearest. When the recording
ends (`settle`) speakers that turn out to be one voice are joined and the
numbers made 1, 2, 3 again.

Computer sound ("system": the other side of a call) is split by default.
The microphone ("Me") is split only with the setting `split_room_voices`
(several people in the room): off by default, because a voice wrongly taken
for someone else would put the person's own words under another name. When
it is on, the microphone voice heard most is "Me".

Names
-----
The person renames "Speaker 2" once and it applies to the whole meeting,
the notes included (the words "Speaker 2" in the notes become the name).
Giving a speaker the name another speaker already has joins the two. A
name given to a voice is kept with its voiceprint (`known_voices`, on this
computer only) and offered for a similar voice in a later meeting.

Suggestions (`speaker_hints`, on this computer only) are only ever offered,
never applied by themselves: from the calendar (one other person invited
and one voice heard), from a voice named in an earlier meeting, and from
the meeting itself (`suggest_from_transcript`: the notes' writer reads the
transcript for people who introduce themselves or are answered by name,
and must quote the line that shows it; a quote not in the transcript is
dropped).

Stored and synced
-----------------
`segments.speaker` holds a line's speaker id ("s3"), "" for a line with
none (every meeting from before, the iPhone's, a mic line when the room is
not split): those still read "Me" and "Them". `note_speakers` holds each
speaker's number, name, "Me" mark and what it was joined to; it travels
with the note in sync (`speakers` in the note, merged row by row, newest
edit wins), and a device that does not know these fields ignores them.
Voiceprints and suggestions never leave this computer. Deleting a meeting
deletes all of it (triggers, as people.py does).
"""
from __future__ import annotations

import json
import re

import numpy as np

from . import voices

SPLIT_CALL = "split_call_voices"     # settings: split the computer's sound into voices (on)
SPLIT_ROOM = "split_room_voices"     # ... and the microphone (off)

JOIN = 0.55          # a line this close to a speaker's voice is them, and teaches the voiceprint
NEW_BELOW = 0.30     # a line further than this from every voice, long enough, is someone new
NEW_MIN_S = 2.0      # seconds a line needs before it can start a new speaker
MERGE = 0.65         # two speakers this alike when the recording ends are one
SMALL_S = 4.0        # a speaker heard for less than this ...
SMALL_MERGE = 0.40   # ... is joined to a voice at least this alike
KNOWN = 0.80         # a voice this close to one named before is offered that name
MAX_SPEAKERS = 8     # per side of a meeting
WEIGHT_CAP_S = 90.0  # a voiceprint follows the voice, slowly, after this much speech
MAX_NAME = 60
ID = re.compile(r"s\d{1,4}")

SCHEMA = """
CREATE TABLE IF NOT EXISTS note_speakers (
  note_id TEXT NOT NULL,
  id TEXT NOT NULL,
  side TEXT NOT NULL DEFAULT 'system',
  n INTEGER NOT NULL DEFAULT 0,
  name TEXT NOT NULL DEFAULT '',
  me INTEGER NOT NULL DEFAULT 0,
  merged_into TEXT NOT NULL DEFAULT '',
  updated_at TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (note_id, id)
);
CREATE TABLE IF NOT EXISTS speaker_voices (
  note_id TEXT NOT NULL,
  id TEXT NOT NULL,
  side TEXT NOT NULL,
  voice TEXT NOT NULL,
  seconds REAL NOT NULL DEFAULT 0,
  PRIMARY KEY (note_id, id)
);
CREATE TABLE IF NOT EXISTS speaker_hints (
  note_id TEXT NOT NULL,
  id TEXT NOT NULL,
  name TEXT NOT NULL,
  why TEXT NOT NULL DEFAULT '',
  evidence TEXT NOT NULL DEFAULT '',
  segment_id TEXT NOT NULL DEFAULT '',
  dismissed INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (note_id, id, name)
);
CREATE TABLE IF NOT EXISTS known_voices (
  note_id TEXT NOT NULL,
  id TEXT NOT NULL,
  name TEXT NOT NULL,
  voice TEXT NOT NULL,
  PRIMARY KEY (note_id, id)
);
CREATE TRIGGER IF NOT EXISTS note_speakers_on_delete AFTER UPDATE OF deleted ON notes
WHEN NEW.deleted = 1 BEGIN
  DELETE FROM note_speakers WHERE note_id = NEW.id;
  DELETE FROM speaker_voices WHERE note_id = NEW.id;
  DELETE FROM speaker_hints WHERE note_id = NEW.id;
  DELETE FROM known_voices WHERE note_id = NEW.id;
END;
CREATE TRIGGER IF NOT EXISTS note_speakers_on_remove AFTER DELETE ON notes BEGIN
  DELETE FROM note_speakers WHERE note_id = OLD.id;
  DELETE FROM speaker_voices WHERE note_id = OLD.id;
  DELETE FROM speaker_hints WHERE note_id = OLD.id;
  DELETE FROM known_voices WHERE note_id = OLD.id;
END;
"""


def ensure(store) -> None:
    if getattr(store, "_speakers_ready", False):
        return
    with store._write:
        store.db.executescript(SCHEMA)
    store._speakers_ready = True


def _now() -> str:
    from .store import now_iso
    return now_iso()


def _touch(store, note_id: str) -> None:
    """The note changed (sync sends it again). Call with _write held."""
    store.db.execute("UPDATE notes SET updated_at=? WHERE id=?", (_now(), note_id))


def _clean_name(name) -> str:
    if not isinstance(name, str):
        return ""
    name = "".join(c for c in name if c.isprintable())
    return " ".join(name.split())[:MAX_NAME]


def _vec(text: str):
    try:
        v = np.asarray(json.loads(text), dtype=np.float32)
        return v if v.ndim == 1 and len(v) else None
    except (ValueError, TypeError):
        return None


def _unit(v):
    norm = float(np.linalg.norm(v))
    return v / norm if norm > 0 else v


# ── reading ─────────────────────────────────────────────────────────────────

def rows(store, note_id: str) -> dict:
    """{speaker id: its row} for a note."""
    ensure(store)
    return {r["id"]: dict(r) for r in store.db.execute(
        "SELECT id, side, n, name, me, merged_into, updated_at FROM note_speakers WHERE note_id=?",
        (note_id,))}


def _root(table: dict, sid: str) -> str:
    seen = set()
    while sid in table and table[sid]["merged_into"] and sid not in seen:
        seen.add(sid)
        sid = table[sid]["merged_into"]
    return sid


def label_of(table: dict, sid: str, source: str) -> str:
    """What a line says before its words."""
    root = _root(table, sid) if sid else ""
    row = table.get(root)
    if row:
        if row["name"]:
            return row["name"]
        if row["me"]:
            return "Me"
        return f"Speaker {row['n'] or root[1:]}"
    return {"mic": "Me", "system": "Them"}.get(source, source)


def with_labels(store, note_id: str, segments: list[dict]) -> list[dict]:
    """Each line given `who`: its speaker's name, "Speaker 2", or Me/Them.
    Never raises."""
    try:
        table = rows(store, note_id) if any(s.get("speaker") for s in segments) else {}
    except Exception:  # noqa: BLE001
        table = {}
    for s in segments:
        s["who"] = label_of(table, s.get("speaker") or "", s.get("source", ""))
    return segments


def for_page(store, note_id: str) -> dict:
    """What the meetings page needs: {"speakers": [{id, label, name, me,
    side, hints}], "speaker_picks": names of the people invited}. Only
    speakers with lines now (a transcript made again leaves old ones
    behind). Never raises."""
    try:
        table = rows(store, note_id)
        used = {_root(table, r["speaker"]) for r in store.db.execute(
            "SELECT DISTINCT speaker FROM segments WHERE note_id=? AND speaker<>''", (note_id,))}
        hints: dict[str, list] = {}
        for h in store.db.execute(
                "SELECT id, name, why, evidence, segment_id FROM speaker_hints "
                "WHERE note_id=? AND dismissed=0 ORDER BY rowid", (note_id,)):
            hints.setdefault(h["id"], []).append({"name": h["name"], "why": h["why"],
                                                  "evidence": h["evidence"], "segment_id": h["segment_id"]})
        out = []
        for sid in sorted(used, key=lambda i: (table.get(i, {}).get("n") or 0, i)):
            row = table.get(sid)
            if not row:
                continue
            out.append({"id": sid, "label": label_of(table, sid, row["side"]), "name": row["name"],
                        "me": bool(row["me"]), "side": row["side"],
                        "hints": [] if row["name"] else hints.get(sid, [])})
        return {"speakers": out, "speaker_picks": _invited(store, note_id)}
    except Exception:  # noqa: BLE001
        return {"speakers": [], "speaker_picks": []}


def _invited(store, note_id: str) -> list[str]:
    try:
        from . import people
        return [p["name"] for p in people.people(store, note_id) if p["name"] and not p["me"]]
    except Exception:  # noqa: BLE001
        return []


# ── telling voices apart, chunk by chunk ────────────────────────────────────

_EMBEDDER = None


def embedder():
    global _EMBEDDER
    if _EMBEDDER is None:
        _EMBEDDER = voices.default_embedder()
    return _EMBEDDER


def _clip(pieces, a: float, b: float):
    for start, audio in pieces or ():
        end = start + len(audio) / voices.RATE
        if start - 0.05 <= a < end:
            i0 = max(0, int((a - start) * voices.RATE))
            i1 = min(len(audio), int((b - start) * voices.RATE))
            return audio[i0:i1] if i1 > i0 else None
    return None


def _next_id(store, note_id: str) -> tuple[str, int]:
    r = store.db.execute("SELECT id, n FROM note_speakers WHERE note_id=?", (note_id,)).fetchall()
    top = max([int(x["id"][1:]) for x in r if ID.fullmatch(x["id"])] or [0])
    n = max([x["n"] for x in r] or [0])
    return f"s{top + 1}", n + 1


def label_chunk(store, note_id: str, per_source: dict, pieces: dict, settings: dict | None = None,
                embedder_=None) -> None:
    """Give each line of a chunk its speaker (`speaker` in the line's dict),
    before the lines are stored. `per_source`: {"mic"/"system": [lines with
    start_s, end_s on the note's clock]}; `pieces`: {source: [(where the
    audio starts on the note's clock, samples)]}. Never raises: a line it
    cannot place simply has no speaker."""
    try:
        settings = settings if settings is not None else store.settings()
        for source, segs in per_source.items():
            if source == "system" and not settings.get(SPLIT_CALL, True):
                continue
            if source == "mic" and not settings.get(SPLIT_ROOM, False):
                continue
            if source not in ("mic", "system") or not segs:
                continue
            _label_side(store, note_id, source, segs, pieces.get(source) or [], embedder_ or embedder())
    except Exception:  # noqa: BLE001
        pass


def _label_side(store, note_id: str, side: str, segs: list, pieces: list, emb) -> None:
    ensure(store)
    prints = []
    for s in segs:
        clip = _clip(pieces, float(s["start_s"]), float(s["end_s"]))
        prints.append(emb.embed(clip) if clip is not None and len(clip) else None)
    with store._write:
        if not store.db.execute("SELECT 1 FROM notes WHERE id=? AND deleted=0", (note_id,)).fetchone():
            return
        voices_ = [{"id": r["id"], "vec": _vec(r["voice"]), "seconds": r["seconds"]}
                   for r in store.db.execute("SELECT id, voice, seconds FROM speaker_voices "
                                             "WHERE note_id=? AND side=?", (note_id, side))]
        voices_ = [v for v in voices_ if v["vec"] is not None]
        changed = set()
        for s, p in zip(segs, prints):
            if p is None:
                continue
            dur = max(0.0, float(s["end_s"]) - float(s["start_s"]))
            sims = [voices.similarity(p, v["vec"]) if len(v["vec"]) == len(p) else -1.0 for v in voices_]
            best = int(np.argmax(sims)) if sims else -1
            sim = sims[best] if sims else -1.0
            if not voices_ or (sim < NEW_BELOW and dur >= NEW_MIN_S and len(voices_) < MAX_SPEAKERS):
                sid, n = _next_id(store, note_id)
                first_mic = side == "mic" and not store.db.execute(
                    "SELECT 1 FROM note_speakers WHERE note_id=? AND side='mic'", (note_id,)).fetchone()
                store.db.execute(
                    "INSERT INTO note_speakers(note_id, id, side, n, me, updated_at) VALUES(?,?,?,?,?,?)",
                    (note_id, sid, side, 0 if first_mic else n, 1 if first_mic else 0, _now()))
                voices_.append({"id": sid, "vec": np.asarray(p, dtype=np.float32), "seconds": dur})
                changed.add(sid)
                s["speaker"] = sid
                continue
            v = voices_[best]
            if sim >= JOIN:
                w = min(v["seconds"], WEIGHT_CAP_S)
                v["vec"] = _unit(v["vec"] * w + np.asarray(p, dtype=np.float32) * max(dur, 0.5))
                v["seconds"] += dur
                changed.add(v["id"])
            s["speaker"] = v["id"]
        # Lines too short to judge go with the nearest line that was judged.
        judged = [s for s in segs if s.get("speaker")]
        if judged:
            for s in segs:
                if not s.get("speaker"):
                    near = min(judged, key=lambda j: abs(float(j["start_s"]) - float(s["start_s"])))
                    s["speaker"] = near["speaker"]
        else:
            last = store.db.execute(
                "SELECT speaker FROM segments WHERE note_id=? AND source=? AND speaker<>'' "
                "ORDER BY start_s DESC LIMIT 1", (note_id, side)).fetchone()
            if last:
                for s in segs:
                    s["speaker"] = last["speaker"]
        for v in voices_:
            if v["id"] in changed:
                store.db.execute(
                    "INSERT INTO speaker_voices(note_id, id, side, voice, seconds) VALUES(?,?,?,?,?) "
                    "ON CONFLICT(note_id, id) DO UPDATE SET voice=excluded.voice, seconds=excluded.seconds",
                    (note_id, v["id"], side, json.dumps([round(float(x), 5) for x in v["vec"]]), v["seconds"]))


def reset(store, note_id: str) -> None:
    """Before a transcript is made again: the voices start over (new
    speaker ids, so names given to the old ones never land on a different
    voice); names stay on the old ids, which no line uses any more."""
    ensure(store)
    with store._write:
        store.db.execute("DELETE FROM speaker_voices WHERE note_id=?", (note_id,))
        store.db.execute("DELETE FROM speaker_hints WHERE note_id=?", (note_id,))


# ── when the recording ends ─────────────────────────────────────────────────

def settle(store, note_id: str) -> None:
    """Join speakers that are one voice, number them 1, 2, 3 again, mark
    the microphone voice heard most as "Me", and offer names from the
    calendar and from voices named before. Never raises."""
    try:
        _settle(store, note_id)
    except Exception:  # noqa: BLE001
        pass


def _merge_into(store, note_id: str, a: str, b: str, vs: dict) -> None:
    """Speaker `a` is speaker `b`. Call with _write held."""
    store.db.execute("UPDATE note_speakers SET merged_into=?, updated_at=? WHERE note_id=? AND id=?",
                     (b, _now(), note_id, a))
    if a in vs and b in vs:
        va, vb = vs[a], vs[b]
        if len(va["vec"]) == len(vb["vec"]):
            vb["vec"] = _unit(va["vec"] * min(va["seconds"], WEIGHT_CAP_S)
                              + vb["vec"] * min(vb["seconds"], WEIGHT_CAP_S))
        vb["seconds"] += va["seconds"]
        store.db.execute("UPDATE speaker_voices SET voice=?, seconds=? WHERE note_id=? AND id=?",
                         (json.dumps([round(float(x), 5) for x in vb["vec"]]), vb["seconds"], note_id, b))
        store.db.execute("DELETE FROM speaker_voices WHERE note_id=? AND id=?", (note_id, a))
        del vs[a]


def _settle(store, note_id: str) -> None:
    ensure(store)
    with store._write:
        table = rows(store, note_id)
        if not table:
            return
        vs = {r["id"]: {"vec": _vec(r["voice"]), "seconds": r["seconds"], "side": r["side"]}
              for r in store.db.execute("SELECT id, side, voice, seconds FROM speaker_voices WHERE note_id=?",
                                        (note_id,))}
        vs = {k: v for k, v in vs.items() if v["vec"] is not None}
        for side in ("system", "mic"):
            while True:                                    # the two most alike, until none are
                live = [k for k in vs if vs[k]["side"] == side and not table.get(k, {}).get("merged_into")
                        and not table.get(k, {}).get("name")]
                pair, top = None, -2.0
                for i, a in enumerate(live):
                    for b in live[i + 1:]:
                        if len(vs[a]["vec"]) != len(vs[b]["vec"]):
                            continue
                        sim = voices.similarity(vs[a]["vec"], vs[b]["vec"])
                        small = min(vs[a]["seconds"], vs[b]["seconds"]) < SMALL_S
                        if (sim >= MERGE or (small and sim >= SMALL_MERGE)) and sim > top:
                            pair, top = (a, b), sim
                if not pair:
                    break
                a, b = sorted(pair, key=lambda k: vs[k]["seconds"])     # the smaller joins the larger
                _merge_into(store, note_id, a, b, vs)
                table = rows(store, note_id)
        # "Me": the microphone voice heard most.
        mics = [k for k, r in table.items() if r["side"] == "mic" and not r["merged_into"]]
        if mics:
            me = max(mics, key=lambda k: (vs.get(k, {}).get("seconds", 0), -int(k[1:])))
            for k in mics:
                if bool(table[k]["me"]) != (k == me):
                    store.db.execute("UPDATE note_speakers SET me=?, updated_at=? WHERE note_id=? AND id=?",
                                     (1 if k == me else 0, _now(), note_id, k))
        # Numbers 1, 2, 3 in the order they were first heard, for those with lines.
        first = {r["speaker"]: r["t"] for r in store.db.execute(
            "SELECT speaker, min(start_s) AS t FROM segments WHERE note_id=? AND speaker<>'' GROUP BY speaker",
            (note_id,))}
        table = rows(store, note_id)
        heard: dict[str, float] = {}
        for sid, t in first.items():
            root = _root(table, sid)
            heard[root] = min(heard.get(root, t), t)
        order = sorted((k for k in heard if k in table and not table[k]["me"]), key=lambda k: heard[k])
        for i, k in enumerate(order, 1):
            if table[k]["n"] != i:
                store.db.execute("UPDATE note_speakers SET n=?, updated_at=? WHERE note_id=? AND id=?",
                                 (i, _now(), note_id, k))
        _touch(store, note_id)
    _offer_known_voices(store, note_id)
    _offer_from_calendar(store, note_id)


def _hint(store, note_id: str, sid: str, name: str, why: str, evidence: str = "", segment_id: str = "") -> None:
    name = _clean_name(name)
    if not name:
        return
    with store._write:
        store.db.execute(
            "INSERT INTO speaker_hints(note_id, id, name, why, evidence, segment_id) VALUES(?,?,?,?,?,?) "
            "ON CONFLICT(note_id, id, name) DO UPDATE SET why=excluded.why, evidence=excluded.evidence, "
            "segment_id=excluded.segment_id WHERE speaker_hints.dismissed=0",
            (note_id, sid, name, why, evidence[:300], segment_id))


def _unnamed(store, note_id: str, side: str | None = None) -> list[str]:
    page = for_page(store, note_id)["speakers"]
    return [s["id"] for s in page if not s["name"] and not s["me"] and (side is None or s["side"] == side)]


def _offer_known_voices(store, note_id: str) -> None:
    known = [(r["name"], _vec(r["voice"])) for r in store.db.execute(
        "SELECT name, voice FROM known_voices WHERE note_id<>?", (note_id,))]
    known = [(n, v) for n, v in known if v is not None]
    if not known:
        return
    for sid in _unnamed(store, note_id):
        r = store.db.execute("SELECT voice FROM speaker_voices WHERE note_id=? AND id=?", (note_id, sid)).fetchone()
        v = _vec(r["voice"]) if r else None
        if v is None:
            continue
        sims = [(voices.similarity(v, kv), n) for n, kv in known if len(kv) == len(v)]
        if sims:
            sim, name = max(sims)
            if sim >= KNOWN:
                _hint(store, note_id, sid, name, "voice", "Sounds like the voice you named in an earlier meeting.")


def _offer_from_calendar(store, note_id: str) -> None:
    invited = _invited(store, note_id)
    callers = _unnamed(store, note_id, "system")
    named = [s for s in for_page(store, note_id)["speakers"] if s["side"] == "system" and s["name"]]
    if len(invited) == 1 and len(callers) == 1 and not named:
        _hint(store, note_id, callers[0], invited[0], "calendar", "The only other person invited.")


# ── names ───────────────────────────────────────────────────────────────────

def _word(text: str) -> re.Pattern:
    return re.compile(r"(?<!\w)" + re.escape(text) + r"(?!\w)")


def rename(store, note_id: str, speaker_id: str, name: str) -> dict:
    """Name a speaker for the whole meeting ("" takes the name off). A name
    another speaker already has joins the two. The notes' words for the
    speaker ("Speaker 2", or the old name) become the new name. Returns
    for_page. Raises KeyError for a speaker the meeting does not have."""
    ensure(store)
    name = _clean_name(name)
    with store._write:
        table = rows(store, note_id)
        sid = _root(table, speaker_id)
        if sid not in table:
            raise KeyError(speaker_id)
        before = label_of(table, sid, table[sid]["side"])
        other = next((k for k, r in table.items() if k != sid and not r["merged_into"] and name
                      and r["name"].casefold() == name.casefold()), None)
        vs = {r["id"]: {"vec": _vec(r["voice"]), "seconds": r["seconds"]}
              for r in store.db.execute("SELECT id, voice, seconds FROM speaker_voices WHERE note_id=?",
                                        (note_id,))}
        vs = {k: v for k, v in vs.items() if v["vec"] is not None}
        if other:
            _merge_into(store, note_id, sid, other, vs)
            target = other
            name = table[other]["name"]
        else:
            store.db.execute("UPDATE note_speakers SET name=?, updated_at=? WHERE note_id=? AND id=?",
                             (name, _now(), note_id, sid))
            target = sid
        if name and before != name and before not in ("Me", "Them"):
            note = store.db.execute("SELECT summary FROM notes WHERE id=?", (note_id,)).fetchone()
            if note and note["summary"]:
                summary = _word(before).sub(name, note["summary"])
                if summary != note["summary"]:
                    store.db.execute("UPDATE notes SET summary=? WHERE id=?", (summary, note_id))
                    store._reindex(note_id)
                    _rekey_links(store, note_id, note["summary"].split("\n"), summary.split("\n"))
        store.db.execute("DELETE FROM known_voices WHERE note_id=? AND id IN (?, ?)", (note_id, sid, target))
        if name and target in vs:
            store.db.execute("INSERT INTO known_voices(note_id, id, name, voice) VALUES(?,?,?,?)",
                             (note_id, target, name, json.dumps([round(float(x), 5) for x in vs[target]["vec"]])))
        _touch(store, note_id)
    return for_page(store, note_id)


def _rekey_links(store, note_id: str, old: list[str], new: list[str]) -> None:
    """A line of the notes that changed with a rename keeps its link to the
    transcript (links.py keys each link by the line's words). Call with
    _write held. Never raises."""
    try:
        from . import links
        links._table(store)
        for a, b in zip(old, new):
            if a == b:
                continue
            ka, kb = links.line_key(a), links.line_key(b)
            if ka and kb:
                store.db.execute("UPDATE OR REPLACE note_links SET line=? WHERE note_id=? AND line=?",
                                 (links._hash(kb), note_id, links._hash(ka)))
    except Exception:  # noqa: BLE001
        pass


def dismiss(store, note_id: str, speaker_id: str, name: str) -> dict:
    """A suggestion the person said no to: not offered again for this speaker."""
    ensure(store)
    with store._write:
        store.db.execute("UPDATE speaker_hints SET dismissed=1 WHERE note_id=? AND id=? AND name=?",
                         (note_id, speaker_id, _clean_name(name)))
    return for_page(store, note_id)


# ── sync ────────────────────────────────────────────────────────────────────

def export_rows(store, note_id: str) -> list[dict]:
    return [{"id": k, **{f: r[f] for f in ("side", "n", "name", "me", "merged_into", "updated_at")}}
            for k, r in rows(store, note_id).items()]


def take_rows(store, note_id: str, incoming) -> int:
    """Another device's speakers for a note: each row taken when it is newer
    than this one's. Rows that are not well formed are skipped. Call with
    the store's _write held or not."""
    if not isinstance(incoming, list):
        return 0
    ensure(store)
    taken = 0
    with store._write:
        mine = rows(store, note_id)
        for r in incoming[:200]:
            if not isinstance(r, dict) or not isinstance(r.get("id"), str) or not ID.fullmatch(r["id"]):
                continue
            when = r.get("updated_at")
            if not isinstance(when, str) or len(when) > 40:
                continue
            into = r.get("merged_into") or ""
            if not isinstance(into, str) or (into and not ID.fullmatch(into)) or into == r["id"]:
                continue
            side = r.get("side") if r.get("side") in ("mic", "system") else "system"
            n = r.get("n") if isinstance(r.get("n"), int) and 0 <= r["n"] < 10_000 else 0
            if r["id"] in mine and mine[r["id"]]["updated_at"] >= when:
                continue
            store.db.execute(
                "INSERT INTO note_speakers(note_id, id, side, n, name, me, merged_into, updated_at) "
                "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(note_id, id) DO UPDATE SET side=excluded.side, "
                "n=excluded.n, name=excluded.name, me=excluded.me, merged_into=excluded.merged_into, "
                "updated_at=excluded.updated_at",
                (note_id, r["id"], side, n, _clean_name(r.get("name")), 1 if r.get("me") in (1, True) else 0,
                 into, when))
            taken += 1
    return taken


def clean_id(value) -> str:
    """A line's speaker as it may be stored: an id, or ""."""
    return value if isinstance(value, str) and ID.fullmatch(value) else ""


# ── names from what was said ────────────────────────────────────────────────

SUGGEST_SYSTEM = """You help label a meeting transcript. Some voices are labelled only with a \
number ("Speaker 1", "Speaker 2"). Work out the real name of a numbered voice only when the \
transcript shows it plainly:
- the speaker says their own name ("I'm Priya", "Priya here", "this is Priya from finance"), or
- someone addresses a person by name and that numbered voice answers straight after.

The people invited, if any, are listed; prefer their spelling of a name. Never guess from the \
topic, a job title or what someone sounds like. Leave out any voice you are not sure about. "Me" \
is the recording's owner and is never relabelled.

Answer with JSON only, a list (empty if nothing is certain):
[{"speaker": "Speaker 2", "name": "Priya", "line": "<the words from the transcript that show it, copied exactly, at most 20 words>"}]"""

_MAX_TRANSCRIPT = 24_000


def _words(text: str) -> str:
    return " ".join(re.findall(r"[^\W_]+", text.lower()))


def suggest_from_transcript(store, note_id: str, ask) -> int:
    """Ask the notes' writer (`ask(system, user) -> text`) which numbered
    voices introduce themselves or are answered by name. Each answer must
    quote the transcript; one whose quote is not there, or names a voice
    that is not unnamed, is dropped. Suggestions only. Returns how many were
    offered. Raises what `ask` raises."""
    page = for_page(store, note_id)
    unnamed = {s["label"]: s["id"] for s in page["speakers"] if not s["name"] and not s["me"]}
    if not unnamed:
        return 0
    segs = store.segments(note_id)
    text = store.transcript_text(note_id)[:_MAX_TRANSCRIPT]
    invited = page["speaker_picks"]
    user = (("People invited: " + ", ".join(invited) + "\n\n") if invited else "") + "Transcript:\n" + text
    reply = ask(SUGGEST_SYSTEM, user) or ""
    m = re.search(r"\[.*\]", reply, re.S)
    try:
        items = json.loads(m.group(0)) if m else []
    except ValueError:
        items = []
    plain = " ".join(_words(s["text"]) for s in segs)        # the words said, without the labels
    offered = 0
    for it in items if isinstance(items, list) else []:
        if not isinstance(it, dict):
            continue
        sid = unnamed.get(str(it.get("speaker", "")).strip())
        name = _clean_name(it.get("name"))
        quote = str(it.get("line", ""))[:400]
        q = _words(quote)
        if not sid or not name or len(q) < 3 or q not in plain or name.lower() in ("me", "them") \
                or name.lower().startswith("speaker"):
            continue
        if _words(name).split()[0] not in q:
            continue                                   # the quote must show the name
        for full in invited:                           # the calendar's spelling of the same person
            if _words(full).split()[:1] == _words(name).split()[:1]:
                name = full
                break
        seg_id = next((s["id"] for s in segs if (w := _words(s["text"])) and (w in q or q[:40] in w)), "")
        _hint(store, note_id, sid, name, "said", quote.strip(), seg_id)
        offered += 1
    return offered
