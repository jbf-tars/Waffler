"""The Vocabulary's "To review" list: questions, never changes.

Settings, Words shows a few questions at the top when there are any, and the
navigation shows how many. Each is one question with three answers: a tick
(do it), Edit (change the word or what it sounds like, then do it) and
Dismiss (never ask about this again). Nothing here changes the Vocabulary:
``plan_answer`` works out what an answer would make of the lists, and the
bridge (app.py answer_vocab_review) saves that through the ordinary save,
only after the person's tap.

Where the questions come from:

* a correction in the Journal ("Edit text"): learn_words.suggest, as the
  Journal's own Add and Dismiss use it. The Journal keeps its rows; the
  question stays here until the word is added or dismissed in either place;
* a correction of a meeting's transcript line (src/meetings/line_edits.py):
  the same rules, the line as the speech service wrote it against what the
  person made of it;
* a name given to a speaker or a person in a meeting that the transcript
  spells another way ("shivon" for Siobhan), only when the two sound the same
  by the rules below (``_sound``);
* doubts about words already listed: a word the person changed back at least
  twice after the Vocabulary wrote it (``REVERTS_TO_ASK``); a word that is or
  sounds like a very common word (Nour and "our",
  transcribe_whisper.everyday_lookalike); a "sounds like" that is an everyday
  word the person kept. A word that is simply never used is not a question.

One question per word, ``SHOW`` at a time. A dismissed or answered question is
remembered by its word and what it was heard as, folded (capitals, accents and
punctuation off), so the same pair written another way is never asked again;
dismissing a word to add dismisses that word whatever it was heard as.

Kept in ``vocab_review.json`` in the data folder ({"version": 1, "items",
"dismissed", "reverts"}). The work is done on one background thread
(``soon``): a dictation or a meeting never waits for it, and a failure is
logged (its kind, never a word) and forgotten. Dismissals are not synced
between devices in this version.
"""

from __future__ import annotations

import difflib
import json
import queue
import re
import threading
import unicodedata
from datetime import datetime, timezone

try:
    import dictionary
    import learn_words
    import transcribe_whisper as _tw
    from atomic_json import write_json_atomic
    from data_paths import data_file
except ImportError:  # imported as src.vocab_review
    from src import dictionary, learn_words
    from src import transcribe_whisper as _tw
    from src.atomic_json import write_json_atomic
    from src.data_paths import data_file

FILE = "vocab_review.json"
VERSION = 1
SHOW = 5                    # questions shown at a time; "more" for the rest
MAX_ITEMS = 200             # questions kept; the oldest go first
MAX_DISMISSED = 5000
MAX_REVERTS = 1000
MAX_HEARD = 3               # what a word was heard as, kept for one question
REVERTS_TO_ASK = 2
NAME_MIN_LETTERS = 4
NAME_MIN_RATIO = 0.8
MAX_NAME_TEXT = 200_000     # characters of transcript read for names

_lock = threading.RLock()
_cache: dict = {}
_log = None


def set_log(fn) -> None:
    """Where a failure is said (app.py's log). One line, never a word."""
    global _log
    _log = fn


def _say(line: str) -> None:
    try:
        if _log:
            _log(line)
    except Exception:
        pass


# ── keys ─────────────────────────────────────────────────────────────────────

def _fold(text) -> str:
    """Lower case, accents off, letters and digits only."""
    base = unicodedata.normalize("NFKD", str(text or "").casefold())
    return "".join(c for c in base if c.isalnum() and not unicodedata.combining(c))


def _add_id(word) -> str:
    return f"add|{_fold(word)}"


def _doubt_id(word, heard) -> str:
    return f"doubt|{_fold(word)}|{_fold(heard)}"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ── the file ─────────────────────────────────────────────────────────────────

def _empty() -> dict:
    return {"version": VERSION, "items": [], "dismissed": [], "reverts": {}}


def _clean_state(raw) -> dict:
    out = _empty()
    if not isinstance(raw, dict):
        return out
    for item in raw.get("items") or []:
        if (isinstance(item, dict) and isinstance(item.get("word"), str) and item["word"].strip()
                and isinstance(item.get("sounds_like"), list)):
            out["items"].append({"word": item["word"],
                                 "sounds_like": [s for s in item["sounds_like"] if isinstance(s, str)][:MAX_HEARD],
                                 "source": str(item.get("source") or ""), "at": str(item.get("at") or "")})
    out["dismissed"] = [d for d in raw.get("dismissed") or [] if isinstance(d, str)][-MAX_DISMISSED:]
    reverts = raw.get("reverts")
    if isinstance(reverts, dict):
        for k, v in reverts.items():
            if (isinstance(k, str) and isinstance(v, dict) and isinstance(v.get("word"), str)
                    and isinstance(v.get("heard"), str) and isinstance(v.get("n"), int)):
                out["reverts"][k] = {"word": v["word"], "heard": v["heard"], "n": v["n"]}
    return out


