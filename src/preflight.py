"""Check before a meeting: proof, in about twenty seconds, that Waffler will
capture the next one.

People keep an older note taker running for the meetings that matter because
it is "tried and tested". This lets anyone see, right before a call, that
Waffler hears them, hears the call, and has everything else it needs: trust
from evidence, not hope. One button (Settings, the Meetings page, the menu bar
or tray, and an offer before a calendar meeting when that is switched on).

What it does, in order, on one thread of its own (``Check``):

  1. Your microphone. The person says PHRASE while Waffler records about three
     seconds from the microphone a meeting would use, through the same helper
     a meeting starts (src/meeting_mic.py, recorder.MicSource), with the level
     shown live. The words are written down by the person's real engine (a
     key, Waffler Plus, or the model on this computer: meetings/transcribe.py,
     exactly as a meeting's chunk is). Green when the words come back matching.
     Otherwise one plain reason: muted, too quiet, the wrong microphone chosen
     (the other microphones on this computer, not Bluetooth ones, are listened
     to at the same moment, so a louder one can be offered), or the engine
     refusing (key, allowance, no internet).
  2. The call's sound. A short, gentle sound is played through the default
     output and listened for through the computer-sound path a meeting uses
     (the Mac's ScreenCaptureKit helper, Windows' loopback). Green when it is
     heard. Otherwise the fix: the Mac's Screen & System Audio Recording
     permission (a button opens that pane), the call playing on a device
     Waffler isn't listening to (Windows: a headset in call mode is its own
     device), or the sound simply not coming back.
  3. The rest, without recording: room on the disk (how many hours fit), the
     meetings database opens and can write, the notes writer is set up and
     reachable (a connection is opened and closed; nothing is sent), the
     account's sync if signed in, the meeting shortcut, and the recorder's own
     helpers. One line each: ok, warn or fail. These run while 1 and 2 do.

Nothing is left behind: no meeting is made, the audio is only ever in memory
(and in the request that writes the words down), nothing is synced, nothing
goes in the Journal. Only the outcome is kept (``meeting_checks.json``: times
and which lines passed, never the words heard), so Settings can say "Checked 9
minutes ago". It refuses to start while a meeting records or a dictation runs,
stops when a meeting starts (``yield_to_meeting``), and stops cleanly when
cancelled: every helper it started is stopped before it says it has.

Everything that touches a device, the network or the app comes in through
``Deps``, so the tests run it end to end with stand-ins and no hardware.
"""
from __future__ import annotations

import contextlib
import difflib
import importlib
import io
import json
import math
import os
import re
import shutil
import socket
import struct
import sys
import tempfile
import threading
import time
import uuid
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urlsplit

# ── what the person sees ─────────────────────────────────────────────────────

PHRASE = "Waffler, check my microphone"
SOUND_WARNING = "This plays a short sound. Don't run it while you're on a call."
HISTORY_FILE = "meeting_checks.json"        # in the data folder: times and outcomes, never words
HISTORY_KEEP = 20
OFFER_SETTING = "preflight_offer"           # settings.json: the offer before a calendar meeting, off unless true

OK, WARN, FAIL, SKIP = "ok", "warn", "fail", "skip"
RUNNING, WAITING = "running", "waiting"

# The lines, in the order they are shown, with the group each belongs to.
ITEMS = (
    ("mic", "Your microphone", "mic"),
    ("sound", "The call's sound", "sound"),
    ("disk", "Room for the recording", "rest"),
    ("database", "Meetings database", "rest"),
    ("notes", "Notes writer", "rest"),
    ("sync", "Your account", "rest"),
    ("shortcut", "Meeting shortcut", "rest"),
    ("helpers", "Waffler's recorder", "rest"),
)

BUSY_MEETING = "Waffler is recording a meeting. Check again when it ends."
BUSY_DICTATION = "Waffler is busy with a dictation. Try again in a moment."
BUSY_CHECK = "A check is already running."
ENGINE_NAMES = {"groq": "Groq", "openai": "OpenAI", "anthropic": "Claude", "custom": "your own server",
                "plus": "Waffler Plus", "local": "this computer"}

# ── timing (the tests make these short) ──────────────────────────────────────

LISTEN_MAX_S = 4.0            # the most audio the microphone step records
LISTEN_MIN_S = 1.6            # ... and the least, however soon the person stops
END_QUIET_S = 0.8             # quiet this long after speaking ends the listening early
OPEN_TIMEOUT_S = 9.0          # a microphone helper that has not said "ready" by then
OTHERS_GRACE_S = 2.0          # the other microphones may open this much later than the chosen one
POLL_S = 0.05
MAX_OTHERS = 2                # other microphones listened to for comparison (never Bluetooth)
TRANSCRIBE_TIMEOUT_S = {"cloud": 30.0, "plus": 45.0, "local": 90.0, "none": 30.0}
BASELINE_S = 0.4              # computer sound listened to before the test sound plays
SOUND_TAIL_S = 1.3            # ... and after it ends, for the trip back through the system
SOUND_START_TIMEOUT_S = 10.0
REST_CONNECT_TIMEOUT_S = 3.0
STOP_WAIT_S = 2.0             # cancel waits this long for the helpers to be stopped

# ── the microphone: what counts ──────────────────────────────────────────────

RATE = 16000
VOICED_ENOUGH_S = 0.3         # less voice than this: nobody was heard (the engine sends nothing either)
QUIET_SPEECH_DB = -42.0       # speech quieter than this is said to be quiet
SILENT_DB = -66.0             # the whole take quieter than this: next to nothing came in
CLIP_LEVEL = 0.985
CLIP_SHARE = 0.002            # more than this share of samples at the top: distorting
BETTER_BY_DB = 12.0           # another microphone this much louder is offered
MATCH_RATIO = 0.75

# ── the test sound ───────────────────────────────────────────────────────────

# A soft rising note, A4 to E6, that swells in 50 ms and fades away as it
# rises: 0.8 s, a fifth of full scale, with a quiet octave above for warmth.
# A glide rather than a chime because it is distinctive: heard back through
# the computer it is found by its exact shape (a matched filter, tone_found),
# and a glide with no steady note in it matches little else. Measured with
# made-up sound: music alone (random notes of the scale, dense or sparse)
# matched at most 0.21; the sound at a tenth of its level under steady noise,
# or under music as loud as it, at least 0.33.
GLIDE_FROM_HZ = 440.0
GLIDE_TO_HZ = 1320.0
TONE_S = 0.8
TONE_PEAK = 0.2
TONE_RATE = 44100
PLAYBACK_LATENCY_S = 0.12
DEAF_MAX_S = 1.0              # the dictation microphone ignores at most this long at a time (src/audio.py)
HEARD_MATCH = 0.28            # how closely the sound heard back must match the one played

# ── the rest ─────────────────────────────────────────────────────────────────

# A meeting's audio as kept: both sides as 16 kHz FLAC, measured at 62 MB an
# hour a side on synthetic speech (the accuracy benchmark's). Planned at 150 MB
# an hour so the hours said are never too many, with 500 MB left for the
# computer itself.
BYTES_PER_HOUR = 150 * 1024 * 1024
DISK_RESERVE = 500 * 1024 * 1024
DISK_FAIL_H = 0.5
DISK_WARN_H = 2.0
SYNC_LATE_S = 30 * 60         # signed in and not synced for this long: said
OFFER_LEAD_S = 5 * 60         # the offer comes this long before a calendar meeting
OFFER_EARLIEST_S = 6.5 * 60   # ... not earlier than this before it starts
OFFER_LATEST_S = 2 * 60       # ... nor later (the reminder a minute before has the slot then)
CHECKED_RECENTLY_S = 20 * 60  # a check that passed this recently: no offer

PROVIDER_HOSTS = {"groq": ("api.groq.com", 443), "openai": ("api.openai.com", 443),
                  "anthropic": ("api.anthropic.com", 443)}

# Where a "Open Settings" button may take the person: these and nothing else.
PANES = {
    "mic_privacy": {"darwin": "x-apple.systempreferences:com.apple.preference.security?Privacy_Microphone",
                    "win32": "ms-settings:privacy-microphone"},
    "screen_recording": {"darwin": "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture"},
    "input_monitoring": {"darwin": "x-apple.systempreferences:com.apple.preference.security?Privacy_ListenEvent"},
    "accessibility": {"darwin": "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"},
    "sound_output": {"darwin": "x-apple.systempreferences:com.apple.preference.sound?output",
                     "win32": "ms-settings:sound"},
    "sound_input": {"darwin": "x-apple.systempreferences:com.apple.preference.sound?input",
                    "win32": "ms-settings:sound-defaultinputproperties"},
}
RESULT_KEEP_S = 300           # a finished check is shown again for this long, then the start screen


def _import(name: str):
    """One of Waffler's modules, as src.<name> or <name>, the two ways the app
    imports them."""
    try:
        return importlib.import_module(f"src.{name}")
    except ImportError:
        return importlib.import_module(name)


def _same_mic(a, b) -> bool:
    """Whether two names are one microphone (mic_devices.same_name: Windows
    cuts a name at 31 characters in one of its lists)."""
    try:
        return bool(_import("mic_devices").same_name(a, b))
    except Exception:  # noqa: BLE001
        return a == b


def _engine_mod(svc, name: str):
    """A module of the meetings engine: the copy the running engine came
    from (src.meetings or meetings), so a stand-in for Waffler Plus or a key
    set on that copy is the one used."""
    pkg = type(svc).__module__.rsplit(".", 1)[0] if svc is not None else ""
    for candidate in ([f"{pkg}.{name}"] if pkg.endswith("meetings") else []) + \
            [f"src.meetings.{name}", f"meetings.{name}"]:
        try:
            return importlib.import_module(candidate)
        except ImportError:
            continue
    raise ImportError(name)


# ── the pure parts (tested on their own) ─────────────────────────────────────

