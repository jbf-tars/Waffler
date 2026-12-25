"""Live words: what is being said in a meeting, on the page within a couple
of seconds, while it records.

The meeting's transcript is made as before, and stays the record: chunks
cut at each side's own pause, the made-up-lines guard, the echo filter, the
voices, the Vocabulary, sync (recorder.py, transcribe.py). Live words are a
draft beside it. They are never stored, never synced, never given to the
notes' writer or to Ask, and never kept after the meeting: they live in this
object's memory while a meeting records, and each goes as soon as the
transcript's own lines for its stretch are written down (`written`). The page
shows them in lighter text with Me or Them (names come with the transcript).

How. The recorder hands each side's new audio here as it comes (`feed`,
on its own thread: a list append, nothing more). A worker of its own, at a
low priority, follows each side: a stretch of voice is an utterance (it ends
at a pause of PAUSE_S, at the recorder's cut, or after MAX_UTTER_S); once it
holds a little pitched speech it is written down, again as more is said, and
a last time when it ends. Each window goes through the same voice meter
(audioproc.voiced_mask, with the pitch test that keeps typing and knocks
out) and the same made-up-lines guard (transcribe.clean_segments) as the
transcript; a line of the other side's words heard by the microphone goes
through the echo filter (recorder.drop_echo). Nothing is written for
silence, and a decode that loops is never shown.

What writes them, in this order (`choose`): the speech model on this
computer when it is downloaded (the one the transcript uses: whisper.cpp on
Apple Silicon, faster-whisper elsewhere; src/local_stt.py transcribe_live),
which costs nothing and sends nothing; else the person's own key, only when
they turned on "Live words with my key" (`live_words_cloud`); else nothing,
and the page keeps its meters and says why in a line. Waffler Plus writes
them only when the account service says it covers them (plus_covers_live,
which nothing says yet).

The meeting first. Live words never hold up, slow or risk the recording or
its transcript: the recorder's thread only appends; a window is written down
only when the model is free and nobody waits for it (a dictation, a piece of
the meeting), never while a piece of the meeting waits to be written down
on the same model or is about to be cut, and within a share of the time
(DUTY) so the computer is never kept busy by them; windows are skipped when
it falls behind (the page says "catching up"); it pauses while the computer
is overloaded, while the recording's own loop runs late, and in Low Power
Mode or Battery saver; it stops the moment the recording does.
"""
from __future__ import annotations

import os
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, field

import numpy as np

from . import audioproc
from .audioproc import RATE

_W = 0.03                     # the voice meter's window, seconds

# ── utterances ──────────────────────────────────────────────────────────────
KEEP_AUDIO_S = 16.0           # each side's latest audio kept here
CONTEXT_S = 12.0              # the voice meter judges a window against this much around it
PAD_S = 0.25                  # audio kept before an utterance's first voice
PAUSE_S = 0.6                 # this long with no voice ends an utterance
MAX_UTTER_S = 9.0             # an utterance longer than this is ended at a pause of its own
FIRST_SPEECH_S = 0.45         # pitched speech before an utterance is first written down
# With a key, each window is a request against limits the transcript shares
# (8 a minute here): a turn is written down at its end, and only a long one
# is looked at on the way, once it holds this much speech, then each STEP_S.
FIRST_SPEECH_CLOUD_S = 2.5
LAST_SPEECH_S = 0.2           # ... and for a short one, once it has ended ("Yes.")
STEP_S = {"local": 0.9, "test": 0.9, "cloud": 4.0, "plus": 4.0}   # more speech before it is written again
# ── the meeting first ───────────────────────────────────────────────────────
TICK_S = 0.2
DUTY_WINDOW_S = 12.0
DUTY = {"cpu": 0.25, "gpu": 0.4, "cloud": 1.0}   # most of each window live words may spend writing
NEAR_CUT_S = 1.2              # the recorder cuts a chunk this soon: the model is left for it
CHUNK_EVERY_S = 28.0          # recorder.CHUNK_MAX_S: a cut is due this far past the last
BEHIND_S = 5.0                # speech waiting longer than this to be written: "catching up"
UNSEEN_S = 5.0                # nobody has asked for them this long (the page asks 4 times a second): none written
CHECK_EVERY_S = 3.0           # settings and the computer's state are looked at this often
LATE_FEED_S = 1.5             # the recording's own loop this late (it ticks every 0.2 s): live words rest
LATE_REST_S = 20.0
LOAD_PAUSE, LOAD_RESUME = 1.2, 0.9   # load average per core (Mac): rest above, go on below
BUSY_PAUSE, BUSY_RESUME = 0.92, 0.8  # the processor's busy share (Windows): the same
FAILS_BEFORE_REST = 3
FAIL_REST_S = 60.0
CLOUD_PER_MIN = 8             # with a key: at most this many windows a minute (its limits are the transcript's too)
CLOUD_RATE_REST_S = 600.0     # the provider said "too many": live words with the key rest this long
# ── what the page is given ──────────────────────────────────────────────────
ECHO_VOICED_S = 0.5           # the other side's voice in a microphone window: written down line by line
GRACE_S = 8.0                 # a line covered by the transcript stays this long, for the page to swap it
KEEP_LINES = 40


def _now() -> float:
    return time.monotonic()


