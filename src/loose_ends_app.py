"""Loose Ends in the app: when to look, what Home shows, the morning reminder,
Draft it, and "Look back 14 days".

src/loose_ends.py finds promises in a text and src/loose_ends_store.py keeps
them. This module is the glue, and the only part app.py and the meetings
engine call:

  start(...)             once, from app.py main(): what it needs from the app
                         (settings, the meetings engine, the pill, the window)
  after_dictation(item)  app.py, when a dictation is saved to the Journal
  after_meeting(store, note_id)
                         src/meetings/service.py, when a meeting's notes are
                         written
  handle(action, args)   the window's one bridge call (Api.loose_ends):
                         "view", "answer", "draft", "source", "catch_up",
                         "settings"
  on_pill_action(action) the morning reminder's "Show"

Every entry point returns at once and never raises: the reading is done on
one background thread of its own, so a dictation or a meeting never waits for
Loose Ends and a failure in it is logged (its kind, never a word) and
forgotten. Nothing is read while Loose Ends is switched off, and switching it
back on looks only at what is said from then on.

Only the person's own words are read: a dictation is theirs; in a meeting only
the lines from their microphone that are not another voice in the room
("Me"), and the next steps the notes give to "Me" or to the name of their own
voice. Nothing here sends anything anywhere: Draft it shows a draft for the
person to copy, and the optional double-check (off by default) asks only the
writing model the person already uses for that kind of text.
"""

from __future__ import annotations

import importlib
import json
import queue
import re
import threading
import time
from datetime import date, datetime, timedelta

try:
    import loose_ends as _le
    import loose_ends_store as _st
    from data_paths import data_file
except ImportError:  # imported as src.loose_ends_app
    from src import loose_ends as _le
    from src import loose_ends_store as _st
    from src.data_paths import data_file

NUDGE_KIND = "loose_ends_morning"        # src/notifier.py: a tip, so it waits for a quiet moment
SHOW_ACTION = "loose_ends_show"          # the reminder's button (app.py _on_toast_action)
NUDGE_FROM_HOUR, NUDGE_UNTIL_HOUR = 5, 15
NUDGE_DELAY_S = 6.0                      # after a dictation, so its own pill has gone
NUDGE_RETRIES = 3
NUDGE_RETRY_S = 120.0
CATCH_UP_DAYS = 14
SWEEP_EVERY_S = 10 * 60
START_SWEEP_DELAY_S = 40.0
MAX_SWEEP_DICTATIONS = 300
MAX_SWEEP_MEETINGS = 60
MAX_MEETING_CHARS = 200_000
QUEUE_MAX = 300


class _Context:
    """What the app hands over in start(). Every one is optional, so the tests
    (and a copy of Waffler with no window) run without them."""

    def __init__(self):
        self.read_settings = lambda: {}
        self.store_setting = None           # (key, value): settings.json, under app.py's lock
        self.meetings = lambda: None        # the running meetings engine (Service) or None
        self.pipeline = lambda: None        # the dictation pipeline: its pill and notifier
        self.post_js = lambda script: False
        self.log = lambda line: None
        self.try_command = None             # Api.try_command(text, instruction): Draft it's model
        self.writer_ready = lambda: False   # Api.try_it_status()["ready"]
        self.try_it_hooks = None            # Api._try_it_hooks(purpose): the dictation's writer, for the check
        self.started = False


_ctx = _Context()
_lock = threading.RLock()
_queue: "queue.Queue" = queue.Queue(maxsize=QUEUE_MAX)
_worker = None
_last_sweep = [0.0]
_catching_up = threading.Event()
_nudge_pending = threading.Event()


def _say(line: str) -> None:
    try:
        _ctx.log(line)
    except Exception:  # noqa: BLE001
        pass


def start(hooks: dict | None = None, **more) -> None:
    """Called once by app.py main() with the app's own functions (see
    _Context), as a dict or as keywords. Starts nothing heavy: a first tidy
    and look-round comes a little later, on the background thread."""
    try:
        hooks = {**(hooks or {}), **more}
        for k, v in hooks.items():
            if hasattr(_ctx, k) and v is not None:
                setattr(_ctx, k, v)
        _ctx.started = True
        _st.set_log(_say)
        if settings()["on"]:
            _st.start_watching()
        _later(START_SWEEP_DELAY_S, lambda: soon(_sweep, True))
    except Exception as e:  # noqa: BLE001
        _say(f"[loose ends] not started ({type(e).__name__})")


