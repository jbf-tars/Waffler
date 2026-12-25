"""Recording: microphone plus the computer's own audio, cut into chunks and
transcribed while the recording is still running.

Two sources are kept apart so the transcript can say who spoke: the
microphone is "Me", system audio (the other side of a call, a video) is
"Them". Both are cut at the same quiet moment every 15-28 seconds, each at a
pause of its own near it when the other is the quiet one there (SPLIT_S);
each chunk is saved as FLAC and sent for transcription on a worker thread,
so text appears during the recording and a crash loses at most the last few
seconds.
"""
from __future__ import annotations

import contextlib
import hashlib
import math
import queue
import re
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from . import audioproc, speakers
from .audioproc import RATE
from .paths import audio_dir, data_dir, safe_note_id
from .transcribe import (SPEECH_NEEDS_SETUP, TranscribeError, blank_pieces, one_stretch, part_seconds, transcribe,
                         unpacked, uses_plus)

CHUNK_MIN_S = 15.0
CHUNK_MAX_S = 28.0
# Each source is cut at a pause of its own. The sources are cut at the
# quietest moment of all of them together; a source that is speaking there
# (the other side's pauses fall elsewhere: two people never pause on cue,
# and a device clock a little fast moves one's pauses over the other's) is
# cut instead at its own nearest gap between words within SPLIT_S, so no
# word is split between two chunks (heard in both, or half of it in each:
# 105 of Me's seconds in a 3-hour soak). Every sample is still in exactly
# one chunk of its source: its next chunk begins where this one ended.
SPLIT_S = 2.0
_GAP_WINDOWS = 5          # 0.15 s with no voice: a gap between words, safe to cut in
_OWN_MIN_S = 5.0          # never a chunk shorter than this for the sake of a pause
# Two sources' chunks that begin within this of each other are one chunk
# (written down together: echo, voices): each source's own cut is within
# SPLIT_S of the shared one, and one chunk's start is never this close to
# the next's.
PAIR_S = 2 * SPLIT_S + 0.5
_TICK_S = 0.2
# What has been heard since the last chunk is also saved this often (a
# ".tail" file), so a crash loses no more than these few seconds.
TAIL_EVERY_S = 5.0
# A source that has handed over nothing for this long (a microphone gives
# sound even in a quiet room) has died: it is started again, waiting longer
# after each failed try, ten seconds at most: a microphone plugged back in
# waited up to half a minute more, and that much of "Me" was lost. A change in
# the computer's list of microphones tries at once (devices_changed).
STALL_S = 3.0
RESTART_AFTER_S = (1.0, 2.0, 5.0, 10.0)
# A source started again within this long is not mentioned at all: Zoom or
# Teams switching AirPods to call mode drops the microphone for a moment.
# Only one still gone after this is shown as lost.
LOST_NOTICE_S = 5.0
_LABEL = {"mic": "Microphone", "system": "System audio"}
# Computer sound fills a gap in what it hears with silence, to stay in step
# with the microphone (nothing playing sends nothing). A gap longer than this
# is not filled whole: it only happens when Waffler could not run at all (on
# Windows the clock keeps counting while the computer sleeps), and twelve
# hours asleep would otherwise ask for twelve hours of silence at once (8 GB).
MAX_FILL_S = 30.0
# The same for a source that comes back with no other source to line up
# with: the gap it left is filled with silence up to this long, and the
# meeting says nothing was recorded for the rest.
MAX_GAP_S = 600.0
ASLEEP = "Nothing was recorded for {gap} (the computer may have been asleep)."
# Windows: how often computer sound checks the default output is still the
# device whose loopback it records (headphones plugged in move the sound).
OUTPUT_CHECK_S = 2.0
# A microphone that sends nothing but digital silence (exactly zero: muted,
# or its permission taken away, which macOS answers with zeros) for this long
# is said while the meeting runs. A real microphone in a quiet room always
# has some noise of its own, so it is never taken for this.
SILENT_MIC_S = 20.0
MIC_SILENT = ("The microphone is sending no sound at all. Check it isn't muted, and that "
              "Waffler is allowed to use it.")
# After the transcription service fails during a meeting (down, busy,
# refusing the key), chunks wait on disk this long before the next is sent:
# with a service that hangs, each chunk took up to sixteen minutes of tries
# and the meeting was finished hours after it ended.
LIVE_REST_S = 60.0
# Shown once when the recording's own loop keeps failing (it carries on).
RECORDING_TROUBLE = ("Something keeps going wrong while recording. What was recorded so far is "
                     "saved; stop and start again if this stays.")
_TROUBLE_TICKS = 25                     # failed ticks in a row (5 s) before saying so


def _fill_gap(src, data: np.ndarray) -> np.ndarray:
    """Computer sound (SystemSource, MacSystemSource): silence where nothing
    played, so this source stays in step with the microphone. A gap longer
    than MAX_FILL_S (Waffler could not run: the computer slept) is filled
    only that far and the rest is let go, never allocated. Samples the
    recorder put in (+) or took out (-) to keep a device's clock in step
    (`clock_fix`, 16 kHz samples: _Drift) count as heard, so a slow device
    is never filled twice."""
    src._received += len(data)
    expected = int((time.monotonic() - src._t0) * src._rate)
    missing = expected - src._received - int(round(getattr(src, "clock_fix", 0) * src._rate / RATE))
    if missing > src._rate * MAX_FILL_S:
        skipped = missing - int(src._rate * MAX_FILL_S)
        src._received += skipped                 # not heard and not filled: the computer was away
        missing -= skipped
    if missing > src._rate * 0.3:                # nothing was playing: fill the gap
        pad = missing - int(src._rate * 0.1)
        data = np.concatenate([np.zeros(pad, dtype=np.float32), data]) if len(data) \
            else np.zeros(pad, dtype=np.float32)
        src._received += pad
    return src._resampler.feed(data)


