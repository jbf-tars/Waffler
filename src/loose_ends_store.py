"""Where Loose Ends keeps what it found: ``loose_ends.json`` in the data folder.

One file, written atomically (src/atomic_json.py), read again whenever it
changed on disk, so a second copy of this module never works from an old one.
It holds:

  items         each promise: its exact words, where they came from (a
                dictation by id, or a meeting by id and line), when they were
                said, when they are due, who to, and what the person made of it
                (open, done, dismissed with "Not a promise", snoozed with
                "Remind me")
  not_promises  what "Not a promise" taught: the first words of each line the
                person dismissed (src/loose_ends.py pattern_of). A later line
                that starts the same way is never offered
  scanned       which dictations and meetings have been read, by id, with a
                short fingerprint of their words (never the words), so nothing
                is read twice and a changed one is read again
  since         when Loose Ends started looking (it never reads further back
                by itself: "Look back 14 days" does that, once, when asked)
  nudged_on     the day the morning reminder was last shown

Bounded: at most ``MAX_OPEN`` open promises and ``MAX_ITEMS`` in all; a done or
dismissed one is kept ``KEEP_CLOSED_DAYS`` (for Undo, and so the same promise
is not offered again at once), then it goes. Retention follows the Journal's
(Settings, Privacy and data: ``history_keep_days``): a promise older than the
Journal keeps dictations goes with them. "Delete all my data" removes the file
(src/privacy_data.py calls ``wipe``), and work that started before that is
thrown away rather than written back.

The settings live in settings.json under ``loose_ends`` (``settings_of``):
they are preferences, so "Delete all my data" leaves them, as it leaves every
other setting.
"""

from __future__ import annotations

import hashlib
import json
import threading
from datetime import date, datetime, timedelta

try:
    import loose_ends as _le
    from atomic_json import write_json_atomic
    from data_paths import data_file
except ImportError:  # imported as src.loose_ends_store
    from src import loose_ends as _le
    from src.atomic_json import write_json_atomic
    from src.data_paths import data_file

FILE = "loose_ends.json"
VERSION = 1
SETTING = "loose_ends"
# On by default on this (frontier) branch only. A release decides for itself.
# Off until James has approved it from pictures (7-8 Dec 2026); the switch is
# Settings > Privacy and data > Find my promises. Flip to True once he says yes.
DEFAULT_ON = False
DEFAULT_NUDGE = True
DEFAULT_MODEL_CHECK = False

MAX_ITEMS = 400
MAX_OPEN = 150
MAX_PATTERNS = 500
MAX_SCANNED = 4000
MAX_SOURCES = 5
FADE_DAYS = 14               # an open promise said longer ago than this, with no date ahead, is "older"
KEEP_CLOSED_DAYS = 30
SAME_WINDOW_DAYS = 21        # two promises this far apart can be the same one
STATES = ("open", "done", "dismissed", "snoozed")

_lock = threading.RLock()
_cache: dict = {}
_generation = [0]
_log = None


def set_log(fn) -> None:
    global _log
    _log = fn


def _say(line: str) -> None:
    try:
        if _log:
            _log(line)
    except Exception:  # noqa: BLE001
        pass


# ── settings ────────────────────────────────────────────────────────────────

def settings_of(stored) -> dict:
    """{"on", "nudge", "model_check"} from settings.json's ``loose_ends``.
    Anything that is not exactly true or false keeps its default."""
    raw = stored.get(SETTING) if isinstance(stored, dict) else None
    raw = raw if isinstance(raw, dict) else {}

    def flag(name, default):
        v = raw.get(name)
        return v if isinstance(v, bool) else default
    return {"on": flag("on", DEFAULT_ON), "nudge": flag("nudge", DEFAULT_NUDGE),
            "model_check": flag("model_check", DEFAULT_MODEL_CHECK)}


def merged_settings(stored, change: dict) -> dict:
    """The ``loose_ends`` value after ``change`` ({"on": False}, ...), or
    raises ValueError for a key or value Waffler does not know."""
    out = settings_of(stored)
    for k, v in (change or {}).items():
        if k not in out or not isinstance(v, bool):
            raise ValueError(k)
        out[k] = v
    return out


# ── time ────────────────────────────────────────────────────────────────────

def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _when(iso) -> datetime | None:
    try:
        d = datetime.fromisoformat(str(iso))
    except (TypeError, ValueError):
        return None
    return d if d.tzinfo else d.astimezone()