def _later(seconds: float, fn) -> None:
    """Run ``fn`` once, ``seconds`` from now, on a thread that never keeps
    Waffler from quitting."""
    t = threading.Timer(seconds, fn)
    t.daemon = True
    t.start()


def settings() -> dict:
    try:
        return _st.settings_of(_ctx.read_settings() or {})
    except Exception:  # noqa: BLE001
        return _st.settings_of({})


def _keep_days() -> int:
    try:
        try:
            import privacy_data
        except ImportError:
            from src import privacy_data
        return privacy_data.history_keep_days(_ctx.read_settings() or {})
    except Exception:  # noqa: BLE001
        return 0


# ── the background thread ───────────────────────────────────────────────────

def _run():
    while True:
        fn, args = _queue.get()
        try:
            fn(*args)
        except Exception as e:  # noqa: BLE001
            _say(f"[loose ends] work failed ({type(e).__name__})")
        finally:
            _queue.task_done()


def soon(fn, *args) -> None:
    """Run ``fn(*args)`` on Loose Ends' thread. Never blocks and never
    raises: when the queue is full the work is dropped (the next sweep picks
    up anything it missed)."""
    global _worker
    try:
        with _lock:
            if _worker is None or not _worker.is_alive():
                _worker = threading.Thread(target=_run, daemon=True, name="LooseEnds")
                _worker.start()
        _queue.put_nowait((fn, args))
    except Exception as e:  # noqa: BLE001
        _say(f"[loose ends] work dropped ({type(e).__name__})")


def wait_idle(timeout: float = 10.0) -> bool:
    """For tests: True once the queued work is done."""
    done = threading.Event()
    soon(done.set)
    return done.wait(timeout)


def _changed(**extra) -> None:
    try:
        _ctx.post_js("window.waffler_loose_ends_changed && window.waffler_loose_ends_changed("
                     + json.dumps(extra) + ")")
    except Exception:  # noqa: BLE001
        pass


# ── dictations ──────────────────────────────────────────────────────────────

def _local_dt(stamp) -> datetime:
    try:
        d = datetime.fromisoformat(str(stamp))
    except (TypeError, ValueError):
        return datetime.now().astimezone()
    return d if d.tzinfo else d.astimezone()


def _words_of(entry: dict) -> str:
    for k in ("edited_text", "styled", "text"):
        v = entry.get(k)
        if isinstance(v, str) and v.strip():
            return v
    return ""


def _is_own_dictation(entry) -> bool:
    """A dictation the person made into another app: not a failed take, a
    rewrite of selected text, a spoken command, or the setup practice."""
    return (isinstance(entry, dict) and not entry.get("failed")
            and entry.get("kind") not in ("transform", "command")
            and entry.get("source") != "setup"
            and isinstance(entry.get("id"), int) and not isinstance(entry.get("id"), bool)
            and bool(_words_of(entry).strip()))


def after_dictation(item) -> None:
    """A dictation was saved to the Journal. Never raises, never waits: what
    is needed is copied and read on Loose Ends' thread."""
    try:
        if not settings()["on"] or not _is_own_dictation(item):
            return
        entry = {k: item.get(k) for k in ("id", "timestamp", "text", "styled", "edited_text", "app",
                                          "category", "lang", "kind", "failed", "source")}
        soon(_scan_dictation, entry, True)
    except Exception as e:  # noqa: BLE001
        _say(f"[loose ends] dictation not looked at ({type(e).__name__})")


def _dictation_ask():
    """The person's own dictation writer, for the optional double-check, or None."""
    try:
        if not settings()["model_check"] or not _ctx.try_it_hooks or not _ctx.writer_ready():
            return None
        hooks = _ctx.try_it_hooks("loose_ends")
        chat, record = hooks["chat"], hooks.get("record_usage")

        def ask(system, user):
            reply = chat(system, user, max_tokens=600, temperature=0.0, deadline=time.monotonic() + 20,
                         purpose="loose_ends")
            if record:
                try:
                    record(reply)
                except Exception:  # noqa: BLE001
                    pass
            return getattr(reply, "text", "") or ""
        return ask
    except Exception:  # noqa: BLE001
        return None


