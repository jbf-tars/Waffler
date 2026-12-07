"""Windows: the paste keystroke waits for the hotkey's own keys to come up.

Found in the dictation audit (December 2026). A hands-free take on Windows is
stopped by pressing the shortcut again, and the stop fires on that press
(src/windows_hotkey.py _check_combo_press), with the keys still down. A short
dictation through a fast provider is ready in well under a second, and
Ctrl+V was sent at once: with Win or Alt still held the app got Win+Ctrl+V or
Ctrl+Alt+V (another shortcut, or nothing) and the words were not pasted. The
Mac paste has always waited for Fn, Shift, Control, Option and Command to be
up (pasteboard.SafePaster), and the Windows copy fallback learnt the same in
selection_copy.windows_modifier_flags; the Windows paste had not.

Platform-neutral: the Windows pieces are replaced with fakes.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import mac_input  # noqa: E402
import pasteboard  # noqa: E402


class Keys:
    """The modifier keys as GetAsyncKeyState would report them: held for the
    first ``held_reads`` reads, then up."""

    def __init__(self, held_reads, bits=mac_input.MOD_COMMAND):
        self.held_reads = held_reads
        self.bits = bits
        self.reads = 0
        self.at_keystroke = None

    def __call__(self):
        self.reads += 1
        return self.bits if self.reads <= self.held_reads else 0


def _windows(monkeypatch, keys):
    sent = []
    monkeypatch.setattr(pasteboard.sys, "platform", "win32")
    monkeypatch.setattr(pasteboard, "copy_text", lambda text: True)
    monkeypatch.setattr(pasteboard, "_windows_modifier_flags", lambda: keys)

    def ctrl_v(hwnd=None):
        keys.at_keystroke = keys() if keys.reads < keys.held_reads else 0
        sent.append(hwnd)
    monkeypatch.setattr(pasteboard, "_windows_ctrl_v", ctrl_v)
    return sent


def test_ctrl_v_waits_until_the_shortcut_keys_are_up(monkeypatch):
    keys = Keys(held_reads=5)                  # Win still down for five looks
    sent = _windows(monkeypatch, keys)
    out = pasteboard.paste_text("hello", window_handle=42)
    assert out.status == pasteboard.UNVERIFIED and out.on_clipboard
    assert sent == [42]
    assert keys.reads > 5, "it looked until the keys were up"
    assert keys.at_keystroke == 0


def test_keys_held_past_the_wait_still_paste(monkeypatch):
    """Not forever: a key that never comes up (held on purpose, or a missed
    key-up) costs a fraction of a second, as on a Mac."""
    keys = Keys(held_reads=10 ** 9)
    sent = _windows(monkeypatch, keys)
    out = pasteboard.paste_text("hello")
    assert sent == [None] and out.status == pasteboard.UNVERIFIED


def test_no_keys_held_pastes_straight_away(monkeypatch):
    keys = Keys(held_reads=0)
    sent = _windows(monkeypatch, keys)
    pasteboard.paste_text("hello")
    assert sent == [None] and keys.reads == 1


def test_keys_that_cannot_be_read_do_not_stop_the_paste(monkeypatch):
    def broken():
        raise OSError("no keyboard state")
    sent = []
    monkeypatch.setattr(pasteboard.sys, "platform", "win32")
    monkeypatch.setattr(pasteboard, "copy_text", lambda text: True)
    monkeypatch.setattr(pasteboard, "_windows_modifier_flags", lambda: broken)
    monkeypatch.setattr(pasteboard, "_windows_ctrl_v", lambda hwnd=None: sent.append(hwnd))
    pasteboard.paste_text("hello")
    assert sent == [None]


def test_the_paste_keystroke_only_send_waits_too(monkeypatch):
    """send_paste_keystroke (the older entry point) waits the same way."""
    keys = Keys(held_reads=3)
    sent = _windows(monkeypatch, keys)
    pasteboard.send_paste_keystroke(7)
    assert sent == [7] and keys.reads > 3


# ── The 0.15 s focus wait only when the window had lost the focus ───────────

class User32:
    def __init__(self, front):
        self.front = front
        self.calls = []

    def GetForegroundWindow(self):
        self.calls.append("GetForegroundWindow")
        return self.front

    def SetForegroundWindow(self, hwnd):
        self.calls.append(("SetForegroundWindow", hwnd))
        self.front = hwnd
        return 1

    def keybd_event(self, vk, scan, flags, extra):
        self.calls.append(("key", vk, flags))


def _ctrl_v(front, hwnd):
    user32, slept = User32(front), []
    pasteboard._windows_ctrl_v(hwnd, user32=user32, sleep=slept.append)
    return user32, slept


def test_the_window_already_in_front_is_not_waited_for():
    user32, slept = _ctrl_v(front=42, hwnd=42)
    assert ("SetForegroundWindow", 42) not in user32.calls
    assert slept == [0.05], "only the key's own press"
    assert [c for c in user32.calls if c[0] == "key"] == [
        ("key", 0x11, 0), ("key", 0x56, 0), ("key", 0x56, 2), ("key", 0x11, 2)]


def test_a_window_that_lost_the_focus_is_brought_back_and_waited_for():
    user32, slept = _ctrl_v(front=7, hwnd=42)
    assert ("SetForegroundWindow", 42) in user32.calls
    assert slept == [0.15, 0.05]


def test_no_window_sends_the_keys_straight_away():
    user32, slept = _ctrl_v(front=7, hwnd=None)
    assert "GetForegroundWindow" not in user32.calls and slept == [0.05]
