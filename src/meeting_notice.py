"""Let them know: a short, friendly note that the meeting is being recorded,
for the others on the call.

The words are Waffler's own (DEFAULT_NOTICE) unless the person wrote their
own in Settings (the meetings engine's setting "recording_notice"). Nothing
is ever sent by itself: every paste or copy here follows a click.

`let_them_know` is what the meeting bar's "Tell them" and the "Tell them
you're recording?" pill do (src/meeting_assist.py). Both are panels that
never take the focus, so the app in front is still the call, with the
cursor where the person put it. On a Mac the note is pasted there only when
all of this holds, and otherwise it is copied:

  * the app in front is not Waffler itself;
  * Accessibility says the focus is an ordinary text field whose text it can
    read (never a password field, a button, or something it cannot see into);
  * the paste goes through the same safe paste dictation uses
    (src/pasteboard.py), which puts the person's clipboard back afterwards.

Return is never pressed: the person reads it and sends it. On Windows,
where the focused field cannot be checked, the note is copied for the
person to paste. The note's words are never logged.
"""
from __future__ import annotations

import os
import sys
import unicodedata

DEFAULT_NOTICE = ("I'm taking notes with Waffler, which records this call so I don't miss anything. "
                  "Let me know if you'd rather I didn't.")
SETTING = "recording_notice"
MAX_CHARS = 400

PASTED, COPIED, FAILED = "pasted", "copied", "failed"

# Characters that are not words to a reader and may be keys to the app they
# land in: control characters (a terminal takes Escape or Ctrl-O pasted in as
# keys; Escape-[201~ ends a shell's safe paste early) and the marks that turn
# text round so others read it in another order than it was written.
_BIDI_CONTROLS = set("‪‫‬‭‮⁦⁧⁨⁩‎‏؜")


def clean(text) -> str:
    """The person's words as they are kept: one paragraph, spaces tidied, no
    control or text-direction characters (above), at most MAX_CHARS
    characters. "" for anything that is not text."""
    if not isinstance(text, str):
        return ""
    words = " ".join(text.split())                   # line breaks, tabs and the like: one space
    words = "".join(c for c in words if c not in _BIDI_CONTROLS and unicodedata.category(c) != "Cc")
    return " ".join(words.split())[:MAX_CHARS].strip()


def text(settings) -> str:
    """The note to use now: the person's own words, or Waffler's."""
    own = clean((settings or {}).get(SETTING)) if isinstance(settings, dict) else ""
    return own or DEFAULT_NOTICE


def _front_pid() -> int:
    try:
        from AppKit import NSWorkspace
        app = NSWorkspace.sharedWorkspace().frontmostApplication()
        return int(app.processIdentifier()) if app is not None else 0
    except Exception:  # noqa: BLE001
        return 0


def _focus_kind() -> str:
    try:
        from mac_input import AXFocusReader
    except ImportError:
        from src.mac_input import AXFocusReader
    return AXFocusReader().read().kind


def _paste(words: str) -> bool:
    try:
        import pasteboard
    except ImportError:
        from src import pasteboard
    return bool(pasteboard.paste_text(words, restore=True).ok)


def _copy(words: str) -> bool:
    try:
        import pasteboard
    except ImportError:
        from src import pasteboard
    return bool(pasteboard.copy_text(words))


def let_them_know(words: str, *, platform: str | None = None, front_pid=None, focus_kind=None,
                  paste=None, copy=None, own_pid: int | None = None) -> dict:
    """Paste the note where the person is typing, when that is safe (see the
    top of this file), else copy it. {"done": "pasted" | "copied" |
    "failed", "why": a word}. The hooks replace the Mac's in tests."""
    platform = platform or sys.platform
    copy = copy or _copy
    words = clean(words) or DEFAULT_NOTICE
    why = "windows" if platform != "darwin" else ""
    if platform == "darwin":
        front = (front_pid or _front_pid)()
        mine = os.getpid() if own_pid is None else own_pid
        if not front or front == mine:
            why = "waffler_in_front"
        else:
            try:
                kind = (focus_kind or _focus_kind)()
            except Exception:  # noqa: BLE001
                kind = ""
            if kind == "text":
                try:
                    if (paste or _paste)(words):
                        return {"done": PASTED, "why": ""}
                    why = "paste_failed"
                except Exception:  # noqa: BLE001
                    why = "paste_failed"
            else:
                why = "no_text_field"
    try:
        ok = copy(words)
    except Exception:  # noqa: BLE001
        ok = False
    return {"done": COPIED if ok else FAILED, "why": why}


# What the small pill says afterwards (src/pill.py has a row for each).
PASTED_HEADING = "Notice pasted"
COPIED_HEADING = "Notice copied"
FAILED_HEADING = "Couldn't copy"


def said(result: dict, platform: str | None = None) -> tuple[str, str]:
    """(heading, body) for the pill after `let_them_know`."""
    platform = platform or sys.platform
    done = (result or {}).get("done")
    if done == PASTED:
        return PASTED_HEADING, "The note is in the chat. Read it, then press Return to send it."
    if done == COPIED:
        keys = "Command-V" if platform == "darwin" else "Ctrl+V"
        return COPIED_HEADING, f"Click in the call's chat and press {keys} to paste it, then send it."
    return FAILED_HEADING, "The note couldn't be put on the clipboard. Try again."
