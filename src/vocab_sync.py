"""The Vocabulary, shared between the person's devices through their account.

The account service keeps one Vocabulary per account (GET and PUT
/api/vocab, signed in as the other account calls are, src/account.py):

    GET  -> 200 {"rev": int, "entries": [{"word", "sounds_like": [str],
                 "starred": bool, "updated_at": ISO 8601 UTC, "deleted": bool}]}
    PUT  {"base_rev": int, "entries": [only the changed ones]}
         -> 200 the whole merged document, as GET gives it

The service merges by word (any capitals are the same word), the newest
``updated_at`` winning; a deleted entry is a tombstone that wins by time too.
It never refuses a PUT for being out of date: what it answers is the truth,
and this computer takes it. 404 or 501 means the service has no Vocabulary
yet: the list stays on this computer and it is asked again later, quietly.

This computer keeps its own list where it always has (vocab.json,
vocab_sounds.json, vocab_stars.json; nothing that reads them changes) and,
beside it, ``vocab_sync.json``: each word with when it last changed and
whether it was removed, what the service last agreed, the revision, and
which account that was. Each round:

1. what the files say is compared with that record, and each word that
   changed is given the time (``observe``), each word that went a tombstone;
2. signed out: that is all ("Only on this computer");
3. the words changed since the service last agreed are sent (PUT), or, when
   none, the service is asked (GET). The first round for an account asks
   first and joins the two lists (both kept, the newer of the same word
   winning), so an empty service never empties a list here;
4. the answer is taken word by word, the newer side winning again (a change
   made here while the round was out is kept and sent next time), and the
   files are written when the list changed.

The Vocabulary's limits hold: when the joined list is longer than
``MAX_ENTRIES``, the starred words are kept first, then the newest, the same
way every time; a word left out is not removed from the account. Kept
"everyday" spellings (vocab_sounds_kept.json) and the review list's
dismissals stay on each device in this version.

Rounds run on one background thread: on sign-in, a few seconds after a
change (``changed``), and every ``INTERVAL_S``. Nothing here raises into the
app; a failure is logged (its kind, never a word).
"""

from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timezone

try:
    import transcribe_whisper as _tw
    import vocab_rank
    from atomic_json import write_json_atomic
    from data_paths import data_file
except ImportError:  # imported as src.vocab_sync
    from src import transcribe_whisper as _tw
    from src import vocab_rank
    from src.atomic_json import write_json_atomic
    from src.data_paths import data_file

FILE = "vocab_sync.json"
VERSION = 1
PATH = "/api/vocab"
MAX_ENTRIES = _tw.VOCAB_MAX_ENTRIES
MAX_TOMBSTONES = 2000
MAX_FROM_SERVICE = 10_000
DEBOUNCE_S = 4.0
INTERVAL_S = 600.0
UNAVAILABLE_RETRY_S = 3600.0
TIMEOUT_S = 15.0

_lock = threading.RLock()
_log = None


def set_log(fn) -> None:
    global _log
    _log = fn


def _say(line: str) -> None:
    try:
        if _log:
            _log(line)
    except Exception:
        pass


def _account():
    """src/account.py, as app.py finds it (one module, one session)."""
    try:
        from src import account
    except ImportError:
        import account
    return account


# ── times and keys ───────────────────────────────────────────────────────────

def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _when(text):
    """An aware datetime for an ISO 8601 time, or None."""
    if not isinstance(text, str) or not text:
        return None
    try:
        dt = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _key(word) -> str:
    return " ".join(str(word).split()).casefold()


def _newer(a: dict, b: dict) -> bool:
    """Is entry ``a`` newer than ``b``?"""
    return (_when(a.get("updated_at")) or datetime.min.replace(tzinfo=timezone.utc)) > \
        (_when(b.get("updated_at")) or datetime.min.replace(tzinfo=timezone.utc))


# ── the record beside the list ───────────────────────────────────────────────

def _empty() -> dict:
    return {"version": VERSION, "scope": "", "rev": None, "entries": {}, "synced": {}, "here": [],
            "state": "local"}


