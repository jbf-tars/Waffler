"""A long take is sent for text in parts while it is still being recorded.

The wait after the key comes up grew with the take: speech to text was asked
only then, for the whole recording, so two minutes took about 0.85 s and five
minutes 1.6 s before the clean-up even began (the dictation audit, December
2026, "Where the time goes"). Now (round two) a take that goes on past
``FIRST_CUT_S`` is cut at a pause into parts while the person is still
speaking, and each part goes for text as soon as it is cut. When the key comes
up only what was said since the last cut is left to send, so the wait stays
about what a short take's is.

Cutting a take used to lose words, and the rules here come from that history
(transcribe_whisper._split_audio_on_silence, v3.14.79):

  * A part is cut only at a real pause: ``PAUSE_S`` of quiet, well below the
    take's own speech and above its floor, found after at least
    ``FIRST_CUT_S`` (the first part) or ``PART_S`` (each after it) of audio.
    The cut is inside the pause, so no word is split; with no pause, nothing is
    cut and the take simply has a longer last part.
  * A part must hold ``MIN_PART_SPEECH_S`` of speech, so no part is mostly
    silence (Whisper writes stock phrases over silence).
  * Each part is heard exactly as a whole take is (the same lift, padding,
    providers and filters, transcribe_whisper.WhisperTranscriber.piece_hearer)
    and a part that comes back impossibly short for its speech, or that fails,
    ends the parts: at the key-up the whole take goes for text as before. So
    this can make a dictation faster, never worse than it was.
  * The whole take's own checks (the incomplete-transcript retry, the invented
    and echo checks) still run on the joined text at the end.

``PartsSession`` does the cutting and the sending; the transcriber joins the
parts with the last bit (transcribe_whisper ``parts_heard``). Nothing here
knows the recorder or the providers: it is handed a function that reads what
the take has recorded, and one that hears a part.
"""

from __future__ import annotations

import io
import queue
import threading
import time
import wave
import zlib
from typing import Callable, Optional

import numpy as np

# No part is cut before the take is this long: shorter takes are untouched.
FIRST_CUT_S = 30.0
# After the first, a part is cut at the first pause after this much audio.
PART_S = 45.0
# Quiet this long is a pause that may be cut.
PAUSE_S = 0.5
# A part must hold this much speech.
MIN_PART_SPEECH_S = 5.0
# How often the reader looks at what has been recorded.
READ_EVERY_S = 1.0
# At the key-up, how long a part still being heard is waited for.
FINISH_WAIT_S = 15.0
# The quiet that counts as a pause: under this share of the take's loud level
# and above three times its floor (30 ms windows).
_WINDOW_S = 0.03
_LOUD_SHARE = 0.03
_FLOOR_TIMES = 3.0


def to_wav(samples: np.ndarray, rate: int) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(np.asarray(samples, dtype=np.int16).tobytes())
    return buf.getvalue()