@dataclass
class _Line:
    id: str
    source: str
    start_s: float
    end_s: float
    text: str = ""
    open: bool = True
    covered_at: float | None = None      # when the transcript's lines took its stretch
    echo: bool = False                   # the other side's words, heard by the microphone
    segs: list = field(default_factory=list)   # its lines, on the meeting's clock (the echo filter's input)

    def page(self) -> dict:
        return {"id": self.id, "source": self.source, "start_s": round(float(self.start_s), 2),
                "end_s": round(float(self.end_s), 2), "text": self.text, "open": bool(self.open)}


@dataclass
class _Side:
    name: str
    blocks: deque = field(default_factory=deque)   # (start_s, samples), contiguous
    end_s: float = 0.0                 # where its audio ends, on the meeting's clock
    fed: int = 0                       # feeds so far (planned again only when it moves)
    planned: int = -1
    closed_to: float = 0.0             # a new utterance never starts before this
    cut_at: float | None = None        # the recorder's last cut, not yet applied
    u_start: float | None = None       # the utterance being heard
    line: _Line | None = None
    decoded_to: float = 0.0            # its audio's end at its last decode
    written: float = 0.0               # the transcript is written down up to here

    def audio(self, a: float, b: float) -> tuple[float, np.ndarray]:
        """(where it begins, the samples) of [a, b) as far as they are here."""
        parts, first = [], None
        for start, samples in self.blocks:
            end = start + len(samples) / RATE
            if end <= a or start >= b:
                continue
            i, j = max(0, int(round((a - start) * RATE))), min(len(samples), int(round((b - start) * RATE)))
            if j > i:
                if first is None:
                    first = start + i / RATE
                parts.append(samples[i:j])
        if not parts:
            return a, np.zeros(0, dtype=np.float32)
        return first, np.concatenate(parts).astype(np.float32, copy=False)


@dataclass
class _Job:
    side: str
    start_s: float
    end_s: float
    closing: bool
    reason: str


@dataclass
class _Session:
    key: tuple                         # (note id, recording number)
    offset_s: float
    sides: dict
    engine: str = ""
    why: str = ""                      # "" or why there are none: off, setup
    pause: str = ""                    # resting: load, battery, late, limit, trouble
    pause_until: float = 0.0
    behind: bool = False
    lines: list = field(default_factory=list)
    count: int = 0
    next_cut_at: float = CHUNK_EVERY_S
    language: str | None = None
    vocab: list = field(default_factory=list)
    provider: str = ""
    route_noted: bool = False
    warming: bool = False


# ── what writes them ────────────────────────────────────────────────────────

def _transcribe():
    from . import transcribe
    return transcribe


def _local_stt():
    try:
        import local_stt
    except ImportError:
        from src import local_stt
    return local_stt


def plus_covers_live() -> bool:
    """Does Waffler Plus write live words? Only when the account service
    says so: src/account.py would answer it (`plus_covers_live`), which it
    does not have yet, so no. The one place to change when it does."""
    try:
        fn = getattr(_transcribe()._account(), "plus_covers_live", None)
        return bool(fn()) if callable(fn) else False
    except Exception:  # noqa: BLE001
        return False


def _cloud_provider(settings: dict) -> str:
    """The person's provider with a key, for live words with their key. None
    while meetings are written down on this computer (transcribe.uses_local):
    the person chose to keep the audio here, so live words never send it
    away, whatever "Live words with my key" says, and Settings does not offer
    it (meetings_bridge._live_info)."""
    try:
        if _transcribe().uses_local(settings):
            return ""
        keys = _transcribe().keys
        preferred = settings.get("transcribe_provider")
        for p in ([preferred] if preferred in ("groq", "openai") else []) + ["groq", "openai"]:
            if keys.get_key(p):
                return p
    except Exception:  # noqa: BLE001
        pass
    return ""


def choose(settings: dict, backend=None) -> tuple[str, str]:
    """(what writes live words: "local", "cloud", "plus", "test" or "",
    why there are none: "off" or "setup"). Never raises."""
    try:
        if settings.get("live_words", True) is False:
            return "", "off"
        if backend is not None:
            return "test", ""
        if _transcribe()._local_model_ready():
            return "local", ""
        if plus_covers_live() and _transcribe().uses_plus():
            return "plus", ""
        if settings.get("live_words_cloud") is True and _cloud_provider(settings):
            return "cloud", ""
    except Exception:  # noqa: BLE001
        pass
    return "", "setup"


# What live words with a key add to the transcript's cost, for the line under
# the setting: measured on a benchmark meeting with a stood-in provider (the
# live-words report): 30 requests against the transcript's 19, which Groq
# bills at least 10 s each (+73%), and 161 s of audio against 403 s (+40%)
# where every second is billed.
CLOUD_COST_TIMES = {"groq": 0.75, "openai": 0.4}


def cloud_cost_line(provider: str) -> str:
    share = CLOUD_COST_TIMES.get(provider, 0.75)
    name = {"groq": "Groq", "openai": "OpenAI"}.get(provider, "your provider")
    return (f"Short pieces go to {name} as people talk: about {int(round(share * 100))}% on top of "
            f"what the transcript costs, from the same allowance.")


# ── the computer ────────────────────────────────────────────────────────────