def _load() -> dict:
    try:
        p = data_file(FILE)
        raw = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    except Exception:
        raw = {}
    out = _empty()
    if isinstance(raw, dict) and raw.get("version") == VERSION:
        out["scope"] = raw.get("scope") if isinstance(raw.get("scope"), str) else ""
        out["rev"] = raw.get("rev") if isinstance(raw.get("rev"), int) else None
        out["state"] = raw.get("state") if isinstance(raw.get("state"), str) else "local"
        for k, e in (raw.get("entries") or {}).items():
            e = _clean_entry(e)
            if e and _key(e["word"]) == k:
                out["entries"][k] = e
        out["synced"] = {k: v for k, v in (raw.get("synced") or {}).items()
                         if isinstance(k, str) and isinstance(v, str)}
        out["here"] = [k for k in raw.get("here") or [] if isinstance(k, str)]
    return out


def _save(rec: dict) -> None:
    dead = sorted((k for k, e in rec["entries"].items() if e["deleted"]),
                  key=lambda k: rec["entries"][k]["updated_at"])
    for k in dead[:-MAX_TOMBSTONES] if len(dead) > MAX_TOMBSTONES else []:
        rec["entries"].pop(k, None)
        rec["synced"].pop(k, None)
    try:
        p = data_file(FILE)
        p.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(p, rec)
    except Exception as e:
        _say(f"[vocab-sync] record not saved ({type(e).__name__})")


def _clean_entry(e):
    """An entry in the contract's shape, or None when it is not one."""
    if not isinstance(e, dict):
        return None
    word = e.get("word")
    if not isinstance(word, str) or not " ".join(word.split()):
        return None
    word = " ".join(word.split())
    if len(word) > _tw.VOCAB_MAX_ENTRY_LEN:
        return None
    sounds = e.get("sounds_like")
    if not isinstance(sounds, list):
        return None
    when = _when(e.get("updated_at"))
    if when is None:
        return None
    return {"word": word, "sounds_like": [" ".join(s.split()) for s in sounds
                                          if isinstance(s, str) and s.strip()][:_tw.VOCAB_MAX_SOUNDS],
            "starred": e.get("starred") is True, "updated_at": _iso(when), "deleted": e.get("deleted") is True}


# ── one round's steps ────────────────────────────────────────────────────────

def _lists():
    words = _tw.load_vocab()
    return words, _tw.load_sounds_like(words), vocab_rank.load_stars(words)


def observe(rec: dict, words, sounds, starred, now: datetime) -> bool:
    """Give each word that changed in the files the time ``now``, and each
    word that was in the files last time and is not now a tombstone. A word
    the service has that this computer never had in its files (one taken but
    not yet written, one left out by the limit) is not one that went. True
    when the record changed."""
    stamp = _iso(now)
    star = {_key(s) for s in starred}
    here = {}
    for w in words:
        here[_key(w)] = {"word": w, "sounds_like": list(sounds.get(w, [])), "starred": _key(w) in star}
    changed = False
    for k, cur in here.items():
        old = rec["entries"].get(k)
        if (old is None or old["deleted"] or old["word"] != cur["word"]
                or old["sounds_like"] != cur["sounds_like"] or old["starred"] != cur["starred"]):
            rec["entries"][k] = {**cur, "updated_at": stamp, "deleted": False}
            changed = True
    for k in set(rec.get("here") or []) - set(here):
        old = rec["entries"].get(k)
        if old is not None and not old["deleted"]:
            rec["entries"][k] = {**old, "updated_at": stamp, "deleted": True}
            changed = True
    if sorted(here) != sorted(rec.get("here") or []):
        rec["here"] = sorted(here)
        changed = True
    return changed


