"""Call detection and finish suggestions (src/call_watch.py): pure, clock-driven."""
import pytest

from src import call_watch as cw
from src.call_watch import CallWatch, MicUser


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


ZOOM = MicUser(pid=200, bundle_id="us.zoom.xos", name="zoom.us")
CHROME = MicUser(pid=300, bundle_id="com.google.Chrome.helper", name="Google Chrome Helper")
WISPR = MicUser(pid=400, bundle_id="com.electron.wispr-flow", name="Wispr Flow")
SELF = MicUser(pid=100, bundle_id="", name="Python")


def watch(clock=None, **kw):
    return CallWatch(clock=clock or Clock(), own_pids={100}, **kw)


def run(w, clock, holders, seconds, step=1.0, **kw):
    """Tick once a second for `seconds`; every event, in order."""
    out = []
    end = clock.t + seconds
    while clock.t < end - 1e-9:
        clock.t += step
        out += w.tick(holders, **kw)
    return out


# ── what is a call, what is not ─────────────────────────────────────────────

@pytest.mark.parametrize("user,kind,label", [
    (ZOOM, cw.CALL, "Zoom"),
    (MicUser(1, "com.microsoft.teams2", "Microsoft Teams"), cw.CALL, "Teams"),
    (MicUser(1, "", "Teams"), cw.CALL, "Teams"),
    (MicUser(1, "", "Zoom"), cw.CALL, "Zoom"),
    (MicUser(1, "com.apple.FaceTime", "FaceTime"), cw.CALL, "FaceTime"),
    (MicUser(1, "com.apple.avconferenced", "avconferenced"), cw.CALL, "FaceTime"),
    (MicUser(1, "com.tinyspeck.slackmacgap.helper", "Slack Helper"), cw.CALL, "Slack"),
    (CHROME, cw.CALL, ""),
    (MicUser(1, "com.apple.WebKit.GPU", "Safari Graphics and Media"), cw.CALL, ""),
    (MicUser(1, "", "msedge"), cw.CALL, ""),
    (WISPR, cw.DICTATION, ""),
    (MicUser(1, "com.superduper.superwhisper", "superwhisper"), cw.DICTATION, ""),
    (MicUser(1, "com.waffler.app", "Waffler"), cw.OWN, ""),
    (MicUser(1, "", "Waffler"), cw.OWN, ""),
    (MicUser(1, "com.apple.VoiceMemos", "Voice Memos"), cw.SYSTEM, ""),
    (MicUser(1, "", ""), cw.OTHER, ""),
])
def test_classify(user, kind, label):
    assert cw.classify(user) == (kind, label)


def test_waffler_itself_is_never_a_call_even_when_it_looks_like_one():
    w = watch()
    assert cw.classify(SELF, own_pids={100}) == (cw.OWN, "")
    assert cw.classify(MicUser(100, "us.zoom.xos", "zoom"), own_pids={100})[0] == cw.OWN


# ── offering to record ──────────────────────────────────────────────────────

def test_a_call_is_offered_after_about_two_seconds():
    clock = Clock()
    w = watch(clock)
    assert run(w, clock, [ZOOM], 2, recording=False) == []     # first seen, then 1 s held
    events = run(w, clock, [ZOOM], 1, recording=False)          # 2 s held
    assert events == [cw.Event(cw.OFFER_RECORD, app="Zoom")]
    assert run(w, clock, [ZOOM], 60, recording=False) == []      # once per call


def test_a_short_blip_is_not_a_call():
    clock = Clock()
    w = watch(clock)
    run(w, clock, [ZOOM], 1, recording=False)
    assert run(w, clock, [], 1, recording=False) == []
    assert run(w, clock, [ZOOM], 1, recording=False) == []        # the count starts again


def test_dictation_tools_and_waffler_never_prompt():
    clock = Clock()
    w = watch(clock)
    assert run(w, clock, [WISPR, SELF, MicUser(5, "com.waffler.app", "Waffler")], 30,
               recording=False) == []


def test_never_while_a_meeting_records_nor_right_after_it():
    clock = Clock()
    w = watch(clock)
    assert run(w, clock, [ZOOM], 10, recording=True, note_id="n1") == []
    # Finished, the call goes on: that call was already being recorded.
    assert run(w, clock, [ZOOM], 10, recording=False) == []


def test_switched_off_means_quiet():
    clock = Clock()
    w = watch(clock)
    assert run(w, clock, [ZOOM], 10, recording=False, enabled=False) == []


def test_cooldown_between_offers():
    clock = Clock()
    w = watch(clock)
    assert len(run(w, clock, [ZOOM], 3, recording=False)) == 1
    run(w, clock, [], 3, recording=False)
    # A new call within two minutes: no offer yet...
    assert run(w, clock, [ZOOM], 60, recording=False) == []
    # ...and once the two minutes are up, one.
    events = run(w, clock, [ZOOM], 70, recording=False)
    assert events == [cw.Event(cw.OFFER_RECORD, app="Zoom")]


def test_browser_call_has_no_app_name():
    clock = Clock()
    w = watch(clock)
    assert run(w, clock, [CHROME], 11, recording=False) == [cw.Event(cw.OFFER_RECORD, app="")]


def test_a_browser_waits_about_ten_seconds_before_offering():
    """Any tab using the microphone (a voice search, a site checking it)
    used to bring the offer after 2 s."""
    clock = Clock()
    w = watch(clock)
    assert run(w, clock, [CHROME], 9, recording=False) == []
    assert run(w, clock, [CHROME], 2, recording=False) == [cw.Event(cw.OFFER_RECORD, app="")]