def _lower_priority() -> None:
    """This thread below the recording and the transcript, where the system
    allows. The model's own threads are not this one's (it never opens the
    model), so the transcript keeps its speed. Never raises."""
    try:
        if sys.platform == "darwin":
            import ctypes
            libc = ctypes.CDLL("/usr/lib/libSystem.dylib")
            libc.pthread_set_qos_class_self_np(ctypes.c_uint(0x11), ctypes.c_int(0))   # QOS_CLASS_UTILITY
        elif sys.platform == "win32":
            import ctypes
            k = ctypes.windll.kernel32
            k.SetThreadPriority(k.GetCurrentThread(), -1)                              # BELOW_NORMAL
        elif hasattr(os, "setpriority") and hasattr(threading, "get_native_id"):
            os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), 10)
    except Exception:  # noqa: BLE001
        pass


def battery_saver() -> bool:
    """Low Power Mode (Mac) or Battery saver (Windows) on? Never raises."""
    try:
        if sys.platform == "darwin":
            from Foundation import NSProcessInfo
            return bool(NSProcessInfo.processInfo().isLowPowerModeEnabled())
        if sys.platform == "win32":
            import ctypes

            class _Power(ctypes.Structure):
                _fields_ = [("ac", ctypes.c_ubyte), ("flag", ctypes.c_ubyte), ("percent", ctypes.c_ubyte),
                            ("saver", ctypes.c_ubyte), ("life", ctypes.c_ulong), ("full", ctypes.c_ulong)]
            st = _Power()
            if ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(st)):
                return bool(st.saver & 1)
    except Exception:  # noqa: BLE001
        pass
    return False


class _Load:
    """How busy the whole computer is: the load average per core (Mac), or
    the processor's busy share since the last reading, 0..1 (Windows, where
    `share` is True). None when it cannot tell."""

    def __init__(self):
        self._last = None
        self.share = not hasattr(os, "getloadavg")

    def read(self):
        try:
            if hasattr(os, "getloadavg"):
                return os.getloadavg()[0] / max(1, os.cpu_count() or 1)
            if sys.platform == "win32":
                import ctypes
                from ctypes import wintypes
                idle, kernel, user = wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME()
                if not ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
                    return None
                val = [(t.dwHighDateTime << 32) | t.dwLowDateTime for t in (idle, kernel, user)]
                last, self._last = self._last, val
                if last is None:
                    return None
                total = (val[1] - last[1]) + (val[2] - last[2])
                return None if total <= 0 else 1.0 - (val[0] - last[0]) / total
        except Exception:  # noqa: BLE001
            pass
        return None