def _own_pause(audio: np.ndarray, at: int, lo: int, hi: int) -> int:
    """Where to cut `audio` (one source's samples) near sample `at`: `at`
    itself when nobody speaks there in this source; else the middle of the
    nearest gap between words (_GAP_WINDOWS with no voice) between `lo` and
    `hi`; with none, the quietest moment there. Never raises: `at` when it
    cannot tell."""
    try:
        w = int(RATE * 0.03)
        half = _GAP_WINDOWS // 2
        end = min(len(audio), hi + (half + 2) * w)
        mask = audioproc.voiced_mask(audio[:end])

        def quiet(c: int) -> bool:                     # c: the window in the middle of the gap
            a, b = c - half, c + half + 1
            return a >= 0 and b <= len(mask) and not mask[a:b].any()
        if quiet(at // w):
            return at
        first, last = max(0, -(-lo // w)), min(len(mask) - 1, hi // w)
        if first > last:
            return at
        here = at // w
        for step in range(1, max(here - first, last - here) + 1):
            for c in (here - step, here + step):       # the nearest; earlier first
                if first <= c <= last and quiet(c):
                    return min(hi, max(lo, c * w + w // 2))
        rms = audioproc.window_rms(audio[:end])[first:last + 1]
        if not len(rms):
            return at
        c = first + int(np.argmin(np.convolve(rms, np.ones(_GAP_WINDOWS), mode="same")))
        return min(hi, max(lo, c * w + w // 2))
    except Exception:  # noqa: BLE001
        return at


# ── keeping each source on the computer's clock ─────────────────────────────
# Every device keeps time with a crystal of its own, a little fast or slow
# (100 parts in a million is common: a second in three hours). Counting its
# samples as the meeting's clock put the two sides' lines a second apart at
# the end of a long meeting, a quick answer before its question. So each
# source is kept on the computer's own clock, which every source shares
# (time.monotonic).
#
# What is measured is the source's lead on that clock (where its audio ends,
# against where the clock says the meeting is), at its highest in each
# DRIFT_WINDOW_S (the least delayed moment). That moves for two reasons:
# the device's clock (a steady trend, a few milliseconds a minute) and the
# way audio arrives (blocks of 64 ms, timers in 15.6 ms steps, a helper late
# for a moment, a thread put aside): tens of milliseconds either way, with
# no trend. The first is drift; the second never is. So drift is a trend: a
# line through the windows of up to DRIFT_HISTORY_S (Theil-Sen: the median of
# the slopes between them, which a few odd windows cannot move), trusted
# only over DRIFT_MIN_SPAN_S or more and when its slope is DRIFT_SURE of its
# own standard errors, and DRIFT_MIN_PPM, away from none. The correction
# follows that line, never a window: once it says the source has moved
# DRIFT_DEADBAND_S, the audio is played that little faster or slower
# (DRIFT_FIX at most, a tenth of a percent: no one hears it, no word moves),
# smoothly, until it is back. A window far off the line twice running
# (DRIFT_JUMP_S: a gap filled with silence, a second of audio lost, a stall)
# starts a new line from there; what was corrected stays corrected. A slope
# beyond any clock (DRIFT_MAX_PPM: a test's own fast source) is not a clock,
# and nothing is corrected.
DRIFT_SETTLE_S = 10.0
DRIFT_WINDOW_S = 5.0
DRIFT_HISTORY_S = 900.0
DRIFT_MIN_SPAN_S = 180.0
DRIFT_SURE = 5.0
DRIFT_MIN_PPM = 20.0
DRIFT_MAX_PPM = 1000.0
DRIFT_DEADBAND_S = 0.02
DRIFT_DONE_S = 0.002
DRIFT_JUMP_S = 0.25
DRIFT_FIX = 0.001


class _Drift:
    """One source's drift on the computer's clock, as a trend, and what is
    owed to keep it where it opened."""

    def __init__(self, now: float):
        self.since = now                  # when it opened (or opened again)
        self.top: float | None = None     # this window's highest lead
        self.window_end = now + DRIFT_WINDOW_S
        self.points: list[tuple[float, float]] = []   # (when, its own lead: what was fixed taken out)
        self.line: tuple[float, float] | None = None   # (slope s/s, intercept s) through the points
        self.sigma = 0.0                  # the scatter around that line, seconds
        self.trusted = False              # the line is clearly a clock, not scatter
        self.trend_at = None              # when this line's points began
        self.trend_fixed = 0              # `fixed` then
        self.ref: float | None = None     # the device's own lead then, from the first line through it
        self.strikes = 0
        self.owed = 0.0                   # samples still to take out (+) or put in (-)
        self.carry = 0.0
        self.fixed = 0                    # samples put in (+) or taken out (-) since it opened
        self.fixing = False

    def note(self, lead_s: float, now: float) -> None:
        """Where the source's audio ends against the clock, now (seconds)."""
        self.top = lead_s if self.top is None else max(self.top, lead_s)
        if now < self.window_end:
            return
        top, self.top = self.top, None
        self.window_end = now + DRIFT_WINDOW_S
        if now - self.since < DRIFT_SETTLE_S:
            return
        own = top - self.fixed / RATE                     # the device's own lead, corrections taken out
        if self.points and abs(own - self._expected(now)) > max(DRIFT_JUMP_S, 6.0 * self.sigma):
            self.strikes += 1
            if self.strikes < 2:
                return                                    # once: a stall that came right
            self._new_line()                              # twice: a jump; a new line from here
        self.strikes = 0
        if not self.points:
            self.trend_at, self.trend_fixed = now, self.fixed
        self.points.append((now, own))
        while now - self.points[0][0] > DRIFT_HISTORY_S:
            self.points.pop(0)
        self._fit()
        self._owe(now)

    def _new_line(self) -> None:
        self.points, self.line, self.sigma, self.trusted, self.ref = [], None, 0.0, False, None
        self.owed, self.fixing, self.carry = 0.0, False, 0.0

    def _expected(self, now: float) -> float:
        if self.line is not None:
            return self.line[0] * now + self.line[1]
        return float(np.median([p[1] for p in self.points[-5:]]))

    def _fit(self) -> None:
        """Theil-Sen through the points (pairs at least a quarter of the
        shortest span apart), its scatter and whether it is a clock."""
        t = np.array([p[0] for p in self.points])
        y = np.array([p[1] for p in self.points])
        if t[-1] - t[0] < DRIFT_MIN_SPAN_S:
            self.line, self.trusted = None, False
            return
        dt = t[None, :] - t[:, None]
        far = dt >= DRIFT_MIN_SPAN_S / 4
        slope = float(np.median((y[None, :] - y[:, None])[far] / dt[far]))
        intercept = float(np.median(y - slope * t))
        res = y - (slope * t + intercept)
        self.sigma = float(1.4826 * np.median(np.abs(res - np.median(res))))
        se = max(self.sigma, 0.001) / float(np.sqrt(np.sum((t - t.mean()) ** 2)))
        self.line = (slope, intercept)
        if self.ref is None:                              # where the line began, from points around it
            self.ref = slope * self.trend_at + intercept
        if abs(slope) > DRIFT_MAX_PPM * 1e-6:             # not a clock: nothing is corrected
            self.trusted = False
            return
        self.trusted = abs(slope) >= max(DRIFT_MIN_PPM * 1e-6, DRIFT_SURE * se)

    def _owe(self, now: float) -> None:
        """What the line says is owed now: the device's drift since the line
        began (where the line puts it now, against where it began), taken
        out. Where it is now comes from the line through the last quarter of
        an hour, so an error in the slope never grows with the meeting."""
        if not self.trusted:
            self.owed, self.fixing, self.carry = 0.0, False, 0.0
            return
        position = self.line[0] * now + self.line[1]
        wanted = self.trend_fixed - (position - self.ref) * RATE
        gap = self.fixed - wanted                         # + : still to take out; - : to put in
        if abs(gap) >= DRIFT_DEADBAND_S * RATE or (self.fixing and abs(gap) > DRIFT_DONE_S * RATE):
            self.owed, self.fixing = gap, True
        else:
            self.owed, self.fixing, self.carry = 0.0, False, 0.0

    def fix(self, block: np.ndarray) -> tuple[np.ndarray, int]:
        """`block` with what is owed taken from it: played a little faster
        (ahead) or slower (behind), never by more than DRIFT_FIX, its first
        and last samples where they were so blocks still join. Returns (the
        block, samples put in (+) or taken out (-))."""
        n = len(block)
        if not self.owed or n < 2:
            return block, 0
        cap = DRIFT_FIX * n
        want = self.carry + max(-cap, min(cap, self.owed))
        k = int(want)                                      # whole samples; the rest carried on
        self.carry = want - k
        if not k or abs(k) >= n // 2:
            return block, 0
        self.owed -= k
        self.fixed -= k
        out = np.interp(np.linspace(0.0, n - 1.0, n - k), np.arange(n), block.astype(np.float64))
        return out.astype(np.float32), -k


# ── sources ─────────────────────────────────────────────────────────────────

class Source:
    """Something that yields 16 kHz mono float32 audio."""
    name = "mic"
    problem = ""                            # why it stopped, when it knows

    def start(self) -> None: ...
    def stop(self) -> None: ...
    def pull(self) -> np.ndarray:           # samples since the last pull
        return np.zeros(0, dtype=np.float32)

    def dead(self) -> str:
        """Why this source has stopped for good, or "" while it works."""
        return self.problem

    def restart(self) -> str:
        """Start it again after it died. Returns a few words when it came
        back differently ("switched to the default microphone"), else ""."""
        self.problem = ""
        try:
            self.stop()
        except Exception:  # noqa: BLE001
            pass
        self.start()
        return ""


class _Resampler:
    """Streaming resample to 16 kHz: carries filter context between blocks so
    block edges don't click, and a remainder so the ratio never drifts."""

    def __init__(self, src_rate: int):
        self.src = int(src_rate)
        g = math.gcd(self.src, RATE)
        self.step = self.src // g           # input samples per whole output group
        self.ctx = np.zeros(0, dtype=np.float32)
        self.rest = np.zeros(0, dtype=np.float32)
        self._pad = 96

    def feed(self, block: np.ndarray) -> np.ndarray:
        if self.src == RATE:
            return block.astype(np.float32, copy=False)
        data = np.concatenate([self.rest, block])
        usable = (len(data) // self.step) * self.step
        self.rest = data[usable:]
        data = data[:usable]
        if usable == 0:
            return np.zeros(0, dtype=np.float32)
        joined = np.concatenate([self.ctx, data])
        out = audioproc.resample(joined, self.src, RATE)
        drop = int(round(len(self.ctx) * RATE / self.src))
        self.ctx = joined[-(self._pad // self.step + 1) * self.step:]
        return out[drop:]


class MicSource(Source):
    """The microphone, read from a helper process (src/meeting_mic.py) so it
    never shares an audio stream, or the audio library's state, with
    dictation in the app. `device` is the chosen microphone's name (an index
    in settings from before names were kept), turned into an index by the
    helper from its own, fresh list. MEETINGS_MIC_COMMAND (tests) replaces
    the command."""
    name = "mic"

    def __init__(self, device: str | int | None = None):
        self.device = device if device not in ("", None) else None
        self._blocks: list[np.ndarray] = []
        self._lock = threading.Lock()
        self._proc = None
        self._resampler: _Resampler | None = None
        self.problem = ""

    def dead(self) -> str:
        """The helper has exited (the device went away, the helper said
        "error ..."). Sound simply stopping is noticed by the Recorder."""
        proc = self._proc
        if proc is not None and proc.poll() is not None:
            return self.problem or "The microphone stopped."
        return ""

    def restart(self) -> str:
        """Open the microphone again; the chosen one gone (AirPods put
        away), the system's default instead."""
        self.problem = ""
        self.stop()
        try:
            self.start()
            return ""
        except Exception:
            if self.device is None:
                raise
            self.device = None
            self.start()
            return "switched to the default microphone"

    def _command(self) -> list[str]:
        import os
        import shlex
        override = os.environ.get("MEETINGS_MIC_COMMAND")
        if override:
            return shlex.split(override)
        dev = "" if self.device is None else str(self.device)
        if getattr(sys, "frozen", False):
            return [sys.executable, "--meeting-mic", dev]
        from pathlib import Path
        app_py = Path(__file__).resolve().parent.parent.parent / "app.py"
        return [sys.executable, str(app_py), "--meeting-mic", dev]

    def start(self) -> None:
        import subprocess
        # Hidden on Windows: in a build this is Waffler itself (windowed, so the
        # flag changes nothing), but from source it is python.exe, a console
        # program that would open a terminal window.
        no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
        proc = subprocess.Popen(self._command(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, creationflags=no_window)
        ready: dict = {}

        def read_status():
            for raw in proc.stderr:
                line = raw.decode("utf-8", "replace").strip()
                if line.startswith("ready ") and "rate" not in ready:
                    try:
                        ready["rate"] = int(line.split()[1])
                    except (IndexError, ValueError):
                        ready["rate"] = RATE
                elif line.startswith("error"):
                    self.problem = "The microphone stopped" + (
                        f": {line[len('error'):].strip()}." if line[len("error"):].strip() else ".")
        threading.Thread(target=read_status, daemon=True, name="meeting-mic-err").start()
        deadline = time.time() + 8.0
        while "rate" not in ready:
            if proc.poll() is not None:
                raise RuntimeError("The microphone couldn't be opened for the meeting.")
            if time.time() > deadline:
                proc.kill()
                raise RuntimeError("The microphone took too long to open for the meeting.")
            time.sleep(0.02)
        self._resampler = _Resampler(ready["rate"])
        with self._lock:
            self._blocks = []                  # nothing from a helper before this one
        self._proc = proc

        def read_audio():
            rest = b""
            while True:
                data = proc.stdout.read(4096)
                if not data:
                    return
                data = rest + data
                usable = len(data) - (len(data) % 2)
                rest = data[usable:]
                if usable:
                    block = np.frombuffer(data[:usable], dtype="<i2").astype(np.float32) / 32768.0
                    with self._lock:
                        # Only while this helper is the one in use: the last
                        # part read as a stopped helper closes is not sound
                        # from the helper started after it.
                        if self._proc is proc:
                            self._blocks.append(block)
        threading.Thread(target=read_audio, daemon=True, name="meeting-mic").start()

    def stop(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        try:
            proc.stdin.close()                 # the helper stops when its stdin closes
            proc.wait(timeout=3)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    def pull(self) -> np.ndarray:
        with self._lock:
            blocks, self._blocks = self._blocks, []
        if not blocks:
            return np.zeros(0, dtype=np.float32)
        return self._resampler.feed(np.concatenate(blocks))


class SystemSource(Source):
    """What the computer is playing (Windows WASAPI loopback of the default
    output). WASAPI delivers nothing while nothing plays, so gaps are filled
    with silence to keep this source in step with the microphone."""
    name = "system"

    def __init__(self):
        self._blocks: list[np.ndarray] = []
        self._lock = threading.Lock()
        self._pa = None
        self._stream = None
        self._rate = 48000
        self._channels = 2
        self._t0 = 0.0
        self._received = 0
        self._resampler: _Resampler | None = None

    @staticmethod
    def supported() -> bool:
        if sys.platform == "darwin":
            return MacSystemSource.supported()
        if sys.platform != "win32":
            return False
        try:
            import pyaudiowpatch  # noqa: F401
            return True
        except Exception:
            return False

    def _callback(self, in_data, frame_count, time_info, status):  # noqa: ARG002
        import pyaudiowpatch as pyaudio
        a = np.frombuffer(in_data, dtype=np.int16).astype(np.float32) / 32768.0
        if self._channels > 1:
            a = a.reshape(-1, self._channels).mean(axis=1)
        with self._lock:
            self._blocks.append(a)
        return (None, pyaudio.paContinue)

    def start(self) -> None:
        import pyaudiowpatch as pyaudio
        self._pa = pyaudio.PyAudio()
        dev = self._pa.get_default_wasapi_loopback()
        self._rate = int(dev["defaultSampleRate"])
        self._channels = max(1, int(dev["maxInputChannels"]))
        self._resampler = _Resampler(self._rate)
        self._stream = self._pa.open(format=pyaudio.paInt16, channels=self._channels,
                                     rate=self._rate, input=True,
                                     input_device_index=dev["index"],
                                     frames_per_buffer=int(self._rate * 0.05),
                                     stream_callback=self._callback)
        self._t0 = time.monotonic()
        self._received = 0
        self.clock_fix = 0                                # the recorder's clock keeping (_Drift), from now
        self._output = str(dev.get("name") or "")         # "Speakers (...) [Loopback]"
        self._checked_at = time.monotonic()

    @staticmethod
    def _default_output() -> str | None:
        """Windows' default output device's name now, or None when it cannot
        be read. Only reads (src/quiet_mic.py's COM helpers). Never raises."""
        try:
            try:
                import quiet_mic
            except ImportError:
                from src import quiet_mic
            return quiet_mic.read_default_output_name()
        except Exception:  # noqa: BLE001
            return None

    def dead(self) -> str:
        """The loopback stream stopped (the output device went away), or the
        default output is another device now (headphones plugged in): the
        loopback of the old one hears nothing, so it is started again on
        the new one. Looked at every OUTPUT_CHECK_S."""
        try:
            if self._stream is not None and not self._stream.is_active():
                return "System audio stopped."
        except Exception:  # noqa: BLE001
            return "System audio stopped."
        output = getattr(self, "_output", "")
        if self._stream is not None and output and \
                time.monotonic() - getattr(self, "_checked_at", 0.0) >= OUTPUT_CHECK_S:
            self._checked_at = time.monotonic()
            now = self._default_output()
            if now and not output.startswith(now):
                return "System audio moved to another output."
        return ""

    def restart(self) -> str:
        """Open the default output's loopback again; says which when it is
        another device than before."""
        before = getattr(self, "_output", "")
        Source.restart(self)
        after = getattr(self, "_output", "")
        if before and after and after != before:
            return "now from " + after.replace(" [Loopback]", "")
        return ""

    def stop(self) -> None:
        try:
            if self._stream is not None:
                self._stream.stop_stream()
                self._stream.close()
        finally:
            self._stream = None
            if self._pa is not None:
                self._pa.terminate()
                self._pa = None

    def pull(self) -> np.ndarray:
        with self._lock:
            blocks, self._blocks = self._blocks, []
        data = np.concatenate(blocks) if blocks else np.zeros(0, dtype=np.float32)
        return _fill_gap(self, data)              # nothing was playing: silence in its place


def _mac_helper_path():
    """natter-sysaudio: inside the .app when packaged, mac/build/ in a checkout.
    NATTER_SYSAUDIO overrides it in a checkout only (tests): a built app never
    runs another binary under its Screen Recording permission."""
    import os
    from pathlib import Path
    if getattr(sys, "frozen", False):
        # Beside the executable, or where PyInstaller puts the binaries it
        # bundles (Contents/Frameworks in a Mac .app; Waffler_mac.spec).
        beside = Path(sys.executable).with_name("natter-sysaudio")
        bundled = Path(getattr(sys, "_MEIPASS", beside.parent)) / "natter-sysaudio"
        return bundled if bundled.is_file() and not beside.is_file() else beside
    override = os.environ.get("NATTER_SYSAUDIO")
    if override:
        return Path(override)
    return Path(__file__).resolve().parent.parent.parent / "mac" / "build" / "natter-sysaudio"


class MacSystemSource(Source):
    """What the Mac is playing, through the ScreenCaptureKit helper
    (mac/sysaudio). The helper writes 16-bit mono PCM to stdout and says
    "ready <rate>" or "error <words>" on stderr."""

    START_TIMEOUT_S = 8.0

    name = "system"

    def __init__(self, command: list[str] | None = None):
        self._blocks: list[np.ndarray] = []
        self._lock = threading.Lock()
        self._rate = 48000
        self._t0 = 0.0
        self._received = 0
        self._resampler: _Resampler | None = None
        self._command = command
        self._proc = None
        self._reader: threading.Thread | None = None
        self._last_error = ""
        self.problem = ""                        # set if the helper dies mid-recording; Recorder warns

    @staticmethod
    def supported() -> bool:
        if sys.platform != "darwin":
            return False
        import platform
        try:
            if int(platform.mac_ver()[0].split(".")[0]) < 13:
                return False
        except ValueError:
            return False
        p = _mac_helper_path()
        return p.is_file()

    def start(self) -> None:
        import subprocess
        cmd = self._command or [str(_mac_helper_path())]
        self._proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE, bufsize=0)
        lines: queue.Queue = queue.Queue()

        proc = self._proc

        def read_status():
            for raw in iter(proc.stderr.readline, b""):
                line = raw.decode("utf-8", "replace").strip()
                if line.startswith("error"):
                    self._last_error = line[len("error"):].strip()
                lines.put(line)
            lines.put(None)

        threading.Thread(target=read_status, daemon=True, name="natter-sysaudio-err").start()
        deadline = time.monotonic() + self.START_TIMEOUT_S
        while True:
            try:
                line = lines.get(timeout=max(0.05, deadline - time.monotonic()))
            except queue.Empty:
                self.stop()
                raise RuntimeError("System audio helper did not start in time.")
            if line is None:
                self.stop()
                raise RuntimeError("System audio helper exited before starting.")
            if line.startswith("ready"):
                parts = line.split()
                rate = int(parts[1]) if len(parts) > 1 else 48000
                break
            if line.startswith("error"):
                self.stop()
                raise RuntimeError(line[len("error"):].strip() or "System audio failed.")
        self._rate = rate
        self._resampler = _Resampler(rate)
        self._t0 = time.monotonic()
        self._received = 0
        self.clock_fix = 0                       # the recorder's clock keeping (_Drift), from now
        self._reader = threading.Thread(target=self._read, daemon=True, name="natter-sysaudio")
        self._reader.start()

    def _read(self) -> None:
        carry = b""
        proc = self._proc
        out = proc.stdout
        while True:
            chunk = out.read(4096)
            if not chunk:
                if self._proc is proc:           # not us stopping it: the helper died (sleep, a display change)
                    time.sleep(0.2)              # let its last status line arrive
                    self.problem = "System audio stopped" + (f": {self._last_error}" if self._last_error else ".")
                return
            chunk = carry + chunk
            usable = len(chunk) - (len(chunk) % 2)
            carry = chunk[usable:]
            a = np.frombuffer(chunk[:usable], dtype="<i2").astype(np.float32) / 32768.0
            with self._lock:
                self._blocks.append(a)

    def restart(self) -> str:
        """The helper again: it picks the display afresh."""
        self.problem, self._last_error = "", ""
        self.stop()
        self.start()
        return ""

    def stop(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()               # the helper exits when stdin closes
            proc.wait(timeout=3)
        except Exception:
            proc.kill()
            try:
                proc.wait(timeout=2)
            except Exception:
                pass
        if self._reader is not None:
            self._reader.join(timeout=2)
            self._reader = None
        for pipe in (proc.stdout, proc.stderr):
            try:
                if pipe:
                    pipe.close()
            except Exception:
                pass

    def pull(self) -> np.ndarray:
        """Same gap filling as SystemSource: silence where nothing played, so this
        source stays in step with the microphone."""
        with self._lock:
            blocks, self._blocks = self._blocks, []
        data = np.concatenate(blocks) if blocks else np.zeros(0, dtype=np.float32)
        return _fill_gap(self, data)


def list_microphones() -> list[dict]:
    try:
        import sounddevice as sd
        default_in = sd.default.device[0]
        hostapis = sd.query_hostapis()
        out = []
        for i, d in enumerate(sd.query_devices()):
            # One entry per physical device: the default host API's list.
            if d["max_input_channels"] > 0 and d["hostapi"] == sd.default.hostapi:
                out.append({"id": i, "name": d["name"], "default": i == default_in,
                            "api": hostapis[d["hostapi"]]["name"]})
        return out
    except Exception:
        return []


# ── echo ────────────────────────────────────────────────────────────────────

_WORD = re.compile(r"[^\W_]+")


# The other side's lines are widened this much when judging whether a
# microphone line was said while they were being played: Whisper's line times
# for an echo and for its original can differ by about that.
ECHO_PAD_S = 1.0


def _in_their_time(m: dict, system: list[dict]) -> float:
    """How much of a microphone line's time the other side's lines cover
    (each widened by ECHO_PAD_S), 0 to 1: an echo is heard while they are
    played; a reply comes after them."""
    a, b = m["start_s"], max(m["end_s"], m["start_s"] + 0.3)
    spans = sorted((max(a, s["start_s"] - ECHO_PAD_S), min(b, s["end_s"] + ECHO_PAD_S)) for s in system)
    covered, at = 0.0, a
    for x, y in spans:
        x = max(x, at)
        if y > x:
            covered += y - x
            at = y
    return covered / (b - a)


def drop_echo(mic: list[dict], system: list[dict], system_audio: np.ndarray | None = None,
              chunk_start_s: float = 0.0) -> list[dict]:
    """Without headphones the microphone also hears the speakers, so the other
    side's words arrive twice, or as a faint mumble the model guesses at.

    A microphone line is dropped when nearly all of its words are in what the
    system audio said around the same time, and it was said while the other
    side was being played: their audio speaking through some of it
    (`system_audio`, this chunk's samples), or, for a line of more than six
    words, their lines covering most of its time; without their audio, their
    lines covering most of its time. Saying back what they said, after them
    ("Yes, we move the launch to the twenty eighth"; "Sorry, the old
    database?" at once after "...still points at the old database"), is a
    reply said while they were quiet, not an echo, and stays. When their
    audio was speaking for most of the line, a weaker sign is enough: most
    of its words shared, or the model unsure of a line of three words or
    more, or of one sharing their words (a lone "Right." said over them
    stays). Someone genuinely talking over the other side is clear speech
    with its own words, and stays."""
    if not mic or (not system and system_audio is None):
        return mic
    mask = audioproc.voiced_mask(system_audio) if system_audio is not None else None
    kept = []
    for m in mic:
        words = [w.lower() for w in _WORD.findall(m["text"])]
        near = set()
        for s in system:
            if s["start_s"] <= m["end_s"] + 3 and s["end_s"] >= m["start_s"] - 3:
                near.update(w.lower() for w in _WORD.findall(s["text"]))
        share = (sum(1 for w in words if w in near) / len(words)) if words else 0.0
        covered = 0.0
        if mask is not None:
            a, b = m["start_s"] - chunk_start_s, m["end_s"] - chunk_start_s
            covered = audioproc.voiced_between(mask, a, b) / max(0.3, b - a)
            # Their audio is the evidence when it is here: a line said while
            # they were quiet is theirs only when it is long and lies over
            # their lines' time (an echo the audio placed a little apart).
            in_their_time = not (covered < 0.3 and (len(words) <= 6 or _in_their_time(m, system) < 0.5))
        else:
            in_their_time = _in_their_time(m, system) >= 0.5
        if len(words) >= 3 and share >= 0.75 and in_their_time:
            continue
        if mask is not None and covered >= 0.6 and ((len(words) >= 4 and share >= 0.6)
                                                     or (m.get("logprob", 0.0) < -0.6
                                                         and (len(words) >= 3 or share >= 0.3))):
            continue
        kept.append(m)
    return kept


# ── the recorder ────────────────────────────────────────────────────────────

@dataclass
class _Job:
    """A chunk to write down. It is a file on disk first (`files`, source
    name -> its .wait.flac); `audio` holds samples only when the file could
    not be written, so nothing is lost. `starts`: where each source's part
    begins on the note's timeline, when it was cut at a pause of its own
    (SPLIT_S); else `start_s`."""
    note_id: str
    session_n: int
    start_s: float                     # on the note's timeline
    files: dict = field(default_factory=dict)
    audio: dict = field(default_factory=dict)
    starts: dict = field(default_factory=dict)

    def start_of(self, name: str) -> float:
        return self.starts.get(name, self.start_s)


def chunk_name(session_n: int, start_s: float, source: str) -> str:
    return f"s{session_n:02d}_{int(round(start_s * 1000)):09d}_{source}"


def _save(path: Path, audio: np.ndarray) -> None:
    """Write a file whole or not at all, and make sure it is on the disk:
    a crash or a power cut leaves either the old file or the new one."""
    import os
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "wb") as fh:
        fh.write(audioproc.to_flac(audio))
        fh.flush()
        os.fsync(fh.fileno())
    tmp.replace(path)


def _take_over(path: Path) -> bool:
    """`path` could not be saved over because another program has it open
    (Windows). A virus scanner or the indexer shares delete, so it can still
    be deleted, which frees the name: the copy `_save` just wrote as .tmp
    then takes its place. False when it cannot be deleted (the one saved
    before stays, and the .tmp waits for the next try)."""
    tmp = path.with_name(path.name + ".tmp")
    try:
        if not tmp.is_file():
            return False
        path.unlink(missing_ok=True)
        tmp.replace(path)
        return True
    except OSError:
        return False


def _start_of(start_s, name: str) -> float:
    """A source's start: `start_s` is one start for every source, or a dict
    of each one's (a source cut at a pause of its own)."""
    return start_s[name] if isinstance(start_s, dict) else start_s


def save_chunks(note_id: str, session_n: int, start_s, audio: dict) -> tuple[dict, dict]:
    """A cut chunk's sources with voice, saved as .wait.flac files: written
    down later from the disk, so a crash or a slow transcriber never loses
    them. `start_s`: where the chunk begins, or {source: where its part
    begins}. Returns (files, audio that could not be saved and is held in
    memory instead). Never raises: a disk too full even for the note's
    folder (a new folder needs room too) leaves that audio in memory, as a
    full disk does for the file itself."""
    files, unsaved = {}, {}
    for name, samples in audio.items():
        try:
            if audioproc.voiced_seconds(samples) < 0.3 and audioproc.can_judge(samples):
                continue                               # silence is never kept or sent
        except Exception:  # noqa: BLE001 - cannot tell: kept, as if it had voice
            pass
        try:
            path = audio_dir(note_id) / (chunk_name(session_n, _start_of(start_s, name), name) + ".wait.flac")
            _save(path, samples)
            files[name] = path
        except Exception:  # noqa: BLE001 - a full disk: kept in memory, written down all the same
            unsaved[name] = samples
    return files, unsaved


# What a recording says while some of its audio is held in memory because it
# could not be saved, and what the meeting says after it if that is still so.
UNSAVED_WARNING = "Couldn't save the meeting's audio to disk. Check there is free space."
UNSAVED = ("Part of this meeting's audio couldn't be saved: the disk may be full. Keep Waffler "
           "open and free some space, and it is saved and written down then.")
# Audio that cannot be saved is held as 16-bit samples, what its file would
# hold anyway: half the room of the 32-bit floats the recorder works in
# (460 MB an hour of a meeting's two sources was 230 MB). Past a ceiling for
# this computer (held_ceiling) the oldest goes to the system's temporary
# folder (held_dir), which may be another disk, or a disk with room the
# meeting's own folder lacks; it is saved with its meeting from there once
# there is room, or found on the next start if Waffler closes first. With
# nowhere to put it, it stays in memory and the person is told: never dropped.
HELD_SPILLED = ("The disk is full, so some of this meeting's audio is kept in the system's temporary "
                "folder until there is room.")
HELD_IN_MEMORY = ("The disk is full and this meeting's audio can't be saved anywhere, so Waffler is "
                  "keeping it in memory. Free some space, and keep Waffler open until then.")


def _physical_memory() -> int:
    """This computer's memory in bytes, or 0 when it cannot be read."""
    try:
        if sys.platform == "win32":
            import ctypes

            class _Status(ctypes.Structure):
                _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong),
                            ("total", ctypes.c_ulonglong), ("avail", ctypes.c_ulonglong),
                            ("total_page", ctypes.c_ulonglong), ("avail_page", ctypes.c_ulonglong),
                            ("total_virtual", ctypes.c_ulonglong), ("avail_virtual", ctypes.c_ulonglong),
                            ("avail_extended", ctypes.c_ulonglong)]
            st = _Status()
            st.length = ctypes.sizeof(_Status)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
                return int(st.total)
            return 0
        import os
        return int(os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES"))
    except Exception:  # noqa: BLE001
        return 0


def held_ceiling() -> int:
    """How much audio that cannot be saved is held in memory before the
    oldest goes to the temporary folder: a sixteenth of this computer's
    memory, between 128 MB (an hour of one source) and 1 GB.
    WAFFLER_HELD_CEILING_MB sets it (the soak)."""
    import os
    try:
        override = os.environ.get("WAFFLER_HELD_CEILING_MB")
        if override:
            return int(float(override) * 1e6)
    except ValueError:
        pass
    return int(min(1e9, max(128e6, (_physical_memory() or 8e9) / 16)))


def held_dir(meetings: Path | None = None) -> Path:
    """Where held audio goes past the ceiling: a folder of the system's
    temporary folder, one for each meetings folder (so tests and a second
    copy of Waffler never share it), a folder per meeting inside.
    `meetings`: that meetings folder's (Delete all my data, given the data
    folder), else this engine's. WAFFLER_HELD_DIR moves it (tests)."""
    import hashlib
    import os
    import tempfile
    override = os.environ.get("WAFFLER_HELD_DIR")
    if override:
        return Path(override)
    folder = meetings if meetings is not None else data_dir()
    key = hashlib.sha1(str(folder).encode("utf-8", "replace")).hexdigest()[:12]
    return Path(tempfile.gettempdir()) / "Waffler held audio" / key


def _pcm16(samples) -> np.ndarray:
    """Audio as the 16-bit samples its file holds."""
    a = np.asarray(samples)
    if a.dtype == np.int16:
        return a
    return np.clip(np.round(a.astype(np.float32) * 32767.0), -32768, 32767).astype(np.int16)


def _float(samples) -> np.ndarray:
    """Audio as the recorder works with it (float32, -1..1)."""
    a = np.asarray(samples)
    if a.dtype == np.int16:
        return a.astype(np.float32) / 32767.0
    return a.astype(np.float32, copy=False)


def _move_into(src: Path, dest: Path) -> None:
    """A held file moved to where it belongs, whole or not at all: copied
    beside `dest`, put on the disk, renamed into place, and only then is
    `src` removed (closing between the two leaves both; the next start
    keeps the one with its meeting). Works across disks."""
    import os
    import shutil
    tmp = dest.with_name(dest.name + ".tmp")
    try:
        shutil.copyfile(src, tmp)
        with open(tmp, "rb+") as fh:
            os.fsync(fh.fileno())
        tmp.replace(dest)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)        # no half copy left beside the meeting's audio
        except OSError:
            pass
        raise
    try:
        src.unlink()
    except OSError:
        pass                                   # in a temporary folder: the next start removes it


@dataclass(eq=False)
class _Unsaved:
    """Audio of a chunk that could not be saved with its meeting, held until
    it can be: in memory as 16-bit `samples`, or (past the ceiling, or once
    saved) in a `file` of its own."""
    note_id: str
    session_n: int
    start_s: float
    source: str
    samples: np.ndarray | None
    file: Path | None = None

    @property
    def stem(self) -> str:
        return chunk_name(self.session_n, self.start_s, self.source)

    def audio(self) -> np.ndarray:
        """Its audio to write down, from memory or its file. Raises when it
        has neither any more (its file moved on: written down from there)."""
        samples = self.samples
        if samples is not None:
            return _float(samples)
        return audioproc.read_audio(self.file)


@dataclass
class RecState:
    recording: bool = False
    note_id: str = ""
    session_n: int = 0
    started: float = 0.0
    offset_s: float = 0.0
    levels: dict = field(default_factory=dict)
    error: str = ""


_CLOSE = object()                  # put on a Recorder's queue by close(): its worker stops


class Recorder:
    # Every Recorder not yet closed, so tests/conftest.py can close the ones
    # a test made (close() stops their threads). The app never closes one.
    _open: "set[Recorder]" = set()

    def __init__(self, store, source_factory=None, transcribe_backend=None, on_idle=None,
                 on_stuck=None, on_warning=None):
        self.store = store
        self._on_warning = on_warning     # called when a warning is added during a recording
        self._last_heard: dict[str, float] = {}
        self._down: dict[str, dict] = {}  # source name -> its restart, while it is down
        self._on_stuck = on_stuck         # called with note_id when what waits could not be written down
        self._source_factory = source_factory or self._default_sources
        self._backend = transcribe_backend
        self._on_idle = on_idle           # called with note_id when its last chunk is stored
        self._state = RecState()
        self._sources: list[Source] = []
        self._buffers: dict[str, np.ndarray] = {}
        self._consumed = 0                # samples of this session already cut into chunks
        # Where each source's buffer begins, from `_consumed`: a source cut at
        # a pause of its own (SPLIT_S) is a little ahead (+) or behind (-) the
        # shared cut. Its audio ends at _end(name) on the same count.
        self._lead: dict[str, int] = {}
        self._origin = 0.0                # monotonic time of the session's first sample
        self._drift: dict[str, _Drift] = {}    # each source kept on the computer's clock
        self._session_id = ""
        self._tails: set[Path] = set()    # the audio since the last chunk, as saved so far
        self._stale_tails: set[Path] = set()   # old ones Windows would not delete yet: tried again
        self._kept_tails: set[Path] = set()    # old ones whose chunk is held in memory (a full disk)
        self._mic_zero_since: float | None = None   # when the microphone began sending exact zeros
        self._live_rest_until = 0.0            # chunks wait on disk until then (the service just failed)
        self._tail_at = 0.0
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._jobs: queue.Queue = queue.Queue()
        self._pending = 0
        self._pending_lock = threading.Lock()
        self._finishing: set[str] = set()
        self._closed = False
        # Audio that could not be saved (a full disk), held until it can be
        # (flush_unsaved), so it is never dropped while Waffler is open.
        self._unsaved: list[_Unsaved] = []
        self._unsaved_lock = threading.Lock()
        self._flush_lock = threading.Lock()
        self._flushed_at = 0.0
        # A recording's end the database refused (locked, full): {note id:
        # (session id, length)}, put right before the meeting is finished.
        self._end_later: dict[str, tuple[str, float]] = {}
        # start() and stop() one at a time: two at once shared one recorder's
        # buffers (two notes recording into one, or a chunk cut twice).
        self._life = threading.RLock()
        self._worker = threading.Thread(target=self._work, daemon=True, name="natter-transcribe")
        self._worker.start()
        self.warnings: list[str] = []
        # A meeting being written down in parts (Waffler Plus): note id ->
        # "Part 2 of 5". One meeting at a time.
        self.progress: dict[str, str] = {}
        self._parts_lock = threading.Lock()
        # Live words (live.py), given by the Service: told of the audio, the
        # cuts and the chunks written down, never waited on (_live).
        self.live = None
        Recorder._open.add(self)

    def _live(self, what: str, *args, build=None) -> None:
        """Tell live words (live.py) something: `args`, or what `build()`
        returns, worked out here inside the same guard. Never raises, never
        waits: what it does with it is on its own thread."""
        live = self.live
        if live is None:
            return
        try:
            getattr(live, what)(*(build() if build is not None else args))
        except Exception:  # noqa: BLE001
            pass

    def close(self, timeout: float = 10.0) -> None:
        """Stop this recorder's threads: a recording is stopped (its audio
        kept), what waits for the transcriber is written down, for up to
        `timeout` seconds, and then the worker stops. What is still waiting
        then stays on disk, as when Waffler closes, and the worker takes
        nothing more. Safe to call twice. For tests (tests/conftest.py)."""
        if self._closed:
            return
        self._closed = True
        Recorder._open.discard(self)
        if self._state.recording:
            try:
                self.stop()
            except Exception:  # noqa: BLE001
                pass
        end = time.monotonic() + timeout
        while self.busy_any() and time.monotonic() < end:
            time.sleep(0.02)
        if self.busy_any():                    # still stuck: nothing queued is started after this
            try:
                while True:
                    self._jobs.get_nowait()
            except queue.Empty:
                pass
        self._jobs.put(_CLOSE)
        if threading.current_thread() is not self._worker:
            self._worker.join(timeout=max(0.0, end - time.monotonic()) + 1.0)

    # sources -----------------------------------------------------------------
    def _default_sources(self, settings: dict) -> list[Source]:
        sources: list[Source] = [MicSource(settings.get("mic_device"))]
        if settings.get("capture_system_audio", True) and SystemSource.supported():
            sources.append(MacSystemSource() if sys.platform == "darwin" else SystemSource())
        return sources

    # state -------------------------------------------------------------------
    def state(self) -> dict:
        s = self._state
        elapsed = (time.monotonic() - s.started) if s.recording else 0.0
        with self._pending_lock:
            pending = self._pending
        # Copies taken in one step (list(), dict()): the recording's own
        # thread changes these while the page or the hotkey asks, and
        # iterating one as it changes raised, failing that request. A dict is
        # copied with dict(), never list(d.items()): that makes a pair for
        # each entry, and another thread can get in between two of them.
        down = list(dict(self._down).items())
        return {"recording": s.recording, "note_id": s.note_id, "session_n": s.session_n,
                "elapsed_s": round(elapsed, 1), "note_elapsed_s": round(s.offset_s + elapsed, 1),
                "levels": dict(s.levels), "pending_chunks": pending, "error": s.error,
                "sources": [src.name for src in list(self._sources)] if s.recording else [],
                "sources_down": sorted(n for n, d in down if d.get("told")) if s.recording else [],
                "warnings": list(self.warnings), "progress": dict(self.progress)}

    def say_part(self, note_id: str):
        """`progress(i, n)` for finish_waiting: "Part 2 of 5" on this note
        while more than one part is sent."""
        def say(i: int, n: int) -> None:
            if n > 1:
                self.progress[note_id] = f"Part {i} of {n}"
        return say

    def finish_later(self, note_id: str) -> None:
        """Finish a note whose recording has ended, on the worker: what still
        waits is written down, then `on_idle` (the notes)."""
        self._finishing.add(note_id)
        self._jobs.put(("done", note_id))

    def busy(self, note_id: str) -> bool:
        with self._pending_lock:
            return self._pending > 0 or note_id in self._finishing

    def busy_any(self) -> bool:
        """True while any chunk waits for the transcriber or any note is
        being finished (its last part written down), or audio is held in
        memory because it could not be saved: an update or a restart then
        waits (src/safe_exit.py), as ending the process would lose it."""
        with self._pending_lock:
            if self._pending > 0 or self._finishing:
                return True
        with self._unsaved_lock:            # held audio in the temporary folder is safe on a disk
            return any(u.samples is not None for u in self._unsaved)

    # start / stop ------------------------------------------------------------
    def start(self, note_id: str) -> dict:
        """Start recording into a note. One start or stop at a time: a second
        start while the first is still opening its sources (that takes
        seconds) waits, then finds it recording."""
        with self._life:
            return self._start(note_id)

    def _start(self, note_id: str) -> dict:
        if self._state.recording:
            raise RuntimeError("Already recording.")
        # Resumed while the end of its last recording is still to be stored
        # (the database refused it at Stop): put right first, or the new
        # recording would begin at the length stored so far, laid over the
        # last one. Still refused: nothing is recorded out of place.
        if note_id in self._end_later and not self._end_now(note_id, tries=1):
            raise RuntimeError("The meeting couldn't start: Waffler's meetings database is busy. "
                               "Try again in a moment.")
        settings = self.store.settings()
        sources = self._source_factory(settings)
        self.warnings = []
        # All opened at once: pressing record waits for the slowest, not the
        # sum (each may take seconds). When each opened is kept, so one that
        # opened later starts later on the meeting's clock (below).
        opened: dict[int, float] = {}
        failed: dict[int, Exception] = {}

        def open_one(i: int, src: Source) -> None:
            try:
                src.start()
                opened[i] = time.monotonic()
            except Exception as e:  # noqa: BLE001
                if self._on_default_mic(src):
                    opened[i] = time.monotonic()
                    return
                failed[i] = e
        threads = [threading.Thread(target=open_one, args=(i, s), daemon=True, name=f"natter-open-{s.name}")
                   for i, s in enumerate(sources)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        started = [s for i, s in enumerate(sources) if i in opened]
        # A source that failed to open is tried again while the meeting runs
        # (slow to start after a cold boot, busy for a moment), as one lost
        # mid-meeting is, unless it was refused for good (Screen Recording
        # not allowed: the helper says "permission: ...").
        again: dict[str, str] = {}
        for i, src in enumerate(sources):
            if i in failed:
                e = failed[i]
                label = "microphone" if src.name == "mic" else "system audio"
                detail = str(e).strip()           # the Mac helper says what to allow, in plain words
                warning = (f"Couldn't open the {label}: {detail}" if detail
                           else f"Couldn't open the {label} ({type(e).__name__}).")
                self.warnings.append(warning)
                if not detail.lower().startswith("permission"):
                    again[src.name] = warning
        if not started:
            raise RuntimeError("No audio input could be opened. Check your microphone.")
        try:
            session = self.store.start_session(note_id)
            self.store.update_note(note_id, status="recording", error="")
        except Exception as e:  # noqa: BLE001 - nothing recorded yet: say why, leave no helper running
            for src in started:
                try:
                    src.stop()
                except Exception:  # noqa: BLE001
                    pass
            raise RuntimeError("The meeting couldn't start: " + db_trouble(e)) from e
        retry = [s for i, s in enumerate(sources) if i in failed and s.name in again]
        self._sources = started + retry
        first = min(opened.values())
        # A source's first sample is the moment it opened: one that opened
        # later begins with silence for the time it was not yet listening,
        # so "Them" is never placed before the words "Me" heard at that moment.
        self._buffers = {s.name: np.zeros(int(round((opened[i] - first) * RATE)), dtype=np.float32)
                         for i, s in enumerate(sources) if i in opened}
        self._lead = {name: 0 for name in self._buffers}
        self._origin = first
        self._drift = {s.name: _Drift(opened[i]) for i, s in enumerate(sources) if i in opened}
        self._consumed = 0
        now = time.monotonic()
        self._last_heard = {s.name: now for s in self._sources}
        self._mic_zero_since = None
        # Down from the start: _supervise opens it again, waiting longer after
        # each try, and its warning goes when it gives sound.
        self._down = {s.name: {"tries": 1, "next_at": now + RESTART_AFTER_S[0], "busy": False, "back": None,
                               "since": now, "told": True, "warning": again[s.name]} for s in retry}
        self._session_id = session["id"]
        self._state = RecState(recording=True, note_id=note_id, session_n=session["n"],
                               started=time.monotonic(), offset_s=session["offset_s"])
        self._live("begin", note_id, session["n"], session["offset_s"], [s.name for s in self._sources])
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True, name="natter-record")
        self._thread.start()
        return self.state()

    def _on_default_mic(self, src: Source) -> bool:
        """The chosen microphone is not there as the meeting starts (AirPods
        in their case): the system's default records instead, and the person
        is told. False when that cannot be opened either."""
        if not isinstance(src, MicSource) or src.device is None:
            return False
        chosen, src.device = src.device, None
        try:
            src.start()
        except Exception:  # noqa: BLE001
            src.device = chosen
            return False
        name = chosen if isinstance(chosen, str) else "The chosen microphone"
        self.warnings.append(f"{name} couldn't be opened, so the default microphone is recording.")
        return True

    def stop(self) -> dict:
        """End the recording. Whatever goes wrong on the way (a full disk, the
        database refusing a write), the recorder is left stopped, never
        "recording" with nothing coming in, and what was heard is saved or
        held (flush_unsaved). Pressed twice, or at once from two places, it
        ends the recording once."""
        with self._life:
            if not self._state.recording:
                return self.state()
            return self._stop_recording()

    def _stop_recording(self) -> dict:
        note_id = self._state.note_id
        session_id = self._session_id
        self._live("end")                              # live words go at once
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=10)
        for src in self._sources:
            try:
                src.stop()
            except Exception:
                pass
        self._finishing.add(note_id)
        try:
            self._collect()
            self._take_back_held()
            # The last chunk takes all of every source: one ahead of another
            # (computer sound arrives a little later) keeps its last words,
            # and the one behind is filled with silence (_cut).
            length = max((self._end(n) for n in self._buffers), default=0)
            if length > 0:
                self._cut(length)                      # stopping: every source to its end
        except Exception:  # noqa: BLE001 - what could not be cut stays in memory below
            self._hold_buffers()
        self._drop_tails()
        duration = self._state.offset_s + self._consumed / RATE
        self._state = RecState()
        self._sources = []
        self._thread = None
        try:
            self.store.end_session(session_id, note_id, duration)
            self.store.update_note(note_id, status="processing")
        except Exception:  # noqa: BLE001 - the database refused (locked, full): put right before finishing
            self._end_later[note_id] = (session_id, duration)
        self.flush_unsaved()
        self._jobs.put(("done", note_id))
        return self.state()

    def _take_back_held(self) -> None:
        """At stop: sound a source gave after it was started again, not yet
        lined up with the others (_supervise does that on the next tick), is
        put after the others' audio instead of being lost."""
        for name, down in list(dict(self._down).items()):
            held = down.get("held")
            if not held:
                continue
            try:
                audio = np.concatenate(held)
            except Exception:  # noqa: BLE001
                continue
            buf = self._buffers.get(name, np.zeros(0, dtype=np.float32))
            self._lead.setdefault(name, 0)
            others = [self._end(n) for n in self._buffers if n != name and n not in self._down]
            target = max(others) if others else self._end(name) + len(audio)
            gap = max(0, target - len(audio) - self._end(name))
            self._buffers[name] = np.concatenate([buf, np.zeros(gap, dtype=np.float32), audio])
            down["held"] = []

    def _hold_buffers(self) -> None:
        """What is in the buffers, held as unsaved audio: cutting it failed."""
        try:
            starts = {n: self._start_s(n) for n in self._buffers}
            audio = {n: b for n, b in self._buffers.items() if len(b)}
            self._hold(self._state.note_id, self._state.session_n, starts, audio)
            self._consumed += max((self._end(n) for n in self._buffers), default=0)
            self._buffers = {n: np.zeros(0, dtype=np.float32) for n in self._buffers}
            self._lead = {n: 0 for n in self._buffers}
        except Exception:  # noqa: BLE001
            pass

    # audio that could not be saved -----------------------------------------
    def _hold(self, note_id: str, session_n: int, start_s, audio: dict) -> None:
        """Keep audio that could not be saved until flush_unsaved saves it.
        `start_s`: where the chunk begins, or {source: where its part
        begins}. A chunk already held is not held twice."""
        if not audio:
            return
        with self._unsaved_lock:
            for name, samples in audio.items():
                if isinstance(samples, _Unsaved):
                    continue                           # held already (or saved since)
                u = _Unsaved(note_id, session_n, _start_of(start_s, name), name, _pcm16(samples))
                if not any(h.note_id == note_id and h.stem == u.stem for h in self._unsaved):
                    self._unsaved.append(u)
        self._keep_under_ceiling()

    def _keep_under_ceiling(self) -> None:
        """Past held_ceiling(), the oldest audio held in memory goes to the
        system's temporary folder (held_dir), and the person is told; with
        nowhere to put it, it stays in memory and they are told that. Never
        raises. Not while a flush runs (it may be saving the same audio):
        the next hold tries again."""
        try:
            ceiling = held_ceiling()
            with self._unsaved_lock:
                in_memory = [u for u in self._unsaved if u.samples is not None]
            total = sum(u.samples.nbytes for u in in_memory if u.samples is not None)
            if total <= ceiling or not self._flush_lock.acquire(blocking=False):
                return
            spilled = stuck = False
            try:
                for u in in_memory:                    # the oldest first
                    samples = u.samples
                    if total <= ceiling:
                        break
                    if samples is None:
                        continue
                    try:
                        folder = held_dir() / safe_note_id(u.note_id)
                        folder.mkdir(parents=True, exist_ok=True)
                        path = folder / (u.stem + ".wait.flac")
                        _save(path, _float(samples))
                    except Exception:  # noqa: BLE001 - no room there either: it stays in memory
                        stuck = True
                        break
                    u.file, u.samples = path, None
                    total -= samples.nbytes
                    spilled = True
            finally:
                self._flush_lock.release()
            if spilled:
                self._warn(HELD_SPILLED, drop=HELD_IN_MEMORY)
            if stuck and HELD_IN_MEMORY not in self.warnings:
                self._warn(HELD_IN_MEMORY)
        except Exception:  # noqa: BLE001
            pass

    def adopt_held(self, files) -> None:
        """Held audio Waffler left in the temporary folder that still cannot
        go to its meeting (the disk is still full): kept and tried again as
        if it had just been held. Never raises."""
        for f in files or []:
            try:
                m = _CHUNK.match(f.name)
                if not m:
                    continue
                u = _Unsaved(safe_note_id(f.parent.name), int(m.group(1)), int(m.group(2)) / 1000,
                             m.group(3), None, f)
                with self._unsaved_lock:
                    if not any(h.note_id == u.note_id and h.stem == u.stem for h in self._unsaved):
                        self._unsaved.append(u)
            except Exception:  # noqa: BLE001
                continue

    @staticmethod
    def _let_go(u: "_Unsaved") -> None:
        """Held audio no longer wanted (its meeting deleted, its words in and
        the audio not kept): its copy in the temporary folder goes too."""
        f = u.file
        try:
            if f is not None and u.samples is None and held_dir() in f.parents:
                f.unlink(missing_ok=True)
        except Exception:  # noqa: BLE001
            pass

    def unsaved(self, note_id: str | None = None, waiting_only: bool = False) -> int:
        """How many chunks of audio are held in memory because they could not
        be saved (of one note, when given). `waiting_only`: only those whose
        words are not stored yet (the transcript is short without them)."""
        with self._unsaved_lock:
            items = [u for u in self._unsaved if note_id is None or u.note_id == note_id]
        if not waiting_only:
            return len(items)
        n = 0
        for u in items:
            try:
                n += not self.store.chunks_written(u.note_id, [u.stem])
            except Exception:  # noqa: BLE001
                n += 1
        return n

    def flush_unsaved(self) -> int:
        """Save the audio held in memory, if the disk takes it now: as a chunk
        waiting to be written down, or as a plain chunk when its words are
        stored already (dropped then if audio is not kept). A meeting whose
        recording has ended and whose audio now waits on disk is finished
        (its waiting chunks written down, then its notes). Returns how many
        are still held. Never raises. One at a time (the recording's loop,
        the worker and Stop all call it): two never write one file at once."""
        with self._flush_lock:
            return self._flush_unsaved()

    def _flush_unsaved(self) -> int:
        with self._unsaved_lock:
            items = list(self._unsaved)
        if not items:
            return 0
        self._flushed_at = time.monotonic()
        saved, finished = [], set()
        for u in items:
            try:
                note = self.store.get_note(u.note_id)
                if not note or note["deleted"]:
                    self._let_go(u)                    # the meeting is gone: nothing to keep
                    saved.append(u)
                    continue
                written = bool(self.store.chunks_written(u.note_id, [u.stem]))
                if written and not self.store.settings().get("keep_audio", True):
                    self._let_go(u)
                    saved.append(u)
                    continue
                dest = audio_dir(u.note_id) / (u.stem + (".flac" if written else ".wait.flac"))
                samples, file = u.samples, u.file
                if samples is not None:
                    _save(dest, _float(samples))
                else:
                    _move_into(file, dest)             # from the temporary folder
                u.samples, u.file = None, dest         # memory freed; a job still to come reads it there
                saved.append(u)
                if not written:
                    finished.add(u.note_id)
            except Exception:  # noqa: BLE001 - still no room: tried again later
                continue
        with self._unsaved_lock:
            self._unsaved = [u for u in self._unsaved if not any(u is s for s in saved)]
            left = len(self._unsaved)
            in_memory = any(u.samples is not None for u in self._unsaved)
        said = [w for w in ((HELD_IN_MEMORY,) if not in_memory else ()) + (
            (UNSAVED_WARNING, HELD_SPILLED) if not left else ()) if w in self.warnings]
        if not left:
            for tail in list(self._kept_tails):        # their audio is in chunks on disk now
                try:
                    tail.unlink(missing_ok=True)
                    self._kept_tails.discard(tail)
                except OSError:
                    pass
        if said:
            for w in said:                             # all of it (or all in memory) is on disk now
                if w in self.warnings:
                    self.warnings.remove(w)
            self._changed()
        recording = self._state.note_id if self._state.recording else ""
        for note_id in finished - {recording}:
            if note_id not in self._finishing and not self.unsaved(note_id, waiting_only=True):
                self.finish_later(note_id)             # its audio waits on disk now: written down
        return left

    def _changed(self) -> None:
        if self._on_warning:
            try:
                self._on_warning()
            except Exception:  # noqa: BLE001
                pass

    # capture loop --------------------------------------------------------------
    def _collect(self) -> None:
        for src in self._sources:
            down = self._down.get(src.name)
            if down is not None:                               # being started again
                self._state.levels[src.name] = 0.0
                if down.get("back") is None:
                    continue                                   # not open yet: left alone
                try:                                           # open again: is there sound?
                    new = src.pull()
                except Exception:  # noqa: BLE001
                    new = np.zeros(0, dtype=np.float32)
                if len(new):                                   # held until _supervise lines it up
                    down.setdefault("held", []).append(new)
                continue
            try:
                new = src.pull()
            except Exception:
                new = np.zeros(0, dtype=np.float32)
            drift = self._drift.get(src.name)
            if len(new):
                self._last_heard[src.name] = time.monotonic()
                if drift is not None:
                    new = self._keep_on_clock(src, drift, new)
                self._buffers[src.name] = np.concatenate([self._buffers[src.name], new])
                if self.live is not None:              # live words: where this audio ends on the meeting's clock
                    self._live("feed", build=lambda: (src.name, new, self._state.offset_s
                                                      + (self._consumed + self._end(src.name)) / RATE))
                self._state.levels[src.name] = audioproc.level(new[-int(RATE * 0.25):])
                if src.name == "mic":
                    self._watch_for_zeros(new)
            else:
                self._state.levels[src.name] = self._state.levels.get(src.name, 0.0) * 0.6
            if drift is not None and self._origin:
                now = time.monotonic()
                drift.note((self._consumed + self._end(src.name)) / RATE - (now - self._origin), now)

    @staticmethod
    def _keep_on_clock(src: Source, drift: "_Drift", new: np.ndarray) -> np.ndarray:
        """`new` played a touch faster or slower when this source's clock has
        run off the computer's (_Drift). Never raises: the audio as it came,
        when anything goes wrong."""
        try:
            fixed, k = drift.fix(new)
            if k:
                try:
                    src.clock_fix = getattr(src, "clock_fix", 0) + k     # computer sound: counted as heard
                except Exception:  # noqa: BLE001
                    pass
            return fixed
        except Exception:  # noqa: BLE001
            return new

    def _watch_for_zeros(self, new: np.ndarray) -> None:
        """A microphone sending exact zeros for SILENT_MIC_S (muted, or its
        permission taken away) is said; the warning goes when sound comes."""
        now = time.monotonic()
        if not np.any(new):
            if self._mic_zero_since is None:
                self._mic_zero_since = now
            elif now - self._mic_zero_since >= SILENT_MIC_S and MIC_SILENT not in self.warnings:
                self._warn(MIC_SILENT)
            return
        self._mic_zero_since = None
        if MIC_SILENT in self.warnings:
            self.warnings.remove(MIC_SILENT)
            self._changed()

    def _available(self) -> int:
        """Samples every source has. A source that has stalled (a device that
        vanished) must not hold the others back for ever."""
        lengths = [self._end(n) for n in self._buffers]
        if not lengths:
            return 0
        longest = max(lengths)
        live = [n for n in lengths if longest - n < RATE * 5]
        return min(live)

    def _end(self, name: str) -> int:
        """Where a source's audio ends, in samples from `_consumed`."""
        return self._lead.get(name, 0) + len(self._buffers.get(name, ()))

    def _start_s(self, name: str) -> float:
        """Where a source's buffer begins on the note's timeline, in seconds."""
        return self._state.offset_s + (self._consumed + self._lead.get(name, 0)) / RATE

    def _on_timeline(self, name: str, length: int) -> np.ndarray:
        """The first `length` samples from `_consumed` of one source, with
        silence where it has none (it was cut later than that, or has not
        given that much yet)."""
        out = np.zeros(length, dtype=np.float32)
        buf, lead = self._buffers[name], self._lead.get(name, 0)
        a, b = max(0, -lead), min(len(buf), length - lead)
        if b > a:
            out[a + lead:b + lead] = buf[a:b]
        return out

    def _warn(self, text: str, drop: str = "") -> None:
        if drop in self.warnings:
            self.warnings.remove(drop)
        if text not in self.warnings:
            self.warnings.append(text)
        if self._on_warning:
            try:
                self._on_warning()
            except Exception:  # noqa: BLE001
                pass

    def _supervise(self) -> None:
        """Each source that died (its helper exited, or nothing for STALL_S)
        is started again on a thread of its own, waiting longer after each
        failed try. It is back when it gives sound again, not merely when it
        opens. The person is told only if it is still gone after
        LOST_NOTICE_S; one back sooner is not mentioned. When it is back, its
        audio carries on after the gap, in step with the others."""
        now = time.monotonic()
        for src in self._sources:
            name = src.name
            label = _LABEL.get(name, name.capitalize())
            lost = f"{label} lost. Trying to reconnect."
            down = self._down.get(name)
            if down is None:
                try:
                    reason = src.dead()
                except Exception:  # noqa: BLE001
                    reason = ""
                if not reason and now - self._last_heard.get(name, now) > STALL_S:
                    reason = "no sound"
                if not reason:
                    continue
                down = self._down[name] = {"tries": 0, "next_at": now, "busy": False, "back": None,
                                           "since": now, "told": False}
            # Open again but with no sound yet still counts as gone.
            if not down["told"] and not down.get("held") and now - down["since"] >= LOST_NOTICE_S:
                down["told"] = True
                self._warn(lost)
            if down["back"] is not None and not down.get("held"):
                # Open again, but no sound yet. A source that opens and stays
                # silent is not back: after STALL_S it is tried again, and the
                # person is told as for any other source that is gone.
                if now - down["back_at"] > STALL_S:
                    down["back"] = None
                    down["tries"] += 1
                    down["next_at"] = now + RESTART_AFTER_S[min(down["tries"], len(RESTART_AFTER_S)) - 1]
                    down["busy"] = False
                    try:
                        src.stop()
                    except Exception:  # noqa: BLE001
                        pass
                continue
            if down["back"] is not None:                     # sound again: carry on after the gap
                held = np.concatenate(down["held"])
                buf = self._buffers.get(name, np.zeros(0, dtype=np.float32))
                self._lead.setdefault(name, 0)
                others = [self._end(n) for n in self._buffers if n != name and n not in self._down]
                target = max(others) if others else \
                    int((now - (self._origin or self._state.started)) * RATE) - self._consumed
                gap = target - len(held) - self._end(name)   # the held sound ends now, as the others do
                if not others and gap > MAX_GAP_S * RATE:
                    # Nothing to line up with and a gap longer than any lost
                    # device leaves: the computer slept (Windows counts that
                    # time). Silence up to MAX_GAP_S, and the meeting says so.
                    self._warn(ASLEEP.format(gap=clock_text(gap / RATE)))
                    gap = int(MAX_GAP_S * RATE)
                self._buffers[name] = np.concatenate(
                    [buf, np.zeros(max(0, gap), dtype=np.float32), held])
                note = down["back"]
                del self._down[name]
                self._last_heard[name] = now
                self._drift[name] = _Drift(now)          # its clock afresh: it may be another device now
                try:
                    src.clock_fix = 0
                except Exception:  # noqa: BLE001
                    pass
                if down.get("warning") in self.warnings:   # it failed to open at the start
                    self.warnings.remove(down["warning"])
                if down["told"] or note:                     # a quick silent reconnect says nothing
                    self._warn(f"{label} back: {note}." if note else f"{label} back after a short gap.",
                               drop=lost)
                continue
            if down["busy"] or now < down["next_at"]:
                continue
            down["busy"] = True
            threading.Thread(target=self._restart, args=(src, down, self._session_id), daemon=True,
                             name=f"natter-restart-{name}").start()

    def devices_changed(self) -> None:
        """The computer's list of microphones changed (one plugged in, one
        taken away): a source that is down is tried again at once, not when
        its wait is over. Never raises."""
        now = time.monotonic()
        for down in list(self._down.values()):
            try:
                if not down.get("busy") and down.get("back") is None:
                    down["next_at"] = min(down.get("next_at", now), now)
            except Exception:  # noqa: BLE001
                pass

    def _restart(self, src: Source, down: dict, session_id: str = "") -> None:
        try:
            note = src.restart() or ""
        except Exception:  # noqa: BLE001 - not there yet: tried again in a while
            down["tries"] += 1
            down["next_at"] = time.monotonic() + RESTART_AFTER_S[min(down["tries"], len(RESTART_AFTER_S)) - 1]
            down["busy"] = False
            return
        if self._stop.is_set() or not self._state.recording or self._session_id != session_id \
                or src not in self._sources:
            try:
                src.stop()                                   # the meeting ended meanwhile
            except Exception:  # noqa: BLE001
                pass
            return
        down["back_at"] = time.monotonic()
        down["back"] = note

    def _run(self) -> None:
        failed = 0
        while not self._stop.wait(_TICK_S):
            try:
                self._tick()
                failed = 0
            except Exception:  # noqa: BLE001 - one bad moment never ends the recording
                failed += 1
                if failed == _TROUBLE_TICKS:           # but one that stays is said, not hidden
                    self._warn(RECORDING_TROUBLE)

    def _tick(self) -> None:
        self._collect()
        try:
            self._supervise()
        except Exception:  # noqa: BLE001 - a source that cannot be started again never stops the cutting
            pass
        if self._unsaved and time.monotonic() - self._flushed_at >= TAIL_EVERY_S:
            self.flush_unsaved()                       # room on the disk again?
        if self._available() >= CHUNK_MAX_S * RATE:
            span = int(CHUNK_MAX_S * RATE)
            mix = sum(self._on_timeline(name, span) for name in self._buffers)
            self._cut(audioproc.quiet_cut(mix, CHUNK_MIN_S, CHUNK_MAX_S))
        elif time.monotonic() - self._tail_at >= TAIL_EVERY_S:
            self._save_tail()

    def _save_tail(self) -> None:
        """The audio heard since the last chunk, saved as it stands (one
        ".tail" file a source). Waffler closing before the next chunk
        leaves it to be written down on the next start. Never raises.
        Each source on its own: one whose tail another program has open
        (Windows will not let it be saved over) keeps the tail it saved
        last, and the other sources' tails are saved all the same."""
        self._tail_at = time.monotonic()
        saved: set[Path] = set()
        try:
            folder = audio_dir(self._state.note_id)
        except Exception:  # noqa: BLE001 - the next chunk saves it all the same
            return
        for name, buf in list(self._buffers.items()):
            # Named as the source's next chunk will be: where its buffer begins.
            path = folder / (chunk_name(self._state.session_n, self._start_s(name), name) + ".tail")
            try:
                if len(buf) < RATE or (audioproc.voiced_seconds(buf) < 0.3 and audioproc.can_judge(buf)):
                    continue
                _save(path, buf)
                saved.add(path)
            except Exception:  # noqa: BLE001 - held open (Windows)
                if _take_over(path) or path in self._tails:
                    saved.add(path)
        # The tails saved before, under an older start (a chunk was cut since,
        # so their audio is in it): removed now that the new ones are on disk,
        # with any .tmp a held one left; one held open (Windows) is tried
        # again later (_retry_stale_tails).
        self._stale_tails |= self._tails - saved
        self._stale_tails -= saved                     # a tail saved just now is never one to remove
        self._tails = saved
        self._retry_stale_tails()

    def _drop_tails(self) -> None:
        """The saved tails are in a chunk now. One that cannot be deleted yet
        (held open on Windows) is tried again later, not forgotten."""
        self._stale_tails |= self._tails
        self._tails = set()
        self._retry_stale_tails()

    def _retry_stale_tails(self) -> None:
        """Tails whose audio is in a chunk now go, with the .tmp a held one
        left behind (written, then not allowed over it)."""
        for old in list(self._stale_tails):
            left = False
            for path in (old, old.with_name(old.name + ".tmp")):
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    left = True
            if not left:
                self._stale_tails.discard(old)

    def _cut(self, n: int, own_pause: bool | None = None) -> None:
        """Cut the first `n` samples (from `_consumed`) off as a chunk: saved
        to disk here, on the recording's own thread, and only then given to
        the transcriber as a job naming its files. Saving never waits for
        transcription. The buffers lose the chunk only once it is saved or
        held in memory (a full disk), so nothing goes missing between the two.

        With more than one source, one that is speaking at `n` is cut at a
        pause of its own within SPLIT_S (`own_pause`; by default not once the
        recording is stopping, where the last chunk takes everything), so no
        word is split between two of its chunks; its part of the chunk begins
        and ends where its own cuts are. A source behind the others is filled
        with silence to `n`."""
        if own_pause is None:
            own_pause = not self._stop.is_set()
        audio, starts, take = {}, {}, {}
        names = list(self._buffers)
        for name in names:
            buf, lead = self._buffers[name], self._lead.get(name, 0)
            cut = n - lead                                 # in this source's buffer
            if own_pause and len(names) > 1 and name not in self._down:
                lo = max(int(_OWN_MIN_S * RATE), cut - int(SPLIT_S * RATE))
                hi = min(len(buf), cut + int(SPLIT_S * RATE))
                if lo <= cut <= hi:
                    cut = _own_pause(buf, cut, lo, hi)
            cut = max(0, cut)
            part = buf[:cut]
            if len(part) < cut:
                part = np.pad(part, (0, cut - len(part)))
            starts[name] = self._start_s(name)
            take[name] = cut
            if cut:
                audio[name] = part
        start_s = self._state.offset_s + self._consumed / RATE
        self._live("cut", build=lambda: ({name: starts[name] + take[name] / RATE for name in names}, start_s + n / RATE))
        files, unsaved = save_chunks(self._state.note_id, self._state.session_n, starts, audio)
        for name in names:
            self._buffers[name] = self._buffers[name][take[name]:]
            self._lead[name] = self._lead.get(name, 0) + take[name] - n
        self._consumed += n
        if unsaved:
            # The tails on disk hold some of what could not be saved: kept
            # until it is (a crash meanwhile recovers them as chunks).
            self._kept_tails |= self._tails
            self._tails = set()
            if UNSAVED_WARNING not in self.warnings:
                self._warn(UNSAVED_WARNING)
        if self._state.recording and not self._stop.is_set():
            # What is left over, saved at once; the old tails, in the chunk
            # now, go only after it (a crash between the two loses nothing).
            self._save_tail()
        else:
            self._drop_tails()
        if not files and not unsaved:
            return                                     # nothing but silence
        self._queue(_Job(self._state.note_id, self._state.session_n, start_s, files, unsaved, starts))

    def _queue(self, job: _Job) -> None:
        """A chunk for the transcriber. Its audio held in memory (it could not
        be saved) is also kept for flush_unsaved, so a failed transcription
        never drops it."""
        self._hold(job.note_id, job.session_n, {n: job.start_of(n) for n in job.audio}, job.audio)
        # The job keeps the held audio itself, not a copy of it: in memory
        # once, as 16-bit samples, and it follows the audio to the temporary
        # folder or to its meeting.
        with self._unsaved_lock:
            for name in list(job.audio):
                stem = chunk_name(job.session_n, job.start_of(name), name)
                u = next((h for h in self._unsaved if h.note_id == job.note_id and h.stem == stem), None)
                if u is not None:
                    job.audio[name] = u
        with self._pending_lock:
            self._pending += 1
        self._jobs.put(job)

    # transcription worker ------------------------------------------------------
    def _work(self) -> None:
        while True:
            try:
                job = self._jobs.get(timeout=TAIL_EVERY_S)
            except queue.Empty:
                # Nothing to write down: audio held in memory (a full disk)
                # is saved if there is room now, and a recording's end the
                # database refused is put right.
                if self._unsaved:
                    self.flush_unsaved()
                for note_id in list(self._end_later):
                    if self._end_now(note_id, tries=1) and note_id not in self._finishing:
                        self.finish_later(note_id)
                continue
            if job is _CLOSE:
                return
            if isinstance(job, tuple):               # ("done", note_id)
                note_id = job[1]
                try:
                    if waiting_files(note_id):
                        # Chunks that waited for the recording to end (Waffler
                        # Plus): written down now, in parts, on a thread of their
                        # own so the next recording's chunks are never held up.
                        threading.Thread(target=self._finish, args=(note_id, True), daemon=True,
                                         name="natter-parts").start()
                    else:
                        self._finish(note_id, False)
                except Exception:  # noqa: BLE001 - this thread must never end: every later chunk needs it
                    self._finishing.discard(note_id)
                continue
            try:
                self._transcribe_job(job)
            except Exception:  # noqa: BLE001 - its file keeps waiting: written down when the meeting ends
                pass
            finally:
                with self._pending_lock:
                    self._pending -= 1

    def _end_now(self, note_id: str, tries: int = 3) -> bool:
        """End a recording whose end the database refused at stop (_end_later).
        True when there is nothing left to end."""
        end = self._end_later.get(note_id)
        if end is None:
            return True
        for attempt in range(tries):
            try:
                self.store.end_session(end[0], note_id, end[1])
                self.store.update_note(note_id, status="processing")
                self._end_later.pop(note_id, None)
                return True
            except Exception:  # noqa: BLE001 - still refused: tried again when the worker is idle
                if attempt + 1 < tries:
                    time.sleep(1.0)
        return False

    def _finish(self, note_id: str, waiting: bool) -> None:
        """A note's last chunk is stored. With chunks still waiting, they are
        written down first; if that fails the note says why, keeps its audio
        and gets no notes from a transcript known to be incomplete. Audio
        still held in memory because it could not be saved counts as
        waiting: the note says so and waits for it (flush_unsaved)."""
        ok = True
        try:
            self._end_now(note_id)
            if self.unsaved(note_id):
                self.flush_unsaved()
            waiting = waiting or bool(waiting_files(note_id))
            if waiting:
                try:
                    with self._parts_lock:
                        finish_waiting(self.store, note_id, backend=self._backend,
                                       progress=self.say_part(note_id))
                except Exception as e:  # noqa: BLE001
                    ok = False
                    if self._on_stuck:                    # booked before it is said to be over: never one without the other
                        try:
                            self._on_stuck(note_id)       # tried again by itself, later
                        except Exception:  # noqa: BLE001
                            pass
                    self._say(note_id, failure_text(e))
                finally:
                    self.progress.pop(note_id, None)
            if ok and self.unsaved(note_id, waiting_only=True):
                ok = False                                # its words are not all in: no notes yet
                self._say(note_id, UNSAVED)
        finally:
            self._finishing.discard(note_id)
        if ok and self._on_idle:
            try:
                self._on_idle(note_id)
            except Exception:
                pass

    def _say(self, note_id: str, error: str) -> None:
        """A meeting that could not be finished: ready, with the reason."""
        try:
            self.store.update_note(note_id, status="ready", touch=False, error=error)
        except Exception:  # noqa: BLE001 - the database refused: the next start recovers it
            pass

    def _transcribe_job(self, job: _Job) -> None:
        """Write down one chunk from its files. A chunk written down stops
        waiting (_written); one that fails keeps waiting on disk, and is
        tried again when the recording ends and after that (finish_waiting)."""
        settings = self.store.settings()
        keep = settings.get("keep_audio", True)
        if uses_plus():
            # Waffler Plus takes a meeting in parts, when it has ended: the
            # chunk waits on disk under a name that says so (finish_waiting).
            # Any held in memory (a full disk) get a file as soon as there
            # is room (flush_unsaved), never dropped.
            if job.audio:
                self._hold(job.note_id, job.session_n, {n: job.start_of(n) for n in job.audio}, job.audio)
                self.flush_unsaved()
            return
        if time.monotonic() < self._live_rest_until:
            # The service failed a moment ago (down, busy, refusing the key):
            # this chunk waits on disk with the others, and they are written
            # down together when the meeting ends (finish_waiting), instead
            # of each going through every try while the meeting goes on.
            if job.audio:
                self._hold(job.note_id, job.session_n, {n: job.start_of(n) for n in job.audio}, job.audio)
            return
        per_source: dict[str, list[dict]] = {}
        heard: dict[str, np.ndarray] = {}
        done: list[str] = []                         # chunks whose lines are stored here
        failed: TranscribeError | None = None
        held = {n: chunk_name(job.session_n, job.start_of(n), n) for n in job.audio if n not in job.files}
        stored = self.store.chunks_written(job.note_id, [_stem(p) for p in job.files.values()]
                                           + list(held.values()))
        for name, path in list(job.files.items()):
            if _stem(path) in stored:               # its lines are stored already: never twice
                if path.exists():
                    _written(path, keep)
                job.files.pop(name)
        held = {n: stem for n, stem in held.items() if stem not in stored}
        if not job.files and not held:
            return
        sources = list(job.files.items()) + [(n, None) for n in held]
        for name, path in sources:
            try:
                audio = audioproc.read_audio(path) if path is not None else _held_audio(job.audio[name])
            except Exception:  # noqa: BLE001 - gone already (the note was deleted, say)
                continue
            heard[name] = audio
            try:
                segs = transcribe(audio, settings, backend=self._backend)
            except TranscribeError as e:
                failed = e                            # a file keeps waiting; audio in memory stays held
                if path is None:
                    self._hold(job.note_id, job.session_n, {name: job.start_of(name)}, {name: job.audio[name]})
                if e.kind in _SERVICE_KINDS:
                    self._live_rest_until = time.monotonic() + LIVE_REST_S
                continue
            done.append(_stem(path) if path is not None else held[name])
            begins = job.start_of(name)              # each source's part, where it was cut
            per_source[name] = [{"start_s": begins + s["start_s"],
                                 "end_s": begins + s["end_s"], "text": s["text"],
                                 "source": name, "session_n": job.session_n,
                                 "logprob": s.get("logprob", 0.0)} for s in segs]
        if "mic" in per_source:
            per_source["mic"] = drop_echo(per_source["mic"], per_source.get("system", []),
                                          heard.get("system"), job.start_of("system"))
        speakers.label_chunk(self.store, job.note_id, per_source,         # who said each line
                             {n: [(job.start_of(n), a)] for n, a in heard.items()}, settings)
        self.store.add_chunk_lines(job.note_id, [s for segs in per_source.values() for s in segs], done)
        if self.live is not None:                      # live words give way to these lines
            def ends():
                stems = {n: _stem(p) for n, p in job.files.items()} | held
                return ({n: job.start_of(n) + len(a) / RATE for n, a in heard.items() if stems.get(n) in done},)
            self._live("written", build=ends)
        for name, path in job.files.items():
            if _stem(path) in done and path.exists():
                _written(path, keep)
        if held:
            self.flush_unsaved()                      # written down: kept as a plain chunk, or dropped
        if failed is not None:
            # Nothing set up to write it down is a state, not a failure: the
            # audio is kept and the page says what to do (SPEECH_NEEDS_SETUP).
            why = SPEECH_NEEDS_SETUP if failed.kind in ("no_key", "no_local") else str(failed)
            self.store.update_note(job.note_id, touch=False, error=why)


def _held_audio(value) -> np.ndarray:
    """A job's audio that was not saved: held (in memory, in the temporary
    folder, or with its meeting by now), or the samples themselves."""
    if isinstance(value, _Unsaved):
        return value.audio()
    return _float(value)


def failure_text(e: Exception) -> str:
    """What a note says when writing it down failed. Nothing set up to write
    it down is a state, not a failure: the audio is kept and the page says
    what to do (SPEECH_NEEDS_SETUP)."""
    if isinstance(e, TranscribeError):
        return SPEECH_NEEDS_SETUP if e.kind in ("no_key", "no_local") else str(e)
    if _is_db_error(e):
        return "Couldn't finish this meeting: " + db_trouble(e) + " The audio is kept."
    return f"Transcription failed ({type(e).__name__})."


def _is_db_error(e: Exception) -> bool:
    import sqlite3
    return isinstance(e, sqlite3.Error)


def db_trouble(e: Exception) -> str:
    """What went wrong with the meetings database, in plain words."""
    text = str(e).lower()
    if "locked" in text or "busy" in text:
        return "Waffler's meetings database is busy. Try again in a moment."
    if "full" in text or "space" in text:
        return "the disk is full."
    if "malformed" in text or "not a database" in text or "corrupt" in text:
        return "Waffler's meetings database is damaged."
    if "readonly" in text or "read-only" in text or "permission" in text:
        return "Waffler's meetings folder can't be written to."
    return f"Waffler's meetings database couldn't be used ({type(e).__name__})."


# A chunk of a note's audio: s<recording>_<start, ms>_<source>.flac. One that
# has not been written down yet ends ".wait.flac": the name is the only record
# of it, so it survives Waffler closing.
_CHUNK = re.compile(r"s(\d+)_(\d+)_(\w+?)(\.wait)?\.flac$")
WAITING = "This meeting's audio is saved and has not been written down yet."


def waiting_files(note_id: str) -> list[Path]:
    """The chunks of a note still to be written down, in order. Never raises:
    a note whose folder cannot even be made (a full disk) has none on disk."""
    try:
        return sorted(audio_dir(note_id).glob("s*_*.wait.flac"))
    except (OSError, ValueError):
        return []


def _written(path: Path, keep: bool) -> None:
    """A waiting chunk has been written down: it is an ordinary chunk now,
    or gone when the audio is not kept."""
    if keep:
        path.replace(path.with_name(path.name[:-len(".wait.flac")] + ".flac"))
    else:
        path.unlink(missing_ok=True)


def _stem(path: Path) -> str:
    """A chunk file's name without ".wait.flac" or ".flac" (chunk_name)."""
    name = path.name
    for end in (".wait.flac", ".flac"):
        if name.endswith(end):
            return name[:-len(end)]
    return name


def settle_written(store, note_id: str, keep: bool) -> int:
    """Waiting chunks whose lines are already stored (Waffler closed between
    storing them and marking the file) are marked written down now, not
    sent again. Returns how many."""
    files = waiting_files(note_id)
    done = store.chunks_written(note_id, [_stem(f) for f in files])
    n = 0
    for f in files:
        if _stem(f) in done and f.exists():
            _written(f, keep)
            n += 1
    return n


def _parts(files: list[Path], span_s: float) -> list[tuple[int, float, dict]]:
    """Chunks as the parts they are written down in, in the meeting's order:
    [(recording number, where the part begins on the note's clock, {source:
    [(start, file)]})]. A part is the chunks of one recording that begin
    within `span_s`, less a chunk's length, of its first: its audio is never
    longer than `span_s`. With `span_s` 0 a part is one chunk: each source's
    part of it, which begins within PAIR_S of the other's when a source was
    cut at a pause of its own."""
    chunks = []
    for f in files:
        m = _CHUNK.match(f.name)
        if m:
            chunks.append((int(m.group(1)), int(m.group(2)) / 1000, m.group(3), f))
    chunks.sort(key=lambda c: (c[0], c[1]))
    # A chunk's sources first, together: one source's part of it begins
    # within PAIR_S of the other's when it was cut at a pause of its own, and
    # the two never go to different parts (its echo is checked against it).
    groups: list[tuple[int, float, dict]] = []
    for session_n, start_s, source, f in chunks:
        if groups and groups[-1][0] == session_n and start_s - groups[-1][1] <= PAIR_S \
                and source not in groups[-1][2]:
            groups[-1][2][source] = (start_s, f)
        else:
            groups.append((session_n, start_s, {source: (start_s, f)}))
    reach = max(0.0, span_s - CHUNK_MAX_S)
    parts: list[tuple[int, float, dict]] = []
    for session_n, start_s, members in groups:
        if not parts or parts[-1][0] != session_n or start_s - parts[-1][1] > reach:
            parts.append((session_n, start_s, {}))
        for source, piece in members.items():
            parts[-1][2].setdefault(source, []).append(piece)
    return parts


# A little silence is left round each kept chunk when a part is packed, so a
# word at its edge is not cut and the model has a breath to start from.
PACK_GAP_S = 0.5


def _packed(chunks: list[tuple[float, Path]], start_s: float):
    """One source's kept chunks as one stretch of audio to send, with only the
    chunks that have voice in it (the others were never kept) and at most
    PACK_GAP_S of silence between them, never more than there really was.
    Returns (audio, spans): spans is [(where the chunk is in the audio, where
    it was said, relative to `start_s`, its length)], all in seconds, for
    `unpacked`. The audio is never longer than the stretch it was said in."""
    spans: list[tuple[float, float, float]] = []
    pieces: list[np.ndarray] = []
    at = 0.0                                   # seconds packed so far
    prev_end = None                            # where the last chunk ended, said-clock
    for said, f in chunks:
        a = audioproc.read_audio(f)
        said -= start_s
        gap = 0.0 if prev_end is None else min(max(0.0, said - prev_end), PACK_GAP_S)
        if gap:
            pieces.append(np.zeros(int(round(gap * RATE)), dtype=np.float32))
            at += gap
        spans.append((at, said, len(a) / RATE))
        pieces.append(a)
        at += len(a) / RATE
        prev_end = said + len(a) / RATE
    return (np.concatenate(pieces) if pieces else np.zeros(0, dtype=np.float32)), spans


def finish_waiting(store, note_id: str, backend=None, progress=None) -> int:
    """Write down the chunks of a note that are still waiting, part by part,
    each part's times put back on the note's clock. Returns segments written.

    With Waffler Plus a part is up to PLUS_PART_S of the meeting, one request
    per source; without it (Plus has gone since) a part is one chunk, done the
    way the engine would have. A part that is written down stops waiting at
    once, so when one fails (TranscribeError, raised here) the parts before it
    are kept and only the rest is sent on the next try. `progress(i, n)` is
    called before part i of n.

    Plus failing on its own side (TranscribeError "plus_down") with another
    way there (a key, the model on this computer): Plus rests, and what is
    still waiting is written down that way, a chunk at a time, as it would
    have been without Plus. With no other way the error is raised and the
    audio keeps waiting, to try again."""
    with _FINISHING:          # one at a time: a retry, a rewrite and a recording's end never share a part
        return _finish_waiting(store, note_id, backend, progress)


# finish_waiting runs one at a time, whoever calls it (the recorder's worker,
# the retry loop, a rewrite), so two never take overlapping parts of a meeting.
_FINISHING = threading.RLock()


def _part_key(part) -> str:
    """A part as one name: its first chunk's (they are in order)."""
    return min(_stem(f) for chunks in part[2].values() for _, f in chunks)


# Ways a transcription fails that are about the service or the setup (it is
# down, busy, refuses the key, has no key or no model, Plus is out of reach):
# everything still waiting waits for the next try. Any other failure ("other":
# the service could not use this audio) may be the audio itself, so the rest
# of the meeting is written down past it.
_SERVICE_KINDS = frozenset({"network", "server", "rate", "auth", "no_key", "no_local", "plus", "plus_down"})


def _finish_waiting(store, note_id: str, backend, progress) -> int:
    settings = store.settings()
    keep = settings.get("keep_audio", True)
    total, done = 0, 0
    settle_written(store, note_id, keep)
    passed: dict[str, TranscribeError] = {}    # parts refused on this pass, and why: the rest go on without them
    refused: TranscribeError | None = None
    blank: set[str] = set()                    # chunks that came back with no words in a longer part

    def left() -> list:
        """What is still waiting, in parts. A blank one goes by itself, last:
        with others, their words would hide that it is blank again."""
        files = waiting_files(note_id)
        return _parts([f for f in files if _stem(f) not in blank], part_seconds(settings)) + \
            [p for f in files if _stem(f) in blank for p in _parts([f], 0)]
    while True:
        # Worked out again for each part: after a fault the rest go in chunks.
        parts = [p for p in left() if _part_key(p) not in passed]
        if not parts:
            break
        session_n, start_s, sources = parts[0]
        if progress is not None:
            progress(done + 1, done + len(parts))
        missed: set[str] = set()
        silent: dict[str, TranscribeError] = {}
        try:
            per_source = _write_part(sources, start_s, session_n, settings, backend, missed=missed,
                                     silent=silent, second=_part_key(parts[0]) in blank)
        except TranscribeError as e:
            if e.kind == "plus_down" and not part_seconds(settings):
                continue                       # Plus rests now: this part again, the other way
            if e.kind in _SERVICE_KINDS:
                raise
            refused = e                        # this audio, perhaps: the rest of the meeting first
            passed[_part_key(parts[0])] = e
            continue
        except Exception:
            if _set_aside_unreadable(store, note_id, sources):
                continue                       # the rest of the meeting goes on without it
            raise
        done += 1
        blank |= missed                            # not written down yet: they go once more
        if silent:                                 # one side blank, asked twice: set aside below, alone
            refused = next(iter(silent.values()))
            blank |= set(silent)
            passed.update(silent)
            missed |= set(silent)
        sources = {source: kept for source, chunks in sources.items()
                   if (kept := [(at, f) for at, f in chunks if _stem(f) not in missed])}
        if _part_key(parts[0]) in blank:           # its second try: a neighbour's line may have run into it
            per_source = {source: _not_yet_said(store, note_id, source, segs) for source, segs in per_source.items()}
        if "mic" in per_source:
            # The microphone's chunk may go without the other side's (it was
            # blank, or set aside): their lines of that time are stored then.
            per_source["mic"] = drop_echo(per_source["mic"], per_source.get("system")
                                          or _stored_near(store, note_id, "system", per_source["mic"]))
        speakers.label_chunk(store, note_id, per_source, _pieces(sources, per_source, settings), settings)
        total += len(store.add_chunk_lines(note_id, [s for segs in per_source.values() for s in segs],
                                           [_stem(f) for chunks in sources.values() for _, f in chunks]))
        for chunks in sources.values():
            for _, f in chunks:
                _written(f, keep)
    if refused is None:
        return total
    # The service refused some parts (or answered speech in them with no
    # words, asked twice). While it writes down the rest of the meeting (this
    # pass, or lines already stored), such a part is the audio's problem: set
    # aside with a line saying which stretch is missing, so the meeting is
    # finished, notes and all, from what is there; "Try again" sends just
    # that part again (retry_aside). A clear answer about the audio (no words
    # for speech, or the service's 4xx: it will not take it) is set aside at
    # once; it used to wait for three tries, minutes apart, with no notes. A
    # failure that says nothing about why waits for UNREADABLE_TRIES first,
    # as before (it may be the network). Every part refused is the
    # service's (a wrong model in Settings, say): nothing is set aside.
    works = done > 0 or bool(store.db.execute("SELECT 1 FROM segments WHERE note_id=? LIMIT 1",
                                              (note_id,)).fetchone())
    if works:
        for part in left():
            key = _part_key(part)
            why = passed.get(key)
            if why is None:
                continue
            if why.kind != "empty" and not 400 <= (why.status or 0) < 500:
                _refused_tries[(note_id, key)] = _refused_tries.get((note_id, key), 0) + 1
                if _refused_tries[(note_id, key)] < UNREADABLE_TRIES:
                    continue
            _set_aside(store, note_id, [(s, f) for chunks in part[2].values() for s, f in chunks], plain=True)
            _refused_tries.pop((note_id, key), None)
        if store.aside(note_id):
            store.update_note(note_id, touch=False, error=PART_SET_ASIDE)
    if waiting_files(note_id):
        raise refused
    return total


def _not_yet_said(store, note_id: str, source: str, segs: list[dict]) -> list[dict]:
    """These lines without those whose middle a stored line of the same side covers."""
    said = _stored_near(store, note_id, source, segs)
    return [s for s in segs
            if not any(o["start_s"] <= (s["start_s"] + s["end_s"]) / 2 <= o["end_s"] for o in said)]


def _stored_near(store, note_id: str, source: str, segs: list[dict]) -> list[dict]:
    """One side's stored lines around the time of these (drop_echo looks 3 s either side)."""
    if not segs:
        return []
    lo, hi = min(s["start_s"] for s in segs) - 3, max(s["end_s"] for s in segs) + 3
    return [{"start_s": r[0], "end_s": r[1], "text": r[2]} for r in store.db.execute(
        "SELECT start_s, end_s, text FROM segments WHERE note_id=? AND source=? "
        "AND start_s<=? AND end_s>=? ORDER BY start_s", (note_id, source, hi, lo))]


# What a meeting says while part of it is set aside (refused, or no words for
# speech): the rest is written down and its notes written; "Try again" (the
# page's button, Service.enhance) sends just that part again.
PART_SET_ASIDE = ("Part of this meeting couldn't be transcribed; its place is marked in the transcript. "
                  "Try again sends just that part again.")


def retry_aside(store, note_id: str) -> int:
    """The parts of a meeting set aside, made to wait again ("Try again"):
    the line saying each is missing goes (never brought back by sync), and
    its chunk waits to be written down, by finish_waiting next. Returns how
    many. Their audio is never touched."""
    from . import line_edits
    n = 0
    for name, line_id in store.aside(note_id):
        if line_id:
            line_edits.delete_lines(store, note_id, [line_id], silence=False)
        plain = audio_dir(note_id) / (name + ".flac")
        try:
            if plain.exists():
                plain.replace(plain.with_name(name + ".wait.flac"))
        except OSError:
            continue                               # held open (Windows): left set aside, tried next time
        store.unmark_aside(note_id, [name])
        n += 1
    return n


# A waiting chunk that cannot be read (a corrupt file) is tried this many
# times, then set aside so the rest of its meeting is written down. It is
# kept, renamed, in case it can be recovered. Counted while Waffler runs.
# A chunk the service refuses this many times while it writes down the rest
# of the meeting is set aside the same way, as a plain chunk (it can be read).
UNREADABLE_TRIES = 3
UNREADABLE = ".unreadable"
_unreadable_tries: dict[str, int] = {}
_refused_tries: dict[tuple[str, str], int] = {}


def clock_text(seconds: float) -> str:
    """4:05 or 1:02:03, as a meeting's times are shown."""
    s = int(max(0, seconds))
    h, m, sec = s // 3600, s // 60 % 60, s % 60
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"


def _set_aside_unreadable(store, note_id: str, sources: dict) -> bool:
    """A part could not be written down for some reason other than the
    transcriber. Each of its chunks that cannot be read counts a try; one
    tried UNREADABLE_TRIES times is set aside: renamed (not deleted), and
    the transcript says plainly which stretch is missing. True when one was
    set aside, so the meeting carries on without it."""
    bad = []
    for chunks in sources.values():
        for start, f in chunks:
            try:
                audioproc.read_audio(f)
                continue
            except Exception:  # noqa: BLE001
                if not f.exists():
                    continue                       # gone (the note was deleted, say): not this
            key = str(f)
            _unreadable_tries[key] = _unreadable_tries.get(key, 0) + 1
            if _unreadable_tries[key] >= UNREADABLE_TRIES:
                bad.append((start, f))
    if not bad:
        return False
    for _, f in bad:
        _unreadable_tries.pop(str(f), None)
    return _set_aside(store, note_id, bad, plain=False)


def _set_aside(store, note_id: str, chunks: list, plain: bool) -> bool:
    """Chunks that cannot be written down, set aside so the rest of the
    meeting is: each gets a line saying which stretch is missing, stored
    with the record that it is written down, and stops waiting: renamed
    ".unreadable" (a file that cannot be read), or a plain chunk (`plain`:
    one the service refused), kept for "Transcribe again" and recorded as
    set aside, so "Try again" sends just it again (retry_aside). False when
    one could not be renamed (tried again later)."""
    note = store.get_note(note_id) or {}
    starts: dict[str, list[float]] = {}               # each source's chunks (a source is cut on its own)
    for g in audio_dir(note_id).glob("s*_*.flac"):
        if (m := _CHUNK.match(g.name)):
            starts.setdefault(m.group(3), []).append(int(m.group(2)) / 1000)
    for start, f in chunks:
        m = _CHUNK.match(f.name)
        session_n, source = int(m.group(1)), m.group(3)
        try:
            import soundfile as sf
            info = sf.info(str(f))
            end = start + info.frames / info.samplerate     # the chunk's own stretch
        except Exception:  # noqa: BLE001 - it cannot be read: up to its source's next chunk
            later = sorted(s for s in starts.get(source, []) if s > start)
            end = min(later[0] if later else max(note.get("duration_s") or 0.0, start + CHUNK_MAX_S),
                      start + CHUNK_MAX_S)
        line = {"start_s": start, "end_s": end, "source": source, "session_n": session_n,
                "text": f"{clock_text(start)} to {clock_text(end)} couldn't be transcribed."}
        try:
            f.replace(f.with_name(_stem(f) + (".flac" if plain else UNREADABLE)))
        except OSError:
            return False                           # still in the way: tried again later
        stored = store.add_chunk_lines(note_id, [line], [_stem(f)])
        if plain:
            store.mark_aside(note_id, _stem(f), stored[0]["id"] if stored else "")
    return True


def _pieces(sources: dict, per_source: dict, settings: dict) -> dict:
    """A part's audio, chunk by chunk on the note's clock, for telling its
    voices apart: read again only for a source whose voices are looked for."""
    out: dict = {}
    for source, chunks in sources.items():
        looked = settings.get(speakers.SPLIT_CALL, True) if source == "system" else \
            settings.get(speakers.SPLIT_ROOM, False) or settings.get(speakers.FIND_ROOM, True)
        if not per_source.get(source) or not looked:
            continue
        try:
            out[source] = [(start, audioproc.read_audio(f)) for start, f in chunks]
        except Exception:  # noqa: BLE001 - no voices for this part, the words all the same
            pass
    return out


def _write_part(sources: dict, start_s: float, session_n: int, settings: dict, backend,
                missed: set | None = None, second: bool = False, silent: dict | None = None) -> dict:
    """One part's sources written down, each line's times put back on the
    note's clock. Nothing is stored here. The names of chunks someone clearly
    speaks in that came back with no words, among others that have them, go
    in `missed`; `second`: this is such a chunk, asked for once more.

    One side of a call that comes back with no words (kind "empty") does not
    take the other side's with it: its chunks go in `silent`, {name: why}. Of
    several chunks, only those someone clearly speaks in: a listener's breaths
    add up over twelve minutes. No side with words: the error is raised."""
    empty: dict[str, TranscribeError] = {}
    per_source: dict[str, list[dict]] = {}
    packed = {source: _packed(chunks, start_s) for source, chunks in sources.items()}
    # Both sides of a call are the same minutes: Waffler Plus is told so, and
    # counts them once. The name says nothing of the meeting, and is the same
    # when a part that failed is sent again.
    stretch = None
    if len(packed) > 1:
        names = sorted(f"{f.parent.name}/{f.name}" for chunks in sources.values() for _, f in chunks)
        begin = min(said for _, spans in packed.values() for _, said, _ in spans)
        end = max(said + length for _, spans in packed.values() for _, said, length in spans)
        stretch = (hashlib.sha256("\n".join(names).encode()).hexdigest()[:32], end - begin)
    for source, (audio, spans) in packed.items():
        with one_stretch(*stretch) if stretch else contextlib.nullcontext():
            try:
                segs = transcribe(audio, settings, backend=backend, fall_back=False,
                                  **({"second": True} if second else {}))
            except TranscribeError as e:
                if e.kind != "empty" or silent is None or len(packed) < 2:
                    raise
                empty[source] = e
                continue
        if missed is not None:
            missed.update(_stem(sources[source][i][1]) for i in blank_pieces(segs, audio, spans))
        per_source[source] = [
            {"start_s": start_s + unpacked(s["start_s"], spans),
             "end_s": start_s + max(unpacked(s["end_s"], spans, end=True), unpacked(s["start_s"], spans)),
             "text": s["text"], "source": source, "session_n": session_n} for s in segs]
    if empty and not any(per_source.values()):
        raise next(iter(empty.values()))
    for source, why in empty.items():
        audio, spans = packed[source]
        for i in blank_pieces([], audio, spans) if len(spans) > 1 else [0]:
            silent[_stem(sources[source][i][1])] = why
    return per_source


def find_speakers_again(store, note_id: str) -> int:
    """The meeting's speakers found again from its kept microphone audio
    (speakers.find_again): the person's click, never by itself. One at a
    time with anything writing this meeting down (_FINISHING). Returns how
    many people the microphone holds (1: the owner alone). Raises
    FileNotFoundError when no microphone audio is kept."""
    with _FINISHING:
        chunks = []
        for f in sorted(audio_dir(note_id).glob("s*_*.flac")):
            m = _CHUNK.match(f.name)
            if m and m.group(3) == "mic" and not m.group(4):
                chunks.append((int(m.group(2)) / 1000, lambda f=f: audioproc.read_audio(f)))
        if not chunks:
            raise FileNotFoundError(note_id)
        return speakers.find_again(store, note_id, chunks)


def retranscribe(store, note_id: str, backend=None, progress=None) -> int:
    """Rebuild a note's transcript from its kept audio. Returns segments written.

    One at a time with anything else writing this meeting down (_FINISHING):
    "Transcribe again" clicked twice, or during a retry, never leaves a line
    twice. Without Waffler Plus every chunk is written down before any old
    line goes, so a failure leaves the old transcript as it was. Each chunk's
    new lines are stored with the record that it is written down
    (add_chunk_lines), so Waffler closing half way leaves the rest to be
    found and written down on the next start (Service._recover), in every
    recording of a resumed meeting, not only its last."""
    with _FINISHING:
        return _retranscribe(store, note_id, backend, progress)


def _retranscribe(store, note_id: str, backend, progress) -> int:
    files = sorted(audio_dir(note_id).glob("s*_*.flac"))
    if not files:
        return 0
    settings = store.settings()
    if part_seconds(settings):
        # Waffler Plus takes it in parts: every chunk waits again and is
        # written down part by part (finish_waiting). The old lines go first:
        # closing between the two leaves plain chunks with no lines, which
        # the next start finds and writes down (rewrites).
        store.replace_transcript(note_id, rewriting=True)   # the new lines replace the old on every device
        speakers.reset(store, note_id)
        for f in files:
            if not f.name.endswith(".wait.flac"):
                f.replace(f.with_name(f.name[:-len(".flac")] + ".wait.flac"))
        store.rewrite_done(note_id)                    # the .wait files say what is left from here
        total = finish_waiting(store, note_id, backend=backend, progress=progress)
        store.update_note(note_id, error=PART_SET_ASIDE if store.aside(note_id) else "")
        return total
    chunks: dict[tuple[int, float], dict[str, list[dict]]] = {}
    heard: dict[tuple[int, float], dict] = {}          # the files, read again to tell voices apart
    # A chunk's sources together (echo, voices), though a source cut at a
    # pause of its own begins a little apart from the other (_parts).
    for session_n, at, sources in _parts(files, 0):
        for source, pieces in sources.items():
            for start_s, f in pieces:
                segs = transcribe(audioproc.read_audio(f), settings, backend=backend)
                chunks.setdefault((session_n, at), {}).setdefault(source, []).extend(
                    {"start_s": start_s + s["start_s"], "end_s": start_s + s["end_s"], "text": s["text"],
                     "source": source, "session_n": session_n} for s in segs)
                heard.setdefault((session_n, at), {}).setdefault(source, []).append((start_s, f))
    store.replace_transcript(note_id, rewriting=True)  # the new lines replace the old on every device
    speakers.reset(store, note_id)                     # ... and the voices are told apart again
    total = 0
    for at, per_source in chunks.items():
        if "mic" in per_source and "system" in per_source:
            per_source["mic"] = drop_echo(per_source["mic"], per_source["system"])
        speakers.label_chunk(store, note_id, per_source, _pieces(heard.get(at, {}), per_source, settings),
                             settings)
        stems = [_stem(f) for pieces in heard.get(at, {}).values() for _, f in pieces]
        total += len(store.add_chunk_lines(note_id, [s for segs in per_source.values() for s in segs], stems))
    for f in waiting_files(note_id):                  # all of it is written down now
        _written(f, True)
    store.rewrite_done(note_id)
    store.update_note(note_id, error="")
    return total