def _scan_dictation(entry: dict, live: bool = False) -> int:
    """Read one dictation. Returns how many promises are new."""
    if not _is_own_dictation(entry) or not settings()["on"]:
        return 0
    gen = _st.generation()
    words = _words_of(entry)
    fingerprint = _le.text_hash(words)
    seen = _st.scanned("dictation", entry["id"])
    if seen == fingerprint:
        return 0
    if seen is not None:          # its words changed (Edit text, Redo): promises no longer in them go
        _st.refresh_source("dictation", entry["id"], lambda q: _le._fold(q) in _le._fold(words))
    said = _local_dt(entry.get("timestamp"))
    lang = entry.get("lang") or (_ctx.read_settings() or {}).get("language") or "en"
    found = _le.find(words, said, lang, "dictation")
    if found:
        found = _le.model_check(found, _dictation_ask())
    source = {"kind": "dictation", "id": entry["id"], "at": said.isoformat(timespec="seconds")}
    if isinstance(entry.get("app"), str) and entry["app"]:
        source["app"] = entry["app"]
    new = _st.add(found, source, said.isoformat(timespec="seconds"), gen) if found else []
    _check_kept(words, source, said, skip_ids=set(new))
    _st.mark_scanned("dictation", entry["id"], fingerprint, gen)
    if new or found:
        _changed(new=len(new))
    if live:
        _schedule_nudge()
    return len(new)


def _check_kept(words: str, source: dict, said: datetime, skip_ids=()) -> None:
    """Does this text say an open promise was kept? Then it is "Looks done?"."""
    for it in _st.open_items():
        if it["id"] in skip_ids:
            continue
        if (it["source"]["kind"], it["source"]["id"]) == (source["kind"], source["id"]):
            continue
        made = _local_dt(it["said_at"])
        if made > said:
            continue
        quote = _le.looks_done(it["action"], it["person"], words)
        if quote and _st.suggest_done(it["id"], quote, source):
            _changed(looks_done=1)


# ── meetings ────────────────────────────────────────────────────────────────

def _engine(name: str):
    """One of the meetings engine's modules, however the engine was imported."""
    try:
        return importlib.import_module(f"src.meetings.{name}")
    except ImportError:
        return importlib.import_module(f"meetings.{name}")


def after_meeting(store, note_id) -> None:
    """A meeting's notes were written (src/meetings/service.py). Never
    raises, never waits."""
    try:
        if not settings()["on"] or not isinstance(note_id, str) or store is None:
            return
        soon(_scan_meeting, store, note_id)
    except Exception as e:  # noqa: BLE001
        _say(f"[loose ends] meeting not looked at ({type(e).__name__})")


def _mine(store, note_id: str, segments: list) -> tuple[list, list]:
    """(the person's own lines, the names of their own voice). A line is
    theirs when it came from their microphone and is not another voice in
    the room (src/meetings/speakers.py: "Me")."""
    try:
        sp = _engine("speakers")
        table = sp.rows(store, note_id)
    except Exception:  # noqa: BLE001
        sp, table = None, {}
    names = []
    for row in table.values():
        if row.get("me") and row.get("name"):
            names.append(row["name"])
    out = []
    for s in segments:
        if s.get("source") != "mic":
            continue
        sid = s.get("speaker") or ""
        if sid and sp is not None:
            root = sp._root(table, sid)
            row = table.get(root)
            if row is not None and not row.get("me"):
                continue                               # someone else at the same microphone
        out.append(s)
    return out, names


def _others(store, note_id: str) -> list:
    """The other people in a meeting, by name."""
    names = []
    try:
        for p in _engine("people").people(store, note_id):
            if p.get("name") and not p.get("me"):
                names.append(p["name"])
    except Exception:  # noqa: BLE001
        pass
    return names


def _my_attendee_names(store, note_id: str) -> list:
    try:
        return [p["name"] for p in _engine("people").people(store, note_id) if p.get("me") and p.get("name")]
    except Exception:  # noqa: BLE001
        return []


