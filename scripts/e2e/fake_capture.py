"""A stand-in for the meeting's capture helpers, for the end-to-end check.

Speaks the same protocol as the real microphone helper (src/meeting_mic.py)
and the Mac computer-sound helper (mac/sysaudio): `ready <rate>` on stderr,
16-bit mono PCM on stdout, and it stops when its stdin closes. Instead of a
device it plays a WAV file, paced by the clock, from the point the meeting
has reached (a clock file the check writes), so a helper that is started
again carries on where the meeting is, as a real microphone would: what was
said while it was gone is lost.

    fake_capture.py WAV CONTROL_DIR NAME [RATE]

CONTROL_DIR holds `clock.json` ({"t0": epoch seconds, "speed": 1.0}) and the
faults the check asks for:
  drop-NAME    one-shot: the helper says "error device lost" and exits 3
  stall-NAME   the helper stays alive but sends nothing until the file goes
"""
from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

import numpy as np
import soundfile as sf


def main() -> int:
    wav, control, name = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
    rate = int(sys.argv[4]) if len(sys.argv) > 4 else 48000
    src, src_rate = sf.read(str(wav), dtype="int16")
    if src_rate != rate:
        n = int(len(src) * rate / src_rate)
        src = np.interp(np.arange(n) * (src_rate / rate), np.arange(len(src)), src).astype(np.int16)
    out = sys.stdout.buffer
    closed = threading.Event()

    def wait_for_app():
        try:
            sys.stdin.buffer.read()
        except (OSError, ValueError):
            pass
        closed.set()
    threading.Thread(target=wait_for_app, daemon=True).start()

    def clock():
        try:
            c = json.loads((control / "clock.json").read_text())
            return float(c["t0"]), float(c.get("speed", 1.0))
        except Exception:  # noqa: BLE001
            return time.time(), 1.0

    t0, speed = clock()
    pos = int(max(0.0, (time.time() - t0) * speed) * rate)
    sys.stderr.write(f"ready {rate}\n")
    sys.stderr.flush()
    rng = np.random.default_rng(len(name))
    while not closed.wait(0.02):
        drop = control / f"drop-{name}"
        if drop.exists():
            drop.unlink(missing_ok=True)
            sys.stderr.write("error device lost\n")
            sys.stderr.flush()
            return 3
        target = int(max(0.0, (time.time() - t0) * speed) * rate)
        if (control / f"stall-{name}").exists():
            pos = target                       # what is said meanwhile is never heard
            continue
        if target <= pos:
            continue
        block = src[pos:target]
        if len(block) < target - pos:          # after the end of the file: a quiet room
            noise = rng.integers(-3, 4, target - pos - len(block)).astype(np.int16)
            block = np.concatenate([block, noise])
        pos = target
        try:
            out.write(block.astype("<i2").tobytes())
            out.flush()
        except (BrokenPipeError, ValueError, OSError):
            return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