def _day(iso) -> date | None:
    try:
        return date.fromisoformat(str(iso)[:10])
    except (TypeError, ValueError):
        return None


# ── the file ────────────────────────────────────────────────────────────────

def _empty() -> dict:
    return {"version": VERSION, "since": "", "items": [], "not_promises": [], "scanned": {},
            "nudged_on": "", "caught_up_at": ""}


def _clean_item(raw) -> dict | None:
    if not isinstance(raw, dict):
        return None
    if not isinstance(raw.get("id"), str) or not isinstance(raw.get("quote"), str) or not raw["quote"].strip():
        return None
    src = raw.get("source") if isinstance(raw.get("source"), dict) else {}
    if src.get("kind") not in ("dictation", "meeting"):
        return None
    item = {
        "id": raw["id"][:40], "quote": raw["quote"][:600], "action": str(raw.get("action") or "")[:200],
        "kind": raw.get("kind") if raw.get("kind") in ("said", "next_step") else "said",
        "source": _clean_source(src),
        "sources": [s for s in (_clean_source(x) for x in raw.get("sources") or [] if isinstance(x, dict))
                    if s][:MAX_SOURCES],
        "said_at": str(raw.get("said_at") or ""), "due": raw.get("due") if _day(raw.get("due")) else None,
        "due_hint": str(raw.get("due_hint") or "")[:60], "person": str(raw.get("person") or "")[:80],
        "state": raw.get("state") if raw.get("state") in STATES else "open",
        "snooze_until": raw.get("snooze_until") if _day(raw.get("snooze_until")) else None,
        "looks_done": raw.get("looks_done") if isinstance(raw.get("looks_done"), dict) else None,
        "created_at": str(raw.get("created_at") or ""), "updated_at": str(raw.get("updated_at") or ""),
        "closed_at": str(raw.get("closed_at") or ""), "key": str(raw.get("key") or ""),
        "pattern": str(raw.get("pattern") or ""), "checked": raw.get("checked") if raw.get("checked") in
        ("rules", "model") else "rules", "cut_left": raw.get("cut_left") is True,
        "cut_right": raw.get("cut_right") is True,
        "prev": raw.get("prev") if isinstance(raw.get("prev"), dict) else None,
        "seen": raw.get("seen") is True,
        "woke_on": raw.get("woke_on") if _day(raw.get("woke_on")) else None,
    }
    return item


def _clean_source(src: dict) -> dict | None:
    kind = src.get("kind")
    if kind == "dictation":
        if not isinstance(src.get("id"), int) or isinstance(src.get("id"), bool):
            return None
    elif kind == "meeting":
        if not isinstance(src.get("id"), str) or not src["id"]:
            return None
    else:
        return None
    out = {"kind": kind, "id": src["id"], "at": str(src.get("at") or "")}
    for k, limit in (("app", 80), ("title", 120), ("segment", 64), ("line", 16)):
        if isinstance(src.get(k), str) and src[k]:
            out[k] = src[k][:limit]
    if isinstance(src.get("start_s"), (int, float)) and not isinstance(src.get("start_s"), bool):
        out["start_s"] = round(float(src["start_s"]), 1)
    return out


def _clean_state(raw) -> dict:
    out = _empty()
    if not isinstance(raw, dict):
        return out
    out["since"] = str(raw.get("since") or "")
    out["nudged_on"] = str(raw.get("nudged_on") or "")[:10]
    out["caught_up_at"] = str(raw.get("caught_up_at") or "")
    out["items"] = [i for i in (_clean_item(x) for x in raw.get("items") or []) if i]
    out["not_promises"] = [{"p": str(x["p"])[:120], "at": str(x.get("at") or "")}
                           for x in raw.get("not_promises") or []
                           if isinstance(x, dict) and isinstance(x.get("p"), str) and x["p"].strip()][-MAX_PATTERNS:]
    scanned = raw.get("scanned")
    if isinstance(scanned, dict):
        out["scanned"] = {k[:80]: str(v)[:32] for k, v in scanned.items() if isinstance(k, str)}
    return out


def _stamp(path):
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _load() -> dict:
    path = data_file(FILE)
    key, stamp = str(path), _stamp(path)
    held = _cache.get(key)
    if held is not None and held[0] == stamp:
        return held[1]
    try:
        state = _clean_state(json.loads(path.read_text(encoding="utf-8-sig"))) if stamp else _empty()
    except Exception:  # noqa: BLE001 - unreadable: start again rather than fail every view
        state = _empty()
    _cache[key] = (stamp, state)
    return state