def _once(text: str) -> str:
    """Each sentence once. A short window sometimes ends with the model saying
    its last sentence again ("Shall I start with Brightwater? Shall I start
    with Brightwater?"), or starting to ("... a deadline? Sure. Shall I st"),
    with or without the full stops ("Test how we don't have that much
    traffic yet Test how we don't have that much traffic yet Test how"): from
    where it begins saying again what it said, it goes. Again means a
    sentence from its start, or a whole run of three words or more repeated
    straight after itself; a phrase said twice in a sentence ("I said no, and
    then I said no") is left. Only live words are put right this way."""
    import re
    toks = text.split()
    norm = [re.sub(r"[^\w']", "", t.casefold()) for t in toks]
    n = len(norm)
    cut = n
    starts = [0] + [i + 1 for i, t in enumerate(toks[:-1]) if t[-1:] in ".!?"]
    for r in starts[1:]:
        tail = norm[r:]
        if len(tail) < 3:
            break
        if any(norm[s:s + len(tail)] == tail for s in starts if s < r):
            cut = r                                       # a sentence said again from its start
            break
    for p in range(3, n // 2 + 1):                        # the end repeating the run of p words before it
        r = n
        while r - 1 >= p and norm[r - 1] == norm[r - 1 - p]:
            r -= 1
        if n - r >= p:
            cut = min(cut, r)
    return text if cut >= n else " ".join(toks[:cut])


def _joined(segs: list) -> str:
    """A line's words, each sentence once (_once)."""
    return _once(" ".join(" ".join(str(x.get("text") or "").split()) for x in segs).strip())


def _mine(segs: list, them: list, start: float, audio: np.ndarray) -> str:
    """The words of a line of Me (its timed lines `segs`) that are not the
    other side's echo: the transcript's echo filter against their drafts
    near it (`them`) and their audio from `start`. Never raises."""
    try:
        from .recorder import drop_echo
        a, b = segs[0]["start_s"], segs[-1]["end_s"]
        near = [t for t in them if t["start_s"] <= b + 3 and t["end_s"] >= a - 3]
        kept = drop_echo(segs, near, audio if len(audio) >= RATE else None, start) if near else segs
        return _joined(kept)
    except Exception:  # noqa: BLE001
        return _joined(segs)


def _pitched(audio: np.ndarray, mask: np.ndarray) -> np.ndarray:
    """Per window: voiced and pitched as a voice is, in runs of a syllable or
    more (transcribe.speech_seconds' test, given the voice meter's mask, so a
    window is judged against the audio around it). Typing, taps and knocks
    are loud but not pitched. Never raises."""
    out = np.zeros(len(mask), dtype=bool)
    try:
        T = _transcribe()
        w = int(RATE * _W)
        span = 2 * w
        idx = np.flatnonzero(mask)
        idx = idx[idx * w + span <= len(audio)]
        if not len(idx):
            return out
        lags = T._PITCH_LAGS
        for batch in np.array_split(idx, len(idx) // 512 + 1):
            if not len(batch):
                continue
            frames = np.stack([audio[i * w:i * w + span] for i in batch]).astype(np.float64)
            frames -= frames.mean(axis=1, keepdims=True)
            c = np.cumsum(frames * frames, axis=1)
            f = np.fft.rfft(frames, 2 * span, axis=1)
            ac = np.fft.irfft(f * np.conj(f), axis=1)[:, lags]
            energy = np.maximum(c[:, span - 1 - lags] * (c[:, -1:] - c[:, lags - 1]), 1e-30)
            out[batch] = (ac / np.sqrt(energy)).max(axis=1) > T._PITCH_STRENGTH
        edges = np.diff(np.concatenate([[0], out.astype(np.int8), [0]]))
        starts, ends = np.flatnonzero(edges == 1), np.flatnonzero(edges == -1)
        for a, b in zip(starts, ends):
            if b - a < T._PITCH_RUN:
                out[a:b] = False
    except Exception:  # noqa: BLE001
        out[:] = False
    return out


class LiveWords:
    """One per meetings engine (Service). The recorder calls begin, feed,
    cut, written and end; the page reads state(). None of them raises or
    waits on the worker."""

    def __init__(self, store, pending=None, backend=None, clock=_now, run: bool = True):
        self.store = store
        self._pending = pending or (lambda: False)   # a piece of the meeting waits to be written down
        self.backend = backend                       # tests and the benchmark: backend(audio, language) -> raw segments
        self._clock = clock
        self._run_thread = run                       # False: no worker; the caller steps it (tests)
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._session: _Session | None = None
        self._thread: threading.Thread | None = None
        self._closed = False
        self._decodes: deque = deque()               # (began, seconds) of recent decodes, for DUTY
        self._typical = 0.6                          # how long a decode takes, smoothed
        self._cloud_sent: deque = deque()
        self._fails = 0
        self._checked = 0.0
        self._fed_at = 0.0
        self._late_until = 0.0
        self._seen_at = 0.0                          # when the page last asked (state)
        self._load = _Load()
        self._load_high = False
        self._saver = False
        self._final_local = False
        self.stats = {"decodes": 0, "skipped": 0, "decode_s": 0.0, "shown": 0, "dropped": 0}

    # ── the recorder's calls (its own thread: quick, never raise) ──────────
    def begin(self, note_id: str, session_n: int, offset_s: float, names) -> None:
        try:
            settings = self.store.settings()
            engine, why = choose(settings, self.backend)
            sides = {n: _Side(n, closed_to=offset_s, written=offset_s) for n in names}
            s = _Session((note_id, session_n), offset_s, sides, engine=engine, why=why,
                         next_cut_at=offset_s + CHUNK_EVERY_S)
            s.language = self._language(settings)
            s.provider = _cloud_provider(settings) if engine == "cloud" else ""
            try:
                from . import vocab as _vocab
                s.vocab = list(_vocab.words() or [])
            except Exception:  # noqa: BLE001
                s.vocab = []
            self._final_local = self._final_is_local(settings)
            with self._lock:
                self._session = s
                self._decodes.clear()
                self._fails = 0
                self._fed_at = 0.0
                self._late_until = 0.0
                self._seen_at = self._clock()             # the page opening with the meeting has a moment to ask
                self.stats = {"decodes": 0, "skipped": 0, "decode_s": 0.0, "shown": 0, "dropped": 0}
            if engine:
                self._ensure_thread()
                self._wake.set()
        except Exception:  # noqa: BLE001
            pass

    def feed(self, name: str, samples, end_s: float) -> None:
        s = self._session
        if s is None:
            return
        try:
            n = len(samples)
            if not n:
                return
            with self._lock:
                side = s.sides.get(name)
                if side is None:
                    side = s.sides[name] = _Side(name, closed_to=end_s, written=s.offset_s)
                start = end_s - n / RATE
                if side.blocks and abs(start - side.end_s) > 0.05:
                    side.blocks.clear()                # a gap or a jump: begun again from here
                    side.u_start = None
                    if side.line is not None:
                        side.line.open = False
                        side.line = None
                    side.closed_to = max(side.closed_to, start)
                side.blocks.append((start, samples))
                side.end_s = end_s
                side.fed += 1
                while side.blocks and side.blocks[0][0] + len(side.blocks[0][1]) / RATE < end_s - KEEP_AUDIO_S:
                    side.blocks.popleft()
                now = self._clock()
                if self._fed_at and now - self._fed_at > LATE_FEED_S:
                    self._late_until = now + LATE_REST_S   # the recording's own loop ran late: rest
                self._fed_at = now
        except Exception:  # noqa: BLE001
            pass

    def cut(self, ends: dict, shared_end_s: float) -> None:
        """The recorder cut a chunk: each side's part ends at ends[name]."""
        s = self._session
        if s is None:
            return
        try:
            with self._lock:
                for name, at in (ends or {}).items():
                    side = s.sides.get(name)
                    if side is not None:
                        side.cut_at = float(at)
                s.next_cut_at = float(shared_end_s) + CHUNK_EVERY_S
        except Exception:  # noqa: BLE001
            pass

    def written(self, ends: dict) -> None:
        """The transcript's lines for each side's chunk up to ends[name] are
        stored: the live lines of that stretch give way to them."""
        s = self._session
        if s is None:
            return
        try:
            now = self._clock()
            with self._lock:
                for name, upto in (ends or {}).items():
                    side = s.sides.get(name)
                    if side is None:
                        continue
                    side.written = max(side.written, float(upto))
                    for line in s.lines:
                        if line.source == name and line.covered_at is None and line.start_s < side.written - 0.1:
                            line.covered_at = now
        except Exception:  # noqa: BLE001
            pass

    def end(self) -> None:
        """The recording stopped: every live word goes, now."""
        with self._lock:
            self._session = None
        self._wake.set()

    def close(self) -> None:
        self._closed = True
        self.end()
        t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(timeout=2.0)

    # ── what the page is given ──────────────────────────────────────────────
    def state(self) -> dict:
        """While a meeting records: {"state": "on" | "off" | "setup" |
        "paused" | "starting", "engine", "reason", "behind", "written":
        {side: seconds}, "lines": [{id, source, start_s, end_s, text,
        open}]}; {} when nothing records. Never raises."""
        try:
            with self._lock:
                s = self._session
                if s is None:
                    return {}
                self._seen_at = self._clock()             # someone is looking: live words are worth making
                if not s.engine:
                    st = s.why or "setup"
                elif s.pause:
                    st = "paused"
                elif s.warming:
                    st = "starting"
                else:
                    st = "on"
                lines = [ln.page() for ln in s.lines if ln.text and not ln.echo] if s.engine else []
                return {"state": st, "engine": s.engine, "reason": s.pause, "behind": bool(s.behind and not s.pause),
                        "written": {n: round(side.written, 2) for n, side in s.sides.items()},
                        "lines": lines}
        except Exception:  # noqa: BLE001
            return {}

    # ── the worker ──────────────────────────────────────────────────────────
    def step(self) -> None:
        """One turn of the worker, on the caller's thread (tests)."""
        s = self._session
        if s is not None and s.engine:
            self._step(s)

    def _ensure_thread(self) -> None:
        if not self._run_thread:
            return
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run, daemon=True, name="waffler-live-words")
        self._thread.start()

    def _run(self) -> None:
        _lower_priority()
        while not self._closed:
            self._wake.wait(TICK_S)
            self._wake.clear()
            s = self._session
            if s is None or not s.engine:
                continue
            try:
                self._step(s)
            except Exception:  # noqa: BLE001 - a bad moment never ends live words, nor the meeting
                pass

    def _step(self, s: _Session) -> None:
        now = self._clock()
        if now - self._checked >= CHECK_EVERY_S:
            self._checked = now
            self._look_around(s, now)
        with self._lock:
            if self._session is not s:
                return
            self._prune(s, now)
        if s.pause or not s.engine:
            return
        if now - self._seen_at > UNSEEN_S:
            s.behind = False                              # nobody looking: nothing worked out at all
            return
        jobs = [j for j in (self._plan(s, side) for side in list(s.sides.values())) if j is not None]
        behind = self._behind(s)
        if not jobs:
            s.behind = behind
            return
        # A line being finished first, then a new turn's first words (before
        # a line already on screen is written again), the other side before
        # the microphone (so an echo is known for what it is).
        jobs.sort(key=lambda j: (not j.closing, j.reason != "first", j.side != "system", j.start_s))
        job = jobs[0]
        if not self._may_decode(s, now, job):
            self.stats["skipped"] += 1
            s.behind = behind
            return
        self._decode(s, job)
        s.behind = self._behind(s)

    def _look_around(self, s: _Session, now: float) -> None:
        """Settings (turned off or on mid-meeting), the computer's load and
        power, and the recording's own loop. Sets s.pause."""
        try:
            settings = self.store.settings()
        except Exception:  # noqa: BLE001
            settings = {}
        engine, why = choose(settings, self.backend)
        with self._lock:
            if self._session is not s:
                return
            if engine != s.engine:
                s.engine, s.why = engine, why
                if not engine:
                    s.lines = []
                    for side in s.sides.values():
                        side.u_start, side.line = None, None
                        side.closed_to = side.end_s
            if engine == "cloud":
                s.provider = _cloud_provider(settings)
        self._final_local = self._final_is_local(settings)
        load = self._load.read()
        if load is not None:
            pause_at, resume_at = (BUSY_PAUSE, BUSY_RESUME) if self._load.share else (LOAD_PAUSE, LOAD_RESUME)
            self._load_high = load > (resume_at if self._load_high else pause_at)
        self._saver = battery_saver()
        fed = self._fed_at
        if fed and now - fed > LATE_FEED_S:
            self._late_until = now + LATE_REST_S        # the recording's loop is late now: rest
        pause = s.pause if s.pause in ("limit", "trouble") and now < s.pause_until else ""
        if not pause:
            pause = "battery" if self._saver else "load" if self._load_high else \
                "late" if now < self._late_until else ""
        s.pause = pause

    def _prune(self, s: _Session, now: float) -> None:
        """Lines the transcript took more than GRACE_S ago go; at most KEEP_LINES."""
        keep = [ln for ln in s.lines if ln.covered_at is None or now - ln.covered_at < GRACE_S]
        if len(keep) > KEEP_LINES:
            keep = keep[-KEEP_LINES:]
        s.lines = keep

    def _behind(self, s: _Session) -> bool:
        with self._lock:
            for side in s.sides.values():
                if side.u_start is not None and side.end_s - max(side.decoded_to, side.u_start) > BEHIND_S \
                        and (side.line is not None or side.end_s - side.u_start > BEHIND_S + 1.0):
                    return True
        return False

    def _may_decode(self, s: _Session, now: float, job: _Job | None = None) -> bool:
        """The meeting first: never while one of its pieces waits for the
        same model or is about to be cut, and within DUTY of the time. And
        only while someone looks: with the Meetings page closed (a meeting
        started from the shortcut, Waffler in the background) nobody asks
        for them, and none are made."""
        if now - self._seen_at > UNSEEN_S:
            return False
        if s.engine in ("local", "test") and self._final_local:
            if self._pending():
                return False
            with self._lock:
                ends = [side.end_s for side in s.sides.values() if side.blocks]
            if ends and min(ends) >= s.next_cut_at - NEAR_CUT_S:
                return False
        if s.engine in ("cloud", "plus"):
            if self._pending():
                return False                              # one key, one rate limit: the transcript's turn
            while self._cloud_sent and now - self._cloud_sent[0] > 60.0:
                self._cloud_sent.popleft()
            if len(self._cloud_sent) >= CLOUD_PER_MIN:
                return False
        duty = self._duty(s)
        # Evenly: a line already shown is written again only after a rest
        # that keeps live words to their share (three times as long as the
        # last decode took, at a quarter); spending the share in bursts left
        # seconds with nothing written during long speech. A new turn's first
        # words and a line's last words go at once, within the share.
        if self._decodes and (job is None or (job.reason == "again" and not job.closing)):
            began, took = self._decodes[-1]
            if now - (began + took) < took * (1.0 / duty - 1.0):
                return False
        while self._decodes and now - self._decodes[0][0] > DUTY_WINDOW_S:
            self._decodes.popleft()
        spent = sum(d for _, d in self._decodes)
        return spent + self._typical <= duty * DUTY_WINDOW_S

    def _duty(self, s: _Session) -> float:
        if s.engine in ("cloud", "plus"):
            return DUTY["cloud"]
        if s.engine == "local":
            try:
                device = getattr(_local_stt()._engine, "device", "") or ""
            except Exception:  # noqa: BLE001
                device = ""
            return DUTY["gpu"] if device in ("metal", "cuda") else DUTY["cpu"]
        return DUTY["cpu"]

    # ── one side: what is due ───────────────────────────────────────────────
    def _plan(self, s: _Session, side: _Side) -> _Job | None:
        with self._lock:
            if self._session is not s or not side.blocks:
                return None
            end_s = side.end_s
            if side.planned == side.fed and side.cut_at is None and side.u_start is None:
                return None                               # nothing new since it was last looked at
            side.planned = side.fed
            ctx_start, audio = side.audio(end_s - CONTEXT_S, end_s)
            cut_at = side.cut_at                          # kept until the split is done (_finish)
        if len(audio) < RATE:
            return None
        mask = audioproc.voiced_mask(audio)
        n = len(mask)
        if not n:
            return None
        times = ctx_start + np.arange(n) * _W

        def voiced_after(a: float) -> np.ndarray:
            return np.flatnonzero(mask & (times >= a - 1e-6))

        with self._lock:
            if self._session is not s:
                return None
            if cut_at is not None:
                if side.u_start is not None and side.u_start < cut_at - 0.1:
                    # the utterance being heard is split where the chunk was cut
                    return self._closing(side, side.u_start, cut_at, "cut", next_from=cut_at)
                side.closed_to = max(side.closed_to, cut_at)
                side.cut_at = None
            if side.u_start is not None and side.u_start < end_s - KEEP_AUDIO_S + 1.0:
                # far behind: its audio is going; left as it was written last
                self._give_up(side, end_s)
            if side.u_start is None:
                first = voiced_after(side.closed_to)
                if not len(first):
                    return None
                side.u_start = max(side.closed_to, times[first[0]] - PAD_S, ctx_start)
                side.decoded_to = side.u_start
            u_start = side.u_start
        vi = voiced_after(u_start)
        if not len(vi):
            with self._lock:
                self._give_up(side, end_s)
            return None
        last_voice = times[vi[-1]] + _W
        first_i = max(0, int(round((u_start - ctx_start) / _W)))
        speech_s = float(_pitched(audio[first_i * int(RATE * _W):], mask[first_i:]).sum()) * _W
        with self._lock:
            if self._session is not s or side.u_start != u_start:
                return None
            if end_s - last_voice >= PAUSE_S:            # it has ended: a pause
                close_at = min(end_s, last_voice + 0.15)
                if speech_s < LAST_SPEECH_S:
                    self._give_up(side, close_at)        # a cough, a knock, typing: nothing
                    return None
                return self._closing(side, u_start, close_at, "pause", next_from=close_at)
            if last_voice - u_start >= MAX_UTTER_S:       # long: ended at a pause of its own
                from .recorder import _own_pause
                at = u_start + MAX_UTTER_S
                i_at = int(round((at - ctx_start) * RATE))
                lo = int(round((at - 2.5 - ctx_start) * RATE))
                hi = min(len(audio), int(round((last_voice - ctx_start) * RATE)))
                close_at = at
                if 0 <= lo < i_at <= hi:
                    close_at = ctx_start + _own_pause(audio, i_at, lo, hi) / RATE
                return self._closing(side, u_start, close_at, "long", next_from=close_at)
            if speech_s < (FIRST_SPEECH_CLOUD_S if s.engine in ("cloud", "plus") else FIRST_SPEECH_S):
                return None
            step = STEP_S.get(s.engine, 1.0)
            if side.line is not None and end_s - side.decoded_to < step:
                return None
            if side.line is None and end_s - side.decoded_to < 0.3:
                return None
            # still speaking: written up to the last short gap between words
            # near the end, so a word half said is left for the next time
            b = end_s
            tail = np.flatnonzero(~mask & (times >= end_s - 0.6))
            for k in range(len(tail) - 1, 0, -1):
                if tail[k] - tail[k - 1] == 1:
                    b = times[tail[k - 1]] + _W
                    break
            if b - u_start < 0.5:
                b = end_s
            return _Job(side.name, u_start, b, False, "again" if side.line is not None else "first")

    def _closing(self, side: _Side, start: float, end: float, reason: str, next_from: float) -> _Job | None:
        """Holds the lock. The utterance has ended at `end` (a pause, the
        recorder's cut, its length): written a last time if its audio changed
        since, else left as it is. It waits for the model however long that
        is busy (a chunk being written down takes it for a few seconds right
        after each cut): letting it go lost the words between its last decode
        and its end, shown in neither line (a benchmark meeting: 1 word in 8
        of the transcript's never shown live). Its audio stays here
        KEEP_AUDIO_S; one older than that is let go (_plan)."""
        # Written down to its end already? After a pause only silence lies
        # beyond it; a split must be written down exactly to where it was
        # split, or the words after it are in both lines.
        done = side.decoded_to >= end - 0.05 if reason == "pause" else abs(side.decoded_to - end) <= 0.05
        if done and side.line is not None:
            self._finish(side, next_from)
            return None
        if side.written >= end - 0.1:
            # The transcript's own lines have its stretch already (with the
            # transcript on this model, the chunk is written down before the
            # model is free again): writing it again would only hold up the
            # words that follow.
            self._finish(side, next_from)
            return None
        job = _Job(side.name, start, end, True, reason)
        job.next_from = next_from                         # type: ignore[attr-defined]
        return job

    def _finish(self, side: _Side, next_from: float) -> None:
        """Holds the lock: the utterance is done; the next begins after it
        (and a cut it was split at is done with)."""
        if side.line is not None:
            side.line.open = False
        side.line, side.u_start = None, None
        side.closed_to = max(side.closed_to, next_from)
        if side.cut_at is not None and side.cut_at <= next_from + 1e-6:
            side.cut_at = None

    def _give_up(self, side: _Side, at: float) -> None:
        """Holds the lock: an utterance left as it is (nothing to write, or too late)."""
        self._finish(side, at)

    # ── one window written down ─────────────────────────────────────────────
    def _decode(self, s: _Session, job: _Job) -> None:
        with self._lock:
            side = s.sides.get(job.side)
            if side is None or self._session is not s:
                return
            a, audio = side.audio(job.start_s, job.end_s)
        if len(audio) < int(0.2 * RATE):
            with self._lock:
                if job.closing and self._session is s:
                    self._finish(side, getattr(job, "next_from", job.end_s))
            return
        began = self._clock()
        times = job.side == "mic" and self._them_voiced(s, a, a + len(audio) / RATE) >= ECHO_VOICED_S
        try:
            raw = self._write_down(s, audio, times)
            self._fails = 0
        except _Busy:
            self.stats["skipped"] += 1
            return
        except _Cold:
            self._warm(s)
            return
        except _RateLimited:
            s.pause, s.pause_until = "limit", self._clock() + CLOUD_RATE_REST_S
            return
        except Exception:  # noqa: BLE001
            self._fails += 1
            if self._fails >= FAILS_BEFORE_REST:
                s.pause, s.pause_until = "trouble", self._clock() + FAIL_REST_S
                self._fails = 0
            return
        took = self._clock() - began
        self._decodes.append((began, took))
        self._typical = 0.7 * self._typical + 0.3 * took
        self.stats["decodes"] += 1
        self.stats["decode_s"] += took
        segs = self._words(s, raw, audio, a)
        with self._lock:
            if self._session is not s:
                return                                    # stopped meanwhile: nothing of it is kept
            side.decoded_to = max(side.decoded_to, job.end_s)
            if side.u_start is None or abs(side.u_start - job.start_s) > 1e-6:
                return                                    # that utterance was left meanwhile
            if segs:
                if side.line is None:
                    s.count += 1
                    side.line = _Line(f"{s.key[1]}-{job.side[:1]}{s.count}", job.side, job.start_s, job.end_s)
                    s.lines.append(side.line)
                side.line.segs = segs
                if job.side != "mic":                     # Me's words are shown once the echo is taken out (_echo)
                    side.line.text = _joined(segs)
                side.line.end_s = job.end_s if job.closing else max(side.line.end_s, job.end_s)
                if side.written > side.line.start_s + 0.1 and side.line.covered_at is None:
                    side.line.covered_at = self._clock()
                self.stats["shown"] += 1
            else:
                self.stats["dropped"] += 1                # nothing real in it: what was shown stays
            if job.closing:
                self._finish(side, getattr(job, "next_from", job.end_s))
        self._echo(s)

    def _them_voiced(self, s: _Session, a: float, b: float) -> float:
        """Seconds of the other side's voice in [a, b): what makes a window
        of the microphone worth splitting into lines (it may hold their echo)."""
        try:
            with self._lock:
                side = s.sides.get("system")
                if side is None:
                    return 0.0
                start, audio = side.audio(a - 2.0, b)
            if len(audio) < int(0.5 * RATE):
                return 0.0
            mask = audioproc.voiced_mask(audio)
            return audioproc.voiced_between(mask, a - start, b - start)
        except Exception:  # noqa: BLE001
            return 0.0

    def _write_down(self, s: _Session, audio: np.ndarray, times: bool = False) -> list:
        """The engine's raw segments for a window (times within it).
        `times`: split into its lines where the engine can (an echo to take out)."""
        if s.engine == "test":
            return list(self.backend(audio, s.language) or [])
        if s.engine == "local":
            L = _local_stt()
            try:
                return list(L.transcribe_live(audio, s.language, times=times) or [])
            except L.LocalSTTError as e:
                if e.kind == "busy":
                    raise _Busy() from e
                if e.kind == "cold":
                    raise _Cold() from e
                raise
        if s.engine == "cloud":
            return self._cloud(s, audio)
        raise RuntimeError("no way to write live words")

    def _cloud(self, s: _Session, audio: np.ndarray) -> list:
        """One window to the person's provider with their key: one try, no
        retries (a failure costs the transcript nothing: its own requests
        are separate and go first)."""
        T = _transcribe()
        provider = s.provider
        key = T.keys.get_key(provider) if provider else ""
        if not key:
            raise RuntimeError("no key")
        self._cloud_sent.append(self._clock())
        settings = self.store.settings()
        model = (settings.get("transcribe_model") or "whisper-large-v3") if provider == "groq" else "whisper-1"
        try:
            raw = T._call_openai_compatible(audio, key, T.GROQ_BASE_URL if provider == "groq" else None, model,
                                            s.language or "")
        except Exception as e:  # noqa: BLE001 - classified, never logged with the key
            if T._classify(e) == "rate":
                raise _RateLimited() from e
            raise RuntimeError(T._classify(e)) from None
        if not s.route_noted:                             # where it went: the provider heard some of it
            s.route_noted = True
            try:
                from . import route
                route.note(self.store, s.key[0], route.LIVE, provider)    # kept through "Transcribe again"
            except Exception:  # noqa: BLE001
                pass
        return list(raw or [])

    def _words(self, s: _Session, raw: list, audio: np.ndarray, at: float = 0.0) -> list:
        """The window's lines through the transcript's guard and the
        Vocabulary's corrections, on the meeting's clock (`at`: where the
        window begins); [] when nothing real was said."""
        T = _transcribe()
        try:
            segs = T.clean_segments(raw, audio)
        except Exception:  # noqa: BLE001
            return []
        if not segs:
            return []
        try:
            from . import vocab as _vocab
            segs = _vocab.correct(segs, s.vocab) if s.vocab else segs
        except Exception:  # noqa: BLE001
            pass
        if audioproc.can_judge(audio) and T.invented(_joined(segs), max(0.15, audioproc.voiced_seconds(audio))):
            return []                                     # the window as a whole: a loop across its lines
        return [{"start_s": at + float(x["start_s"]), "end_s": at + float(x["end_s"]),
                 "text": " ".join(str(x.get("text") or "").split()), "logprob": float(x.get("logprob", 0.0) or 0.0)}
                for x in segs]

    def _echo(self, s: _Session) -> None:
        """Without headphones the microphone hears the other side, and a turn
        of Me can hold their echo around my words. Each line of Me is shown
        without its own lines that are their words said while they were heard
        (recorder.drop_echo, as the transcript applies it, line by line),
        worked out again whenever their drafts change; a line of Me with
        nothing left is not shown. What it needs is copied under the lock and
        worked out outside it, so the recorder never waits on it."""
        try:
            with self._lock:
                if self._session is not s:
                    return
                them = [{"start_s": ln.start_s, "end_s": ln.end_s, "text": ln.text}
                        for ln in s.lines if ln.source == "system" and ln.text]
                todo = [(ln, list(ln.segs)) for ln in s.lines
                        if ln.source == "mic" and ln.segs and ln.covered_at is None]
                side = s.sides.get("system")
                clips = {}
                for ln, segs in todo:
                    a, b = segs[0]["start_s"], segs[-1]["end_s"]
                    clips[ln.id] = side.audio(a - 3.0, b + 1.0) if side is not None else (a, np.zeros(0, np.float32))
            shown = {ln.id: _mine(segs, them, *clips[ln.id]) for ln, segs in todo}
            with self._lock:
                for ln, segs in todo:
                    if ln.segs == segs:                   # not written down again meanwhile
                        ln.text = shown[ln.id]
                        ln.echo = not ln.text
        except Exception:  # noqa: BLE001
            pass

    def _warm(self, s: _Session) -> None:
        """The model is not in memory yet: loaded on a thread of the
        ordinary priority (never this one), once a meeting."""
        if s.warming:
            return
        s.warming = True

        def run():
            try:
                _local_stt().warm()
            finally:
                s.warming = False
        threading.Thread(target=run, daemon=True, name="waffler-live-warm").start()

    # ── small readings ──────────────────────────────────────────────────────
    @staticmethod
    def _language(settings: dict):
        try:
            try:
                import languages
            except ImportError:
                from src import languages
            return languages.resolve(settings.get("language")) or None
        except Exception:  # noqa: BLE001
            return None

    @staticmethod
    def _final_is_local(settings: dict) -> bool:
        """Does the transcript use the model on this computer during the
        meeting (so live words take turns with it)?"""
        try:
            T = _transcribe()
            if T.part_seconds(settings):
                return False                              # Waffler Plus: its parts go after the meeting
            return bool(T.uses_local(settings)) or (T.uses_plus() and T.fallback_way(settings) == "local")
        except Exception:  # noqa: BLE001
            return True


class _Busy(Exception):
    pass


class _Cold(Exception):
    pass


class _RateLimited(Exception):
    pass