def _stamp(path):
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _load() -> dict:
    """The file as it is now (read again when it changed on disk, so a
    second copy of this module never works from an old one)."""
    path = data_file(FILE)
    key, stamp = str(path), _stamp(path)
    held = _cache.get(key)
    if held is not None and held[0] == stamp:
        return held[1]
    try:
        state = _clean_state(json.loads(path.read_text(encoding="utf-8-sig"))) if stamp else _empty()
    except Exception:
        state = _empty()
    _cache[key] = (stamp, state)
    return state


def _save(state: dict) -> None:
    path = data_file(FILE)
    state["items"] = state["items"][-MAX_ITEMS:]
    state["dismissed"] = state["dismissed"][-MAX_DISMISSED:]
    if len(state["reverts"]) > MAX_REVERTS:
        state["reverts"] = dict(list(state["reverts"].items())[-MAX_REVERTS:])
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(path, {"version": VERSION, "items": state["items"],
                                 "dismissed": state["dismissed"], "reverts": state["reverts"]})
    except Exception as e:
        _say(f"[vocab] review list not saved ({type(e).__name__})")
    _cache[str(path)] = (_stamp(path), state)


def _is_dismissed(state, item_id: str) -> bool:
    return item_id in set(state["dismissed"])


# ── adding questions ─────────────────────────────────────────────────────────

def add_suggestions(suggestions, source: str) -> int:
    """Questions to add words ([{"word", "sounds_like"}]). A word already
    asked about gains the new spellings; one dismissed is left out. Returns
    how many are new."""
    new = 0
    with _lock:
        state = _load()
        changed = False
        for s in suggestions or []:
            if not isinstance(s, dict) or not isinstance(s.get("word"), str) or not _fold(s["word"]):
                continue
            word = " ".join(s["word"].split())
            heard = [h for h in (s.get("sounds_like") or []) if isinstance(h, str) and _fold(h)]
            if _is_dismissed(state, _add_id(word)):
                continue
            same = next((i for i in state["items"] if _fold(i["word"]) == _fold(word)), None)
            if same is None:
                state["items"].append({"word": word, "sounds_like": heard[:MAX_HEARD], "source": source,
                                       "at": _now()})
                new += 1
                changed = True
                continue
            for h in heard:
                if len(same["sounds_like"]) < MAX_HEARD and _fold(h) not in {_fold(x) for x in same["sounds_like"]}:
                    same["sounds_like"].append(h)
                    changed = True
        if changed:
            _save(state)
    return new


def note_reverts(pairs) -> None:
    """The person changed ``word`` back to ``heard`` once for each pair."""
    pairs = [p for p in pairs or [] if isinstance(p, tuple) and len(p) == 2]
    if not pairs:
        return
    with _lock:
        state = _load()
        for word, heard in pairs:
            k = _doubt_id(word, heard)
            row = state["reverts"].setdefault(k, {"word": word, "heard": heard, "n": 0})
            row["n"] += 1
        _save(state)


def _single_entries(words) -> dict:
    return {w.casefold(): w for w in (words or []) if isinstance(w, str) and len(w.split()) == 1}


def reverts_in(old_text, new_text, words, sounds) -> list:
    """[(entry, word)] for each listed word in ``old_text`` that the person
    changed, one word for one word, to something it could have been heard as:
    an everyday word it sounds like, one of its spellings, or a close
    spelling ("Morta" back to "mortar")."""
    entries = _single_entries(words)
    if not entries:
        return []
    old, new = learn_words._tokens(old_text), learn_words._tokens(new_text)
    matcher = difflib.SequenceMatcher(None, [t[0].casefold() for t in old],
                                      [t[0].casefold() for t in new], autojunk=False)
    out = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag != "replace" or i2 - i1 != 1 or j2 - j1 != 1:
            continue
        o, n = old[i1][0], new[j1][0]
        entry = entries.get(o.casefold())
        if not entry or _fold(n) == _fold(entry):
            continue
        spellings = {_fold(s) for s in (sounds or {}).get(entry, []) if isinstance(s, str)}
        if (_tw.everyday_lookalike(entry) == n.casefold() or _fold(n) in spellings
                or difflib.SequenceMatcher(None, _fold(n), _fold(entry), autojunk=False).ratio() >= 0.6):
            out.append((entry, n))
    return out


