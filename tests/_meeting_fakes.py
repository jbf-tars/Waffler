"""Fakes shared by the meeting reliability tests: audio sources that need no
device, transcribers and writers that need no network, and a clock."""
import sys
import threading
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from meetings import transcribe as mt  # noqa: E402
from meetings.recorder import Source  # noqa: E402

RATE = 16000
KEYS = ("GROQ_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "NATTER_CUSTOM_API_KEY")


def speech(seconds: float) -> np.ndarray:
    """Bursts of tone with gaps: counts as voice, and has quiet moments to cut at."""
    t = np.arange(int(seconds * RATE)) / RATE
    tone = 0.2 * np.sin(2 * np.pi * 220 * t)
    gate = (np.sin(2 * np.pi * 0.8 * t) > -0.3).astype(np.float32)
    return (tone * gate).astype(np.float32)


def isolate(monkeypatch):
    """No keys, no keychain, no Plus, meetings in the per-test data folder."""
    monkeypatch.setenv("NATTER_NO_KEYRING", "1")
    for name in KEYS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("WAFFLER_MEETINGS_HOME", raising=False)
    monkeypatch.delenv("NATTER_HOME", raising=False)
    monkeypatch.setattr(mt.keys, "_memory", {})
    monkeypatch.setattr(mt, "uses_plus", lambda: False)
    import meetings.recorder as rec
    monkeypatch.setattr(rec, "uses_plus", lambda: False)


class FastSource(Source):
    """Hands over `per_pull` seconds of speech each time it is asked: a long
    meeting in a few seconds. `stop_after` seconds of audio, then nothing
    (a device that went away), until it is started again."""

    def __init__(self, name="mic", per_pull=4.0, stop_after=None):
        self.name = name
        self.per_pull = per_pull
        self.stop_after = stop_after
        self.given = 0.0
        self.starts = 0
        self.problem = ""

    def start(self):
        self.starts += 1

    def stop(self):
        pass

    def pull(self):
        if self.stop_after is not None and self.given >= self.stop_after and self.starts < 2:
            return np.zeros(0, dtype=np.float32)
        self.given += self.per_pull
        return speech(self.per_pull)


def flaky_backend(fail_calls=(), block: threading.Event | None = None, text="Hello there."):
    """A transcriber: the calls numbered in `fail_calls` (1-based) fail as
    the network would, `block` (if given) holds every call until set."""
    calls = {"n": 0}

    class Down(Exception):
        pass

    def backend(audio, provider, model, language):
        if block is not None:
            block.wait(60)
        calls["n"] += 1
        if calls["n"] in fail_calls:
            e = Down("connection reset")
            e.status_code = 503
            raise e
        return [{"start": 0.5, "end": 2.0, "text": f"{text} {calls['n']}"}]
    backend.calls = calls
    return backend


class FakeClock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, s):
        self.t += s


def wait_for(pred, timeout=20.0, step=0.05):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(step)
    return bool(pred())


# ── long meetings in seconds: a clock that runs fast, and tones that say ────
# which second of the meeting they are (as scripts/soak_meetings.py does)

ME_HZ, THEM_HZ, STEP_HZ, CYCLE = 300.0, 2000.0, 12.5, 128
TONE_S = 0.65
SIDE_HZ = (ME_HZ + CYCLE * STEP_HZ + THEM_HZ) / 2


class VirtualClock:
    """time.monotonic() running `speed` times faster than the real one, for
    the recorder (monkeypatch recorder.time with it): a quarter of an hour
    of meeting in a few seconds, every step of the recorder's own timing
    (tails, stalls, the clock it keeps sources in step with) on its clock."""

    def __init__(self, speed: float = 60.0):
        self.speed = speed
        self.t0 = time.monotonic()
        self.base = 10_000.0

    def monotonic(self) -> float:
        return self.base + (time.monotonic() - self.t0) * self.speed

    def __getattr__(self, name):
        return getattr(time, name)


