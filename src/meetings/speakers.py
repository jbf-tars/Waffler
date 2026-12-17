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

The transcriber's lines do not follow turns: one can hold the end of one
person and the start of the next, and its measurement would average the
two into a third, phantom voice. A line whose two sides sound like two
people (`_two_voices`) is cut at a sentence end where the voice changes,
each part measured by itself; with no sentence end near the change it
stays whole and is measured by its larger side. Accuracy benchmark (8 Dec
2026, the run's own lines): words under the wrong person 5.0 -> 3.9 in
100, the right number of people 41 -> 47 of 55 meetings.

Measured with scripts/eval_speakers.py on synthetic sets (macOS voices,
look-alike voices, short turns, overlaps, phone audio, noise, loudness
differences), voices never used for tuning. The ordinary set (1 to 6
speakers): the error rate (DER) 27.5% -> 14.6% (1 Dec 2026, on its first
copy), then on today's copy 17.3% -> 8.3% with the voices counted
(diarize.py, 7 Dec 2026); two people merged into one 54% -> 16%, one person
split in two 0% -> 2.6%, the right number of speakers 48% -> 78%, a one-voice
call one voice every time. Calls with 4 to 8 people: DER 29.3% -> 10.3%,
merged 81% -> 29%, split 0% -> 4.9%. Synthetic voices are steadier than
people: these figures say which way is better, not how good it is on real
calls.

Computer sound ("system": the other side of a call) is split by default.

Others in the room
------------------
The microphone ("Me") is not split chunk by chunk: a voice wrongly taken
for someone else would put the owner's own words under another name, and
most recordings are the owner alone (dictating, or a call). Its lines are
measured and kept all the same (`find_room_voices`, on) and read "Me"
while the meeting records. When it ends (`_find_room`) they are grouped by
voice, and the microphone is split only when another voice there passes
all of these: it is heard for ROOM_MIN_S in ROOM_MIN_LINES lines and for
ROOM_MIN_SHARE of the microphone's speech (CALL_SHARE when the computer's
sound holds a call); it takes turns with the main voice (`_together`: most
of its speech falls in minutes where the main voice speaks too); it is
clearly apart from the main voice (ROOM_APART, diarize.py's measure); and,
when the owner's voice is known (people_memory.py), the two are not both
the owner. The owner heard differently for a while (music, a noisy spell)
is a stretch with the owner absent from it, not someone taking turns, and
such a stretch joins the main voice. Then the microphone voice that sounds
like the owner is "Me", else the one heard most. A meeting recorded before
can have its speakers found again from its kept audio (`find_again`), only
on the person's click; its notes stay until the person rewrites them.

Measured on 15 Dec 2026 at 9c4f34d (eval_speakers.py room, replay.py room), the
built-in measurement / the voice model. The owner alone at the microphone,
where any line not "Me" is harm:
* accuracy benchmark, 55 meetings, with the call and with the computer's
  sound left out: 0 split, either measure (chunk by chunk: 2 meetings,
  0.14% of the owner's words);
* each benchmark owner's eleven conditions (noise, phone, music, echo...)
  joined into one long recording: 0% (chunk by chunk 42% / 34%);
* long in-person sets (eval_speakers.py make --room: 12 to 25 minutes,
  noisy stretches, music, the owner moving): 0 of 14 split (chunk by chunk
  11 of 14 / 11 of 14); the ordinary sets 0 of 18;
* two of the owner's own Mac recordings: neither split.
With others in the room, the long sets: others found in 32 / 33 of 34
recordings (never before), the right number of people in 31 / 28 of 40
(before: the 14 lone ones only), the owner's words under another name
6.8-7.7% / 9.4-9.9% (chunk by chunk 21-23% / 14%), everyone else's speech
still read "Me" 29-31% / 16-24% (before: all of it). On the short ordinary
sets it does about as well as chunk by chunk. ROOM_TOGETHER, ROOM_STRETCH
and ROOM_APART were set on the dev sets and on test_000 of the long test
set (a lone owner split at ROOM_APART 0), so that set is not a clean
held-out check of ROOM_APART. Synthetic voices: real rooms are untried.

The setting `split_room_voices` (no switch on screen) still splits the
microphone chunk by chunk, as before. Lines of the microphone too long to
be a reply are also measured (a few a meeting) for the owner's own
voiceprint.

Names
-----
The person renames "Speaker 2" once and it applies to the whole meeting,
the notes included (the words "Speaker 2" in the notes become the name).
Giving a speaker the name another speaker already has joins the two. A
name the person gives (or a suggestion they tick) teaches people_memory.py
that voice; when a meeting ends, a voice that is clearly someone already
known gets their name by itself, marked "recognised" (people_memory's
calibration decides what "clearly" is: with the built-in measurement,
never), and a voice that only may be someone is offered their name.

Suggestions (`speaker_hints`, on this computer only) are only ever offered,
never applied by themselves: from the calendar (one other person invited
and one voice heard), from a voice known from earlier meetings
(people_memory.py), and from the meeting itself (`suggest_from_transcript`:
the notes' writer reads the transcript for people who introduce themselves
or are answered by name, and must quote the line that shows it; a quote
not in the transcript is dropped). The notes' writer sees an open
suggestion as "Speaker 2 (maybe Sarah)" (`for_writer`), so the notes say
it is a guess; when the person settles it, the notes follow (rename).

Moving a line to another speaker (`move_line`) pins it there: regrouping
never moves it back, lines of the same voice follow it, and the voices
people_memory.py learned from that meeting are taken again.

Stored and synced
-----------------
`segments.speaker` holds a line's speaker id ("s3"), "" for a line with
none (every meeting from before, the iPhone's, a mic line when no one else
was found in the room): those still read "Me" and "Them". `note_speakers` holds each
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
SPLIT_ROOM = "split_room_voices"     # ... and the microphone, chunk by chunk (off)
FIND_ROOM = "find_room_voices"       # ... or, when the meeting ends, only if it holds others (on)

JUDGE_MIN_S = 1.0    # a line shorter than this is not judged by its voice (_fill_unsure)
UNSURE_GAP_S = 2.0   # ... it goes with the person on both sides of it only when they are this close
CHANGE_BAR = 0.4     # a line whose two sides sound less alike than this holds two people (_two_voices)
CUT_NEAR = 0.2       # ... it is cut at a sentence end this near (share of its words) to where the voice changes
JOIN = 0.55          # voiceprints this alike are one voice (meetings labelled before speaker_lines)
MERGE = 0.65         # ... settle joins two such speakers (the older way, no speaker_lines)
SMALL_S = 4.0        # a speaker heard for less than this ...
SMALL_MERGE = 0.40   # ... is joined to a voice at least this alike (the older way)
MAX_SPEAKERS = 8     # per side of a meeting
FOLLOW = 0.6         # move_line: a line of the old voice follows the moved one when this much nearer to it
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
CREATE TABLE IF NOT EXISTS speaker_pins (
  note_id TEXT NOT NULL,
  segment_id TEXT NOT NULL,
  speaker TEXT NOT NULL,
  PRIMARY KEY (note_id, segment_id)
);
CREATE TRIGGER IF NOT EXISTS speaker_lines_on_delete AFTER UPDATE OF deleted ON notes
WHEN NEW.deleted = 1 BEGIN
  DELETE FROM speaker_lines WHERE note_id = NEW.id;
END;
CREATE TRIGGER IF NOT EXISTS speaker_lines_on_remove AFTER DELETE ON notes BEGIN
  DELETE FROM speaker_lines WHERE note_id = OLD.id;
END;
CREATE TRIGGER IF NOT EXISTS speaker_pins_on_delete AFTER UPDATE OF deleted ON notes
WHEN NEW.deleted = 1 BEGIN
  DELETE FROM speaker_pins WHERE note_id = NEW.id;
END;
CREATE TRIGGER IF NOT EXISTS speaker_pins_on_remove AFTER DELETE ON notes BEGIN
  DELETE FROM speaker_pins WHERE note_id = OLD.id;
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
    store.db.execute("UPDATE notes SET updated_at=? WHERE id=?", (store._touched(note_id), note_id))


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
    side, hints, recognised, confirmed, person_id}], "speaker_picks": names
    of the people invited}. `recognised`: the name was given by Waffler from
    the voice and the person has not confirmed it yet; `confirmed`: the
    person gave or confirmed the name. Only speakers with lines now (a
    transcript made again leaves old ones behind). docs/dev-notes/people.md
    has the whole shape. Never raises."""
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
        known = _people_links(store, note_id)
        out = []
        for sid in sorted(used, key=lambda i: (table.get(i, {}).get("n") or 0, i)):
            row = table.get(sid)
            if not row:
                continue
            link = known.get(sid) or {}
            recognised = bool(row["name"]) and link.get("status") == "recognised"
            out.append({"id": sid, "label": label_of(table, sid, row["side"]), "name": row["name"],
                        "me": bool(row["me"]), "side": row["side"],
                        "hints": [] if row["name"] else hints.get(sid, []),
                        "recognised": recognised, "confirmed": bool(row["name"]) and not recognised,
                        "person_id": link.get("person_id", "") if row["name"] else ""})
        return {"speakers": out, "speaker_picks": _invited(store, note_id)}
    except Exception:  # noqa: BLE001
        return {"speakers": [], "speaker_picks": []}


def _people_links(store, note_id: str) -> dict:
    try:
        from . import people_memory
        return people_memory.links(store, note_id)
    except Exception:  # noqa: BLE001
        return {}


def _invited(store, note_id: str) -> list[str]:
    try:
        from . import people
        return [p["name"] for p in people.people(store, note_id) if p["name"] and not p["me"]]
    except Exception:  # noqa: BLE001
        return []


# ── telling voices apart, chunk by chunk ────────────────────────────────────

# One embedder for every meeting, put in place by a test or a script; None:
# each meeting's is chosen by `embedder` below.
_EMBEDDER = None


def embedder(store=None, note_id: str = "", settings: dict | None = None):
    """The voice measure for a meeting's lines (voices.py). One put in place
    (_EMBEDDER) wins. Otherwise a meeting keeps the measure its lines already
    have, from its first chunk to its last, even if the setting changes or the
    model arrives in between (lines of two measures are never grouped
    together). A new meeting gets the voice model only while "Recognise
    people by voice" is on (people_memory.enabled: off by default) and the
    model is here (voices.model_embedder); else the built-in measurement,
    exactly as before the model existed."""
    if _EMBEDDER is not None:
        return _EMBEDDER
    spectral = voices.SpectralEmbedder()
    try:
        if store is not None and note_id:
            ensure(store)
            r = store.db.execute("SELECT kind, COUNT(*) AS c FROM speaker_lines WHERE note_id=? "
                                 "GROUP BY kind ORDER BY c DESC, kind LIMIT 1", (note_id,)).fetchone()
            if r is not None:
                if r["kind"] == spectral.name:
                    return spectral
                model = voices.model_embedder()
                return model if model is not None and model.name == r["kind"] else spectral
        from . import people_memory
        if store is not None and people_memory.enabled(store, settings):
            model = voices.model_embedder()
            if model is not None:
                return model
    except Exception:  # noqa: BLE001 - never stops a chunk being labelled
        pass
    return spectral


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
        # A voice chat with an AI (ai_chat.py): the computer's sound is the AI,
        # one speaker by its name, from the first line.
        from . import ai_chat
        ai = ai_chat.speaker_of(store, note_id)
        if ai:
            for s in per_source.get("system") or []:
                s["speaker"] = ai
        settings = settings if settings is not None else store.settings()
        emb = embedder_ or embedder(store, note_id, settings)
        for source, segs in per_source.items():
            if source == "system" and (ai or not settings.get(SPLIT_CALL, True)):
                continue
            if source == "mic" and not settings.get(SPLIT_ROOM, False):
                _measure_owner(store, note_id, segs, pieces.get(source) or [], emb, settings)
                if segs and settings.get(FIND_ROOM, True):
                    _keep_room_lines(store, note_id, segs, pieces.get(source) or [], emb)
                continue
            if source not in ("mic", "system") or not segs:
                continue
            _label_side(store, note_id, source, segs, pieces.get(source) or [], emb)
    except Exception:  # noqa: BLE001
        pass


OWNER_LINE_MIN_S = 2.0   # microphone lines at least this long are measured for the owner's own voice


def _measure_owner(store, note_id: str, segs: list, pieces: list, emb, settings: dict) -> None:
    """The microphone is not split into voices: a few of its longer lines
    are measured for the owner's own voiceprint (people_memory.py), never
    given a speaker. Stops once the meeting has enough. Never raises."""
    try:
        from . import people_memory
        if not segs or not people_memory.enabled(store, settings) \
                or people_memory.owner_seconds(store, note_id) >= people_memory.OWNER_LINES_S:
            return
        kind, out = getattr(emb, "name", ""), []
        for s in sorted(segs, key=lambda s: float(s["start_s"]) - float(s["end_s"])):   # longest first
            a, b = float(s["start_s"]), float(s["end_s"])
            if b - a < OWNER_LINE_MIN_S:
                break
            clip = _clip(pieces, a, b)
            f = emb.features(clip) if clip is not None and len(clip) else None
            p = emb.print_of(f) if f is not None else None
            if p is not None:
                out.append((a, b, p))
        people_memory.add_owner_lines(store, note_id, kind, out)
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


_SENTENCE_END = re.compile(r"[.?!…][\"'”’)\]]*\s+")


def _cut_at(text: str, share: float):
    """`text` cut so about `share` of it comes first, at a sentence end no
    further than CUT_NEAR (a share of the text) from that point: (first,
    second), or None."""
    size = len(text)
    ends = [m.end() for m in _SENTENCE_END.finditer(text) if 0 < m.end() < len(text.rstrip())]
    if not size or not ends:
        return None
    at = min(ends, key=lambda e: abs(e / size - share))
    first, second = text[:at].strip(), text[at:].strip()
    if abs(at / size - share) > CUT_NEAR or not any(c.isalpha() for c in first) \
            or not any(c.isalpha() for c in second):
        return None
    return first, second


def _two_voices(segs: list, pieces: list, emb) -> list:
    """The chunk's lines, with a line that holds two people (its two sides
    sound less alike than CHANGE_BAR: voices.py `change`) cut in two at a
    sentence end near where the voice changes, each part then measured by
    itself. With no sentence end near the change the line stays whole and
    is measured by its larger side, so it never makes a third, phantom
    voice of the two. A line stored already (it has an id) is never cut."""
    find = getattr(emb, "change", None)
    if not callable(find):
        return list(segs)
    out = []
    for s in segs:
        found = None
        a, b = float(s["start_s"]), float(s["end_s"])
        if not s.get("id") and b - a >= 2 * voices.CHANGE_SIDE_S:
            clip = _clip(pieces, a, b)
            try:
                found = find(clip) if clip is not None and len(clip) else None
            except Exception:  # noqa: BLE001 - this line stays whole; the chunk is still labelled
                found = None
        if not found or found[0] >= CHANGE_BAR:
            out.append(s)
            continue
        _, at, share = found
        cut = _cut_at(str(s.get("text", "")), share)
        if cut:
            first, second = dict(s), dict(s)
            first.update(text=cut[0], end_s=round(a + at, 3))
            second.update(text=cut[1], start_s=round(a + at, 3))
            out += [first, second]
        else:
            s["_side"], s["_side_at"] = ("first" if share >= 0.5 else "second"), at
            out.append(s)
    return out


def _measure(segs: list, pieces: list, emb) -> list:
    """Each line's measurement (None: no audio, or too little voice)."""
    feats = []
    for s in segs:
        clip = _clip(pieces, float(s["start_s"]), float(s["end_s"]))
        larger, at = s.pop("_side", None), s.pop("_side_at", 0.0)
        if clip is not None and larger:                  # a line of two people, measured by its larger side
            i = int(round(at * voices.RATE))
            clip = clip[:i] if larger == "first" else clip[i:]
        f = emb.features(clip) if clip is not None and len(clip) else None
        feats.append(None if f is None else np.asarray(f, dtype=np.float32))
    return feats


