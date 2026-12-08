"""The paste types only Waffler's own words, and puts the person's clipboard back as it was.

From the second security review (December 2026, report items S2-7 and S2-9):

  * S2-7. Nothing checked that the clipboard still held Waffler's text just
    before Cmd+V. A write in that short window (Universal Clipboard from the
    phone, a clipboard manager) was pasted instead, and reported as pasted.
    Now the change count is checked right before the keystroke; if someone
    else wrote, nothing is typed and the person is told (their words are in
    the Journal). Windows, with the same race, checks the clipboard's
    sequence number the same way.
  * S2-9. After a paste the person's clipboard was put back with a plain
    clear, so a copy that had been kept to this Mac was then offered to their
    other devices. It is now put back kept to this Mac, like every write
    Waffler makes.

Test doubles only: no real clipboard is read or written.
"""
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

import pasteboard  # noqa: E402
import user_messages  # noqa: E402
from test_pasteboard import Clock, FakeFocus, FakePasteboard, text_state  # noqa: E402
from test_trust_clipboard_private import FakeNSPasteboard  # noqa: E402

WORDS = "I'm taking notes with Waffler..."


# ── S2-7: the clipboard changed before the keystroke ───────────────────────

def _racing_paster(sent, steal=True):
    events, clock = [], Clock()
    pb = FakePasteboard(events, items=[[("public.utf8-plain-text", b"old")]])

    def flags():
        # Another app writes the clipboard while the paste waits for the keys.
        if steal and pb.text() == WORDS:
            pb.user_copies("hunter2 (a password copied on the phone)")
        return 0

    paster = pasteboard.SafePaster(
        pb, flags=flags, keycode_resolver=lambda: 9,
        send_key=lambda k: sent.append(pb.text()),
        focus_reader=FakeFocus(events, [text_state(1), text_state(2)]),
        sleep=clock.sleep, clock=clock)
    return paster, pb, events


def test_a_write_just_before_the_keystroke_is_never_pasted():
    sent = []
    paster, pb, events = _racing_paster(sent)
    out = paster.paste(WORDS, restore=True)
    assert sent == [], "Cmd+V would have pasted someone else's clipboard"
    assert out.status == pasteboard.FAILED and out.reason == "clipboard_changed"
    assert out.on_clipboard is False, "the words are not on the clipboard: theirs is"
    assert pb.text().startswith("hunter2"), "their copy is left alone"
    assert "restore" not in events


def test_without_a_write_in_between_the_paste_goes_as_before():
    sent = []
    paster, pb, _events = _racing_paster(sent, steal=False)
    out = paster.paste(WORDS, restore=True)
    assert sent == [WORDS] and out.status != pasteboard.FAILED


def test_the_message_does_not_promise_the_clipboard():
    heading, body = user_messages.paste_failed_message("clipboard_changed", "darwin")
    assert "Journal" in body and "on the clipboard" not in body
    toast = pasteboard.paste_failure_toast(
        pasteboard.PasteOutcome(pasteboard.FAILED, "clipboard_changed"), "darwin")
    assert toast["buttons"][0]["action"] == "copy_last"


def test_windows_sends_no_ctrl_v_when_the_clipboard_changed(monkeypatch):
    monkeypatch.setattr(pasteboard.sys, "platform", "win32")
    seq = {"n": 40}

    def copy(text):
        seq["n"] += 1                                     # our write
        return True
    monkeypatch.setattr(pasteboard, "copy_text", copy)
    monkeypatch.setattr(pasteboard, "_windows_clipboard_sequence", lambda: seq["n"])

    def keys():
        seq["n"] += 1                                     # someone else writes while the keys come up
        return 0
    monkeypatch.setattr(pasteboard, "_windows_modifier_flags", lambda: keys)
    sent = []
    monkeypatch.setattr(pasteboard, "_windows_ctrl_v", lambda hwnd=None: sent.append(hwnd) or True)
    out = pasteboard.paste_text("dictated words")
    assert sent == [] and out.reason == "clipboard_changed" and out.on_clipboard is False


def test_windows_pastes_when_nothing_else_wrote(monkeypatch):
    monkeypatch.setattr(pasteboard.sys, "platform", "win32")
    monkeypatch.setattr(pasteboard, "copy_text", lambda text: True)
    monkeypatch.setattr(pasteboard, "_windows_clipboard_sequence", lambda: 7)
    monkeypatch.setattr(pasteboard, "_windows_modifier_flags", lambda: (lambda: 0))
    sent = []
    monkeypatch.setattr(pasteboard, "_windows_ctrl_v", lambda hwnd=None: sent.append(hwnd) or True)
    out = pasteboard.paste_text("dictated words", window_handle=3)
    assert sent == [3] and out.status == pasteboard.UNVERIFIED


# ── S2-9: the person's clipboard put back kept to this Mac ─────────────────

mac_only = pytest.mark.skipif(sys.platform != "darwin", reason="AppKit")


@mac_only
def test_an_empty_clipboard_is_put_back_kept_to_this_mac():
    pb = FakeNSPasteboard()
    mp = pasteboard.MacPasteboard(pb)
    ours = mp.put_text("dictated words", transient=True)
    assert mp.restore(pasteboard.Snapshot(items=(), change_count=0), ours) is True
    assert pb.cleared == 0 and pb.options == [pasteboard.MAC_CURRENT_HOST_ONLY] * 2


@mac_only
def test_the_persons_copy_is_put_back_kept_to_this_mac():
    pb = FakeNSPasteboard()
    mp = pasteboard.MacPasteboard(pb)
    ours = mp.put_text("dictated words", transient=True)
    snap = pasteboard.Snapshot(items=((("public.utf8-plain-text", b"their copy"),),), change_count=0)
    assert mp.restore(snap, ours) is True
    assert pb.cleared == 0 and pb.options == [pasteboard.MAC_CURRENT_HOST_ONLY] * 2
    assert len(pb.items) == 1
