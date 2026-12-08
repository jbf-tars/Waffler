"""A dictation overtaken by a newer one is pasted in order, never lost and never interleaved.

Round two of the dictation audit (December 2026). Dictate in quick bursts and
the first burst used to be kept out of the document: saved in the Journal only,
because the newer take "owns the window and the clipboard". Round one at least
said so. Now (src/paste_order.py):

  * an older take whose words are ready while the next one is recorded waits,
    and goes in the moment that recording ends, before the newer words;
  * a newer take that is ready first waits for the older one (a few seconds at
    most), and an older take is never typed after a newer one;
  * an older take goes in only where it was dictated: never into another app
    or window, nothing brought to the front, nothing put on the clipboard. It
    is then kept as a card in the Journal, and the person is told once the
    newer take is over.

The real pipeline from app.py runs against tests/_pipeline_harness.py: no
network, no keys, no clipboard, no overlay.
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
import pasteboard  # noqa: E402
import pipeline_watchdog as pw  # noqa: E402
from _pipeline_harness import (  # noqa: E402
    FakeStyler, FakeTranscriber, Hang, fast_limits, history, make_pipeline, run_process, wait_for,
)
from text_context import AppContext  # noqa: E402

FIRST = "Ok so ship it on monday."
HEADING = "An earlier dictation wasn't pasted"


@pytest.fixture
def limits(monkeypatch):
    fast_limits(monkeypatch)
    monkeypatch.setattr(paste_order, "ORDER_WAIT_S", 2.0)


class Words(FakeTranscriber):
    """Each take says its own words: the first call A, the second B..."""

    def __init__(self, texts, hangs=None):
        super().__init__(texts[0])
        self.texts = list(texts)
        self.hangs = dict(hangs or {})
        self._n = 0
        self._lock = threading.Lock()

    def transcribe_sync(self, audio_bytes):
        with self._lock:
            n = self._n
            self._n += 1
        hang = self.hangs.get(n)
        if hang is not None:
            hang.wait()
        self.calls += 1
        self.last_speech_seconds = 3.0
        self._last_cloud_provider = "groq"
        return self.texts[n]


class Plain(FakeStyler):
    """The words as said, so each take is easy to tell apart."""

    def style(self, transcript, app_context=None):
        self.calls += 1
        if self.hang is not None and self.calls == 1:
            self.hang.wait()
        return transcript, {"input_tokens": 0, "output_tokens": 0, "api_used": False,
                            "provider": "groq"}


class Timed(H.FakeClipboard):
    """Records when each paste began and reported, to see no two overlap."""

    def __init__(self):
        super().__init__()
        self.events = []
        self._lock = threading.Lock()

    def paste_text(self, text, window_handle=None, restore=True, settle_delay=None, ticket=None,
                   guard=None):
        with self._lock:
            self.events.append(("start", text, time.monotonic()))
        time.sleep(0.05)
        out = super().paste_text(text, window_handle, restore, settle_delay, ticket, guard)
        with self._lock:
            self.events.append(("end", text, time.monotonic()))
        return out


def _press_again(p):
    """What on_hotkey_press does for the newer take: a new generation, recording."""
    with p._processing_lock:
        p.is_recording = True
        p._processing_id += 1
        p._current_press_id = p._processing_id
    return p._processing_id


def _key_up(p):
    """The newer take's key comes up: what on_hotkey_release does first."""
    with p._processing_lock:
        p.is_recording = False
    p._turns().begin(p._current_press_id)


def _headings(p):
    return [t.get("heading") for t in p.overlay.toasts()]


def _pipe(tmp_path, texts=("first take", "second take"), hangs=None, styler=None, clipboard=None):
    return make_pipeline(tmp_path, transcriber=Words(list(texts), hangs), styler=styler or Plain(),
                         clipboard=clipboard)


# ── the order book on its own ───────────────────────────────────────────────

def test_a_take_waits_for_older_takes_and_never_types_after_a_newer_one():
    order = paste_order.PasteOrder()
    order.begin(1)
    order.begin(2)
    assert order.wait_for_older(2, 0.05) is False        # 1 is still open
    order.settle(1)
    assert order.wait_for_older(2, 0.05) is True
    assert order.claim(2) is True
    assert order.claim(1) is False                       # 2 went in: 1 never goes in after it
    assert order.claim(2) is True                        # the same take again is fine
    assert order.typed_after(1) and not order.typed_after(2)


def test_waiting_wakes_the_moment_the_older_take_settles():
    order = paste_order.PasteOrder()
    order.begin(1)
    threading.Timer(0.1, order.settle, args=(1,)).start()
    t0 = time.monotonic()
    assert order.wait_for_older(2, 5.0) is True
    assert time.monotonic() - t0 < 1.0


