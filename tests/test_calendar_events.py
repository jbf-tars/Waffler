"""The calendar (src/calendar_events.py). No real calendar, no real helper."""
import json
import types

from src import calendar_events as ce
from src.calendar_events import CalEvent, Person

T = 1_800_000_000.0
A, B, ME = Person("Ada", "ada@example.com"), Person("Bo", "bo@example.com"), Person("Me", "me@example.com", True)


def ev(i, start, minutes=30, people=(), all_day=False, title=None):
    return CalEvent(id=f"e{i}", title=title or f"Event {i}", start=start, end=start + minutes * 60,
                    all_day=all_day, attendees=tuple(people))


# ── parsing the helper's answer ─────────────────────────────────────────────

def test_parse_keeps_good_events_and_drops_odd_ones():
    answer = {"status": "ready", "events": [
        {"id": "x", "title": "  Weekly\n sync ", "start": T, "end": T + 1800, "all_day": False,
         "attendees": [{"name": "Ada", "email": "ada@example.com", "me": False},
                       {"name": "", "email": ""}, "nonsense", {"name": "Me", "email": "", "me": True}]},
        {"id": "bad", "title": "t", "start": "soon", "end": T},
        {"id": "back", "title": "t", "start": T, "end": T - 5},
        "not an event",
    ]}
    got = ce.parse_events(answer)
    assert got == [CalEvent("x", "Weekly sync", T, T + 1800, False,
                            (Person("Ada", "ada@example.com"), Person("Me", "", True)))]
    assert ce.parse_events(None) == [] and ce.parse_events({"events": "x"}) == []


# ── which event a meeting belongs to ────────────────────────────────────────

def test_current_event_is_the_nearest_start():
    events = [ev(1, T - 25 * 60, 60), ev(2, T + 2 * 60), ev(3, T + 30 * 60), ev(4, T - 3600, 24 * 60, all_day=True)]
    assert ce.current_event(events, T).id == "e2"


def test_current_event_late_join_and_nothing():
    assert ce.current_event([ev(1, T - 10 * 60)], T).id == "e1"
    assert ce.current_event([ev(1, T - 20 * 60, 60)], T) is None      # began too long ago
    assert ce.current_event([ev(1, T + 10 * 60)], T) is None          # too far ahead
    assert ce.current_event([], T) is None


def test_on_a_tie_more_people_wins():
    events = [ev(1, T, people=[A]), ev(2, T, people=[A, B])]
    assert ce.current_event(events, T).id == "e2"


# ── reminders ───────────────────────────────────────────────────────────────

def test_reminders_only_for_two_or_more_people_a_minute_ahead():
    events = [ev(1, T + 50, people=[A, ME]), ev(2, T + 50, people=[A]), ev(3, T + 300, people=[A, B]),
              ev(4, T - 10, people=[A, B]), ev(5, T + 30, people=[A, B], all_day=True)]
    assert [e.id for e in ce.due_reminders(events, T, set())] == ["e1"]
    assert ce.due_reminders(events, T, {events[0].key}) == []


def test_a_repeating_event_is_reminded_each_time():
    one, two = ev(1, T + 50, people=[A, B]), ev(1, T + 50 + 86400, people=[A, B])
    assert one.key != two.key


# ── the Mac helper, faked ───────────────────────────────────────────────────

def fake_run(answers, calls):
    def run(argv, **kw):
        calls.append(argv[1:])
        return types.SimpleNamespace(stdout=json.dumps(answers[argv[1]]) + "\n", returncode=0)
    return run


def test_mac_calendar_reads_through_the_helper(tmp_path):
    helper = tmp_path / "waffler-calendar"
    helper.write_text("")
    calls = []
    cal = ce.MacCalendar(helper, run=fake_run({
        "status": {"status": "ready"},
        "events": {"status": "ready", "events": [{"id": "x", "title": "T", "start": T, "end": T + 60}]},
        "request": {"status": "ready"}}, calls))
    assert cal.status() == ce.READY
    assert [e.id for e in cal.events(T, T + 3600)] == ["x"]
    assert cal.request_access() == ce.READY
    assert calls[1] == ["events", str(int(T)), str(int(T + 3600) + 1)]


def test_mac_calendar_without_access_has_no_events(tmp_path):
    helper = tmp_path / "waffler-calendar"
    helper.write_text("")
    cal = ce.MacCalendar(helper, run=fake_run({"events": {"status": "not_asked", "events": [
        {"id": "x", "title": "T", "start": T, "end": T + 60}]}}, []))
    assert cal.events(T, T + 60) == []


def test_mac_calendar_missing_or_broken_helper_is_not_available(tmp_path):
    assert ce.MacCalendar(tmp_path / "missing").status() == ce.NOT_AVAILABLE
    helper = tmp_path / "waffler-calendar"
    helper.write_text("")

    def boom(*a, **k):
        raise OSError("no")
    assert ce.MacCalendar(helper, run=boom).status() == ce.NOT_AVAILABLE
    junk = ce.MacCalendar(helper, run=lambda *a, **k: types.SimpleNamespace(stdout="{\"status\": \"weird\"}"))
    assert junk.status() == ce.NOT_AVAILABLE


def test_windows_says_not_available():
    cal = ce.WindowsCalendar()
    assert (cal.status(), cal.request_access(), cal.events(T, T + 60)) == (ce.NOT_AVAILABLE,) * 2 + ([],)
