"""Who said each line: "Speaker 1", "Speaker 2" instead of one "Them", and
the names the person gives them.

How a line gets its speaker
---------------------------
Waffler's speech providers (Groq and OpenAI Whisper, Waffler Plus, the model
on this computer) return words and times, never who spoke, so voices are
told apart here, on this computer, from the audio of each line. Each line
long enough to judge (JUDGE_MIN_S) keeps its measurement (`speaker_lines`,
voices.py `features`). With every chunk (15-28 seconds) all the meeting's
lines so far are grouped by voice again (diarize.py: on the meeting's own
scale, so two voices alike in general but unlike each other are still two,
and one voice is never split for small differences), and each group keeps
the speaker most of its earlier lines had, so a voice keeps its number from
chunk to chunk, across a resume and after Waffler restarts. Only the new
lines are given a speaker then. When the recording ends (`settle`) every
line is grouped once more with the whole meeting heard and the lines that
were given the wrong voice early on are put right; speakers keep their
numbers, and names the person gave stay with their lines. The corrected
lines reach other devices that know speakers with the note.

A line too short to judge goes with the person on both sides of it when
they are one person close by, or with the only voice heard so far;
otherwise it gets no speaker and reads "Them" ("Me"): a short "Yes."
between two people could be either, and no name beats a wrong one.

Measured with scripts/eval_speakers.py on a hard synthetic set (macOS
voices, 1 to 6 speakers, look-alike voices, short turns, overlaps, phone
audio, noise, loudness differences), voices never used for tuning: the
error rate (DER) went from 27.5% to 14.6%, two people merged into one from
66% to 52%, one person split in two stayed rare (0 to 1.5%), a one-voice call
stayed one voice every time. Synthetic voices are steadier than people:
these figures say which way is better, not how good it is on real calls.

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
computer only) and offered for a similar voice in a later meeting, only
when a trained speaker model measured it (MEMORY_KINDS): with the built-in
measurement about half such offers were wrong, whatever the bar.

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
Voiceprints, line measurements and suggestions never leave this computer. Deleting a meeting
deletes all of it (triggers, as people.py does).
"""
from __future__ import annotations

import json
import re

import numpy as np

from . import diarize, voices

SPLIT_CALL = "split_call_voices"     # settings: split the computer's sound into voices (on)
SPLIT_ROOM = "split_room_voices"     # ... and the microphone (off)

JUDGE_MIN_S = 1.0    # a line shorter than this is not judged by its voice (_fill_unsure)
UNSURE_GAP_S = 2.0   # ... it goes with the person on both sides of it only when they are this close
JOIN = 0.55          # voiceprints this alike are one voice (meetings labelled before speaker_lines)
MERGE = 0.65         # ... settle joins two such speakers (the older way, no speaker_lines)
SMALL_S = 4.0        # a speaker heard for less than this ...
SMALL_MERGE = 0.40   # ... is joined to a voice at least this alike (the older way)
KNOWN = 0.80         # a voice this close to one named before is offered that name ...
KNOWN_MARGIN = 0.05  # ... when no other name is within this of it ...
KNOWN_MIN_S = 20.0   # ... and it was heard for this long in the meeting ...
MEMORY_KINDS = {"model"}  # ... and measured by a trained model: with the spectral voiceprint about
                          # half the names offered across meetings were wrong whatever the bar
                          # (scripts/eval_speakers.py memory), so none are offered from it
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
CREATE TABLE IF NOT EXISTS speaker_lines (
  note_id TEXT NOT NULL,
  side TEXT NOT NULL,
  start_s REAL NOT NULL,
  end_s REAL NOT NULL,
  kind TEXT NOT NULL DEFAULT '',
  feats TEXT NOT NULL,
  speaker TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (note_id, side, start_s, end_s)
);
CREATE TRIGGER IF NOT EXISTS speaker_lines_on_delete AFTER UPDATE OF deleted ON notes
WHEN NEW.deleted = 1 BEGIN
  DELETE FROM speaker_lines WHERE note_id = NEW.id;
END;
CREATE TRIGGER IF NOT EXISTS speaker_lines_on_remove AFTER DELETE ON notes BEGIN
  DELETE FROM speaker_lines WHERE note_id = OLD.id;
END;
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


def _dumps(v) -> str:
    return json.dumps([round(float(x), 5) for x in v])


def _new_speaker(store, note_id: str, side: str) -> str:
    """A new speaker row. Call with _write held."""
    sid, n = _next_id(store, note_id)
    first_mic = side == "mic" and not store.db.execute(
        "SELECT 1 FROM note_speakers WHERE note_id=? AND side='mic'", (note_id,)).fetchone()
    store.db.execute(
        "INSERT INTO note_speakers(note_id, id, side, n, me, updated_at) VALUES(?,?,?,?,?,?)",
        (note_id, sid, side, 0 if first_mic else n, 1 if first_mic else 0, _now()))
    return sid


