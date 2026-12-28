"""Nothing can sit on "Processing" forever, and processing can be cancelled.

After the hotkey was released nothing on screen showed a dictation was being
processed, there was no overall deadline (one request could run 240 s, and a
fallback and a retry could chain three), Esc only worked while recording, and
the release handler waited on the window (evaluate_js) before it even started
processing. The owner saw a Mac sit on "processing" for ages.

These tests drive src/pipeline_watchdog.py directly, and the real _process
from app.py with fakes (tests/_pipeline_harness.py): a provider that hangs as
if it would take 30 s, a paste that never returns, and exceptions on the
worker threads. The limits are shrunk so each case takes about a second. No
network, no keys, no real clipboard, no overlay process.
"""
import ast
import ctypes
import io
import sys
import threading
import time
import types
import wave

import pytest

from _pipeline_harness import (ROOT, FakeAudio, FakeClipboard, FakeStyler, FakeTranscriber,
                               Hang, fast_limits, history, make_pipeline, run_process,
                               speech_wav, wait_for)
import pasteboard
import pipeline_watchdog as pw
from _pipeline_harness import as_pill as _as_pill


# ── the limits ───────────────────────────────────────────────────────────────

def test_the_offer_comes_after_eight_seconds_or_0_4_of_the_recording():
    assert pw.offer_after_s(0) == 8.0
    assert pw.offer_after_s(10) == 8.0
    assert pw.offer_after_s(20) == 8.0
    assert pw.offer_after_s(60) == pytest.approx(24.0)


def test_speech_to_text_has_one_overall_deadline_that_grows_with_the_recording():
    assert pw.transcribe_deadline_s(10) == 45.0
    assert pw.transcribe_deadline_s(60) == 60.0
    assert pw.transcribe_deadline_s(300) == 180.0
    # The cap was 330 s, reached at 12 minutes, the longest take then. The longest take
    # is 20 minutes now (src/take_limit.py), and it gets the time its pieces need.
    assert pw.transcribe_deadline_s(720) == 390.0
    assert pw.transcribe_deadline_s(1200) == 630.0
    # Far below the 240 s one request could take, three times over.
    assert pw.transcribe_deadline_s(30) < 240.0


def test_the_elapsed_time_reads_simply():
    assert pw.elapsed_label(0.4) == "0s"
    assert pw.elapsed_label(7.9) == "7s"
    assert pw.elapsed_label(65) == "1:05"


# ── the bounded wait ─────────────────────────────────────────────────────────

def test_a_step_that_answers_returns_its_value():
    run = pw.DictationRun(1)
    r = run.call(lambda a, b: a + b, 2, 3, stage=pw.STYLING, deadline=1.0)
    assert r.ok and r.value == 5


def test_an_exception_on_the_worker_thread_becomes_a_result_not_a_hang():
    run = pw.DictationRun(1)
    r = run.call(lambda: 1 / 0, stage=pw.TRANSCRIBING, deadline=5.0)
    assert r.status == "error" and isinstance(r.error, ZeroDivisionError)


def test_a_hung_step_is_given_up_on_at_its_deadline():
    run = pw.DictationRun(1)
    hang = Hang(30)
    t0 = time.monotonic()
    r = run.call(hang.wait, stage=pw.TRANSCRIBING, deadline=0.4)
    took = time.monotonic() - t0
    hang.release.set()
    assert r.status == pw.DEADLINE
    assert 0.35 < took < 1.5


def test_cancel_wakes_the_wait_at_once():
    run = pw.DictationRun(1)
    hang = Hang(30)
    threading.Timer(0.2, lambda: run.decide(pw.CANCEL)).start()
    t0 = time.monotonic()
    r = run.call(hang.wait, stage=pw.TRANSCRIBING, deadline=30)
    took = time.monotonic() - t0
    hang.release.set()
    assert r.status == pw.CANCEL
    assert took < 1.0
    # Cancel sticks: a later stage does not start.
    assert run.call(lambda: "x", stage=pw.STYLING, deadline=1).status == pw.CANCEL


def test_each_stage_takes_only_its_own_choices():
    run = pw.DictationRun(1)
    run.enter(pw.TRANSCRIBING)
    assert run.decide(pw.PASTE_RAW) is False       # no words yet to paste
    assert run.decide(pw.SEND_LATER) is True
    run.enter(pw.STYLING)
    assert run.decide(pw.SEND_LATER) is False      # the words exist now
    assert run.decide(pw.PASTE_RAW) is True
    run.enter(pw.PASTING)
    assert run.decide(pw.CANCEL) is False          # too late: keep the words
    assert run.cancelled is False


def test_a_step_given_up_on_still_hands_over_its_result():
    """A speech request answered after the deadline has been billed: its
    result must reach whoever can use it, not vanish."""
    run = pw.DictationRun(1)
    hang = Hang(30)
    r = run.call(lambda: (hang.wait(), "the words")[1], stage=pw.TRANSCRIBING, deadline=0.2)
    assert r.status == pw.DEADLINE and r.late is not None and not r.late.done
    got = []
    r.late.when_done(lambda value, error: got.append((value, error, threading.get_ident())))
    hang.release.set()
    assert wait_for(lambda: got, timeout=2)
    assert got[0][:2] == ("the words", None)
    assert r.late.done and r.late.value == "the words"
    # Asked after it has finished, the answer still comes, and never on the
    # caller's own thread (a slow callback must not hold up a dictation).
    later = []
    r.late.when_done(lambda value, error: later.append(threading.get_ident()))
    assert wait_for(lambda: later, timeout=2)
    assert later[0] != threading.get_ident()


