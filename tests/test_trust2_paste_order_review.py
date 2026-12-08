"""Dictations in order: the cases a review of round two found (December 2026).

  * A take stopped by Waffler after a long silence is never typed, even when
    a newer take overtook it: nobody is waiting at the cursor for its words.
  * A take that waited for an older one, and saw a newer take begin
    recording meanwhile, is not typed while that take is spoken: it waits for
    the recording to end, then goes in after the older one.
  * A take whose words only went to the clipboard (the person moved on) does
    not stop an older take from going in where it was dictated.
  * An older take's place is checked again right before the keystroke: the
    waits before it (the clipboard, the keys) leave time to move on.
  * A processing thread that could not start does not hold up every later
    take, and leaves no copy on disk to come back as a second card.
  * Marking an older take's Journal entry as pasted keeps an edit the person
    made to it meanwhile.

The real pipeline from app.py runs against tests/_pipeline_harness.py.
"""
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

import _pipeline_harness as H  # noqa: E402
import paste_order  # noqa: E402
import text_context  # noqa: E402
from _pipeline_harness import Hang, fast_limits, history, make_pipeline, run_process, wait_for  # noqa: E402
from test_trust2_paste_in_order import Plain, Words, _key_up, _press_again  # noqa: E402
from text_context import AppContext  # noqa: E402

HEADING = "An earlier dictation wasn't pasted"
MAIL = AppContext("com.apple.mail", "Mail", "", "email")
NOTES = AppContext("com.apple.Notes", "Notes", "", "other")
SLACK = AppContext("com.tinyspeck.slackmacgap", "Slack", "", "work")


@pytest.fixture
def limits(monkeypatch):
    fast_limits(monkeypatch)
    monkeypatch.setattr(paste_order, "ORDER_WAIT_S", 2.0)


@pytest.fixture
def front(monkeypatch):
    state = {"app": MAIL}
    monkeypatch.setattr(text_context, "frontmost_app", lambda read_title=True: state["app"])
    return state


def _headings(p):
    return [t.get("heading") for t in p.overlay.toasts()]


def test_an_overtaken_take_stopped_for_silence_is_never_typed(tmp_path, limits):
    hang = Hang(30)
    p = make_pipeline(tmp_path, transcriber=Words(["first take", "second take"]),
                      styler=Plain(hang=hang))
    p._stop_reasons[1] = "silence"                       # the guard stopped take 1
    first = run_process(p, 1)
    assert wait_for(lambda: hang.entered.is_set(), timeout=2)
    _press_again(p)
    hang.release.set()
    first.join(3)
    _key_up(p)
    time.sleep(0.3)
    assert p.clipboard.pastes == [] and p.clipboard.copies == []
    assert history(p)[0]["styled"] == "first take"
    assert wait_for(lambda: HEADING in _headings(p), timeout=3)
    [toast] = [t for t in p.overlay.toasts() if t.get("heading") == HEADING]
    assert "silence" in toast["body"]


def test_a_take_waiting_its_turn_is_not_typed_while_a_newer_take_is_spoken(tmp_path, limits):
    hang = Hang(30)
    p = make_pipeline(tmp_path, transcriber=Words(["first take", "second take"], hangs={0: hang}),
                      styler=Plain())
    first = run_process(p, 1)
    assert wait_for(lambda: hang.entered.is_set(), timeout=2)
    _press_again(p)                                       # take 2 records...
    _key_up(p)                                            # ...and ends
    second = run_process(p, 2)                            # ready first: waits for take 1
    time.sleep(0.3)
    _press_again(p)                                       # take 3 starts while take 2 waits
    hang.release.set()
    first.join(3)
    second.join(4)
    time.sleep(0.3)
    assert p.clipboard.pastes == [], "nothing typed while take 3 is being spoken"
    _key_up(p)                                            # take 3's key comes up
    assert wait_for(lambda: p.clipboard.pastes == ["first take", "second take"], timeout=4)


