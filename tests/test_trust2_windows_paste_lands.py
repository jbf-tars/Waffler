"""Windows: a paste's words land where they were meant to, once, before anything else is copied.

Round two of the dictation audit (December 2026), reasoned from the code (no
Windows machine ran it):

  * The paste put the words on the clipboard, let go of the clipboard, and
    then sent Ctrl+V. Ctrl+V is only queued: the app reads the clipboard when
    it gets to the keystroke. Anything Waffler copied in between (the next
    dictation's words, now that dictations are pasted in order; "Paste last";
    a Transform) was what the app pasted: the earlier words were lost and the
    later ones went in twice. Now the clipboard is held from the copy to the
    keystroke, and the next write waits until the app has had
    WINDOWS_PASTE_SETTLE_S to read it.
  * When the window the take ended in was no longer in front, the paste asked
    Windows to bring it back and typed Ctrl+V without looking. Windows often
    refuses (its foreground lock), and the words then went into whatever was
    in front. Now Ctrl+V is sent only if that window really is in front; if
    not, the words stay on the clipboard and the person is told.

Platform-neutral: the Win32 calls are fakes.
"""
import os
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import pasteboard  # noqa: E402


class User32:
    """GetForegroundWindow / SetForegroundWindow / keybd_event, recorded."""

    def __init__(self, front, can_focus=True):
        self.front = front
        self.can_focus = can_focus
        self.keys = []

    def GetForegroundWindow(self):
        return self.front

    def SetForegroundWindow(self, hwnd):
        if self.can_focus:
            self.front = hwnd
            return 1
        return 0

    def keybd_event(self, vk, scan, flags, extra):
        self.keys.append((vk, flags))


def test_ctrl_v_is_sent_when_the_window_is_in_front():
    u = User32(front=42)
    assert pasteboard._windows_ctrl_v(42, user32=u, sleep=lambda s: None) is True
    assert [vk for vk, _f in u.keys] == [0x11, 0x56, 0x56, 0x11]


def test_a_window_windows_brought_back_gets_the_paste():
    u = User32(front=7, can_focus=True)
    assert pasteboard._windows_ctrl_v(42, user32=u, sleep=lambda s: None) is True
    assert u.keys


def test_a_window_windows_would_not_bring_back_gets_no_keystroke():
    u = User32(front=7, can_focus=False)                 # the foreground lock said no
    assert pasteboard._windows_ctrl_v(42, user32=u, sleep=lambda s: None) is False
    assert u.keys == [], "Ctrl+V into whatever is in front would misplace the words"


def test_a_paste_whose_window_could_not_be_brought_back_leaves_the_words_on_the_clipboard(monkeypatch):
    monkeypatch.setattr(pasteboard.sys, "platform", "win32")
    copies = []
    monkeypatch.setattr(pasteboard, "copy_text", lambda text: copies.append(text) or True)
    monkeypatch.setattr(pasteboard, "_windows_modifier_flags", lambda: (lambda: 0))
    monkeypatch.setattr(pasteboard, "_windows_ctrl_v", lambda hwnd=None: False)
    out = pasteboard.paste_text("hello", window_handle=42)
    assert out.status == pasteboard.FAILED and out.reason == "focus_changed" and out.on_clipboard
    assert copies == ["hello"]


def test_the_next_copy_waits_until_the_app_has_read_the_last_paste(monkeypatch):
    clock = {"t": 100.0}
    slept = []
    monkeypatch.setattr(pasteboard, "_now", lambda: clock["t"])

    def sleep(s):
        slept.append(s)
        clock["t"] += s
    monkeypatch.setattr(pasteboard, "_settle_sleep", sleep)
    u = User32(front=42)
    pasteboard._windows_ctrl_v(42, user32=u, sleep=lambda s: None)
    clock["t"] += 0.1                                    # the next write comes 0.1 s later
    pasteboard._wait_for_last_paste_to_land()
    assert abs(sum(slept) - (pasteboard.WINDOWS_PASTE_SETTLE_S - 0.1)) < 1e-6
    slept.clear()
    pasteboard._wait_for_last_paste_to_land()            # long since: no wait
    assert slept == []


def test_nothing_is_copied_between_a_pastes_copy_and_its_keystroke(monkeypatch):
    """The clipboard is held from the copy to the keystroke: another writer
    (here a copy on another thread) goes before or after, never between."""
    monkeypatch.setattr(pasteboard.sys, "platform", "win32")
    order = []
    copied = threading.Event()

    def copy(text):
        with pasteboard._PASTE_LOCK:
            order.append(("copy", text))
            if text == "dictation":
                copied.set()
                time.sleep(0.05)
            return True
    monkeypatch.setattr(pasteboard, "copy_text", copy)
    monkeypatch.setattr(pasteboard, "_windows_modifier_flags", lambda: (lambda: 0))

    def ctrl_v(hwnd=None):
        time.sleep(0.05)
        order.append(("ctrl+v", None))
        return True
    monkeypatch.setattr(pasteboard, "_windows_ctrl_v", ctrl_v)
    paster = threading.Thread(target=pasteboard.paste_text, args=("dictation",))
    paster.start()
    assert copied.wait(2)
    other = threading.Thread(target=copy, args=("paste last",))
    other.start()
    paster.join(3)
    other.join(3)
    assert order == [("copy", "dictation"), ("ctrl+v", None), ("copy", "paste last")]


def test_a_windows_paste_counts_as_in_progress_while_it_runs(monkeypatch):
    monkeypatch.setattr(pasteboard.sys, "platform", "win32")
    monkeypatch.setattr(pasteboard, "copy_text", lambda text: True)
    monkeypatch.setattr(pasteboard, "_windows_modifier_flags", lambda: (lambda: 0))
    seen = []
    monkeypatch.setattr(pasteboard, "_windows_ctrl_v",
                        lambda hwnd=None: seen.append(pasteboard.paste_in_progress()) or True)
    pasteboard.paste_text("hello")
    assert seen == [True] and not pasteboard.paste_in_progress()
