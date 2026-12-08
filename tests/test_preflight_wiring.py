"""Check before a meeting, where it meets the rest of Waffler: the offer
before a calendar meeting (src/meeting_assist.py), its pill and its notifier
kind, a running check giving way when a meeting starts (the controller and
the Meetings page's own record button), the menu bar and tray items and the
window opener in app.py, the one bridge name, and Delete all my data."""
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

import notifier  # noqa: E402
import pill  # noqa: E402
import preflight as pf  # noqa: E402
from src import calendar_events as ce  # noqa: E402
from src import meeting_assist as ma  # noqa: E402
from src.calendar_events import CalEvent, Person  # noqa: E402

T = 1_800_000_000.0
APP = (ROOT / "app.py").read_text(encoding="utf-8")


# ── the offer before a calendar meeting ──────────────────────────────────────

class Ctl:
    def __init__(self):
        self.recording = False
        self._service = None

    def state(self):
        return {"recording": self.recording, "note_id": "n1" if self.recording else None}


class Calendar:
    available = True

    def __init__(self, events=()):
        self._events = list(events)

    def status(self):
        return ce.READY

    def request_access(self):
        return ce.READY

    def events(self, start, end):
        return [e for e in self._events if e.end >= start and e.start <= end]


@pytest.fixture
def env(monkeypatch):
    for name in ("preflight", "src.preflight"):
        mod = sys.modules.get(name)
        if mod is not None:
            monkeypatch.setattr(mod, "_opener", None)
    clock = {"t": T}
    shown, settings = [], {"meeting_calendar": True}
    cal = Calendar([CalEvent("e1", "Board review", T + 330, T + 3600, attendees=(Person("A"), Person("B")))])
    ctl = Ctl()
    assist = ma.MeetingAssist(ctl, lambda: settings, lambda *a: shown.append(a), lambda: None,
                              holders=lambda: [], own_pids={1}, calendar=cal, clock=lambda: clock["t"],
                              run_later=lambda fn: fn())

    def ticks(seconds):
        for _ in range(int(seconds)):
            clock["t"] += 1
            assist.tick()

    class Env:
        pass
    e = Env()
    e.__dict__.update(assist=assist, shown=shown, settings=settings, ctl=ctl, ticks=ticks, cal=cal, clock=clock)
    return e


def test_off_by_default_nothing_is_offered(env):
    env.ticks(200)
    assert env.shown == []


def test_switched_on_it_offers_once_about_five_minutes_before(env):
    env.settings[pf.OFFER_SETTING] = True
    env.ticks(200)
    assert len(env.shown) == 1
    kind, heading, body, buttons, seconds = env.shown[0]
    assert kind == ma.CHECK_OFFER_KIND and seconds == ma.CHECK_OFFER_SECONDS
    assert heading == pf.offer_heading(env.cal._events[0]) and heading.startswith("Check Waffler before your ")
    assert [b["label"] for b in buttons] == ["Check", "Not now"]
    p = pill.pill_for("info", heading, body, buttons, seconds)
    assert p.kind == pill.ASK and p.text == heading and len(p.text.split()) <= pill.MAX_WORDS
    assert p.button == {"label": "Check", "action": ma.CHECK_ACTION}
    assert p.close == ma.NOT_NOW_ACTION
    env.ticks(120)
    kinds = [s[0] for s in env.shown]
    assert kinds.count(ma.CHECK_OFFER_KIND) == 1, "once a meeting"


def test_the_reminder_a_minute_before_still_comes_after_the_offer(env):
    env.settings[pf.OFFER_SETTING] = True
    env.ticks(330)
    assert [s[0] for s in env.shown] == [ma.CHECK_OFFER_KIND, ma.REMINDER_KIND]


def test_never_while_a_meeting_records_and_never_without_the_calendar(env):
    env.settings[pf.OFFER_SETTING] = True
    env.ctl.recording = True
    env.ticks(200)
    assert env.shown == []
    env.ctl.recording = False
    env.settings["meeting_calendar"] = False
    env.ticks(60)
    assert env.shown == []


def test_not_offered_when_a_check_passed_a_little_while_ago(env, _isolated_data_dir):
    import json
    (_isolated_data_dir / pf.HISTORY_FILE).write_text(json.dumps([{"at": time.time() - 300, "kind": "ready"}]),
                                                       encoding="utf-8")
    env.settings[pf.OFFER_SETTING] = True
    env.ticks(200)
    assert env.shown == []


def test_check_brings_the_window_up_on_the_check(env):
    seen = []
    for name in ("preflight", "src.preflight"):
        mod = sys.modules.get(name)
        if mod is not None:
            mod.set_opener(seen.append)
    try:
        assert ma.MeetingAssist.owns(ma.CHECK_ACTION)
        env.assist.on_action(ma.CHECK_ACTION)
        assert seen == ["offer"]
    finally:
        for name in ("preflight", "src.preflight"):
            mod = sys.modules.get(name)
            if mod is not None:
                mod.set_opener(None)


def test_the_offer_is_a_registered_quiet_message():
    assert notifier.KINDS[ma.CHECK_OFFER_KIND].severity == notifier.INFO
    heading, body, _buttons = ma.check_offer("Check Waffler before your 10:00?")
    assert "Waffler" in heading and "Natter" not in heading + body and "!" not in heading + body


# ── a running check gives way to a meeting ───────────────────────────────────