def _words(text: str) -> list[str]:
    return re.findall(r"[^\W\d_]+(?:'[^\W\d_]+)?", str(text or "").lower())


def match_phrase(text: str, language: str | None = "en") -> str:
    """How the words that came back compare with PHRASE: "match", "partial"
    (words, but not the phrase) or "none" (no words at all). Forgiving:
    Whisper writes "Waffle" or "waffler's" for the name, so a word counts
    when it is close enough, and three of the four words are enough. In a
    language other than English (the meetings' own setting), any words at
    all are taken as a match: the phrase is English."""
    heard = _words(text)
    if not heard:
        return "none"
    lang = str(language or "").lower()
    if lang and not lang.startswith("en"):
        return "match"
    hits = 0
    for want in _words(PHRASE):
        best = max(difflib.SequenceMatcher(None, want, h).ratio() for h in heard)
        if best >= MATCH_RATIO or (want == "waffler" and any(h.startswith("waff") for h in heard)):
            hits += 1
    return "match" if hits >= 3 else "partial"


def _db(rms: float) -> float:
    return 20.0 * math.log10(rms) if rms > 1e-9 else -120.0


VOICE_BLOCKS_TO_END = 10      # about a second of voice before the listening may end early


def _spoke_then_stopped(blocks: list) -> bool:
    """While listening, from each 0.1 s block's loudness so far: has the
    person said about a second's worth (the phrase takes one to two) and then
    been quiet for END_QUIET_S? A block is voice when it is well above the
    quietest one yet, judged again as blocks arrive, so speaking from the
    very first moment still counts. A pause after "Waffler," ends nothing:
    there is not yet a second of voice."""
    if not blocks:
        return False
    floor = min(blocks)
    voiced = [r > max(0.006, floor * 4.0) for r in blocks]
    if sum(voiced) < VOICE_BLOCKS_TO_END:
        return False
    quiet = 0
    for v in reversed(voiced):
        if v:
            break
        quiet += 1
    return quiet * 0.1 >= END_QUIET_S - 1e-9


def listen_stats(audio, audioproc) -> dict:
    """What a take of the microphone holds: how much of it is voice, how loud
    the voice is, and whether it is silent, digital zeros, or clipping.
    ``audioproc`` is the engine's (voice meter: voiced_mask, window_rms)."""
    import numpy as np
    a = np.asarray(audio, dtype=np.float32)
    out = {"samples": int(len(a)), "zeros": False, "voiced_s": 0.0, "speech_db": -120.0,
           "level_db": -120.0, "clipped": 0.0}
    if len(a) == 0:
        return out
    out["zeros"] = not bool(np.any(a))
    out["level_db"] = round(_db(float(np.sqrt(np.mean(a.astype(np.float64) ** 2)))), 1)
    out["clipped"] = float(np.mean(np.abs(a) >= CLIP_LEVEL))
    if out["zeros"]:
        return out
    try:
        mask = audioproc.voiced_mask(a)
        rms = audioproc.window_rms(a)
        n = min(len(mask), len(rms))
        voiced = rms[:n][mask[:n]]
        out["voiced_s"] = round(float(mask.sum()) * 0.03, 2)
        if len(voiced):
            out["speech_db"] = round(_db(float(np.sqrt(np.mean(np.asarray(voiced, dtype=np.float64) ** 2)))), 1)
    except Exception:  # noqa: BLE001 - a meter that fails is "no voice", never a failed check
        pass
    return out


def judge_take(stats: dict) -> str:
    """One word for a take: "nothing" (the helper sent no audio at all),
    "muted" (exact zeros: muted, or the permission taken away, which macOS
    answers with zeros), "silent" (next to nothing came in), "no_voice" (the
    room, but no one speaking), "clipping", "quiet" or "good"."""
    if not stats.get("samples"):
        return "nothing"
    if stats.get("zeros"):
        return "muted"
    if stats.get("voiced_s", 0.0) < VOICED_ENOUGH_S:
        return "silent" if stats.get("level_db", -120.0) < SILENT_DB else "no_voice"
    if stats.get("clipped", 0.0) > CLIP_SHARE:
        return "clipping"
    if stats.get("speech_db", -120.0) < QUIET_SPEECH_DB:
        return "quiet"
    return "good"


def better_microphone(chosen: dict, others: dict) -> str:
    """The name of another microphone that heard the person clearly when the
    chosen one did not (or a good deal louder when it was quiet), or ""."""
    verdict = judge_take(chosen)
    best, best_db = "", -120.0
    for name, stats in (others or {}).items():
        if judge_take(stats) not in ("good", "quiet", "clipping"):
            continue
        if stats.get("speech_db", -120.0) > best_db:
            best, best_db = name, stats.get("speech_db", -120.0)
    if not best:
        return ""
    if verdict in ("nothing", "muted", "silent", "no_voice"):
        return best
    if verdict == "quiet" and best_db >= chosen.get("speech_db", -120.0) + BETTER_BY_DB:
        return best
    return ""


def tone_samples(rate: int = TONE_RATE):
    """The test sound as float samples at ``rate``: an even (exponential)
    rise from GLIDE_FROM_HZ to GLIDE_TO_HZ, swelling in 50 ms and fading
    over its last 0.32 s as it rises. Starts and ends at silence: no click."""
    import numpy as np
    n = int(round(TONE_S * rate))
    t = np.arange(n) / float(rate)
    k = math.log(GLIDE_TO_HZ / GLIDE_FROM_HZ) / TONE_S
    phase = 2 * np.pi * GLIDE_FROM_HZ * (np.exp(k * t) - 1.0) / k
    envelope = np.minimum(1.0, t / 0.05) ** 2 * np.clip((TONE_S - t) / 0.32, 0.0, 1.0) ** 1.5
    out = envelope * (np.sin(phase) + 0.25 * np.sin(2 * phase))
    peak = float(np.max(np.abs(out))) or 1.0
    return (out / peak * TONE_PEAK).astype(np.float32)


def tone_wav(rate: int = TONE_RATE) -> bytes:
    """The test sound as a WAV file in memory (mono, 16-bit)."""
    import numpy as np
    pcm = (np.clip(tone_samples(rate), -1.0, 1.0) * 32767.0).astype("<i2")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm.tobytes())
    return buf.getvalue()


_template_cache: dict = {}


def _template(rate: int = RATE):
    """The test sound as the recorder hears it: made at the rate it is
    played at and brought to ``rate`` the way computer sound is (the
    engine's resampler)."""
    import numpy as np
    if rate not in _template_cache:
        try:
            audioproc = _import("meetings.audioproc")
            t = audioproc.resample(tone_samples(TONE_RATE), TONE_RATE, rate)
        except Exception:  # noqa: BLE001 - made at that rate directly
            t = tone_samples(rate)
        _template_cache[rate] = np.asarray(t, dtype=np.float64)
    return _template_cache[rate]


def tone_found(audio, rate: int = RATE) -> dict:
    """Is the test sound in ``audio`` (16 kHz mono)? {"heard", "match", "at_s"}.
    Found by its exact shape: the sound heard back is compared with the one
    played at every moment (a matched filter, normalised by how loud each
    stretch is). ``match`` is how alike they are where they are most alike:
    1.0 for the sound alone, at any volume, lower as other sound is mixed
    in. Heard at HEARD_MATCH or more; ``at_s`` is where it began."""
    import numpy as np
    x = np.asarray(audio, dtype=np.float64)
    t = _template(rate)
    out = {"heard": False, "match": 0.0, "at_s": None}
    if len(x) < len(t) or not np.any(x):
        return out
    n = 1 << int(math.ceil(math.log2(len(x) + len(t))))
    corr = np.fft.irfft(np.fft.rfft(x, n) * np.conj(np.fft.rfft(t, n)), n)[:len(x) - len(t) + 1]
    sums = np.concatenate([[0.0], np.cumsum(x * x)])
    local = sums[len(t):] - sums[:-len(t)]
    loud = local > float(np.sum(t * t)) * 1e-8          # a stretch of digital near-silence matches nothing
    if not np.any(loud):
        return out
    ncc = np.where(loud, corr / (np.sqrt(np.maximum(local, 1e-30)) * math.sqrt(float(np.sum(t * t)))), 0.0)
    i = int(np.argmax(ncc))
    out.update(match=round(float(ncc[i]), 3), at_s=round(i / float(rate), 3))
    out["heard"] = bool(ncc[i] >= HEARD_MATCH)
    return out


def disk_hours(free_bytes: float) -> float:
    """Hours of meeting the free space holds, both sides kept (BYTES_PER_HOUR)."""
    return max(0.0, (float(free_bytes) - DISK_RESERVE) / BYTES_PER_HOUR)


def hours_text(hours: float) -> str:
    if hours >= 100:
        return "more than 100 hours"
    if hours >= 2:
        return f"about {int(hours)} hours"
    if hours >= 1:
        return "about an hour"
    if hours >= 0.5:
        return "about half an hour"
    return "less than half an hour"