def test_a_browser_must_hold_the_microphone_all_that_time():
    clock = Clock()
    w = watch(clock)
    for _ in range(4):
        assert run(w, clock, [CHROME], 6, recording=False) == []
        run(w, clock, [], 1, recording=False)


def test_a_call_app_still_offers_after_two_seconds_beside_a_browser():
    clock = Clock()
    w = watch(clock)
    assert run(w, clock, [CHROME, ZOOM], 3, recording=False) == [cw.Event(cw.OFFER_RECORD, app="Zoom")]


def test_not_now_on_a_browser_keeps_it_quiet_for_half_an_hour():
    clock = Clock()
    w = watch(clock)
    assert len(run(w, clock, [CHROME], 11, recording=False)) == 1
    w.dismissed()
    run(w, clock, [], 1, recording=False)
    assert run(w, clock, [CHROME], 29 * 60, recording=False) == []
    run(w, clock, [], 1, recording=False)
    assert run(w, clock, [CHROME], 2 * 60, recording=False) == [cw.Event(cw.OFFER_RECORD, app="")]


def test_not_now_on_a_browser_leaves_call_apps_alone():
    clock = Clock()
    w = watch(clock)
    run(w, clock, [CHROME], 11, recording=False)
    w.dismissed()
    run(w, clock, [], 1, recording=False)
    clock.t += cw.COOLDOWN_S
    assert run(w, clock, [ZOOM], 3, recording=False) == [cw.Event(cw.OFFER_RECORD, app="Zoom")]


def test_not_now_on_a_call_app_changes_nothing():
    clock = Clock()
    w = watch(clock)
    run(w, clock, [ZOOM], 3, recording=False)
    w.dismissed()
    run(w, clock, [], 1, recording=False)
    clock.t += cw.COOLDOWN_S
    assert run(w, clock, [ZOOM], 3, recording=False) == [cw.Event(cw.OFFER_RECORD, app="Zoom")]


# ── offering to finish ──────────────────────────────────────────────────────

def test_call_ended_offers_finish_once():
    clock = Clock()
    w = watch(clock)
    assert run(w, clock, [ZOOM], 20, recording=True, note_id="n1", heard=True) == []
    events = run(w, clock, [], 10, recording=True, note_id="n1", heard=True)
    assert events == [cw.Event(cw.OFFER_FINISH, reason=cw.CALL_ENDED, note_id="n1")]
    assert run(w, clock, [], 60, recording=True, note_id="n1", heard=True) == []


def test_call_back_on_rearms_the_call_ended_offer():
    clock = Clock()
    w = watch(clock)
    run(w, clock, [ZOOM], 5, recording=True, note_id="n1", heard=True)
    assert len(run(w, clock, [], 5, recording=True, note_id="n1", heard=True)) == 1
    run(w, clock, [ZOOM], 5, recording=True, note_id="n1", heard=True)
    assert len(run(w, clock, [], 5, recording=True, note_id="n1", heard=True)) == 1


def test_a_meeting_with_no_call_app_never_says_the_call_ended():
    clock = Clock()
    w = watch(clock)
    assert run(w, clock, [], 120, recording=True, note_id="n1", heard=True) == []


def test_fifteen_quiet_minutes_offer_finish():
    clock = Clock()
    w = watch(clock)
    assert run(w, clock, [], 60, recording=True, note_id="n1", heard=True) == []
    quiet = run(w, clock, [], 15 * 60 - 20, step=10, recording=True, note_id="n1", heard=False)
    assert quiet == []
    quiet = run(w, clock, [], 30, step=10, recording=True, note_id="n1", heard=False)
    assert quiet == [cw.Event(cw.OFFER_FINISH, reason=cw.QUIET, note_id="n1")]
    assert run(w, clock, [], 600, step=10, recording=True, note_id="n1", heard=False) == []
    # Someone speaks: it can be said again after another quiet stretch.
    run(w, clock, [], 1, recording=True, note_id="n1", heard=True)
    again = run(w, clock, [], 15 * 60 + 20, step=10, recording=True, note_id="n1", heard=False)
    assert again == [cw.Event(cw.OFFER_FINISH, reason=cw.QUIET, note_id="n1")]


def test_sleep_offers_finish():
    clock = Clock()
    w = watch(clock)
    run(w, clock, [], 5, recording=True, note_id="n1", heard=True)
    clock.t += 3600                                # the computer slept for an hour
    assert w.tick([], recording=True, note_id="n1", heard=True) == [
        cw.Event(cw.OFFER_FINISH, reason=cw.SLEPT, note_id="n1")]
    assert run(w, clock, [], 5, recording=True, note_id="n1", heard=True) == []


def test_sleep_while_not_recording_says_nothing():
    clock = Clock()
    w = watch(clock)
    w.tick([], recording=False)
    clock.t += 3600
    assert w.tick([], recording=False) == []


def test_a_new_meeting_starts_afresh():
    clock = Clock()
    w = watch(clock)
    run(w, clock, [ZOOM], 5, recording=True, note_id="n1", heard=True)
    assert len(run(w, clock, [], 5, recording=True, note_id="n1", heard=True)) == 1
    # n2 starts with no call app: nothing is said about n1's call.
    assert run(w, clock, [], 30, recording=True, note_id="n2", heard=True) == []