def _meeting_fingerprint(note: dict, segments: list) -> str:
    last = segments[-1]["id"] if segments else ""
    return _le.text_hash(f"{note.get('summary') or ''}\x00{len(segments)}\x00{last}")


def _scan_meeting(store, note_id: str) -> int:
    if not settings()["on"]:
        return 0
    gen = _st.generation()
    note = store.get_note(note_id)
    if not note or note.get("deleted") or note.get("status") in ("recording", "processing"):
        return 0
    # Only a meeting whose audio came through this computer (a recording, or a
    # file the person imported here, both start a session) is read for
    # promises. An imported transcript (Granola, a meeting an AI assistant
    # filed through the Claude link, or one synced in from the account) can
    # label any line "Me", so its words are not taken as the person's own
    # (security review 8 Dec 2026, S2-8).
    if not note.get("sessions"):
        return 0
    segments = store.segments(note_id)
    fingerprint = _meeting_fingerprint(note, segments)
    if _st.scanned("meeting", note_id) == fingerprint:
        return 0
    started = _local_dt(note.get("created_at"))
    title = note.get("title") or ""
    others = _others(store, note_id)
    mine, my_voice_names = _mine(store, note_id, segments)
    lang = (store.settings() or {}).get("language") or "en"
    found_rows = []                                    # (Found, source)
    # Their own lines: consecutive lines from them in one recording, read as one turn.
    turn: list = []

    def flush():
        if not turn:
            return
        text, spans, pos = "", [], 0
        for s in turn:
            piece = str(s.get("text") or "").strip()
            if not piece:
                continue
            if text:
                text += " "
            spans.append((len(text), len(text) + len(piece), s))
            text += piece
        if not text or len(text) > MAX_MEETING_CHARS:
            return
        said_base = started + timedelta(seconds=float(turn[0].get("start_s") or 0))
        for f in _le.find(text, said_base, lang, "meeting"):
            seg = next((s for a, b, s in spans if a <= f.start < b), turn[0])
            if not f.person and len(others) == 1:
                f.person = others[0]
                f.key = _le.promise_key(f.action, f.person)
            src = {"kind": "meeting", "id": note_id, "title": title, "segment": str(seg.get("id") or ""),
                   "start_s": float(seg.get("start_s") or 0), "line": "said",
                   "at": (started + timedelta(seconds=float(seg.get("start_s") or 0))).isoformat(timespec="seconds")}
            found_rows.append((f, src))

    last = None
    for s in mine:
        key = s.get("session_n")
        if turn and (key != last or float(s.get("start_s") or 0) - float(turn[-1].get("end_s") or 0) > 8.0):
            flush()
            turn = []
        turn.append(s)
        last = key
    flush()
    # Their next steps in the notes.
    my_names = my_voice_names + _my_attendee_names(store, note_id)
    links = {}
    try:
        links = _engine("links").for_note(store, note_id)
    except Exception:  # noqa: BLE001
        links = {}
    for f in _le.my_next_steps(note.get("summary") or "", my_names, said_at=started):
        if not f.person and len(others) == 1:
            f.person = others[0]
            f.key = _le.promise_key(f.action, f.person)
        src = {"kind": "meeting", "id": note_id, "title": title, "line": "next_step",
               "at": started.isoformat(timespec="seconds")}
        try:
            lk = _engine("links").line_key(f.quote)
            hit = next(iter(links.get(lk) or []), None) or next(
                (v[0] for k, v in links.items() if v and lk and (lk in k or k in lk)), None)
            if hit:
                src["segment"], src["start_s"] = str(hit.get("id") or ""), float(hit.get("start_s") or 0)
        except Exception:  # noqa: BLE001
            pass
        found_rows.append((f, src))
    if found_rows:
        ask = _meeting_ask(store)
        if ask is not None:
            checked = _le.model_check([f for f, _s in found_rows], ask)
            keep = {id(f) for f in checked}
            found_rows = [(f, s) for f, s in found_rows if id(f) in keep]
    new = []
    for f, src in found_rows:
        new += _st.add([f], src, src["at"], gen)
    # Did they say in this meeting that something was done?
    said_text = " ".join(str(s.get("text") or "") for s in mine)[:MAX_MEETING_CHARS]
    if said_text:
        _check_kept(said_text, {"kind": "meeting", "id": note_id, "title": title,
                                "at": started.isoformat(timespec="seconds")},
                    started + timedelta(seconds=float(note.get("duration_s") or 0)), skip_ids=set(new))
    _st.mark_scanned("meeting", note_id, fingerprint, gen)
    if found_rows:
        _changed(new=len(new))
    return len(new)