def test_a_take_that_only_went_to_the_clipboard_leaves_an_older_one_free(tmp_path, limits,
                                                                         monkeypatch, front):
    monkeypatch.setattr(paste_order, "ORDER_WAIT_S", 0.3)
    hang = Hang(30)
    p = make_pipeline(tmp_path, transcriber=Words(["first take", "second take"], hangs={0: hang}),
                      styler=Plain())
    front["app"] = NOTES                                  # take 1 ends in Notes
    first = run_process(p, 1)
    assert wait_for(lambda: hang.entered.is_set(), timeout=2)
    _press_again(p)
    front["app"] = MAIL                                   # take 2 ends in Mail...
    _key_up(p)
    second = threading.Thread(target=p._process, args=(2,), daemon=True)
    second.start()
    time.sleep(0.1)
    front["app"] = NOTES                                  # ...and the person goes back to Notes
    second.join(3)
    assert p.clipboard.copies == ["second take"] and p.clipboard.pastes == [], \
        "take 2 moved on: on the clipboard, not typed"
    hang.release.set()
    first.join(3)
    assert p.clipboard.pastes == ["first take"], "take 1 still goes in where it was dictated"


def test_an_older_takes_place_is_checked_again_right_before_the_keystroke(tmp_path, limits,
                                                                          monkeypatch):
    reads = {"n": 0}

    def frontmost(read_title=True):
        reads["n"] += 1
        return MAIL if reads["n"] <= 2 else SLACK         # moves on during the paste's own waits
    monkeypatch.setattr(text_context, "frontmost_app", frontmost)
    hang = Hang(30)
    p = make_pipeline(tmp_path, transcriber=Words(["first take", "second take"]),
                      styler=Plain(hang=hang))
    first = run_process(p, 1)                             # release: read 1
    assert wait_for(lambda: hang.entered.is_set(), timeout=2)
    _press_again(p)
    hang.release.set()
    first.join(3)
    _key_up(p)                                            # first check: read 2 (Mail); the keystroke's: Slack
    time.sleep(0.4)
    assert p.clipboard.pastes == []
    assert p.clipboard.paste_calls and p.clipboard.paste_calls[0]["guard"] is not None
    assert wait_for(lambda: HEADING in _headings(p), timeout=3)


def test_a_processing_thread_that_cannot_start_holds_nothing_up(tmp_path, monkeypatch):
    p = make_pipeline(tmp_path)
    with p._processing_lock:
        p.is_recording = True
        p._current_press_id = p._processing_id = 4
    discarded = []
    p._discard_take_spool = discarded.append
    real_thread = threading.Thread

    class NoThreads(real_thread):
        def start(self):
            if self.name.startswith("Process-"):
                raise RuntimeError("can't start new thread")
            return super().start()
    monkeypatch.setattr(threading, "Thread", NoThreads)
    p.on_hotkey_release()
    monkeypatch.setattr(threading, "Thread", real_thread)
    assert p._turns().older_open(5) == [], "the next take does not wait for this one"
    assert discarded == [4], "kept as Not sent, so its copy on disk goes"
    assert [h.get("failed") for h in history(p)] == [True]


def test_marking_an_older_take_pasted_keeps_an_edit_made_meanwhile(tmp_path, limits):
    hang = Hang(30)
    p = make_pipeline(tmp_path, transcriber=Words(["first take", "second take"]),
                      styler=Plain(hang=hang))
    first = run_process(p, 1)
    assert wait_for(lambda: hang.entered.is_set(), timeout=2)
    _press_again(p)
    hang.release.set()
    first.join(3)
    entries = history(p)
    entries[0]["edited_text"] = "the first take, corrected"          # an edit in the Journal
    p.ns["save_history"](entries)
    _key_up(p)
    assert wait_for(lambda: history(p)[0].get("paste") == "pasted", timeout=3)
    assert history(p)[0]["edited_text"] == "the first take, corrected"