def _bound(state: dict) -> None:
    """At most MAX_OPEN open and MAX_ITEMS in all: the oldest go first."""
    items = state["items"]
    open_items = [i for i in items if i["state"] in ("open", "snoozed")]
    if len(open_items) > MAX_OPEN:
        drop = {i["id"] for i in sorted(open_items, key=lambda i: i["said_at"])[:len(open_items) - MAX_OPEN]}
        items = [i for i in items if i["id"] not in drop]
    if len(items) > MAX_ITEMS:
        closed = sorted([i for i in items if i["state"] in ("done", "dismissed")], key=lambda i: i["updated_at"])
        drop = {i["id"] for i in closed[:len(items) - MAX_ITEMS]}
        items = [i for i in items if i["id"] not in drop][-MAX_ITEMS:]
    state["items"] = items
    state["not_promises"] = state["not_promises"][-MAX_PATTERNS:]
    if len(state["scanned"]) > MAX_SCANNED:
        state["scanned"] = dict(list(state["scanned"].items())[-MAX_SCANNED:])


def _save(state: dict) -> bool:
    path = data_file(FILE)
    _bound(state)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(path, {"version": VERSION, "since": state["since"], "items": state["items"],
                                 "not_promises": state["not_promises"], "scanned": state["scanned"],
                                 "nudged_on": state["nudged_on"], "caught_up_at": state["caught_up_at"]})
        ok = True
    except Exception as e:  # noqa: BLE001
        _say(f"[loose ends] not saved ({type(e).__name__})")
        ok = False
    _cache[str(path)] = (_stamp(path), state)
    return ok


def generation() -> int:
    """Changes when everything is wiped: work begun before it is not saved."""
    return _generation[0]


def wipe() -> bool:
    """"Delete all my data": the file goes, and so does what is held in
    memory. True when nothing is left."""
    with _lock:
        _generation[0] += 1
        _cache.clear()
        path = data_file(FILE)
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            try:
                write_json_atomic(path, _empty())
            except Exception:  # noqa: BLE001
                return False
        return not path.exists() or _load()["items"] == []


# ── what has been read ──────────────────────────────────────────────────────

def _scan_key(kind: str, sid) -> str:
    return f"{'d' if kind == 'dictation' else 'm'}:{sid}"


def scanned(kind: str, sid) -> str | None:
    with _lock:
        return _load()["scanned"].get(_scan_key(kind, sid))


def mark_scanned(kind: str, sid, fingerprint: str, gen: int | None = None) -> None:
    with _lock:
        if gen is not None and gen != _generation[0]:
            return
        state = _load()
        state["scanned"][_scan_key(kind, sid)] = fingerprint
        _save(state)


def since() -> str:
    with _lock:
        return _load()["since"]


def start_watching(when: str | None = None) -> str:
    """The moment Loose Ends started looking, set once. Returns it."""
    with _lock:
        state = _load()
        if not state["since"]:
            state["since"] = when or now_iso()
            _save(state)
        return state["since"]


def nudged_on() -> str:
    with _lock:
        return _load()["nudged_on"]


def set_nudged(day: str) -> None:
    with _lock:
        state = _load()
        state["nudged_on"] = day[:10]
        _save(state)


def caught_up_at() -> str:
    with _lock:
        return _load()["caught_up_at"]


def set_caught_up(when: str | None = None) -> None:
    with _lock:
        state = _load()
        state["caught_up_at"] = when or now_iso()
        _save(state)


# ── adding ──────────────────────────────────────────────────────────────────

def item_id(source: dict, quote: str) -> str:
    raw = f"{source.get('kind')}\x00{source.get('id')}\x00{_le._fold(quote)}"
    return "le_" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def _pattern_dismissed(state: dict, pattern: str) -> bool:
    if not pattern:
        return False
    return any(p["p"] == pattern for p in state["not_promises"])


def _close_in_time(a: str, b: str, days: int) -> bool:
    da, db = _when(a), _when(b)
    if da is None or db is None:
        return True
    return abs((da - db).total_seconds()) <= days * 86400


