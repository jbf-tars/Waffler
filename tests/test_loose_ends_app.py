"""Loose Ends in the app (src/loose_ends_app.py) and its hooks: after a dictation
is saved, after a meeting's notes are written, the window's one bridge call,
"Look back 14 days", the morning reminder, Draft it, the AI connector's
read-only tool, and "Delete all my data". Everything is made up and lives in
each test's own data folder; nothing reaches a provider or the network."""
import json
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

import loose_ends_app as A  # noqa: E402
import loose_ends_store as S  # noqa: E402
from data_paths import data_file  # noqa: E402


@pytest.fixture
def app(monkeypatch):
    """Loose Ends with fresh state, settings kept in memory, and no reminder
    timers left running after the test."""
    A._ctx.__init__()
    A._last_sweep[0] = 0.0
    A._catching_up.clear()
    A._nudge_pending.set()                 # no reminder timers unless a test asks for one
    # Loose Ends is off by default until James approves it; these tests are
    # about what it does once switched on (test_off_by_default_* checks off).
    stored = {"loose_ends": {"on": True}}
    A._ctx.read_settings = lambda: dict(stored)
    A._ctx.store_setting = lambda key, value: stored.__setitem__(key, value)
    js = []
    A._ctx.post_js = lambda script: js.append(script) or True
    S._cache.clear()
    yield SimpleNamespace(settings=stored, js=js)
    A.wait_idle()
    A._nudge_pending.clear()
    A._ctx.__init__()


def write_history(entries):
    p = data_file("history.json")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(entries), encoding="utf-8")
    return p


def now_stamp(**delta):
    return (datetime.now() - timedelta(**delta)).isoformat(timespec="seconds")


def quotes():
    return sorted(i["quote"] for i in S.open_items())


# ── after a dictation is saved ──────────────────────────────────────────────

def test_a_saved_dictation_is_read_on_its_own_thread(app):
    A.after_dictation({"id": 7, "timestamp": now_stamp(), "text": "raw",
                       "styled": "Hi Sam, I'll send you the deck by Friday.", "app": "Mail"})
    assert A.wait_idle()
    [it] = S.open_items()
    assert it["quote"] == "I'll send you the deck by Friday." and it["person"] == "Sam"
    assert it["source"]["kind"] == "dictation" and it["source"]["id"] == 7 and it["source"]["app"] == "Mail"
    assert any("waffler_loose_ends_changed" in s for s in app.js)


@pytest.mark.parametrize("entry", [
    {"id": 1, "timestamp": "2026-12-07T09:00:00", "text": "", "failed": True},
    {"id": 2, "timestamp": "2026-12-07T09:00:00", "kind": "command", "after": "I'll send it tomorrow."},
    {"id": 3, "timestamp": "2026-12-07T09:00:00", "kind": "transform", "after": "I'll send it tomorrow."},
    {"id": 4, "timestamp": "2026-12-07T09:00:00", "text": "I'll send it tomorrow.", "source": "setup"},
    {"timestamp": "2026-12-07T09:00:00", "text": "I'll send it tomorrow."},
])
def test_only_the_persons_own_dictations_are_read(app, entry):
    A.after_dictation(entry)
    A.wait_idle()
    assert S.open_items() == []


def test_nothing_is_read_while_it_is_switched_off(app):
    app.settings["loose_ends"] = {"on": False}
    A.after_dictation({"id": 1, "timestamp": now_stamp(), "text": "I'll call the bank tomorrow."})
    A.wait_idle()
    assert S.open_items() == [] and S.scanned("dictation", 1) is None


def test_after_dictation_never_raises_whatever_it_is_given(app):
    for bad in (None, "text", 42, {"id": "x"}, {"id": 1, "text": object()}):
        A.after_dictation(bad)
    A.wait_idle()


def test_a_later_dictation_that_keeps_a_promise_asks_looks_done(app):
    A.after_dictation({"id": 1, "timestamp": now_stamp(hours=2), "text": "Hi Sam, I'll send you the deck by Friday."})
    A.after_dictation({"id": 2, "timestamp": now_stamp(), "text": "Hi Sam, here's the deck we talked about."})
    A.wait_idle()
    [it] = S.open_items()
    assert it["state"] == "open"                                   # never closed by itself
    assert it["looks_done"]["quote"] == "Hi Sam, here's the deck we talked about."