# ── names ────────────────────────────────────────────────────────────────────

_SOUND_RULES = (("sio", "sh"), ("bh", "v"), ("mh", "v"), ("ph", "f"), ("ck", "k"), ("q", "k"),
                ("x", "ks"), ("z", "s"), ("dh", ""), ("gh", "g"))


def _sound(word: str) -> str:
    """The consonants a word is heard as: accents off, letters that sound
    alike merged (Irish "sio" and "bh", "ph", hard and soft c), vowels, y and
    doubled letters out. "Siobhan" and "shivon" are both "shvn"."""
    s = "".join(c for c in unicodedata.normalize("NFKD", word.casefold())
                if c.isalpha() and not unicodedata.combining(c))
    for a, b in _SOUND_RULES:
        s = s.replace(a, b)
    s = re.sub(r"c(?=[eiy])", "s", s).replace("c", "k")
    out = []
    for ch in s:
        if ch in "aeiouy":
            continue
        if not out or out[-1] != ch:
            out.append(ch)
    return "".join(out)


def _sounds_same(name: str, heard: str) -> bool:
    a, b = _fold(name), _fold(heard)
    if not a or not b or a[0] != b[0] or a == b:
        return False
    sa, sb = _sound(name), _sound(heard)
    if len(sa) >= 3 and sa == sb:
        return True
    return difflib.SequenceMatcher(None, a, b, autojunk=False).ratio() >= NAME_MIN_RATIO


def names_in(names, texts, words, sounds) -> list:
    """[{"word": a name, "sounds_like": [how the transcript wrote it]}] for
    the names given to speakers and people that the transcript spells another
    way. Only a name of four letters or more that is not an everyday word and
    not already listed, against a word of the transcript that is not an
    everyday word either and sounds the same."""
    known = {_fold(w) for w in (words or []) if isinstance(w, str)}
    for v in (sounds or {}).values():
        known.update(_fold(s) for s in v if isinstance(s, str))
    seen_text = 0
    heard_words = {}
    for t in texts or []:
        if not isinstance(t, str) or seen_text > MAX_NAME_TEXT:
            continue
        seen_text += len(t)
        for w, _a, _b in learn_words._tokens(t):
            if learn_words._letters(w) >= 3 and not _tw.is_everyday_entry(w):
                heard_words.setdefault(_fold(w), w)
    out = []
    for full in names or []:
        if not isinstance(full, str):
            continue
        for name in full.split():
            name = name.strip(".,;:()\"'")
            if (learn_words._letters(name) < NAME_MIN_LETTERS or _tw.is_everyday_entry(name)
                    or _fold(name) in known or dictionary.check_word(name)[1]):
                continue
            if _fold(name) in heard_words:
                continue                       # the transcript has it right already
            heard = [w for f, w in heard_words.items() if f not in known and _sounds_same(name, w)]
            if heard:
                out.append({"word": name, "sounds_like": heard[:MAX_HEARD]})
    return out


# ── what the app calls (from the background thread) ─────────────────────────

def _vocab(words, sounds):
    if words is None:
        words = _tw.load_vocab()
    if sounds is None:
        sounds = _tw.load_sounds_like(words)
    return list(words or []), dict(sounds or {})


def after_journal_edit(entry, edited_text, words=None, sounds=None) -> None:
    """A dictation was corrected in the Journal. Never raises."""
    try:
        if not isinstance(entry, dict) or not isinstance(edited_text, str):
            return
        words, sounds = _vocab(words, sounds)
        add_suggestions(learn_words.suggest_for_entry(entry, edited_text, words, sounds), "journal")
        pasted = entry.get("styled") if isinstance(entry.get("styled"), str) and entry.get("styled") \
            else entry.get("text") or ""
        note_reverts(reverts_in(pasted, edited_text, words, sounds))
    except Exception as e:
        _say(f"[vocab] review: journal edit skipped ({type(e).__name__})")