def _match(owners: dict, prefer=()) -> dict:
    """{group: speaker id}, one to one, by the seconds each group's lines
    already had with each speaker (`owners`: {group: {id: seconds}}).
    Speakers in `prefer` (named ones) are matched first."""
    pairs = sorted(((sid in prefer, secs, g, sid) for g, d in owners.items() for sid, secs in d.items()
                    if secs > 0), key=lambda p: (-p[0], -p[1], str(p[2]), p[3]))
    out, used = {}, set()
    for _, _, g, sid in pairs:
        if g in out or sid in used:
            continue
        out[g] = sid
        used.add(sid)
    return out


def _lines_of(store, note_id: str, side: str, kind: str) -> list[dict]:
    rows_ = []
    for r in store.db.execute("SELECT start_s, end_s, feats, speaker FROM speaker_lines "
                              "WHERE note_id=? AND side=? AND kind=? ORDER BY start_s, end_s",
                              (note_id, side, kind)):
        v = _vec(r["feats"])
        if v is not None:
            rows_.append({"start_s": r["start_s"], "end_s": r["end_s"], "feats": v, "speaker": r["speaker"]})
    dim = max((len(r["feats"]) for r in rows_), default=0)
    return [r for r in rows_ if len(r["feats"]) == dim]


def _group(lines: list[dict], emb) -> np.ndarray:
    prints = [emb.print_of(r["feats"]) for r in lines]
    if any(p is None for p in prints):
        prints = None
    return diarize.cluster(np.array([r["feats"] for r in lines]),
                           np.array([max(0.0, r["end_s"] - r["start_s"]) for r in lines]),
                           getattr(emb, "usual_spread", None), prints)


def _fill_unsure(segs: list, one_voice: str = "") -> None:
    """Lines too short to judge: the speaker of the lines on both sides when
    those are one person close by, or the only voice heard so far; otherwise
    no speaker (the line reads "Them"/"Me"): a short reply between two
    people could be either, and no name beats a wrong one."""
    judged = sorted((s for s in segs if s.get("speaker") and not s.get("_unsure")),
                    key=lambda s: float(s["start_s"]))
    for s in segs:
        if not s.get("_unsure"):
            continue
        s.pop("_unsure", None)
        t0, t1 = float(s["start_s"]), float(s["end_s"])
        before = [j for j in judged if float(j["start_s"]) < t0]
        after = [j for j in judged if float(j["start_s"]) > t0]
        if before and after and before[-1]["speaker"] == after[0]["speaker"] \
                and t0 - float(before[-1]["end_s"]) <= UNSURE_GAP_S and float(after[0]["start_s"]) - t1 <= UNSURE_GAP_S:
            s["speaker"] = before[-1]["speaker"]
        elif one_voice:
            s["speaker"] = one_voice
        else:
            s["speaker"] = ""


def _live_voices(store, note_id: str, side: str) -> list[str]:
    table = rows(store, note_id)
    return sorted({_root(table, r["speaker"]) for r in store.db.execute(
        "SELECT DISTINCT speaker FROM speaker_lines WHERE note_id=? AND side=? AND speaker<>''", (note_id, side))})


def _save_voices(store, note_id: str, side: str, lines: list[dict], emb) -> None:
    """Each speaker's voiceprint: the average of its lines' (for suggesting
    names in later meetings, and for meetings labelled the older way)."""
    acc: dict[str, list] = {}
    for r in lines:
        p = emb.print_of(r["feats"]) if r["speaker"] else None
        if p is None:
            continue
        dur = max(0.0, r["end_s"] - r["start_s"])
        a = acc.setdefault(r["speaker"], [np.zeros_like(p), 0.0])
        a[0] = a[0] + p * min(max(dur, 0.5), 10.0)
        a[1] += dur
    for sid, (vec, secs) in acc.items():
        store.db.execute(
            "INSERT INTO speaker_voices(note_id, id, side, voice, seconds) VALUES(?,?,?,?,?) "
            "ON CONFLICT(note_id, id) DO UPDATE SET voice=excluded.voice, seconds=excluded.seconds",
            (note_id, sid, side, _dumps(_unit(vec)), secs))