def test_a_deferred_take_counts_as_waiting_until_it_settles():
    order = paste_order.PasteOrder()
    order.defer(3)
    assert order.waiting() and order.older_open(4) == [3]
    order.settle(3)
    order.settle(3)
    assert not order.waiting() and order.older_open(4) == []


# ── through the pipeline ────────────────────────────────────────────────────

def test_words_ready_while_the_next_take_records_go_in_when_that_recording_ends(tmp_path, limits):
    hang = Hang(30)
    p = _pipe(tmp_path, styler=Plain(hang=hang))
    first = run_process(p, 1)
    assert wait_for(lambda: hang.entered.is_set(), timeout=2)
    _press_again(p)                                       # the second take starts recording
    hang.release.set()
    first.join(3)
    assert not first.is_alive()
    time.sleep(0.2)
    assert p.clipboard.pastes == [], "nothing is typed while the next take is being spoken"
    assert history(p)[0]["styled"] == "first take"
    _key_up(p)
    assert wait_for(lambda: p.clipboard.pastes == ["first take"], timeout=3)
    run_process(p, 2).join(3)
    assert p.clipboard.pastes == ["first take", "second take"]
    assert HEADING not in _headings(p)


def test_the_older_take_goes_in_first_even_when_the_newer_is_ready_first(tmp_path, limits):
    hang = Hang(30)
    p = _pipe(tmp_path, hangs={0: hang})
    first = run_process(p, 1)
    assert wait_for(lambda: hang.entered.is_set(), timeout=2)
    _press_again(p)
    _key_up(p)
    second = run_process(p, 2)                            # ready long before the first
    time.sleep(0.3)
    assert p.clipboard.pastes == [], "the newer words wait for the older ones"
    hang.release.set()
    first.join(3)
    second.join(3)
    assert p.clipboard.pastes == ["first take", "second take"]


def test_an_older_take_still_not_ready_is_never_typed_after_the_newer_one(tmp_path, limits, monkeypatch):
    monkeypatch.setattr(paste_order, "ORDER_WAIT_S", 0.3)
    hang = Hang(30)
    p = _pipe(tmp_path, hangs={0: hang})
    first = run_process(p, 1)
    assert wait_for(lambda: hang.entered.is_set(), timeout=2)
    _press_again(p)
    _key_up(p)
    run_process(p, 2).join(3)
    assert p.clipboard.pastes == ["second take"], "the newer one goes in after a short wait"
    hang.release.set()
    first.join(3)
    assert p.clipboard.pastes == ["second take"], "never out of order"
    assert {h["styled"] for h in history(p)} == {"first take", "second take"}
    assert wait_for(lambda: HEADING in _headings(p), timeout=3)
    [toast] = [t for t in p.overlay.toasts() if t.get("heading") == HEADING]
    assert "Journal" in toast["body"] and toast["buttons"][0]["action"] == "open_journal"


def test_an_older_take_whose_app_is_no_longer_in_front_is_kept_as_a_card(tmp_path, limits, monkeypatch):
    import text_context
    front = {"app": AppContext("com.apple.mail", "Mail", "", "email")}
    monkeypatch.setattr(text_context, "frontmost_app", lambda read_title=True: front["app"])
    hang = Hang(30)
    p = _pipe(tmp_path, styler=Plain(hang=hang))
    first = run_process(p, 1)
    assert wait_for(lambda: hang.entered.is_set(), timeout=2)
    _press_again(p)
    hang.release.set()
    first.join(3)
    front["app"] = AppContext("com.tinyspeck.slackmacgap", "Slack", "", "chat")
    _key_up(p)
    time.sleep(0.3)
    assert p.clipboard.pastes == [] and p.clipboard.copies == [], \
        "not typed into Slack, and the clipboard belongs to the newer take"
    assert history(p)[0]["styled"] == "first take"
    assert wait_for(lambda: HEADING in _headings(p), timeout=3)
    [toast] = [t for t in p.overlay.toasts() if t.get("heading") == HEADING]
    assert "another app" in toast["body"].lower() and "Journal" in toast["body"]


def test_windows_never_brings_the_earlier_window_back_to_type_into_it(tmp_path, limits):
    class Win(H.FakeClipboard):
        front = 111

        def get_focused_window(self):
            return self.front
    hang = Hang(30)
    clip = Win()
    p = _pipe(tmp_path, styler=Plain(hang=hang), clipboard=clip)
    first = run_process(p, 1)                             # the take ended in window 111
    assert wait_for(lambda: hang.entered.is_set(), timeout=2)
    _press_again(p)
    hang.release.set()
    first.join(3)
    clip.front = 222                                      # another window of the same app
    _key_up(p)
    time.sleep(0.3)
    assert clip.paste_calls == [], "nothing is brought to the front for an older take"
    assert wait_for(lambda: HEADING in _headings(p), timeout=3)


