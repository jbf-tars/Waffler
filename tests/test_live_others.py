"""Recordings on the account's other devices (src/meetings/live_others.py):
the list leaves out this computer's own meeting and anything finished, signed
out shows nothing, and Stop asks the account with this computer's name."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.meetings import live_others          # noqa: E402

MINE, PHONE, WATCH, OLD = "a" * 32, "b" * 32, "c" * 32, "d" * 32


def row(mid, state="recording", **kw):
    return {"id": mid, "source": "phone", "device": "iPhone", "title": "Standup", "state": state,
            "started_at": "2026-12-17T10:00:00+00:00", "heard_at": "x", "so_far_s": 61.0, "quiet_s": 0,
            "reaches_s": 60.0, "stop_asked": False, "lines": 4, **kw}


class Account:
    def __init__(self):
        self.requests, self.signed_in, self.offline = [], True, False
        self.meetings = [row(MINE), row(PHONE), row(WATCH, "paused", source="watch", device=""),
                         row(OLD, "finished")]
        self.stop_status = 200

    def __call__(self, method, path, body):
        if not self.signed_in:
            return None
        if self.offline:
            raise OSError("down")
        self.requests.append((method, path, body))
        if method == "GET":
            return 200, {"meetings": self.meetings}, None
        return self.stop_status, ({"ok": True, "asked": True} if self.stop_status == 200 else {"code": "not_live"}), None


def make(own=MINE):
    account, now = Account(), [100.0]
    state = {"recording": True, "note_id": own}
    others = live_others.LiveOthers(lambda: dict(state), account, device=lambda: "Test Mac", clock=lambda: now[0])
    return others, account, state, now


def test_the_list_has_other_devices_recording_or_paused_and_not_this_computers_own():
    others, account, state, now = make()
    others.refresh()
    snap = others.snapshot()
    assert [m["id"] for m in snap["meetings"]] == [PHONE, WATCH]
    assert [m["state"] for m in snap["meetings"]] == ["recording", "paused"]
    assert snap["signed_in"] is True and "lines" not in snap["meetings"][0]
    assert account.requests == [("GET", "/api/live", None)]
    now[0] += 7
    assert others.snapshot()["age_s"] == 7.0


def test_when_this_computer_is_not_recording_its_old_id_is_not_hidden():
    others, account, state, now = make()
    state.update(recording=False, note_id=None)
    others.refresh()
    assert MINE in [m["id"] for m in others.snapshot()["meetings"]]     # another device's, same account


def test_signed_out_shows_nothing_and_asks_nothing():
    others, account, state, now = make()
    others.refresh()
    account.signed_in = False
    others.refresh()
    assert others.snapshot() == {"signed_in": False, "meetings": [], "age_s": 0.0}
    assert others.stop(PHONE)["ok"] is False


def test_an_unreachable_service_keeps_the_last_list_for_a_while_only():
    others, account, state, now = make()
    others.refresh()
    account.offline = True
    others.refresh()
    now[0] += 30
    assert len(others.snapshot()["meetings"]) == 2
    now[0] += live_others.STALE_S
    assert others.snapshot()["meetings"] == []


def test_stop_asks_the_account_with_this_computers_name_and_remembers_it():
    others, account, state, now = make()
    others.refresh()
    assert others.stop(PHONE) == {"ok": True, "asked": True}
    assert account.requests[-1] == ("POST", f"/api/live/{PHONE}/stop", {"device": "Test Mac"})
    assert {m["id"]: m["stop_asked"] for m in others.snapshot()["meetings"]} == {PHONE: True, WATCH: False}


def test_stop_refuses_what_is_not_in_the_list_or_not_an_id():
    others, account, state, now = make()
    others.refresh()
    n = len(account.requests)
    for bad in (MINE, OLD, "../x", "", None, "b" * 31):
        assert others.stop(bad)["ok"] is False
    assert len(account.requests) == n


def test_stop_for_a_recording_that_has_just_ended_says_so():
    others, account, state, now = make()
    others.refresh()
    account.stop_status = 404
    account.meetings = []
    r = others.stop(PHONE)
    assert r["ok"] is False and "ended" in r["error"]
    assert others.snapshot()["meetings"] == []


def test_a_list_that_goes_wrong_never_raises():
    others, account, state, now = make()
    others.state = lambda: 1 / 0
    others.refresh()
    account.meetings = "nonsense"
    others.state = lambda: {}
    others.refresh()


def test_the_controller_gives_the_page_the_list_and_the_stop(monkeypatch):
    from src import meetings_ctl
    ctl = meetings_ctl.MeetingsController()
    assert ctl.live_others() == {"signed_in": False, "meetings": [], "age_s": 0.0}
    assert ctl.live_stop(PHONE)["ok"] is False
    others, account, state, now = make()
    others.refresh()
    ctl._live_others = others
    assert [m["id"] for m in ctl.live_others()["meetings"]] == [PHONE, WATCH]
    assert ctl.live_stop(PHONE)["ok"] is True


def test_a_tests_live_loops_end_with_it():
    """The two loops run as long as Waffler does. A test's must not go on into
    the next test and ask its account who is recording (conftest)."""
    import threading
    from types import SimpleNamespace

    from conftest import _LIVE_THREADS, close_meeting_engines
    from src.meetings_ctl import MeetingsController

    ctl = MeetingsController()
    ctl._live_send = lambda *a: None                       # signed out
    ctl._start_live(SimpleNamespace(store=None, state=lambda: {"recording": False}))
    mine = [t for t in threading.enumerate() if t.name in _LIVE_THREADS]
    assert sorted(t.name for t in mine) == sorted(_LIVE_THREADS)
    close_meeting_engines()
    assert not any(t.is_alive() for t in mine)