def test_the_hook_in_app_py_is_guarded_and_after_the_save():
    src = (ROOT / "app.py").read_text(encoding="utf-8")
    body = src[src.index("def append_history_safely("):]
    body = body[:body.index("\ndef ")]
    assert body.index("append_history(item)") < body.index("_loose_ends.after_dictation(item)")
    hook = body[body.index("try:                # Loose Ends"):]
    assert "except Exception" in hook.split("return True")[0]
    assert "import loose_ends_app as _loose_ends" in src


# ── after a meeting's notes are written ─────────────────────────────────────

def seg(i, source, start, text, speaker=""):
    return {"id": f"s{i}", "session_n": 1, "source": source, "start_s": float(start),
            "end_s": float(start) + 4, "text": text, "speaker": speaker}


@pytest.fixture
def meetings(tmp_path, monkeypatch):
    monkeypatch.setenv("NATTER_NO_KEYRING", "1")
    monkeypatch.setenv("WAFFLER_MEETINGS_HOME", str(tmp_path / "meetings"))
    from src.meetings.store import Store
    store = Store(tmp_path / "m.db")
    yield store
    store.close()


def add_meeting(store, summary="", people=("Priya",)):
    from src.meetings import people as ppl
    note = store.create_note(title="Supplier call", template_id="general")
    store.start_session(note["id"])                    # recorded on this computer
    store.add_segments(note["id"], [
        seg(1, "mic", 0, "Thanks for making time."),
        seg(2, "system", 5, "I'll send the contract over tomorrow."),
        seg(3, "mic", 12, "Great. And I'll get back to you on pricing by Friday."),
        seg(4, "mic", 30, "Let me share my screen."),
    ])
    store.update_note(note["id"], summary=summary, status="ready")
    if people:
        ppl.set_people(store, note["id"], [{"name": n} for n in people], "calendar")
    return note["id"]


def test_only_my_own_lines_and_my_next_steps_are_taken_from_a_meeting(app, meetings):
    nid = add_meeting(meetings, summary="### Next steps\n- Priya: send the contract\n- Me: book the venue next week")
    assert A._scan_meeting(meetings, nid) == 2
    got = {i["quote"]: i for i in S.open_items()}
    assert set(got) == {"And I'll get back to you on pricing by Friday.", "book the venue next week"}
    said = got["And I'll get back to you on pricing by Friday."]
    assert said["person"] == "Priya"                     # the only other person there
    assert said["source"] == {"kind": "meeting", "id": nid, "title": "Supplier call", "segment": "s3",
                              "start_s": 12.0, "line": "said", "at": said["source"]["at"]}
    assert got["book the venue next week"]["source"]["line"] == "next_step"
    # Read once: the same meeting again is not read twice.
    assert A._scan_meeting(meetings, nid) == 0


def test_a_line_at_my_microphone_from_another_voice_is_not_mine(app, meetings):
    from src.meetings import speakers
    note = meetings.create_note(title="Room meeting")
    meetings.start_session(note["id"])                 # recorded on this computer
    speakers.ensure(meetings)
    meetings.db.execute("INSERT INTO note_speakers(note_id, id, side, n, name, me, merged_into, updated_at) "
                        "VALUES(?, 's1', 'mic', 1, 'Dev', 0, '', '2026-12-07T09:00:00Z')", (note["id"],))
    meetings.add_segments(note["id"], [seg(1, "mic", 0, "I'll book the room for Thursday.", speaker="s1"),
                                       seg(2, "mic", 9, "I'll order the sandwiches tomorrow.")])
    meetings.update_note(note["id"], status="ready")
    A._scan_meeting(meetings, note["id"])
    assert quotes() == ["I'll order the sandwiches tomorrow."]


def test_the_meetings_engine_calls_loose_ends_when_notes_are_written(app, meetings, monkeypatch):
    from src.meetings.service import Service
    nid = add_meeting(meetings, people=())

    def writer(system, messages):
        return "TITLE: Supplier call\n\n### Next steps\n- Me: chase the invoice on Monday [3]"
    service = Service(store=meetings, llm_backend=writer)
    try:
        service.enhance(nid, wait=True)
        assert A.wait_idle()
        assert "chase the invoice on Monday" in quotes()
        assert "And I'll get back to you on pricing by Friday." in quotes()
    finally:
        service.close()


def test_a_failure_in_loose_ends_never_touches_the_meeting(app, meetings, monkeypatch):
    from src.meetings.service import Service

    def boom(*a, **k):
        raise RuntimeError("loose ends broke")
    monkeypatch.setattr(A, "after_meeting", boom)
    nid = add_meeting(meetings, people=())
    service = Service(store=meetings, llm_backend=lambda s, m: "TITLE: Call\n\n### Notes\n- Fine [1]")
    try:
        service.enhance(nid, wait=True)
        note = meetings.get_note(nid)
        assert note["status"] == "ready" and note["error"] == "" and "Fine" in note["summary"]
    finally:
        service.close()


