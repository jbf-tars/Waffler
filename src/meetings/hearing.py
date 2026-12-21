"""Is Waffler hearing both sides of the meeting it is recording?

Read from the recorder's own state (recorder.Recorder.state: `levels`,
`sources`, `sources_down`), never from the recorder itself: nothing here
changes how a meeting is recorded. The Meetings page asks for it with the
state (GET /state), and so does the meeting bar's clock (app.py), so both
show the same thing.

For each side, "mic" (you) and "system" (the others, through the computer):

  ok       it is being recorded and is not silent
  quiet    it is being recorded and has been silent for a long while: the
           microphone digitally silent for QUIET_WARN_S["mic"] (a muted or
           dead microphone gives nothing at all, a room always gives a
           little), or for DEAD_MIC_S when it has given nothing since the
           recording began, the computer's sound silent for QUIET_WARN_S["system"]
           (the others may simply be listening, so it waits longer)
  down     it stopped and the recorder is starting it again
  missing  it should be recorded but could not be opened
  off      it is not recorded, by choice (Settings) or because this
           computer cannot record its own sound

Silence is only ever said when it was seen: a gap between two readings
longer than GAP_S counts as heard, since nobody looked meanwhile.
"""
from __future__ import annotations

import threading
import time

QUIET_LEVEL = {"mic": 0.02, "system": 0.05}     # meters (0..1 for -60..0 dBFS): below this is silence
HEARD_LEVEL = 0.25                              # about -45 dBFS: something is coming through
QUIET_WARN_S = {"mic": 60.0, "system": 120.0}
DEAD_MIC_S = 15.0                               # a microphone that has given nothing at all yet
GAP_S = 3.0
SIDES = ("mic", "system")


class Hearing:
    """One per app: the same memory for every reader of the same recording."""

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._lock = threading.Lock()
        self._key = None                 # (note_id, session_n) of the recording remembered
        self._last_read = 0.0
        self._quiet_since: dict[str, float] = {}
        self._heard_at: dict[str, float] = {}
        self._gave_sound: set[str] = set()   # sides that have given any sound in this recording

    def read(self, state: dict | None, settings: dict | None = None, system_supported: bool = True) -> dict:
        """{"mic": {...}, "system": {...}} for this moment of the recording, each
        {"state", "level", "quiet_s", "heard_s", "never"}; {} when nothing records."""
        state = state or {}
        if not state.get("recording"):
            with self._lock:
                self._key = None
            return {}
        settings = settings or {}
        now = self._clock()
        levels = state.get("levels") or {}
        sources = set(state.get("sources") or [])
        down = set(state.get("sources_down") or [])
        with self._lock:
            key = (state.get("note_id"), state.get("session_n"))
            if key != self._key or now - self._last_read > GAP_S:
                # A new recording, or nobody looked for a while: silence is
                # counted from now, never back into what was not seen.
                if key != self._key:
                    self._heard_at = {}
                    self._gave_sound = set()
                self._key = key
                self._quiet_since = {s: now for s in SIDES}
            self._last_read = now
            out = {}
            for side in SIDES:
                try:
                    level = max(0.0, min(1.0, float(levels.get(side) or 0.0)))
                except (TypeError, ValueError):
                    level = 0.0
                if level >= QUIET_LEVEL[side] or side in down or side not in sources:
                    self._quiet_since[side] = now
                if level >= QUIET_LEVEL[side]:
                    self._gave_sound.add(side)
                warn_s = DEAD_MIC_S if side == "mic" and side not in self._gave_sound else QUIET_WARN_S[side]
                if level >= HEARD_LEVEL:
                    self._heard_at[side] = now
                quiet_s = now - self._quiet_since.get(side, now)
                if side in down:
                    what = "down"
                elif side not in sources:
                    wanted = side == "mic" or (settings.get("capture_system_audio", True) and system_supported)
                    what = "missing" if wanted else "off"
                elif quiet_s >= warn_s:
                    what = "quiet"
                else:
                    what = "ok"
                heard = self._heard_at.get(side)
                out[side] = {"state": what, "level": round(level, 3), "quiet_s": round(quiet_s, 1),
                             "heard_s": None if heard is None else round(now - heard, 1),
                             "never": side not in self._gave_sound}     # no sound at all since it began
            return out


_shared = Hearing()


def read(state: dict | None, settings: dict | None = None, system_supported: bool = True) -> dict:
    """The app's one memory (the page's state and the meeting bar read it)."""
    try:
        return _shared.read(state, settings, system_supported)
    except Exception:  # noqa: BLE001 - a reading is never worth a failed call
        return {}


def bar(hearing: dict) -> dict:
    """What the meeting bar draws (src/overlay_process.py): {"mic", "system":
    each side's meter 0..1, "states": {side: state}}. A meter moves only for a
    side that is "ok"; {} when nothing records."""
    if not hearing:
        return {}
    states, levels = {}, {}
    for side in SIDES:
        h = hearing.get(side) or {}
        st = h.get("state") if h.get("state") in ("ok", "quiet", "down", "missing", "off") else "ok"
        states[side] = st
        try:
            levels[side] = round(float(h.get("level") or 0.0), 3) if st == "ok" else 0.0
        except (TypeError, ValueError):
            levels[side] = 0.0
    return {"mic": levels["mic"], "system": levels["system"], "states": states}
