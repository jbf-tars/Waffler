"""People Waffler knows by voice: a name, the person's addresses, and voice
prints learned from the meetings where the person themselves named them.

What is kept (the meetings database, on this computer only)
-----------------------------------------------------------
  people_known       id, name, emails (a JSON list), me (the owner), times
  people_samples     one meeting's worth of a person's voice: the average
                     voiceprint of the speaker the person named in that
                     meeting (note id, speaker id, seconds heard), per kind
                     of voiceprint (voices.py: "spectral", or a trained
                     model's kind). Never audio: a voiceprint cannot be
                     turned back into speech.
  people_lookalikes  how alike another confirmed person's voice (or a voice
                     the person said "No" to) scored against this person:
                     the bar for naming this person rises above the highest.
  people_prints      a cache made from the two above: the person's print
                     (the samples' weighted average, with samples that
                     disagree with the rest left out), how far a meeting's
                     voice usually is from it, and the look-alike bar.
  speaker_people     which person a meeting's speaker is, and how Waffler
                     knows: "confirmed" (the person typed or ticked the
                     name) or "recognised" (the voice matched with
                     confidence; not yet confirmed).
  owner_samples      the owner's own voice from the microphone ("Me"), a
                     few lines a meeting, measured but not grouped.

Learning only from what the person confirmed
--------------------------------------------
A print is made ONLY from speakers the person named or whose suggested name
they ticked (`learn_from_name`). A name Waffler applied by itself teaches
nothing until the person confirms it. The owner's print comes from their
own microphone, which is theirs by definition (and is forgotten like any
other person's). Each confirmed meeting adds one sample; the print is the
samples' average, weighted by speech (capped), with samples far from the
others left out (`_rebuild`), so one wrongly named speaker cannot drag a
print away. Samples are kept for the last MAX_SAMPLES meetings.

Recognising (`recognise`, run when a meeting ends)
--------------------------------------------------
Each speaker without a name is scored against every known person's print
of the same kind (cosine), and the score is turned into odds with the
kind's calibration (CALIBRATION: a straight line from score to log-odds,
measured with scripts/eval_people.py). The calendar is a prior: people
invited to the meeting are likelier, people not invited much less likely.
"Someone not known" is always a possibility. Then, one person per speaker:

* odds of at least CONFIDENT (0.99 for a trained model), enough speech, the
  voice consistent, above the person's look-alike bar and clearly ahead of
  any other person: the name is applied, marked "recognised";
* odds of at least SUGGEST: only offered ("Speaker 2 may be Sarah");
* otherwise nothing: "Speaker 2" beats a wrong name.

The owner anchors this: a voice on the call side that sounds most like the
owner is never given someone else's name, and with several people at the
microphone the one who sounds like the owner is "Me".

With the built-in measurement (voices.SpectralEmbedder) the calibration
gives no confident names at all: measured, too many look-alikes score as
high as the same person (scripts/eval_people.py; docs/dev-notes/people.md).

Corrections
-----------
Renaming a speaker or moving a line teaches: the speaker's sample is
replaced, a wrongly recognised person's look-alike bar rises, the rest of
the meeting is looked at again with what was learned. Past meetings are
never changed by themselves: `past_matches` lists the speakers in earlier
meetings that sound like a person, for the person to accept one by one.

Forgetting (`forget`) removes the person, every sample, look-alike and
link, the voice measurements of the speakers they were in every meeting,
the older name-keyed prints (speakers.known_voices) and the suggestions of
their name. Names the person typed into a meeting stay: they are the
meeting's words, not a voice. Deleting a meeting deletes what was learned
from it (triggers), and the prints are made again from what is left.

Nothing here is synced. `export_rows` / `take_rows` are the shape a future
sync of people would take (prints only when the person turns that on);
they are not called by sync.py.
"""
from __future__ import annotations

import json
import math
import re
import uuid

import numpy as np

MAX_NAME = 60
MAX_EMAIL = 200
MAX_EMAILS = 10
MAX_SAMPLES = 40            # meetings a print is made from (the latest)
WEIGHT_CAP_S = 120.0        # a meeting's sample counts for at most this much speech
OUTLIER_MAD = 3.0           # a sample this many MADs below the others' median is left out ...
OUTLIER_MIN = 0.06          # ... (never closer than this in cosine) when there are 3 or more
OWNER_LINES_S = 120.0       # owner's microphone measured for at most this much speech a meeting
OWNER_MIN_S = 20.0          # ... and learned from only with at least this much
OWNER_KEEP = 0.75           # owner lines this alike to their own average are kept (the rest: others in the room)
MAX_PAST = 50

# How a score (cosine between a meeting's voice and a print) becomes odds:
# log-odds = slope * (score - centre), for one kind of voiceprint. `min_s`:
# least speech in this meeting to name a voice at all; `sample_min_s`: a
# person needs a sample at least this long before they are ever named by
# themselves; `guard`: how far above the person's look-alike bar a score must
# be; `consistency`: least average likeness of a voice's lines to their own
# centre (a group that mixes two people is never named); `confident` /
# `suggest`: odds (0..1) to apply / to offer a name, None for never;
# `same_meeting`: within one meeting (one call line), two voices at least
# this alike may be one person heard as two (offered, never joined);
# `floor`: the lowest score that may name anyone at all, however sure the
# odds (a calendar can make them very sure), None for none: for the voice
# model it is set above every other person's score measured on the dev sets,
# so a stranger who sounds like someone known is offered, never named.
CALIBRATION = {
    # Measured (scripts/eval_people.py calibrate, synthetic dev voices, 1,005
    # and 3,108 pairs of a meeting's voice against a print from other
    # meetings): the same person scored from -0.14 to 0.97 (median 0.63),
    # other people up to 0.985 (95th percentile 0.74, 0.90 on the many-voice
    # set). The line fitted to that is nearly flat (slope 2.7): across
    # meetings this measurement says almost nothing about who it is, so it
    # never names and never offers a name from another meeting.
    "spectral": {"centre": 0.30, "slope": 2.7, "min_s": 20.0, "sample_min_s": 20.0, "guard": 0.02,
                 "consistency": None, "confident": None, "suggest": None, "margin": 0.04,
                 "same_meeting": 0.95},
    # A trained speaker model (WeSpeaker ResNet34-LM). PROVISIONAL until it is
    # measured here (scripts/eval_people.py calibrate --embedder model): set
    # cautiously from what such models give (same person about 0.6 to 0.85,
    # different people about 0.0 to 0.35). A file `<model>.calibration.json`
    # beside the model replaces these numbers (voices.model_calibration).
    "model": {"centre": 0.45, "slope": 22.0, "min_s": 8.0, "sample_min_s": 8.0, "guard": 0.04,
              "consistency": 0.40, "confident": 0.99, "suggest": 0.60, "margin": 0.08,
              "same_meeting": 0.75, "floor": None},
}
PRIOR_INVITED = 3.0         # calendar: a person invited is this much likelier than one with no calendar
PRIOR_NOT_INVITED = 0.15    # ... and one not invited, when the meeting has invitations, this much
PRIOR_UNKNOWN = 1.0         # "someone not known" always weighs this much