def test_windows_types_the_earlier_take_into_its_window_when_it_is_still_in_front(tmp_path, limits):
    class Win(H.FakeClipboard):
        def get_focused_window(self):
            return 111
    hang = Hang(30)
    clip = Win()
    p = _pipe(tmp_path, styler=Plain(hang=hang), clipboard=clip)
    first = run_process(p, 1)
    assert wait_for(lambda: hang.entered.is_set(), timeout=2)
    _press_again(p)
    hang.release.set()
    first.join(3)
    _key_up(p)
    assert wait_for(lambda: clip.pastes == ["first take"], timeout=3)
    assert clip.paste_calls[0]["window"] is None, "Ctrl+V goes to the window in front, which is its own"


def test_a_cancelled_newer_take_still_lets_the_earlier_words_in(tmp_path, limits):
    hang = Hang(30)
    p = _pipe(tmp_path, styler=Plain(hang=hang))
    first = run_process(p, 1)
    assert wait_for(lambda: hang.entered.is_set(), timeout=2)
    _press_again(p)
    hang.release.set()
    first.join(3)
    p._on_overlay_cancel()                                # the newer take is thrown away
    assert wait_for(lambda: p.clipboard.pastes == ["first take"], timeout=3)


def test_two_pastes_never_overlap(tmp_path, limits):
    clip = Timed()
    hang = Hang(30)
    p = _pipe(tmp_path, hangs={0: hang}, clipboard=clip)
    first = run_process(p, 1)
    assert wait_for(lambda: hang.entered.is_set(), timeout=2)
    _press_again(p)
    _key_up(p)
    second = run_process(p, 2)
    time.sleep(0.1)
    hang.release.set()
    first.join(3)
    second.join(3)
    names = [(kind, text) for kind, text, _t in clip.events]
    assert names == [("start", "first take"), ("end", "first take"),
                     ("start", "second take"), ("end", "second take")]


def test_waiting_for_a_very_long_newer_take_gives_up_and_keeps_the_card(tmp_path, limits, monkeypatch):
    monkeypatch.setattr(paste_order, "DEFER_MAX_S", 0.3)
    hang = Hang(30)
    p = _pipe(tmp_path, styler=Plain(hang=hang))
    first = run_process(p, 1)
    assert wait_for(lambda: hang.entered.is_set(), timeout=2)
    _press_again(p)
    hang.release.set()
    first.join(3)
    time.sleep(0.6)                                       # still recording, long past the wait
    _key_up(p)
    time.sleep(0.3)
    assert p.clipboard.pastes == []
    assert history(p)[0]["styled"] == "first take"
    assert wait_for(lambda: HEADING in _headings(p), timeout=3)


def test_the_journal_entry_says_the_waiting_words_were_pasted_after_all(tmp_path, limits):
    hang = Hang(30)
    p = _pipe(tmp_path, styler=Plain(hang=hang))
    first = run_process(p, 1)
    assert wait_for(lambda: hang.entered.is_set(), timeout=2)
    _press_again(p)
    hang.release.set()
    first.join(3)
    assert history(p)[0].get("paste") == "not_pasted"
    _key_up(p)
    assert wait_for(lambda: history(p)[0].get("paste") == "pasted", timeout=3)


def test_an_older_take_waiting_to_go_in_keeps_transforms_and_paste_last_away(tmp_path, limits):
    hang = Hang(30)
    p = _pipe(tmp_path, styler=Plain(hang=hang))
    first = run_process(p, 1)
    assert wait_for(lambda: hang.entered.is_set(), timeout=2)
    _press_again(p)
    hang.release.set()
    first.join(3)
    with p._processing_lock:
        p.is_recording = False                           # but the waiting take has not gone in yet
    p._turns().defer(1)
    assert p._dictation_busy()
    p._turns().settle(1)


def test_an_esc_kept_or_abandoned_take_still_never_pastes(tmp_path, limits):
    hang = Hang(30)
    p = _pipe(tmp_path, styler=Plain(hang=hang))
    worker = run_process(p, 1)
    assert wait_for(lambda: hang.entered.is_set(), timeout=2)
    run = p._watchdog.current_run()
    run.enter(pw.STYLING)
    run._offer_visible_stage = None
    with run._lock:
        run.offered = True
    run.offer_shown()
    run.decide(pw.CANCEL, keep=True)                      # Esc while the offer was up
    _press_again(p)
    hang.release.set()
    worker.join(3)
    _key_up(p)
    time.sleep(0.3)
    assert p.clipboard.pastes == []