def add(found, source: dict, said_at: str, gen: int | None = None) -> list:
    """Keep what src/loose_ends.py found in one source. Returns the ids of
    the promises that are new. A line "Not a promise" taught is left out; a
    promise already kept from the same words is left as it is; the same
    promise said again (in another dictation, or in a meeting and then in its
    notes) joins the one already there."""
    src = _clean_source(source or {})
    if src is None:
        return []
    new_ids = []
    with _lock:
        if gen is not None and gen != _generation[0]:
            return []
        state = _load()
        by_id = {i["id"]: i for i in state["items"]}
        changed = False
        stamp = now_iso()
        for f in found or []:
            if isinstance(f, _le.Found):
                f = f.as_dict()
            if not isinstance(f, dict) or not str(f.get("quote") or "").strip():
                continue
            pattern = str(f.get("pattern") or "")
            if _pattern_dismissed(state, pattern):
                continue
            iid = item_id(src, f["quote"])
            if iid in by_id:
                continue
            key = str(f.get("key") or "")
            twin = None
            for it in state["items"]:
                if it["state"] == "dismissed" or not key or not it["key"]:
                    continue
                if it["state"] == "done" and not _close_in_time(it["closed_at"] or it["updated_at"], stamp, 3):
                    continue
                if _le.same_promise(key, it["key"]) and _close_in_time(it["said_at"], said_at, SAME_WINDOW_DAYS):
                    twin = it
                    break
            if twin is not None:
                _merge(twin, f, src, said_at, stamp)
                changed = True
                continue
            item = {
                "id": iid, "quote": str(f["quote"]).strip()[:600], "action": str(f.get("action") or "")[:200],
                "kind": f.get("kind") if f.get("kind") in ("said", "next_step") else "said",
                "source": src, "sources": [], "said_at": said_at, "due": f.get("due") if _day(f.get("due")) else None,
                "due_hint": str(f.get("due_hint") or "")[:60], "person": str(f.get("person") or "")[:80],
                "state": "open", "snooze_until": None, "looks_done": None, "created_at": stamp,
                "updated_at": stamp, "closed_at": "", "key": key, "pattern": pattern,
                "checked": "model" if (f.get("extra") or {}).get("checked") == "model" else "rules",
                "cut_left": f.get("cut_left") is True, "cut_right": f.get("cut_right") is True,
                "prev": None, "seen": False, "woke_on": None,
            }
            state["items"].append(item)
            by_id[iid] = item
            new_ids.append(iid)
            changed = True
        if changed:
            _save(state)
    return new_ids


def _merge(twin: dict, f: dict, src: dict, said_at: str, stamp: str) -> None:
    """The same promise again: one more source, and anything it adds."""
    known = {(s["kind"], s["id"]) for s in [twin["source"]] + twin["sources"]}
    if (src["kind"], src["id"]) not in known and len(twin["sources"]) < MAX_SOURCES:
        twin["sources"].append(src)
    # The person's own words beat a line of a meeting's notes.
    if twin["kind"] == "next_step" and f.get("kind") == "said":
        old = twin["source"]
        twin["source"], twin["quote"], twin["kind"] = src, str(f["quote"]).strip()[:600], "said"
        twin["sources"] = [s for s in twin["sources"] if (s["kind"], s["id"]) != (src["kind"], src["id"])]
        if (old["kind"], old["id"]) not in {(s["kind"], s["id"]) for s in twin["sources"]}:
            twin["sources"].insert(0, old)
        twin["sources"] = twin["sources"][:MAX_SOURCES]
    if not twin["due"] and _day(f.get("due")):
        twin["due"], twin["due_hint"] = f["due"], str(f.get("due_hint") or "")[:60]
    if not twin["person"] and f.get("person"):
        twin["person"] = str(f["person"])[:80]
    twin["updated_at"] = stamp


# ── answers ─────────────────────────────────────────────────────────────────

ANSWERS = ("done", "not_promise", "snooze", "reopen", "undo", "looks_done_yes", "looks_done_no", "seen")