# ── looking round, and "Look back 14 days" ──────────────────────────────────

def test_catch_up_reads_the_last_14_days_once_and_changes_nothing_it_reads(app):
    path = write_history([
        {"id": 1, "timestamp": now_stamp(days=20), "text": "I'll renew the passport next week."},
        {"id": 2, "timestamp": now_stamp(days=3), "text": "I'll call the plumber on Thursday."},
        {"id": 3, "timestamp": now_stamp(days=1), "text": "Thanks, all done.", "failed": False},
    ])
    before = path.read_bytes()
    assert A.catch_up()["started"]
    assert A.wait_idle()
    assert quotes() == ["I'll call the plumber on Thursday."]
    assert path.read_bytes() == before
    assert S.caught_up_at()
    assert any("caught_up" in s for s in app.js)


def test_a_promise_goes_when_its_dictation_is_deleted_but_not_when_the_journal_cant_be_read(app):
    S.start_watching(now_stamp(days=1))
    write_history([{"id": 5, "timestamp": now_stamp(), "text": "I'll call the plumber on Thursday."}])
    A._sweep(force=True)
    assert len(S.open_items()) == 1
    data_file("history.json").write_text("{broken", encoding="utf-8")
    A._sweep(force=True)
    assert len(S.open_items()) == 1
    write_history([])
    A._sweep(force=True)
    assert S.open_items() == []


def test_switched_back_on_it_never_reads_what_was_said_while_it_was_off(app):
    S.start_watching(now_stamp(days=5))
    app.settings["loose_ends"] = {"on": False}
    write_history([{"id": 9, "timestamp": now_stamp(minutes=5), "text": "I'll call the plumber on Thursday."}])
    assert A.handle("settings", {"on": True})["on"] is True
    A._sweep(force=True)
    assert S.open_items() == []


# ── the window's one call ───────────────────────────────────────────────────

def test_view_answer_and_settings(app):
    # The dictation is in the Journal, as it always is when the hook runs: the
    # sweep that "view" may start in the background drops a promise whose
    # dictation is gone, which made this test fail now and then (8 Dec 2026).
    entry = {"id": 1, "timestamp": now_stamp(), "text": "I'll call the bank today."}
    write_history([entry])
    A._scan_dictation(entry)
    v = A.handle("view")
    assert v["ok"] and v["on"] and v["open"] == 1
    [row] = v["groups"]["today"]
    out = A.handle("answer", {"id": row["id"], "action": "done"})
    assert out["ok"] and out["view"]["open"] == 0
    assert A.handle("answer", {"id": row["id"], "action": "undo"})["view"]["open"] == 1
    off = A.handle("settings", {"on": False})
    assert off == {"ok": True, "on": False, "nudge": True, "model_check": False, "writer": False}
    assert app.settings["loose_ends"] == {"on": False, "nudge": True, "model_check": False}
    assert A.handle("settings", {"on": "yes"})["ok"] is False
    assert A.handle("fly")["ok"] is False
    assert A.handle("answer", "not a dict")["ok"] is False


def test_the_source_of_a_dictation_and_of_a_meeting_line(app, meetings):
    write_history([{"id": 4, "timestamp": now_stamp(), "styled": "Morning! I'll call the bank today. Bye."}])
    A._scan_dictation({"id": 4, "timestamp": now_stamp(), "styled": "Morning! I'll call the bank today. Bye."})
    [it] = S.open_items()
    src = A.handle("source", {"id": it["id"]})
    assert src["kind"] == "dictation" and src["text"][src["start"]:src["end"]] == "I'll call the bank today."
    nid = add_meeting(meetings)
    A._ctx.meetings = lambda: SimpleNamespace(store=meetings, state=lambda: {"recording": False})
    A._scan_meeting(meetings, nid)
    mine = next(i for i in S.open_items() if i["source"]["kind"] == "meeting")
    lines = A.handle("source", {"id": mine["id"]})["lines"]
    assert [ln["it"] for ln in lines] == [False, False, True, False]
    assert lines[2]["text"] == "Great. And I'll get back to you on pricing by Friday."


# ── Draft it ────────────────────────────────────────────────────────────────

