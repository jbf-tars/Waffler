"""A dictation is never typed into an app the person moved to after it ended.

Found in the dictation audit (December 2026): the Transform and Command
shortcuts already refuse to paste when another app is in front by the time
their result is ready (src/transform_action.py, src/command_action.py
``_moved``), but a dictation did not ask. Dictate into Slack, let go, click
into Mail or a terminal while it is being turned into text, and the words were
pasted there: on a Mac into whatever had the focus, on Windows after
SetForegroundWindow had tried to pull the old window back (which Windows may
refuse, and then the keystroke goes to the new one).

The app in front when the take ENDS is the one the words are for (with
hands-free, the person may start the take anywhere and click into the right
box before stopping it). If another app is in front when the words are ready,
nothing is typed: the words go on the clipboard, the message says so, and the
Journal has them. Unknown on either side: pasted as before.

The real pipeline from app.py runs against the fakes in
tests/_pipeline_harness.py: no network, no keys, no clipboard, no overlay.
"""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

import history_meta  # noqa: E402
import text_context  # noqa: E402
from _pipeline_harness import (  # noqa: E402
    FakeClipboard, fast_limits, history, make_pipeline, run_process,
)

STYLED = "Ok so ship it on monday."
SLACK = text_context.make_context("com.tinyspeck.slackmacgap", "Slack")
MAIL = text_context.make_context("com.apple.mail", "Mail")


@pytest.fixture
def limits(monkeypatch):
    fast_limits(monkeypatch)


class Fronts:
    """The app in front, one answer per look: the first look is when the take
    ends, the last when the words are ready to paste."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.looks = 0

    def __call__(self, read_title=None):
        self.looks += 1
        if len(self.answers) > 1:
            return self.answers.pop(0)
        return self.answers[0]


def _dictate(p, timeout=5):
    worker = run_process(p)
    worker.join(timeout)
    assert not worker.is_alive()
    return p


def test_same_app_when_the_words_are_ready_is_pasted(tmp_path, limits, monkeypatch):
    monkeypatch.setattr(text_context, "frontmost_app", Fronts(SLACK, SLACK))
    p = _dictate(make_pipeline(tmp_path))
    assert p.clipboard.pastes == [STYLED]
    assert history(p)[0]["paste"] == history_meta.PASTE_PASTED


def test_another_app_in_front_gets_nothing_typed(tmp_path, limits, monkeypatch):
    fronts = Fronts(SLACK, MAIL)
    monkeypatch.setattr(text_context, "frontmost_app", fronts)
    p = _dictate(make_pipeline(tmp_path))
    assert p.clipboard.pastes == [], "nothing typed into Mail"
    assert p.clipboard.paste_calls == []
    assert p.clipboard.copies == [STYLED], "the words are on the clipboard"
    [entry] = history(p)
    assert entry["styled"] == STYLED and entry["paste"] == history_meta.PASTE_COPIED
    [toast] = p.overlay.toasts()
    assert toast["heading"] == "Not pasted"
    assert "switched" in toast["body"] and "clipboard" in toast["body"]
    assert p._last_result.get() == STYLED, "Paste last can still reach it"
    assert fronts.looks >= 2


def test_moved_on_and_the_clipboard_refused_says_the_journal_has_them(tmp_path, limits, monkeypatch):
    monkeypatch.setattr(text_context, "frontmost_app", Fronts(SLACK, MAIL))
    p = _dictate(make_pipeline(tmp_path, clipboard=FakeClipboard(copy_ok=False)))
    assert p.clipboard.pastes == []
    [entry] = history(p)
    assert entry["paste"] == history_meta.PASTE_NOT_PASTED
    [toast] = p.overlay.toasts()
    assert "Journal" in toast["body"] and "clipboard" not in toast["body"].split(".")[-2]


@pytest.mark.parametrize("fronts", [
    (text_context.UNKNOWN, MAIL),        # could not tell at the end of the take
    (SLACK, text_context.UNKNOWN),       # could not tell at the paste
])
def test_not_knowing_pastes_as_before(tmp_path, limits, monkeypatch, fronts):
    monkeypatch.setattr(text_context, "frontmost_app", Fronts(*fronts))
    p = _dictate(make_pipeline(tmp_path))
    assert p.clipboard.pastes == [STYLED]


def test_the_check_does_not_mind_letter_case(tmp_path, limits, monkeypatch):
    """Windows gives a program's name, and two looks can differ only in case."""
    monkeypatch.setattr(text_context, "frontmost_app",
                        Fronts(text_context.make_context("", "Code.exe"),
                               text_context.make_context("", "code.exe")))
    p = _dictate(make_pipeline(tmp_path))
    assert p.clipboard.pastes == [STYLED]


def test_auto_paste_off_only_copies_and_never_looks(tmp_path, limits, monkeypatch):
    fronts = Fronts(SLACK, MAIL)
    monkeypatch.setattr(text_context, "frontmost_app", fronts)
    (tmp_path / "settings.json").write_text(json.dumps({"auto_paste": False}), encoding="utf-8")
    p = _dictate(make_pipeline(tmp_path))
    assert p.clipboard.copies == [STYLED] and p.clipboard.pastes == []
    assert [t for t in p.overlay.toasts() if t.get("heading") == "Not pasted"] == []


class WindowClipboard(FakeClipboard):
    """Windows: the window in front is a handle. The press saw ``first``; by
    the time the take ended ``now`` was in front."""

    def __init__(self, now):
        super().__init__()
        self.now = now

    def get_focused_window(self):
        return self.now


def test_the_paste_goes_to_the_window_the_take_ended_in(tmp_path, limits, monkeypatch):
    """Hands-free on Windows: started in one window, the person clicked into
    another and stopped there. The paste used to pull the first window back
    (SetForegroundWindow) and type into it."""
    monkeypatch.setattr(text_context, "frontmost_app", Fronts(MAIL, MAIL))
    p = make_pipeline(tmp_path, clipboard=WindowClipboard(now=2222))
    p._prev_window = 1111                       # the window in front at the press
    _dictate(p)
    [call] = p.clipboard.paste_calls
    assert call["window"] == 2222


def test_with_no_window_at_the_end_the_press_window_is_used(tmp_path, limits, monkeypatch):
    monkeypatch.setattr(text_context, "frontmost_app", Fronts(MAIL, MAIL))
    p = make_pipeline(tmp_path, clipboard=WindowClipboard(now=None))
    p._prev_window = 1111
    _dictate(p)
    [call] = p.clipboard.paste_calls
    assert call["window"] == 1111