SCHEMA = """
CREATE TABLE IF NOT EXISTS people_known (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  emails TEXT NOT NULL DEFAULT '[]',
  me INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS people_samples (
  person_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  note_id TEXT NOT NULL,
  speaker_id TEXT NOT NULL,
  vec TEXT NOT NULL,
  seconds REAL NOT NULL DEFAULT 0,
  added_at TEXT NOT NULL,
  PRIMARY KEY (person_id, kind, note_id, speaker_id)
);
CREATE TABLE IF NOT EXISTS people_lookalikes (
  person_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  note_id TEXT NOT NULL,
  speaker_id TEXT NOT NULL,
  score REAL NOT NULL,
  PRIMARY KEY (person_id, kind, note_id, speaker_id)
);
CREATE TABLE IF NOT EXISTS people_prints (
  person_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  vec TEXT NOT NULL,
  meetings INTEGER NOT NULL DEFAULT 0,
  seconds REAL NOT NULL DEFAULT 0,
  longest REAL NOT NULL DEFAULT 0,
  spread REAL NOT NULL DEFAULT 0,
  look_alike REAL NOT NULL DEFAULT -1,
  PRIMARY KEY (person_id, kind)
);
CREATE TABLE IF NOT EXISTS speaker_people (
  note_id TEXT NOT NULL,
  speaker_id TEXT NOT NULL,
  person_id TEXT NOT NULL,
  status TEXT NOT NULL,
  score REAL NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (note_id, speaker_id)
);
CREATE TABLE IF NOT EXISTS owner_samples (
  note_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  start_s REAL NOT NULL,
  end_s REAL NOT NULL,
  vec TEXT NOT NULL,
  PRIMARY KEY (note_id, kind, start_s, end_s)
);
CREATE TABLE IF NOT EXISTS people_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TRIGGER IF NOT EXISTS people_memory_on_delete AFTER UPDATE OF deleted ON notes
WHEN NEW.deleted = 1 BEGIN
  DELETE FROM people_prints WHERE person_id IN (SELECT person_id FROM people_samples WHERE note_id = NEW.id
                                                UNION SELECT person_id FROM people_lookalikes WHERE note_id = NEW.id);
  DELETE FROM people_samples WHERE note_id = NEW.id;
  DELETE FROM people_lookalikes WHERE note_id = NEW.id;
  DELETE FROM speaker_people WHERE note_id = NEW.id;
  DELETE FROM owner_samples WHERE note_id = NEW.id;
END;
CREATE TRIGGER IF NOT EXISTS people_memory_on_remove AFTER DELETE ON notes BEGIN
  DELETE FROM people_prints WHERE person_id IN (SELECT person_id FROM people_samples WHERE note_id = OLD.id
                                                UNION SELECT person_id FROM people_lookalikes WHERE note_id = OLD.id);
  DELETE FROM people_samples WHERE note_id = OLD.id;
  DELETE FROM people_lookalikes WHERE note_id = OLD.id;
  DELETE FROM speaker_people WHERE note_id = OLD.id;
  DELETE FROM owner_samples WHERE note_id = OLD.id;
END;
"""

# Learning and recognising voices: OFF unless the person turns it on
# (Settings, "Recognise people by voice"; the owner's choice, 10 Dec 2026).
# Voiceprints of other people count as biometric data in some places
# (security review S2-10), so nothing is learned without that yes.
SETTING = "recognise_voices"


def ensure(store) -> None:
    if getattr(store, "_people_memory_ready", False):
        return
    with store._write:
        store.db.executescript(SCHEMA)
    store._people_memory_ready = True
    _take_old_names(store)


def enabled(store, settings: dict | None = None) -> bool:
    """True only when the person turned recognising on (off by default; when
    in doubt, off). `settings` without the switch: the store's is read."""
    try:
        if settings is None or SETTING not in settings:
            settings = store.settings()
        return settings.get(SETTING, False) is True
    except Exception:  # noqa: BLE001
        return False


def _now() -> str:
    from .store import now_iso
    return now_iso()


def _new_id() -> str:
    return uuid.uuid4().hex


def clean_name(name) -> str:
    if not isinstance(name, str):
        return ""
    name = "".join(c for c in name if c.isprintable())
    return " ".join(name.split())[:MAX_NAME]


def _norm(name: str) -> str:
    return " ".join(str(name or "").split()).casefold()


def clean_email(email) -> str:
    if not isinstance(email, str):
        return ""
    email = email.strip().lower()[:MAX_EMAIL]
    return email if re.fullmatch(r"[^@\s]+@[^@\s]+", email) else ""


def _dumps(v) -> str:
    return json.dumps([round(float(x), 5) for x in np.asarray(v).reshape(-1)])


def _vec(text):
    try:
        v = np.asarray(json.loads(text), dtype=np.float64)
        return v if v.ndim == 1 and len(v) and np.all(np.isfinite(v)) else None
    except (ValueError, TypeError):
        return None


def _unit(v):
    v = np.asarray(v, dtype=np.float64)
    n = float(np.linalg.norm(v))
    return v / n if n > 0 else v


def _cos(a, b) -> float:
    a, b = np.asarray(a, dtype=np.float64), np.asarray(b, dtype=np.float64)
    if a.shape != b.shape:
        return -1.0
    na, nb = float(np.linalg.norm(a)), float(np.linalg.norm(b))
    return float(a @ b / (na * nb)) if na and nb else -1.0


def calibration(kind: str) -> dict:
    """The numbers for one kind of voiceprint (see CALIBRATION). The pinned
    voice model's are the ones measured for it (voices.model_calibration,
    shipped with the app); should they be missing, that model names and
    offers no one (a broken copy of the app must never guess)."""
    if kind in CALIBRATION:
        return CALIBRATION[kind]
    if str(kind).startswith("model"):
        try:
            from . import voices
            own = voices.model_calibration(kind)
            pinned = kind == voices.pinned_kind()
        except Exception:  # noqa: BLE001
            own, pinned = None, True
        if own is None and pinned:
            return {**CALIBRATION["model"], "confident": None, "suggest": None}
        return {**CALIBRATION["model"], **(own or {})}
    return {**CALIBRATION["spectral"], "confident": None, "suggest": 2.0}   # unknown: never


def _bar(cal: dict, key: str) -> float:
    """A bar of the calibration; None (never) is higher than any chance."""
    v = cal.get(key)
    return float("inf") if v is None else float(v)


def _floor(cal: dict) -> float:
    """The lowest score that may name anyone (`floor`); none: any."""
    v = cal.get("floor")
    return -1.0 if v is None else float(v)


def odds(score: float, kind: str) -> float:
    """The likelihood ratio a score gives: same person against not."""
    cal = calibration(kind)
    return math.exp(max(-50.0, min(50.0, cal["slope"] * (score - cal["centre"]))))


# ── people ──────────────────────────────────────────────────────────────────

def _person_row(r) -> dict:
    try:
        emails = [e for e in json.loads(r["emails"]) if isinstance(e, str)]
    except (ValueError, TypeError):
        emails = []
    return {"id": r["id"], "name": r["name"], "emails": emails, "me": bool(r["me"]),
            "created_at": r["created_at"], "updated_at": r["updated_at"]}


def get(store, person_id: str) -> dict | None:
    ensure(store)
    r = store.db.execute("SELECT * FROM people_known WHERE id=?", (str(person_id or ""),)).fetchone()
    return _person_row(r) if r else None