class StepClock:
    """The recorder's clock (monkeypatch recorder.time with it) that moves
    only when the test moves it: with recorder._TICK_S set out of reach and
    the test calling Recorder._tick itself (run_stepped), a meeting runs the
    same on every machine, whatever its timers or its load."""

    def __init__(self, t: float = 10_000.0):
        self.t = float(t)

    def monotonic(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds

    def __getattr__(self, name):
        return getattr(time, name)


def run_stepped(recorder, clock, seconds: float, tick: float = 0.2, step: float = 0.0,
                late: tuple | None = None, at=(), seed: int = 0) -> None:
    """The recording's own loop, run by the test: the clock moved one `tick`
    (rounded up to the timer's `step`; `late`: (most, chance of a 0.4 s
    stall), a busy computer's thread waking late), then Recorder._tick.
    `at`: [(seconds in, do)] done when the meeting reaches them."""
    import random
    rng = random.Random(seed)
    began = clock.t
    todo = sorted(at, key=lambda x: x[0])
    while clock.t < began + seconds:
        dt = tick
        if late:
            dt += rng.uniform(0.0, late[0]) + (0.4 if rng.random() < late[1] else 0.0)
        clock.advance(dt)
        if step:
            clock.t = -(-clock.t // step) * step
        while todo and clock.t - began >= todo[0][0]:
            todo.pop(0)[1]()
        recorder._tick()


def tone_stream(start: int, n: int, base: float, ppm: float = 0.0, phase_s: float = 0.0) -> np.ndarray:
    """Samples [start, start + n) of one side: second k is a TONE_S tone at
    a frequency that names k, then quiet. `ppm`: the device's clock that
    much fast. `phase_s`: the side's seconds begin this much later."""
    idx = np.arange(start, start + n, dtype=np.int64)
    t = idx / (RATE * (1.0 + ppm * 1e-6)) - phase_s
    k = np.floor(t).astype(np.int64)
    within = t - k
    freq = base + (k % CYCLE) * STEP_HZ
    on = (within < TONE_S) & (t >= 0)
    fade = np.clip(np.minimum(within, TONE_S - within) / 0.01, 0, 1)
    return (0.25 * np.sin(2 * np.pi * freq * within) * on * fade).astype(np.float32)


class ToneSide(Source):
    """A source playing tone_stream, paced by `clock` (a StepClock or a
    VirtualClock): what was said while it was closed is never heard, as
    with a device. `block`/`delay`: handed over as Windows does, in blocks
    of that many samples, each `delay(i)` seconds after it was made (a
    pipe, a timer step, a helper late for a moment)."""

    def __init__(self, name: str, clock, base: float, ppm: float = 0.0, phase_s: float = 0.0,
                 block: int = 0, delay=None):
        self.name, self.clock, self.base, self.ppm, self.phase_s = name, clock, base, ppm, phase_s
        self.block, self.delay = block, delay
        self.t0 = None
        self.pos = 0
        self.problem = ""
        self.drop_s = 0.0                # set to lose this much audio at once (a hiccup)
        self.given: list = []            # every block handed over, in order

    def _target(self) -> int:
        made = int((self.clock.monotonic() - self.t0) * RATE * (1.0 + self.ppm * 1e-6))
        if not self.block:
            return made
        # Whole blocks only, each once it was made and its delay has passed.
        rate = RATE * (1.0 + self.ppm * 1e-6)
        i = made // self.block
        while i > 0:
            ready = self.t0 + i * self.block / rate + (self.delay(i) if self.delay else 0.0)
            if ready <= self.clock.monotonic():
                break
            i -= 1
        return max(self.pos, i * self.block)

    def start(self):
        if self.t0 is None:
            self.t0 = self.clock.monotonic()
        self.pos = self._target()

    def stop(self):
        pass

    def pull(self):
        target = self._target()
        if self.drop_s:
            self.pos += int(self.drop_s * RATE)
            self.drop_s = 0.0
        n = max(0, target - self.pos)
        out = tone_stream(self.pos, n, self.base, self.ppm, self.phase_s)
        self.pos += n
        if len(out):
            self.given.append(out)
        return out


def decode_tones(audio: np.ndarray) -> list[dict]:
    """A transcriber's answer for tone audio: one line a tone, "me 017"."""
    w = int(RATE * 0.03)
    n = len(audio) // w
    if n == 0:
        return []
    rms = np.sqrt((audio[:n * w].reshape(n, w).astype(np.float64) ** 2).mean(axis=1))
    on = rms > 0.02
    out, i = [], 0
    while i < n:
        if not on[i]:
            i += 1
            continue
        j = i
        while j < n and on[j]:
            j += 1
        if j - i >= 8:                               # a burst of 0.24 s or more
            a, b = i * w, j * w
            seg = audio[a:b].astype(np.float64)
            spec = np.abs(np.fft.rfft(seg * np.hanning(len(seg)), 1 << 14))
            f = np.argmax(spec) * RATE / (1 << 14)
            side, base = ("them", THEM_HZ) if f >= SIDE_HZ else ("me", ME_HZ)
            k = int(round((f - base) / STEP_HZ)) % CYCLE
            out.append({"start": a / RATE, "end": b / RATE, "text": f"{side} {k:03d}",
                        "avg_logprob": -0.1, "no_speech_prob": 0.01})
        i = j
    return out


def tone_backend(audio, provider, model, language):
    return decode_tones(audio)


def seconds_heard(lines: list[dict], side: str, phase_s: float = 0.0) -> dict:
    """{second of the meeting: [where its line starts, ...]} for one side:
    which second a tone line is, from its number and where it sits."""
    out: dict = {}
    for ln in lines:
        if not ln["text"].startswith(side + " "):
            continue
        k = int(ln["text"].split()[1])
        guess = ln["start_s"] - phase_s
        j = int(round((guess - k) / CYCLE)) * CYCLE + k
        out.setdefault(j, []).append(ln["start_s"])
    return out