def after_line_edit(old_text, new_text, words=None, sounds=None) -> None:
    """A meeting's transcript line was corrected. Never raises."""
    try:
        if not isinstance(old_text, str) or not isinstance(new_text, str):
            return
        words, sounds = _vocab(words, sounds)
        add_suggestions(learn_words.suggest(old_text, old_text, new_text, words, sounds), "meeting")
        note_reverts(reverts_in(old_text, new_text, words, sounds))
    except Exception as e:
        _say(f"[vocab] review: line edit skipped ({type(e).__name__})")


def after_names(names, texts, words=None, sounds=None) -> None:
    """Names were given to a meeting's speakers or people. Never raises."""
    try:
        if not isinstance(names, list):
            return
        words, sounds = _vocab(words, sounds)
        add_suggestions(names_in(names, texts, words, sounds), "names")
    except Exception as e:
        _say(f"[vocab] review: names skipped ({type(e).__name__})")


# ── the list as the page shows it ────────────────────────────────────────────

def _very_common(word: str) -> bool:
    return word in _tw._VOCAB_PROTECTED_WORDS


def _doubts(state, words, sounds, kept) -> list:
    out, taken = [], set()

    def offer(word, heard, why):
        if _fold(word) in taken:
            return
        item_id = _doubt_id(word, heard)
        if _is_dismissed(state, item_id):
            return
        taken.add(_fold(word))
        out.append({"id": item_id, "kind": "doubt", "word": word, "heard": heard, "why": why,
                    "sounds_like": list((sounds or {}).get(word, [])), "source": "vocab"})

    listed = {w.casefold(): w for w in words if isinstance(w, str)}
    for entry, spellings in (kept or {}).items():
        word = listed.get(str(entry).casefold())
        for s in spellings or []:
            if word and isinstance(s, str) and _tw.is_everyday_spelling(s):
                offer(word, s, "kept")
    for row in state["reverts"].values():
        word = listed.get(row["word"].casefold())
        if word and row["n"] >= REVERTS_TO_ASK:
            offer(word, row["heard"], "reverted")
    for word in words:
        if not isinstance(word, str):
            continue
        like = _tw.everyday_lookalike(word)
        if like and (_tw.is_everyday_entry(word) or _very_common(like)):
            offer(word, like, "everyday")
    return out


def _all(words, sounds, kept=None) -> list:
    words, sounds = list(words or []), dict(sounds or {})
    with _lock:
        state = _load()
        items = _doubts(state, words, sounds, kept)
        taken = {_fold(i["word"]) for i in items}
        listed = {_fold(w) for w in words if isinstance(w, str)}
        for spellings in sounds.values():
            listed.update(_fold(s) for s in spellings if isinstance(s, str))
        for it in state["items"]:
            f = _fold(it["word"])
            if f in listed or f in taken or _is_dismissed(state, _add_id(it["word"])):
                continue
            heard = [h for h in it["sounds_like"] if _fold(h) not in listed
                     and not _is_dismissed(state, _doubt_id(it["word"], h))]
            taken.add(f)
            items.append({"id": _add_id(it["word"]), "kind": "add", "word": it["word"],
                          "heard": heard[0] if heard else "", "sounds_like": heard, "why": "",
                          "source": it["source"]})
    return items


def view(words, sounds, kept=None, limit: int = SHOW) -> dict:
    """{"items": the first ``limit`` questions, "more": how many others,
    "count": all of them}. Never raises."""
    try:
        items = _all(words, sounds, kept)
    except Exception as e:
        _say(f"[vocab] review list not read ({type(e).__name__})")
        items = []
    return {"items": items[:limit], "more": max(0, len(items) - limit), "count": len(items)}


def count(words, sounds, kept=None) -> int:
    return view(words, sounds, kept)["count"]


# ── answers ──────────────────────────────────────────────────────────────────

def dismiss(item_id: str) -> None:
    """Never ask this again."""
    if not isinstance(item_id, str) or not item_id:
        return
    with _lock:
        state = _load()
        if item_id not in state["dismissed"]:
            state["dismissed"].append(item_id)
        if item_id.startswith("add|"):
            state["items"] = [i for i in state["items"] if _add_id(i["word"]) != item_id]
        _save(state)


answered = dismiss          # an answered question is not asked again either


def dismiss_suggestion(word, sounds_like=()) -> None:
    """Dismiss in the Journal: the same word is not asked about here."""
    if isinstance(word, str) and _fold(word):
        dismiss(_add_id(word))