def test_a_choice_also_hands_over_the_step_and_an_answer_has_none():
    run = pw.DictationRun(1)
    hang = Hang(30)
    threading.Timer(0.1, lambda: run.decide(pw.SEND_LATER)).start()
    r = run.call(hang.wait, stage=pw.TRANSCRIBING, deadline=30)
    hang.release.set()
    assert r.status == pw.SEND_LATER and r.late is not None
    assert r.late.wait(2)
    assert run.call(lambda: 1, stage=pw.STYLING, deadline=1).late is None
    assert run.call(lambda: 1 / 0, stage=pw.STYLING, deadline=1).late is None


def test_a_step_that_reports_early_is_waited_for_only_until_it_reports():
    """A paste knows how it went at the keystroke, then has a second of
    putting the user's clipboard back. The dictation goes on at the report;
    the rest of the step is handed over as ``late``."""
    run = pw.DictationRun(1)
    ticket = pasteboard.PasteTicket()
    restore = Hang(30)
    reported_at = []

    def paste():
        time.sleep(0.3)                 # between two of the wait's quarter-second looks
        reported_at.append(time.monotonic())
        ticket.report("how it went")
        restore.wait()
        return "the final outcome"
    r = run.call(paste, stage=pw.PASTING, deadline=5.0, early=ticket)
    returned_at = time.monotonic()
    try:
        assert r.ok and r.value == "how it went"
        # Woken by the report, not found by the next look at 0.5 s.
        assert returned_at - reported_at[0] < 0.15
        assert r.late is not None and not r.late.done, "the rest of the step is still running"
    finally:
        restore.release.set()
    assert r.late.wait(2) and r.late.value == "the final outcome"


def test_a_step_that_never_reports_is_waited_for_to_its_end_as_before():
    run = pw.DictationRun(1)
    r = run.call(lambda: "done", stage=pw.PASTING, deadline=1.0, early=pasteboard.PasteTicket())
    assert r.ok and r.value == "done" and r.late is None
    r = run.call(lambda: 1 / 0, stage=pw.PASTING, deadline=1.0, early=pasteboard.PasteTicket())
    assert r.status == "error" and isinstance(r.error, ZeroDivisionError)


def test_a_report_once_the_deadline_has_passed_is_too_late():
    run = pw.DictationRun(1)
    ticket = pasteboard.PasteTicket()
    hang = Hang(30)

    def paste():
        hang.wait()
        ticket.report("too late")
    r = run.call(paste, stage=pw.PASTING, deadline=0.3, early=ticket)
    hang.release.set()
    assert r.status == pw.DEADLINE and r.late is not None


def test_what_was_reported_wins_over_what_the_step_returns():
    """By the time the wait looks, the step may be over too. The report is
    the answer either way, so the dictation sees the same thing every time."""
    run = pw.DictationRun(1)

    def paste():
        ticket.report("reported")
        return "returned"
    for _ in range(20):
        ticket = pasteboard.PasteTicket()
        assert run.call(paste, stage=pw.PASTING, deadline=1.0, early=ticket).value == "reported"


def test_a_click_on_cancel_wins_over_esc():
    """Esc keeps what exists (it also reaches the app in front); the pill's X
    and the offer's Cancel are clicks on Waffler and keep nothing, in either
    order."""
    run = pw.DictationRun(1)
    run.enter(pw.TRANSCRIBING)
    assert run.decide(pw.CANCEL, keep=True) and run.cancelled and run.cancel_keeps
    assert run.decide(pw.CANCEL) and run.cancelled and not run.cancel_keeps
    run = pw.DictationRun(2)
    run.enter(pw.TRANSCRIBING)
    run.decide(pw.CANCEL)
    run.decide(pw.CANCEL, keep=True)
    assert run.cancelled and not run.cancel_keeps


# ── the watchdog's tick (fake clock) ─────────────────────────────────────────

class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def _watchdog(clock, current=True):
    seen = {"begin": [], "working": [], "offer": [], "withdraw": [], "finished": [], "stuck": []}
    wd = pw.PipelineWatchdog(
        on_begin=lambda r: seen["begin"].append(r.generation),
        on_working=lambda r, s: seen["working"].append(s),
        on_offer=lambda r, st: seen["offer"].append(st),
        on_withdraw_offer=lambda r: seen["withdraw"].append(r.generation),
        on_finished=lambda r, o: seen["finished"].append(o),
        on_stuck=lambda r: seen["stuck"].append(r.generation),
        is_current=lambda r: current, clock=clock, autostart=False)
    return wd, seen


def test_the_offer_appears_at_the_threshold_and_only_once():
    clock = Clock()
    wd, seen = _watchdog(clock)
    run = wd.begin(7)
    run.set_audio_seconds(5)
    run.enter(pw.TRANSCRIBING)
    clock.t += 7.9
    wd.tick()
    assert seen["offer"] == []
    clock.t += 0.2
    wd.tick()
    wd.tick()
    assert seen["offer"] == [pw.TRANSCRIBING]


def test_a_long_recording_waits_longer_for_the_offer():
    clock = Clock()
    wd, seen = _watchdog(clock)
    run = wd.begin(1)
    run.set_audio_seconds(60)        # offer after 24 s
    run.enter(pw.TRANSCRIBING)
    clock.t += 20
    wd.tick()
    assert seen["offer"] == []
    clock.t += 5
    wd.tick()
    assert seen["offer"] == [pw.TRANSCRIBING]