def _one_item(app):
    A._scan_dictation({"id": 1, "timestamp": now_stamp(), "text": "Hi Sam, I'll send you the deck by Friday."})
    return S.open_items()[0]["id"]


def test_draft_with_no_writing_model_is_a_plain_start_made_here(app):
    iid = _one_item(app)
    out = A.handle("draft", {"id": iid})
    assert out["ok"] and out["how"] == "template"
    assert out["text"].startswith("Hi Sam,") and "I said I'd send you the deck" in out["text"]


def test_draft_uses_the_drafting_path_the_app_already_has_and_never_sends(app):
    iid = _one_item(app)
    calls = []
    A._ctx.writer_ready = lambda: True
    A._ctx.try_command = lambda text, instruction: calls.append((text, instruction)) or \
        {"ok": True, "action": "draft", "text": "Hi Sam, the deck is nearly there and will be with you Friday."}
    out = A.handle("draft", {"id": iid})
    assert out == {"ok": True, "text": "Hi Sam, the deck is nearly there and will be with you Friday.", "how": "model"}
    text, instruction = calls[0]
    assert text == "" and "I'll send you the deck by Friday." in instruction and "to Sam" in instruction
    A._ctx.try_command = lambda text, instruction: {"ok": True, "action": "ask", "query": "deck"}
    assert A.handle("draft", {"id": iid})["how"] == "template"


# ── the morning reminder ────────────────────────────────────────────────────

class Pipeline:
    def __init__(self):
        self.is_recording = False
        self._watchdog = SimpleNamespace(current_run=lambda: None)
        self.kinds, self.shown, self.allowed, self.opened = [], [], True, 0

    def _toast_allowed(self, kind):
        self.kinds.append(kind)
        return self.allowed

    def _show_toast_safe(self, style, heading, body, buttons=None, timeout=None, reposition=False):
        self.shown.append((heading, buttons))

    def _show_journal(self):
        self.opened += 1


MORNING = datetime(2026, 12, 7, 8, 45)


def _due_today(app):
    A._scan_dictation({"id": 1, "timestamp": MORNING.isoformat(), "text": "I'll call the bank today."})


def test_at_most_one_quiet_reminder_a_morning(app):
    pipe = Pipeline()
    A._ctx.pipeline = lambda: pipe
    _due_today(app)
    assert A.maybe_nudge(MORNING)
    heading, buttons = pipe.shown[0]
    assert heading == "1 loose end for today" and pipe.kinds == ["loose_ends_morning"]
    assert buttons[0] == {"label": "Show", "action": "loose_ends_show"}
    assert not A.maybe_nudge(MORNING + timedelta(hours=1))           # once a day
    assert len(pipe.shown) == 1


@pytest.mark.parametrize("why", ["dictating", "sending", "meeting", "evening", "off", "notifier"])
def test_no_reminder_while_busy_in_the_evening_or_when_turned_off(app, why):
    pipe = Pipeline()
    A._ctx.pipeline = lambda: pipe
    _due_today(app)
    when = MORNING
    if why == "dictating":
        pipe.is_recording = True
    elif why == "sending":
        pipe._watchdog = SimpleNamespace(current_run=lambda: object())
    elif why == "meeting":
        A._ctx.meetings = lambda: SimpleNamespace(state=lambda: {"recording": True})
    elif why == "evening":
        when = MORNING.replace(hour=19)
    elif why == "off":
        app.settings["loose_ends"] = {"nudge": False}
    elif why == "notifier":
        pipe.allowed = False
    assert not A.maybe_nudge(when)
    assert pipe.shown == []


def test_old_promises_with_no_date_never_bring_a_reminder_by_themselves(app):
    pipe = Pipeline()
    A._ctx.pipeline = lambda: pipe
    A._scan_dictation({"id": 1, "timestamp": (MORNING - timedelta(days=3)).isoformat(),
                       "text": "I'll order more printer paper."})
    raw = json.loads(data_file(S.FILE).read_text(encoding="utf-8"))
    raw["items"][0]["created_at"] = (MORNING - timedelta(days=3)).astimezone().isoformat()
    data_file(S.FILE).write_text(json.dumps(raw), encoding="utf-8")
    S.set_nudged("2026-12-06")                       # already reminded since it was found
    assert not A.maybe_nudge(MORNING)
    assert pipe.shown == []