def _limited(entries: dict, order) -> list:
    """The keys of the live entries this computer keeps, in list order: the
    order the files had, then the rest in the order the service gave them. At most MAX_ENTRIES:
    starred first, then newest, then by word."""
    live = [k for k, e in entries.items() if not e["deleted"]]
    if len(live) > MAX_ENTRIES:
        ranked = sorted(live, key=lambda k: (not entries[k]["starred"],
                                             -(_when(entries[k]["updated_at"]).timestamp()), k))
        live = ranked[:MAX_ENTRIES]
    keep = set(live)
    first = [_key(w) for w in order if _key(w) in keep]
    rest = [k for k in entries if k in keep and k not in set(first)]
    return first + rest


def _write_lists(rec: dict, words, sounds, starred) -> None:
    """Write the files from the record, when that changes them."""
    keys = _limited(rec["entries"], words)
    new_words = [rec["entries"][k]["word"] for k in keys]
    new_sounds = {rec["entries"][k]["word"]: rec["entries"][k]["sounds_like"]
                  for k in keys if rec["entries"][k]["sounds_like"]}
    new_stars = [rec["entries"][k]["word"] for k in keys if rec["entries"][k]["starred"]]
    if new_words == words and new_sounds == sounds and new_stars == starred:
        return
    result = _tw.save_vocab(new_words, new_sounds)
    if not result.get("ok"):
        _say("[vocab-sync] the shared list was not saved here")
        return
    vocab_rank.sync_quietly(result.get("words") or [], new_stars, _say)
    rec["here"] = sorted(_key(w) for w in result.get("words") or [])


def _take(rec: dict, doc: dict) -> None:
    """The service's document, word by word, the newer side winning."""
    for e in doc["entries"]:
        k = _key(e["word"])
        mine = rec["entries"].get(k)
        if mine is None or not _newer(mine, e):
            rec["entries"][k] = e
            rec["synced"][k] = e["updated_at"]
    rec["rev"] = doc["rev"]


def _pending(rec: dict) -> list:
    return [e for k, e in rec["entries"].items() if rec["synced"].get(k) != e["updated_at"]]


# ── the service ──────────────────────────────────────────────────────────────

class _Unavailable(Exception):
    pass


class _Offline(Exception):
    pass


class _SignedOut(Exception):
    pass


def _call(method: str, creds: dict, body=None) -> dict:
    acct = _account()
    import httpx
    try:
        with acct.http_client(creds["server"], TIMEOUT_S) as client:
            r = client.request(method, PATH, json=body,
                               headers={"Authorization": f"Bearer {creds['token']}"})
    except httpx.HTTPError:
        raise _Offline() from None
    if r.status_code in (404, 501):
        raise _Unavailable()
    if r.status_code == 401:
        raise _SignedOut()
    if r.status_code != 200:
        raise _Offline()
    try:
        raw = r.json()
    except ValueError:
        raise _Offline() from None
    if not isinstance(raw, dict) or not isinstance(raw.get("entries"), list):
        raise _Offline()
    rev = raw.get("rev")
    entries = [e for e in (_clean_entry(x) for x in raw["entries"][:MAX_FROM_SERVICE]) if e]
    return {"rev": rev if isinstance(rev, int) and not isinstance(rev, bool) else 0, "entries": entries}


def _get(creds: dict) -> dict:
    return _call("GET", creds)


def _put(creds: dict, base_rev, entries: list) -> dict:
    return _call("PUT", creds, {"base_rev": base_rev if isinstance(base_rev, int) else 0,
                                "entries": entries})


# ── a round ──────────────────────────────────────────────────────────────────

def note_change(now: datetime | None = None) -> None:
    """The list was just saved here: give what changed its time now, so a
    later round sends it with the time it really changed. Never raises."""
    try:
        with _lock, vocab_rank.LOCK:
            rec = _load()
            words, sounds, starred = _lists()
            if observe(rec, words, sounds, starred, now or datetime.now(timezone.utc)):
                _save(rec)
    except Exception as e:
        _say(f"[vocab-sync] change not noted ({type(e).__name__})")