def test_the_pill_hears_about_each_whole_second():
    clock = Clock()
    wd, seen = _watchdog(clock)
    wd.begin(1)
    for _ in range(12):
        wd.tick()
        clock.t += 0.25
    assert seen["working"] == [0, 1, 2]


def test_moving_on_withdraws_an_unanswered_offer():
    clock = Clock()
    wd, seen = _watchdog(clock)
    run = wd.begin(1)
    run.enter(pw.TRANSCRIBING)
    clock.t += 9
    wd.tick()
    run.enter(pw.STYLING)
    wd.tick()
    assert seen["withdraw"] == [1]


def test_a_stage_that_outlives_its_limit_is_given_up_on_and_the_app_is_usable_again():
    clock = Clock()
    wd, seen = _watchdog(clock)
    run = wd.begin(3)
    run.enter(pw.SAVING)             # e.g. a History write that never returns
    clock.t += pw.SAVE_LIMIT_S + pw.STUCK_GRACE_S + 1
    wd.tick()
    assert wait_for(lambda: seen["stuck"] == [3], timeout=2)
    assert seen["finished"] == [pw.STUCK]
    assert run.abandoned and run.finished
    assert wd.active() == []
    # The dictation's own ending later changes nothing.
    assert wd.end(run, pw.DONE) is False
    assert seen["finished"] == [pw.STUCK]


def test_every_run_ends_exactly_once():
    wd, seen = _watchdog(Clock())
    run = wd.begin(1)
    assert wd.end(run, pw.DONE) is True
    assert wd.end(run, pw.ERROR) is False
    assert seen["finished"] == [pw.DONE]


def test_an_older_dictation_never_touches_the_pill_of_a_newer_recording():
    clock = Clock()
    wd, seen = _watchdog(clock, current=False)
    run = wd.begin(1)
    run.enter(pw.TRANSCRIBING)
    clock.t += 30
    wd.tick()
    assert seen["working"] == [] and seen["offer"] == []


def test_the_offer_counts_as_on_screen_only_once_shown_and_until_answered():
    """Esc acts only while the offer is really showing: not before the
    threshold, not for a stage whose offer the UI does not draw, not after
    "Keep waiting" or a click on one of its buttons, not in the next stage."""
    clock = Clock()
    wd, seen = _watchdog(clock)
    run = wd.begin(1)
    run.enter(pw.PREPARING)
    clock.t += 9
    wd.tick()
    assert run.offered and not run.offer_on_screen(), "nothing was drawn for this stage"
    run.enter(pw.TRANSCRIBING)
    assert not run.offer_on_screen()
    clock.t += 9
    wd.tick()
    assert seen["offer"][-1] == pw.TRANSCRIBING and not run.offer_on_screen()
    run.offer_shown()
    assert run.offer_on_screen()
    run.decide(pw.KEEP_WAITING)
    assert not run.offer_on_screen()
    run.enter(pw.STYLING)
    clock.t += 9
    wd.tick()
    run.offer_shown()
    assert run.offer_on_screen()
    run.close_offer()                  # one of its buttons was clicked
    assert not run.offer_on_screen()
    wd.end(run, pw.DONE)
    run.offer_shown()
    assert not run.offer_on_screen()


def test_the_watchdog_thread_stops_when_nothing_is_processing():
    wd = pw.PipelineWatchdog(tick_s=0.02)
    run = wd.begin(1)
    assert wait_for(lambda: wd._thread is not None and wd._thread.is_alive(), timeout=1)
    wd.end(run, pw.DONE)
    assert wait_for(lambda: wd._thread is None, timeout=1)


# ── the real _process, end to end, with fakes ────────────────────────────────

@pytest.fixture
def limits(monkeypatch):
    """Offers after 0.4 s; the deadlines are 5 s, well clear of the offer, so
    a test can answer it before any deadline. Deadline tests shrink them."""
    fast_limits(monkeypatch, TRANSCRIBE_DEADLINE_MIN_S=5.0, TRANSCRIBE_DEADLINE_BASE_S=5.0,
                TRANSCRIBE_DEADLINE_MAX_S=5.0, STYLE_DEADLINE_S=5.0)


@pytest.fixture
def short_deadlines(monkeypatch):
    fast_limits(monkeypatch)


def test_a_provider_that_hangs_gets_the_offer_then_cancel_stops_it_without_pasting(
        tmp_path, limits):
    """The verify line for SR2: a provider that would sleep 30 s. The offer
    appears at the threshold, and cancel ends the dictation, nothing pasted."""
    hang = Hang(30)
    p = make_pipeline(tmp_path, transcriber=FakeTranscriber(hang=hang))
    t0 = time.monotonic()
    worker = run_process(p)

    # Straight away: the pill stays up in its working look and the window
    # says it is working. Esc is not armed yet: straight after letting go it
    # belongs to the app in front (the review of Round A).
    assert wait_for(lambda: "show_working" in p.overlay.names(), timeout=1)
    assert p.page.statuses[:1] == ["processing"]
    assert p.hotkey_listener.processing == []
    assert "hide" not in p.overlay.names()

    # At the threshold (shrunk to 0.4 s), the choices, and Esc is armed.
    assert wait_for(lambda: p.overlay.toasts(), timeout=2)
    offer = p.overlay.toasts()[0]
    assert offer["style"] == "info" and offer["heading"] == "Still working on it"
    # One button and a cross now: "Send later", and Cancel as the cross.
    # Keeping waiting is what leaving the pill alone does.
    assert [b["label"] for b in offer["buttons"]] == ["Send later", "Cancel"]
    shown = _as_pill(offer)
    assert (shown.kind, shown.text) == ("ask", "Still working")
    assert shown.button == {"label": "Send later", "action": pw.SEND_LATER}
    assert shown.close == "cancel_processing" and shown.seconds is None
    assert time.monotonic() - t0 >= pw.OFFER_MIN_S * 0.9
    assert wait_for(lambda: p.hotkey_listener.processing[:1] == [True], timeout=1)

    # The pill's X: a click on Waffler itself, so it keeps nothing. (Esc
    # keeps the recording: see the tests further down.)
    p._on_overlay_cancel()
    worker.join(2)
    hang.release.set()
    assert not worker.is_alive(), "cancel did not end the dictation"
    assert p.clipboard.copies == [] and p.clipboard.pastes == []
    assert history(p) == []
    assert p.page.statuses[-1] == "cancelled"
    assert ("end_working", ("quiet",), {}) in p.overlay.calls
    assert p.hotkey_listener.processing[-1] is False
    assert list((tmp_path / "unsent").glob("*.wav")) == [], "a cancel keeps nothing"