def answer(iid: str, action: str, until: str | None = None, today: date | None = None) -> dict:
    """What the person said about one promise. {"ok": True, "item"} or
    {"ok": False, "error": one sentence}."""
    if action not in ANSWERS:
        return {"ok": False, "error": "That isn't something Waffler knows how to do."}
    with _lock:
        state = _load()
        item = next((i for i in state["items"] if i["id"] == iid), None)
        if item is None:
            return {"ok": False, "error": "That one has gone already."}
        stamp = now_iso()
        today = today or date.today()
        before = {k: item[k] for k in ("state", "snooze_until", "closed_at", "looks_done", "woke_on")}
        if action == "undo":
            prev = item.get("prev")
            if not prev:
                return {"ok": False, "error": "There's nothing to undo."}
            if item["state"] == "dismissed" and item["pattern"]:
                state["not_promises"] = [p for p in state["not_promises"] if p["p"] != item["pattern"]]
            for k, v in prev.items():
                item[k] = v
            item["prev"] = None
        elif action == "done" or action == "looks_done_yes":
            item.update(state="done", closed_at=stamp, snooze_until=None)
        elif action == "not_promise":
            item.update(state="dismissed", closed_at=stamp, snooze_until=None)
            if item["pattern"] and not _pattern_dismissed(state, item["pattern"]):
                state["not_promises"].append({"p": item["pattern"], "at": stamp})
        elif action == "snooze":
            d = _day(until)
            if d is None or d <= today:
                return {"ok": False, "error": "Pick a day after today."}
            if d > today + timedelta(days=366):
                return {"ok": False, "error": "Pick a day within the next year."}
            item.update(state="snoozed", snooze_until=d.isoformat(), woke_on=None)
        elif action == "reopen":
            item.update(state="open", closed_at="", snooze_until=None, woke_on=None)
        elif action == "looks_done_no":
            item["looks_done"] = {**(item["looks_done"] or {}), "declined": True}
        elif action == "seen":
            item["seen"] = True
        if action not in ("undo", "seen"):
            item["prev"] = before
        item["updated_at"] = stamp
        _save(state)
        return {"ok": True, "item": dict(item)}


def suggest_done(iid: str, quote: str, source: dict) -> bool:
    """A later dictation or meeting looks as if it kept this promise: say so
    ("Looks done?"), never close it. Once declined, not asked again for the
    same promise."""
    src = _clean_source(source or {})
    if src is None or not quote:
        return False
    with _lock:
        state = _load()
        item = next((i for i in state["items"] if i["id"] == iid), None)
        if item is None or item["state"] not in ("open", "snoozed"):
            return False
        if item["looks_done"] and item["looks_done"].get("declined"):
            return False
        if item["looks_done"] and item["looks_done"].get("quote") == quote[:400]:
            return False
        item["looks_done"] = {"quote": quote.strip()[:400], "source": src, "at": now_iso()}
        item["updated_at"] = now_iso()
        _save(state)
        return True


def open_items() -> list:
    with _lock:
        return [dict(i) for i in _load()["items"] if i["state"] in ("open", "snoozed")]


def get(iid: str) -> dict | None:
    with _lock:
        item = next((i for i in _load()["items"] if i["id"] == iid), None)
        return dict(item) if item else None


# ── keeping it small and private ────────────────────────────────────────────

def prune(keep_days: int = 0, now: datetime | None = None, gone_sources=None) -> int:
    """Promises older than the Journal keeps dictations (``keep_days``, 0 =
    for ever), done or dismissed ones past KEEP_CLOSED_DAYS, and promises
    whose every source was deleted (``gone_sources``: a set of (kind, id))
    go. So does a promise whose main source was deleted even when it was said
    elsewhere too: its words are that source's (``_merge`` keeps one quote),
    so they go with it, and the sources left are read again (``scanned`` is
    forgotten for them) to find the promise in their own words. Returns how
    many went."""
    now = now or datetime.now().astimezone()
    gone = set(gone_sources or ())
    with _lock:
        state = _load()
        keep = []
        for it in state["items"]:
            said = _when(it["said_at"])
            if keep_days and said is not None and now - said > timedelta(days=keep_days):
                continue
            closed = _when(it["closed_at"])
            if it["state"] in ("done", "dismissed") and closed is not None and \
                    now - closed > timedelta(days=KEEP_CLOSED_DAYS):
                continue
            if gone:
                srcs = [it["source"]] + it["sources"]
                left = [s for s in srcs if (s["kind"], s["id"]) not in gone]
                if not left:
                    continue
                if (it["source"]["kind"], it["source"]["id"]) in gone:
                    # The quote is the deleted source's words (a dictation the
                    # person deleted must not live on as a meeting's line, nor
                    # reach the AI connector when dictations are kept from it).
                    for s in left:
                        state["scanned"].pop(_scan_key(s["kind"], s["id"]), None)
                    continue
                if len(left) != len(srcs):
                    it["source"], it["sources"] = left[0], left[1:]
            keep.append(it)
        dropped = len(state["items"]) - len(keep)
        if dropped or gone:
            state["items"] = keep
            _save(state)
        return dropped