def _meeting_ask(store):
    """The meetings' own writer, for the optional double-check, or None."""
    try:
        if not settings()["model_check"]:
            return None
        llm = _engine("llm")
        svc = _ctx.meetings()
        backend = getattr(svc, "llm_backend", None) if svc is not None else None
        stored = store.settings()
        if backend is None and not llm.can_write(stored):
            return None

        def ask(system, user):
            return llm.complete(system, [{"role": "user", "content": user}], stored, max_tokens=800,
                                backend=backend, background=True, temperature=0.0, fall_back=False)
        return ask
    except Exception:  # noqa: BLE001
        return None


# ── looking round: what the hooks may have missed, and what was deleted ──────

def _history() -> list | None:
    """The Journal as it is on disk now, read only. None when it cannot be
    read (then nothing is decided from it)."""
    path = data_file("history.json")
    try:
        if not path.exists():
            return []
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, list) else None
    except Exception:  # noqa: BLE001
        return None


def _sweep(force: bool = False, since_iso: str | None = None) -> int:
    """Read what was missed since Loose Ends started looking (a meeting with
    no notes, a dictation sent again later), drop promises whose dictation or
    meeting was deleted, and apply the Journal's retention. Rate-limited."""
    now = time.monotonic()
    if not force and _last_sweep[0] and now - _last_sweep[0] < SWEEP_EVERY_S:
        return 0
    _last_sweep[0] = now
    if not settings()["on"]:
        return 0
    since = since_iso or _st.since() or _st.start_watching()
    found = 0
    history = _history()
    gone = set()
    if history is not None:
        ids = {h.get("id") for h in history if isinstance(h, dict)}
        for it in _st.open_items():
            for s in [it["source"]] + it["sources"]:
                if s["kind"] == "dictation" and s["id"] not in ids:
                    gone.add(("dictation", s["id"]))
        recent = [h for h in history if _is_own_dictation(h) and str(h.get("timestamp") or "") >= since[:19]]
        for entry in recent[-MAX_SWEEP_DICTATIONS:]:
            found += _scan_dictation(entry)
    svc = _ctx.meetings()
    store = getattr(svc, "store", None) if svc is not None else None
    if store is not None:
        try:
            for it in _st.open_items():
                for s in [it["source"]] + it["sources"]:
                    if s["kind"] == "meeting":
                        note = store.get_note(s["id"])
                        if not note or note.get("deleted"):
                            gone.add(("meeting", s["id"]))
            utc_since = _local_dt(since).astimezone().isoformat()
            me = _team_me(store)
            for n in store.list_notes(limit=MAX_SWEEP_MEETINGS, from_date=_utc(utc_since)):
                # A team meeting someone else added: its "Me" is them, so its promises are not this person's.
                if n.get("space") == "team" and not (me and n.get("added_by_id") == me):
                    continue
                if n.get("segment_count") and n.get("status") == "ready":
                    found += _scan_meeting(store, n["id"])
        except Exception as e:  # noqa: BLE001
            _say(f"[loose ends] meetings not looked round ({type(e).__name__})")
    _st.prune(_keep_days(), gone_sources=gone)
    if gone:
        _changed(gone=len(gone))
    return found


def _team_me(store) -> str:
    """The person's own id in their team (src/meetings/team_space.py), or ""."""
    try:
        try:
            from src.meetings import team_space
        except ImportError:
            from meetings import team_space
        return (team_space.current(store) or {}).get("me_id", "")
    except Exception:  # noqa: BLE001
        return ""


def _utc(iso: str) -> str:
    try:
        from datetime import timezone
        return datetime.fromisoformat(iso).astimezone(timezone.utc).isoformat(timespec="milliseconds")
    except (TypeError, ValueError):
        return iso