def everyone(store) -> list[dict]:
    """The people list: [{id, name, emails, me, voice, meetings, seconds,
    recognised, last_heard}], the owner first, then by name. No voiceprints."""
    ensure(store)
    stats = {r["person_id"]: dict(r) for r in store.db.execute(
        "SELECT person_id, COUNT(DISTINCT note_id) AS meetings, SUM(seconds) AS seconds, MAX(added_at) AS last "
        "FROM people_samples GROUP BY person_id")}
    recog = {r["person_id"]: r["c"] for r in store.db.execute(
        "SELECT sp.person_id, COUNT(*) AS c FROM speaker_people sp JOIN notes n ON n.id = sp.note_id "
        "AND n.deleted = 0 WHERE sp.status='recognised' GROUP BY sp.person_id")}
    named = {r["person_id"]: r["c"] for r in store.db.execute(
        "SELECT sp.person_id, COUNT(DISTINCT sp.note_id) AS c FROM speaker_people sp JOIN notes n "
        "ON n.id = sp.note_id AND n.deleted = 0 GROUP BY sp.person_id")}
    out = []
    for r in store.db.execute("SELECT * FROM people_known"):
        p = _person_row(r)
        s = stats.get(p["id"], {})
        p.update({"voice": bool(s.get("meetings")), "meetings": int(named.get(p["id"], 0)),
                  "voice_meetings": int(s.get("meetings") or 0), "seconds": round(float(s.get("seconds") or 0.0), 1),
                  "recognised": int(recog.get(p["id"], 0)), "last_heard": s.get("last") or ""})
        out.append(p)
    return sorted(out, key=lambda p: (not p["me"], p["name"].casefold(), p["id"]))


def find(store, name: str = "", email: str = "") -> str | None:
    """A person by address, else by exact name (any case)."""
    ensure(store)
    email, key = clean_email(email), _norm(clean_name(name))
    rows = store.db.execute("SELECT * FROM people_known").fetchall()
    if email:
        for r in rows:
            if email in _person_row(r)["emails"]:
                return r["id"]
    if key:
        for r in sorted(rows, key=lambda r: r["created_at"]):
            if _norm(r["name"]) == key:
                return r["id"]
    return None


def create(store, name: str, emails=(), me: bool = False) -> str:
    ensure(store)
    name = clean_name(name)
    if not name:
        raise ValueError("A person needs a name.")
    emails = list(dict.fromkeys(e for e in (clean_email(x) for x in emails or ()) if e))[:MAX_EMAILS]
    pid, ts = _new_id(), _now()
    with store._write:
        store.db.execute("INSERT INTO people_known(id, name, emails, me, created_at, updated_at) VALUES(?,?,?,?,?,?)",
                         (pid, name, json.dumps(emails), 1 if me else 0, ts, ts))
    return pid


def _add_emails(store, pid: str, emails) -> None:
    p = get(store, pid)
    if not p:
        return
    have = list(p["emails"])
    for e in emails or ():
        e = clean_email(e)
        if e and e not in have and len(have) < MAX_EMAILS:
            have.append(e)
    if have != p["emails"]:
        with store._write:
            store.db.execute("UPDATE people_known SET emails=?, updated_at=? WHERE id=?",
                             (json.dumps(have), _now(), pid))


def update(store, person_id: str, name=None, emails=None) -> dict:
    """Rename a person or set their addresses. Meetings already written keep
    the names they have (a meeting is never rewritten by itself); the new
    name is used from now on. Raises KeyError for no such person."""
    p = get(store, person_id)
    if not p:
        raise KeyError(person_id)
    fields = {}
    if name is not None:
        name = clean_name(name)
        if not name:
            raise ValueError("A person needs a name.")
        fields["name"] = name
    if emails is not None:
        fields["emails"] = json.dumps(list(dict.fromkeys(
            e for e in (clean_email(x) for x in (emails if isinstance(emails, (list, tuple)) else [])) if e))[:MAX_EMAILS])
    if fields:
        with store._write:
            store.db.execute(f"UPDATE people_known SET {', '.join(k + '=?' for k in fields)}, updated_at=? WHERE id=?",
                             (*fields.values(), _now(), p["id"]))
    return get(store, p["id"])


def merge(store, person_id: str, into: str) -> dict:
    """Two entries are one person: everything of `person_id` goes to `into`
    (samples, look-alikes, links, addresses) and `person_id` is gone."""
    a, b = get(store, person_id), get(store, into)
    if not a or not b:
        raise KeyError(person_id if not a else into)
    if a["id"] == b["id"]:
        return b
    with store._write:
        for table in ("people_samples", "people_lookalikes"):
            store.db.execute(f"UPDATE OR IGNORE {table} SET person_id=? WHERE person_id=?", (b["id"], a["id"]))
            store.db.execute(f"DELETE FROM {table} WHERE person_id=?", (a["id"],))
        # a look-alike of one by the other is the same person after all
        store.db.execute("DELETE FROM people_lookalikes WHERE person_id=? AND (note_id, speaker_id) IN "
                         "(SELECT note_id, speaker_id FROM people_samples WHERE person_id=?)", (b["id"], b["id"]))
        store.db.execute("UPDATE speaker_people SET person_id=?, updated_at=? WHERE person_id=?",
                         (b["id"], _now(), a["id"]))
        store.db.execute("DELETE FROM people_prints WHERE person_id IN (?, ?)", (a["id"], b["id"]))
        store.db.execute("DELETE FROM people_known WHERE id=?", (a["id"],))
        if a["me"] and not b["me"]:
            store.db.execute("UPDATE people_known SET me=1 WHERE id=?", (b["id"],))
    _add_emails(store, b["id"], a["emails"])
    return get(store, b["id"])


def forget(store, person_id: str) -> bool:
    """Forget a person: see the top of this file. False for no such person."""
    p = get(store, person_id)
    if not p:
        return False
    from . import speakers
    speakers.ensure(store)
    names = {_norm(p["name"])}
    with store._write:
        linked = store.db.execute("SELECT note_id, speaker_id, status FROM speaker_people WHERE person_id=?",
                                  (p["id"],)).fetchall()
        names |= {_norm(r["name"]) for r in store.db.execute(
            "SELECT ns.name FROM speaker_people sp JOIN note_speakers ns ON ns.note_id = sp.note_id "
            "AND ns.id = sp.speaker_id WHERE sp.person_id=? AND sp.status='confirmed'", (p["id"],))}
        # the voice measured in each meeting goes with the person: the speakers
        # linked to them, and the speakers their prints were learned from (the
        # owner's "Me" in a room split into voices is learned from with no link:
        # security review, 11 Dec 2026)
        heard = {(r["note_id"], r["speaker_id"]) for r in linked} | {
            (r["note_id"], r["speaker_id"]) for r in store.db.execute(
                "SELECT DISTINCT note_id, speaker_id FROM people_samples WHERE person_id=?", (p["id"],))}
        for note_id, sid in sorted(heard):
            ids = _speaker_family(store, note_id, sid)
            marks = ",".join("?" * len(ids))
            store.db.execute(f"DELETE FROM speaker_voices WHERE note_id=? AND id IN ({marks})", (note_id, *ids))
            store.db.execute(f"DELETE FROM speaker_lines WHERE note_id=? AND speaker IN ({marks})", (note_id, *ids))
        for r in linked:
            note_id, sid = r["note_id"], r["speaker_id"]
            if r["status"] == "recognised":
                # a name Waffler gave by itself, from the voice being forgotten: taken off
                store.db.execute("UPDATE note_speakers SET name='', updated_at=? WHERE note_id=? AND id=?",
                                 (_now(), note_id, sid))
                store.db.execute("UPDATE notes SET updated_at=? WHERE id=?", (store._touched(note_id), note_id))
        for table in ("people_samples", "people_lookalikes", "people_prints"):
            store.db.execute(f"DELETE FROM {table} WHERE person_id=?", (p["id"],))
        store.db.execute("DELETE FROM speaker_people WHERE person_id=?", (p["id"],))
        if p["me"]:
            store.db.execute("DELETE FROM owner_samples")
        for r in store.db.execute("SELECT note_id, id, name FROM known_voices").fetchall():
            if _norm(r["name"]) in names:
                store.db.execute("DELETE FROM known_voices WHERE note_id=? AND id=?", (r["note_id"], r["id"]))
        for r in store.db.execute("SELECT note_id, id, name FROM speaker_hints WHERE why='voice'").fetchall():
            if _norm(r["name"]) in names:
                store.db.execute("DELETE FROM speaker_hints WHERE note_id=? AND id=? AND name=?",
                                 (r["note_id"], r["id"], r["name"]))
        store.db.execute("DELETE FROM people_known WHERE id=?", (p["id"],))
    try:
        store._settle()                          # written through to the database file ...
        store._empty_log()                       # ... and the earlier copies not left in the write-ahead log
    except Exception:  # noqa: BLE001
        pass
    return True