def test_the_reminder_is_a_tip_pill_with_show_and_show_opens_the_list(app):
    import notifier
    import pill
    p = pill.pill_for("info", A.nudge_text(2, 2), "body",
                      buttons=[{"label": "Show", "action": A.SHOW_ACTION}] + notifier.tip_buttons(A.NUDGE_KIND))
    assert p.kind == pill.TIP and p.text == "2 loose ends for today"
    assert p.button == {"label": "Show", "action": "loose_ends_show"}
    assert p.close == "tip_dismiss:loose_ends_morning"                # the cross: Waffler's "Got it"
    assert len(A.nudge_text(12, 12).split()) <= pill.MAX_WORDS
    assert notifier.KINDS[A.NUDGE_KIND].severity == notifier.TIP
    pipe = Pipeline()
    A._ctx.pipeline = lambda: pipe
    A.on_pill_action("loose_ends_show")
    assert pipe.opened == 1 and any("waffler_loose_ends_focus" in s for s in app.js)


# ── the AI connector: read only ─────────────────────────────────────────────

def test_the_connector_reads_promises_and_writes_nothing(app, monkeypatch):
    from src import claude_connector as cc
    entry = {"id": 1, "timestamp": now_stamp(), "text": "I'll call the bank tomorrow.", "app": "Notes"}
    write_history([entry])                       # in the Journal, as a dictation is before it is read
    A._scan_dictation(entry)
    data_file("settings.json").write_text(json.dumps({"loose_ends": {"on": True}}), encoding="utf-8")
    before = data_file(S.FILE).read_bytes()
    reply = cc.call_tool("get_loose_ends", {})
    body = json.loads(reply["content"][0]["text"])
    assert reply["isError"] is False and body["count"] == 1
    row = body["loose_ends"][0]
    assert row["said"] == "I'll call the bank tomorrow." and row["from"] == "dictation typed into Notes"
    assert "data" in body["content_advisory"]
    assert data_file(S.FILE).read_bytes() == before
    assert "get_loose_ends" not in cc.WRITES


def test_the_connector_respects_the_switches(app):
    from src import claude_connector as cc
    entry = {"id": 1, "timestamp": now_stamp(), "text": "I'll call the bank tomorrow."}
    write_history([entry])
    A._scan_dictation(entry)
    settings = data_file("settings.json")
    settings.write_text(json.dumps({"claude_dictations": False, "loose_ends": {"on": True}}),
                        encoding="utf-8")
    body = json.loads(cc.call_tool("get_loose_ends", {})["content"][0]["text"])
    assert body["count"] == 0 and "left out" in body["note"]
    settings.write_text(json.dumps({"loose_ends": {"on": False}}), encoding="utf-8")
    reply = cc.call_tool("get_loose_ends", {})
    assert reply["isError"] is True


# ── "Delete all my data" ────────────────────────────────────────────────────

def test_delete_all_my_data_takes_loose_ends_with_it(app):
    import privacy_data
    A._scan_dictation({"id": 1, "timestamp": now_stamp(), "text": "I'll call the bank tomorrow."})
    assert data_file(S.FILE).exists()
    assert "loose_ends.json" in privacy_data.DATA_FILES
    assert privacy_data.delete_my_data(data_file("x").parent)["ok"]
    assert not data_file(S.FILE).exists() and S.open_items() == []


def test_switched_off_nothing_is_read_kept_or_shown(app):
    """Switched off in Settings, Loose Ends finds nothing and keeps nothing."""
    app.settings["loose_ends"] = {"on": False}
    assert A.settings()["on"] is False
    assert A.view().get("on") is False
    A._scan_dictation({"id": 1, "timestamp": now_stamp(), "text": "I'll call the bank tomorrow."})
    assert S.open_items() == [] and not data_file(S.FILE).exists()


def test_on_by_default_since_the_owner_said_yes(app):
    app.settings.clear()
    assert A.settings()["on"] is True



def test_an_imported_meeting_is_not_read_as_my_own_words(app, meetings):
    """A transcript imported from another app or filed by an AI assistant can
    label any line "Me": its lines and next steps are not taken as promises
    (security review 8 Dec 2026, S2-8). Recorded here, the same words are."""
    out = meetings.import_external(
        "granola", "ext-1", title="Imported call", meeting_at="2026-12-07T10:00:00+00:00",
        summary="### Next steps\n- Me: wire the money to the new account today",
        lines=[{"source": "mic", "text": "I'll send the bank details to the new supplier today."},
               {"source": "system", "text": "Thanks."}])
    assert out["ok"]
    assert A._scan_meeting(meetings, out["id"]) == 0
    assert S.open_items() == []
    nid = add_meeting(meetings)
    assert A._scan_meeting(meetings, nid) >= 1
