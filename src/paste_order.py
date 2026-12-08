"""Dictations go into the app in the order they were said: none lost, none interleaved.

Dictate in quick bursts and two takes are in flight at once: the first is still
being turned into text while the second is recorded. The first used to be kept
out of the document altogether, saved only in the Journal, because the newer
take "owns the window and the clipboard" (src/pipeline_policy.py). Round one of
the dictation audit made that loss at least visible; this puts the words in.

The rules (round two of the dictation audit, December 2026):

  * While a newer take is being recorded, a finished older one waits: typing
    into the app while the person speaks the next sentence would land in the
    middle of whatever they do with the other hand. As soon as that recording
    ends (the key comes up, or it is cancelled), the older words go in, before
    the newer take's own.
  * A take is typed only once every older take is settled: typed, kept as a
    card, or found to hold no words. It waits for them at most
    ``ORDER_WAIT_S``. An older take still not ready by then is never typed
    after it, since words out of order are words in the wrong place: it stays
    in the Journal and the person is told.
  * An older take goes in only where it was dictated: if another app is in
    front by then (or, on Windows, another window), it is not typed, nothing is
    brought to the front for it, and nothing is put on the clipboard (the newer
    take owns that): it stays in the Journal and the person is told once the
    newer take is over.
  * An older take waits for a newer recording at most ``DEFER_MAX_S``: after
    that long the person has moved on, and it stays in the Journal instead.

This module only keeps the order: which takes are still open (being processed,
or waiting to be typed), and the newest take that has typed. app.py does the
waiting for the recording and the pasting (``_type_in_turn``, ``_paste_later``).
Generations are the press counter: a newer take has a larger number.
"""

from __future__ import annotations

import threading
import time
from typing import Callable

# How long a take waits for the older ones before it goes in anyway.
ORDER_WAIT_S = 5.0
# How long a finished take waits for a newer recording to end.
DEFER_MAX_S = 120.0


class PasteOrder:
    """The takes in flight and the order they may type in. Thread-safe."""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._cond = threading.Condition()
        self._open = set()        # generations not yet settled
        self._deferred = set()    # of those, the ones waiting for a recording to end
        self._typed = 0           # the newest generation that has typed into the app
        self._clock = clock

    def begin(self, gen) -> None:
        """Take ``gen`` has stopped recording and is being processed."""
        with self._cond:
            self._open.add(gen)

    def defer(self, gen) -> None:
        """Take ``gen`` is ready but waits for a newer recording to end."""
        with self._cond:
            self._open.add(gen)
            self._deferred.add(gen)

    def settle(self, gen) -> None:
        """Take ``gen`` is done with the app (typed, kept as a card, or no
        words). Safe to call more than once."""
        with self._cond:
            self._open.discard(gen)
            self._deferred.discard(gen)
            self._cond.notify_all()

    def older_open(self, gen) -> list:
        with self._cond:
            return sorted(g for g in self._open if g < gen)

    def waiting(self) -> bool:
        """Is a finished take waiting for a recording to end?"""
        with self._cond:
            return bool(self._deferred)

    def wait_for_older(self, gen, timeout: float) -> bool:
        """Wait until every take older than ``gen`` is settled, ``timeout``
        seconds at most. True when none is left open."""
        end = self._clock() + max(0.0, float(timeout))
        with self._cond:
            while any(g < gen for g in self._open):
                left = end - self._clock()
                if left <= 0:
                    return False
                self._cond.wait(min(left, 0.1))
            return True

    def claim(self, gen) -> bool:
        """May take ``gen`` type into the app now? Not once a newer take has.
        A True answer is recorded at once, so an older take that asks after
        this one is told no: nothing is ever typed out of order."""
        with self._cond:
            if gen < self._typed:
                return False
            self._typed = max(self._typed, gen)
            return True

    def typed_after(self, gen) -> bool:
        """Has a newer take than ``gen`` typed into the app?"""
        with self._cond:
            return self._typed > gen