def catch_up(days: int = CATCH_UP_DAYS) -> dict:
    """"Look back 14 days": read the dictations and meetings of the last
    ``days`` days once, read only (nothing in the Journal or the meetings is
    changed). Runs on Loose Ends' thread; the window hears when it is done."""
    if not settings()["on"]:
        return {"ok": False, "error": "Switch Loose Ends on first."}
    if _catching_up.is_set():
        return {"ok": True, "started": False, "busy": True}
    _catching_up.set()

    def run():
        try:
            since = (datetime.now().astimezone() - timedelta(days=days)).isoformat(timespec="seconds")
            before = len(_st.open_items())
            _sweep(force=True, since_iso=since)
            _st.set_caught_up()
            _changed(caught_up=max(0, len(_st.open_items()) - before))
        finally:
            _catching_up.clear()
    soon(run)
    return {"ok": True, "started": True}


# ── the morning reminder ────────────────────────────────────────────────────

def _worth_reminding(today: date) -> tuple[int, int]:
    """(due today or back today, worth a reminder in all): open promises due
    today or before, back today from Remind me, or new since the last
    reminder. Old promises with no date never bring a reminder by themselves."""
    last = _st.nudged_on()
    due, worth = 0, 0
    for g, rows in _st.view(today)["groups"].items():
        for r in rows:
            if g == "today":
                due += 1
                worth += 1
            elif not last or str(r.get("created_at") or "")[:10] >= last:
                worth += 1
    return due, worth


def _busy() -> bool:
    """Dictating, sending a dictation, or recording a meeting: never then."""
    try:
        p = _ctx.pipeline()
        if p is not None:
            if getattr(p, "is_recording", False):
                return True
            wd = getattr(p, "_watchdog", None)
            if wd is not None and wd.current_run() is not None:
                return True
        svc = _ctx.meetings()
        if svc is not None and svc.state().get("recording"):
            return True
    except Exception:  # noqa: BLE001
        return True
    return False


def nudge_text(due: int, worth: int) -> str:
    """The reminder's words: six at most, as every pill (src/pill.py)."""
    if due:
        return f"{due} loose end{'s' if due != 1 else ''} for today"
    return f"{worth} loose end{'s' if worth != 1 else ''} to look at"


def maybe_nudge(now: datetime | None = None) -> bool:
    """Show the morning reminder if it is due: switched on, a morning, not
    shown yet today, something worth it, and a quiet moment. True when shown."""
    now = now or datetime.now()
    s = settings()
    if not s["on"] or not s["nudge"]:
        return False
    if not NUDGE_FROM_HOUR <= now.hour < NUDGE_UNTIL_HOUR:
        return False
    today = now.date()
    if _st.nudged_on() == today.isoformat():
        return False
    if _busy():
        return False
    due, worth = _worth_reminding(today)
    if not worth:
        return False
    p = _ctx.pipeline()
    if p is None:
        return False
    try:
        if not p._toast_allowed(NUDGE_KIND):
            return False
        try:
            try:
                import notifier as _nt
            except ImportError:
                from src import notifier as _nt
            tip = _nt.tip_buttons(NUDGE_KIND)
        except Exception:  # noqa: BLE001
            tip = []
        p._show_toast_safe("info", nudge_text(due, worth),
                           "Things you said you'd do, from your dictations and meetings. Open Waffler to see them.",
                           buttons=[{"label": "Show", "action": SHOW_ACTION}] + tip, timeout=12, reposition=True)
        _st.set_nudged(today.isoformat())
        return True
    except Exception as e:  # noqa: BLE001
        _say(f"[loose ends] reminder not shown ({type(e).__name__})")
        return False


def _schedule_nudge() -> None:
    """After a dictation: a few seconds later (its own pill goes first), and
    again a little later if the moment was not quiet."""
    if _nudge_pending.is_set():
        return
    s = settings()
    if not s["on"] or not s["nudge"] or _st.nudged_on() == date.today().isoformat():
        return
    _nudge_pending.set()

    def attempt(left):
        try:
            if maybe_nudge() or left <= 0 or _st.nudged_on() == date.today().isoformat():
                _nudge_pending.clear()
                return
            _later(NUDGE_RETRY_S, lambda: attempt(left - 1))
        except Exception:  # noqa: BLE001
            _nudge_pending.clear()
    _later(NUDGE_DELAY_S, lambda: attempt(NUDGE_RETRIES))