def _label_side(store, note_id: str, side: str, segs: list, pieces: list, emb) -> None:
    """The chunk's lines are measured and kept (speaker_lines); then every
    line of the meeting on this side is grouped again (diarize.py) and each
    group matched to the speaker most of its earlier lines had, so numbers
    stay put. Only the new lines are given a speaker here; earlier lines are
    put right, if needed, when the meeting ends (settle)."""
    ensure(store)
    kind = getattr(emb, "name", "")
    feats = []
    for s in segs:
        clip = _clip(pieces, float(s["start_s"]), float(s["end_s"]))
        f = emb.features(clip) if clip is not None and len(clip) else None
        feats.append(None if f is None else np.asarray(f, dtype=np.float32))
    with store._write:
        if not store.db.execute("SELECT 1 FROM notes WHERE id=? AND deleted=0", (note_id,)).fetchone():
            return
        for s, f in zip(segs, feats):
            if f is not None and float(s["end_s"]) - float(s["start_s"]) >= JUDGE_MIN_S:
                store.db.execute(
                    "INSERT OR REPLACE INTO speaker_lines(note_id, side, start_s, end_s, kind, feats, speaker) "
                    "VALUES(?,?,?,?,?,?,'')", (note_id, side, float(s["start_s"]), float(s["end_s"]), kind, _dumps(f)))
            else:
                s["_unsure"] = True
        lines = _lines_of(store, note_id, side, kind)
        if lines:
            labels = _group(lines, emb)
            table = rows(store, note_id)
            owners: dict[int, dict[str, float]] = {}
            for r, g in zip(lines, labels):
                if r["speaker"]:
                    d = owners.setdefault(int(g), {})
                    root = _root(table, r["speaker"])
                    d[root] = d.get(root, 0.0) + max(0.0, r["end_s"] - r["start_s"])
            named = {k for k, v in table.items() if v["name"]}
            match = _match(owners, named)
            known = sum(1 for v in table.values() if v["side"] == side and not v["merged_into"])
            fresh = {(r["start_s"], r["end_s"]): int(g) for r, g in zip(lines, labels) if not r["speaker"]}
            for g in sorted(set(fresh.values())):
                if g not in match:
                    if known >= MAX_SPEAKERS and match:      # no more room: the voice heard most
                        match[g] = max(match.values(), key=lambda k: sum(d.get(k, 0.0) for d in owners.values()))
                    else:
                        match[g] = _new_speaker(store, note_id, side)
                        known += 1
            for r in lines:
                if not r["speaker"]:
                    r["speaker"] = match[fresh[(r["start_s"], r["end_s"])]]
                    store.db.execute("UPDATE speaker_lines SET speaker=? WHERE note_id=? AND side=? AND "
                                     "start_s=? AND end_s=?", (r["speaker"], note_id, side, r["start_s"], r["end_s"]))
            by_time = {(r["start_s"], r["end_s"]): r["speaker"] for r in lines}
            for s in segs:
                if not s.get("_unsure"):
                    s["speaker"] = by_time.get((float(s["start_s"]), float(s["end_s"])), "")
            _save_voices(store, note_id, side, lines, emb)
        live = _live_voices(store, note_id, side)
        if not lines and not live:
            last = store.db.execute(
                "SELECT speaker FROM segments WHERE note_id=? AND source=? AND speaker<>'' "
                "ORDER BY start_s DESC LIMIT 1", (note_id, side)).fetchone()   # a meeting labelled the older way
            live = [last["speaker"]] if last else []
        _fill_unsure(segs, live[0] if len(live) == 1 else "")
        for s in segs:
            if not s.get("speaker"):
                s.pop("speaker", None)


def reset(store, note_id: str) -> None:
    """Before a transcript is made again: the voices start over (new
    speaker ids, so names given to the old ones never land on a different
    voice); names stay on the old ids, which no line uses any more."""
    ensure(store)
    with store._write:
        store.db.execute("DELETE FROM speaker_voices WHERE note_id=?", (note_id,))
        store.db.execute("DELETE FROM speaker_lines WHERE note_id=?", (note_id,))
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


def _embedder_for(kind: str):
    """What settle needs of the embedder that measured a meeting's lines:
    its usual spread and how a voiceprint is made from its numbers."""
    return voices.SpectralEmbedder() if kind == voices.SpectralEmbedder.name else voices.Embedder()