def ago_text(seconds: float) -> str:
    """ "just now", "3 minutes ago", "2 hours ago", "yesterday", "4 days ago"."""
    s = max(0.0, float(seconds))
    if s < 60:
        return "just now"
    if s < 3600:
        m = int(s // 60)
        return "a minute ago" if m == 1 else f"{m} minutes ago"
    if s < 86400:
        h = int(s // 3600)
        return "an hour ago" if h == 1 else f"{h} hours ago"
    d = int(s // 86400)
    return "yesterday" if d == 1 else f"{d} days ago"


def verdict(items: list[dict]) -> dict:
    """The outcome of a finished check, in words: ready, ready with things
    to know (only warnings), or things to fix (anything failed)."""
    fails = [i for i in items if i.get("state") == FAIL]
    # The microphone or the call's sound not checked (a meeting started) is
    # never "ready": it is said as a thing to know.
    warns = [i for i in items if i.get("state") == WARN
             or (i.get("state") == SKIP and i.get("id") in ("mic", "sound") and i.get("line"))]
    if fails:
        n = len(fails)
        return {"kind": "fix", "fails": n, "warns": len(warns),
                "title": "Fix this before your meeting" if n == 1 else f"Fix {n} things before your meeting",
                "line": "Everything else is working." if not warns else
                ("And one thing to know." if len(warns) == 1 else f"And {len(warns)} things to know.")}
    if warns:
        n = len(warns)
        return {"kind": "notes", "fails": 0, "warns": n,
                "title": "Ready, with one thing to know" if n == 1 else f"Ready, with {n} things to know",
                "line": "Waffler will capture your meeting."}
    return {"kind": "ready", "fails": 0, "warns": 0, "title": "Ready for your meeting",
            "line": "Waffler heard you, heard the call's sound, and has everything else it needs."}


# ── the calendar offer (src/meeting_assist.py asks) ──────────────────────────

def offer_on(settings) -> bool:
    """The offer before a calendar meeting: off unless exactly true, and only
    with the calendar on too (src/meeting_assist.py, "Use my calendar")."""
    return isinstance(settings, dict) and settings.get(OFFER_SETTING) is True \
        and settings.get("meeting_calendar") is True


def offer_due(events, now: float, offered: set):
    """The calendar meeting to offer a check for now, or None: one with two
    or more people (as the reminder takes), not all day, starting between
    OFFER_LATEST_S and OFFER_EARLIEST_S from now, not offered before."""
    fits = [e for e in events or ()
            if not getattr(e, "all_day", False) and len(getattr(e, "attendees", ()) or ()) >= 2
            and OFFER_LATEST_S < e.start - now <= OFFER_EARLIEST_S and e.key not in offered]
    return min(fits, key=lambda e: e.start) if fits else None


def offer_heading(event) -> str:
    """ "Check Waffler before your 10:00?" (the pill: six words at most)."""
    return f"Check Waffler before your {time.strftime('%H:%M', time.localtime(event.start))}?"


# ── what a check needs from the app ──────────────────────────────────────────

def _no_settings() -> dict:
    return {}


@dataclass
class Deps:
    """Everything a check touches. The app passes its own (app.py
    _preflight_deps); every default here is safe: it opens no device and
    reaches no network unless the check is really run in the app."""
    controller: object = None                         # src/meetings_ctl.MeetingsController
    dictation_busy: Callable[[], bool] = lambda: False
    deafen: Optional[Callable[[float], None]] = None  # the dictation microphone ignores the test sound
    play: Optional[Callable[[bytes], None]] = None     # WAV bytes to the default output
    hotkey: Optional[Callable[[], dict]] = None
    read_settings: Callable[[], dict] = _no_settings  # settings.json
    edit_settings: Optional[Callable] = None          # a context manager giving settings.json to change
    open_url: Optional[Callable[[str], None]] = None
    restart: Optional[Callable[[], None]] = None
    log: Callable[[str], None] = lambda msg: None
    platform: str = sys.platform
    # stand-ins for the tests (None: the real one)
    sources: Optional[Callable[[dict], list]] = None  # what a meeting would open, unopened
    mic_source: Optional[Callable[[object], object]] = None
    microphones: Optional[Callable[[], list]] = None  # [{"name", "default", "bluetooth", "virtual"}]
    transcribe: Optional[Callable] = None             # (audio, settings) -> (segments, way)
    engine: Optional[Callable[[dict], dict]] = None   # settings -> {"kind", "name", "id"}
    mic_permission: Optional[Callable[[], str]] = None
    system_unsupported: Optional[Callable[[], str]] = None
    outputs: Optional[Callable[[], tuple]] = None     # Windows: (default output, default for calls)
    disk_usage: Callable = shutil.disk_usage
    connect: Optional[Callable[[str, int, float], bool]] = None
    network_up: Optional[Callable[[], bool]] = None
    signed_in: Optional[Callable[[], bool]] = None
    plus_server: Optional[Callable[[], str]] = None
    local_writer_ready: Optional[Callable[[], bool]] = None
    history_path: Optional[Path] = None
    clock: Callable[[], float] = time.monotonic
    wall: Callable[[], float] = time.time
    sleep: Callable[[float], None] = time.sleep


def _history_path(deps: Deps) -> Path:
    if deps.history_path is not None:
        return Path(deps.history_path)
    return _import("data_paths").data_file(HISTORY_FILE)


def load_history(deps: Deps) -> list:
    try:
        data = json.loads(_history_path(deps).read_text(encoding="utf-8"))
        return [h for h in data if isinstance(h, dict)] if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def last_check(deps: Deps) -> Optional[dict]:
    """The latest finished check: {"at", "kind", "fails", "warns", "ago"}."""
    hist = load_history(deps)
    if not hist:
        return None
    h = hist[-1]
    try:
        at = float(h.get("at"))
    except (TypeError, ValueError):
        return None
    return {"at": at, "kind": h.get("kind") or "", "fails": int(h.get("fails") or 0),
            "warns": int(h.get("warns") or 0), "ago": ago_text(deps.wall() - at)}


def checked_recently(deps: Deps, within_s: float = CHECKED_RECENTLY_S) -> bool:
    """Did a check pass (nothing to fix) within ``within_s``? The calendar
    offer is not made then."""
    last = last_check(deps)
    return bool(last and last["kind"] in ("ready", "notes") and deps.wall() - last["at"] <= within_s)


def _save_history(deps: Deps, entry: dict) -> None:
    path = _history_path(deps)
    try:
        hist = load_history(deps)[-(HISTORY_KEEP - 1):] + [entry]
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            atomic = _import("atomic_json")
            atomic.write_json_atomic(path, hist)
        except ImportError:
            path.write_text(json.dumps(hist, indent=2), encoding="utf-8")
    except Exception as e:  # noqa: BLE001 - not kept is not worth a failed check
        deps.log(f"[check] outcome not kept ({type(e).__name__})")


# ── the check itself ─────────────────────────────────────────────────────────

class Cancelled(Exception):
    pass


class Check:
    """One run. ``view()`` is what the page draws, at any moment."""

    def __init__(self, deps: Deps, origin: str = "settings"):
        self.deps = deps
        self.id = uuid.uuid4().hex[:12]
        self.origin = origin if origin in ("settings", "meetings", "menu", "offer") else "settings"
        self.started_at = deps.wall()
        self.phase = "running"            # running, done, cancelled
        self.step = "mic"                 # mic, sound, rest, done
        self.mic = {"step": "opening", "level": 0.0, "left_s": LISTEN_MAX_S, "device": "", "engine": ""}
        self.sound = {"step": "waiting"}
        self.items = {i: {"id": i, "title": t, "group": g, "state": WAITING if g != "rest" else RUNNING,
                          "line": "", "fix": None} for i, t, g in ITEMS}
        self.verdict: Optional[dict] = None
        self.finished_at = 0.0
        self._cancel = threading.Event()
        self._done = threading.Event()
        self._quiet = threading.Event()   # set while no test sound is playing
        self._quiet.set()
        self._lock = threading.Lock()
        self._open: list = []             # sources started and not yet stopped
        self._open_lock = threading.Lock()
        self._others_closed = False       # the other microphones' listening is over: one opening late is stopped
        self._svc = None
        self._store = None
        self._settings: dict = {}
        self._better_mic = ""             # the microphone "Use ..." would choose
        self._mic_opened: Optional[bool] = None
        self._sound_opened: Optional[bool] = None
        self._thread: Optional[threading.Thread] = None

    # ── what the page sees ──────────────────────────────────────────────────
    def view(self) -> dict:
        with self._lock:
            items = [dict(self.items[i]) for i, _, _ in ITEMS]
            return {"ok": True, "phase": self.phase, "id": self.id, "origin": self.origin, "step": self.step,
                    "started_at": self.started_at, "phrase": PHRASE, "mic": dict(self.mic),
                    "sound": dict(self.sound), "items": items,
                    "verdict": dict(self.verdict) if self.verdict else None}

    def _set(self, item: str, state: str, line: str = "", fix: Optional[dict] = None, kept: str = "",
             **extra) -> None:
        """A line's state, its words, its one button, and (``kept``) the words
        the outcome keeps when the shown ones hold what was heard."""
        with self._lock:
            old = self.items[item]
            row = {"id": old["id"], "title": old["title"], "group": old["group"], "state": state,
                   "line": line, "fix": fix, **extra}
            if kept:
                row["kept"] = kept
            self.items[item] = row

    def _mic_view(self, **changes) -> None:
        with self._lock:
            self.mic.update(changes)

    def _sound_step(self, step: str) -> None:
        with self._lock:
            self.sound["step"] = step

    # ── running ─────────────────────────────────────────────────────────────
    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True, name="meeting-check")
        self._thread.start()

    def cancel(self, wait_s: float = STOP_WAIT_S) -> None:
        self._cancel.set()
        self._stop_all()
        self._done.wait(wait_s)

    def _check_cancel(self) -> None:
        if self._cancel.is_set():
            raise Cancelled()

    def _started(self, src) -> None:
        with self._open_lock:
            self._open.append(src)

    def _stop(self, src) -> None:
        with self._open_lock:
            if src in self._open:
                self._open.remove(src)
        try:
            src.stop()
        except Exception:  # noqa: BLE001
            pass

    def _stop_all(self) -> None:
        with self._open_lock:
            sources, self._open = list(self._open), []
        for src in sources:
            try:
                src.stop()
            except Exception:  # noqa: BLE001
                pass

    def _run(self) -> None:
        rest = None
        try:
            self.deps.log(f"[check] started (from {self.origin})")
            self._svc, why = self._engine()
            if self._svc is not None:
                self._store = getattr(self._svc, "store", None)
                try:
                    self._settings = dict(self._store.settings()) if self._store is not None else {}
                except Exception:  # noqa: BLE001
                    self._settings = {}
            rest = threading.Thread(target=self._rest, args=(why,), daemon=True, name="meeting-check-rest")
            rest.start()
            if self._svc is None:
                self._set("mic", FAIL, why or "Waffler's meetings couldn't start.")
                self._set("sound", SKIP, "Not checked: meetings couldn't start.")
            else:
                self._check_mic()
                self._check_cancel()
                with self._lock:
                    self.step = "sound"
                self._check_sound()
            self._check_cancel()
            with self._lock:
                self.step = "rest"
            rest.join(REST_CONNECT_TIMEOUT_S * 3 + 5)
            self._check_cancel()
            self._check_helpers()
            with self._lock:
                items = [dict(self.items[i]) for i, _, _ in ITEMS]
                for row in items:
                    if row["state"] in (RUNNING, WAITING):
                        row["state"] = SKIP
                v = verdict(items)
                for i, row in zip([i for i, _, _ in ITEMS], items):
                    self.items[i]["state"] = row["state"]
            # Kept first, then said: Settings asks for the last check the
            # moment this one is done, and a slow disk gave it the one before.
            self._keep(v)
            with self._lock:
                self.verdict = v
                self.step = "done"
                self.phase = "done"
                self.finished_at = self.deps.wall()
            self.deps.log(f"[check] finished: {v['kind']} ({v['fails']} to fix, {v['warns']} to know)")
        except Cancelled:
            with self._lock:
                self.phase = "cancelled"
            self.deps.log("[check] cancelled")
        except Exception as e:  # noqa: BLE001 - the check must always end, and say it ended
            self.deps.log(f"[check] stopped: {type(e).__name__}")
            with self._lock:
                for row in self.items.values():
                    if row["state"] in (RUNNING, WAITING):
                        row.update({"state": SKIP, "line": "Not checked."})
                self.items["helpers"].update({"state": FAIL, "fix": None,
                                              "line": "The check itself went wrong. Try it again."})
                self.verdict = verdict(list(self.items.values()))
                self.phase = "done"
                self.step = "done"
                self.finished_at = self.deps.wall()
        finally:
            self._stop_all()
            self._quiet.set()
            if self._store is not None:
                try:
                    self._store.close()           # this thread's connection only
                except Exception:  # noqa: BLE001
                    pass
            self._done.set()

    def _engine(self):
        ctl = self.deps.controller
        if ctl is None:
            return None, "Waffler's meetings aren't ready yet."
        try:
            reason = getattr(ctl, "_engine_or_reason", None)
            if reason is not None:
                return reason()
            return ctl._svc(), ""
        except Exception as e:  # noqa: BLE001
            return None, f"Waffler's meetings couldn't start ({type(e).__name__})."

    def _keep(self, v: dict) -> None:
        problems = []
        with self._lock:
            for i, _, _ in ITEMS:
                row = self.items[i]
                if row["state"] in (WARN, FAIL):
                    problems.append({"id": i, "state": row["state"], "line": row.get("kept") or row["line"]})
            states = {i: self.items[i]["state"] for i, _, _ in ITEMS}
        _save_history(self.deps, {"at": round(self.deps.wall(), 3), "kind": v.get("kind", ""),
                                  "fails": v.get("fails", 0), "warns": v.get("warns", 0),
                                  "origin": self.origin, "states": states, "problems": problems})

    # ── 1. the microphone ───────────────────────────────────────────────────
    def _audioproc(self):
        return _engine_mod(self._svc, "audioproc")

    def _meeting_sources(self) -> list:
        make = self.deps.sources
        if make is None:
            make = getattr(getattr(self._svc, "recorder", None), "_source_factory", None)
        if make is None:
            rec = _engine_mod(self._svc, "recorder")
            make = rec.Recorder(self._store)._default_sources     # pragma: no cover - the engine always has one
        return list(make(self._settings) or [])

    def _new_mic(self, device):
        if self.deps.mic_source is not None:
            return self.deps.mic_source(device)
        return _engine_mod(self._svc, "recorder").MicSource(device)

    def _microphones(self) -> list:
        if self.deps.microphones is not None:
            try:
                return list(self.deps.microphones() or [])
            except Exception:  # noqa: BLE001
                return []
        try:
            md = _import("mic_devices")
            devices = md.current_inputs()
            if self.deps.platform == "win32":
                # Windows lists a microphone once for each of its sound
                # systems (and WDM-KS adds pins that are no microphone): one
                # entry each, from the default system's list, the one the
                # Meetings page shows.
                devices = md.distinct([d for d in devices if getattr(d, "primary_api", True)])
            out = []
            for d in devices:
                out.append({"name": d.name, "default": bool(getattr(d, "is_default", False)),
                            "bluetooth": bool(getattr(d, "bluetooth", False)),
                            "virtual": bool(getattr(d, "virtual", False))})
            return out
        except Exception:  # noqa: BLE001
            return []

    def _open_source(self, src, timeout: float) -> Optional[str]:
        """Start one source on a thread of its own; None when it opened, else
        why not. It is stopped by the check whatever happens next."""
        box: dict = {}

        def run():
            try:
                src.start()
                box["ok"] = True
            except Exception as e:  # noqa: BLE001
                box["error"] = str(e).strip() or type(e).__name__
        t = threading.Thread(target=run, daemon=True, name="meeting-check-open")
        t.start()
        end = self.deps.clock() + timeout
        while t.is_alive() and self.deps.clock() < end:
            if self._cancel.is_set():
                break
            t.join(POLL_S)
        if box.get("ok"):
            self._started(src)
            return None
        if t.is_alive():
            # Still opening: whenever it does, it is stopped.
            def stop_when_open():
                t.join(OPEN_TIMEOUT_S + 2)
                if box.get("ok"):
                    try:
                        src.stop()
                    except Exception:  # noqa: BLE001
                        pass
            threading.Thread(target=stop_when_open, daemon=True, name="meeting-check-late").start()
            self._check_cancel()
            return "it took too long to open"
        self._check_cancel()
        return box.get("error") or "it couldn't be opened"

    def _check_mic(self) -> None:
        import numpy as np
        settings = self._settings
        chosen = settings.get("mic_device")
        chosen = chosen if isinstance(chosen, str) and chosen.strip() else None
        mics = self._microphones()
        default_name = next((m["name"] for m in mics if m.get("default")), "")
        sources = self._meeting_sources()
        mic = next((s for s in sources if getattr(s, "name", "") == "mic"), None)
        if mic is None:
            mic = self._new_mic(chosen)
        self._set("mic", RUNNING, "Opening your microphone.")
        self._mic_view(step="opening", device=chosen or default_name)
        used = chosen or default_name
        # The other microphones, listened to at the same moment so a louder
        # one can be offered. Never a Bluetooth one (opening its microphone
        # puts a headset in call mode), never a virtual one, and never the
        # chosen one again under another spelling.
        others = [m["name"] for m in mics if m.get("name") and not _same_mic(m["name"], used)
                  and not m.get("bluetooth") and not m.get("virtual")][:MAX_OTHERS]
        if not used:
            others = []           # which one the default is is not known: never the same device twice
        other_srcs: dict = {}
        opening: dict = {}
        for name in others:
            try:
                src = self._new_mic(name)
            except Exception:  # noqa: BLE001
                continue
            other_srcs[name] = src
            opening[name] = threading.Thread(target=self._open_other, args=(name, src, opening),
                                             daemon=True, name="meeting-check-other")
        for t in list(opening.values()):
            t.start()
        problem = self._open_source(mic, OPEN_TIMEOUT_S)
        missing_note = ""
        if problem is not None and chosen is not None:
            # The chosen microphone is not there (AirPods in their case): a
            # meeting would record with the default one, and says so.
            fallback = self._new_mic(None)
            if self._open_source(fallback, OPEN_TIMEOUT_S) is None:
                missing_note = chosen
                mic = fallback
                used = default_name
                problem = None
        if problem is not None:
            self._mic_opened = False
            self._mic_failed_to_open(problem)
            self._stop_others(other_srcs)
            return
        self._mic_opened = True
        self._mic_view(step="listening", device=used)
        self._set("mic", RUNNING, "Listening.")
        take = self._listen(mic, other_srcs, opening)
        self._stop(mic)
        self._stop_others(other_srcs)
        self._check_cancel()
        audioproc = self._audioproc()
        stats = listen_stats(take["mic"], audioproc)
        other_stats = {name: listen_stats(audio, audioproc) for name, audio in take["others"].items()}
        verdict_ = judge_take(stats)
        better = better_microphone(stats, other_stats)
        self._mic_view(level=0.0, left_s=0.0)
        if verdict_ in ("nothing", "muted", "silent", "no_voice"):
            self._mic_view(step="done")
            self._mic_not_heard(verdict_, used, better)
            return
        engine = self._engine_label(settings)
        self._mic_view(step="writing", engine=engine["name"])
        self._set("mic", RUNNING, "Writing it down on this computer." if engine["kind"] == "local"
                  else f"Writing it down with {engine['name']}." if engine["name"] else "Writing it down.")
        result = self._transcribe(np.asarray(take["mic"], dtype=np.float32), settings, engine)
        self._check_cancel()
        self._mic_view(step="done")
        self._mic_result(result, verdict_, used, better, missing_note, engine)

    def _open_other(self, name, src, opening) -> None:
        """One of the other microphones, opened beside the chosen one. One
        that opens after the listening is over (or the check was cancelled)
        is stopped at once; one that cannot be opened is not compared."""
        try:
            src.start()
        except Exception:  # noqa: BLE001
            opening[name] = None
            return
        with self._open_lock:
            late = self._others_closed or self._cancel.is_set()
            if not late:
                self._open.append(src)
        if late:
            try:
                src.stop()
            except Exception:  # noqa: BLE001
                pass

    def _stop_others(self, other_srcs: dict) -> None:
        with self._open_lock:
            self._others_closed = True
        for src in other_srcs.values():
            self._stop(src)

    def _listen(self, mic, other_srcs: dict, opening: dict) -> dict:
        """Up to LISTEN_MAX_S of the microphone (and the others meanwhile),
        ending early once the person has spoken and stopped. The level is
        shown as it comes. Counted in audio, with a wall-clock limit for a
        helper that sends nothing."""
        import numpy as np
        dep = self.deps
        got: list = []
        others: dict = {name: [] for name in other_srcs}
        have = 0
        max_n = int(LISTEN_MAX_S * RATE)
        min_n = int(LISTEN_MIN_S * RATE)
        block = int(0.1 * RATE)
        blocks: list = []                 # each 0.1 s block's loudness, for the early end
        pending = np.zeros(0, dtype=np.float32)
        deadline = dep.clock() + LISTEN_MAX_S + OTHERS_GRACE_S
        while have < max_n and dep.clock() < deadline:
            self._check_cancel()
            try:
                new = np.asarray(mic.pull(), dtype=np.float32)
            except Exception:  # noqa: BLE001
                new = np.zeros(0, dtype=np.float32)
            if len(new):
                new = new[:max_n - have]
                got.append(new)
                have += len(new)
                pending = np.concatenate([pending, new])
                level = 0.0
                while len(pending) >= block:
                    piece, pending = pending[:block], pending[block:]
                    rms = float(np.sqrt(np.mean(piece.astype(np.float64) ** 2)))
                    level = max(level, min(1.0, max(0.0, (_db(rms) + 60.0) / 60.0)))
                    blocks.append(rms)
                self._mic_view(level=round(level, 3), left_s=round(max(0.0, (max_n - have) / RATE), 1))
                if have >= min_n and _spoke_then_stopped(blocks):
                    break
            for name, src in other_srcs.items():
                if opening.get(name) is None:
                    continue
                try:
                    part = np.asarray(src.pull(), dtype=np.float32)
                except Exception:  # noqa: BLE001
                    part = np.zeros(0, dtype=np.float32)
                if len(part):
                    others[name].append(part)
            dep.sleep(POLL_S)
        joined = {name: (np.concatenate(parts) if parts else np.zeros(0, dtype=np.float32))
                  for name, parts in others.items() if opening.get(name) is not None}
        return {"mic": np.concatenate(got) if got else np.zeros(0, dtype=np.float32), "others": joined}

    def _mic_failed_to_open(self, problem: str) -> None:
        if self._mic_permission() in ("denied", "restricted"):
            self._set("mic", FAIL, "Waffler isn't allowed to use your microphone.",
                      {"label": "Open Settings", "do": "open", "target": "mic_privacy"})
            return
        choose = {"label": "Choose a microphone", "do": "page", "target": "meeting_mic"}
        if "too long" in problem:
            self._set("mic", FAIL, "Your microphone took too long to open. Check it's connected, then check "
                                   "again.", choose)
        else:
            self._set("mic", FAIL, "Waffler couldn't open your microphone. Check it's connected, or choose "
                                   "another.", choose)

    def _mic_permission(self) -> str:
        try:
            if self.deps.mic_permission is not None:
                return str(self.deps.mic_permission() or "")
            if self.deps.platform != "darwin":
                return "denied" if _import("mac_permissions").windows_mic_blocked() else "not_applicable"
            return str(_import("mac_permissions").microphone_status())
        except Exception:  # noqa: BLE001
            return "unknown"

    def _use_fix(self, name: str) -> dict:
        self._better_mic = name
        return {"label": f"Use {name}", "do": "use_mic"}

    def _mic_not_heard(self, why: str, used: str, better: str) -> None:
        where = f" on {used}" if used else ""
        if better:
            self._set("mic", FAIL, f"Waffler didn't hear you{where}, but heard you clearly on {better}.",
                      self._use_fix(better), kept="Waffler heard you better on another microphone.")
            return
        if why == "nothing":
            self._set("mic", FAIL, f"Your microphone{where} stopped sending sound. Check it's connected, then "
                                   "check again.", {"label": "Choose a microphone", "do": "page",
                                                    "target": "meeting_mic"},
                      kept="Your microphone stopped sending sound.")
        elif why == "muted":
            if self._mic_permission() in ("denied", "restricted"):
                self._set("mic", FAIL, "Waffler isn't allowed to use your microphone, so it hears nothing.",
                          {"label": "Open Settings", "do": "open", "target": "mic_privacy"})
            else:
                self._set("mic", FAIL, f"Your microphone{where} is sending no sound at all. Check it isn't "
                                       "muted (some headsets have a switch).",
                          {"label": "Choose a microphone", "do": "page", "target": "meeting_mic"},
                          kept="Your microphone is sending no sound at all.")
        elif why == "silent":
            self._set("mic", FAIL, f"Waffler heard almost nothing{where}. Check it isn't muted or turned "
                                   "right down.", {"label": "Choose a microphone", "do": "page",
                                                   "target": "meeting_mic"},
                      kept="Waffler heard almost nothing from your microphone.")
        else:
            self._set("mic", FAIL, f"Waffler heard the room{where} but not your voice. Speak up or move "
                                   "closer, then check again.",
                      {"label": "Choose a microphone", "do": "page", "target": "meeting_mic"},
                      kept="Waffler heard the room but not your voice.")

    def _engine_label(self, settings: dict) -> dict:
        try:
            if self.deps.engine is not None:
                return dict(self.deps.engine(settings))
            return engine_of(self._svc, settings)
        except Exception:  # noqa: BLE001
            return {"kind": "none", "name": "", "id": ""}

    def _transcribe(self, audio, settings: dict, engine: dict) -> dict:
        """The take written down by the person's own engine, on a thread of
        its own with a time limit. {"segments", "way"} or {"error", "kind"}
        or {"timeout": True}."""
        box: dict = {}

        def run():
            try:
                if self.deps.transcribe is not None:
                    segs, way = self.deps.transcribe(audio, settings)
                else:
                    segs, way = _engine_transcribe(self._svc, audio, settings)
                box.update(segments=list(segs or []), way=way or "")
            except Exception as e:  # noqa: BLE001 - classified below, never logged with its words
                box.update(error=str(e).strip(), kind=str(getattr(e, "kind", "") or "other"))
        t = threading.Thread(target=run, daemon=True, name="meeting-check-words")
        t.start()
        limit = TRANSCRIBE_TIMEOUT_S.get(engine.get("kind") or "none", 30.0)
        end = self.deps.clock() + limit
        while t.is_alive() and self.deps.clock() < end:
            self._check_cancel()
            t.join(POLL_S)
        if t.is_alive():
            return {"timeout": True, "limit": limit}
        return box

    def _mic_result(self, result: dict, take: str, used: str, better: str, missing: str, engine: dict) -> None:
        name = ENGINE_NAMES.get(result.get("way") or "", "") or engine.get("name") or "the service"
        if result.get("timeout"):
            self._set("mic", WARN, f"Waffler heard you, but writing it down took longer than "
                                   f"{max(1, round(result.get('limit') or 30))} seconds. Your meeting is still "
                                   "recorded.")
            return
        if "error" in result:
            self._engine_refused(result.get("kind") or "other", result.get("error") or "", engine)
            return
        text = " ".join(str(s.get("text") or "").strip() for s in result.get("segments") or []).strip()
        lang = None
        try:
            lang = _import("languages").resolve(self._settings.get("language"))
        except Exception:  # noqa: BLE001
            lang = self._settings.get("language")
        matched = match_phrase(text, lang)
        quote = text if len(text) <= 80 else text[:77].rstrip() + "…"
        how = f"Written down by {name}" if name != "this computer" else "Written down on this computer"
        extras = {"heard": quote, "how": how, "device": used}
        if matched == "none":
            self._set("mic", WARN, "Waffler heard you, but no words came back. Try again, and say the phrase "
                                   "clearly.", **extras)
            return
        if missing:
            self._set("mic", WARN, f"{missing} isn't connected, so a meeting would use "
                                   f"{used or 'the default microphone'}. That one heard you.",
                      {"label": "Choose a microphone", "do": "page", "target": "meeting_mic"},
                      kept="Your chosen microphone isn't connected.", **extras)
            return
        if better:
            self._set("mic", WARN, f"You're quiet on {used or 'this microphone'}. {better} heard you much more "
                                   "clearly.", self._use_fix(better),
                      kept="Another microphone heard you more clearly.", **extras)
            return
        if take == "clipping":
            self._set("mic", WARN, "Your microphone is so loud it distorts. Turn its input level down a little.",
                      {"label": "Open Sound settings", "do": "open", "target": "sound_input"}, **extras)
            return
        if take == "quiet":
            self._set("mic", WARN, "Waffler heard you, but you're quiet. Move a little closer, or turn the "
                                   "microphone up.", {"label": "Open Sound settings", "do": "open",
                                                      "target": "sound_input"}, **extras)
            return
        if matched == "partial":
            self._set("mic", WARN, f"Waffler heard “{quote}”. That isn't quite the phrase: check again and say "
                                   "it clearly.", kept="Waffler heard you, but not the phrase.", **extras)
            return
        self._set("mic", OK, f"Heard you clearly: “{quote}”", kept="Heard you clearly.", **extras)

    def _engine_refused(self, kind: str, error: str, engine: dict) -> None:
        name = engine.get("name") or "the transcription service"
        keys = {"label": "Open Settings", "do": "page", "target": "keys"}
        if kind == "plus_down" and "used up" in (error or ""):
            kind = "plus"                         # the month's allowance, with nothing else here: its own sentence
        if kind == "no_key":
            self._set("mic", FAIL, "Nothing is set up to write your words down yet. Add a key, Waffler Plus or "
                                   "the free model.", keys)
        elif kind == "no_local":
            self._set("mic", FAIL, "The free model on this computer isn't downloaded yet, so Waffler can't write "
                                   "your meeting down.", keys)
        elif kind == "auth":
            self._set("mic", FAIL, f"Your {name} key was refused. Check it in Settings.", keys)
        elif kind == "plus":
            sentence = error if error and len(error) <= 160 else "Waffler Plus refused this recording."
            self._set("mic", FAIL, sentence, {"label": "Open Settings", "do": "page", "target": "account"})
        elif kind == "rate":
            self._set("mic", WARN, f"{name} is busy just now (too many requests). Your meeting is still "
                                   "recorded and written down when it answers.")
        elif kind == "network":
            self._set("mic", WARN, f"Waffler couldn't reach {name}. Your meeting is still recorded, and "
                                   "written down when you're back online.")
        elif kind in ("server", "plus_down"):
            self._set("mic", WARN, f"{name} had a problem just now. Your meeting is still recorded and "
                                   "written down later.")
        elif kind == "empty":
            self._set("mic", WARN, "Waffler heard you, but the words didn't come back. Check again in a "
                                   "moment.")
        else:
            self._set("mic", WARN, "Writing your words down didn't work just now. Your meeting is still "
                                   "recorded. Check again in a moment.")

    # ── 2. the call's sound ─────────────────────────────────────────────────
    def _check_sound(self) -> None:
        settings = self._settings
        self._sound_step("starting")
        if settings.get("capture_system_audio", True) is False:
            self._set("sound", WARN, "Recording your computer's sound is off, so the others on a call won't be "
                                     "in your notes.", {"label": "Turn it on", "do": "system_audio_on"})
            self._sound_step("done")
            return
        sources = self._meeting_sources()
        system = next((s for s in sources if getattr(s, "name", "") == "system"), None)
        if system is None:
            self._set("sound", FAIL, self._unsupported_line())
            self._sound_step("done")
            return
        self._set("sound", RUNNING, "Starting to listen to your computer's sound.")
        problem = self._open_source(system, SOUND_START_TIMEOUT_S)
        if problem is not None:
            self._sound_opened = False
            if problem.lower().startswith("permission"):
                if self.deps.platform == "darwin":
                    self._set("sound", FAIL, "Waffler isn't allowed to record your computer's sound. Turn Waffler "
                                             "on in Screen & System Audio Recording.",
                              {"label": "Open Settings", "do": "open", "target": "screen_recording"})
                else:
                    self._set("sound", FAIL, "Waffler isn't allowed to record your computer's sound.")
            else:
                self._set("sound", FAIL, f"Waffler couldn't start recording your computer's sound: "
                                         f"{problem.rstrip('.')}.",
                          kept="Waffler couldn't start recording your computer's sound.")
            self._sound_step("done")
            return
        self._sound_opened = True
        try:
            heard, baseline_db = self._play_and_listen(system)
        finally:
            self._stop(system)
        self._check_cancel()
        self._sound_step("done")
        if heard is None:                  # a meeting started: nothing was played
            self._set("sound", SKIP, "Not checked: a meeting started.")
            return
        devices = self._output_mismatch()
        if heard:
            if devices:
                default, calls = devices
                self._set("sound", WARN, self._mismatch_line(default, calls, heard=True),
                          {"label": "Open Sound settings", "do": "open", "target": "sound_output"},
                          kept="Calls may play on a device Waffler isn't listening to.")
            else:
                self._set("sound", OK, "Waffler heard the test sound, so it will hear the others on your call.")
            return
        if devices:
            default, calls = devices
            self._set("sound", FAIL, self._mismatch_line(default, calls, heard=False),
                      {"label": "Open Sound settings", "do": "open", "target": "sound_output"},
                      kept="Calls play on a device Waffler isn't listening to.")
            return
        busy = " Something else was playing: pause it and check again." if baseline_db > -35.0 else ""
        self._set("sound", FAIL, "Waffler played the test sound but didn't hear it come back. Check your "
                                 "computer's sound isn't muted, then check again." + busy,
                  {"label": "Open Sound settings", "do": "open", "target": "sound_output"})

    def _unsupported_line(self) -> str:
        try:
            if self.deps.system_unsupported is not None:
                why = self.deps.system_unsupported()
            else:
                why = system_unsupported_reason(self._svc, self.deps.platform)
        except Exception:  # noqa: BLE001
            why = ""
        return why or "This computer can't record its own sound, so only your microphone is recorded."

    def _play_and_listen(self, system):
        """Listen a moment, play the test sound, listen for it. (heard or
        None when a meeting started first, the level before it played)."""
        import numpy as np
        dep = self.deps
        before: list = []
        end = dep.clock() + BASELINE_S
        while dep.clock() < end:
            self._check_cancel()
            before.append(self._pull(system))
            dep.sleep(POLL_S)
        before.append(self._pull(system))
        base = np.concatenate([b for b in before if len(b)] or [np.zeros(0, dtype=np.float32)])
        base_db = _db(float(np.sqrt(np.mean(base.astype(np.float64) ** 2)))) if len(base) else -120.0
        self._check_cancel()
        if self._recording():
            return None, base_db
        self._sound_step("playing")
        self._set("sound", RUNNING, "Playing a short sound.")
        self._quiet.clear()
        try:
            if dep.deafen is not None:
                try:
                    dep.deafen(min(DEAF_MAX_S, PLAYBACK_LATENCY_S + TONE_S + 0.06))
                except Exception:  # noqa: BLE001
                    pass
            self._play(tone_wav())
            got: list = []
            end = dep.clock() + TONE_S + SOUND_TAIL_S
            while dep.clock() < end:
                if self._cancel.is_set():
                    break
                got.append(self._pull(system))
                dep.sleep(POLL_S)
            got.append(self._pull(system))
        finally:
            self._quiet.set()
        self._check_cancel()
        heard = np.concatenate([g for g in got if len(g)] or [np.zeros(0, dtype=np.float32)])
        return bool(tone_found(heard)["heard"]), base_db

    @staticmethod
    def _pull(src):
        import numpy as np
        try:
            return np.asarray(src.pull(), dtype=np.float32)
        except Exception:  # noqa: BLE001
            return np.zeros(0, dtype=np.float32)

    def _play(self, wav: bytes) -> None:
        if self.deps.play is not None:
            self.deps.play(wav)
            return
        sounds = _import("sounds")
        import platform as _pf
        backend = sounds.default_backend(_pf.system())
        if backend is None:
            raise RuntimeError("no way to play a sound here")
        backend.play("meeting_check", wav)

    def _recording(self) -> bool:
        try:
            return bool((self.deps.controller.state() or {}).get("recording"))
        except Exception:  # noqa: BLE001
            return False

    def _output_mismatch(self):
        """Windows: (the default output, the default for calls) when they
        are different devices. Calls play on the second (a headset in call
        mode is a device of its own), while Waffler records the first."""
        try:
            if self.deps.outputs is not None:
                default, calls = self.deps.outputs()
            elif self.deps.platform == "win32":
                qm = _import("quiet_mic")
                default = qm.read_default_output_name()
                calls = qm.read_default_output_name(role=qm.E_COMMUNICATIONS)
            else:
                return None
        except Exception:  # noqa: BLE001
            return None
        if default and calls and default != calls:
            return str(default), str(calls)
        return None

    @staticmethod
    def _mismatch_line(default: str, calls: str, heard: bool) -> str:
        short = lambda n: n.split(" (")[0] if " (" in n else n           # noqa: E731
        hands_free = "hands-free" in calls.lower() or "headset" in short(calls).lower()
        what = (f"Your headset is in call mode, so calls play through {short(calls)}"
                if hands_free else f"Calls may play through {short(calls)}")
        if heard:
            return (f"Waffler heard the test sound on {short(default)}. {what}, which Waffler isn't listening "
                    f"to: make it your default output too.")
        return f"{what}, but Waffler listens to {short(default)}. Make them the same in Sound settings."

    # ── 3. the rest ─────────────────────────────────────────────────────────
    def _rest(self, why: str) -> None:
        for name, step in (("disk", self._check_disk), ("database", lambda: self._check_database(why)),
                           ("notes", self._check_notes), ("sync", self._check_sync),
                           ("shortcut", self._check_shortcut)):
            if self._cancel.is_set():
                return
            try:
                step()
            except Exception as e:  # noqa: BLE001 - one line that cannot be checked is said, never fatal
                self.deps.log(f"[check] {name} not checked: {type(e).__name__}")
                self._set(name, WARN, "Waffler couldn't check this just now.")

    def _audio_folder(self) -> Path:
        root = getattr(self._store, "audio_root", None)
        if root is not None:
            return Path(root)
        return _import("data_paths").data_dir()

    def _check_disk(self) -> None:
        folder = self._audio_folder()
        where = folder if folder.exists() else folder.parent
        while not where.exists() and where != where.parent:
            where = where.parent
        try:
            free = self.deps.disk_usage(str(where)).free
        except Exception:  # noqa: BLE001
            self._set("disk", WARN, "Waffler couldn't tell how much room there is on this disk.")
            return
        hours = disk_hours(free)
        text = hours_text(hours)
        if hours < DISK_FAIL_H:
            self._set("disk", FAIL, f"Room for {text} of meetings. Free some space on this disk first.",
                      hours=round(hours, 1))
        elif hours < DISK_WARN_H:
            self._set("disk", WARN, f"Room for {text} of meetings. Free some space for a long one.",
                      hours=round(hours, 1))
        else:
            self._set("disk", OK, f"Room for {text} of meetings.", hours=round(hours, 1))

    def _check_database(self, why: str) -> None:
        if self._svc is None or self._store is None:
            self._set("database", FAIL, why or "Waffler's meetings database couldn't be opened.")
            return
        notices = [n for n in (getattr(self._svc, "notices", None) or []) if "damaged" in str(n).lower()]
        import sqlite3
        path = getattr(self._store, "path", None)
        try:
            con = sqlite3.connect(str(path), timeout=2.0, isolation_level=None)
            try:
                con.execute("SELECT count(*) FROM notes").fetchone()
                con.execute("BEGIN IMMEDIATE")       # the write lock: can it write now?
                con.execute("ROLLBACK")
            finally:
                con.close()
        except sqlite3.OperationalError as e:
            if "locked" in str(e).lower() or "busy" in str(e).lower():
                self._set("database", WARN, "Waffler's meetings database is busy just now. If it stays busy, "
                                            "restart Waffler.")
                return
            self._set("database", FAIL, "Waffler's meetings database can't save just now. "
                      + self._db_words(e), {"label": "Restart Waffler", "do": "restart"})
            return
        except Exception as e:  # noqa: BLE001
            self._set("database", FAIL, "Waffler's meetings database can't save just now. " + self._db_words(e),
                      {"label": "Restart Waffler", "do": "restart"})
            return
        problem = self._probe_audio_folder()
        if problem:
            self._set("database", FAIL, problem)
            return
        if notices:
            self._set("database", WARN, "Waffler started a new meetings database because the old one was "
                                        "damaged. The new one opens and saves.")
            return
        self._set("database", OK, "The meetings database opens and saves.")

    def _db_words(self, e: Exception) -> str:
        try:
            words = _engine_mod(self._svc, "recorder").db_trouble(e)
            return words[0].upper() + words[1:] if words else ""
        except Exception:  # noqa: BLE001
            return ""

    def _probe_audio_folder(self) -> str:
        """A small file written, flushed and removed where a meeting's audio
        goes (or the folder above it, when no meeting has made it yet), so a
        disk that refuses writes is found before the meeting. Leaves nothing."""
        folder = self._audio_folder()
        where = folder if folder.exists() else folder.parent
        try:
            with tempfile.NamedTemporaryFile(dir=str(where), prefix=".waffler-check-", delete=True) as f:
                f.write(b"\0" * 65536)
                f.flush()
                with contextlib.suppress(OSError):
                    os.fsync(f.fileno())
        except OSError as e:
            reason = "the disk is full" if getattr(e, "errno", None) == 28 else "it refused"
            return f"Waffler can't save audio where meetings go ({reason})."
        return ""

    def _check_notes(self) -> None:
        settings = self._settings
        if settings.get("auto_enhance", True) is False:
            self._set("notes", OK, "Notes are off: you'll get the transcript, and can ask for notes after.")
            return
        llm = _engine_mod(self._svc, "llm")
        try:
            provider = llm.resolve_provider(settings)
        except Exception:  # noqa: BLE001 - no writer: LLMError "no_key"
            self._set("notes", WARN, "No notes writer is set up. You'll get the transcript; add a key or Waffler "
                                     "Plus for notes.", {"label": "Open Settings", "do": "page", "target": "keys"},
                      kept="No notes writer is set up.")
            return
        name = ENGINE_NAMES.get(provider, provider)
        if provider == "local":
            ready = self.deps.local_writer_ready() if self.deps.local_writer_ready is not None \
                else bool(llm.local_ready())
            if ready:
                self._set("notes", OK, "Notes are written on this computer.")
            else:
                self._set("notes", WARN, "The writing model on this computer isn't ready, so notes may not be "
                                         "written.", {"label": "Open Settings", "do": "page", "target": "keys"})
            return
        host, port = self._writer_address(provider, settings)
        said = name[:1].upper() + name[1:]
        if not host:
            self._set("notes", OK, f"{said} writes your notes.")
            return
        if self._reach(host, port):
            self._set("notes", OK, f"{said} writes your notes, and it's reachable.")
        else:
            self._set("notes", WARN, f"Waffler can't reach {name} just now. Your meeting is still recorded, and "
                                     "the notes are written when it's back.")

    def _writer_address(self, provider: str, settings: dict) -> tuple:
        if provider in PROVIDER_HOSTS:
            return PROVIDER_HOSTS[provider]
        if provider == "custom":
            return _address(settings.get("custom_base_url") or "")
        if provider == "plus":
            try:
                server = self.deps.plus_server() if self.deps.plus_server is not None \
                    else _import("account").server_url()
            except Exception:  # noqa: BLE001
                server = ""
            return _address(server)
        return "", 0

    def _reach(self, host: str, port: int) -> bool:
        if self.deps.connect is not None:
            return bool(self.deps.connect(host, port, REST_CONNECT_TIMEOUT_S))
        return reachable(host, port, REST_CONNECT_TIMEOUT_S)

    def _check_sync(self) -> None:
        try:
            signed = self.deps.signed_in() if self.deps.signed_in is not None \
                else bool(_import("account").sync_credentials())
        except Exception:  # noqa: BLE001
            signed = False
        if not signed:
            self._set("sync", SKIP, "Not signed in: meetings stay on this computer.")
            return
        try:
            state = dict(self.deps.controller.sync_state() or {})
        except Exception:  # noqa: BLE001
            state = {}
        if state.get("syncing"):
            self._set("sync", OK, "Syncing with your account now.")
            return
        if state.get("error"):
            self._set("sync", WARN, str(state["error"]), {"label": "Open Settings", "do": "page",
                                                          "target": "account"})
            return
        at = _seconds_since(state.get("last_synced_at"), self.deps.wall())
        if at is None:
            self._set("sync", OK, "Signed in. Meetings sync with your account every couple of minutes.")
        elif at > SYNC_LATE_S:
            self._set("sync", WARN, f"Last synced with your account {ago_text(at)}.",
                      {"label": "Open Settings", "do": "page", "target": "account"})
        else:
            self._set("sync", OK, f"Synced with your account {ago_text(at)}.")

    def _check_shortcut(self) -> None:
        try:
            info = dict(self.deps.hotkey() or {}) if self.deps.hotkey is not None else {}
        except Exception:  # noqa: BLE001
            info = {}
        if not info:
            self._set("shortcut", SKIP, "Not checked.")
            return
        key = str(info.get("key") or "your hotkey")
        if info.get("alive") is False:
            if info.get("problem") == "accessibility":
                self._set("shortcut", WARN, "Waffler's shortcut isn't working: Accessibility is off for Waffler.",
                          {"label": "Open Settings", "do": "open", "target": "accessibility"})
            else:
                self._set("shortcut", WARN, "Waffler's shortcut isn't getting key presses. Allow Waffler in "
                                            "Input Monitoring.",
                          {"label": "Open Settings", "do": "open", "target": "input_monitoring"}
                          if self.deps.platform == "darwin" else {"label": "Restart Waffler", "do": "restart"})
            return
        if info.get("two_taps") is False:
            self._set("shortcut", OK, "Two taps for a meeting is off. Start meetings from Waffler or its menu.")
            return
        self._set("shortcut", OK, f"Tap {key} twice to start a meeting, and twice to finish.")

    def _check_helpers(self) -> None:
        """The recorder's own parts: its helpers started (the microphone's,
        and the computer sound's where it is recorded), it can save audio,
        and its worker runs."""
        problems = []
        if self._svc is None:
            self._set("helpers", SKIP, "Not checked: meetings couldn't start.")
            return
        worker = getattr(getattr(self._svc, "recorder", None), "_worker", None)
        if worker is not None and not worker.is_alive():
            problems.append("its worker has stopped")
        try:
            audioproc = self._audioproc()
            import numpy as np
            if not audioproc.to_flac(np.zeros(1600, dtype=np.float32)):
                problems.append("it can't save audio")
        except Exception:  # noqa: BLE001
            problems.append("it can't save audio")
        if self._mic_opened is False:
            problems.append("the microphone helper didn't start")
        if self._sound_opened is False and self.items["sound"]["fix"] is None:
            problems.append("the computer-sound helper didn't start")
        if problems:
            self._set("helpers", FAIL, "Waffler's recorder isn't right: " + ", ".join(problems) + ".",
                      {"label": "Restart Waffler", "do": "restart"})
            return
        self._set("helpers", OK, "Waffler's recorder starts and can save audio.")


# ── engine helpers (the real ones; the tests stand in for them) ──────────────

def engine_of(svc, settings: dict) -> dict:
    """Who writes a meeting's words down now: {"kind": "plus" | "local" |
    "cloud" | "none", "name", "id"}. Reads settings and which keys are set;
    asks nobody."""
    tm = _engine_mod(svc, "transcribe")
    if tm.plus_for_now(settings):
        return {"kind": "plus", "name": "Waffler Plus", "id": "plus"}
    if tm.uses_local(settings):
        return {"kind": "local", "name": "this computer", "id": "local"}
    preferred = settings.get("transcribe_provider") or "groq"
    for p in [preferred] + [q for q in ("groq", "openai") if q != preferred]:
        if p in ("groq", "openai") and tm.keys.get_key(p):
            return {"kind": "cloud", "name": ENGINE_NAMES[p], "id": p}
    return {"kind": "none", "name": "", "id": ""}


def _engine_transcribe(svc, audio, settings: dict):
    """A meeting's chunk, written down exactly as the recorder does it
    (meetings/transcribe.transcribe, with the engine's own backend, which is
    None in the app), and which way answered (route.py's mark, read on this
    thread, which ends with the check)."""
    tm = _engine_mod(svc, "transcribe")
    segs = tm.transcribe(audio, settings, backend=getattr(svc, "transcribe_backend", None))
    way = ""
    try:
        marks = _engine_mod(svc, "route")._marks()
        way = (marks.get("heard") or [""])[-1]
        marks["heard"] = []
    except Exception:  # noqa: BLE001
        pass
    return segs, way


def system_unsupported_reason(svc, platform: str = sys.platform) -> str:
    """Why this computer's sound can't be recorded, in a sentence."""
    if platform == "darwin":
        import platform as _pf
        try:
            major = int(_pf.mac_ver()[0].split(".")[0])
        except ValueError:
            major = 0
        if major and major < 13:
            return "This Mac can't record its own sound (it needs macOS 13 or later), so only your microphone " \
                   "is recorded."
        return "Waffler's computer-sound helper is missing from this copy of Waffler. Reinstall Waffler."
    if platform == "win32":
        return "This copy of Waffler can't record your computer's sound. Reinstall Waffler."
    return "This computer can't record its own sound, so only your microphone is recorded."


def _address(url: str) -> tuple:
    try:
        parts = urlsplit(str(url or "").strip())
        host = parts.hostname or ""
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:
        return "", 0
    return (host, port) if host else ("", 0)


def reachable(host: str, port: int, timeout: float = REST_CONNECT_TIMEOUT_S) -> bool:
    """Can a connection be opened to host:port? It is closed at once:
    nothing is sent (no request, no key, no words). Never raises."""
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except (OSError, ValueError):
        return False


def _seconds_since(iso, now: float) -> Optional[float]:
    if not iso:
        return None
    try:
        from datetime import datetime
        return max(0.0, now - datetime.fromisoformat(str(iso)).timestamp())
    except (TypeError, ValueError):
        return None


# ── the app's one check ──────────────────────────────────────────────────────

_lock = threading.Lock()
_current: Optional[Check] = None
_opener: Optional[Callable[[str], None]] = None
# A meeting says it records only once all its sources are open, which can
# take seconds (each capture helper starting). From the moment one begins to
# start (yield_to_meeting) no check starts for this long, so a check never
# opens microphones as a meeting begins.
MEETING_START_S = 15.0
_meeting_at = 0.0


def busy_reason(deps: Deps) -> str:
    """Why a check can't start now, or ""."""
    if _meeting_at and time.monotonic() - _meeting_at < MEETING_START_S:
        return BUSY_MEETING
    try:
        state = deps.controller.state() if deps.controller is not None else {}
        if (state or {}).get("recording"):
            return BUSY_MEETING
    except Exception:  # noqa: BLE001
        pass
    try:
        if deps.dictation_busy():
            return BUSY_DICTATION
    except Exception:  # noqa: BLE001
        pass
    return ""


def start(deps: Deps, origin: str = "settings") -> dict:
    """Start a check, unless one is running, a meeting records or a dictation
    runs. Returns at once with what the page draws."""
    global _current
    with _lock:
        if _current is not None and _current.phase == "running":
            return {**_current.view(), "ok": False, "error": BUSY_CHECK, "reason": "running"}
        why = busy_reason(deps)
        if why:
            return {"ok": False, "error": why, "reason": "busy", "phase": "idle"}
        _current = Check(deps, origin)
        _current.start()
        return _current.view()


def current() -> Optional[Check]:
    return _current


def cancel(wait_s: float = STOP_WAIT_S) -> dict:
    """Stop the running check. Every helper it started is stopped before
    this returns (or within ``wait_s``)."""
    check = _current
    if check is None or check.phase != "running":
        return {"ok": True, "phase": "idle"}
    check.cancel(wait_s)
    return {"ok": True, "phase": check.phase}


def yield_to_meeting(wait_s: float = 1.5) -> None:
    """A meeting is starting (src/meetings_ctl.py start): a running check
    stops, and its test sound has ended before the meeting's own sources
    open, so the sound is never in the meeting; and none starts while the
    meeting's sources open (MEETING_START_S). Under the same lock as
    start(), so a check starting at that moment either gives way here or
    never starts. Never raises."""
    global _meeting_at
    try:
        with _lock:
            _meeting_at = time.monotonic()
            check = _current
        if check is None or check.phase != "running":
            return
        check._cancel.set()
        check._quiet.wait(wait_s)
        check._stop_all()
        check._done.wait(wait_s)
    except Exception:  # noqa: BLE001
        pass


def meeting_start_over() -> None:
    """The meeting's start is over (src/meetings_ctl.py after_recording_start),
    started or not: whether it records decides from now on, so a meeting that
    failed to start never holds a check back (to find out why, say)."""
    global _meeting_at
    with _lock:
        _meeting_at = 0.0


def set_opener(fn: Optional[Callable[[str], None]]) -> None:
    """app.py: how to bring the window up on the check (the menu bar or
    tray item, and the calendar offer's Check button)."""
    global _opener
    _opener = fn


def request_open(origin: str = "menu") -> bool:
    fn = _opener
    if fn is None:
        return False
    try:
        fn(origin)
        return True
    except Exception:  # noqa: BLE001
        return False


def _settings_json(deps: Deps) -> dict:
    try:
        data = deps.read_settings() or {}
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _calendar_available() -> bool:
    try:
        return bool(_import("calendar_events").for_this_computer().available)
    except Exception:  # noqa: BLE001
        return False


def idle_view(deps: Deps) -> dict:
    """What Settings and the panel show before a check: the phrase, the
    warning, the last check, who writes the words down and what that costs,
    and the calendar offer's switch."""
    stored = _settings_json(deps)
    engine = {"kind": "none", "name": "", "id": ""}
    try:
        # Only an engine that is already running (the app starts it a few
        # seconds after it opens): asking how things stand never starts it.
        svc = getattr(deps.controller, "_service", None)
        if svc is not None:
            settings = dict(svc.store.settings())
            engine = dict(deps.engine(settings)) if deps.engine is not None else engine_of(svc, settings)
    except Exception:  # noqa: BLE001
        pass
    cost = ""
    if engine["kind"] == "cloud":
        cost = f"Each check sends about 3 seconds of your voice to {engine['name']} to be written down."
    elif engine["kind"] == "plus":
        cost = "Each check uses about 3 seconds of your Waffler Plus minutes."
    elif engine["kind"] == "local":
        cost = "Each check is written down on this computer. Nothing is sent."
    check = _current
    return {"ok": True, "phase": "idle", "phrase": PHRASE, "warning": SOUND_WARNING, "last": last_check(deps),
            "engine": engine, "cost": cost, "busy": busy_reason(deps),
            "running": bool(check is not None and check.phase == "running"),
            "offer": {"available": _calendar_available(), "on": stored.get(OFFER_SETTING) is True,
                      "calendar_on": stored.get("meeting_calendar") is True}}


def status(deps: Deps) -> dict:
    """The running or last check's view, or the idle view."""
    check = _current
    if check is not None and (check.phase == "running" or
                              (check.phase == "done" and deps.wall() - check.finished_at <= RESULT_KEEP_S)):
        out = check.view()
        if check.phase == "done":           # with what Settings shows: the outcome just kept, the cost, the offer
            idle = idle_view(deps)
            out.update({k: idle[k] for k in ("last", "cost", "engine", "offer", "busy", "warning")})
        return out
    return idle_view(deps)


def fix(deps: Deps, item: str) -> dict:
    """The one button of a line of the latest check: open a Settings pane,
    use the louder microphone, turn computer sound on, restart Waffler. Only
    what that check offered can be done: nothing comes from the page but the
    line's name."""
    check = _current
    if check is None or check.phase != "done" or item not in check.items:
        return {"ok": False, "error": "Check again first."}
    action = check.items[item].get("fix") or {}
    do = action.get("do")
    try:
        if do == "open":
            url = PANES.get(str(action.get("target")), {}).get(deps.platform)
            if not url:
                return {"ok": False, "error": "That can't be opened on this computer."}
            (deps.open_url or _open_url)(url)
            return {"ok": True, "done": "opened"}
        if do == "use_mic" and check._better_mic:
            check._store.set_settings({"mic_device": check._better_mic})
            check._set(item, OK, f"Meetings now use {check._better_mic}. Check again to be sure.")
            deps.log("[check] the louder microphone is now the meetings' one")
            return {"ok": True, "done": "changed", "view": check.view()}
        if do == "system_audio_on":
            check._store.set_settings({"capture_system_audio": True})
            check._set(item, OK, "Recording your computer's sound is on. Check again to be sure.")
            return {"ok": True, "done": "changed", "view": check.view()}
        if do == "restart" and deps.restart is not None:
            deps.restart()
            return {"ok": True, "done": "restarting"}
    except Exception as e:  # noqa: BLE001
        deps.log(f"[check] fix not done: {type(e).__name__}")
        return {"ok": False, "error": "That didn't work. Try again."}
    return {"ok": False, "error": "There's nothing Waffler can do for that from here."}


def _open_url(url: str) -> None:
    if sys.platform == "win32":
        os.startfile(url)        # noqa: S606 - one of PANES, never from the page
    else:
        import subprocess
        subprocess.run(["/usr/bin/open", url], check=False, capture_output=True, timeout=10)


def set_offer(deps: Deps, on) -> dict:
    """The calendar offer's switch, in settings.json."""
    if not isinstance(on, bool):
        return {"ok": False, "error": "That setting can only be on or off."}
    if deps.edit_settings is None:
        return {"ok": False, "error": "That setting can't be changed here."}
    try:
        with deps.edit_settings() as stored:
            stored[OFFER_SETTING] = on
        deps.log(f"[check] offer before calendar meetings: {'on' if on else 'off'}")
        return {"ok": True, "on": on}
    except Exception as e:  # noqa: BLE001
        deps.log(f"[check] offer not changed: {type(e).__name__}")
        return {"ok": False, "error": "That didn't work. Try again."}


def handle(action, args, deps: Deps) -> dict:
    """The window's one call (app.py Api.preflight): "status", "start",
    "cancel", "fix", "offer". Never raises."""
    args = args if isinstance(args, dict) else {}
    try:
        if action == "start":
            return start(deps, str(args.get("origin") or "settings"))
        if action == "cancel":
            return cancel()
        if action == "fix":
            return fix(deps, str(args.get("item") or ""))
        if action == "offer":
            return set_offer(deps, args.get("on"))
        return status(deps)
    except Exception as e:  # noqa: BLE001
        deps.log(f"[check] {action or 'status'} failed: {type(e).__name__}")
        return {"ok": False, "error": "That didn't work. Try again."}
