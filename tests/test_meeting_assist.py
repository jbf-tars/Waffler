"""Waffler notices meetings (src/meeting_assist.py): fakes for the controller,
the microphone, the calendar and the clock. No device, no calendar, no app."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import pill  # noqa: E402
import notifier  # noqa: E402
from src import meeting_assist as ma  # noqa: E402
from src import calendar_events as ce  # noqa: E402
from src.call_watch import MicUser  # noqa: E402
from src.calendar_events import CalEvent, Person  # noqa: E402
from src.meetings import people as P  # noqa: E402
from src.meetings.store import Store  # noqa: E402

ZOOM = MicUser(200, "us.zoom.xos", "zoom.us")
T = 1_800_000_000.0


class Clock:
    def __init__(self):
        self.t = T

    def __call__(self):
        return self.t


class FakeService:
    def __init__(self, store):
        self.store = store
        self.levels = {}

    def state(self):
        return {"levels": dict(self.levels)}


class FakeController:
    def __init__(self, store):
        self._service = FakeService(store)
        self.recording, self.note_id = False, None
        self.started = self.stopped = 0

    def _svc(self):
        return self._service

    def state(self):
        return {"recording": self.recording, "note_id": self.note_id}

    def start(self):
        self.started += 1
        note = self._service.store.create_note()
        self.recording, self.note_id = True, note["id"]
        return {"ok": True}

    def stop(self):
        self.stopped += 1
        self.recording = False
        return {"ok": True}


class FakeCalendar:
    available = True

    def __init__(self, status=ce.READY, events=()):
        self._status, self._events = status, list(events)
        self.requests = 0

    def status(self):
        return self._status

    def request_access(self):
        self.requests += 1
        return self._status

    def events(self, start, end):
        return [e for e in self._events if e.end >= start and e.start <= end]


@pytest.fixture
def env(tmp_path):
    store = Store(tmp_path / "m.db")
    ctl = FakeController(store)
    clock = Clock()
    shown, hidden, settings, mic = [], [], {}, []
    cal = FakeCalendar()
    assist = ma.MeetingAssist(ctl, lambda: settings, lambda *a: shown.append(a), lambda: hidden.append(1),
                              holders=lambda: list(mic), own_pids={1}, calendar=cal, clock=clock,
                              run_later=lambda fn: fn())

    def ticks(n):
        for _ in range(n):
            clock.t += 1
            assist.tick()

    class Env:
        pass
    e = Env()
    e.__dict__.update(store=store, ctl=ctl, clock=clock, shown=shown, hidden=hidden, settings=settings,
                      mic=mic, cal=cal, assist=assist, ticks=ticks)
    return e


def test_a_call_brings_one_offer_and_record_starts_a_meeting(env):
    env.mic.append(ZOOM)
    env.ticks(5)
    assert len(env.shown) == 1
    kind, heading, body, buttons, seconds = env.shown[0]
    assert (kind, heading, seconds) == (ma.OFFER_KIND, "Record this Zoom call?", 20)
    p = pill.pill_for("info", heading, body, buttons, seconds)
    assert (p.kind, p.text, p.button["action"]) == (pill.ASK, "Record this Zoom call?", ma.RECORD_ACTION)
    assert ma.MeetingAssist.owns(p.button["action"]) and ma.MeetingAssist.owns(p.close)
    env.assist.on_action(p.button["action"])
    assert env.ctl.started == 1 and env.hidden
    env.ticks(30)
    # Recording now: only "Tell them you're recording?" (src/meeting_notice.py), once.
    assert [s[0] for s in env.shown] == [ma.OFFER_KIND, ma.NOTICE_OFFER_KIND]


def test_not_now_only_hides(env):
    env.assist.on_action(ma.NOT_NOW_ACTION)
    assert env.hidden and env.ctl.started == 0


CHROME = MicUser(300, "com.google.Chrome.helper", "Google Chrome Helper")


def test_not_now_on_a_browser_offer_keeps_that_browser_quiet_for_half_an_hour(env):
    env.mic.append(CHROME)
    env.ticks(12)
    assert [s[1] for s in env.shown] == ["Record this call?"]
    env.assist.on_action(ma.NOT_NOW_ACTION)
    env.mic.clear()
    env.ticks(1)
    env.mic.append(CHROME)
    env.ticks(20 * 60)
    assert len(env.shown) == 1


def test_not_now_on_a_finish_offer_does_not_quieten_a_browser(env):
    env.mic.append(CHROME)
    env.ticks(12)                                 # the browser offer
    env.ctl.start()
    env.ticks(2)
    env.mic.clear()
    env.ticks(5)
    assert env.shown[-1][0] == ma.FINISH_KIND
    env.assist.on_action(ma.NOT_NOW_ACTION)       # for the finish offer
    env.ctl.stop()
    env.ticks(130)
    env.mic.append(CHROME)
    env.ticks(12)
    assert env.shown[-1][1] == "Record this call?"


def test_switched_off_offers_nothing_and_does_not_look(env):
    env.settings[ma.DETECT_SETTING] = False
    looked = []
    env.assist._holders = lambda: looked.append(1) or [ZOOM]
    env.ticks(10)
    assert env.shown == [] and looked == []


def test_call_ended_offers_finish_which_uses_the_controllers_stop(env):
    env.store.set_settings({ma.NOTICE_SETTING: False})       # "Tell them?" has its own tests
    env.ctl.start()
    env.mic.append(ZOOM)
    env.ticks(5)
    env.mic.clear()
    env.ticks(5)
    assert [s[1] for s in env.shown] == ["Call ended. Finish the meeting?"]
    action = env.shown[0][3][0]["action"]
    p = pill.pill_for("info", *env.shown[0][1:4], 60)
    assert p.button["action"] == action and p.button["label"] == "Finish"
    env.assist.on_action(action)
    assert env.ctl.stopped == 1


def test_a_stale_finish_does_not_stop_a_newer_meeting(env):
    env.ctl.start()
    old = env.ctl.note_id
    env.ctl.stop()
    env.ctl.start()
    env.assist.on_action(ma.FINISH_PREFIX + old)
    assert env.ctl.stopped == 1                   # only the first, by hand


def test_never_stops_by_itself(env):
    env.ctl.start()
    env.mic.append(ZOOM)
    env.ticks(3)
    env.mic.clear()
    env.ticks(20 * 60)
    assert env.ctl.stopped == 0 and env.ctl.recording


def test_sound_keeps_the_quiet_offer_away(env):
    env.ctl.start()
    env.ctl._service.levels = {"mic": 0.6}
    env.ticks(16 * 60)
    assert env.shown == []
    env.ctl._service.levels = {"mic": 0.1}
    env.ticks(15 * 60 + 2)
    assert [s[1] for s in env.shown] == ["Quiet for 15 minutes. Finish?"]


# ── the calendar ────────────────────────────────────────────────────────────

def test_calendar_names_the_meeting_and_keeps_its_people(env):
    env.settings[ma.CALENDAR_SETTING] = True
    env.cal._events = [CalEvent("evt", "Weekly with Ada", T - 60, T + 1800,
                                attendees=(Person("Ada", "ada@example.com"), Person("Me", "", True)))]
    env.ctl.start()
    env.ticks(1)
    note = env.store.get_note(env.ctl.note_id)
    assert note["title"] == "Weekly with Ada" and note["title_locked"] == 1
    assert [p["name"] for p in P.people(env.store, note["id"])] == ["Ada", "Me"]
    assert P.event_of(env.store, note["id"])["event_id"] == "evt"


def test_calendar_off_leaves_the_meeting_alone(env):
    env.cal._events = [CalEvent("evt", "Weekly", T - 60, T + 1800, attendees=(Person("Ada"), Person("Bo")))]
    env.ctl.start()
    env.ticks(1)
    assert env.store.get_note(env.ctl.note_id)["title"] == ""


def test_a_resumed_meeting_keeps_its_title(env):
    env.settings[ma.CALENDAR_SETTING] = True
    env.cal._events = [CalEvent("evt", "Weekly", T - 60, T + 1800)]
    note = env.store.create_note("My own name")
    env.ctl.recording, env.ctl.note_id = True, note["id"]
    env.ticks(1)
    assert env.store.get_note(note["id"])["title"] == "My own name"


def test_reminder_a_minute_before_a_meeting_with_others(env):
    env.settings[ma.CALENDAR_SETTING] = True
    env.cal._events = [CalEvent("e1", "Team sync", T + 100, T + 2000, attendees=(Person("A"), Person("B"))),
                       CalEvent("e2", "Focus", T + 100, T + 2000, attendees=(Person("A"),))]
    env.ticks(30)
    assert env.shown == []
    env.ticks(40)
    assert [(s[0], s[1], s[2]) for s in env.shown] == [(ma.REMINDER_KIND, "Meeting in a minute", "Team sync")]
    p = pill.pill_for("info", *env.shown[0][1:4], 60)
    assert (p.text, p.button["label"]) == ("Meeting in a minute", "Record")
    env.ticks(120)
    assert len(env.shown) == 1


def test_turning_the_calendar_on_asks_the_system_once(env):
    env.cal._status = ce.NOT_ASKED
    env.ticks(5)
    assert env.cal.requests == 0                  # off: never asked
    env.settings[ma.CALENDAR_SETTING] = True
    env.ticks(100)
    assert env.cal.requests == 1


def test_no_calendar_on_this_computer_is_quiet(env):
    env.settings[ma.CALENDAR_SETTING] = True
    env.assist._calendar = ce.WindowsCalendar()
    env.ctl.start()
    env.ticks(100)
    assert env.shown == [] and env.store.get_note(env.ctl.note_id)["title"] == ""


# ── settings ────────────────────────────────────────────────────────────────

def test_settings_defaults_and_checks():
    view = ma.settings_view({})
    assert view[ma.DETECT_SETTING] is True and view[ma.CALENDAR_SETTING] is False
    assert ma.settings_problem({ma.DETECT_SETTING: "no"}) == ma.SETTING_UNKNOWN
    assert ma.settings_problem({ma.CALENDAR_SETTING: True}) is None
    stored = {}
    notes = ma.apply_settings(stored, {ma.DETECT_SETTING: False, ma.CALENDAR_SETTING: True})
    assert stored == {ma.DETECT_SETTING: False, ma.CALENDAR_SETTING: True} and len(notes) == 2


def test_the_offers_are_registered_and_plainly_worded():
    for kind in (ma.OFFER_KIND, ma.REMINDER_KIND, ma.FINISH_KIND):
        assert notifier.KINDS[kind].severity == notifier.INFO
    words = [ma.record_offer("Zoom"), ma.record_offer(""), ma.finish_offer("quiet", "n"),
             ma.finish_offer("call_ended", "n"), ma.finish_offer("slept", "n")]
    for heading, body, buttons in words:
        assert "!" not in heading + body and "Natter" not in heading + body
        p = pill.pill_for("info", heading, body, buttons, 20)
        assert p.kind == pill.ASK and len(p.text.split()) <= pill.MAX_WORDS


def test_attach_shows_through_the_pipelines_notifier(tmp_path, monkeypatch):
    monkeypatch.setattr(ma, "_assist", None)
    calls = []

    class Overlay:
        def hide_toast(self):
            calls.append("hide")

    class Pipeline:
        overlay = Overlay()

        def _toast_allowed(self, kind):
            calls.append(("allowed", kind))
            return kind != ma.FINISH_KIND

        def _show_toast_safe(self, style, heading, body, buttons=None, timeout=None, reposition=False):
            calls.append(("show", style, heading, timeout, reposition))

    ctl = FakeController(Store(tmp_path / "m.db"))
    assist = ma.attach(ctl, Pipeline(), lambda: {}, start=False)
    assert ma.attach(ctl, Pipeline(), lambda: {}, start=False) is assist
    assist._show(ma.OFFER_KIND, "Record this call?", "b", [], 20)
    assist._show(ma.FINISH_KIND, "Call ended. Finish the meeting?", "b", [], 60)
    assert calls == [("allowed", ma.OFFER_KIND), ("show", "info", "Record this call?", 20, True),
                     ("allowed", ma.FINISH_KIND)]
    assert ma.handles(ma.NOT_NOW_ACTION) and not ma.handles("dismiss") and not ma.handles("mic_use:x")
    ma.answer(ma.NOT_NOW_ACTION)
    assert calls[-1] == "hide"