def on_pill_action(action) -> None:
    """The reminder's "Show": Waffler's window, on Home, at the list."""
    try:
        if action != SHOW_ACTION:
            return
        p = _ctx.pipeline()
        if p is not None and hasattr(p, "_show_journal"):
            p._show_journal()
        _ctx.post_js("window.waffler_loose_ends_focus && window.waffler_loose_ends_focus()")
    except Exception as e:  # noqa: BLE001
        _say(f"[loose ends] reminder answer failed ({type(e).__name__})")


# ── Draft it ────────────────────────────────────────────────────────────────

def _when_said(item: dict, today: date | None = None) -> str:
    today = today or date.today()
    d = _local_dt(item.get("said_at"))
    days = (today - d.date()).days
    if days <= 0:
        return "today"
    if days == 1:
        return "yesterday"
    if days < 7:
        return "on " + d.strftime("%A")
    return f"on {d.day} {d.strftime('%B')}"


def _source_phrase(item: dict) -> str:
    src = item.get("source") or {}
    if src.get("kind") == "meeting":
        return "in " + (f"our call, “{src['title']}”" if src.get("title") else "our call")
    return ""


def template_draft(item: dict, today: date | None = None) -> str:
    """A plain start made on this computer, when no writing model is set up:
    the promise in the person's words, turned to look back at it."""
    quote = " ".join(str(item.get("action") or item.get("quote") or "").split()).rstrip(".")
    said = re.sub(r"^(?:you|your)\b", "you", quote)
    person = (item.get("person") or "").split()[0] if item.get("person") else ""
    hello = f"Hi {person}," if person else "Hi,"
    when = _when_said(item, today)
    where = _source_phrase(item)
    lead = f"Following up on what I said {when}" + (f" {where}" if where else "")
    body = f"{lead}: I said I'd {said[0].lower() + said[1:] if said else 'get back to you'}."
    return f"{hello}\n\n{body} [Add your update here.]\n\nThanks,"


def draft(iid: str) -> dict:
    """A short follow-up for one promise, for the person to read, change and
    copy. Never sent anywhere. With a writing model set up it is written by
    that model, the way Command mode drafts; otherwise it is a plain start
    made here."""
    item = _st.get(iid)
    if item is None:
        return {"ok": False, "error": "That one has gone already."}
    if _ctx.try_command is not None:
        try:
            ready = bool(_ctx.writer_ready())
        except Exception:  # noqa: BLE001
            ready = False
        if ready:
            to = f" to {item['person']}" if item.get("person") else ""
            where = _source_phrase(item)
            instruction = (f"Write a short follow-up message{to} about something I said I would do "
                           f"({_when_said(item)}{' ' + where if where else ''}): “{item['quote']}”. "
                           "Two or three friendly sentences in my own voice. You do not know how far I have got, "
                           "so leave where it stands as a gap in square brackets, like [where it stands]. Do not "
                           "invent facts, dates or numbers: where one is needed, leave a gap in square brackets.")
            try:
                out = _ctx.try_command("", instruction)
            except Exception:  # noqa: BLE001
                out = None
            if isinstance(out, dict) and out.get("ok") and out.get("action") == "draft" and out.get("text"):
                return {"ok": True, "text": str(out["text"]).strip(), "how": "model"}
    return {"ok": True, "text": template_draft(item), "how": "template"}


# ── the source of a promise, for the window ─────────────────────────────────

