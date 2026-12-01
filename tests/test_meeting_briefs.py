"""A short brief before a meeting (src/meetings/briefs.py), from the person's
own past meetings with the same people: when they last met, what was
decided, the next steps still open. No model, no web, no email."""
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from src.calendar_events import CalEvent, Person  # noqa: E402
from src.meetings import briefs, people as P  # noqa: E402
from src.meetings.store import Store  # noqa: E402

NOW = datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc)


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "m.db")


def _past(store, title, days, summary, who):
    n = store.create_note(title=title)
    with store._write:
        store.db.execute("UPDATE notes SET created_at=? WHERE id=?",
                         ((NOW - timedelta(days=days)).isoformat(timespec="milliseconds"), n["id"]))
    store.update_note(n["id"], summary=summary, status="ready")
    P.set_people(store, n["id"], [{"name": a, "email": b} for a, b in who], "calendar")
    return n


PRIYA = ("Priya Shah", "priya@x.com")


def test_last_met_decisions_and_open_steps(store):
    _past(store, "Kickoff", 20, "### Decisions\n- Launch in spring\n### Next steps\n- Priya: send the plan", [PRIYA])
    last = _past(store, "Pricing review", 6,
                 "### Discussion\n- Long talk\n### Decisions\n- Annual plan stays at 20% off\n"
                 "### Next steps\n- Priya: draft the pricing page copy\n- Me: ask finance about the discount", [PRIYA])
    _past(store, "Lunch", 2, "### Next steps\n- Book a table", [("Tom", "tom@x.com")])
    b = briefs.brief(store, [Person("Priya Shah", "PRIYA@x.com"), Person("Me", "me@x.com", True)], now=NOW)
    assert b["last"]["id"] == last["id"] and b["last"]["title"] == "Pricing review"
    assert b["meetings"] == 2 and b["people"] == ["Priya Shah"]
    assert b["decided"] == ["Annual plan stays at 20% off", "Launch in spring"]
    assert b["open"][:2] == ["Priya: draft the pricing page copy", "Me: ask finance about the discount"]
    assert "Priya: send the plan" in b["open"]
    line = briefs.line(b, now=NOW)
    assert line.startswith("Last met 6 days ago") and "3 next steps open" in line and len(line) < 100


def test_ticked_steps_are_not_open(store):
    _past(store, "R", 3, "### Next steps\n- [x] Done thing\n- [ ] Still to do\n- ~~Dropped~~", [PRIYA])
    assert briefs.brief(store, [Person(*PRIYA)], now=NOW)["open"] == ["Still to do"]


def test_nobody_known_is_no_brief(store):
    _past(store, "R", 3, "- x", [PRIYA])
    assert briefs.brief(store, [Person("Stranger", "s@x.com")], now=NOW) is None
    assert briefs.brief(store, [Person("Me", "me@x.com", True)], now=NOW) is None
    assert briefs.brief(store, [], now=NOW) is None
    assert briefs.line(None) == ""


def test_the_meeting_itself_is_left_out(store):
    n = _past(store, "Now", 0, "", [PRIYA])
    assert briefs.brief(store, [Person(*PRIYA)], now=NOW, leave_out=n["id"]) is None


def test_matched_by_name_when_there_is_no_address(store):
    _past(store, "R", 3, "- x", [("Bo Diddley", "")])
    assert briefs.brief(store, [Person("bo diddley")], now=NOW)["meetings"] == 1


# ── the reminder and the new meeting's page ────────────────────────────────

def test_the_reminder_carries_the_brief(tmp_path):
    from test_meeting_assist import FakeCalendar, FakeController, Clock, T  # noqa: F401
    from src import meeting_assist as ma
    store = Store(tmp_path / "a.db")
    _past(store, "Pricing review", 6, "### Next steps\n- Priya: draft the copy", [PRIYA])
    ctl, clock, shown = FakeController(store), Clock(), []
    cal = FakeCalendar(events=[CalEvent("e1", "Team sync", T + 100, T + 2000,
                                        attendees=(Person(*PRIYA), Person("B")))])
    a = ma.MeetingAssist(ctl, lambda: {ma.CALENDAR_SETTING: True}, lambda *x: shown.append(x),
                         holders=lambda: [], own_pids={1}, calendar=cal, clock=clock, run_later=lambda fn: fn())
    for _ in range(70):
        clock.t += 1
        a.tick()
    assert shown and shown[0][1] == "Meeting in a minute"
    assert shown[0][2].startswith("Team sync. Last met") and "1 next step open" in shown[0][2]


def test_the_page_shows_a_brief_on_a_new_meeting_from_the_calendar(tmp_path, monkeypatch):
    monkeypatch.setenv("WAFFLER_MEETINGS_HOME", str(tmp_path / "meetings"))
    monkeypatch.setenv("NATTER_NO_KEYRING", "1")
    from src import meetings_bridge, meetings_ctl
    monkeypatch.setattr(meetings_ctl, "_share_waffler_keys", lambda: None)
    ctl = meetings_ctl.MeetingsController()
    try:
        store = ctl._svc().store
        _past(store, "Pricing review", 6, "### Decisions\n- Keep 20%\n### Next steps\n- Draft copy", [PRIYA])
        new = store.create_note()
        P.set_people(store, new["id"], [Person(*PRIYA)], "calendar")
        got = meetings_bridge.handle(ctl, "GET", f"/notes/{new['id']}")["body"]
        assert got["brief"] is None, "no calendar event: no brief"
        P.link_event(store, new["id"], "e1", 0)
        got = meetings_bridge.handle(ctl, "GET", f"/notes/{new['id']}")["body"]
        assert got["brief"]["last"]["title"] == "Pricing review" and got["brief"]["open"] == ["Draft copy"]
        store.update_note(new["id"], summary="- written")
        assert meetings_bridge.handle(ctl, "GET", f"/notes/{new['id']}")["body"]["brief"] is None
    finally:
        ctl.shutdown()