def test_the_pill_x_cancels_too(tmp_path, limits):
    hang = Hang(30)
    p = make_pipeline(tmp_path, transcriber=FakeTranscriber(hang=hang))
    worker = run_process(p)
    assert wait_for(lambda: hang.entered.is_set(), timeout=2)
    p._on_overlay_cancel_request()        # the working pill's X
    worker.join(2)
    hang.release.set()
    assert not worker.is_alive()
    assert p.clipboard.pastes == [] and p.page.statuses[-1] == "cancelled"


def test_the_offers_cancel_button_cancels(tmp_path, limits):
    hang = Hang(30)
    p = make_pipeline(tmp_path, transcriber=FakeTranscriber(hang=hang))
    worker = run_process(p)
    assert wait_for(lambda: p.overlay.toasts(), timeout=2)
    p._on_toast_action("cancel_processing")
    worker.join(2)
    hang.release.set()
    assert not worker.is_alive() and p.clipboard.pastes == []


def test_a_provider_that_never_answers_is_stopped_at_the_deadline_and_kept_as_not_sent(
        tmp_path, short_deadlines):
    hang = Hang(30)
    p = make_pipeline(tmp_path, transcriber=FakeTranscriber(hang=hang))
    t0 = time.monotonic()
    worker = run_process(p)
    worker.join(8)
    took = time.monotonic() - t0
    hang.release.set()
    assert not worker.is_alive()
    # Stopped at the deadline, long before the 30 s hang would end. The margin
    # allows for a busy machine: on a fully loaded Mac (several test runs at
    # once, 8 Dec 2026) saving the take for Try again took more than 1.5 s.
    assert took < pw.TRANSCRIBE_DEADLINE_MAX_S + 5.0
    wavs = list((tmp_path / "unsent").glob("recording-*.wav"))
    assert len(wavs) == 1
    [entry] = history(p)
    assert entry["failed"] and entry["unsent_id"] == wavs[0].name
    assert entry["not_sent_reason"] == "timeout"
    assert entry["will_retry"] is True
    assert p.clipboard.pastes == []
    assert p.page.statuses[-1] == "not_sent"
    toast = p.overlay.toasts()[-1]
    assert toast["heading"] == "Not sent" and "Journal" in toast["body"]
    assert [b["action"] for b in toast["buttons"]] == ["open_journal", "dismiss"]
    # On screen: "Not sent. Saved", and one button that opens the Journal.
    shown = _as_pill(toast)
    assert (shown.kind, shown.text) == ("problem", "Not sent. Saved")
    assert shown.button == {"label": "Open", "action": "open_journal"} and shown.seconds is None


def test_send_later_keeps_the_recording_for_later(tmp_path, limits):
    hang = Hang(30)
    p = make_pipeline(tmp_path, transcriber=FakeTranscriber(hang=hang))
    worker = run_process(p)
    assert wait_for(lambda: p.overlay.toasts(), timeout=2)
    p._on_toast_action(pw.SEND_LATER)
    worker.join(2)
    assert not worker.is_alive()
    [entry] = history(p)
    assert entry["failed"] and entry["not_sent_reason"] == "later"
    assert p.overlay.toasts()[-1]["heading"] == "Saved for later"
    assert len(list((tmp_path / "unsent").glob("recording-*.wav"))) == 1, "the recording is kept"
    shown = _as_pill(p.overlay.toasts()[-1])
    assert (shown.kind, shown.text, shown.click) == ("done", "Saved for later", "open_journal")
    hang.release.set()                 # only now: the late words fill the card, and then the recording goes


def test_left_alone_the_offer_keeps_waiting_and_the_dictation_then_finishes(tmp_path, limits):
    """ "Keep waiting" is no longer a button: it is what doing nothing does.
    The pill is not answered at all here."""
    hang = Hang(30)
    p = make_pipeline(tmp_path, transcriber=FakeTranscriber(hang=hang))
    worker = run_process(p)
    assert wait_for(lambda: p.overlay.toasts(), timeout=2)
    assert _as_pill(p.overlay.toasts()[0]).seconds is None, "it never goes, or answers, by itself"
    time.sleep(0.3)
    assert worker.is_alive()
    hang.release.set()
    worker.join(2)
    assert p.clipboard.pastes == ["Ok so ship it on monday."]
    assert p.page.statuses[-1] == "done"
    assert ("end_working", ("done",), {}) in p.overlay.calls
    assert history(p)[0].get("failed") is not True