def _speaker_family(store, note_id: str, sid: str) -> list[str]:
    """A speaker and every speaker joined into it."""
    rows = {r["id"]: r["merged_into"] for r in store.db.execute(
        "SELECT id, merged_into FROM note_speakers WHERE note_id=?", (note_id,))}

    def root(x):
        seen = set()
        while rows.get(x) and x not in seen:
            seen.add(x)
            x = rows[x]
        return x
    top = root(sid)
    return sorted({k for k in rows if root(k) == top} | {sid})


def owner(store) -> str | None:
    ensure(store)
    r = store.db.execute("SELECT id FROM people_known WHERE me=1 ORDER BY created_at LIMIT 1").fetchone()
    return r["id"] if r else None


def _invited(store, note_id: str) -> list[dict]:
    try:
        from . import people
        return people.people(store, note_id)
    except Exception:  # noqa: BLE001
        return []


def person_for_name(store, note_id: str, name: str, create_missing: bool = True) -> str | None:
    """The person a name given in a meeting means: by the address of the
    invited person with that name (or first name, when only one invited
    person has it), else by exact name. Made when there is none."""
    name = clean_name(name)
    if not name:
        return None
    key = _norm(name)
    invited = [p for p in _invited(store, note_id) if not p["me"]]
    match = [p for p in invited if _norm(p["name"]) == key]
    if not match:
        first = [p for p in invited if p["name"] and _norm(p["name"]).split()[0] == key]
        match = first if len(first) == 1 else []
    email = match[0]["email"] if match else ""
    pid = find(store, name, email) or (find(store, match[0]["name"], "") if match else None)
    if pid:
        if email:
            _add_emails(store, pid, [email])
        return pid
    if not create_missing:
        return None
    return create(store, name, [email] if email else [])


# ── voice samples and prints ────────────────────────────────────────────────