def refresh_source(kind: str, sid, still_said) -> int:
    """A dictation or meeting was read again because its words changed: its
    open promises whose words are no longer there (``still_said(quote)`` is
    False) go. Returns how many went."""
    with _lock:
        state = _load()
        keep, dropped = [], 0
        for it in state["items"]:
            if it["state"] in ("open", "snoozed") and it["source"]["kind"] == kind and \
                    it["source"]["id"] == sid and not still_said(it["quote"]):
                # Words the person took out of it go, even when the promise was
                # said elsewhere too (as prune: those sources are read again).
                for s in it["sources"]:
                    state["scanned"].pop(_scan_key(s["kind"], s["id"]), None)
                dropped += 1
                continue
            keep.append(it)
        if dropped:
            state["items"] = keep
            _save(state)
        return dropped


def restart_watching(when: str | None = None) -> str:
    """Loose Ends was switched off and on again: it looks from now, never at
    what was said while it was off."""
    with _lock:
        state = _load()
        state["since"] = when or now_iso()
        _save(state)
        return state["since"]


# ── the list as the page shows it ───────────────────────────────────────────

def _group_of(item: dict, today: date) -> str:
    due = _day(item["due"])
    if item["state"] == "snoozed":
        return "today"                                 # it came back today because the person asked
    if due is None:
        return "nodate"
    if due <= today:
        return "today"
    week_end = today + timedelta(days=6 - today.weekday())
    if due <= week_end:
        return "week"
    return "later"


def _faded(item: dict, today: date) -> bool:
    if item["state"] == "snoozed":
        return False
    due = _day(item["due"])
    said = _when(item["said_at"])
    said_day = said.date() if said else today
    if due is not None:
        return (today - due).days > FADE_DAYS
    return (today - said_day).days > FADE_DAYS


def view(today: date | None = None, keep_days: int = 0) -> dict:
    """{"groups": {"today", "week", "later", "nodate"}: [items], "older": [items],
    "open": how many, "snoozed": how many waiting, "recent": closed in the
    last day (for Undo)}. A snoozed promise whose day has come is open again."""
    today = today or date.today()
    if keep_days:
        prune(keep_days)
    with _lock:
        state = _load()
        woke = False
        for it in state["items"]:
            if it["state"] == "snoozed" and _day(it["snooze_until"]) and _day(it["snooze_until"]) <= today:
                it["state"] = "open"
                it["woke_on"] = today.isoformat()
                woke = True
        if woke:
            _save(state)
        groups = {"today": [], "week": [], "later": [], "nodate": []}
        older, waiting = [], 0
        for it in state["items"]:
            if it["state"] == "snoozed":
                waiting += 1
                continue
            if it["state"] != "open":
                continue
            row = dict(it)
            if _faded(it, today):
                older.append(row)
                continue
            groups[_group_of(it, today) if not it.get("woke_on") else "today"].append(row)
        for rows in groups.values():
            rows.sort(key=lambda r: r["said_at"], reverse=True)       # newest first...
            rows.sort(key=lambda r: r["due"] or "9999")               # ...within the soonest due
        older.sort(key=lambda r: r["said_at"], reverse=True)
        recent = [dict(i) for i in state["items"] if i["state"] in ("done", "dismissed")
                  and _when(i["closed_at"]) and datetime.now().astimezone() - _when(i["closed_at"]) < timedelta(days=1)]
        return {"groups": groups, "older": older, "open": sum(len(v) for v in groups.values()),
                "snoozed": waiting, "recent": recent}


# ── for the AI connector (another process: reads only) ──────────────────────

def read_only(state_filter: str = "open") -> list:
    """Every promise in the file as it is on disk now, never writing. For
    src/claude_connector.py, which runs as a process of its own."""
    try:
        raw = json.loads(data_file(FILE).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return []
    items = _clean_state(raw)["items"]
    if state_filter == "all":
        return items
    if state_filter == "done":
        return [i for i in items if i["state"] == "done"]
    return [i for i in items if i["state"] in ("open", "snoozed")]