def test_left_alone_a_slow_clean_up_is_waited_for_and_pasted_cleaned(tmp_path, limits):
    hang = Hang(30)
    p = make_pipeline(tmp_path, styler=FakeStyler(hang=hang))
    worker = run_process(p)
    assert wait_for(lambda: p.overlay.toasts(), timeout=2)
    time.sleep(0.3)
    assert worker.is_alive() and p.clipboard.pastes == []
    hang.release.set()
    worker.join(2)
    assert not worker.is_alive()
    assert len(p.clipboard.pastes) == 1, "the words went in once the clean-up answered"
    assert history(p), "and they are in the Journal"


def test_the_cross_on_the_offer_cancels_and_keeps_nothing_it_did_not_keep_before(tmp_path, limits):
    """The cross is the old Cancel button, with the old Cancel's action."""
    hang = Hang(30)
    p = make_pipeline(tmp_path, transcriber=FakeTranscriber(hang=hang))
    worker = run_process(p)
    assert wait_for(lambda: p.overlay.toasts(), timeout=2)
    p._on_toast_action(_as_pill(p.overlay.toasts()[0]).close)
    worker.join(2)
    hang.release.set()
    assert not worker.is_alive() and p.clipboard.pastes == []
    assert p.page.statuses[-1] == "cancelled"


def test_the_old_keep_waiting_answer_is_still_understood(tmp_path, limits):
    hang = Hang(30)
    p = make_pipeline(tmp_path, transcriber=FakeTranscriber(hang=hang))
    worker = run_process(p)
    assert wait_for(lambda: p.overlay.toasts(), timeout=2)
    p._on_toast_action(pw.KEEP_WAITING)
    time.sleep(0.3)
    assert worker.is_alive()
    hang.release.set()
    worker.join(2)
    assert p.clipboard.pastes == ["Ok so ship it on monday."]
    assert p.page.statuses[-1] == "done"
    assert ("end_working", ("done",), {}) in p.overlay.calls


def test_a_slow_clean_up_offers_paste_as_is_which_pastes_the_words_as_said(tmp_path, limits):
    hang = Hang(30)
    p = make_pipeline(tmp_path, styler=FakeStyler(hang=hang))
    worker = run_process(p)
    assert wait_for(lambda: p.overlay.toasts(), timeout=2)
    offer = p.overlay.toasts()[0]
    assert offer["heading"] == "Still cleaning up"
    assert [b["label"] for b in offer["buttons"]] == ["Paste as is", "Cancel"]
    shown = _as_pill(offer)
    assert (shown.kind, shown.text) == ("ask", "Still tidying")
    assert shown.button == {"label": "Paste as is", "action": pw.PASTE_RAW}
    assert shown.close == "cancel_processing" and shown.seconds is None
    p._on_toast_action(pw.PASTE_RAW)
    worker.join(2)
    hang.release.set()
    assert not worker.is_alive()
    assert p.clipboard.pastes == ["ok so ship it on monday"]
    assert history(p)[0]["styled"] == "ok so ship it on monday"
    # Chosen by the user: no "clean-up failed" message on top.
    assert [t["heading"] for t in p.overlay.toasts()] == ["Still cleaning up"]


def test_a_clean_up_that_never_answers_is_pasted_as_said_at_its_deadline(
        tmp_path, short_deadlines):
    hang = Hang(30)
    p = make_pipeline(tmp_path, styler=FakeStyler(hang=hang))
    worker = run_process(p)
    worker.join(5)
    hang.release.set()
    assert not worker.is_alive()
    assert p.clipboard.pastes == ["ok so ship it on monday"]
    assert p.overlay.toasts()[-1]["heading"] == "Pasted without the clean-up"


def test_a_paste_that_never_returns_cannot_hold_the_dictation(tmp_path, short_deadlines):
    hang = Hang(30)
    p = make_pipeline(tmp_path, clipboard=FakeClipboard(paste_hang=hang))
    t0 = time.monotonic()
    worker = run_process(p)
    worker.join(5)
    took = time.monotonic() - t0
    hang.release.set()
    assert not worker.is_alive(), "a hung paste held the dictation"
    assert took < pw.PASTE_DEADLINE_S + 1.5
    # The words are safe on the clipboard and in the Journal, and the user
    # is told how to paste them.
    assert p.clipboard.copies == ["Ok so ship it on monday."]
    assert history(p)[0]["styled"] == "Ok so ship it on monday."
    toast = p.overlay.toasts()[-1]
    assert toast["heading"] == "Not pasted" and "Ctrl+V" in toast["body"]
    assert p.page.statuses[-1] == "done"


def test_an_exception_in_speech_to_text_keeps_the_recording(tmp_path, limits):
    p = make_pipeline(tmp_path, transcriber=FakeTranscriber(error=ConnectionError("Connection error.")))
    worker = run_process(p)
    worker.join(3)
    assert not worker.is_alive()
    [entry] = history(p)
    assert entry["failed"] and entry["not_sent_reason"] == "offline"
    assert p.page.statuses[-1] == "not_sent"


def test_an_exception_in_the_clean_up_still_pastes_the_words(tmp_path, limits):
    p = make_pipeline(tmp_path, styler=FakeStyler(error=RuntimeError("boom")))
    worker = run_process(p)
    worker.join(3)
    assert not worker.is_alive()
    assert p.clipboard.pastes == ["ok so ship it on monday"]
    assert p.page.statuses[-1] == "done"