def sync_once(now: datetime | None = None) -> dict:
    """One round. {"state": "shared" | "local" | "offline" | "unavailable"}.
    Never raises."""
    now = now or datetime.now(timezone.utc)
    try:
        return _round(now)
    except Exception as e:
        _say(f"[vocab-sync] round failed ({type(e).__name__})")
        try:
            with _lock:
                rec = _load()
                rec["state"] = "offline" if rec.get("state") == "shared" else rec.get("state", "local")
                _save(rec)
                return {"state": rec["state"]}
        except Exception:
            return {"state": "local"}


def _finish(rec: dict, state: str) -> dict:
    rec["state"] = state
    _save(rec)
    return {"state": state}


def _round(now: datetime) -> dict:
    with _lock:
        with vocab_rank.LOCK:
            rec = _load()
            words, sounds, starred = _lists()
            observe(rec, words, sounds, starred, now)
        creds = _account().sync_credentials()
        if not creds:
            return _finish(rec, "local")
        if rec["scope"] != creds["scope"]:
            rec["scope"], rec["rev"], rec["synced"] = creds["scope"], None, {}
        try:
            if rec["rev"] is None:
                doc = _get(creds)                       # first round: join, never wipe
                with vocab_rank.LOCK:
                    _take(rec, doc)
            pending = _pending(rec)
            doc = _put(creds, rec["rev"], pending) if pending else _get(creds)
        except _Unavailable:
            return _finish(rec, "unavailable")
        except _SignedOut:
            return _finish(rec, "local")
        except _Offline:
            return _finish(rec, "offline")
        with vocab_rank.LOCK:
            words, sounds, starred = _lists()
            observe(rec, words, sounds, starred, now)    # a save made while the round was out
            _take(rec, doc)
            _write_lists(rec, words, sounds, starred)
        return _finish(rec, "shared")


def status() -> dict:
    """{"shared": bool, "state"}: what the page says. Read from this computer;
    nothing is contacted. Never raises."""
    try:
        signed = bool(_account().sync_credentials())
        state = _load().get("state", "local") if signed else "local"
    except Exception:
        signed, state = False, "local"
    return {"shared": signed and state in ("shared", "offline"), "state": state}


# ── the background thread ────────────────────────────────────────────────────

class _Runner:
    def __init__(self):
        self.wake = threading.Event()
        self.due = 0.0
        self.thread = None
        self.lock = threading.Lock()

    def start(self, delay: float = 0.0) -> None:
        with self.lock:
            self.due = time.monotonic() + delay
            if self.thread is None or not self.thread.is_alive():
                self.thread = threading.Thread(target=self._loop, daemon=True, name="VocabSync")
                self.thread.start()
        self.wake.set()

    def _loop(self):
        while True:
            wait = self.due - time.monotonic()
            if wait > 0:
                self.wake.wait(min(wait, INTERVAL_S))
                self.wake.clear()
                continue
            out = sync_once()
            gap = UNAVAILABLE_RETRY_S if out.get("state") == "unavailable" else INTERVAL_S
            with self.lock:
                if self.due <= time.monotonic():
                    self.due = time.monotonic() + gap
            if out.get("state") == "local" and not _signed_in():
                with self.lock:
                    self.thread = None
                return


def _signed_in() -> bool:
    try:
        return bool(_account().sync_credentials())
    except Exception:
        return False


_runner = _Runner()


def start(delay: float = 0.0) -> None:
    """Signed in (or starting up signed in): a round now, then every while."""
    try:
        if _signed_in():
            _runner.start(delay)
    except Exception as e:
        _say(f"[vocab-sync] not started ({type(e).__name__})")


def changed() -> None:
    """The list was saved: note it now, and a round in a few seconds."""
    note_change()
    start(DEBOUNCE_S)


def changed_soon() -> None:
    """``changed`` on a thread of its own: a save on the page never waits
    for it. Signed out, nothing: the first round after signing in compares
    the files with the record and finds what changed. Never raises."""
    try:
        if not _signed_in():
            return
        threading.Thread(target=changed, daemon=True, name="VocabChanged").start()
    except Exception as e:
        _say(f"[vocab-sync] change not noted ({type(e).__name__})")