def find_pause(samples: np.ndarray, rate: int, after: int) -> Optional[int]:
    """Where to cut ``samples`` (16-bit) at a pause that starts at or after
    sample ``after``: a sample inside the first run of ``PAUSE_S`` quiet,
    ``PAUSE_S / 2`` into it, so both sides keep some of the silence. None when
    there is no such pause."""
    win = max(1, int(rate * _WINDOW_S))
    n = len(samples) // win
    if n < 3:
        return None
    blocks = samples[:n * win].astype(np.float32).reshape(n, win)
    rms = np.sqrt(np.mean(blocks * blocks, axis=1))
    floor = float(np.percentile(rms, 10))
    loud = float(np.percentile(rms, 90))
    quiet = rms < max(_FLOOR_TIMES * floor, _LOUD_SHARE * loud)
    need = max(1, int(round(PAUSE_S / _WINDOW_S)))
    run = 0
    for i in range(max(0, after // win), n):
        if quiet[i]:
            run += 1
            if run >= need:
                start = i - run + 1
                return (start + need // 2) * win
        else:
            run = 0
    return None


class PartsResult:
    """What the parts of one take came to, for the transcriber: the text of
    each part, its details, how many samples of the take they cover, and a
    check of the last part's samples (so the parts are only ever joined to
    the take they were cut from)."""

    def __init__(self, texts, infos, offset: int, check: int, last_len: int, rate: int):
        self.texts = list(texts)
        self.infos = list(infos)
        self.offset = int(offset)
        self.check = int(check)
        self.last_len = int(last_len)
        self.rate = int(rate)

    def matches(self, samples: np.ndarray) -> bool:
        """Do these parts belong to the take whose samples these are?"""
        if len(samples) < self.offset or self.last_len <= 0:
            return False
        last = np.asarray(samples[self.offset - self.last_len:self.offset], dtype=np.int16)
        return zlib.crc32(last.tobytes()) == self.check


class PartsSession:
    """One take's parts. ``read_chunks(start)`` returns ``(session, chunks)``
    for the take being recorded (src/audio.py take_chunks), or None once it is
    over. ``hear(wav)`` returns ``(text, info)`` for one part and raises when it
    cannot; ``info["suspect"]`` True means the part came back impossibly short.
    ``speech_seconds(wav)`` measures speech."""

    def __init__(self, read_chunks: Callable, hear: Callable, speech_seconds: Callable, *,
                 sample_rate: int = 16000, log: Optional[Callable[[str], None]] = None,
                 interval: float = READ_EVERY_S):
        self._read = read_chunks
        self._hear = hear
        self._speech = speech_seconds
        self._rate = int(sample_rate)
        self._log = log or (lambda msg: None)
        self._interval = float(interval)
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._jobs = queue.Queue()
        self._pending = []           # chunks since the last cut
        self._pending_n = 0
        self._offset = 0             # samples already cut into parts
        self._next_chunk = 0
        self._session = None
        self._parts = []             # [{"done": Event, "text", "info", "error"}]
        self._last_check = (0, 0)    # (crc of the last part's samples, how many)
        self._failed = ""
        self._reader = None
        self._worker = None

    # ── lifecycle ────────────────────────────────────────────────────────

    def start(self, reader: bool = True) -> bool:
        """Start hearing parts, and (``reader``) reading the take every
        ``interval`` seconds; without it the caller calls ``poll``."""
        try:
            self._worker = threading.Thread(target=self._work, daemon=True, name="TakeParts-hear")
            self._worker.start()
            if reader:
                self._reader = threading.Thread(target=self._run, daemon=True, name="TakeParts-cut")
                self._reader.start()
            return True
        except RuntimeError:
            return False

    def cancel(self) -> None:
        """The take was thrown away: no more parts."""
        with self._lock:
            self._stop.set()
            self._jobs.put(None)

    @property
    def failed(self) -> str:
        return self._failed

    @property
    def parts_cut(self) -> int:
        with self._lock:
            return len(self._parts)

    def _fail(self, why: str) -> None:
        with self._lock:
            if not self._failed:
                self._failed = why
                self._log(f"[parts] the take goes for text whole at the end instead ({why})")

    # ── cutting ──────────────────────────────────────────────────────────

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            if not self.poll():
                break

    def poll(self) -> bool:
        """Read what is new and cut a part if one is due. False once the take
        is over, a newer one has begun, or the parts have failed."""
        if self._failed or self._stop.is_set():
            return False
        try:
            got = self._read(self._next_chunk)
        except Exception:
            got = None
        if got is None:
            return False
        session, chunks = got
        if self._session is None:
            self._session = session
        elif session != self._session:
            return False
        if chunks:
            self._next_chunk += len(chunks)
            for c in chunks:
                arr = np.frombuffer(c, dtype=np.int16) if isinstance(c, (bytes, bytearray)) \
                    else np.asarray(c, dtype=np.int16).reshape(-1)
                self._pending.append(arr)
                self._pending_n += len(arr)
        self._maybe_cut()
        return not self._failed

    def _maybe_cut(self) -> None:
        need_s = FIRST_CUT_S if not self._parts else PART_S
        if self._pending_n < need_s * self._rate:
            return
        samples = np.concatenate(self._pending) if len(self._pending) > 1 else self._pending[0]
        self._pending, self._pending_n = [samples], len(samples)
        cut = find_pause(samples, self._rate, int(need_s * self._rate))
        if cut is None or cut <= 0:
            return
        part = samples[:cut]
        wav = to_wav(part, self._rate)
        try:
            speech = float(self._speech(wav))
        except Exception:
            speech = 0.0
        if speech < MIN_PART_SPEECH_S:
            return                   # mostly quiet: let it grow into the next part
        rest = samples[cut:]
        job = {"done": threading.Event(), "text": "", "info": {}, "error": None}
        with self._lock:
            # Under the lock with finish(): a part it counts is always in the
            # queue before the end, and none is cut after it.
            if self._stop.is_set() or self._failed:
                return
            self._parts.append(job)
            self._offset += cut
            self._last_check = (zlib.crc32(np.asarray(part, dtype=np.int16).tobytes()), len(part))
            self._jobs.put((job, wav))
            count, at = len(self._parts), self._offset / self._rate
        self._pending, self._pending_n = ([rest] if len(rest) else []), len(rest)
        self._log(f"[parts] part {count} cut at {at:.1f}s ({cut / self._rate:.1f}s, "
                  f"{speech:.1f}s of speech): sent while you speak")

    # ── hearing ──────────────────────────────────────────────────────────

    def _work(self) -> None:
        while True:
            item = self._jobs.get()
            if item is None:
                return
            job, wav = item
            if self._failed:
                job["done"].set()
                continue
            try:
                text, info = self._hear(wav)
                job["text"], job["info"] = text, dict(info or {})
                if job["info"].get("suspect"):
                    self._fail("a part came back too short for its speech")
            except Exception as e:  # noqa: BLE001 - the whole take is sent at the end instead
                job["error"] = e
                self._fail(f"a part could not be heard: {type(e).__name__}")
            finally:
                job["done"].set()

    # ── the key comes up ─────────────────────────────────────────────────

    def finish(self, wait_s: float = FINISH_WAIT_S) -> Optional[PartsResult]:
        """No more parts. Waits for the parts already sent (``wait_s`` at
        most) and returns what they came to, or None when there are none or
        any failed: the take then goes for text whole, as before."""
        with self._lock:
            self._stop.set()
            self._jobs.put(None)
            parts = list(self._parts)
            check, last_len = self._last_check
            offset = self._offset
        if not parts or self._failed:
            return None
        end = time.monotonic() + max(0.0, wait_s)
        for job in parts:
            if not job["done"].wait(max(0.0, end - time.monotonic())):
                self._fail("a part was still being heard when the key came up")
                return None
        if self._failed or any(job["error"] is not None for job in parts):
            return None
        return PartsResult([j["text"] for j in parts], [j["info"] for j in parts],
                           offset, check, last_len, self._rate)