def _keep(store, note_id: str, side: str, segs: list, feats: list, kind: str) -> bool:
    """The lines long enough to judge kept with their measurement and no
    speaker yet (speaker_lines); the others marked `_unsure`. False when
    the note is gone. Call with _write held."""
    if not store.db.execute("SELECT 1 FROM notes WHERE id=? AND deleted=0", (note_id,)).fetchone():
        return False
    for s, f in zip(segs, feats):
        if f is not None and float(s["end_s"]) - float(s["start_s"]) >= JUDGE_MIN_S:
            store.db.execute(
                "INSERT OR REPLACE INTO speaker_lines(note_id, side, start_s, end_s, kind, feats, speaker) "
                "VALUES(?,?,?,?,?,?,'')", (note_id, side, float(s["start_s"]), float(s["end_s"]), kind, _dumps(f)))
        else:
            s["_unsure"] = True
    return True


def _room_is_split(store, note_id: str) -> bool:
    """The microphone has speakers already: split chunk by chunk
    (split_room_voices), found when the meeting ended, or a line the person
    moved to a speaker of its own."""
    return bool(store.db.execute("SELECT 1 FROM note_speakers WHERE note_id=? AND side='mic' LIMIT 1",
                                 (note_id,)).fetchone())


def _keep_room_lines(store, note_id: str, segs: list, pieces: list, emb) -> None:
    """The microphone, not split chunk by chunk: its lines are measured and
    kept with no speaker, so the end of the meeting can tell whether others
    were in the room (_find_room). Lines read "Me" until then, and are never
    cut where the voice seems to change (_two_voices): the owner's own words
    stay as they were said (measured, cutting made no difference: 15 Dec
    2026). Once the microphone has speakers (the meeting ended once with
    others found, and was resumed), its new lines are labelled as the
    call's are."""
    ensure(store)
    if _room_is_split(store, note_id):
        _label_side(store, note_id, "mic", segs, pieces, emb)
        return
    kind = getattr(emb, "name", "")
    feats = _measure(segs, pieces, emb)
    with store._write:
        _keep(store, note_id, "mic", segs, feats, kind)
    for s in segs:
        s.pop("_unsure", None)