def source_of(iid: str) -> dict:
    """What the promise came from, for the window to show around it: the
    dictation's words (with where the promise is in them), or the meeting
    lines just before and after it."""
    item = _st.get(iid)
    if item is None:
        return {"ok": False, "error": "That one has gone already."}
    src = item["source"]
    if src["kind"] == "dictation":
        history = _history() or []
        entry = next((h for h in history if isinstance(h, dict) and h.get("id") == src["id"]), None)
        if entry is None:
            return {"ok": False, "error": "That dictation isn't in your Journal any more."}
        words = _words_of(entry)
        at = words.find(item["quote"])
        return {"ok": True, "kind": "dictation", "id": src["id"], "text": words[:4000],
                "start": at, "end": at + len(item["quote"]) if at >= 0 else -1,
                "app": entry.get("app") or "", "at": str(entry.get("timestamp") or "")}
    svc = _ctx.meetings()
    store = getattr(svc, "store", None) if svc is not None else None
    if store is None:
        return {"ok": True, "kind": "meeting", "id": src["id"], "lines": [], "title": src.get("title") or ""}
    note = store.get_note(src["id"])
    if not note or note.get("deleted"):
        return {"ok": False, "error": "That meeting has been deleted."}
    segs = store.segments(src["id"])
    idx = next((i for i, s in enumerate(segs) if str(s.get("id")) == src.get("segment")), -1)
    lines = []
    if idx >= 0:
        for s in segs[max(0, idx - 2):idx + 3]:
            lines.append({"who": s.get("who") or {"mic": "Me", "system": "Them"}.get(s.get("source"), ""),
                          "text": str(s.get("text") or "")[:400], "start_s": float(s.get("start_s") or 0),
                          "it": str(s.get("id")) == src.get("segment")})
    return {"ok": True, "kind": "meeting", "id": src["id"], "title": note.get("title") or "",
            "lines": lines, "line": src.get("line") or "said", "at": note.get("created_at") or ""}


# ── the window's one call (app.py Api.loose_ends) ───────────────────────────

def view(today: date | None = None) -> dict:
    s = settings()
    out = {"ok": True, "on": s["on"], "nudge": s["nudge"], "model_check": s["model_check"]}
    try:
        out["writer"] = bool(_ctx.writer_ready())
    except Exception:  # noqa: BLE001
        out["writer"] = False
    if not s["on"]:
        return out
    today = today or date.today()
    v = _st.view(today, _keep_days())
    out.update(v)
    out["today"] = today.isoformat()
    out["caught_up_at"] = _st.caught_up_at()
    out["since"] = _st.since()
    out["catching_up"] = _catching_up.is_set()
    out["nudged_today"] = _st.nudged_on() == today.isoformat()
    return out


def _arg(args, key, kind=str, limit=200):
    v = (args or {}).get(key) if isinstance(args, dict) else None
    if kind is str:
        return v[:limit] if isinstance(v, str) else ""
    if kind is bool:
        return v if isinstance(v, bool) else None
    return v


def handle(action, args=None) -> dict:
    """One call from Home's card or Settings. Answers a dict; never raises."""
    try:
        action = str(action or "")
        if action == "view":
            if settings()["on"]:
                soon(_sweep)
            return view()
        if action == "answer":
            what = _arg(args, "action", limit=20)
            out = _st.answer(_arg(args, "id", limit=40), what, _arg(args, "until", limit=10) or None)
            if out.get("ok"):
                out["view"] = view()
            return out
        if action == "draft":
            return draft(_arg(args, "id", limit=40))
        if action == "source":
            return source_of(_arg(args, "id", limit=40))
        if action == "catch_up":
            return catch_up()
        if action == "settings":
            return _save_settings(args)
        return {"ok": False, "error": "That isn't something Waffler knows how to do."}
    except Exception as e:  # noqa: BLE001
        _say(f"[loose ends] {str(action)[:20]} failed ({type(e).__name__})")
        return {"ok": False, "error": "Something went wrong. Try again."}


def _save_settings(args) -> dict:
    change = {k: v for k, v in (args or {}).items() if k in ("on", "nudge", "model_check")} \
        if isinstance(args, dict) else {}
    if not change or _ctx.store_setting is None:
        return {"ok": False, "error": "Couldn't change that setting. Try again."}
    was = settings()
    try:
        value = _st.merged_settings(_ctx.read_settings() or {}, change)
    except ValueError:
        return {"ok": False, "error": "That setting can only be on or off."}
    _ctx.store_setting(_st.SETTING, value)
    if value["on"] and not was["on"]:
        _st.restart_watching()                         # from now on, never what was said while it was off
    _say(f"[loose ends] settings: on={value['on']} reminder={value['nudge']} check={value['model_check']}")
    return view()