def test_an_exception_in_the_pipeline_itself_ends_in_a_plain_message(tmp_path, limits):
    p = make_pipeline(tmp_path)
    p._apply_snippets = lambda text: (_ for _ in ()).throw(ValueError("bad snippet"))
    worker = run_process(p)
    worker.join(3)
    assert not worker.is_alive()
    assert p.page.statuses[-1] == "error"
    assert ("end_working", ("quiet",), {}) in p.overlay.calls
    toast = p.overlay.toasts()[-1]
    assert toast["heading"] == "Something went wrong"
    assert toast["body"] == "Your words are on the clipboard and in the Journal."
    assert p.clipboard.copies == ["ok so ship it on monday"]      # salvaged
    # ...and the toast's "in the Journal" is true: before 3.15 it was not.
    [entry] = history(p)
    assert entry["text"] == "ok so ship it on monday" and not entry.get("failed")
    assert p.page.items and p.page.items[-1]["text"] == "ok so ship it on monday"
    assert p.hotkey_listener.processing[-1] is False


def test_a_journal_that_cannot_be_saved_after_an_error_is_not_claimed(tmp_path, limits):
    p = make_pipeline(tmp_path)
    p._apply_snippets = lambda text: (_ for _ in ()).throw(ValueError("bad snippet"))
    p.ns["append_history_safely"] = lambda item: False
    worker = run_process(p)
    worker.join(3)
    assert not worker.is_alive()
    toast = p.overlay.toasts()[-1]
    assert toast["body"] == "Your words are on the clipboard."
    assert p.clipboard.copies == ["ok so ship it on monday"]


def test_a_vocabulary_that_raises_does_not_cost_the_dictation(tmp_path, limits, monkeypatch):
    import transcribe_whisper
    monkeypatch.setattr(transcribe_whisper, "load_vocab", lambda: ["Pat\\h", 5])
    monkeypatch.setattr(transcribe_whisper, "apply_vocab_changes",
                        lambda text, vocab: (_ for _ in ()).throw(AttributeError("int")))
    p = make_pipeline(tmp_path)
    worker = run_process(p)
    worker.join(3)
    assert not worker.is_alive()
    assert p.clipboard.pastes == ["Ok so ship it on monday."]
    [entry] = history(p)
    assert entry["text"] == "ok so ship it on monday" and "vocab_changes" not in entry
    assert p.page.statuses[-1] == "done"
    assert any("Vocabulary step skipped (AttributeError" in m for m in p.logged)


def test_something_hanging_outside_a_bounded_step_is_given_up_on(tmp_path, monkeypatch):
    fast_limits(monkeypatch, STYLE_DEADLINE_S=0.3, STUCK_GRACE_S=0.3)
    hang = Hang(30)

    p = make_pipeline(tmp_path)

    def stuck_snippets(text):
        hang.wait()
        return text
    p._apply_snippets = stuck_snippets
    worker = run_process(p)
    # The watchdog gives up: the window and the pill are free again.
    assert wait_for(lambda: "error" in p.page.statuses, timeout=3)
    assert ("end_working", ("quiet",), {}) in p.overlay.calls
    assert p.overlay.toasts()[-1]["heading"] == "That took too long"
    # When the hang clears, the dictation must not paste into whatever the
    # user is doing by then, but the words are still kept.
    hang.release.set()
    worker.join(3)
    assert not worker.is_alive()
    assert p.clipboard.pastes == []
    assert history(p)[0]["text"] == "ok so ship it on monday"


def test_a_newer_recording_does_not_throw_away_the_finished_words(tmp_path, limits):
    """Pressing again while one is being cleaned up: no paste (the new one
    owns the window and clipboard), but the words go to the Journal. They
    used to be thrown away by an early return."""
    hang = Hang(30)
    p = make_pipeline(tmp_path, styler=FakeStyler(hang=hang))
    worker = run_process(p)
    assert wait_for(lambda: hang.entered.is_set(), timeout=2)
    with p._processing_lock:           # what on_hotkey_press does
        p.is_recording = True
        p._processing_id += 1
    hang.release.set()
    worker.join(3)
    assert not worker.is_alive()
    assert p.clipboard.copies == [] and p.clipboard.pastes == []
    assert history(p)[0]["styled"] == "Ok so ship it on monday."
    # The older dictation leaves the new recording's pill and label alone.
    assert "end_working" not in p.overlay.names()
    assert p.page.statuses == ["processing"]


def test_a_brushed_key_ends_quietly_without_a_tick(tmp_path, limits):
    p = make_pipeline(tmp_path, wav=b"")
    p._recording_start_time = time.time() - 0.1
    worker = run_process(p)
    worker.join(2)
    assert not worker.is_alive()
    assert p.page.statuses[-1] == "idle"
    assert ("end_working", ("quiet",), {}) in p.overlay.calls


def test_the_release_handler_no_longer_waits_on_the_window_or_hides_the_pill(tmp_path):
    """notify_js_status('processing') used to run before the processing
    thread started; evaluate_js has no timeout on a Mac."""
    src = (ROOT / "app.py").read_text(encoding="utf-8")
    body = src[src.index("    def on_hotkey_release"):src.index("    def toggle_pause")]
    spawn = body.index("self._process(current_id)")
    assert "notify_js_status(\"processing\")" not in body
    # The pill is only hidden when processing could not start at all.
    hide = body.index("self.overlay.hide()")
    assert body.rindex("except RuntimeError", 0, hide) > spawn


