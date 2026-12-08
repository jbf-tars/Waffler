"""A dictation that was not pasted because a newer one started is not kept silent.

Found in the dictation audit (December 2026). Press the hotkey again while a
dictation is still being turned into text (dictating in quick bursts does it)
and the older one is kept in the Journal but not pasted: the newer take owns
the window and the clipboard (src/pipeline_policy.py). That much is right,
but nothing said so. The person saw the second burst pasted and the first
simply missing from what they were writing.

Now, once the newer take is over and nothing is being processed, one message
says the earlier words are in the Journal, with Show in Journal. Never while
the person is speaking, and never over the newer dictation's own pill.

The real pipeline from app.py runs against tests/_pipeline_harness.py: no
network, no keys, no clipboard, no overlay.
"""
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from _pipeline_harness import (  # noqa: E402
    FakeStyler, Hang, fast_limits, history, make_pipeline, run_process, wait_for,
)

HEADING = "An earlier dictation wasn't pasted"


@pytest.fixture
def limits(monkeypatch):
    fast_limits(monkeypatch)


def _superseded(tmp_path):
    hang = Hang(30)
    p = make_pipeline(tmp_path, styler=FakeStyler(hang=hang))
    worker = run_process(p)
    assert wait_for(lambda: hang.entered.is_set(), timeout=2)
    with p._processing_lock:               # what on_hotkey_press does
        p.is_recording = True
        p._processing_id += 1
    hang.release.set()
    worker.join(3)
    assert not worker.is_alive()
    return p


def _headings(p):
    return [t.get("heading") for t in p.overlay.toasts()]


def test_nothing_is_said_while_the_newer_take_is_recording(tmp_path, limits):
    p = _superseded(tmp_path)
    assert history(p)[0]["styled"] == "Ok so ship it on monday."
    assert p.clipboard.pastes == []
    time.sleep(0.4)
    assert HEADING not in _headings(p)


def test_once_the_newer_take_is_over_the_earlier_words_go_in(tmp_path, limits):
    """Round two of the dictation audit (src/paste_order.py): the earlier
    words are no longer kept out of the document. They go in the moment the
    newer take's recording ends, before its own words, and nothing needs
    saying (tests/test_trust2_paste_in_order.py has the rest)."""
    p = _superseded(tmp_path)
    p.is_recording = False                 # the newer take's key came up
    assert wait_for(lambda: p.clipboard.pastes == ["Ok so ship it on monday."], timeout=3)
    time.sleep(0.3)
    assert HEADING not in _headings(p)


def test_when_the_earlier_words_cannot_go_in_it_says_where_they_are(tmp_path, limits, monkeypatch):
    import text_context
    from text_context import AppContext
    front = {"app": AppContext("com.apple.mail", "Mail", "", "email")}
    monkeypatch.setattr(text_context, "frontmost_app", lambda read_title=True: front["app"])
    p = _superseded(tmp_path)
    front["app"] = AppContext("com.apple.Notes", "Notes", "", "notes")
    p.is_recording = False                 # the newer take's key came up, in another app
    assert wait_for(lambda: HEADING in _headings(p), timeout=3)
    [toast] = [t for t in p.overlay.toasts() if t.get("heading") == HEADING]
    assert "Journal" in toast["body"]
    assert toast["buttons"][0]["action"] == "open_journal"
    assert p.clipboard.pastes == []


def test_a_dictation_that_pasted_says_nothing_of_the_kind(tmp_path, limits):
    p = make_pipeline(tmp_path)
    run_process(p).join(3)
    time.sleep(0.3)
    assert HEADING not in _headings(p)
    assert p.clipboard.pastes == ["Ok so ship it on monday."]
