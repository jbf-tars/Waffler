"""A take that lost its key-up is stopped, not left to run on for minutes.

Hold-to-talk ends when the key comes up, and Waffler only knows that from the
key-up event. When that event is lost the take runs on: everything said or
heard until the next press goes into it, and then it is all pasted. On a Mac it
is lost when the system switches the event tap off for a moment (it does that
when the app is slow to answer), when a password field turns on secure input,
or across a sleep; on Windows when an app running as administrator is in front.

``TakeGuard`` watches each take, asked once a frame by the recording loop:

  * The key itself. While a hold-to-talk take records, the key's physical state
    is read every ``POLL_S`` (src/mac_hotkey_monitor.py, src/windows_hotkey.py).
    Once the read has seen the key down in this take, a key read as up for
    ``KEY_UP_S`` in a row is a key-up that was missed: the take ends exactly as
    if it had been heard (``KEY_UP``), and its words are pasted. A read that
    never saw the key down is never trusted to end a take, so a reader that
    cannot see this keyboard's key changes nothing.
  * Silence. A take that hears no voice for long is stopped (``SILENCE``) and
    its words are kept: on the clipboard and in the Journal, not typed, since
    nobody is waiting for them. Hands-free gets ``HANDS_FREE_SILENCE_S``
    (people stop to think); a held key whose state cannot be read gets
    ``UNSURE_SILENCE_S``; a key read as held (it may be pinned under
    something) gets ``HELD_SILENCE_S``. Voice is a level of ``VOICE_LEVEL``
    or more on the recorder's scale: low, so a soft voice is never taken for
    silence; a noisy room just means no stop for silence.
  * Time. The longest take (src/take_limit.py, 20 minutes) still holds over
    everything, as before.

The next press of the hotkey after a missed key-up starts a new take as usual:
the app tells the listener the key is up (``release_was_missed``).

No Waffler imports and no clock of its own: the tests drive it with a fake one.
"""

from __future__ import annotations

import time
from typing import Callable, Optional

NOTHING = "nothing"
KEY_UP = "key_up"
SILENCE = "silence"

# How often the key's physical state is read.
POLL_S = 0.1
# A key read as up this long, with no key-up event, was let go. Well above the
# Mac's 0.15 s hold-quiet window for Fn and the 60-250 ms flicker of the Fn
# flag during a hold (src/mac_hotkey_monitor.py).
KEY_UP_S = 0.6
# The recorder's level (src/audio.py get_level: RMS / 800, capped at 1). 0.02
# is an RMS of 16, about twice a quiet room's floor, and well under a soft
# voice: silence is only ever called in a really quiet room.
VOICE_LEVEL = 0.02
# How long a take may hear no voice before it is stopped.
HANDS_FREE_SILENCE_S = 120.0
UNSURE_SILENCE_S = 60.0
HELD_SILENCE_S = 180.0


class TakeGuard:
    """One take's watch. ``tick(level)`` once a frame; it answers NOTHING,
    KEY_UP or SILENCE (each once at most: the take then ends).

    ``key_down()``: is the hotkey physically down? True, False, or None when
    it cannot be read; None as the reader means there is nothing to read.
    ``hands_free()``: is the take locked on (the key is up by design)?"""

    def __init__(self, key_down: Optional[Callable[[], Optional[bool]]] = None,
                 hands_free: Optional[Callable[[], bool]] = None,
                 clock: Callable[[], float] = time.monotonic):
        self._key_down = key_down
        self._hands_free = hands_free or (lambda: False)
        self._clock = clock
        now = clock()
        self._started = now
        self._last_voice = now
        self._last_poll = None
        self._seen_down = False       # the read has seen the key down in this take
        self._up_since = None         # the key has read as up since then
        self._held_now = None         # the last read: True, False or None
        self._done = False

    # ── what is known ───────────────────────────────────────────────────

    @property
    def key_verified_held(self) -> bool:
        """The key read as down, and still does: someone (or something) is
        holding it."""
        return self._seen_down and self._held_now is True

    def silent_for(self) -> float:
        return max(0.0, self._clock() - self._last_voice)

    def silence_limit(self) -> float:
        if self._is_hands_free():
            return HANDS_FREE_SILENCE_S
        if self.key_verified_held:
            return HELD_SILENCE_S
        return UNSURE_SILENCE_S

    def _is_hands_free(self) -> bool:
        try:
            return bool(self._hands_free())
        except Exception:
            return False

    # ── the tick ────────────────────────────────────────────────────────

    def tick(self, level: float = 0.0) -> str:
        if self._done:
            return NOTHING
        now = self._clock()
        try:
            if float(level) >= VOICE_LEVEL:
                self._last_voice = now
        except (TypeError, ValueError):
            pass
        hands_free = self._is_hands_free()
        if hands_free:
            self._up_since = None           # the key is up on purpose
        elif self._key_down is not None and (
                self._last_poll is None or now - self._last_poll >= POLL_S):
            self._last_poll = now
            try:
                down = self._key_down()
            except Exception:
                down = None
            self._held_now = down
            if down is True:
                self._seen_down = True
                self._up_since = None
            elif down is False:
                if self._seen_down:
                    if self._up_since is None:
                        self._up_since = now
                    elif now - self._up_since >= KEY_UP_S:
                        self._done = True
                        return KEY_UP
            else:
                # Could not be read: a run of "up" reads only counts unbroken.
                self._up_since = None
        if now - self._last_voice >= self.silence_limit():
            self._done = True
            return SILENCE
        return NOTHING