def test_page_notifications_never_block(monkeypatch):
    """A window that never answers must not hold up a dictation."""
    tree = ast.parse((ROOT / "app.py").read_text(encoding="utf-8"))
    names = ("_JS_QUEUE_MAX", "_js_queue", "_js_thread", "_js_thread_lock", "_js_dropped",
             "_js_drain", "_post_js", "notify_js_status", "notify_js_new_item")
    nodes = [n for n in tree.body
             if (isinstance(n, ast.Assign) and getattr(n.targets[0], "id", "") in names)
             or (isinstance(n, ast.FunctionDef) and n.name in names)]
    import queue as _queue
    import json as _json
    ns = {"queue": _queue, "json": _json, "threading": threading, "_log_to_file": lambda m: None}
    exec(compile(ast.Module(nodes, []), "<app.py>", "exec"), ns)
    stuck = threading.Event()

    class NeverAnswers:
        def evaluate_js(self, script):
            stuck.wait(30)
    ns["_window"] = NeverAnswers()
    t0 = time.monotonic()
    for _ in range(ns["_JS_QUEUE_MAX"] + 50):
        ns["notify_js_status"]("processing")
        ns["notify_js_new_item"]({"text": "x"})
    took = time.monotonic() - t0
    stuck.set()
    assert took < 1.0, f"notifications blocked for {took:.1f}s"
    assert ns["_js_dropped"][0] > 0


# ── Esc while processing ─────────────────────────────────────────────────────

@pytest.mark.skipif(sys.platform != "win32", reason="windows_hotkey binds ctypes.WINFUNCTYPE")
def test_windows_esc_cancels_while_processing_and_not_otherwise():
    import windows_hotkey as wh
    cancels = []
    listener = wh.WindowsHotkeyListener(on_press=lambda: None, on_release=lambda: None,
                                        on_cancel=lambda: cancels.append(1))

    def esc_down():
        kb = wh.KBDLLHOOKSTRUCT()
        kb.vkCode = wh.VK_ESCAPE
        kb.flags = 0
        listener._ll_keyboard_proc(0, wh.WM_KEYDOWN, ctypes.addressof(kb))

    esc_down()
    time.sleep(0.1)
    assert cancels == [], "Esc outside recording and processing must be left alone"
    listener.set_processing(True)
    esc_down()
    assert wait_for(lambda: cancels == [1], timeout=1)
    listener.set_processing(False)
    esc_down()
    time.sleep(0.1)
    assert cancels == [1]


def test_mac_esc_cancels_while_processing_and_not_otherwise():
    """smart_hotkey imports Quartz, so its two methods are lifted out."""
    tree = ast.parse((ROOT / "src" / "smart_hotkey.py").read_text(encoding="utf-8"))
    klass = next(n for n in tree.body if isinstance(n, ast.ClassDef)
                 and n.name == "SmartHotkeyListener")
    nodes = [n for n in klass.body if isinstance(n, ast.FunctionDef)
             and n.name in ("_on_esc_press", "set_processing")]
    ns = {"_diag_log": lambda m: None}
    exec(compile(ast.Module(nodes, []), "<smart_hotkey.py>", "exec"), ns)
    cancels = []
    listener = types.SimpleNamespace(
        _recording=False, _processing=False, _sticky=False, _hotkey_held=False, _id="L01",
        _fire_cancel=lambda: cancels.append(1), _fire_visual_feedback=lambda e: None)
    esc = types.MethodType(ns["_on_esc_press"], listener)
    set_processing = types.MethodType(ns["set_processing"], listener)
    esc()
    assert cancels == []
    set_processing(True)
    esc()
    assert cancels == [1]
    set_processing(False)
    esc()
    assert cancels == [1]


# ── Esc during processing, through the pipeline (review of Round A) ──────────
# Esc also reaches the app in front, so a reflex Esc straight after letting go
# (closing the emoji picker a Mac's Fn key opens, the Start menu, an
# autocomplete list) used to throw the dictation away with nothing kept. Now
# Esc acts only while the offer is on screen, and keeps what exists.

def test_esc_straight_after_letting_go_is_left_to_the_app_in_front(tmp_path, limits):
    hang = Hang(30)
    p = make_pipeline(tmp_path, transcriber=FakeTranscriber(hang=hang))
    worker = run_process(p)
    assert wait_for(lambda: hang.entered.is_set(), timeout=2)
    assert p.overlay.toasts() == [], "the offer is not up yet"
    p._on_hotkey_cancel()                      # Esc, as the listener passes it on
    hang.release.set()
    worker.join(3)
    assert not worker.is_alive()
    assert p.clipboard.pastes == ["Ok so ship it on monday."]
    assert p.page.statuses[-1] == "done"
    assert any("left to the app in front" in line for line in p.logged)


def test_esc_while_the_offer_is_up_stops_the_wait_and_keeps_the_recording(tmp_path, limits):
    hang = Hang(30)
    p = make_pipeline(tmp_path, transcriber=FakeTranscriber(hang=hang))
    worker = run_process(p)
    assert wait_for(lambda: p.overlay.toasts(), timeout=2)
    assert wait_for(lambda: p.hotkey_listener.processing[-1:] == [True], timeout=1)
    p._on_hotkey_cancel()
    worker.join(2)
    assert not worker.is_alive(), "Esc did not end the wait"
    assert p.clipboard.copies == [] and p.clipboard.pastes == []
    [entry] = history(p)
    assert entry["failed"] and entry["not_sent_reason"] == "cancelled"
    assert entry["will_retry"] is False
    assert (tmp_path / "unsent" / entry["unsent_id"]).is_file()
    toast = p.overlay.toasts()[-1]
    assert toast["heading"] == "Cancelled" and "Journal" in toast["body"]
    assert p.page.statuses[-1] == "cancelled"
    assert p.hotkey_listener.processing[-1] is False
    # Kept, but not waiting to be sent: not counted, and not sent by itself.
    assert p._count_unsent() == 0 and p._unsent_waiting == 0
    calls = p.transcriber.calls
    p._drain_unsent("test", ignore_backoff=True)
    assert p.transcriber.calls == calls
    # The request it stopped waiting for still answers, and it has been
    # paid for: the words go into the card, and nothing is pasted.
    hang.release.set()
    assert wait_for(lambda: "failed" not in history(p)[0], timeout=5)
    assert history(p)[0]["text"] == "ok so ship it on monday"
    assert p.transcriber.calls == calls and p.clipboard.pastes == []