def test_the_controller_makes_a_running_check_give_way_before_it_records(monkeypatch):
    from src import meetings_ctl
    calls = []
    for name in ("preflight", "src.preflight"):
        mod = sys.modules.get(name)
        if mod is not None:
            monkeypatch.setattr(mod, "yield_to_meeting", lambda *a, **k: calls.append("gave way"))

    class Svc:
        store = None

        def state(self):
            return {"recording": False}

        def start_recording(self, template_id=None):
            calls.append("recording")
            raise RuntimeError("stand-in")
    ctl = meetings_ctl.MeetingsController()
    monkeypatch.setattr(ctl, "_engine_or_reason", lambda: (Svc(), ""))
    monkeypatch.setattr("src.meetings.note_templates.default_id", lambda store: "general")
    ctl.start()
    assert calls[0] == "gave way" and "recording" in calls


def test_the_meetings_pages_record_button_makes_a_check_give_way_first():
    src = (ROOT / "src" / "meetings_bridge.py").read_text(encoding="utf-8")
    route = src[src.index('if seg == ["record", "start"]'):src.index('if seg == ["record", "stop"]')]
    assert route.index('"before_recording"') < route.index("svc.start_recording(")


def test_yield_to_meeting_waits_for_the_test_sound_to_end(monkeypatch):
    check = pf.Check(pf.Deps())
    check.phase = "running"
    check._quiet.clear()                      # the test sound is playing
    monkeypatch.setattr(pf, "_current", check)
    threading.Timer(0.3, check._quiet.set).start()
    threading.Timer(0.35, check._done.set).start()
    started = time.monotonic()
    pf.yield_to_meeting(wait_s=3.0)
    assert check._cancel.is_set() and time.monotonic() - started >= 0.25


# ── app.py: the bridge name, the menu items, the opener ──────────────────────

def test_one_bridge_name():
    import bridge_gate
    assert "preflight" in bridge_gate.ALLOWED
    api = APP[APP.index("class Api:"):]
    assert 'def preflight(self, action="", args=None) -> dict:' in api
    body = api[api.index('def preflight(self, action="", args=None)'):api.index("def loose_ends(")]
    assert "_preflight.handle(action, args, _preflight_deps(self))" in body
    assert "except Exception" in body, "never raises into the window"


def test_the_check_is_given_what_it_needs_from_the_app():
    deps = APP[APP.index("def _preflight_deps(api):"):APP.index("class Api:")]
    for part in ("controller=_get_meetings()", "dictation_busy=dictation_busy", "deafen=deafen",
                 "hotkey=hotkey", "read_settings=api._load_settings_file", "edit_settings=api._editing_settings",
                 "restart=restart", "log=_log_to_file", "_dictation_busy()", "deafen_for"):
        assert part in deps, part


def test_the_menu_bar_and_the_tray_have_the_item():
    mac = APP[APP.index("class WafflerMenuTarget(NSObject):"):APP.index("status_item.setMenu_(menu)")]
    assert 'def checkMeeting_(self, _sender)' in mac and '_preflight_open("menu")' in mac
    assert '"Check before a meeting\u2026", b"checkMeeting:"' in mac      # the ellipsis character itself
    assert mac.index('b"meeting:"') < mac.index('b"checkMeeting:"'), "right under Start or finish a meeting"
    tray = APP[APP.index("menu = pystray.Menu("):APP.index("_tray_icon = pystray.Icon(")]
    assert 'pystray.MenuItem("Check before a meeting"' in tray and '_preflight_open("menu")' in tray


def test_the_opener_is_registered_after_it_is_defined():
    at_def = APP.index("def _preflight_open(origin: str = \"menu\") -> None:")
    at_reg = APP.index("_preflight.set_opener(_preflight_open)")
    assert at_def < at_reg
    opener = APP[at_def:at_reg]
    assert "_tray_show_window()" in opener and "wafflerPreflightOpen" in opener
    assert "json.dumps(str(origin))" in opener, "the origin reaches the page as a quoted string only"


def test_a_broken_check_never_stops_waffler_starting():
    head = APP[:APP.index("def get_data_directory")]
    block = head[head.index("try:                    # Check before a meeting"):]
    assert block.index("import preflight as _preflight") < block.index("except Exception") < block.index("_preflight = None")


# ── what is kept ─────────────────────────────────────────────────────────────

def test_the_outcomes_go_with_delete_all_my_data(tmp_path):
    import privacy_data
    assert pf.HISTORY_FILE in privacy_data.DATA_FILES
    assert pf.HISTORY_FILE not in privacy_data.KEPT_FILES
    (tmp_path / pf.HISTORY_FILE).write_text("[]", encoding="utf-8")
    privacy_data.delete_my_data(tmp_path)
    assert not (tmp_path / pf.HISTORY_FILE).exists()


def test_the_build_is_checked_for_the_check():
    import self_check
    assert "preflight" in self_check.MODULES
    assert "ui/preflight.js" in self_check.FILES and "ui/preflight.css" in self_check.FILES
    assert not self_check.check_modules(["preflight"])


# ── Windows: the default output for calls is read, never changed ─────────────

def test_windows_default_output_for_calls_is_read_with_the_same_calls():
    import inspect
    import quiet_mic
    assert quiet_mic.E_COMMUNICATIONS == 2
    sig = inspect.signature(quiet_mic.read_default_output_name)
    assert sig.parameters["role"].default == quiet_mic._E_CONSOLE
    src = inspect.getsource(quiet_mic.read_default_output_name)
    assert "int(role)" in src and "Set" not in src.replace("PropertyStore", "")