def _regroup(store, note_id: str, side: str) -> bool:
    """When the meeting ends: every line of this side grouped once more,
    now with the whole meeting heard, and each group given the speaker most
    of its lines already had (named speakers first), so numbers and names
    stay. A line the person's naming has settled (a named speaker, or one
    joined to another by a name) stays where it is. Lines too short to
    judge are looked at again (_fill_unsure). False when the meeting has no
    kept lines (labelled before they were kept). Call with _write held."""
    kinds = store.db.execute("SELECT kind, COUNT(*) AS c FROM speaker_lines WHERE note_id=? AND side=? "
                             "GROUP BY kind ORDER BY c DESC, kind LIMIT 1", (note_id, side)).fetchone()
    if not kinds:
        return False
    emb = _embedder_for(kinds["kind"])
    lines = _lines_of(store, note_id, side, kinds["kind"])
    if not lines:
        return False
    labels = _group(lines, emb)
    table = rows(store, note_id)
    named = {k for k, v in table.items() if v["name"] and not v["merged_into"]}

    def pinned(sid):
        return bool(sid) and (_root(table, sid) != sid or _root(table, sid) in named)
    owners: dict[int, dict[str, float]] = {}
    for r, g in zip(lines, labels):
        if r["speaker"]:
            d = owners.setdefault(int(g), {})
            root = _root(table, r["speaker"])
            d[root] = d.get(root, 0.0) + max(0.0, r["end_s"] - r["start_s"])
    match = _match(owners, named)
    for g in sorted(set(int(x) for x in labels)):
        if g not in match:
            match[g] = _new_speaker(store, note_id, side)
    for r, g in zip(lines, labels):
        new = _root(table, r["speaker"]) if pinned(r["speaker"]) else match[int(g)]
        if new != r["speaker"]:
            store.db.execute("UPDATE speaker_lines SET speaker=? WHERE note_id=? AND side=? AND start_s=? "
                             "AND end_s=?", (new, note_id, side, r["start_s"], r["end_s"]))
            r["speaker"] = new
    by_time = {(r["start_s"], r["end_s"]): r["speaker"] for r in lines}
    segs = [dict(x) for x in store.db.execute(
        "SELECT id, start_s, end_s, speaker FROM segments WHERE note_id=? AND source=? ORDER BY start_s",
        (note_id, side))]
    for s in segs:
        s["_was"] = s["speaker"]
        key = (s["start_s"], s["end_s"])
        if key in by_time:
            s["speaker"] = by_time[key]
        elif not pinned(s["speaker"]):
            s["_unsure"] = True
    voices_ = sorted({r["speaker"] for r in lines})
    _fill_unsure(segs, voices_[0] if len(voices_) == 1 else "")
    for s in segs:
        if (s.get("speaker") or "") != s["_was"]:
            store.db.execute("UPDATE segments SET speaker=? WHERE id=? AND note_id=?",
                             (s.get("speaker") or "", s["id"], note_id))
    _save_voices(store, note_id, side, lines, emb)
    gone = [k for k, v in table.items() if v["side"] == side and k not in voices_]
    for k in gone:
        store.db.execute("DELETE FROM speaker_voices WHERE note_id=? AND id=?", (note_id, k))
    return True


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
            if _regroup(store, note_id, side):
                continue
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
        table = rows(store, note_id)
        vs = {r["id"]: {"seconds": r["seconds"]} for r in store.db.execute(
            "SELECT id, seconds FROM speaker_voices WHERE note_id=?", (note_id,))}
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
    """A name from an earlier meeting, offered only when one name is
    clearly closest: at least KNOWN alike, KNOWN_MARGIN ahead of any other
    name, and the voice heard for KNOWN_MIN_S here. A wrong name is worse
    than none, so most voices get no offer."""
    known: dict[str, tuple[str, list]] = {}
    for r in store.db.execute("SELECT name, voice FROM known_voices WHERE note_id<>?", (note_id,)):
        v = _vec(r["voice"])
        if v is not None:
            known.setdefault(r["name"].casefold(), (r["name"], []))[1].append(v)
    if not known:
        return
    for sid in _unnamed(store, note_id):
        r = store.db.execute("SELECT voice, seconds FROM speaker_voices WHERE note_id=? AND id=?",
                             (note_id, sid)).fetchone()
        v = _vec(r["voice"]) if r else None
        if v is None or r["seconds"] < KNOWN_MIN_S:
            continue
        kind = store.db.execute("SELECT kind FROM speaker_lines WHERE note_id=? AND speaker=? LIMIT 1",
                                (note_id, sid)).fetchone()
        if (kind["kind"] if kind else "") not in MEMORY_KINDS:
            continue
        per_name = sorted(((max(voices.similarity(v, kv) for kv in kvs), name)
                           for name, kvs in known.values() if any(len(kv) == len(v) for kv in kvs)
                           for kvs in [[kv for kv in kvs if len(kv) == len(v)]]), reverse=True)
        if not per_name:
            continue
        sim, name = per_name[0]
        runner = per_name[1][0] if len(per_name) > 1 else -1.0
        if sim >= KNOWN and sim - runner >= KNOWN_MARGIN:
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