def _label_side(store, note_id: str, side: str, segs: list, pieces: list, emb) -> None:
    """The chunk's lines are measured and kept (speaker_lines); then every
    line of the meeting on this side is grouped again (diarize.py) and each
    group matched to the speaker most of its earlier lines had, so numbers
    stay put. Only the new lines are given a speaker here; earlier lines are
    put right, if needed, when the meeting ends (settle)."""
    ensure(store)
    kind = getattr(emb, "name", "")
    segs[:] = _two_voices(segs, pieces, emb)
    feats = _measure(segs, pieces, emb)
    with store._write:
        if not _keep(store, note_id, side, segs, feats, kind):
            return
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


def find_again(store, note_id: str, chunks, settings: dict | None = None) -> int:
    """The person asks for a meeting's speakers to be found again from its
    kept audio (a meeting recorded before the room was looked at, say):
    each microphone line is measured from its chunk (`chunks`: [(where the
    chunk starts on the note's clock, a function returning its samples)]),
    then the meeting is settled as if it had just ended (_find_room decides
    whether others were in the room). The words, the notes and names given
    stay as they are. A microphone already split is only grouped again.
    Returns how many people the microphone holds now (1: the owner alone)."""
    ensure(store)
    settings = settings if settings is not None else store.settings()
    if not _room_is_split(store, note_id):
        emb = embedder(store, note_id, settings)
        segs = [s for s in store.segments(note_id) if s["source"] == "mic"]
        with store._write:
            store.db.execute("DELETE FROM speaker_lines WHERE note_id=? AND side='mic'", (note_id,))
        starts = sorted(chunks, key=lambda c: c[0])
        for i, (start, load) in enumerate(starts):
            end = starts[i + 1][0] if i + 1 < len(starts) else float("inf")
            mine = [{"id": s["id"], "start_s": s["start_s"], "end_s": s["end_s"]} for s in segs
                    if start - 0.05 <= float(s["start_s"]) < end]
            if not mine:
                continue
            audio = load()
            if audio is None or not len(audio):
                continue
            feats = _measure(mine, [(start, audio)], emb)
            with store._write:
                if not _keep(store, note_id, "mic", mine, feats, getattr(emb, "name", "")):
                    return 0
    settle(store, note_id)
    table = rows(store, note_id)
    used = {_root(table, r["speaker"]) for r in store.db.execute(
        "SELECT DISTINCT speaker FROM segments WHERE note_id=? AND source='mic' AND speaker<>''", (note_id,))}
    return max(1, len(used))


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
    calendar and from voices named before. Never raises. A voice chat with
    an AI (ai_chat.py) is left as it is: it is the person and the AI."""
    try:
        from . import ai_chat
        if ai_chat.speaker_of(store, note_id):
            return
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


def _side_lines(store, note_id: str, side: str):
    """(this side's kept lines, the embedder that measured them), or
    ([], None)."""
    kinds = store.db.execute("SELECT kind, COUNT(*) AS c FROM speaker_lines WHERE note_id=? AND side=? "
                             "GROUP BY kind ORDER BY c DESC, kind LIMIT 1", (note_id, side)).fetchone()
    if not kinds:
        return [], None
    return _lines_of(store, note_id, side, kinds["kind"]), _embedder_for(kinds["kind"])


def _regroup(store, note_id: str, side: str, found=None) -> bool:
    """When the meeting ends: every line of this side grouped once more,
    now with the whole meeting heard, and each group given the speaker most
    of its lines already had (named speakers first), so numbers and names
    stay. A line the person's naming has settled (a named speaker, or one
    joined to another by a name) stays where it is. Lines too short to
    judge are looked at again (_fill_unsure). False when the meeting has no
    kept lines (labelled before they were kept). `found`: (lines, embedder,
    groups) already worked out (_find_room). Call with _write held."""
    if found is not None:
        lines, emb, labels = found
    else:
        lines, emb = _side_lines(store, note_id, side)
        if not lines:
            return False
        labels = _group(lines, emb)
    table = rows(store, note_id)
    named = {k for k, v in table.items() if v["name"] and not v["merged_into"]}
    moved = _pins(store, note_id, side)               # lines the person moved by hand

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
        key = (r["start_s"], r["end_s"])
        if key in moved:
            new = _root(table, moved[key])
        else:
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
        if key in moved:
            s["speaker"] = _root(table, moved[key])
        elif key in by_time:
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


ROOM_MIN_S = 30.0        # _find_room: another voice at the microphone heard at least this long ...
ROOM_MIN_LINES = 6       # ... in at least this many lines ...
ROOM_MIN_SHARE = 0.08    # ... and this share of the microphone's speech ...
ROOM_APART = 1.8         # ... and at least this far from the main one (diarize.py's measure: centres against spread)
CALL_S = 60.0            # computer sound with this much speech is a call: the microphone is most likely the owner alone ...
CALL_SHARE = 0.20        # ... so another voice there needs this share
ROOM_SMALL = "keep"      # once others are found: a voice below the bars keeps its own speaker ("nearest", "main")
ROOM_STRETCH = "main"    # ... and a stretch of the meeting heard differently ("nearest", "main")
ROOM_STRETCH_BAR = 0.3   # ... a voice is such a stretch with less than this share of its speech among the main voice's
ROOM_WINDOW_S = 60.0     # _together: the meeting looked at in stretches this long ...
ROOM_WINDOW_MAIN = 0.2   # ... where the main voice has at least this share of the two's speech ...
ROOM_TOGETHER = 0.6      # ... and another voice counts only with at least this share of its speech in them


def _speech_s(store, note_id: str, source: str) -> float:
    r = store.db.execute("SELECT SUM(end_s - start_s) AS s FROM segments WHERE note_id=? AND source=?",
                         (note_id, source)).fetchone()
    return float(r["s"] or 0.0)


def _find_room(store, note_id: str):
    """When the meeting ends, with the microphone not split chunk by chunk:
    were others in the room? Its kept lines are grouped by voice (diarize.py)
    and the split is taken only when a voice besides the one heard most
    passes every bar (see the module's notes: enough speech, turns taken
    with the main voice, clearly apart from it, not the owner too). A
    stretch heard differently (substantial, the main voice absent from it)
    then joins the main voice (ROOM_STRETCH); other small voices keep their
    own speaker (ROOM_SMALL). Returns (lines, embedder, groups) for
    _regroup, or None: one person, every line "Me". Call with _write held."""
    lines, emb = _side_lines(store, note_id, "mic")
    if len(lines) < 2 * ROOM_MIN_LINES:
        return None
    labels = np.asarray(_group(lines, emb))
    secs = np.array([max(0.0, r["end_s"] - r["start_s"]) for r in lines])
    total = float(secs.sum()) or 1.0
    heard = {int(g): float(secs[labels == g].sum()) for g in set(labels.tolist())}
    count = {int(g): int((labels == g).sum()) for g in heard}
    main = max(heard, key=lambda g: (heard[g], -g))
    share = CALL_SHARE if _speech_s(store, note_id, "system") >= CALL_S else ROOM_MIN_SHARE
    owner = _owner_like(store, note_id, lines, labels, emb)
    together = {g: _together(lines, labels, g, main) for g in heard if g != main}
    others = [g for g in together if heard[g] >= ROOM_MIN_S and count[g] >= ROOM_MIN_LINES
              and heard[g] / total >= share and not (g in owner and main in owner)
              and together[g] >= ROOM_TOGETHER and _apart(lines, labels, g, main, emb) >= ROOM_APART]
    if not others:
        return None
    stretches = [g for g in together if g not in others and together[g] < ROOM_STRETCH_BAR
                 and heard[g] >= ROOM_MIN_S and count[g] >= ROOM_MIN_LINES]
    small = [g for g in together if g not in others and g not in stretches]
    out = labels.copy()
    for groups, how in ((stretches, ROOM_STRETCH), (small, ROOM_SMALL)):
        if not groups or how == "keep":
            continue
        if how == "main":
            out[np.isin(labels, groups)] = main
        else:
            out = _to_nearest(lines, out, {main, *others}, emb, groups)
    labels = out
    return lines, emb, labels


def _apart(lines: list, labels, g: int, main: int, emb) -> float:
    """How far voice `g` is from the main voice, against how far each one's
    lines are from their own centre (diarize.py's measure, on the meeting's
    own scale)."""
    Z = diarize.meeting_scale(np.array([r["feats"] for r in lines]), getattr(emb, "usual_spread", None))
    w = np.array([min(max(r["end_s"] - r["start_s"], 0.5), 10.0) for r in lines])
    groups = [list(np.where(labels == k)[0]) for k in sorted(set(int(x) for x in labels))]
    return diarize._apart(Z, w, list(np.where(labels == main)[0]), list(np.where(labels == g)[0]),
                          diarize._typical(Z, w, groups))


def _together(lines: list, labels, g: int, main: int) -> float:
    """How much of voice `g`'s speech falls in stretches of the meeting
    (ROOM_WINDOW_S) where the main voice is heard too, for at least
    ROOM_WINDOW_MAIN of the two's speech there: 0 to 1. People in a room
    take turns, so another person's lines sit among the owner's; the owner's
    own voice heard differently for a while (music, a noisy stretch) is a
    stretch of its own, with the owner absent from it."""
    t0 = min(r["start_s"] for r in lines)
    mine: dict[int, float] = {}
    theirs: dict[int, float] = {}
    for r, x in zip(lines, labels):
        w = int((r["start_s"] - t0) // ROOM_WINDOW_S)
        d = max(0.0, r["end_s"] - r["start_s"])
        if int(x) == g:
            theirs[w] = theirs.get(w, 0.0) + d
        elif int(x) == main:
            mine[w] = mine.get(w, 0.0) + d
    total = sum(theirs.values()) or 1.0
    return sum(s for w, s in theirs.items() if mine.get(w, 0.0) >= ROOM_WINDOW_MAIN * (mine.get(w, 0.0) + s)) / total


def _owner_like(store, note_id: str, lines: list, labels, emb) -> set:
    """The groups that sound like the owner's own voice (people_memory.py:
    their print, at the bar for offering a name), when it is known. Never
    raises."""
    try:
        from . import people_memory as pm
        pid = pm.owner(store)
        kind = pm._kind_of(store, note_id, "mic")
        pr = pm.print_of(store, pid, kind) if pid and kind else None
        if pr is None:
            return set()
        cal = pm.calibration(kind)
        out = set()
        for g in set(int(x) for x in labels):
            acc = None
            for r, x in zip(lines, labels):
                p = emb.print_of(r["feats"]) if int(x) == g else None
                if p is not None and len(p) == len(pr["vec"]):
                    p = np.asarray(p, dtype=np.float64) * min(max(r["end_s"] - r["start_s"], 0.5), 10.0)
                    acc = p if acc is None else acc + p
            if acc is None:
                continue
            lr = pm.odds(pm._cos(_unit(acc), pr["vec"]), kind)
            if lr / (lr + pm.PRIOR_UNKNOWN) >= pm._bar(cal, "suggest"):
                out.add(g)
        return out
    except Exception:  # noqa: BLE001
        return set()


def _to_nearest(lines: list, labels, keep: set, emb, groups):
    """Lines of `groups` go each to the kept group whose centre (on the
    meeting's own scale, diarize.py) is nearest."""
    Z = diarize.meeting_scale(np.array([r["feats"] for r in lines]), getattr(emb, "usual_spread", None))
    w = np.array([min(max(r["end_s"] - r["start_s"], 0.5), 10.0) for r in lines])
    kept = sorted(keep)
    cents = np.array([np.average(Z[labels == g], axis=0, weights=w[labels == g]) for g in kept])
    out = labels.copy()
    for i in np.where(np.isin(labels, list(groups)))[0]:
        out[i] = kept[int(np.argmin(((cents - Z[i]) ** 2).sum(1)))]
    return out


def _pins(store, note_id: str, side: str) -> dict:
    """{(start_s, end_s): speaker} for the lines of this side the person
    moved to a speaker by hand (move_line)."""
    return {(r["start_s"], r["end_s"]): r["speaker"] for r in store.db.execute(
        "SELECT s.start_s, s.end_s, p.speaker FROM speaker_pins p JOIN segments s ON s.id = p.segment_id "
        "AND s.note_id = p.note_id WHERE p.note_id=? AND s.source=?", (note_id, side))}


def _settle(store, note_id: str) -> None:
    ensure(store)
    with store._write:
        # The microphone not split chunk by chunk: were others in the room?
        room = not _room_is_split(store, note_id) and bool(_side_lines(store, note_id, "mic")[0])
        found = _find_room(store, note_id) if room else None
        if found is not None:
            _regroup(store, note_id, "mic", found)
        table = rows(store, note_id)
        if not table:
            return                                         # no speakers: the owner alone, no call
        vs = {r["id"]: {"vec": _vec(r["voice"]), "seconds": r["seconds"], "side": r["side"]}
              for r in store.db.execute("SELECT id, side, voice, seconds FROM speaker_voices WHERE note_id=?",
                                        (note_id,))}
        vs = {k: v for k, v in vs.items() if v["vec"] is not None}
        for side in ("system", "mic"):
            if side == "mic" and room:
                continue                                   # grouped above, or the owner alone: every line "Me"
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
        # "Me": the microphone voice that sounds like the owner (people_memory),
        # else the one heard most.
        mics = [k for k, r in table.items() if r["side"] == "mic" and not r["merged_into"]]
        if mics:
            me = _owner_voice(store, note_id, mics) or \
                max(mics, key=lambda k: (vs.get(k, {}).get("seconds", 0), -int(k[1:])))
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
    _people_after(store, note_id)
    _offer_from_calendar(store, note_id)


def _owner_voice(store, note_id: str, mics: list[str]):
    try:
        from . import people_memory
        live = [k for k in mics if store.db.execute(
            "SELECT 1 FROM speaker_lines WHERE note_id=? AND speaker=? LIMIT 1", (note_id, k)).fetchone()]
        return people_memory.pick_me(store, note_id, live)
    except Exception:  # noqa: BLE001
        return None


def _people_after(store, note_id: str) -> None:
    """When a meeting ends: the owner's print learns from the microphone, and
    voices known from earlier meetings are named or offered (people_memory)."""
    try:
        from . import people_memory
        people_memory.learn_owner(store, note_id)
        people_memory.recognise(store, note_id)
    except Exception:  # noqa: BLE001
        pass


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
        if name and before not in ("Me", "Them"):
            note = store.db.execute("SELECT summary FROM notes WHERE id=?", (note_id,)).fetchone()
            if note and note["summary"]:
                # "Speaker 2 (maybe Sarah)" (for_writer) first, whatever the name chosen ...
                summary = _guess(before).sub(name, note["summary"])
                if before != name:                         # ... then the old label itself
                    summary = _word(before).sub(name, summary)
                if summary != note["summary"]:
                    store.db.execute("UPDATE notes SET summary=? WHERE id=?", (summary, note_id))
                    store._reindex(note_id)
                    _rekey_links(store, note_id, note["summary"].split("\n"), summary.split("\n"))
        # Older Waffler kept named voices here; people_memory.py keeps them now.
        store.db.execute("DELETE FROM known_voices WHERE note_id=? AND id IN (?, ?)", (note_id, sid, target))
        _touch(store, note_id)
    _learn_name(store, note_id, target, name, [sid] if other else [])
    return for_page(store, note_id)


def _learn_name(store, note_id: str, target: str, name: str, joined: list) -> None:
    """people_memory learns the name, then the rest of the meeting is looked
    at again with it (a person now placed is no longer a possibility for the
    other voices). Never raises."""
    try:
        from . import people_memory
        people_memory.learn_from_name(store, note_id, target, name, joined)
        people_memory.recognise(store, note_id)
    except Exception:  # noqa: BLE001
        pass


GUESS = "maybe"      # for_writer: "Speaker 2 (maybe Sarah)"


def _guess(label: str) -> re.Pattern:
    return re.compile(r"(?<!\w)" + re.escape(label) + r"\s*\(\s*" + GUESS + r"\s[^()\n]{1,80}\)")


def confirm(store, note_id: str, speaker_id: str) -> dict:
    """The person says a name Waffler gave by itself is right: it is theirs
    now (people_memory learns the voice). Returns for_page. Raises KeyError
    for a speaker the meeting does not have, ValueError for one with no name."""
    ensure(store)
    table = rows(store, note_id)
    sid = _root(table, speaker_id)
    if sid not in table:
        raise KeyError(speaker_id)
    if not table[sid]["name"]:
        raise ValueError("That speaker has no name to confirm.")
    _learn_name(store, note_id, sid, table[sid]["name"], [])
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
    """A suggestion the person said no to: not offered again for this
    speaker, and that person's voice is told this one is not theirs
    (people_memory.said_no)."""
    ensure(store)
    with store._write:
        store.db.execute("UPDATE speaker_hints SET dismissed=1 WHERE note_id=? AND id=? AND name=?",
                         (note_id, speaker_id, _clean_name(name)))
    try:
        from . import people_memory
        people_memory.said_no(store, note_id, _root(rows(store, note_id), speaker_id), _clean_name(name))
    except Exception:  # noqa: BLE001
        pass
    return for_page(store, note_id)


# ── a line moved to another speaker by hand ─────────────────────────────────

def move_line(store, note_id: str, segment_id: str, speaker_id: str) -> dict:
    """The person says this line is `speaker_id`'s ("new": a speaker of its
    own). The line is pinned there (regrouping never moves it back); lines
    of the speaker it left that are clearly nearer its voice than their own
    follow it; the voices learned from this meeting are taken again
    (people_memory.relearn). Returns for_page with "moved": the ids of the
    lines that moved. Raises KeyError (no such line or speaker) or
    ValueError (a speaker on the other side: a microphone line is never a
    voice of the call)."""
    ensure(store)
    with store._write:
        seg = store.db.execute("SELECT id, source, start_s, end_s, speaker FROM segments WHERE id=? AND note_id=?",
                               (segment_id, note_id)).fetchone()
        if not seg or not store._is_live(note_id):
            raise KeyError(segment_id)
        side = seg["source"]
        if side not in ("mic", "system"):
            raise ValueError("That line has no speakers.")
        table = rows(store, note_id)
        if speaker_id == "new":
            target = _new_speaker(store, note_id, side)
            table = rows(store, note_id)
        else:
            target = _root(table, str(speaker_id or ""))
            if target not in table:
                raise KeyError(speaker_id)
            if table[target]["side"] != side:
                raise ValueError("That speaker is on the other side of the call.")
        old = _root(table, seg["speaker"]) if seg["speaker"] else ""
        store.db.execute("INSERT OR REPLACE INTO speaker_pins(note_id, segment_id, speaker) VALUES(?,?,?)",
                         (note_id, segment_id, target))
        moved = [segment_id] if old != target else []
        store.db.execute("UPDATE segments SET speaker=? WHERE id=? AND note_id=?", (target, segment_id, note_id))
        store.db.execute("UPDATE speaker_lines SET speaker=? WHERE note_id=? AND side=? AND start_s=? AND end_s=?",
                         (target, note_id, side, seg["start_s"], seg["end_s"]))
        if old and old != target:
            moved += _follow(store, note_id, side, (seg["start_s"], seg["end_s"]), old, target)
        kinds = store.db.execute("SELECT kind FROM speaker_lines WHERE note_id=? AND side=? LIMIT 1",
                                 (note_id, side)).fetchone()
        if kinds:
            _save_voices(store, note_id, side, _lines_of(store, note_id, side, kinds["kind"]),
                         _embedder_for(kinds["kind"]))
        _touch(store, note_id)
    try:
        from . import people_memory
        people_memory.relearn(store, note_id)
    except Exception:  # noqa: BLE001
        pass
    out = for_page(store, note_id)
    out["moved"] = moved
    return out


def _follow(store, note_id: str, side: str, key: tuple, old: str, target: str) -> list[str]:
    """Lines of `old` that are clearly nearer the moved line's voice (the
    target's lines, the moved one counted heavily) than `old`'s own: they
    go to `target` too. Pinned lines and lines named by the person stay.
    Returns the segment ids moved. Call with _write held."""
    kinds = store.db.execute("SELECT kind FROM speaker_lines WHERE note_id=? AND side=? LIMIT 1",
                             (note_id, side)).fetchone()
    if not kinds:
        return []
    emb = _embedder_for(kinds["kind"])
    lines = _lines_of(store, note_id, side, kinds["kind"])
    if len(lines) < 3:
        return []
    table = rows(store, note_id)
    Z = diarize.meeting_scale(np.array([r["feats"] for r in lines]), getattr(emb, "usual_spread", None))
    w = np.array([min(max(r["end_s"] - r["start_s"], 0.5), 10.0) for r in lines])
    pins = _pins(store, note_id, side)
    owner = [_root(table, r["speaker"]) if r["speaker"] else "" for r in lines]
    here = [i for i, r in enumerate(lines) if (r["start_s"], r["end_s"]) == key]
    for _ in range(2):
        tgt = [i for i, o in enumerate(owner) if o == target]
        src = [i for i, o in enumerate(owner) if o == old and (lines[i]["start_s"], lines[i]["end_s"]) not in pins]
        if not tgt or len(src) < 2:
            break
        wt = w[tgt] * np.array([4.0 if i in here else 1.0 for i in tgt])
        ct = np.average(Z[tgt], axis=0, weights=wt)
        cs = np.average(Z[src], axis=0, weights=w[src])
        changed = False
        for i in src:
            dt, ds = float(((Z[i] - ct) ** 2).sum()), float(((Z[i] - cs) ** 2).sum())
            if dt < FOLLOW * ds:
                owner[i] = target
                changed = True
        if not changed:
            break
    out = []
    for i, r in enumerate(lines):
        if owner[i] == target and r["speaker"] and _root(table, r["speaker"]) == old:
            store.db.execute("UPDATE speaker_lines SET speaker=? WHERE note_id=? AND side=? AND start_s=? AND end_s=?",
                             (target, note_id, side, r["start_s"], r["end_s"]))
            for s in store.db.execute("SELECT id FROM segments WHERE note_id=? AND source=? AND start_s=? AND end_s=?",
                                      (note_id, side, r["start_s"], r["end_s"])).fetchall():
                store.db.execute("UPDATE segments SET speaker=? WHERE id=?", (target, s["id"]))
                out.append(s["id"])
    return out


# ── what the notes' writer is told ──────────────────────────────────────────

def for_writer(store, note_id: str, segments: list[dict]) -> list[dict]:
    """The lines as the notes' writer should read them: a speaker with an
    open suggestion (from the voice or the calendar) reads "Speaker 2
    (maybe Sarah)", so the notes can say the name is a guess. Names, Me and
    Them are as they are. Copies; never raises."""
    out = [dict(s) for s in segments]
    try:
        table = rows(store, note_id)
        guess = {}
        for h in store.db.execute("SELECT id, name, why FROM speaker_hints WHERE note_id=? AND dismissed=0 "
                                  "AND why IN ('voice', 'calendar') ORDER BY rowid", (note_id,)):
            guess.setdefault(_root(table, h["id"]), h["name"])
        for s in out:
            sid = _root(table, s.get("speaker") or "") if s.get("speaker") else ""
            row = table.get(sid)
            if row and not row["name"] and not row["me"] and sid in guess:
                s["who"] = f"{label_of(table, sid, row['side'])} ({GUESS} {guess[sid]})"
    except Exception:  # noqa: BLE001
        pass
    return out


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


# The two ways a transcript shows a name plainly (SUGGEST_SYSTEM), checked in
# code too: the model was right to quote "Thanks Tom", wrong to say the voice
# saying it was Tom (8 Dec 2026). In _words() form: "I'm" is "i m".
_SELF_NAMING = (r"\b(?:i m|i am|im|this is|it s|its|my name is|my name s|call me)\s+{n}\b"
                r"|\b{n}\s+(?:here|speaking)\b")


def _who_said_name(segs, quote_words: str, name: str):
    """(index of the line in which the quote says the name, or None)."""
    first = name.split()[0]
    starts, plain = [], ""
    for i, s in enumerate(segs):
        if i:
            plain += " "
        starts.append(len(plain))
        plain += _words(s["text"])
    at = plain.find(quote_words)
    m = re.search(r"\b" + re.escape(first) + r"\b", quote_words)
    if at < 0 or not m:
        return None
    where = at + m.start()
    idx = None
    for i, start in enumerate(starts):
        if start <= where:
            idx = i
    return idx


def _name_fits_who_said_it(table: dict, segs, idx, sid: str, name: str) -> bool:
    """True when the line naming `name` shows `sid` is that person: `sid`
    names itself there ("Priya here"), or someone else names the person and
    `sid` is the next voice to speak. A voice saying "Thanks Tom" is talking
    to Tom, so it is not offered as Tom."""
    if idx is None:
        return False
    said_by = _root(table, segs[idx].get("speaker") or "")
    first = re.escape(_words(name).split()[0])
    if said_by == sid:
        return bool(re.search(_SELF_NAMING.format(n=first), _words(segs[idx]["text"])))
    for nxt in segs[idx + 1:]:
        who = _root(table, nxt.get("speaker") or "")
        if who == said_by and who:
            continue                                  # the same voice still talking
        return who == sid
    return False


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
    table = rows(store, note_id)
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
        idx = _who_said_name(segs, q, _words(name))
        if not _name_fits_who_said_it(table, segs, idx, sid, name):
            continue                                   # e.g. "Thanks Tom" from the voice offered as Tom
        seg_id = segs[idx]["id"]
        _hint(store, note_id, sid, name, "said", quote.strip(), seg_id)
        offered += 1
    return offered