def _rebuild(store, pid: str, kind: str) -> dict | None:
    """The person's print of one kind, from their samples. Call with _write held."""
    rows = store.db.execute(
        "SELECT note_id, speaker_id, vec, seconds, added_at FROM people_samples WHERE person_id=? AND kind=? "
        "ORDER BY added_at DESC, note_id", (pid, kind)).fetchall()
    store.db.execute("DELETE FROM people_prints WHERE person_id=? AND kind=?", (pid, kind))
    if len(rows) > MAX_SAMPLES:
        for r in rows[MAX_SAMPLES:]:
            store.db.execute("DELETE FROM people_samples WHERE person_id=? AND kind=? AND note_id=? AND speaker_id=?",
                             (pid, kind, r["note_id"], r["speaker_id"]))
        rows = rows[:MAX_SAMPLES]
    vecs, secs = [], []
    for r in rows:
        v = _vec(r["vec"])
        if v is not None:
            vecs.append(_unit(v))
            secs.append(float(r["seconds"]))
    look = store.db.execute("SELECT MAX(score) AS s FROM people_lookalikes WHERE person_id=? AND kind=?",
                            (pid, kind)).fetchone()["s"]
    if not vecs:
        return None
    dims = {len(v) for v in vecs}
    if len(dims) > 1:                                  # a print of another size: the latest size wins
        d = len(vecs[0])
        keep = [i for i, v in enumerate(vecs) if len(v) == d]
        vecs, secs = [vecs[i] for i in keep], [secs[i] for i in keep]
    V, w = np.array(vecs), np.minimum(np.maximum(np.array(secs), 1.0), WEIGHT_CAP_S)
    keep = np.ones(len(V), dtype=bool)
    c = _unit((V * w[:, None]).sum(0))
    for _ in range(3):
        sims = V @ c
        if keep.sum() >= 3:
            med = float(np.median(sims[keep]))
            mad = float(np.median(np.abs(sims[keep] - med)))
            new = sims >= med - max(OUTLIER_MAD * mad, OUTLIER_MIN)
            if new.sum() >= max(2, (keep.sum() + 1) // 2):
                keep = new
        c = _unit((V[keep] * w[keep, None]).sum(0))
    sims = V @ c
    spread = float(np.median(1.0 - sims[keep])) if keep.sum() >= 2 else 0.0
    row = {"vec": c, "meetings": int(keep.sum()), "seconds": float(np.array(secs)[keep].sum()),
           "longest": float(np.array(secs)[keep].max()), "spread": spread,
           "look_alike": float(look) if look is not None else -1.0}
    store.db.execute("INSERT OR REPLACE INTO people_prints(person_id, kind, vec, meetings, seconds, longest, spread, "
                     "look_alike) VALUES(?,?,?,?,?,?,?,?)",
                     (pid, kind, _dumps(c), row["meetings"], row["seconds"], row["longest"], spread, row["look_alike"]))
    return row


def print_of(store, pid: str, kind: str) -> dict | None:
    """{vec, meetings, seconds, longest, spread, look_alike} or None."""
    ensure(store)
    r = store.db.execute("SELECT * FROM people_prints WHERE person_id=? AND kind=?", (pid, kind)).fetchone()
    if r:
        v = _vec(r["vec"])
        if v is not None:
            return {"vec": v, "meetings": r["meetings"], "seconds": r["seconds"], "longest": r["longest"],
                    "spread": r["spread"], "look_alike": r["look_alike"]}
    if not store.db.execute("SELECT 1 FROM people_samples WHERE person_id=? AND kind=? LIMIT 1", (pid, kind)).fetchone():
        return None
    with store._write:
        return _rebuild(store, pid, kind)


def add_sample(store, pid: str, kind: str, note_id: str, speaker_id: str, vec, seconds: float) -> None:
    """One meeting's sample of a person's voice (replacing that speaker's
    sample in that meeting, if any). The print is made again."""
    v = _unit(np.asarray(vec, dtype=np.float64))
    if not len(v) or not np.all(np.isfinite(v)) or not float(np.linalg.norm(v)):
        return
    with store._write:
        if not store.db.execute("SELECT 1 FROM notes WHERE id=? AND deleted=0", (note_id,)).fetchone():
            return
        store.db.execute("DELETE FROM people_samples WHERE note_id=? AND speaker_id=? AND kind=?",
                         (note_id, speaker_id, kind))
        store.db.execute("INSERT INTO people_samples(person_id, kind, note_id, speaker_id, vec, seconds, added_at) "
                         "VALUES(?,?,?,?,?,?,?)", (pid, kind, note_id, speaker_id, _dumps(v), float(seconds), _now()))
        # this voice is this person: not a look-alike of them
        store.db.execute("DELETE FROM people_lookalikes WHERE person_id=? AND note_id=? AND speaker_id=?",
                         (pid, note_id, speaker_id))
        _rebuild(store, pid, kind)


def note_look_alike(store, pid: str, kind: str, note_id: str, speaker_id: str, score: float) -> None:
    """Another person's voice (or one the person said is not them) scored
    `score` against this person: their bar rises above it."""
    with store._write:
        if not store.db.execute("SELECT 1 FROM notes WHERE id=? AND deleted=0", (note_id,)).fetchone():
            return
        store.db.execute("INSERT OR REPLACE INTO people_lookalikes(person_id, kind, note_id, speaker_id, score) "
                         "VALUES(?,?,?,?,?)", (pid, kind, note_id, speaker_id, float(score)))
        _rebuild(store, pid, kind)


def _drop_samples(store, note_id: str, speaker_ids) -> set:
    """Samples taken from these speakers of a meeting go; the prints they
    were in are made again. Returns the people affected. Call with _write held."""
    ids = list(speaker_ids)
    if not ids:
        return set()
    marks = ",".join("?" * len(ids))
    hit = {(r["person_id"], r["kind"]) for r in store.db.execute(
        f"SELECT person_id, kind FROM people_samples WHERE note_id=? AND speaker_id IN ({marks})", (note_id, *ids))}
    store.db.execute(f"DELETE FROM people_samples WHERE note_id=? AND speaker_id IN ({marks})", (note_id, *ids))
    for pid, kind in hit:
        _rebuild(store, pid, kind)
    return {pid for pid, _ in hit}


# ── a meeting's voices ──────────────────────────────────────────────────────

def _kind_of(store, note_id: str, side: str | None = None) -> str:
    args = (note_id,) if side is None else (note_id, side)
    r = store.db.execute("SELECT kind, COUNT(*) AS c FROM speaker_lines WHERE note_id=?"
                         + ("" if side is None else " AND side=?") + " GROUP BY kind ORDER BY c DESC, kind LIMIT 1",
                         args).fetchone()
    return r["kind"] if r else ""


def voices_of(store, note_id: str, side: str | None = None) -> dict:
    """{root speaker id: {"vec", "seconds", "side", "kind", "consistency",
    "lines"}}: each speaker's voice in this meeting, from its lines' kept
    measurements (speakers.speaker_lines), on the cross-meeting scale."""
    from . import speakers, voices
    speakers.ensure(store)
    table = speakers.rows(store, note_id)
    out: dict[str, dict] = {}
    for sd in (("system", "mic") if side is None else (side,)):
        kind = _kind_of(store, note_id, sd)
        if not kind:
            continue
        emb = voices.SpectralEmbedder() if kind == voices.SpectralEmbedder.name else voices.Embedder()
        acc: dict[str, list] = {}
        for r in store.db.execute("SELECT start_s, end_s, feats, speaker FROM speaker_lines WHERE note_id=? AND "
                                  "side=? AND kind=? AND speaker<>''", (note_id, sd, kind)):
            f = _vec(r["feats"])
            p = emb.print_of(f) if f is not None else None
            if p is None:
                continue
            root = speakers._root(table, r["speaker"])
            dur = max(0.0, float(r["end_s"]) - float(r["start_s"]))
            acc.setdefault(root, []).append((np.asarray(p, dtype=np.float64), dur))
        for sid, items in acc.items():
            P = np.array([p for p, _ in items])
            w = np.array([min(max(d, 0.5), 10.0) for _, d in items])
            c = _unit((P * w[:, None]).sum(0))
            cons = float(np.average(P @ c, weights=w))
            out[sid] = {"vec": c, "seconds": float(sum(d for _, d in items)), "side": sd, "kind": kind,
                        "consistency": cons, "lines": len(items)}
    return out


def links(store, note_id: str) -> dict:
    """{speaker id: {"person_id", "status", "score", "name"}} for a meeting."""
    ensure(store)
    return {r["speaker_id"]: {"person_id": r["person_id"], "status": r["status"], "score": r["score"],
                              "name": r["name"] or ""}
            for r in store.db.execute(
                "SELECT sp.speaker_id, sp.person_id, sp.status, sp.score, pk.name FROM speaker_people sp "
                "LEFT JOIN people_known pk ON pk.id = sp.person_id WHERE sp.note_id=?", (note_id,))}


def _link(store, note_id: str, sid: str, pid: str, status: str, score: float = 0.0) -> None:
    store.db.execute("INSERT OR REPLACE INTO speaker_people(note_id, speaker_id, person_id, status, score, updated_at) "
                     "VALUES(?,?,?,?,?,?)", (note_id, sid, pid, status, float(score), _now()))


def _unlink(store, note_id: str, sid: str) -> None:
    store.db.execute("DELETE FROM speaker_people WHERE note_id=? AND speaker_id=?", (note_id, sid))


# ── learning from names ─────────────────────────────────────────────────────

def learn_from_name(store, note_id: str, speaker_id: str, name: str, old_ids=()) -> str | None:
    """The person named a speaker (or ticked a suggested name). The speaker
    is linked to that person (made if new), its voice becomes the person's
    sample from this meeting, and every other person known by voice learns
    how alike this voice is to them. A speaker that was linked to someone
    else (a wrong recognition) raises that person's look-alike bar. `old_ids`:
    speakers joined into this one by the naming. "" takes the name (and the
    sample) off. Returns the person id, or None. Never raises."""
    try:
        if not enabled(store):
            return None
        return _learn(store, note_id, speaker_id, clean_name(name), list(old_ids))
    except Exception:  # noqa: BLE001
        return None


def _learn(store, note_id, sid, name, old_ids):
    ensure(store)
    before = links(store, note_id)
    family = sorted({sid, *old_ids})
    vs = voices_of(store, note_id)
    voice = vs.get(sid)
    with store._write:
        was = [before[k] for k in family if k in before]
        for k in family:
            _unlink(store, note_id, k)
        _drop_samples(store, note_id, family)
        pid = person_for_name(store, note_id, name) if name else None
        if voice is not None:
            for w in was:                       # it was someone else's name: a look-alike of them
                if w["person_id"] != pid:
                    pr = print_of(store, w["person_id"], voice["kind"])
                    if pr is not None and len(pr["vec"]) == len(voice["vec"]):
                        note_look_alike(store, w["person_id"], voice["kind"], note_id, sid, _cos(voice["vec"], pr["vec"]))
        if not pid:
            return None
        _link(store, note_id, sid, pid, "confirmed", 1.0)
        if voice is None:
            return pid
        add_sample(store, pid, voice["kind"], note_id, sid, voice["vec"], voice["seconds"])
        # every other person known by voice: how alike this voice is to them
        for r in store.db.execute("SELECT DISTINCT person_id FROM people_samples WHERE kind=? AND person_id<>?",
                                  (voice["kind"], pid)).fetchall():
            pr = print_of(store, r["person_id"], voice["kind"])
            if pr is not None and len(pr["vec"]) == len(voice["vec"]):
                note_look_alike(store, r["person_id"], voice["kind"], note_id, sid, _cos(voice["vec"], pr["vec"]))
        # ... and this person, against the other confirmed voices of this meeting
        mine = print_of(store, pid, voice["kind"])
        for other, w in links(store, note_id).items():
            if other in family or w["person_id"] == pid or w["status"] != "confirmed" or other not in vs:
                continue
            if mine is not None and vs[other]["kind"] == voice["kind"]:
                note_look_alike(store, pid, voice["kind"], note_id, other, _cos(vs[other]["vec"], mine["vec"]))
    _offer_again(store, note_id, pid, sid)
    return pid


def _offer_again(store, note_id: str, pid: str, named_sid: str) -> None:
    """After a name is given: another unnamed speaker of the same meeting
    whose voice is very like the named one's here (the same call line, so a
    fairer comparison than with prints from other meetings) is offered the
    name too: one person heard as two voices; taking it joins the two."""
    from . import speakers
    p = get(store, pid)
    vs = voices_of(store, note_id)
    mine = vs.get(named_sid)
    if not p or mine is None:
        return
    table = speakers.rows(store, note_id)
    cal = calibration(mine["kind"])
    bar = cal.get("same_meeting")
    if bar is None:
        return
    best = max(((_cos(v["vec"], mine["vec"]), sid) for sid, v in vs.items()
                if sid != named_sid and v["kind"] == mine["kind"] and v["side"] == mine["side"]), default=None)
    for sid, v in vs.items():
        row = table.get(sid)
        if sid == named_sid or not row or row["name"] or row["merged_into"] or row["me"] \
                or v["kind"] != mine["kind"] or v["side"] != mine["side"]:
            continue
        s = _cos(v["vec"], mine["vec"])
        if s >= bar and best and best[1] == sid:           # only the one most like it
            speakers._hint(store, note_id, sid, p["name"], "voice", f"Sounds like {p['name']}, named in this meeting.")


def said_no(store, note_id: str, speaker_id: str, name: str) -> None:
    """The person said a speaker is not `name` (dismissed the suggestion):
    that person's look-alike bar rises above this voice's score. Never raises."""
    try:
        if not enabled(store):
            return
        pid = find(store, name)
        voice = voices_of(store, note_id).get(speaker_id)
        if not pid or voice is None:
            return
        pr = print_of(store, pid, voice["kind"])
        if pr is not None:
            note_look_alike(store, pid, voice["kind"], note_id, speaker_id, _cos(voice["vec"], pr["vec"]))
    except Exception:  # noqa: BLE001
        pass


def relearn(store, note_id: str) -> None:
    """A meeting's lines moved between speakers: each confirmed speaker's
    sample is taken again from the lines it has now. Only while recognising
    is on, as all learning (security review, 11 Dec 2026: it ran with it off
    too, and stored new samples). Never raises."""
    try:
        if not enabled(store):
            return
        ensure(store)
        vs = voices_of(store, note_id)
        with store._write:
            for sid, w in links(store, note_id).items():
                if w["status"] != "confirmed":
                    continue
                if sid in vs:
                    add_sample(store, w["person_id"], vs[sid]["kind"], note_id, sid, vs[sid]["vec"], vs[sid]["seconds"])
                else:
                    _drop_samples(store, note_id, [sid])
    except Exception:  # noqa: BLE001
        pass


# ── the owner's own voice ───────────────────────────────────────────────────

def owner_seconds(store, note_id: str) -> float:
    ensure(store)
    r = store.db.execute("SELECT SUM(end_s - start_s) AS s FROM owner_samples WHERE note_id=?", (note_id,)).fetchone()
    return float(r["s"] or 0.0)


def add_owner_lines(store, note_id: str, kind: str, lines) -> None:
    """Microphone lines measured for the owner's print: [(start_s, end_s,
    voiceprint)], up to OWNER_LINES_S of speech a meeting. Call with or
    without _write held. Never raises."""
    try:
        ensure(store)
        left = OWNER_LINES_S - owner_seconds(store, note_id)
        with store._write:
            for a, b, v in lines:
                if left <= 0:
                    break
                if v is None:
                    continue
                store.db.execute("INSERT OR REPLACE INTO owner_samples(note_id, kind, start_s, end_s, vec) "
                                 "VALUES(?,?,?,?,?)", (note_id, kind, float(a), float(b), _dumps(_unit(v))))
                left -= float(b) - float(a)
    except Exception:  # noqa: BLE001
        pass


def _owner_voice(store, note_id: str) -> dict | None:
    """The owner's voice in this meeting: the "Me" speaker when the
    microphone was split into voices, else the microphone lines measured
    for it (other voices in the room left out: lines unlike the rest)."""
    from . import speakers
    vs = voices_of(store, note_id, "mic")
    table = speakers.rows(store, note_id)
    me = [k for k, r in table.items() if r["side"] == "mic" and r["me"] and not r["merged_into"] and k in vs]
    if me:
        v = vs[me[0]]
        total = sum(x["seconds"] for x in vs.values()) or 1.0
        if v["seconds"] >= OWNER_MIN_S and v["seconds"] / total >= 0.6:
            return {**v, "speaker_id": me[0]}
        return None
    rows = store.db.execute("SELECT kind, start_s, end_s, vec FROM owner_samples WHERE note_id=?", (note_id,)).fetchall()
    if not rows:
        return None
    kind = max({r["kind"] for r in rows}, key=lambda k: sum(1 for r in rows if r["kind"] == k))
    items = [(_vec(r["vec"]), float(r["end_s"]) - float(r["start_s"])) for r in rows if r["kind"] == kind]
    items = [(v, d) for v, d in items if v is not None]
    if not items or len({len(v) for v, _ in items}) > 1:
        return None
    P = np.array([_unit(v) for v, _ in items])
    w = np.array([min(max(d, 0.5), 10.0) for _, d in items])
    c = _unit((P * w[:, None]).sum(0))
    for _ in range(2):
        sims = P @ c
        keep = sims >= min(OWNER_KEEP, float(np.median(sims)) - 0.05)
        if keep.sum() == 0:
            return None
        c = _unit((P[keep] * w[keep, None]).sum(0))
    secs = float(sum(d for (_, d), k in zip(items, keep) if k))
    if secs < OWNER_MIN_S or keep.mean() < 0.6:
        return None
    return {"vec": c, "seconds": secs, "kind": kind, "side": "mic", "speaker_id": "mic"}


def learn_owner(store, note_id: str) -> None:
    """The owner's print learns from this meeting's microphone. Never raises."""
    try:
        if not enabled(store):
            return
        ensure(store)
        v = _owner_voice(store, note_id)
        if v is None:
            return
        pid = owner(store)
        if not pid:
            me = next((p for p in _invited(store, note_id) if p["me"] and p["name"]), None)
            pid = create(store, me["name"] if me else "Me", [me["email"]] if me and me["email"] else [], me=True)
        add_sample(store, pid, v["kind"], note_id, v["speaker_id"], v["vec"], v["seconds"])
    except Exception:  # noqa: BLE001
        pass


def pick_me(store, note_id: str, mic_ids: list[str]) -> str | None:
    """With several voices at the microphone: the one that sounds like the
    owner, when one clearly does. Never raises."""
    try:
        pid = owner(store)
        if not pid or len(mic_ids) < 2:
            return None
        vs = voices_of(store, note_id, "mic")
        scored = []
        for sid in mic_ids:
            v = vs.get(sid)
            pr = print_of(store, pid, v["kind"]) if v else None
            if v is None or pr is None or len(pr["vec"]) != len(v["vec"]):
                continue
            scored.append((_cos(v["vec"], pr["vec"]), sid, v))
        if not scored:
            return None
        scored.sort(reverse=True)
        s, sid, v = scored[0]
        runner = scored[1][0] if len(scored) > 1 else -1.0
        cal = calibration(v["kind"])
        lr = odds(s, v["kind"])
        if lr / (lr + PRIOR_UNKNOWN) >= _bar(cal, "suggest") and s - runner >= cal["margin"]:
            return sid
        return None
    except Exception:  # noqa: BLE001
        return None


# ── recognising ─────────────────────────────────────────────────────────────

def _priors(store, note_id: str, people_ids: list[str]) -> dict:
    """{person id: prior weight} from the meeting's invitations."""
    invited = [p for p in _invited(store, note_id) if not p["me"]]
    if not invited:
        return {pid: 1.0 for pid in people_ids}
    emails = {p["email"].lower() for p in invited if p["email"]}
    names = {_norm(p["name"]) for p in invited if p["name"]}
    firsts = {}
    for p in invited:
        if p["name"]:
            firsts.setdefault(_norm(p["name"]).split()[0], []).append(p)
    out = {}
    for pid in people_ids:
        p = get(store, pid)
        if not p:
            continue
        hit = bool(set(p["emails"]) & emails) or _norm(p["name"]) in names \
            or len(firsts.get(_norm(p["name"]).split()[0] if p["name"] else "", [])) == 1 and len(_norm(p["name"]).split()) == 1
        out[pid] = PRIOR_INVITED if hit else PRIOR_NOT_INVITED
    return out


def score_voice(store, voice: dict, priors: dict | None = None, people_ids=None) -> list[dict]:
    """Every known person's score for one meeting voice, best first:
    [{"person_id", "score", "odds", "chance"}], where chance is the person's
    share of the odds against everyone known and "someone not known"."""
    kind = voice["kind"]
    rows = []
    ids = people_ids if people_ids is not None else [r["person_id"] for r in store.db.execute(
        "SELECT DISTINCT person_id FROM people_samples WHERE kind=?", (kind,))]
    for pid in ids:
        pr = print_of(store, pid, kind)
        if pr is None or len(pr["vec"]) != len(voice["vec"]):
            continue
        s = _cos(voice["vec"], pr["vec"])
        rows.append({"person_id": pid, "score": s, "odds": odds(s, kind) * (priors or {}).get(pid, 1.0),
                     "print": pr})
    total = PRIOR_UNKNOWN + sum(r["odds"] for r in rows)
    for r in rows:
        r["chance"] = r["odds"] / total
    return sorted(rows, key=lambda r: (-r["chance"], -r["score"], r["person_id"]))


def recognise(store, note_id: str) -> list[dict]:
    """Name the meeting's unnamed speakers whose voice is known (see the
    top of this file). Returns the decisions: [{"speaker_id", "person_id",
    "name", "action": "named"|"offered", "chance", "score"}]. Never raises."""
    try:
        if not enabled(store):
            return []
        ensure(store)
        return _recognise(store, note_id)
    except Exception:  # noqa: BLE001
        return []


def _recognise(store, note_id: str) -> list[dict]:
    from . import speakers
    table = speakers.rows(store, note_id)
    vs = voices_of(store, note_id)
    have = links(store, note_id)
    me_id = owner(store)
    taken = {w["person_id"] for k, w in have.items() if k in table and table[k]["name"]}
    said_not: dict[str, set] = {}                      # names the person already said a speaker is not
    for h in store.db.execute("SELECT id, name FROM speaker_hints WHERE note_id=? AND dismissed=1", (note_id,)):
        said_not.setdefault(speakers._root(table, h["id"]), set()).add(_norm(h["name"]))
    by_kind: dict[str, list] = {}
    left = {}
    for sid, v in vs.items():
        row = table.get(sid)
        if not row or row["merged_into"] or row["name"] or (row["me"] and v["side"] == "mic"):
            continue
        ids = by_kind.setdefault(v["kind"], [r["person_id"] for r in store.db.execute(
            "SELECT DISTINCT person_id FROM people_samples WHERE kind=?", (v["kind"],))])
        ids = [i for i in ids if _norm((get(store, i) or {}).get("name", "")) not in said_not.get(sid, set())]
        if ids:
            left[sid] = (v, ids, _priors(store, note_id, ids))
    # One person per speaker, the surest first; a person placed (or already
    # named in this meeting) is no longer a possibility for the others, whose
    # odds are worked out again without them. A person only offered stays a
    # possibility (an offer is not certain), but is offered once.
    used, offered, out = set(taken), set(), []
    with store._write:
        while left:
            best = None
            for sid, (v, ids, pri) in left.items():
                ranked = score_voice(store, v, pri, [i for i in ids if i not in used])
                if ranked and (best is None or (ranked[0]["chance"], ranked[0]["score"]) > best[:2]):
                    best = (ranked[0]["chance"], ranked[0]["score"], sid, v, ranked[0], ranked)
            if best is None:
                break
            chance, s, sid, v, r, ranked = best
            del left[sid]
            pid = r["person_id"]
            if pid == me_id:
                continue              # sounds like the owner: never someone else's name, and not "Me" on the call
            cal = calibration(v["kind"])
            others = [x for x in ranked if x["person_id"] != pid]
            runner = others[0]["score"] if others else -1.0
            pr = r["print"]
            sure = (chance >= _bar(cal, "confident") and s >= _floor(cal)
                    and v["seconds"] >= cal["min_s"] and pr["longest"] >= cal["sample_min_s"]
                    and s >= pr["look_alike"] + cal["guard"] and s - runner >= cal["margin"]
                    and (cal["consistency"] is None or v["consistency"] >= cal["consistency"]))
            p = get(store, pid)
            if not p:
                continue
            if sure:
                store.db.execute("UPDATE note_speakers SET name=?, updated_at=? WHERE note_id=? AND id=?",
                                 (clean_name(p["name"])[:speakers.MAX_NAME], _now(), note_id, sid))
                _link(store, note_id, sid, pid, "recognised", chance)
                used.add(pid)
                out.append({"speaker_id": sid, "person_id": pid, "name": p["name"], "action": "named",
                            "chance": chance, "score": s})
            elif chance >= _bar(cal, "suggest") and s - runner >= cal["margin"] / 2 and v["seconds"] >= min(cal["min_s"], 8.0) \
                    and s >= pr["look_alike"] + cal["guard"] / 2 and pid not in offered:
                offered.add(pid)
                out.append({"speaker_id": sid, "person_id": pid, "name": p["name"], "action": "offered",
                            "chance": chance, "score": s})
        if any(d["action"] == "named" for d in out):
            store.db.execute("UPDATE notes SET updated_at=? WHERE id=?", (store._touched(note_id), note_id))
    for d in out:
        if d["action"] == "offered":
            meetings = (print_of(store, d["person_id"], vs[d["speaker_id"]]["kind"]) or {}).get("meetings", 0)
            speakers._hint(store, note_id, d["speaker_id"], d["name"], "voice",
                           f"Sounds like {d['name']} (heard in {meetings} earlier meeting{'s' if meetings != 1 else ''}).")
    return out


# ── earlier meetings ────────────────────────────────────────────────────────

def past_matches(store, person_id: str, limit: int = MAX_PAST) -> list[dict]:
    """Speakers in other meetings that sound like this person, for the
    person to accept one by one (nothing is changed here): [{"note_id",
    "title", "created_at", "speaker_id", "label", "seconds", "chance",
    "likely"}], surest first."""
    ensure(store)
    from . import speakers
    p = get(store, person_id)
    if not p:
        raise KeyError(person_id)
    kinds = [r["kind"] for r in store.db.execute("SELECT DISTINCT kind FROM people_samples WHERE person_id=?",
                                                 (person_id,))]
    if not kinds:
        return []
    mine = {r["note_id"] for r in store.db.execute("SELECT note_id FROM speaker_people WHERE person_id=?", (person_id,))}
    ids_by_kind = {k: [r["person_id"] for r in store.db.execute(
        "SELECT DISTINCT person_id FROM people_samples WHERE kind=?", (k,))] for k in kinds}
    out = []
    for n in store.db.execute("SELECT id, title, created_at FROM notes WHERE deleted=0 ORDER BY created_at DESC LIMIT 2000"):
        if n["id"] in mine:
            continue
        kind = _kind_of(store, n["id"], "system")
        if kind not in kinds:
            continue
        table = speakers.rows(store, n["id"])
        # each speaker's voice as speakers.py keeps it (the same average voices_of makes), read at once
        for r0 in store.db.execute("SELECT id, side, voice, seconds FROM speaker_voices WHERE note_id=?", (n["id"],)):
            sid, vec = r0["id"], _vec(r0["voice"])
            row = table.get(sid)
            if vec is None or not row or row["name"] or row["me"] or row["merged_into"] or r0["side"] != "system":
                continue
            v = {"vec": vec, "seconds": float(r0["seconds"]), "kind": kind}
            ids = ids_by_kind[kind]
            ranked = score_voice(store, v, _priors(store, n["id"], ids), ids)
            if not ranked or ranked[0]["person_id"] != person_id:
                continue
            r, cal = ranked[0], calibration(v["kind"])
            if r["chance"] < _bar(cal, "suggest") or v["seconds"] < min(cal["min_s"], 8.0) \
                    or r["score"] < r["print"]["look_alike"] + cal["guard"] / 2:
                continue
            out.append({"note_id": n["id"], "title": n["title"], "created_at": n["created_at"], "speaker_id": sid,
                        "label": speakers.label_of(table, sid, row["side"]), "seconds": round(v["seconds"], 1),
                        "chance": round(r["chance"], 3),
                        "likely": r["chance"] >= _bar(cal, "confident") and r["score"] >= _floor(cal)})
    out.sort(key=lambda x: (-x["chance"], x["created_at"]))
    return out[:limit]


# ── older name-keyed prints (speakers.known_voices) ─────────────────────────

def _take_old_names(store) -> None:
    """Prints kept by name before people were kept (speakers.known_voices,
    from speakers the person named) become people's samples, once."""
    try:
        from . import speakers
        speakers.ensure(store)
        with store._write:
            if store.db.execute("SELECT 1 FROM people_meta WHERE key='took_known_voices'").fetchone():
                return
            store.db.execute("INSERT OR REPLACE INTO people_meta(key, value) VALUES('took_known_voices', ?)", (_now(),))
            rows = store.db.execute(
                "SELECT k.note_id, k.id, k.name, k.voice, n.deleted FROM known_voices k JOIN notes n ON n.id = k.note_id"
            ).fetchall()
            for r in rows:
                if r["deleted"]:
                    continue
                v = _vec(r["voice"])
                kind = store.db.execute("SELECT kind FROM speaker_lines WHERE note_id=? AND speaker=? LIMIT 1",
                                        (r["note_id"], r["id"])).fetchone()
                kind = kind["kind"] if kind else ("spectral" if v is not None and len(v) == 58 else "")
                secs = store.db.execute("SELECT seconds FROM speaker_voices WHERE note_id=? AND id=?",
                                        (r["note_id"], r["id"])).fetchone()
                if v is None or not kind:
                    continue
                pid = find(store, r["name"]) or create(store, r["name"])
                store.db.execute(
                    "INSERT OR IGNORE INTO people_samples(person_id, kind, note_id, speaker_id, vec, seconds, added_at) "
                    "VALUES(?,?,?,?,?,?,?)", (pid, kind, r["note_id"], r["id"], _dumps(_unit(v)),
                                              float(secs["seconds"]) if secs else 0.0, _now()))
                store.db.execute("INSERT OR IGNORE INTO speaker_people(note_id, speaker_id, person_id, status, score, "
                                 "updated_at) VALUES(?,?,?,?,?,?)", (r["note_id"], r["id"], pid, "confirmed", 1.0, _now()))
                _rebuild(store, pid, kind)
    except Exception:  # noqa: BLE001
        pass


# ── "Delete all my data" and a future sync ──────────────────────────────────

def wipe(store) -> None:
    ensure(store)
    with store._write:
        for table in ("people_known", "people_samples", "people_lookalikes", "people_prints", "speaker_people",
                      "owner_samples"):
            store.db.execute(f"DELETE FROM {table}")


def export_rows(store, with_prints: bool = False) -> list[dict]:
    """The people as a sync would send them (NOT sent today): name, addresses,
    the owner mark and when changed; each print (never the samples, which
    name meetings) only when `with_prints`, a setting of its own that is off
    unless the person turns it on."""
    ensure(store)
    out = []
    for p in everyone(store):
        row = {k: p[k] for k in ("id", "name", "emails", "me", "updated_at")}
        if with_prints:
            row["prints"] = []
            for r in store.db.execute("SELECT kind FROM people_prints WHERE person_id=?", (p["id"],)):
                pr = print_of(store, p["id"], r["kind"])
                if pr is not None:
                    row["prints"].append({"kind": r["kind"], "vec": [round(float(x), 5) for x in pr["vec"]],
                                          "meetings": pr["meetings"], "seconds": round(pr["seconds"], 1)})
        out.append(row)
    return out


def take_rows(store, rows) -> int:
    """Another device's people (the shape export_rows gives), each taken
    when newer than this one's: name, addresses, the owner mark. Prints are
    not taken yet (docs/dev-notes/people.md has the plan). Not called by
    sync today."""
    if not isinstance(rows, list):
        return 0
    ensure(store)
    taken = 0
    for r in rows[:5000]:
        if not isinstance(r, dict) or not isinstance(r.get("id"), str) or not re.fullmatch(r"[0-9a-f]{32}", r["id"]):
            continue
        name, when = clean_name(r.get("name")), r.get("updated_at")
        if not name or not isinstance(when, str) or len(when) > 40:
            continue
        mine = get(store, r["id"])
        if mine and mine["updated_at"] >= when:
            continue
        emails = [e for e in (clean_email(x) for x in (r.get("emails") or [])[:MAX_EMAILS]) if e]
        with store._write:
            store.db.execute("INSERT INTO people_known(id, name, emails, me, created_at, updated_at) VALUES(?,?,?,?,?,?) "
                             "ON CONFLICT(id) DO UPDATE SET name=excluded.name, emails=excluded.emails, "
                             "me=excluded.me, updated_at=excluded.updated_at",
                             (r["id"], name, json.dumps(emails), 1 if r.get("me") is True else 0, when, when))
        taken += 1
    return taken