def test_esc_during_the_clean_up_offer_keeps_the_words_and_pastes_nothing(tmp_path, limits):
    hang = Hang(30)
    p = make_pipeline(tmp_path, styler=FakeStyler(hang=hang))
    worker = run_process(p)
    assert wait_for(lambda: any(t["heading"] == "Still cleaning up"
                                for t in p.overlay.toasts()), timeout=3)
    assert wait_for(lambda: p.hotkey_listener.processing[-1:] == [True], timeout=1)
    p._on_hotkey_cancel()
    worker.join(2)
    hang.release.set()
    assert not worker.is_alive()
    assert p.clipboard.copies == [] and p.clipboard.pastes == []
    [entry] = history(p)
    assert entry["text"] == "ok so ship it on monday" and not entry.get("failed")
    assert p.page.statuses[-1] == "cancelled"
    assert p.overlay.toasts()[-1]["heading"] == "Cancelled"
    assert ("end_working", ("quiet",), {}) in p.overlay.calls


def test_after_keep_waiting_esc_belongs_to_the_app_in_front_again(tmp_path, limits):
    hang = Hang(30)
    p = make_pipeline(tmp_path, transcriber=FakeTranscriber(hang=hang))
    worker = run_process(p)
    assert wait_for(lambda: p.overlay.toasts(), timeout=2)
    p._on_toast_action(pw.KEEP_WAITING)
    assert p.hotkey_listener.processing[-1] is False
    p._on_hotkey_cancel()
    time.sleep(0.3)
    assert worker.is_alive(), "Esc after Keep waiting stopped the dictation"
    hang.release.set()
    worker.join(3)
    assert p.clipboard.pastes == ["Ok so ship it on monday."]


def test_esc_while_recording_still_discards_the_recording(tmp_path, limits):
    p = make_pipeline(tmp_path)
    p.is_recording = True
    p._on_hotkey_cancel()
    assert p.is_recording is False and p._processing_cancelled.is_set()
    assert "hide" in p.overlay.names()
    assert history(p) == []


def test_both_listeners_pass_esc_to_the_entry_point_that_keeps_the_recording():
    src = (ROOT / "app.py").read_text(encoding="utf-8")
    assert src.count("on_cancel=self._on_hotkey_cancel") == 2
    assert src.count("on_cancel=_pipeline._on_hotkey_cancel") == 2, "after a hotkey change too"
    assert "on_cancel=self._on_overlay_cancel," in src      # the overlay's X
    tree = ast.parse(src)
    klass = next(n for n in tree.body if isinstance(n, ast.ClassDef)
                 and n.name == "WafflerPipeline")
    begin = next(n for n in klass.body if isinstance(n, ast.FunctionDef) and n.name == "_ui_begin")
    assert "_set_listener_processing(True)" not in ast.unparse(begin), \
        "Esc must not be armed straight after letting go"


# ── A recording that is slow to stop (review of Round A) ─────────────────────

def test_a_slow_stop_keeps_the_finished_recording_and_sends_it(tmp_path, monkeypatch):
    fast_limits(monkeypatch, PREPARE_DEADLINE_S=0.4)
    hang = Hang(30)
    p = make_pipeline(tmp_path)
    p.audio = FakeAudio(speech_wav(3.0), hang=hang)
    worker = run_process(p)
    worker.join(3)
    assert not worker.is_alive(), "the dictation must not wait for stop() for ever"
    assert p.overlay.toasts()[-1]["heading"] == "Your mic was slow to stop"
    assert p.page.statuses[-1] == "error"
    assert history(p) == [] and p.transcriber.calls == 0
    # stop() returns: the recording is kept, then sent, and nothing is pasted.
    hang.release.set()
    assert wait_for(lambda: history(p) and "failed" not in history(p)[0], timeout=5)
    [entry] = history(p)
    assert entry["text"] == "ok so ship it on monday"
    assert p.clipboard.copies == [] and p.clipboard.pastes == []
    assert list((tmp_path / "unsent").glob("*.wav")) == []


def test_a_slow_stop_with_no_speech_in_it_is_not_kept(tmp_path, monkeypatch):
    fast_limits(monkeypatch, PREPARE_DEADLINE_S=0.4)
    hang = Hang(30)
    p = make_pipeline(tmp_path)
    p.audio = FakeAudio(_silent_wav(3.0), hang=hang)
    worker = run_process(p)
    worker.join(3)
    hang.release.set()
    assert wait_for(lambda: any("no speech in it" in line for line in p.logged), timeout=3)
    assert history(p) == [] and not (tmp_path / "unsent").exists()


def _silent_wav(seconds):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(bytes(int(seconds * 16000) * 2))
    return buf.getvalue()
