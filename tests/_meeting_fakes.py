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
        self.given = 0.0 if self.starts > 1 else self.given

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