def plan_answer(item_id, action, words, sounds, starred, word=None, sounds_like=None, kept=None) -> dict:
    """What an answer makes of the lists, without saving anything.

    ``action``: "accept" (the tick), "edit" (with ``word`` and
    ``sounds_like``), "keep" or "remove" (a doubt), "dismiss". Returns
    {"ok": True, "item", "words", "sounds", "starred"} where words is None
    when the lists stay as they are, or {"ok": False, "error"}."""
    words, sounds = list(words or []), dict(sounds or {})
    starred = list(starred or [])
    if action not in ("accept", "edit", "keep", "remove", "dismiss"):
        return {"ok": False, "error": "That answer isn't one Waffler knows."}
    item = next((i for i in _all(words, sounds, kept) if i["id"] == item_id), None)
    if item is None:
        return {"ok": False, "error": "That question has gone. Nothing was changed."}
    same = {"ok": True, "item": item, "words": None, "sounds": None, "starred": None}
    if action in ("keep", "dismiss"):
        return same
    if item["kind"] == "doubt" and action == "remove":
        entry = next((w for w in words if w.casefold() == item["word"].casefold()), item["word"])
        if item["why"] == "kept" or (item["why"] == "reverted" and any(
                _fold(s) == _fold(item["heard"]) for s in sounds.get(entry, []))):
            rest = [s for s in sounds.get(entry, []) if _fold(s) != _fold(item["heard"])]
            new_sounds = {k: v for k, v in sounds.items() if k != entry}
            if rest:
                new_sounds[entry] = rest
            return {**same, "words": words, "sounds": new_sounds, "starred": starred}
        kept_words = [w for w in words if w != entry]
        return {**same, "words": kept_words, "sounds": {k: v for k, v in sounds.items() if k != entry},
                "starred": [s for s in starred if s.casefold() != entry.casefold()]}
    if item["kind"] == "add" and action == "remove":
        return same
    # accept or edit: add (a doubt's edit replaces the word).
    new_word = word if action == "edit" and isinstance(word, str) and word.strip() else item["word"]
    new_sounds = sounds_like if action == "edit" and isinstance(sounds_like, list) else item["sounds_like"]
    if item["kind"] == "doubt":
        if action == "accept":
            return same
        old = next((w for w in words if w.casefold() == item["word"].casefold()), None)
        star = old is not None and any(s.casefold() == old.casefold() for s in starred)
        if old is not None:
            words = [w for w in words if w != old]
            sounds = {k: v for k, v in sounds.items() if k != old}
            starred = [s for s in starred if s.casefold() != old.casefold()]
        if star:
            starred.append(new_word)
    parsed = {"header": False, "rows": [{"row": 1, "word": new_word,
                                         "sounds_like": [s for s in new_sounds if isinstance(s, str)],
                                         "starred": None}]}
    plan = dictionary.plan_import(parsed, words, sounds, starred)
    if plan["skipped"]:
        return {"ok": False, "error": plan["skipped"][0]["message"]}
    if plan["notes"] and not plan["new"] and not plan["updated"]:
        return {"ok": False, "error": plan["notes"][0]["message"]}
    return {**same, "words": plan["words"], "sounds": plan["sounds"], "starred": plan["starred"],
            "notes": [n["message"] for n in plan["notes"]]}


# ── the background thread ────────────────────────────────────────────────────

_queue: "queue.Queue" = queue.Queue(maxsize=200)
_worker = None
_busy = threading.Event()


def _run():
    while True:
        fn, args = _queue.get()
        try:
            fn(*args)
        except Exception as e:
            _say(f"[vocab] review work failed ({type(e).__name__})")
        finally:
            _queue.task_done()


def soon(fn, *args) -> None:
    """Run ``fn(*args)`` on the review thread. Never blocks and never raises:
    when the queue is full the work is dropped (it is only questions)."""
    global _worker
    try:
        with _lock:
            if _worker is None or not _worker.is_alive():
                _worker = threading.Thread(target=_run, daemon=True, name="VocabReview")
                _worker.start()
        _queue.put_nowait((fn, args))
    except Exception as e:
        _say(f"[vocab] review work dropped ({type(e).__name__})")


def wait_idle(timeout: float = 5.0) -> bool:
    """For tests: True once the queued work is done."""
    done = threading.Event()

    def mark():
        done.set()
    soon(mark)
    return done.wait(timeout)
