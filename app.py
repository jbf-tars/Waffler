#!/usr/bin/env python3
"""
Waffler — macOS Desktop UI
Entry point: pywebview window + background hotkey/pipeline thread
"""

import sys
import os

# ── Thread caps, before anything can import NumPy ─────────────────────
# NumPy's OpenBLAS starts an idle worker thread per CPU core the moment it is
# imported, and reserves memory for each. Waffler only uses NumPy for RMS
# sums on short audio buffers, which never touch BLAS. Measured on a 28-thread
# PC: "import numpy" committed 754 MB across 27 threads, against 15 MB and 4
# threads with these set. Both the main process and the overlay paid it. The
# frozen builds also set them in hooks/rthook_thread_caps.py, which runs
# before this file; setdefault keeps any value a user set on purpose.
for _var in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS",
             "VECLIB_MAXIMUM_THREADS"):
    os.environ.setdefault(_var, "1")

# ── Self-check ────────────────────────────────────────────────────────
# `--self-check` asks a build whether every part it needs is inside it
# (src/self_check.py) and prints the answer as JSON. It is handled here, before
# crash.log is opened and before any window, shortcut or connection exists, so
# it can be run against a built app while the person's own Waffler is running.
if '--self-check' in sys.argv:
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "src"))
    import self_check as _self_check
    sys.exit(_self_check.main(sys.argv, root=os.path.dirname(os.path.abspath(__file__))))

# ── Import from Granola, from a terminal ──────────────────────────────
# `--import-granola` runs the import (src/meetings/granola_import.py) against
# the data folder WAFFLER_DATA_DIR names, for looking into a problem; without
# that, only with `--real-data`. It prints counts, never a meeting or a token.
# Handled here for the same reason as --self-check: before crash.log is opened,
# so a refusal leaves the person's own data folder untouched.
if '--import-granola' in sys.argv:
    try:
        from src.meetings import granola_import as _granola_import
    except ImportError:
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "src"))
        from meetings import granola_import as _granola_import
    sys.exit(_granola_import.main(sys.argv))

import io
import json
import queue
import time
import threading
import atexit
import copy
import contextlib
import faulthandler
from pathlib import Path
from datetime import datetime, date

# Enable faulthandler to catch segfaults and write tracebacks to a file
try:
    # Same folder as src/data_paths.data_dir(), which cannot be imported yet
    # because src/ is not on sys.path at this point.
    _crash_path = Path(os.environ.get("WAFFLER_DATA_DIR", "").strip()
                       or Path.home() / ".waffler-hosted") / "crash.log"
    # Capped as app.log is (src/privacy_data.rotate_log, 5 MB): over it, the
    # old one becomes crash.log.1. Here, before it is opened, because it stays
    # open for the life of the app.
    try:
        if _crash_path.stat().st_size > 5 * 1024 * 1024:
            os.replace(_crash_path, _crash_path.with_name("crash.log.1"))
    except OSError:
        pass
    _crash_log = open(_crash_path, "a", encoding="utf-8")
    faulthandler.enable(file=_crash_log)

    def close_crash_log():
        """Close crash log file on shutdown"""
        try:
            _crash_log.close()
        except:
            pass

    atexit.register(close_crash_log)
except Exception:
    faulthandler.enable()

# ── Safe stdout/stderr (Windows cp1252 can't handle emoji — force UTF-8) ──
def _fix_stream(stream):
    """Return a UTF-8 text stream, or a silent fallback."""
    if stream is None or not hasattr(stream, 'write'):
        return io.StringIO()
    try:
        # Python 3.7+ — cleanest: reconfigure existing stream in-place
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8', errors='replace')
            return stream
    except Exception:
        pass
    try:
        # Wrap the underlying binary buffer with UTF-8
        if hasattr(stream, 'buffer'):
            return io.TextIOWrapper(stream.buffer, encoding='utf-8', errors='replace')
    except Exception:
        pass
    return io.StringIO()

sys.stdout = _fix_stream(sys.stdout)
sys.stderr = _fix_stream(sys.stderr)

# ── Path setup ─────────────────────────────────────────────────────────
PROJECT_ROOT = Path(__file__).parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))


# ── Overlay Mode Handler ──────────────────────────────────────────────
# When launched with --overlay flag, run the overlay subprocess instead
# of the main app. This allows PyInstaller to freeze both entry points.
# It runs BEFORE the main app's imports on purpose: the overlay needs only
# its UI toolkit (Tk on Windows, AppKit on a Mac), but it used to import
# pywebview, NumPy, sounddevice and the OpenAI and Groq SDKs first, which
# cost it about a second of start-up and the same memory as the main process.
# The meeting's microphone is a process of its own too (src/meeting_mic.py).
# So is the connector Claude starts to read meetings and dictations
# (src/claude_connector.py): only protocol messages may reach its stdout.
if '--mcp' in sys.argv:
    try:
        from src import claude_connector as _claude_connector
    except ImportError:
        import claude_connector as _claude_connector
    sys.exit(_claude_connector.main())

if '--meeting-mic' in sys.argv:
    try:
        from src import meeting_mic as _meeting_mic
    except ImportError:
        import meeting_mic as _meeting_mic
    sys.exit(_meeting_mic.main())

if '--overlay' in sys.argv:
    import platform as _plat
    if _plat.system() == "Windows":
        import overlay_process_windows
        overlay_process_windows.main()
    else:
        import overlay_process
        overlay_process.main()
    sys.exit(0)

import webview

from config import Config
from audio import AudioRecorder, AudioWedged
import platform as _platform
if _platform.system() == "Windows":
    from windows_hotkey import WindowsHotkeyListener
else:
    from smart_hotkey import SmartHotkeyListener
from transcribe_whisper import WhisperTranscriber, _speech_seconds
from style_openai import OpenAIStyler
from clipboard import ClipboardManager
import pasteboard as _pasteboard
import paste_order as _paste_order
import provider_link as _provider_link
import text_context as _text_context
from overlay import RecordingOverlay
from permissions_manager import PermissionsManager
from audio_devices import (
    list_input_devices,
    get_selected_device_index,
)
from app_detection import get_active_app
from log_util import transcript_for_log
from atomic_json import write_json_atomic, read_json_for_update
import pipeline_watchdog as _pw
import unsent as _unsent
import tray_state as _tray_state
import quit_flow as _quit_flow
import safe_exit as _safe_exit
import first_run as _first_run
import journal_data as _journal
import stats_insights as _stats_insights
import recent_audio as _recent_audio
import privacy_data as _privacy
import bridge_gate as _bridge_gate
import cleanup_pause as _cleanup_pause
import languages as _languages
import mac_permissions as _mac_perms
import snippets as _snippets
import style_layer as _style_layer
import spelling as _spelling
import notifier as _notifier
import pill as _pill
import sounds as _sound_cues
import hold_hint as _hold_hint
import take_limit as _take_limit
import take_guard as _take_guard
import double_tap as _double_tap
import usage_log as _usage_log
import history_ids as _history_ids
import history_meta as _history_meta
import history_ops as _history_ops
import history_export as _history_export
import history_edit as _history_edit
import activity_gate as _activity_gate
import export_files as _export_files
import dictionary as _dictionary
import vocab_rank as _vocab_rank
import vocab_review as _vocab_review
import vocab_sync as _vocab_sync
try:                    # Loose Ends (src/loose_ends_app.py): never stops Waffler starting
    import loose_ends_app as _loose_ends
except Exception:       # noqa: BLE001
    _loose_ends = None
try:                    # Check before a meeting (src/preflight.py): never stops Waffler starting
    import preflight as _preflight
except Exception:       # noqa: BLE001
    _preflight = None
import snippets_io as _snippets_io
import table_io as _table_io
import transcribe_whisper as _transcribe_whisper
import transcribe_parts as _transcribe_parts
import local_stt as _local_stt
import local_llm as _local_llm
import gpu_pack as _gpu_pack
import take_marker as _take_marker
import take_spool as _take_spool
import action_hotkeys as _action_hotkeys
import transforms as _transforms
import transform_action as _transform_action
import command_mode as _command_mode
import command_action as _command_action
import try_it as _try_it
import user_messages as _user_messages
import net_health as _net_health
import mic_devices as _mic_devices
import mic_ranking as _mic_ranking
import mic_hotplug as _mic_hotplug
import mic_supervisor as _mic_supervisor
import quiet_mic as _quiet_mic
import audio_guard as _audio_guard
import wedge_recovery as _wedge_recovery
import idle_pill as _idle_pill
from login_item import LoginItem, HIDDEN_FLAG as _HIDDEN_FLAG
from user_messages import (
    CLIPBOARD_CHOICE_UNKNOWN,
    DOWNLOAD_PAGE,
    SOUNDS_UNKNOWN,
    TIPS_UNKNOWN,
    UPDATE_DOWNLOAD_FAILED,
    UPDATE_INSTALL_FAILED,
    UPDATE_NO_INSTALLER,
    UPDATE_WAITING,
    UPDATE_WAITING_MEETING,
    RESTART_WAITING_MEETING,
    MEETING_SAVING_HEADING,
    MEETING_SAVING_BODY,
    EDIT_EMPTY,
    EDIT_FAILED,
    EDIT_NOT_EDITABLE,
    EDIT_NOT_FOUND,
    EDIT_TOO_LONG,
    EXPORT_FAILED,
    EXPORT_FORMAT_UNKNOWN,
    IMPORT_FAILED,
    SNIPPETS_EXPORT_EMPTY,
    VOCAB_EXPORT_EMPTY,
    classify_request_error,
    cleanup_skipped_message,
    hold_hint_message,
    key_check_error,
    last_transcript_title,
    key_refused_message,
    limit_reached_message,
    paste_timed_out_message,
    update_check_error,
)


# ── Data Directory ────────────────────────────────────────────────────
def get_data_directory():
    """Get the data directory for Waffler (~/.waffler-hosted/, or
    $WAFFLER_DATA_DIR when set; see src/data_paths.py)."""
    from data_paths import data_dir as _resolve_data_dir
    from data_paths import keep_private as _keep_private
    data_dir = _resolve_data_dir()
    data_dir.mkdir(parents=True, exist_ok=True)
    _keep_private(data_dir)                 # owner only: transcripts, recordings, the log
    return data_dir


# ── History File ──────────────────────────────────────────────────────
DATA_DIR = get_data_directory()
HISTORY_FILE = DATA_DIR / "history.json"
USAGE_FILE = DATA_DIR / "usage.json"          # the older record; moved into the next one
USAGE_LOG_FILE = DATA_DIR / _usage_log.FILE   # usage.jsonl: one row per line

# Serialises the load→append→save read-modify-write on history.json. The file
# write itself is atomic (os.replace), but the read-modify-write around it is
# not — two threads (a processing thread + clear_history from the JS bridge,
# or two overlapping recordings) could otherwise interleave and lose entries.
_history_lock = threading.Lock()
# The same for usage.json: a dictation and a Try again (or a superseded
# dictation still finishing) can record usage at the same moment.
_usage_lock = threading.Lock()
# And for settings.json, which bridge calls on separate threads read,
# change and save (see Api._editing_settings).
_settings_lock = threading.RLock()
# And for snippets.json: the page saves the whole list on every change.
_snippets_lock = threading.Lock()

# ── Pricing ────────────────────────────────────────────────────────────────
# Rates are keyed by the MODEL actually called, not merely by provider. The old
# constants had drifted from what the app runs, in both directions, so the
# Usage panel was confidently wrong:
#
#   * Groq cleanup priced as Llama 3.3 70B ($0.59/$0.79) long after the app
#     moved to openai/gpt-oss-120b ($0.15/$0.60): overstated about 4x.
#   * Groq transcription used $0.168/hour against a published $0.111/hour.
#   * OpenAI cleanup used gpt-4o-mini rates while the app calls gpt-4.1-mini  # doc-drift-ok (the superseded rate)
#     ($0.40/$1.60): understated about 2.7x.
#   * OpenAI transcription used whisper-1's $0.006/min while the app calls
#     gpt-4o-mini-transcribe at $0.003/min: overstated 2x.
#   * Cerebras had no branch at all and was billed at OpenAI's rates.
#
# OpenAI retires both of the backup's models (gpt-4.1-mini on 14 January 2027,
# gpt-4o-mini-transcribe on 26 February 2027), so the backup now calls the
# replacements OpenAI names, priced below. Rows already recorded keep the
# model and price they were billed at (scripts/recost_usage.py leaves a row
# billed as another model alone).
#
# Each entry records where the figure came from and when it was checked, so a
# stale rate is distinguishable from a current one. `verified` is False where
# the provider publishes no per-token rate; the UI shows those as estimates
# rather than implying precision we do not have.
_RATES_CHECKED = "2026-11-03"

MODEL_RATES = {
    "groq": {
        "gpt":     {"model": "openai/gpt-oss-120b", "in_per_1m": 0.15,
                    "out_per_1m": 0.60, "verified": True,
                    "source": "console.groq.com/docs/models"},
        # Groq bills every transcription request as at least 10 seconds of
        # audio: "Minimum Billed Length: 10 seconds. If you submit a request
        # less than this, you will still be billed for 10 seconds."
        # (console.groq.com/docs/speech-to-text, checked 2026-09-25). A 3 s
        # dictation is therefore billed as 10 s. _usage_cost applies this to
        # the cost only; the stored duration_seconds stays the real length.
        "whisper": {"model": "whisper-large-v3", "per_hour": 0.111,
                    "min_billed_seconds": 10.0,
                    "min_billed_source": "console.groq.com/docs/speech-to-text",
                    "verified": True, "source": "console.groq.com/docs/models"},
    },
    "openai": {
        # gpt-6-luna, standard tier: $0.10 in, $0.50 out per 1M tokens
        # (developers.openai.com/api/docs/pricing, checked 2026-11-03).
        "gpt":     {"model": "gpt-6-luna", "in_per_1m": 0.10,
                    "out_per_1m": 0.50, "verified": True,
                    "source": "developers.openai.com/api/docs/pricing"},
        # No minimum here on purpose: OpenAI's pricing page lists
        # gpt-transcribe at an estimated $0.0045/min (checked 2026-11-03) and
        # documents no minimum billed length per request.
        "whisper": {"model": "gpt-transcribe", "per_minute": 0.0045,
                    "verified": True,
                    "source": "developers.openai.com/api/docs/pricing"},
    },
    # Waffler Plus: the account service does the work, on the plan. Nothing
    # is spent on the person's own keys.
    "plus": {
        "whisper": {"model": "waffler-plus", "per_minute": 0.0, "verified": True,
                    "source": "the account's plan"},
    },
    # The model on this computer (src/local_stt.py, src/local_llm.py): no key
    # and no bill. Recorded as "local"; "ondevice" is the styler's word for
    # the same. Before 4.0.1 neither was here, so _rate_for fell back to
    # OpenAI's rate and a dictation done on this computer was logged as if it
    # had cost money (get_usage_stats leaves those older rows out of totals).
    "local": {
        "whisper": {"model": "on this computer", "per_minute": 0.0, "verified": True,
                    "source": "this computer"},
        "gpt":     {"model": "on this computer", "in_per_1m": 0.0, "out_per_1m": 0.0,
                    "verified": True, "source": "this computer"},
    },
    "ondevice": {
        "whisper": {"model": "on this computer", "per_minute": 0.0, "verified": True,
                    "source": "this computer"},
        "gpt":     {"model": "on this computer", "in_per_1m": 0.0, "out_per_1m": 0.0,
                    "verified": True, "source": "this computer"},
    },
    "cerebras": {
        # Cerebras now publishes its gpt-oss-120b rate: $0.35 in, $0.75 out
        # (inference-docs.cerebras.ai/models/openai-oss, checked 2026-10-29).
        # Until 3.16.3 it published none, and the same model's Groq rate
        # ($0.15/$0.60) stood in as an estimate: rows priced that way say
        # rate_verified False, and older rows with no flag are estimates too
        # (_entry_rate_is_estimate).
        "gpt":     {"model": "gpt-oss-120b", "in_per_1m": 0.35,
                    "out_per_1m": 0.75, "verified": True,
                    "source": "inference-docs.cerebras.ai/models/openai-oss"},
    },
}


def _rate_for(provider: str, kind: str) -> dict:
    """Rate spec for a provider/kind, falling back to OpenAI's published rate."""
    return (MODEL_RATES.get(provider, {}).get(kind)
            or MODEL_RATES["openai"].get(kind, {}))


def _usage_cost(rate: dict, entry_type: str, duration_seconds: float = None,
                input_tokens: int = 0, output_tokens: int = 0) -> float:
    """Dollar cost of one API call under ``rate`` (a MODEL_RATES entry).

    Pure arithmetic, separate from record_usage so the tests and
    scripts/recost_usage.py price an entry exactly the way the app does.
    """
    if entry_type == "whisper":
        if not duration_seconds or duration_seconds <= 0:
            return 0.0
        # A provider's per-request minimum (Groq: 10 s) is what it bills, so
        # it is what the cost uses, even though the clip was shorter.
        billed = max(float(duration_seconds),
                     float(rate.get("min_billed_seconds", 0.0)))
        if "per_hour" in rate:
            return billed / 3600.0 * rate["per_hour"]
        return billed / 60.0 * rate.get("per_minute", 0.0)
    if entry_type == "gpt":
        return ((input_tokens / 1_000_000) * rate.get("in_per_1m", 0.0)
                + (output_tokens / 1_000_000) * rate.get("out_per_1m", 0.0))
    return 0.0


def _heard_by(info, backend: str = "") -> str:
    """Who turned a recording into words, for its usage entry: the provider
    that answered (``_last_cloud_provider``), not the one asked first. When
    Groq refused and OpenAI answered, the entry said Groq, at Groq's price.
    ``backend``: the engine set up, when the recording's own is not known."""
    info = info or {}
    name = info.get("_last_cloud_provider") or info.get("backend") or backend or "groq"
    return {"api": "openai", "mlx": "local", "faster": "local"}.get(name, name)


def _entry_rate_is_estimate(entry: dict) -> bool:
    """True when a usage entry's cost rests on an unpublished (estimated) rate.

    Entries written since 3.14.95 carry ``rate_verified``. Older ones do not,
    so for those the current rate table decides, except Cerebras: those rows
    were priced before Cerebras published a rate (3.16.3), so they are
    estimates whatever the table says now.
    """
    if "rate_verified" in entry:
        return not entry["rate_verified"]
    provider = (entry.get("provider") or "openai").lower()
    if provider == "cerebras":
        return True
    return not _rate_for(provider, entry.get("type") or "gpt").get("verified", False)


def ensure_data_dir():
    """Ensure the data directory exists"""
    DATA_DIR.mkdir(parents=True, exist_ok=True)


def load_history() -> list:
    """history.json for reading (the Journal, counts, exports). [] when it
    is missing or cannot be read. Never use this before a save_history: use
    _load_history_for_update, which will not let a failed read empty it."""
    ensure_data_dir()
    if not HISTORY_FILE.exists():
        return []
    try:
        with open(HISTORY_FILE, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
            return data if isinstance(data, list) else []
    except Exception:
        return []


def _load_history_for_update() -> list:
    """history.json before it is rewritten. Call with _history_lock held.

    A file that cannot be parsed is kept as history.unreadable-<time>.json
    instead of being replaced by one new entry. One that cannot be opened
    (locked by antivirus, backup or sync software) raises, so nothing is
    written; on the dictation path append_history_safely then returns False
    and the words are still pasted."""
    ensure_data_dir()
    history, kept = read_json_for_update(HISTORY_FILE, list)
    if kept is not None:
        _log_to_file(f"[history] history.json could not be read; kept as {kept.name}")
    return history


def save_history(history: list):
    """Save transcription history with an atomic write. The replace is
    retried while another handle briefly locks the file (Windows)."""
    ensure_data_dir()
    write_json_atomic(HISTORY_FILE, history)


def _typing_wpm_setting() -> int:
    """The typing speed in settings.json (Settings, Usage), for the
    minutes-saved estimate; 40 when it is missing or unreadable."""
    try:
        sf = DATA_DIR / "settings.json"
        stored = json.loads(sf.read_text(encoding="utf-8-sig")) if sf.exists() else {}
    except Exception:
        return _stats_insights.TYPING_WPM_DEFAULT
    return _stats_insights.typing_wpm_of(stored)


# The parsed history and its counts, kept until history.json changes
# (src/journal_data.py). The window asks for pages and counts often; it
# used to read and rescan the whole file every time. Older entries borrow
# their speaking speed from quality.jsonl (seconds of speech, no words).
_history_cache = _journal.HistoryCache(HISTORY_FILE, load_history,
                                       quality_path=lambda: DATA_DIR / "quality.jsonl",
                                       typing_wpm=_typing_wpm_setting)

def _vocab_usage_counts() -> dict:
    """{word: dictations it corrected}, from the Journal, for ranking a
    Vocabulary too long to send as a speech prompt (src/vocab_rank.py)."""
    by_entry = _history_cache.vocab_usage()["by_entry"]
    return {k: v.get("count", 0) for k, v in by_entry.items()}


_transcribe_whisper.set_vocab_usage_source(_vocab_usage_counts)
# The review list and the shared Vocabulary log a failure's kind, never a word.
# _log_to_file is defined far below; looked up when called, not when this line runs.
_vocab_review.set_log(lambda msg: _log_to_file(msg))
_vocab_sync.set_log(lambda msg: _log_to_file(msg))

# Vocabulary, Try a sentence: the longest text it takes.
TRY_VOCAB_MAX_CHARS = 2000


# History retention (Settings, Privacy and data; src/privacy_data.py). Keep
# everything unless the user chose 30, 90 or 365 days. Applied at start-up,
# when the choice changes, and once a day on the next dictation.
_history_retention_day = None


def _history_keep_days() -> int:
    """The chosen retention from settings.json; 0 (keep all) if unreadable."""
    try:
        sf = DATA_DIR / "settings.json"
        stored = json.loads(sf.read_text(encoding="utf-8-sig")) if sf.exists() else {}
    except Exception:
        return 0
    return _privacy.history_keep_days(stored if isinstance(stored, dict) else {})


def _retain_history(history: list, force: bool = False) -> list:
    """History without the dictations older than the chosen retention.
    Runs once a day unless forced. Call with _history_lock held."""
    global _history_retention_day
    today = datetime.now().date()
    if not force and _history_retention_day == today:
        return history
    _history_retention_day = today
    days = _history_keep_days()
    kept, removed = _privacy.prune_history(history, days)
    if removed:
        _log_to_file(f"[history] {removed} dictation(s) older than {days} days removed "
                     f"(Settings, Privacy and data)")
    return kept


def append_history(item: dict):
    """Atomically append one entry to history.json. Use this instead of a bare
    load→append→save so concurrent writers don't clobber each other."""
    with _history_lock:
        history = _retain_history(_load_history_for_update())
        # Every new entry gets an id (src/history_ids.py). The caller's own
        # dict gets it, so the window is told about the entry with its id.
        _history_ids.stamp(item, history)
        history.append(item)
        save_history(history)


# ── Usage Tracking ──────────────────────────────────────────────────────
def load_usage() -> list:
    """Every usage row, oldest first (src/usage_log.py). A usage.json from
    from an older Waffler is moved into usage.jsonl first, once."""
    ensure_data_dir()
    try:
        if USAGE_FILE.exists():
            with _usage_lock:
                _usage_log.try_import_legacy(USAGE_FILE, USAGE_LOG_FILE, _log_to_file)
        return _usage_log.read(USAGE_LOG_FILE)
    except Exception:
        return []


def save_usage(usage: list):
    """Replace the whole usage record (Settings, reset). The write is atomic
    and the replace is retried while another handle briefly locks the file
    (Windows). Not for the dictation path: record_usage adds one row."""
    ensure_data_dir()
    with _usage_lock:
        # An old usage.json goes first, or the next read would bring it back.
        _usage_log.try_import_legacy(USAGE_FILE, USAGE_LOG_FILE, _log_to_file)
        _usage_log.write_all(USAGE_LOG_FILE, usage)


def _move_old_usage():
    """Start-up: move an older usage.json into usage.jsonl (src/usage_log.py)
    on a thread of its own, so that no dictation pays for it. Safe to stop at
    any point and to repeat; logs counts only."""
    try:
        if USAGE_FILE.exists():
            with _usage_lock:
                _usage_log.try_import_legacy(USAGE_FILE, USAGE_LOG_FILE, _log_to_file)
    except Exception as e:
        _log_to_file(f"[usage] move at start-up failed: {type(e).__name__}")


def _recover_interrupted_takes():
    """Start-up: a take that was being turned into text when Waffler last
    stopped (a crash, a power cut, a force quit) comes back as a Not sent card
    with Try again, if its recording was kept (src/take_marker.py). The usual
    case, no mark, costs one file check. Never raises; logs counts only.

    Returns the copies written while those takes recorded (src/take_spool.py)
    that the mark names: they are the same takes, and _recover_spooled_takes
    must not bring them back a second time."""
    covered = set()
    try:
        if not (DATA_DIR / _take_marker.FILE).exists():
            return covered
        found, done, spools = _take_marker.recover_outcome(DATA_DIR, load_history(), _log_to_file)
        saved = True
        for entry in found:
            saved = append_history_safely(entry) and saved
        if saved:
            # What the mark held is dealt with, except a take whose recording
            # could not be copied: its mark stays, and the next start tries
            # again. If a card could not be saved the whole mark stays (a take
            # already in the Journal is not added twice). Only the spooled
            # copies of takes brought back are the same takes as these cards.
            covered = spools
            _take_marker.forget_names(DATA_DIR, done)
        _log_to_file(f"[marker] {len(found)} interrupted take(s) came back as Not sent cards")
    except Exception as e:
        _log_to_file(f"[marker] recovery skipped: {type(e).__name__}")
    return covered


def _recover_spooled_takes(covered=()) -> int:
    """Start-up: a take Waffler was stopped in the middle of RECORDING (a
    crash, a power cut, a force quit while the key was held) comes back as a
    Not sent card with its audio and Try again (src/take_spool.py). ``covered``
    are spooled takes the take marker has already brought back from their
    kept recording: they are removed, not brought back twice. A take with no
    speech in it (the crash came straight after the press) is removed
    quietly. With Recent recordings now off, a left take is deleted, not
    recovered: off, Waffler promises a dictation "can't be redone or
    recovered". Returns how many cards were added. The usual case, nothing
    spooled, costs one folder check. Never raises; logs counts only."""
    made = 0
    try:
        _take_spool.sweep(DATA_DIR)      # what an earlier removal left behind
        ids = _take_spool.pending(DATA_DIR)
        if not ids:
            return 0
        try:
            stored = json.loads((DATA_DIR / "settings.json").read_text(encoding="utf-8-sig"))
        except Exception:
            stored = {}
        if not _recent_audio.enabled(stored if isinstance(stored, dict) else {}):
            gone = _take_spool.delete_all(DATA_DIR)
            _log_to_file(f"[spool] {gone} unfinished take(s) deleted, not recovered "
                         f"(Recent recordings is off)")
            return 0
        covered = set(covered or ())
        quiet = 0
        for take_id in ids:
            if take_id in covered:
                _take_spool.remove(DATA_DIR, take_id)
                continue
            got = _take_spool.assemble(DATA_DIR, take_id)
            if got is None:
                if _take_spool.too_old(take_id):
                    _take_spool.remove(DATA_DIR, take_id)
                continue
            wav, manifest = got
            try:
                speech = _speech_seconds(wav) if wav else 0.0
            except Exception:
                speech = _MIN_TAP_SPEECH_S     # can't tell: keep it rather than lose it
            if speech < _MIN_TAP_SPEECH_S:
                _take_spool.remove(DATA_DIR, take_id)
                quiet += 1
                continue
            entry = _take_spool.recovery_card(DATA_DIR, take_id, wav, manifest)
            if entry is None:
                _log_to_file("[spool] an unfinished take could not be kept; tried again next start")
                continue
            try:
                entry.update(_history_meta.take_fields(
                    audio_seconds=_take_spool.seconds_of(wav, manifest),
                    app=manifest.get("app"), app_bundle=manifest.get("app_bundle"),
                    category=manifest.get("category")))
            except Exception:
                pass            # the card matters more than its details
            if append_history_safely(entry):
                _take_spool.remove(DATA_DIR, take_id)
                made += 1
        _log_to_file(f"[spool] {made} take(s) cut short while recording came back as Not sent "
                     f"cards ({quiet} with no speech removed)")
    except Exception as e:
        _log_to_file(f"[spool] recovery skipped: {type(e).__name__}")
    return made


def record_usage(entry_type: str, duration_seconds: float = None,
                 input_tokens: int = 0, output_tokens: int = 0,
                 provider: str = "openai", purpose: str = None):
    """Record an API usage entry with cost calculation. ``purpose`` names a
    feature other than dictation ("transform", "command"): its rows are priced
    like any other but are not a dictation (see get_usage_stats)."""
    rate = _rate_for(provider, entry_type)
    cost_usd = _usage_cost(rate, entry_type, duration_seconds,
                           input_tokens, output_tokens)

    entry = {
        "timestamp": datetime.now().isoformat(timespec="seconds"),
        "type": entry_type,
        "provider": provider,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cost_usd": round(cost_usd, 6),
        # Which model this was billed as, and whether the rate is published.
        # Historic rows lack these, which is why old Cerebras entries cannot
        # be recomputed with confidence.
        "model": rate.get("model", ""),
        "rate_verified": bool(rate.get("verified", False)),
    }
    if duration_seconds is not None:
        entry["duration_seconds"] = round(duration_seconds, 3)
    if purpose:
        entry["purpose"] = str(purpose)

    # One line added to the end of usage.jsonl: the cost does not grow with
    # the record (it used to rewrite the whole file, twice per dictation,
    # before the paste). An old usage.json is moved in first, once.
    with _usage_lock:
        ensure_data_dir()
        _usage_log.try_import_legacy(USAGE_FILE, USAGE_LOG_FILE, _log_to_file)
        _usage_log.append(USAGE_LOG_FILE, entry)
    return entry


# ── Bookkeeping on the dictation path ─────────────────────────────────────
# Usage and history are records ABOUT a dictation. Neither may fail one.
# A usage.json write that raised used to fall into _process's generic
# handler: no paste, a "Something went wrong" toast, and the words only on
# the clipboard. A history.json failure after the paste then overwrote the
# clipboard with the raw transcript. "Access is denied" did this to 6 real
# dictations.

def record_usage_safely(*args, **kwargs):
    """record_usage for the dictation path: logs a failure, never raises."""
    try:
        return record_usage(*args, **kwargs)
    except Exception as e:
        _log_to_file(f"[usage] not recorded ({type(e).__name__}: {e})")
        return None


def _use_new_key_now(provider: str, key: str) -> None:
    """A key just saved in Settings, used from the next dictation with no
    restart: the running transcriber and styler make their client for
    ``provider`` ("groq", "cerebras") again with it (set_<provider>_key).
    Before, a Groq or Cerebras key waited for a restart, and a revoked old
    key went on being used. One part failing does not stop the other; the
    log names the part, never the key."""
    pipeline = globals().get("_pipeline")
    if not pipeline:
        return
    for name in ("transcriber", "styler"):
        give = getattr(getattr(pipeline, name, None), f"set_{provider}_key", None)
        if not callable(give):
            continue
        try:
            give(key)
        except Exception as e:
            _log_to_file(f"[keys] the {name} could not use the new {provider} key at once: {type(e).__name__}")


def _own_window_in_front() -> bool:
    """Is the app in front Waffler itself? A transform or a command run on text
    in Waffler's own window (Settings, "Try it here", with the box's text
    selected and the real shortcut pressed) puts its result in the box and
    says nothing more: no message over the window, nothing in the Journal
    (src/transform_action.py, src/command_action.py). Never raises; when it
    cannot be told, no."""
    try:
        front = _text_context.front_pid()
        return bool(front) and front == os.getpid()
    except Exception as e:
        _log_to_file(f"[context] could not tell whose window is in front: {type(e).__name__}")
        return False


def _words_kept_message(on_clipboard: bool, in_journal: bool, pasted: bool = False) -> str:
    """The error toast's sentence, from where the words really are. After a
    paste that went in, the clipboard is the user's own again (it is put
    back), so the words are in their app and the Journal."""
    if pasted:
        return ("Your text was pasted and is in the Journal." if in_journal
                else "Your text was pasted.")
    if on_clipboard and in_journal:
        return "Your words are on the clipboard and in the Journal."
    if on_clipboard:
        return "Your words are on the clipboard."
    if in_journal:
        return "Your words are in the Journal."
    return "That dictation didn't go through. Please try again."


# "Restart Waffler" asked during a meeting waits for it (Api.restart_app).
_restart_deferred = [False]


def _relaunch_and_exit():
    """Start a new Waffler that opens once this one has gone, then end this
    one through the safe stop (Api.restart_app says why each platform does
    it this way). Raises when the new one could not be started."""
    import subprocess
    import sys
    # Saved before the new one starts: on Windows it starts at once and would
    # find this one still holding the single-instance lock.
    _safe_stop.run()
    if _platform.system() == "Darwin":
        from pathlib import Path
        p = Path(sys.executable)
        # Walk up to the .app bundle: typically
        # /Applications/Waffler.app/Contents/MacOS/Waffler
        for _ in range(5):
            if p.suffix == ".app":
                break
            p = p.parent

        if p.suffix == ".app":
            # Detached "wait for parent to die, then relaunch" shell.
            # Escape single quotes in the bundle path so paths
            # containing apostrophes (rare but possible) survive.
            bundle_path = str(p).replace("'", "'\\''")
            parent_pid = os.getpid()
            script = (
                f"while kill -0 {parent_pid} 2>/dev/null; "
                f"do sleep 0.1; done; "
                f"/usr/bin/open -n '{bundle_path}'"
            )
            subprocess.Popen(
                ["/bin/sh", "-c", script],
                start_new_session=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        else:
            # Source-run fallback: just re-exec ourselves immediately.
            subprocess.Popen([sys.executable] + sys.argv)
    else:  # Windows / Linux
        subprocess.Popen([sys.executable] + sys.argv[1:])

    # Quit promptly. On macOS the detached shell is already
    # watching for us to die, so the sooner we go the faster the
    # new instance launches. The 250ms delay just lets the IPC
    # response flush back to the JS side first.
    def _quit_after():
        import time
        time.sleep(0.25)
        _safe_stop.exit(0)
    threading.Thread(target=_quit_after, daemon=True).start()


def _update_would_interrupt(pipeline) -> str:
    """What a restart to update would cut off, or "" when nothing would:
    a recording, a dictation still being processed, a paste still putting
    the user's clipboard back (a dictation ends before that), or a Not sent
    recording being sent."""
    if pipeline is None:
        return ""
    try:
        if getattr(pipeline, "is_recording", False):
            return "recording"
        watchdog = getattr(pipeline, "_watchdog", None)
        if watchdog is not None and watchdog.active():
            return "a dictation is being processed"
        rewrite = getattr(pipeline, "_transforms", None)
        if rewrite is not None and rewrite.busy():
            return "a transform is running"
        spoken = getattr(pipeline, "_commands", None)
        if spoken is not None and spoken.busy():
            return "a command is running"
        pasting = getattr(getattr(pipeline, "clipboard", None), "paste_in_progress", None)
        if pasting is not None and pasting():
            return "a paste is putting the clipboard back"
        for name in ("_drain_lock", "_unsent_lock"):
            lock = getattr(pipeline, name, None)
            if lock is not None and lock.locked():
                return "a recording is being sent"
    except Exception:
        return ""
    return ""


def append_history_safely(item: dict) -> bool:
    """append_history for the dictation path: True when saved. Logs a
    failure and returns False instead of raising."""
    try:
        append_history(item)
    except Exception as e:
        _log_to_file(f"[history] not saved ({type(e).__name__}: {e})")
        return False
    try:                # Loose Ends (src/loose_ends_app.py) reads it on its own thread
        _loose_ends.after_dictation(item)
    except Exception:   # noqa: BLE001 - never touches the dictation
        pass
    return True


def _loose_ends_call(name: str, *args):
    """One call into Loose Ends (src/loose_ends_app.py), guarded: a failure
    there never touches a dictation, a meeting or the window."""
    try:
        if _loose_ends is not None:
            return getattr(_loose_ends, name)(*args)
    except Exception:   # noqa: BLE001
        pass
    return None


# ── PyWebView API ─────────────────────────────────────────────────────
# ── Meetings (src/meetings_ctl.py, src/meetings) ────────────────────────────
_meetings = None
_meetings_lock = threading.Lock()


def _get_meetings():
    """The meetings controller, made on first use."""
    global _meetings
    with _meetings_lock:
        if _meetings is None:
            try:
                from src.meetings_ctl import MeetingsController
            except ImportError:
                from meetings_ctl import MeetingsController
            _meetings = MeetingsController(log=_log_to_file, on_change=_meetings_changed,
                                           on_account_change=_account_changed)
            atexit.register(_meetings.shutdown)   # a last resort: every way out runs _safe_stop first
        return _meetings


def _warm_up_meetings(delay_s: float = 3.0) -> None:
    """At start, a little after the window: the meetings engine starts in the
    background (src/meetings_ctl.py warm_up), so a meeting Waffler closed in
    the middle of is finished, and anything waiting is tried again, even if
    the Meetings tab is never opened."""
    def run():
        time.sleep(delay_s)
        try:
            _get_meetings().warm_up()
        except Exception as e:  # noqa: BLE001
            _log_to_file(f"[meetings] warm-up skipped: {type(e).__name__}")
    threading.Thread(target=run, daemon=True, name="MeetingsWarmUp").start()


def _tell_meeting_saving():
    """Quitting during a meeting: the small pill says why Waffler takes a
    moment. The pill is its own process, so it shows while this one saves."""
    if _pipeline is not None:
        _pipeline._show_toast_safe("info", MEETING_SAVING_HEADING, MEETING_SAVING_BODY,
                                   timeout=int(_safe_exit.MEETING_SAVE_S))


# Every way Waffler ends (quit, update, restart, a signal) runs this first: a
# meeting still recording is stopped and saved (src/safe_exit.py). Meetings
# never opened are left unopened.
_safe_stop = _safe_exit.SafeStop(lambda: _meetings, log=lambda msg: _log_to_file(msg),
                                 tell_user=_tell_meeting_saving)


def _meetings_changed():
    """The list or the recording state changed: tell the page and the menu bar."""
    try:
        _post_js("window.waffler_meetings_changed && window.waffler_meetings_changed()")
    except Exception:
        pass
    _meeting_menubar_sync()


# ── Import audio's converter on Windows (src/audio_decoder_pack.py) ─────────
# An LGPL FFmpeg, fetched the first time a file soundfile cannot read is
# imported. The import that finds it missing waits while the window asks
# (ui/decoder.js), then carries on with the same file once it is here.
_decoder_offer_obj = None


def _decoder_pack():
    try:
        from src import audio_decoder_pack
    except ImportError:
        import audio_decoder_pack
    return audio_decoder_pack


def _decoder_offer():
    global _decoder_offer_obj
    if _decoder_offer_obj is None:
        _decoder_offer_obj = _decoder_pack().Offer()
    return _decoder_offer_obj


def _decoder_wanted(method, path, result) -> bool:
    """An import refused because the converter is not here yet (Windows)."""
    body = result.get("body") if isinstance(result, dict) else None
    return (str(method).upper() == "POST" and str(path).split("?")[0].strip("/") == "import"
            and result.get("status") == 400 and isinstance(body, dict)
            and body.get("reason") == "needs_download" and _decoder_pack().supported())


def _import_with_decoder(handle, method, path):
    """The page's call, made again with the same file once the converter is here."""
    result = handle()
    if _decoder_wanted(method, path, result) and _decoder_offer().run(_decoder_show, _decoder_progress,
                                                                      _decoder_done):
        result = handle()
    return result


def _decoder_show(view) -> bool:
    """Put the prompt up in the window; False when it could not be."""
    if not _window:
        return False
    try:
        return bool(_window.evaluate_js(
            f"!!(window.waffler_decoder_offer && window.waffler_decoder_offer({json.dumps(view)}))"))
    except Exception as e:  # noqa: BLE001
        _log_to_file(f"[audio converter] prompt not shown: {type(e).__name__}: {e}")
        return False


def _decoder_progress(done_bytes, total):
    _post_js(f"window.waffler_decoder_progress && window.waffler_decoder_progress({int(done_bytes)}, {int(total)})")


def _decoder_done(ok, sentence):
    _log_to_file(f"[audio converter] {'here' if ok else 'not fetched'}{': ' + sentence if sentence else ''}")
    _post_js(f"window.waffler_decoder_done && window.waffler_decoder_done({json.dumps(bool(ok))}, "
             f"{json.dumps(sentence or '')})")


# ── Import from Granola (src/meetings/granola_import.py) ────────────────────
_granola_job = None
_granola_lock = threading.Lock()


def _granola():
    """The one Granola import, made on first use. Making it does not make the
    meetings engine: that happens on the import's own thread, when it starts."""
    global _granola_job
    with _granola_lock:
        if _granola_job is None:
            try:
                from src.meetings import granola_import
            except ImportError:
                from meetings import granola_import
            _granola_job = granola_import.Job(lambda: _get_meetings()._svc().store, log=_log_to_file,
                                              on_change=_granola_changed, on_imported=_granola_imported)
        return _granola_job


def _granola_changed():
    """The import moved on or ended: hand the page where it has got to."""
    try:
        _post_js("window.waffler_granola_changed && window.waffler_granola_changed("
                 + json.dumps(_granola().status()) + ")")
    except Exception:
        pass


def _granola_imported():
    """Meetings arrived from Granola: the list redraws, and they sync like any others."""
    _meetings_changed()
    try:
        _get_meetings()._svc().sync_soon()
    except Exception:
        pass


def _local_stt_changed():
    """The model's download moved or ended: hand the page its new state."""
    try:
        status = _local_stt.model_status()
        _post_js("window.waffler_local_stt_changed && window.waffler_local_stt_changed("
                 + json.dumps(status) + ")")
    except Exception:
        pass


def _finish_model_download(api, delay_s: float = 0.0) -> None:
    """"On this computer" was chosen and Waffler closed before its model had
    arrived: carry on, in the background, rather than leave every dictation
    saying it isn't downloaded (src/local_stt.py unfinished). Never raises."""
    def run():
        try:
            time.sleep(delay_s)
            if _local_stt.unfinished(api._load_settings_file()):
                _log_to_file("[local-stt] carrying on with an unfinished download")
                api.local_stt_download()
        except Exception as e:  # noqa: BLE001
            _log_to_file(f"[local-stt] unfinished download not looked for: {type(e).__name__}")
    threading.Thread(target=run, daemon=True, name="ModelDownloadResume").start()


def _gpu_pack_changed():
    """NVIDIA's libraries' download moved or ended: hand the page its state."""
    try:
        status = _gpu_pack.status()
        _post_js("window.waffler_gpu_pack_changed && window.waffler_gpu_pack_changed("
                 + json.dumps(status) + ")")
    except Exception:
        pass


def _local_llm_changed():
    """The writing model's download moved or ended: hand the page its state."""
    try:
        status = _local_llm.model_status()
        _post_js("window.waffler_local_llm_changed && window.waffler_local_llm_changed("
                 + json.dumps(status) + ")")
    except Exception:
        pass


_meeting_clock_thread = None
MEETING_DONE_SECONDS = 3.0      # how long the bar reads "Writing the notes" after Finish
MEETING_BAR_TICK_S = 0.25       # the bar's meters (hearing you, hearing them) move this often


def _meeting_menubar_sync():
    """While a meeting records, the menu bar icon is the red waffle record
    mark with the time beside it, so it is always plain that Waffler is
    listening."""
    global _meeting_clock_thread
    if _platform.system() != "Darwin":
        return
    with _meetings_lock:
        if _meeting_clock_thread is not None and _meeting_clock_thread.is_alive():
            return
        _meeting_clock_thread = threading.Thread(target=_meeting_clock, daemon=True, name="MeetingClock")
        _meeting_clock_thread.start()


MENUBAR_ICON_PT = 18.0          # the menu bar icon's size (_setup_mac_menubar)
_menubar_plain_image = None     # the icon as it was, while the red waffle stands in for it


def _record_mark_image(size=MENUBAR_ICON_PT):
    """The waffle record mark in red (src/pill.py record_mark), as an image
    for the menu bar. Not a template image: it keeps its red."""
    import AppKit
    mark = _pill.record_mark(size, recording=True)

    def colour(hex_str):
        r, g, b = (int(hex_str[i:i + 2], 16) / 255.0 for i in (1, 3, 5))
        return AppKit.NSColor.colorWithSRGBRed_green_blue_alpha_(r, g, b, 1.0)

    def draw(rect):
        body = AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
            AppKit.NSMakeRect(0, 0, mark.size, mark.size), mark.radius, mark.radius)
        colour(mark.body).set()
        body.fill()
        colour(mark.cell).set()
        for x, y, side in mark.pockets:
            AppKit.NSBezierPath.fillRect_(AppKit.NSMakeRect(x, y, side, side))
        return True

    image = AppKit.NSImage.imageWithSize_flipped_drawingHandler_((mark.size, mark.size), True, draw)
    image.setTemplate_(False)
    return image


def _menubar_show_recording(item, on, clock=""):
    """On the main thread: the menu bar item while a meeting records (the red
    waffle and the time), or as it was. Without the mark the time still
    shows, by itself. Never raises."""
    global _menubar_plain_image
    try:
        button = item.button()
        if on:
            if _menubar_plain_image is None:
                try:
                    plain = button.image()
                    if plain is not None:
                        button.setImage_(_record_mark_image())
                        _menubar_plain_image = plain
                except Exception as e:
                    print(f"[menubar] recording mark not shown: {type(e).__name__}", flush=True)
            button.setTitle_(f" {clock}")
        else:
            if _menubar_plain_image is not None:
                button.setImage_(_menubar_plain_image)
                _menubar_plain_image = None
            button.setTitle_("")
    except Exception:
        pass


def _meeting_clock():
    def set_title(text, on=True):
        item = _mac_menubar_status_item
        if item is None:
            return
        try:
            from PyObjCTools import AppHelper
            AppHelper.callAfter(lambda: _menubar_show_recording(item, on, text))
        except Exception:
            pass
    def set_bar(on, seconds=0, done=False):
        overlay = getattr(_pipeline, "overlay", None)
        setter = getattr(overlay, "set_meeting", None)
        if setter is not None:
            # Hearing you, hearing them, while it records: read from the
            # recorder's state, which is not changed (src/meetings/hearing.py).
            hear = getattr(_meetings, "bar_hearing", lambda: {})() if on and not done else {}
            if hear:
                setter(on, seconds, done=done, hear=hear)
            else:
                setter(on, seconds, done=done)

    def recording():
        return _meetings is not None and _meetings.state()["recording"]
    try:
        while True:
            ran = False
            shown = None
            while recording():
                ran = True
                s = int(_meetings.state()["elapsed_s"])
                if s != shown:                     # the menu bar's clock changes once a second
                    shown = s
                    clock = f"{s // 3600}:{(s // 60) % 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"
                    set_title(clock)
                set_bar(True, s)
                time.sleep(MEETING_BAR_TICK_S)
            set_title("", on=False)
            if not ran:
                break
            # Finished: the bar itself says the notes are coming, for three
            # seconds, and then goes. No pop-up to dismiss.
            until = time.time() + MEETING_DONE_SECONDS
            while time.time() < until and not recording():
                set_bar(True, 0, done=True)
                time.sleep(0.25)
            if not recording():
                break
    finally:
        set_title("", on=False)
        set_bar(False)


def _dictations_for_ask(question: str) -> str:
    """The person's dictations as material for Ask (src/meetings_ctl.py picks them)."""
    try:
        try:
            from src.meetings_ctl import dictations_material
        except ImportError:
            from meetings_ctl import dictations_material
        return dictations_material(load_history(), question)
    except Exception:
        return ""


def _ask_listener(stream_id: str):
    """An answer is shown while it is written: hand the page the words so
    far, a dozen times a second at most. Never raises; the whole answer is
    still what meetings_ask returns."""
    sid = "".join(c for c in str(stream_id) if c.isalnum() or c in "-_")[:40]
    if not sid:
        return None
    last = [0.0]

    def on_text(text: str) -> None:
        now = time.time()
        if now - last[0] < 0.08:
            return
        last[0] = now
        try:
            _post_js("window.waffler_ask_text && window.waffler_ask_text("
                     + json.dumps(sid) + "," + json.dumps(text) + ")")
        except Exception:
            pass
    return on_text


def _claude_connector_mod():
    try:
        from src import claude_connector
    except ImportError:
        import claude_connector
    return claude_connector


# ── The account (src/account.py): sign in, meetings sync, the Claude link ────
def _account_mod():
    try:
        from src import account
    except ImportError:
        import account
    return account


def _account_sync_state() -> dict:
    """Where sync stands, for the page. Does not make the meetings engine."""
    if _meetings is None:
        return {"syncing": False, "last_synced_at": "", "error": ""}
    return _meetings.sync_state()


def _account_call(what: str, *args, sync: bool = False) -> dict:
    """One of src/account.py's functions, for the page: never raises. The log
    gets the outcome as a word, never what was typed or what came back (an
    address, a code, a token and the Claude link are all kept out of it).
    Plain reads that worked are not logged: the page asks often."""
    try:
        out = getattr(_account_mod(), what)(*args)
        if not out.get("ok"):
            _log_to_file(f"[account] {what}: refused ({out.get('reason') or 'failed'})")
        elif what not in ("status", "devices", "connector", "team_get"):
            _log_to_file(f"[account] {what}: ok")
        if sync and out.get("ok"):
            out["sync"] = _account_sync_state()
        return out
    except Exception as e:  # noqa: BLE001
        _log_to_file(f"[account] {what} failed: {type(e).__name__}")
        return {"ok": False, "error": "That didn't work. Try again.", "reason": "failed"}


def _account_begin_sync(delay_s: float = 0.0) -> None:
    """Signed in: sync the meetings now, and every couple of minutes from
    here on (src/meetings_ctl.py start_sync). In the background, because the
    meetings engine is made here if nothing has made it yet. Signed out, or
    with no account service named, this does nothing at all."""
    def run():
        try:
            if delay_s:
                time.sleep(delay_s)
            if _account_mod().status().get("signed_in"):
                try:                            # the Vocabulary, shared (src/vocab_sync.py)
                    import vocab_sync as _vs
                    _vs.start()
                except Exception as e:  # noqa: BLE001 - never costs the meetings' sync
                    _log_to_file(f"[vocab-sync] not started: {type(e).__name__}")
                _get_meetings().start_sync()
        except Exception as e:  # noqa: BLE001
            _log_to_file(f"[account] sync not started: {type(e).__name__}")
    threading.Thread(target=run, daemon=True, name="AccountSync").start()


def _account_plan_soon() -> None:
    """Signed in, and the plan has not been read lately: ask the account
    service what it is (GET /account), in the background, and have the page
    redraw if it or the billing (what is on sale, a subscription to manage)
    changed. A Plus that ended, or one the owner has just given, is seen
    within a few minutes; one that was just bought or changed in the browser,
    within seconds (src/account.py plan_due). Never raises."""
    try:
        acct = _account_mod()
        if not acct.plan_due():
            return

        def run():
            try:
                before = acct.plan(), acct.billing()
                out = acct.refresh_plan()
                if not out.get("ok"):
                    _log_to_file(f"[account] plan not read ({out.get('reason') or 'failed'})")
                elif acct.bought_here():                  # paid for from this window: it runs on Plus now
                    if _api.save_settings({acct.PLUS_SETTING: True}).get("ok"):
                        acct.bought_done()
                        _log_to_file("[account] Plus bought here: it is the way Waffler runs now")
                if (acct.plan(), acct.billing()) != before:
                    _account_changed()
            except Exception as e:  # noqa: BLE001
                _log_to_file(f"[account] plan: {type(e).__name__}")
        threading.Thread(target=run, daemon=True, name="AccountPlan").start()
    except Exception as e:  # noqa: BLE001
        _log_to_file(f"[account] plan not asked for: {type(e).__name__}")


def _plus_chosen_here() -> bool:
    """Is Waffler Plus the way dictation runs, on a computer signed in to an
    account? Then, as with "on this computer", no key is needed to start:
    the account service turns speech into text. Read from this computer;
    nothing is contacted. Never raises."""
    try:
        acct = _account_mod()
        return bool(acct.plus_chosen() and acct.status().get("signed_in"))
    except Exception:  # noqa: BLE001
        return False


VOCAB_SWEEP_EVERY_S = 6 * 3600
_vocab_sweep_at = [0.0]


def _vocab_review_sweep() -> None:
    """Now and then, when the review list is read: the names in the latest
    meetings (speakers, attendees) against their transcripts, on the review
    thread. Only when the meetings engine is already running: this never
    starts it. Never raises."""
    try:
        svc = getattr(_meetings, "_service", None) if _meetings is not None else None
        now = time.monotonic()
        if svc is None or (_vocab_sweep_at[0] and now - _vocab_sweep_at[0] < VOCAB_SWEEP_EVERY_S):
            return
        _vocab_sweep_at[0] = now
        try:
            from src import meetings_bridge as _mb
        except ImportError:
            import meetings_bridge as _mb
        _vocab_review.soon(_mb.review_recent_names, svc.store)
    except Exception as e:  # noqa: BLE001
        _log_to_file(f"[vocab] names not looked at ({type(e).__name__})")


def _account_changed():
    """Sync started, finished or failed, or this computer was signed out:
    the Account page redraws itself (ui/account.js)."""
    try:
        _post_js("window.waffler_account_changed && window.waffler_account_changed()")
    except Exception:
        pass


def _preflight_deps(api):
    """What the check before a meeting needs from the app (src/preflight.py
    Deps): the meetings controller, whether a dictation is running, the
    dictation microphone's deafen_for (so it never hears the test sound),
    the hotkey listener's state, settings.json, and a restart. Everything
    is read when the check asks, so a pipeline made later is seen."""
    def dictation_busy():
        p = _pipeline
        return bool(p is not None and p._dictation_busy())

    def deafen(seconds):
        fn = getattr(getattr(_pipeline, "audio", None), "deafen_for", None)
        if fn is not None:
            fn(seconds)

    def hotkey():
        p = _pipeline
        if p is None:
            return {}
        listener = getattr(p, "hotkey_listener", None)
        alive = listener.is_alive() if hasattr(listener, "is_alive") else None
        problem = ""
        if alive is False and _platform.system() == "Darwin" and _mac_perms.accessibility_trusted() is False:
            problem = "accessibility"
        return {"alive": alive, "two_taps": p._read_settings().get("meeting_double_tap") is not False,
                "key": p._hotkey_name(), "problem": problem}

    def restart():
        threading.Thread(target=api.restart_app, daemon=True, name="CheckRestart").start()

    return _preflight.Deps(controller=_get_meetings(), dictation_busy=dictation_busy, deafen=deafen,
                           hotkey=hotkey, read_settings=api._load_settings_file,
                           edit_settings=api._editing_settings, restart=restart, log=_log_to_file)


class Api:
    """Exposed to JS via pywebview.api.*"""

    # ── Claude (src/claude_connector.py) ────────────────────────────────────
    def claude_status(self) -> dict:
        """Whether Claude's desktop app is here and reads Waffler: {"ok",
        "installed", "connected", "current", "dictations", "command",
        "error"}. Never raises."""
        try:
            return {"ok": True, **_claude_connector_mod().status()}
        except Exception as e:
            _log_to_file(f"[claude] status failed: {type(e).__name__}")
            return {"ok": False, "error": "Claude's settings couldn't be read."}

    def claude_connect(self) -> dict:
        """Add Waffler to the Claude desktop app's settings. Never raises."""
        try:
            out = _claude_connector_mod().connect()
            _log_to_file(f"[claude] connect: {'ok' if out.get('ok') else 'refused'}")
            return out
        except Exception as e:
            _log_to_file(f"[claude] connect failed: {type(e).__name__}")
            return {"ok": False, "error": "Claude's settings couldn't be changed."}

    def claude_disconnect(self) -> dict:
        """Take Waffler out of the Claude desktop app's settings. Never raises."""
        try:
            out = _claude_connector_mod().disconnect()
            _log_to_file(f"[claude] disconnect: {'ok' if out.get('ok') else 'refused'}")
            return out
        except Exception as e:
            _log_to_file(f"[claude] disconnect failed: {type(e).__name__}")
            return {"ok": False, "error": "Claude's settings couldn't be changed."}

    # ── Import from Granola (src/meetings/granola_import.py; ui/granola.js) ──
    # Every method answers {"ok", "connected", "state" ("idle" | "connecting" |
    # "importing" | "done" | "error"), "done", "total", "failed", "error"} and
    # never raises. Granola's tokens are never in an answer.
    def _granola_call(self, what: str) -> dict:
        try:
            out = getattr(_granola(), what)()
            if what != "status":
                _log_to_file(f"[granola] {what}: {'ok' if out.get('ok') else 'refused'}")
            return out
        except Exception as e:  # noqa: BLE001
            _log_to_file(f"[granola] {what} failed: {type(e).__name__}")
            return {"ok": False, "error": "That didn't work. Try again.", "state": "error"}

    def granola_status(self) -> dict:
        """Where the import stands. Cheap: the page may poll it."""
        return self._granola_call("status")

    def granola_import(self) -> dict:
        """Connect Granola if need be (the browser opens), then import. Returns
        at once; window.waffler_granola_changed(status) is called as it goes."""
        return self._granola_call("start")

    def granola_cancel(self) -> dict:
        """Stop the import. What was imported stays."""
        return self._granola_call("cancel")

    def granola_disconnect(self) -> dict:
        """Forget Granola's tokens. No meeting is taken away."""
        return self._granola_call("disconnect")

    # ── Account (src/account.py; the page is ui/account.js) ─────────────────
    # Every method answers {"ok": bool, ...} and never raises; a refusal is
    # {"ok": False, "error": <one sentence>, "reason": <a word>}. The session
    # token is never in an answer. `sync` is {"syncing", "last_synced_at",
    # "error"}.
    def account_status(self) -> dict:
        """{"ok", "available", "signed_in", "email", "device_name",
        "device_id", "notice", "sync", "offer_dismissed", "plan",
        "plus_until", "plus_state", "plus_chosen", "plus_usage", "billing"}.
        Read from this computer; nothing is contacted. `available` is False
        until an account service is named. `offer_dismissed`: Home's card
        offering an account was put away for good (account_offer_dismiss).

        `plan` is "free" or "plus" (Waffler Plus) and `plus_until` when a
        Plus ends, as the service last said; `plus_state` is where Plus
        stands ("ready", "offline", "signed_out", "ended", "unknown") and
        `plus_chosen` whether it is the way dictation runs. `billing` is
        what the service last said about buying and managing Plus (src/
        account.py billing_of): {"selling", "plans": [{"id", "label"}],
        "manage", "renews", "sources"}; from a service that says nothing it
        is "not selling, nothing to manage". The plan is asked for again in
        the background when it is a few minutes old."""
        out = _account_call("status", sync=True)
        try:
            out["offer_dismissed"] = self._load_settings_file().get("account_offer_dismissed") is True
        except Exception:  # noqa: BLE001
            out["offer_dismissed"] = False
        try:
            _account_plan_soon()
        except Exception:  # noqa: BLE001
            pass
        return out

    def account_offer_dismiss(self) -> dict:
        """Home's card offering an account is not shown again, on this
        computer, ever (settings.json: the page's own storage does not
        survive a restart). Settings, Account is where accounts stay."""
        try:
            with self._editing_settings() as stored:
                stored["account_offer_dismissed"] = True
            return {"ok": True}
        except Exception as e:  # noqa: BLE001
            _log_to_file(f"[account] offer not dismissed: {type(e).__name__}")
            return {"ok": False, "error": "That didn't work. Try again.", "reason": "failed"}

    def account_start(self, email: str = "") -> dict:
        """Email the sign-in code: {"ok", "email", "expires_in", "digits"}.
        `digits` is how long the code is (8; 6 from an older service)."""
        return _account_call("start", email)

    def account_verify(self, email: str = "", code: str = "") -> dict:
        """Sign in with the code: the status shape, plus "new_account" (True
        when this sign-in made the account, False when it already existed,
        None when the service did not say). Syncing starts at once."""
        out = _account_call("verify", email, code, sync=True)
        if out.get("ok") and out.get("signed_in"):
            _account_begin_sync()
        return out

    def account_sign_out(self) -> dict:
        """The status shape, plus "told_service" and "note" (what is left to
        do when the service could not be reached)."""
        out = _account_call("sign_out")
        try:
            if out.get("ok"):
                if _meetings is not None:
                    _meetings.account_signed_out()
                out["sync"] = _account_sync_state()
        except Exception as e:  # noqa: BLE001
            _log_to_file(f"[account] sign_out: {type(e).__name__}")
        return out

    def account_delete_start(self) -> dict:
        """The first step of Delete my account: the service emails a fresh
        code to the account's address. {"ok", "code": True, "digits",
        "expires_in"}; from an older service, which has no such step,
        {"ok": True, "code": False}: the word DELETE is typed instead."""
        return _account_call("delete_start")

    def account_delete(self, confirm: str = "", code: str = "") -> dict:
        """Delete the account: everything the service holds for it, for every
        device signed in to it. `code` is the one the service emailed for
        this (account_delete_start); for an older service that emails none,
        `confirm` is the word the person typed, and must be DELETE. Then this
        computer is signed out. The meetings on this computer are not
        touched. The status shape plus "deleted"; a refusal means nothing was
        deleted."""
        out = _account_call("delete_account", confirm, code)
        try:
            if out.get("ok"):
                if _meetings is not None:
                    _meetings.account_signed_out()
                out["sync"] = _account_sync_state()
                if _meetings is not None and hasattr(_meetings, "forget_team"):
                    _meetings.forget_team()        # the account left its team as it went
        except Exception as e:  # noqa: BLE001
            _log_to_file(f"[account] delete_account: {type(e).__name__}")
        return out

    def account_devices(self) -> dict:
        """{"ok", "devices": [{"id", "name", "created_at", "last_used_at",
        "signed_in_with", "current"}]}."""
        return _account_call("devices")

    def account_remove_device(self, device_id: str = "") -> dict:
        """Sign another device out: the devices shape, as it is afterwards."""
        return _account_call("remove_device", device_id)

    def account_connector(self) -> dict:
        """{"ok", "exists", "created_at", "last_used_at"}. Never the link."""
        return _account_call("connector")

    def account_connector_create(self) -> dict:
        """Make the Claude link: the connector shape plus "url", this once."""
        return _account_call("connector_create")

    def account_connector_rotate(self) -> dict:
        """A new Claude link (the old one stops working): as create."""
        return _account_call("connector_rotate")

    def account_connector_off(self) -> dict:
        """Take the Claude link away: the connector shape, exists False."""
        return _account_call("connector_off")

    def account_checkout(self, plan: str = "") -> dict:
        """Buy Waffler Plus: `plan` is the id of one of the plans the status
        says are on sale (billing.plans). The browser opens on the payment
        provider's page, made by the account service; the answer is {"ok":
        True, "opened": True} (never the address) or a refusal with one
        sentence to show. Plus shows in the status once it is paid."""
        return _account_call("checkout", plan)

    def account_manage(self) -> dict:
        """Manage the Waffler Plus subscription (change it, update the card,
        cancel): the browser opens on the payment provider's page for it. As
        account_checkout."""
        return _account_call("manage")

    # Team spaces (src/account.py team_*; the page is ui/team.js). Every
    # action answers {"ok", "team", "invites"} (or a refusal): `team` is None
    # for someone in no team. What the service says the team is, is passed to
    # the meetings (src/meetings_ctl.py team_changed), which keep its meetings
    # beside the person's own and forget them when the person leaves.
    _TEAM_ACTIONS = {"get": "team_get", "create": "team_create", "rename": "team_rename",
                     "delete": "team_delete", "invite": "team_invite", "cancel_invite": "team_cancel_invite",
                     "join": "team_join", "decline": "team_decline", "set": "team_set",
                     "remove": "team_remove", "leave": "team_leave"}

    def account_team(self, action: str = "get", args=None) -> dict:
        """One team action from Settings, Account: "get", "create" {name,
        your_name}, "rename" {name}, "delete" {confirm}, "invite" {email},
        "cancel_invite" {email}, "join" {team_id, your_name}, "decline"
        {team_id}, "set" {new_recordings, name}, "remove" {user_id}, "leave".
        Never raises; the log gets the action and the outcome as words."""
        what = self._TEAM_ACTIONS.get(str(action or ""))
        if not what:
            return {"ok": False, "error": "That didn't work. Try again.", "reason": "failed"}
        args = args if isinstance(args, dict) else {}
        keys = {"team_create": ("name", "your_name"), "team_rename": ("name",), "team_delete": ("confirm",),
                "team_invite": ("email",), "team_cancel_invite": ("email",), "team_join": ("team_id", "your_name"),
                "team_decline": ("team_id",), "team_set": ("new_recordings", "name"),
                "team_remove": ("user_id",)}.get(what, ())
        out = _account_call(what, *[args.get(k) for k in keys])
        try:
            if out.get("ok") and "team" in out:
                meetings = _get_meetings()
                meetings.team_changed(out["team"])
                if what != "team_get":
                    meetings.sync_soon()
            elif out.get("reason") == "no_team" and _meetings is not None:
                _meetings.forget_team()
        except Exception as e:  # noqa: BLE001
            _log_to_file(f"[account] team not passed on: {type(e).__name__}")
        return out

    def account_sync_now(self) -> dict:
        """Sync the meetings with the account now, and wait for it:
        {"ok", "sync"}, with "error" when it did not go through."""
        try:
            acct = _account_mod()
            status = acct.status()
            if not status.get("signed_in"):
                if not status.get("available"):
                    return {"ok": False, "error": acct.NOT_AVAILABLE, "reason": "unavailable"}
                return {"ok": False, "error": acct.NOT_SIGNED_IN, "reason": "signed_out"}
            return _get_meetings().sync_now()
        except Exception as e:  # noqa: BLE001
            _log_to_file(f"[account] sync_now failed: {type(e).__name__}")
            return {"ok": False, "error": "That didn't work. Try again.", "reason": "failed"}

    # ── Check before a meeting (src/preflight.py; ui/preflight.js) ──────────
    def preflight(self, action="", args=None) -> dict:
        """The check before a meeting, from Settings, the Meetings page, the
        menu bar or tray, and the calendar offer: "status", "start" (with
        {"origin"}), "cancel", "fix" (with {"item"}: only what the last check
        offered) and "offer" (with {"on"}). Never raises."""
        if _preflight is None:
            return {"ok": False, "error": "The check isn't available in this copy of Waffler."}
        try:
            return _preflight.handle(action, args, _preflight_deps(self))
        except Exception as e:  # noqa: BLE001
            _log_to_file(f"[check] {action or 'status'} failed: {type(e).__name__}")
            return {"ok": False, "error": "That didn't work. Try again."}

    # ── Loose Ends (src/loose_ends_app.py; ui/loose_ends.js) ────────────────
    def loose_ends(self, action="", args=None) -> dict:
        """Home's Loose Ends card and its Settings row: "view", "answer",
        "draft", "source", "catch_up", "settings". Never raises."""
        out = _loose_ends_call("handle", action, args)
        return out if isinstance(out, dict) else {"ok": False, "error": "Loose Ends isn't available just now."}

    # ── Meetings ────────────────────────────────────────────────────────────
    def meetings_state(self) -> dict:
        return _get_meetings().state() if _meetings is not None else {
            "recording": False, "note_id": None, "elapsed_s": 0, "sources": [], "warnings": []}

    def meetings_live_others(self) -> dict:
        """Recordings on the account's other devices, for the banner on the
        Meetings page: {"signed_in", "meetings": [...], "age_s"}. Never raises."""
        try:
            if _meetings is None:
                return {"signed_in": False, "meetings": [], "age_s": 0.0}
            return _meetings.live_others()
        except Exception as e:  # noqa: BLE001
            _log_to_file(f"[meetings] live list failed: {type(e).__name__}")
            return {"signed_in": False, "meetings": [], "age_s": 0.0}

    def meetings_live_stop(self, meeting_id: str) -> dict:
        """Ask another device of the account to stop the recording it is making
        (the banner's Stop, after the person confirmed). Never raises."""
        try:
            if _meetings is None:
                return {"ok": False, "error": "Sign in to your account first."}
            return _meetings.live_stop(str(meeting_id))
        except Exception as e:  # noqa: BLE001
            _log_to_file(f"[meetings] live stop failed: {type(e).__name__}")
            return {"ok": False, "error": "Couldn't ask it to stop. Try again."}

    def meetings_api(self, method: str, path: str, body=None) -> dict:
        """One call from the Meetings page (ui/meetings-app, in a frame). Answers
        {"status", "body"}; src/meetings_bridge.py holds the routes."""
        try:
            try:
                from src import meetings_bridge
            except ImportError:
                import meetings_bridge
            try:
                theme = str(self._load_settings_file().get("theme") or "")
            except Exception:
                theme = ""
            if str(path).split("?")[0].strip("/") == "app":
                _account_plan_soon()      # the page is opening: is Waffler Plus (still, again) there?
            # An import that needs the audio converter (Windows) waits while the
            # window offers it, then is made again with the same file.
            return _import_with_decoder(
                lambda: meetings_bridge.handle(_get_meetings(), method, path, body, waffler_theme=theme),
                method, path)
        except Exception as e:  # noqa: BLE001
            _log_to_file(f"[meetings] page call failed: {type(e).__name__}: {e}")
            return {"status": 500, "body": {"detail": "Something went wrong."}}

    def audio_decoder_answer(self, choice) -> dict:
        """The window's prompt for Import audio's converter: "download" or "not_now"."""
        return _decoder_offer().answer(choice)

    def audio_decoder_cancel(self) -> dict:
        """Stop the converter's download (the prompt's Cancel)."""
        return _decoder_offer().cancel()

    def meetings_toggle(self) -> dict:
        """Start a meeting recording, or finish the one running."""
        try:
            result = _get_meetings().toggle()
        except Exception as e:  # noqa: BLE001
            _log_to_file(f"[meetings] toggle failed: {type(e).__name__}: {e}")
            result = {"ok": False, "error": "Try again."}
        # A meeting that could not be recorded is said once, by the small
        # pill, however it was started (the window no longer says it too).
        try:
            if not result.get("ok") and not result.get("ignored") and _pipeline is not None:
                _pipeline._say_meeting_failed(result)
        except Exception as e:  # noqa: BLE001
            _log_to_file(f"[meetings] failure not said: {type(e).__name__}")
        return result

    def meetings_list(self, query: str = "") -> list:
        try:
            return _get_meetings().list(query)
        except Exception as e:  # noqa: BLE001
            _log_to_file(f"[meetings] list failed: {type(e).__name__}: {e}")
            return []

    def meetings_get(self, note_id: str):
        try:
            return _get_meetings().get(note_id)
        except Exception as e:  # noqa: BLE001
            _log_to_file(f"[meetings] get failed: {type(e).__name__}: {e}")
            return None

    def meetings_rename(self, note_id: str, title: str):
        return _get_meetings().rename(note_id, title)

    def meetings_delete(self, note_id: str) -> dict:
        try:
            _get_meetings().delete(note_id)
        except ValueError as e:          # a team's meeting someone else added (meetings_ctl.NotTheirs)
            return {"ok": False, "error": str(e)}
        return {"ok": True}

    def meetings_ask(self, question: str, note_id: str = "", everything: bool = False,
                     stream_id: str = "") -> dict:
        """Ask about one meeting, about every meeting, or (`everything`) about
        the meetings and the dictations together (Home's Ask). With a
        `stream_id` the page is also handed the answer as it is written
        (window.waffler_ask_text(stream_id, words so far))."""
        try:
            extra = _dictations_for_ask(question) if everything and not note_id else ""
            return {"ok": True, **_get_meetings().ask(question, note_id or None, extra=extra,
                                                      on_text=_ask_listener(stream_id))}
        except Exception as e:  # noqa: BLE001
            _log_to_file(f"[meetings] ask failed: {type(e).__name__}: {e}")
            return {"ok": False, "error": str(e) or "That couldn't be answered just now."}

    def get_app_version(self) -> str:
        """Return the app version string."""
        from src import __version__
        return __version__

    def check_for_updates(self) -> dict:
        """Check GitHub releases for a newer version.

        Fetches the full releases list (not /releases/latest, which returns
        404 on this repo because the 'latest' flag has never been set on any
        release). Picks the highest-semver non-draft, non-prerelease tag.
        Always returns current_version; returns an error field on failure.
        """
        from src import __version__
        current_version = __version__

        # Surface a silently-failed update through the call the UI already
        # makes on startup, rather than adding a new bridge method. Set by the
        # startup reconciliation; read once so the warning does not persist
        # after the user has seen it.
        _failed = globals().pop("_UPDATE_FAILURE_NOTICE", None)

        try:
            import requests
            r = requests.get(
                "https://api.github.com/repos/jbf-tars/waffler/releases",
                timeout=10,
                headers={"Accept": "application/vnd.github.v3+json"},
                params={"per_page": 20},
            )
            if r.status_code != 200:
                # 403 is GitHub's rate limit for unauthenticated checks. The
                # status goes to the log; the user gets a sentence.
                _log_to_file(f"[update] check failed: GitHub returned HTTP {r.status_code}")
                return {
                    "update_available": False,
                    "current_version": current_version,
                    "error": update_check_error(),
                }
            releases = r.json()
            if not isinstance(releases, list) or not releases:
                _log_to_file("[update] check failed: no releases in the GitHub response")
                return {
                    "update_available": False,
                    "current_version": current_version,
                    "error": update_check_error(),
                }

            # The newest published release, and only the installer of this
            # computer's exact name in it (src/update_check.py): never any
            # other .exe, and never html_url (the release *web page*), which
            # would download HTML and then try to "install" it.
            import platform as _plat
            try:
                from src import update_check as _uc
            except ImportError:
                import update_check as _uc
            latest_version, offer = _uc.latest_offer(releases, current_version, _plat.system())
            if not latest_version:
                _log_to_file("[update] check failed: no published releases")
                return {
                    "update_available": False,
                    "current_version": current_version,
                    "error": update_check_error(),
                }
            latest_release = max(
                (rel for rel in releases if isinstance(rel, dict) and not rel.get("draft")
                 and not rel.get("prerelease") and rel.get("tag_name")),
                key=lambda rel: _uc.parse_ver(rel["tag_name"]))

            if _uc.parse_ver(latest_version) > _uc.parse_ver(current_version):
                download_url = offer.url if offer else ""
                # The one installer start_update_download will fetch: the
                # page can ask for this download and nothing else.
                globals()["_UPDATE_OFFER"] = download_url
                return {
                    "update_available": True,
                    "latest_version": latest_version,
                    "current_version": current_version,
                    "download_url": download_url,
                    "release_url": latest_release.get("html_url", ""),
                    # No installer for this platform in the release: the UI
                    # says it is on its way, with the release page to hand.
                    "no_installer": not download_url,
                    "no_installer_message": "" if download_url else UPDATE_NO_INSTALLER,
                }
            globals().pop("_UPDATE_OFFER", None)
            return {
                "update_available": False,
                "current_version": current_version,
                "latest_version": latest_version,
                "last_update_failed": _failed,
            }
        except Exception as e:
            _log_to_file(f"[update] check failed: {e}")
            return {
                "update_available": False,
                "current_version": current_version,
                "error": update_check_error(e),
            }

    def start_update_download(self, url: str) -> dict:
        """Begin downloading the update installer in the background.
        JS polls get_update_progress() to render a progress bar.

        This method is reachable from the webview JS bridge, and a page can
        call it with any address. So the only download it starts is the
        installer check_for_updates itself found in Waffler's own releases
        (_UPDATE_OFFER), and the updater refuses every other repository too.
        Before, any GitHub release of anyone's was taken, and the digest it
        was checked against came from that same repository. The downloaded
        file must still match GitHub's digest before it runs (see
        updater.install_and_restart)."""
        from src import updater
        if not (url or "").strip():
            # The release had no installer for this computer (check_for_updates
            # sets no_installer). Not an attack, so don't say "untrusted".
            _log_to_file("[update] download requested with no installer URL")
            return {"ok": False, "error": UPDATE_NO_INSTALLER, "download_page": DOWNLOAD_PAGE}
        if url != globals().get("_UPDATE_OFFER") or not updater.is_release_asset_url(url):
            _log_to_file(f"[update] refused untrusted download URL (not the installer the "
                         f"update check found): {url[:120]}")
            return {"ok": False, "error": UPDATE_DOWNLOAD_FAILED, "download_page": DOWNLOAD_PAGE}
        try:
            _log_to_file(f"[update] start_download requested: {url[:120]}")
            updater.start_download(url)
            return {"ok": True}
        except Exception as e:
            _log_to_file(f"[update] start_download failed: {e}")
            return {"ok": False, "error": UPDATE_DOWNLOAD_FAILED, "download_page": DOWNLOAD_PAGE}

    def get_update_progress(self) -> dict:
        """Poll current download state. Returns active / bytes / total / done / path / error."""
        from src import updater
        return updater.get_progress()

    def install_update_and_restart(self, installer_path: str) -> dict:
        """Launch the installer detached and exit the app so the upgrade can
        replace files.

        Only the file WE downloaded is accepted — the path must match the one
        updater recorded in get_progress(), so a bridge call can't point the
        installer at an arbitrary attacker-chosen path. (The installer is also
        code-signature-verified before it runs, in updater.install_and_restart.)"""
        try:
            from src import updater
            recorded = (updater.get_progress() or {}).get("path") or ""
            if not recorded or os.path.abspath(installer_path) != os.path.abspath(recorded):
                _log_to_file("[update] refused install of unrecognised path")
                return {"ok": False, "error": UPDATE_INSTALL_FAILED, "download_page": DOWNLOAD_PAGE}
            # Restarting exits at once (and the Windows helper force-closes
            # Waffler), so a dictation being recorded or cleaned up, or a
            # Not sent recording being sent, would be lost. Wait for it.
            busy = _update_would_interrupt(_pipeline)
            if busy:
                _log_to_file(f"[update] install waits: {busy}")
                return {"ok": False, "busy": True, "error": UPDATE_WAITING}
            # Nor while a meeting is recorded or written up: the window tries
            # again by itself, so the update happens once it is saved.
            meeting = _safe_stop.busy()
            if meeting:
                _log_to_file(f"[update] install waits: {meeting}")
                return {"ok": False, "busy": True, "error": UPDATE_WAITING_MEETING}
            # The safe stop runs before the installer (on Windows its helper
            # force-closes Waffler within seconds), and again as the updater
            # ends the process.
            _safe_stop.run()
            updater.set_before_exit(_safe_stop.run)
            updater.install_and_restart(installer_path)
            return {"ok": True}  # usually unreachable — process exits
        except Exception as e:
            _log_to_file(f"[update] install failed: {e}")
            return {"ok": False, "error": UPDATE_INSTALL_FAILED, "download_page": DOWNLOAD_PAGE}

    def get_history(self, limit=None, offset=0, query="", before_id=None) -> list:
        """Journal entries, newest first: all of them, or one page.

        ``limit`` and ``offset`` page through them (the window draws about
        50 at a time and asks for more as you scroll); ``query`` keeps only
        entries whose clean text or transcript contains it. ``before_id``
        pages from the entry with that id instead of by offset: only
        entries older than it, which stays right when entries are added or
        deleted between two pages.

        Not sent entries get their live state: the recording's id, whether
        its file is still there, and whether Waffler will still send it by
        itself (entries older than a day, or out of tries, will not). An
        entry whose recording is still among the kept ones gets
        ``can_redo`` (for "Redo this take")."""
        items = _journal.page(_history_cache.items(), limit, offset, query,
                              _history_ids.parse(before_id))
        unsent_dir = DATA_DIR / _unsent.UNSENT_DIRNAME
        kept_audio = None
        out = []
        for item in items:
            if isinstance(item, dict) and item.get("failed"):
                item = dict(item)
                uid = _unsent.entry_id(item)
                if uid and _unsent.resolve_file(unsent_dir, uid) is None:
                    uid = ""        # the file has gone; the card can only be deleted
                item["unsent_id"] = uid
                item["will_retry"] = bool(uid) and _unsent.will_auto_retry(item)
            elif isinstance(item, dict) and item.get("audio"):
                if kept_audio is None:
                    kept_audio = _recent_audio.names(DATA_DIR)
                if item["audio"] in kept_audio:
                    item = dict(item)
                    item["can_redo"] = True
            out.append(item)
        return out

    def copy_item(self, text: str):
        """Copy text to clipboard. Through the clipboard lock, like every
        other copy: a dictation's entry shows before its paste has put the
        user's clipboard back, and a copy made then lands after that."""
        ok = _pasteboard.copy_text(text)
        if ok:
            print(f"[clipboard] Copied {len(text)} chars")
        return ok

    def paste_last(self) -> dict:
        """Paste the last transcript into the app in front, the same safe
        paste as a dictation. {"ok", "outcome"} or {"ok": False, "error"}.
        Behind the menu bar item; a shortcut for it comes with the shortcut
        editor."""
        if _pipeline is None:
            return {"ok": False, "error": "not_ready"}
        return _pipeline.paste_last()

    def copy_last(self) -> dict:
        """Put the last transcript on the clipboard."""
        if _pipeline is None:
            return {"ok": False, "error": "not_ready"}
        return _pipeline.copy_last()

    def get_stats(self) -> dict:
        """The Journal's counts and the day streak (src/journal_data.py):
        today, this week, this month and all time, in words and dictations,
        and ``entries`` (every entry, Not sent ones included).

        Worked out once per change to history.json, not on every call.
        Streak: consecutive days, ending today, with at least one entry; if
        today has none yet, yesterday anchors it, so a streak doesn't snap
        to 0 at midnight before the first dictation of the day.

        Also the figures of src/stats_insights.py: the week streak, this week
        against last, the busiest hour, the activity map, minutes saved
        (an estimate, from the typing speed in Settings, Usage), speaking
        speed and top apps. All of it is computed on this computer."""
        return _history_cache.stats(date.today())

    # ── Mode / Prompt API ─────────────────────────────────────────────

    def get_modes(self) -> list:
        """Return available prompt modes with display names.

        Only "Normal" is currently active. Email + Bullets modes are
        planned but disabled in the UI until the prompt-tuning work is
        finished — see settings dropdown which shows them as
        "coming soon" non-clickable options.
        """
        return [
            {"id": "normal", "name": "Normal", "desc": "Keeps everything, cleans grammar, handles emails, lists, and corrections"},
        ]

    def get_current_mode(self) -> str:
        """Return the currently active prompt mode id, falling back to
        'normal' if the persisted choice is no longer in the active
        set (e.g. an old install had 'email' selected before email mode
        was rolled back to 'coming soon' in v3.14.5)."""
        valid = {m["id"] for m in self.get_modes()}
        current = (_pipeline.styler.prompt_style if _pipeline
                   else (_config.prompt_style if _config else "normal"))
        return current if current in valid else "normal"

    def set_mode(self, mode_id: str) -> dict:
        """Switch to a different prompt mode and persist the choice so it
        survives an app restart."""
        valid = {m["id"] for m in self.get_modes()}
        if mode_id not in valid:
            return {"ok": False, "error": f"Unknown mode: {mode_id}"}
        try:
            if _pipeline:
                _pipeline.styler.prompt_style = mode_id
                _pipeline.styler.prompt_template = _pipeline.styler._load_prompt_template()
            # Persist the choice — without this, the setting reverts to
            # whatever config.prompt_style is on next launch.
            try:
                with self._editing_settings() as stored:
                    stored["prompt_style"] = mode_id
            except Exception as e:
                _log_to_file(f"set_mode: persist failed (in-memory change still applied): {e}")
            return {"ok": True, "mode": mode_id}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def get_active_app(self) -> dict:
        """Return the currently active app and suggested prompt style."""
        try:
            return get_active_app()
        except Exception as e:
            return {"name": "Unknown", "suggested_style": "normal", "error": str(e)}

    # ── Audio Device API ──────────────────────────────────────────────

    def get_audio_devices(self) -> list:
        """Return available audio input devices for the UI selector."""
        return list_input_devices()

    def get_selected_device(self) -> dict:
        """The microphone in use, as {index, name}: the highest-ranked one that
        is plugged in (src/mic_ranking.py). index None and "System Default" when
        none is, since Waffler then follows the system's microphone."""
        try:
            stored = self._load_settings_file()
            pa = _mic_devices.pa_inputs()
            live = _mic_devices.live_inputs()
            ranking = _mic_ranking.effective(stored, get_selected_device_index(), pa, live)
            chosen = _mic_devices.first_present(ranking, live if live is not None else pa)
            if chosen is not None:
                return {"index": _mic_devices.index_of(chosen, pa), "name": chosen.name}
        except Exception as e:
            _log_to_file(f"[mic] selected microphone not read: {type(e).__name__}")
        return {"index": None, "name": "System Default"}

    # Microphones (Settings, General; src/mic_ranking.py). The ranked list is
    # the setting "mic_ranking"; the page reads it with get_mic_setup and
    # saves it with set_mic_ranking, and save_settings accepts it too.

    def _mic_ranking_in(self, stored) -> list:
        """The ranking in ``stored``, or, while none is saved, the index an
        older Waffler saved, read as a ranking of one."""
        if _mic_ranking.has_ranking(stored):
            return _mic_ranking.ranking_of(stored)
        legacy = get_selected_device_index()
        if legacy is None:
            return []
        return _mic_ranking.migrate(legacy, _mic_devices.pa_inputs(),
                                    _mic_devices.live_inputs()) or []

    def _change_mic_ranking(self, change) -> list:
        """Edit the ranking under the settings lock: ``change`` is given the
        ranking as it is (an older Waffler's single microphone carried into
        rank 1 first) and returns the new one. Returns what was saved."""
        with self._editing_settings() as stored:
            new = _mic_ranking.canonical(change(self._mic_ranking_in(stored)))
            stored[_mic_ranking.SETTING] = new
        return new

    def migrate_mic_ranking(self) -> bool:
        """Carry the single microphone an older Waffler saved (config.json
        audio_device_index) into the ranking, as rank 1, once. The old key is
        left as it is, for an older Waffler. True if the ranking was written.
        Nothing is written when that index is not an input now (the person's
        USB microphone not plugged in at this start): it is tried again."""
        try:
            if _mic_ranking.has_ranking(self._load_settings_file()):
                return False
            legacy = get_selected_device_index()
            if legacy is None:
                return False
            found = _mic_ranking.migrate(legacy, _mic_devices.pa_inputs(), _mic_devices.live_inputs())
            if not found:
                return False
            with self._editing_settings() as stored:
                if _mic_ranking.has_ranking(stored):
                    return False
                stored[_mic_ranking.SETTING] = found
            _log_to_file("[mic] the microphone saved by an older version is now first in the ranking")
            return True
        except Exception as e:
            _log_to_file(f"[mic] ranking not migrated: {type(e).__name__}")
            return False

    def get_mic_setup(self) -> dict:
        """What Settings, General, Microphone shows: the ranked list with which
        are plugged in and which is in use, what the system's microphone is,
        and the inputs that can be added (the virtual ones apart). ``listed``
        is False when the system's list could not be read."""
        try:
            self.migrate_mic_ranking()
            devices = _mic_devices.current_inputs()
            view = _mic_ranking.setup_view(_mic_ranking.ranking_of(self._load_settings_file()), devices)
            audio = getattr(_pipeline, "audio", None) if _pipeline else None
            return dict(view, ok=True, listed=bool(devices),
                        in_use=audio.opened_device() if audio is not None else None)
        except Exception as e:
            _log_to_file(f"[mic] microphones not listed: {type(e).__name__}")
            return {"ok": False, "error": "Couldn't list your microphones. Try again."}

    def set_mic_ranking(self, ranking) -> dict:
        """Save the ranked list (the whole list, best first) and apply it: the
        next dictation uses the best one that is plugged in. Answers with
        get_mic_setup, or {"ok": False, "error": a plain sentence} and saves
        nothing."""
        problem = _mic_ranking.settings_problem({_mic_ranking.SETTING: ranking})
        if problem:
            return {"ok": False, "error": problem}
        try:
            with self._editing_settings() as stored:
                stored[_mic_ranking.SETTING] = _mic_ranking.canonical(ranking)
            if _pipeline is not None:
                _pipeline.apply_mic_preferences()
            return self.get_mic_setup()
        except Exception as e:
            _log_to_file(f"[mic] ranking not saved: {type(e).__name__}")
            return {"ok": False, "error": "Couldn't save your microphones. Try again."}

    def get_fn_key_state(self) -> dict:
        """Return current hotkey press state (Fn on Mac, Win+Ctrl on Windows)."""
        try:
            # Check wizard Step 2 monitor first (used during setup)
            if _wizard_step2_monitor:
                # On Windows, the wizard step-2 monitor IS a
                # WindowsHotkeyListener which exposes is_combo_active
                # directly as a property — there is no inner ._monitor.
                # Previous code only looked for ._monitor._fn_pressed and
                # always returned False on Windows, so the wizard's
                # "press your hotkey" step could never auto-advance.
                if hasattr(_wizard_step2_monitor, 'is_combo_active'):
                    is_pressed = bool(_wizard_step2_monitor.is_combo_active)
                    return {"ok": True, "pressed": is_pressed}
                # macOS: SmartHotkeyListener wraps an inner monitor.
                monitor = getattr(_wizard_step2_monitor, '_monitor', None)
                if monitor:
                    is_pressed = getattr(monitor, '_fn_pressed', None)
                    if is_pressed is None:
                        is_pressed = getattr(monitor, '_hotkey_active', False)
                    _log_to_file(f"[get_fn_key_state] wizard monitor: pressed={is_pressed}")
                    return {"ok": True, "pressed": bool(is_pressed)}
                else:
                    _log_to_file("[get_fn_key_state] wizard monitor exists but _monitor is None")
                    return {"ok": True, "pressed": False}

            # Check main hotkey listener (used during normal operation)
            if hasattr(self, 'hotkey_listener') and self.hotkey_listener:
                if _platform.system() == "Windows":
                    is_pressed = getattr(self.hotkey_listener, 'is_combo_active', False)
                else:
                    monitor = getattr(self.hotkey_listener, '_monitor', None)
                    if monitor:
                        # FnKeyMonitor uses _fn_pressed, MacHotkeyMonitor uses _hotkey_active
                        is_pressed = getattr(monitor, '_fn_pressed', None)
                        if is_pressed is None:
                            is_pressed = getattr(monitor, '_hotkey_active', False)
                    else:
                        is_pressed = False
                return {"ok": True, "pressed": bool(is_pressed)}
            return {"ok": True, "pressed": False}
        except Exception as e:
            _log_to_file(f"[get_fn_key_state] ERROR: {e}")
            return {"ok": False, "error": str(e), "pressed": False}

    def set_audio_device(self, device_index: int) -> dict:
        """Choose a microphone by its number in the list get_audio_devices gave
        (the setup practice's picker): it goes to rank 1 of the ranking, by
        name, since the number is only good until PortAudio starts again."""
        try:
            idx = int(device_index)
            pa = _mic_devices.pa_inputs()
            dev = next((d for d in pa if d.index == idx), None)
            if dev is None:
                return {"ok": False, "error": "Waffler couldn't find that microphone. "
                                              "Pick one from the list."}
            live = _mic_devices.live_inputs()
            known = _mic_devices.find({"name": dev.name}, live) if live else None
            entry = (known or dev).entry()
            self._change_mic_ranking(lambda ranking: _mic_ranking.promote(ranking, entry))
            if _pipeline:
                _pipeline.apply_mic_preferences()
            return {"ok": True, "name": dev.name}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def get_mic_level(self) -> dict:
        """Settings, General: the microphone's level now, for the meter by
        its name. From the always-open stream the dictations use (it keeps
        the half-second before each press), so it shows what Waffler hears;
        nothing is recorded or sent. ``live`` False: no stream yet (Waffler
        is starting, or has no key). ``current`` False: a newly picked
        microphone that Waffler switches to on the next dictation."""
        try:
            audio = getattr(_pipeline, "audio", None) if _pipeline else None
            if audio is None:
                return {"ok": True, "live": False, "level": 0.0, "current": True}
            return dict(audio.input_level(), ok=True)
        except Exception as e:
            _log_to_file(f"get_mic_level failed: {e}")
            return {"ok": False, "live": False, "level": 0.0, "current": True}

    def get_languages(self) -> list:
        """The dictation languages for the Settings picker, [{code, name}]:
        Auto-detect, English, then the rest (src/languages.py)."""
        return [{"code": c, "name": n} for c, n in _languages.LANGUAGES]

    def preview_style(self, style="auto", category="other") -> dict:
        """The example Settings, Style shows under a choice: the kind of
        app's sample sentence run through the real style rules
        (src/style_post.py), so the page never has a second copy of them.
        {"ok": True, "text": the example, "sample": the sentence as it is}."""
        try:
            import style_post
            kind = category if isinstance(category, str) and category in style_post.SAMPLES else "other"
            return {"ok": True, "text": style_post.preview(style, kind), "sample": style_post.SAMPLES[kind]}
        except Exception as e:
            _log_to_file(f"[style] example not made ({type(e).__name__})")
            return {"ok": False, "error": "Couldn't make the example."}

    def get_vocab(self) -> list:
        """Return the user's custom vocabulary list."""
        from transcribe_whisper import load_vocab
        return load_vocab()

    def set_vocab(self, words: list, sounds_like=None, starred=None) -> dict:
        """Save the user's custom vocabulary list (vocab.json, UTF-8, written
        atomically). The list is tidied first (transcribe_whisper.clean_vocab)
        and checked against the limits; the saved list comes back as
        ``words`` so the page shows exactly what was kept. The next
        dictation reads it, so no restart is needed.

        ``sounds_like`` ({word: [spellings]}, 3.15) replaces what each word
        sounds like (vocab_sounds.json); left out, the saved spellings stay
        with the words still listed. The saved spellings come back as
        ``sounds_like``.

        ``starred`` (S10, a list of the starred words) replaces the stars
        (vocab_stars.json, src/vocab_rank.py); left out, the saved stars stay
        with the words still listed. They come back as ``starred``. Stars are
        a separate file so vocab.json stays the plain list older versions
        read."""
        from transcribe_whisper import save_vocab, load_sounds_like
        import vocab_rank as _vr
        with _vr.LOCK:
            result = save_vocab(words) if sounds_like is None else save_vocab(words, sounds_like)
            if result.get("log"):
                _log_to_file(f"[vocab] {result.pop('log')}")
            if result.get("ok"):
                if "sounds_like" not in result:
                    result["sounds_like"] = load_sounds_like(result.get("words") or [])
                result["starred"] = _vr.sync_quietly(result.get("words") or [], starred, _log_to_file)
                # The everyday words among the saved spellings that nobody has
                # answered yet: the page asks about them (Keep or Remove).
                from transcribe_whisper import everyday_sounds_pending
                result["everyday"] = everyday_sounds_pending(result.get("words") or [])
        if result.get("ok"):
            import vocab_sync as _vs
            _vs.changed_soon()          # shared with the person's other devices
        return result

    def get_vocab_book(self) -> dict:
        """The Vocabulary page: each word with what it sounds like, how many
        dictations it corrected and when it last did, from the corrections
        recorded in the Journal (src/journal_data.py vocab_usage), and the
        newest corrections. ``total`` is the sum of the words' counts.
        ``starred`` lists the starred words (vocab_stars.json)."""
        try:
            from transcribe_whisper import load_vocab, load_sounds_like
            words = load_vocab()
            sounds = load_sounds_like(words)
            usage = _history_cache.vocab_usage()
            rows, total = [], 0
            for w in words:
                u = usage["by_entry"].get(w.casefold(), {})
                n = int(u.get("count") or 0)
                total += n
                rows.append({"word": w, "sounds_like": sounds.get(w, []),
                             "count": n, "last": u.get("last") or ""})
            import vocab_rank as _vr
            from transcribe_whisper import everyday_sounds_pending
            # Stars only order the words sent as a prompt, and Groq is sent
            # none: the page hides them while they would change nothing.
            try:
                prompt_used = bool(_pipeline.transcriber.takes_vocab_prompt())
            except Exception:
                prompt_used = False      # setup is still up, or nobody listens yet
            # The review list (src/vocab_review.py) and whether the list is
            # shared (src/vocab_sync.py): neither costs the page its words.
            extras = {}
            try:
                import vocab_review as _review
                import vocab_sync as _vs
                from transcribe_whisper import load_sounds_kept
                extras = {"review": _review.view(words, sounds, kept=load_sounds_kept(words)),
                          "shared": _vs.status()["shared"]}
            except Exception as e:  # noqa: BLE001
                _log_to_file(f"[vocab] review list not read ({type(e).__name__})")
            return {"ok": True, "entries": rows, "total": total,
                    "recent": usage["recent"], "starred": _vr.load_stars(words),
                    "everyday": everyday_sounds_pending(words),
                    "prompt_used": prompt_used, **extras}
        except Exception as e:
            _log_to_file(f"[vocab] get_vocab_book failed: {type(e).__name__}: {e}")
            return {"ok": False, "entries": [], "total": 0, "recent": []}

    def check_everyday_sounds(self, spellings) -> dict:
        """Which of ``spellings`` are one everyday word ("your"): the page
        asks before saving one, since it would change ordinary speech
        (transcribe_whisper.is_everyday_spelling)."""
        from transcribe_whisper import is_everyday_spelling
        given = spellings if isinstance(spellings, list) else []
        return {"ok": True, "everyday": [s for s in given if is_everyday_spelling(s)]}

    def answer_everyday_sound(self, word, spelling, keep) -> dict:
        """The answer to the Vocabulary page's question about an everyday
        spelling: keep it (taken everywhere from then on) or remove it from
        the word. Answers {ok, sounds_like, pending} or {ok: False, error}."""
        from transcribe_whisper import answer_everyday_sound as _answer
        import vocab_rank as _vr
        with _vr.LOCK:
            result = _answer(word, spelling, bool(keep))
        _log_to_file(f"[vocab] everyday spelling {'kept' if keep else 'removed'}"
                     f"{'' if result.get('ok') else ' (not saved)'}")
        if result.get("ok"):
            import vocab_sync as _vs
            _vs.changed_soon()          # shared with the person's other devices
        return result

    # ── Vocabulary: the review list (src/vocab_review.py) ─────────────────

    def _vocab_review_view(self, words=None, sounds=None, limit=None) -> dict:
        from transcribe_whisper import load_vocab, load_sounds_like, load_sounds_kept
        import vocab_review as _vocab_review
        if words is None:
            words = load_vocab()
        if sounds is None:
            sounds = load_sounds_like(words)
        kw = {"limit": int(limit)} if isinstance(limit, int) and not isinstance(limit, bool) and limit > 0 else {}
        return _vocab_review.view(words, sounds, kept=load_sounds_kept(words), **kw)

    def get_vocab_review(self, limit=None) -> dict:
        """The questions at the top of Settings, Words, and how many there
        are (the navigation's count): {"ok", "items", "more", "count",
        "shared"}. Read from this computer. Never raises."""
        _vocab_review_sweep()
        try:
            import vocab_sync as _vs
            view = self._vocab_review_view(limit=limit if isinstance(limit, int) and limit <= 100 else None)
            return dict(view, ok=True, shared=_vs.status()["shared"])
        except Exception as e:
            _log_to_file(f"[vocab] review list not read ({type(e).__name__})")
            return {"ok": False, "items": [], "more": 0, "count": 0, "shared": False}

    def answer_vocab_review(self, item_id="", action="", word=None, sounds_like=None) -> dict:
        """The person's answer to one question: "accept" (the tick), "edit"
        (with ``word`` and ``sounds_like``), "keep" or "remove" (a doubt
        about a listed word), "dismiss". Nothing changes before this tap,
        and the change is the page's own save (save_vocab, the stars file).
        Returns {"ok", "review", "words", "sounds_like", "starred",
        "changed"} or {"ok": False, "error"}."""
        from transcribe_whisper import save_vocab, load_sounds_like, load_sounds_kept, everyday_sounds_pending
        import vocab_review as _vocab_review
        try:
            if isinstance(sounds_like, str):
                sounds_like = [s.strip() for s in sounds_like.split(",") if s.strip()]
            changed = False
            with _vocab_rank.LOCK:
                words, sounds, starred = self._vocab_state()
                kept = load_sounds_kept(words)
                plan = _vocab_review.plan_answer(str(item_id or ""), str(action or ""), words, sounds,
                                                 starred, word=word, sounds_like=sounds_like, kept=kept)
                if not plan.get("ok"):
                    return {"ok": False, "error": plan.get("error") or "That didn't work. Try again."}
                if plan["words"] is not None:
                    result = save_vocab(plan["words"], plan["sounds"])
                    if not result.get("ok"):
                        return {"ok": False, "error": result.get("error") or "Couldn't save your list. Try again."}
                    starred = _vocab_rank.sync_quietly(result["words"], plan["starred"], _log_to_file)
                    words = result["words"]
                    changed = True
                if action == "dismiss":
                    _vocab_review.dismiss(plan["item"]["id"])
                else:
                    _vocab_review.answered(plan["item"]["id"])
                sounds = load_sounds_like(words)
            if changed:
                import vocab_sync as _vs
                _vs.changed_soon()
            _log_to_file(f"[vocab] review: {plan['item']['kind']} {action}{' (saved)' if changed else ''}")
            return {"ok": True, "changed": changed, "words": words, "sounds_like": sounds,
                    "starred": starred, "everyday": everyday_sounds_pending(words),
                    "review": self._vocab_review_view(words, sounds),
                    "notes": plan.get("notes") or []}
        except Exception as e:
            _log_to_file(f"[vocab] review answer failed ({type(e).__name__})")
            return {"ok": False, "error": "Couldn't save your list. Try again."}

    def dismiss_vocab_suggestion(self, word="", sounds_like=None) -> dict:
        """Dismiss on a Journal suggestion: the review list does not ask
        about that word either."""
        try:
            import vocab_review as _vocab_review
            _vocab_review.dismiss_suggestion(word, sounds_like or [])
            return {"ok": True}
        except Exception as e:
            _log_to_file(f"[vocab] suggestion not dismissed ({type(e).__name__})")
            return {"ok": False}

    def try_vocab(self, text: str) -> dict:
        """Vocabulary, Try a sentence: what the saved Vocabulary makes of
        ``text``, as a dictation would (the step before the clean-up). The
        text stays here: nothing is sent or kept. ``marks`` are the
        (start, end) of each word it changed."""
        from transcribe_whisper import load_vocab, load_sounds_like, apply_vocab_marked
        text = str(text or "")[:TRY_VOCAB_MAX_CHARS]
        try:
            words = load_vocab()
            out, changes, spans = apply_vocab_marked(text, words, load_sounds_like(words))
            return {"ok": True, "text": out, "changes": [[h, u] for h, u in changes],
                    "marks": [[a, b] for a, b in spans]}
        except Exception as e:
            _log_to_file(f"[vocab] try_vocab failed: {type(e).__name__}: {e}")
            return {"ok": False, "text": text, "changes": [], "marks": []}

    # ── Vocabulary: stars, import and export (S10) ────────────────────────

    def _vocab_state(self):
        """(words, sounds_like, starred) as saved."""
        from transcribe_whisper import load_vocab, load_sounds_like
        words = load_vocab()
        return words, load_sounds_like(words), _vocab_rank.load_stars(words)

    def get_learn_from_edits(self) -> dict:
        """Whether "suggest words from my edits" is on (settings.json
        ``learn_from_edits``, off unless exactly true): the one switch the
        Vocabulary page shows, read without get_settings' work (keys, models,
        every page's settings)."""
        try:
            return {"ok": True, "on": self._load_settings_file().get("learn_from_edits") is True}
        except Exception:
            return {"ok": True, "on": False}

    def export_vocabulary(self) -> dict:
        """Save the Vocabulary as a CSV on the Desktop (word, sounds_like,
        starred; spreadsheet-safe, UTF-8 with a byte order mark), shown in its
        folder (src/dictionary.py, src/export_files.py), as export_history
        does. It is the person's own copy: Delete all my data leaves it alone.

        Returns {"ok": True, "path", "format", "count"} or {"ok": False,
        "reason", "error": a plain sentence}."""
        try:
            words, sounds, starred = self._vocab_state()
            if not words:
                return {"ok": False, "reason": "empty", "error": VOCAB_EXPORT_EMPTY}
            path = _export_files.save(_dictionary.export_bytes(words, sounds, starred),
                                      "waffler-vocabulary", "csv")
        except Exception as e:
            _log_to_file(f"[export] vocabulary failed ({type(e).__name__})")
            return {"ok": False, "reason": "error", "error": EXPORT_FAILED}
        _log_to_file(f"[export] wrote {path.name} ({len(words)} words)")
        _export_files.reveal_in_folder(path, _platform.system())
        return {"ok": True, "path": str(path), "format": "csv", "count": len(words)}

    def preview_vocab_import(self, content, is_base64=False) -> dict:
        """What importing this file would do to the Vocabulary, without doing
        it: counts of new words, words that gain spellings or a star, words
        already there, and the rows left out with the reason (src/dictionary.py
        plan_import). ``content`` is the file's text, or its bytes as base64
        (``is_base64``) so the file's own encoding is kept. Nothing is saved.

        Returns {"ok": True, **preview_view} or {"ok": False, "error"}."""
        try:
            words, sounds, starred = self._vocab_state()
            plan = _dictionary.plan_from_payload(content, is_base64, words, sounds, starred)
        except _table_io.TableError as e:
            return {"ok": False, "error": str(e)}
        except Exception as e:
            _log_to_file(f"[vocab] import preview failed ({type(e).__name__})")
            return {"ok": False, "error": IMPORT_FAILED}
        return dict(_dictionary.preview_view(plan), ok=True)

    def import_vocabulary(self, content, is_base64=False) -> dict:
        """Import the file into the Vocabulary: the same plan as the preview,
        saved through save_vocab (so every limit holds) and the stars file.
        It only adds: words, spellings, stars. ``before`` is the Vocabulary as
        it was ({words, sounds_like, starred}), for the page's Undo, which
        puts it back through set_vocab.

        Returns {"ok": True, "changed", "words", "sounds_like", "starred",
        "before", **preview_view} or {"ok": False, "error"}."""
        from transcribe_whisper import save_vocab
        try:
            with _vocab_rank.LOCK:
                words, sounds, starred = self._vocab_state()
                plan = _dictionary.plan_from_payload(content, is_base64, words, sounds, starred)
                view = _dictionary.preview_view(plan)
                before = {"words": words, "sounds_like": sounds, "starred": starred}
                counts = plan["counts"]
                if not (counts["new"] or counts["updated"]):
                    return dict(view, ok=True, changed=False, words=words, sounds_like=sounds,
                                starred=starred, before=before)
                result = save_vocab(plan["words"], plan["sounds"])
                if not result.get("ok"):
                    return {"ok": False, "error": result.get("error") or IMPORT_FAILED}
                kept = _vocab_rank.sync_quietly(result["words"], plan["starred"], _log_to_file)
        except _table_io.TableError as e:
            return {"ok": False, "error": str(e)}
        except Exception as e:
            _log_to_file(f"[vocab] import failed ({type(e).__name__})")
            return {"ok": False, "error": IMPORT_FAILED}
        _log_to_file(f"[vocab] import: {counts['new']} added, {counts['updated']} changed, "
                     f"{counts['skipped']} left out")
        import vocab_sync as _vs
        _vs.changed_soon()
        return dict(view, ok=True, changed=True, words=result["words"],
                    sounds_like=result.get("sounds_like") or plan["sounds"], starred=kept,
                    before=before)

    def demo_overlay_show(self) -> dict:
        """Show overlay with mic feedback for wizard demo (Step 4)."""
        try:
            if _pipeline and _pipeline.overlay:
                _pipeline.overlay.show()
                # Start showing mic levels without actually recording
                if hasattr(_pipeline, 'audio'):
                    _pipeline.audio.start_monitoring()
                return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}
        return {"ok": False, "error": "Pipeline not initialized"}

    def demo_overlay_hide(self) -> dict:
        """Hide overlay after wizard demo."""
        try:
            if _pipeline and _pipeline.overlay:
                _pipeline.overlay.hide()
                # Stop mic monitoring
                if hasattr(_pipeline, 'audio'):
                    _pipeline.audio.stop_monitoring()
                return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}
        return {"ok": False, "error": "Pipeline not initialized"}

    # ── Settings API ──────────────────────────────────────────────────────────

    def _settings_file(self):
        return DATA_DIR / "settings.json"

    def _load_settings_file(self) -> dict:
        """settings.json for reading. {} when missing or unreadable. Never
        use this before a save: use _editing_settings."""
        try:
            sf = self._settings_file()
            if sf.exists():
                data = json.loads(sf.read_text(encoding="utf-8-sig"))
                return data if isinstance(data, dict) else {}
        except Exception:
            pass
        return {}

    def _save_settings_file(self, data: dict):
        """Write settings.json atomically. The replace is retried while
        another handle briefly locks the file (it is read during every
        dictation): a bare os.replace failed with "Access is denied"."""
        sf = self._settings_file()
        sf.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(sf, data)

    @contextlib.contextmanager
    def _editing_settings(self):
        """Change settings.json: ``with self._editing_settings() as stored:``.

        The read, the change and the save happen under one lock, so two
        bridge calls cannot drop each other's change. A settings.json that
        cannot be parsed is kept as settings.unreadable-<time>.json rather
        than replaced by one setting; one that cannot be opened (locked)
        raises before anything is written, where the old code read {} and
        saved just the new setting over the hotkey, provider order, private
        mode and spelling. Saved only when something changed, and not at
        all if the block raises."""
        with _settings_lock:
            sf = self._settings_file()
            sf.parent.mkdir(parents=True, exist_ok=True)
            stored, kept = read_json_for_update(sf, dict)
            if kept is not None:
                _log_to_file(f"[settings] settings.json could not be read; kept as {kept.name}")
            before = copy.deepcopy(stored)
            yield stored
            if stored != before or kept is not None:
                self._save_settings_file(stored)

    def get_theme(self) -> dict:
        """The saved theme, which the page applies when it is ready. The
        page's own localStorage is wiped at every restart (the window runs
        in private mode), so settings.json is the record. "" when none."""
        try:
            from theme import THEMES
            theme = str(self._load_settings_file().get("theme") or "").strip().lower()
            return {"theme": theme if theme in THEMES else ""}
        except Exception:
            return {"theme": ""}

    def set_theme(self, theme: str) -> dict:
        """Remember the UI theme ('cream', 'dark' or 'auto') in settings.json,
        so the next launch can paint the window in the right colour before the
        page loads (see src/theme.py). Called only when the user picks a
        theme, never at start-up (see get_theme)."""
        try:
            from theme import THEMES
            theme = str(theme or "").strip().lower()
            if theme not in THEMES:
                return {"ok": False, "error": "Unknown theme."}
            with self._editing_settings() as stored:
                stored["theme"] = theme
            return {"ok": True}
        except Exception as e:
            _log_to_file(f"[theme] could not save theme: {e}")
            return {"ok": False, "error": "Couldn't save the theme."}

    def _update_env_var(self, key: str, value: str):
        """Update or add one of the three keys in the user's .env file.

        .env is loaded with override=True (src/config.py), and pywebview lets
        the page call this method by name. So any other name (a provider's
        base URL, WAFFLER_LLAMA_SERVER, a proxy) or a line break in a value
        would let a page someone else's script got into redirect the keys and
        the audio, or name a program for Waffler to start. A key is one
        unbroken run of printable characters; anything else is refused."""
        if key not in ("OPENAI_API_KEY", "GROQ_API_KEY", "CEREBRAS_API_KEY"):
            raise ValueError("Waffler doesn't keep that in its keys file.")
        if not isinstance(value, str) or any(c.isspace() or not c.isprintable() for c in value):
            raise ValueError("That key has a space or a line break in it. Copy it again.")
        env_path = DATA_DIR / ".env"
        env_path.parent.mkdir(parents=True, exist_ok=True)
        lines = []
        if env_path.exists():
            # utf-8-sig drops a BOM an editor may have added; the rewrite below
            # then saves plain UTF-8, which is what python-dotenv reads.
            lines = env_path.read_text(encoding="utf-8-sig").splitlines()
        new_lines = []
        found = False
        for line in lines:
            if line.strip().startswith(f"{key}=") or line.strip() == key:
                new_lines.append(f"{key}={value}")
                found = True
            else:
                new_lines.append(line)
        if not found:
            new_lines.append(f"{key}={value}")
        # Readable by this account only (on a Mac, other accounts can read a
        # file in the home folder that is left at the default mode).
        fd = os.open(env_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write("\n".join(new_lines) + "\n")
        os.chmod(env_path, 0o600)

    # ── Speech to text on this computer (src/local_stt.py) ──────────────────
    def _apply_transcription_mode(self, mode) -> None:
        """A saved transcription_mode, applied to what is running: the
        transcriber is told now (it also looks for itself at every recording),
        and a Waffler that was waiting for a key starts listening when the
        choice is "on this computer". Never raises."""
        try:
            if _pipeline is not None:
                _pipeline.transcriber._refresh_backend()
                if mode == _local_stt.MODE_LOCAL:
                    # Have the model in memory before the first dictation.
                    threading.Thread(target=_local_stt.warm, daemon=True,
                                     name="LocalSTTWarm").start()
            elif mode == _local_stt.MODE_LOCAL and _is_setup_complete():
                threading.Thread(target=_initialize_pipeline, daemon=True,
                                 name="PipelineInit").start()
        except Exception as _e:
            _log_to_file(f"[local-stt] mode not applied live: {type(_e).__name__}")

    def local_stt_status(self) -> dict:
        """The model on this computer: {"ok", "mode", "available", "engine",
        "model", "label", "state" ("not_downloaded" | "downloading" | "ready"),
        "percent", "bytes_done", "bytes_total", "size_on_disk", "error",
        "cancelled", "waiting", "loaded", ..., "suits_machine", "machine_reason"}. Cheap:
        the page may poll it.

        ``suits_machine``: is this computer a good one for it (Apple Silicon,
        an NVIDIA card with room, or 8+ cores and 12+ GB)? Setup's first
        screen recommends "on this computer" when it is and a key when it is
        not (src/local_stt.py machine_verdict; read once)."""
        try:
            stored = self._load_settings_file()
            try:
                verdict = _local_stt.machine_verdict()
            except Exception as e:
                _log_to_file(f"[local-stt] machine not read: {type(e).__name__}")
                verdict = {"suits": False, "reason": "unknown"}
            return {"ok": True, "mode": _local_stt.mode_of(stored),
                    **_local_stt.model_status(stored),
                    "suits_machine": bool(verdict.get("suits")),
                    "machine_reason": str(verdict.get("reason") or "")}
        except Exception as e:
            _log_to_file(f"[local-stt] status failed: {type(e).__name__}: {e}")
            return {"ok": False, "error": "The speech model's state couldn't be read."}

    def local_stt_download(self) -> dict:
        """Start downloading the model and return at once. Progress: poll
        local_stt_status(), or define window.waffler_local_stt_changed(status),
        which is called as the percentage moves and when it ends."""
        try:
            if not _local_stt.is_available():
                return {**_local_stt.model_status(self._load_settings_file()),
                        "ok": False, "error": _local_stt.NOT_INSTALLED}

            def tell(*_progress):
                _local_stt_changed()

            def done(result):
                _log_to_file(f"[local-stt] download ended: {result.get('state')}"
                             + (" (cancelled)" if result.get("cancelled") else "")
                             + (" (failed)" if result.get("error") else ""))
                _local_stt_changed()
                if result.get("ok") and _local_stt.mode_is_local():
                    _local_stt.warm()       # this is the download's own thread
            result = _local_stt.start_download(tell, done)
            if result.get("started"):
                _log_to_file(f"[local-stt] download started: {result.get('model')} "
                             f"({result.get('bytes_total', 0) / 1e6:.0f} MB)")
            return result
        except Exception as e:
            _log_to_file(f"[local-stt] download not started: {type(e).__name__}: {e}")
            return {"ok": False, "error": _local_stt.DOWNLOAD_FAILED}

    def local_stt_cancel(self) -> dict:
        """Stop the download. What arrived is kept, so downloading again
        carries on from there."""
        try:
            return {"ok": True, "was_downloading": _local_stt.cancel_download()}
        except Exception as e:
            _log_to_file(f"[local-stt] cancel failed: {type(e).__name__}: {e}")
            return {"ok": False, "error": "The download couldn't be stopped."}

    def local_stt_remove(self) -> dict:
        """Delete the model from this computer (and from memory). The mode is
        left as it is: with "local" still chosen, dictations wait as Not sent
        cards until the model is downloaded again."""
        try:
            result = _local_stt.remove_model()
            _log_to_file(f"[local-stt] model removed ({result.get('freed_bytes', 0) / 1e6:.0f} MB)")
            _local_stt_changed()
            return result
        except Exception as e:
            _log_to_file(f"[local-stt] remove failed: {type(e).__name__}: {e}")
            return {"ok": False, "error": "The speech model couldn't be removed."}

    # ── NVIDIA's libraries, so the speech model uses the card (src/gpu_pack.py) ──
    def gpu_pack_status(self) -> dict:
        """{"ok", "offered", "state" ("no_card" | "not_needed" |
        "not_downloaded" | "downloading" | "ready"), "percent", "bytes_done",
        "bytes_total", "size_on_disk", "error", "cancelled"}. Offered only on
        Windows with an NVIDIA card and the libraries missing. Cheap after the
        first call: the page may poll it."""
        try:
            return {"ok": True, **_gpu_pack.status()}
        except Exception as e:
            _log_to_file(f"[gpu-pack] status failed: {type(e).__name__}: {e}")
            return {"ok": False, "offered": False, "state": "no_card", "error": ""}

    def gpu_pack_download(self) -> dict:
        """Start fetching NVIDIA's libraries and return at once: only ever on
        the person's click (about 1.25 GB). Progress: poll gpu_pack_status(),
        or define window.waffler_gpu_pack_changed(status). When it ends the
        speech engine uses the card from the next dictation, no restart."""
        try:
            def tell(*_progress):
                _gpu_pack_changed()

            def done(result):
                _log_to_file(f"[gpu-pack] download ended: {result.get('state')}"
                             + (" (cancelled)" if result.get("cancelled") else "")
                             + (" (failed)" if result.get("error") else ""))
                _gpu_pack_changed()
                _local_stt_changed()
            result = _gpu_pack.start_download(tell, done)
            if result.get("started"):
                _log_to_file(f"[gpu-pack] download started "
                             f"({result.get('bytes_total', 0) / 1e6:.0f} MB)")
            return result
        except Exception as e:
            _log_to_file(f"[gpu-pack] download not started: {type(e).__name__}: {e}")
            return {"ok": False, "error": _gpu_pack.DOWNLOAD_FAILED}

    def gpu_pack_cancel(self) -> dict:
        """Stop the download. What arrived is kept for the next try."""
        try:
            return {"ok": True, "was_downloading": _gpu_pack.cancel_download()}
        except Exception as e:
            _log_to_file(f"[gpu-pack] cancel failed: {type(e).__name__}: {e}")
            return {"ok": False, "error": "The download couldn't be stopped."}

    def gpu_pack_remove(self) -> dict:
        """Delete NVIDIA's libraries. A file the engine has open goes at the
        next start (``pending``); dictation goes back to the processor."""
        try:
            result = _gpu_pack.remove()
            _log_to_file(f"[gpu-pack] removed ({result.get('freed_bytes', 0) / 1e6:.0f} MB)"
                         + (", the rest at the next start" if result.get("pending") else ""))
            _gpu_pack_changed()
            return result
        except Exception as e:
            _log_to_file(f"[gpu-pack] remove failed: {type(e).__name__}: {e}")
            return {"ok": False, "error": "The graphics card files couldn't be removed."}

    # ── Tidying text and writing notes on this computer (src/local_llm.py) ──
    def local_llm_status(self) -> dict:
        """The writing model on this computer: {"ok", "mode" ("local" when the
        person chose it over their key, else "cloud"), "available", "model",
        "label", "state" ("not_downloaded" | "downloading" | "ready"),
        "percent", "bytes_done", "bytes_total", "size_on_disk", "error",
        "cancelled", "loaded", "suits_machine", "machine_reason" ("apple_silicon"
        | "low_memory" | "not_measured")}. Cheap: the page may poll it.

        ``suits_machine``: only an Apple Silicon Mac with 16 GB or more is
        offered the download (src/local_llm.py machine_verdict)."""
        try:
            return {"ok": True, "mode": _local_llm.mode_of(self._load_settings_file()),
                    **_local_llm.model_status()}
        except Exception as e:
            _log_to_file(f"[local-llm] status failed: {type(e).__name__}: {e}")
            return {"ok": False, "error": "The writing model's state couldn't be read."}

    def local_llm_download(self) -> dict:
        """Start downloading the writing model and return at once. Progress:
        poll local_llm_status(), or define window.waffler_local_llm_changed."""
        try:
            def tell(*_progress):
                _local_llm_changed()

            def done(result):
                _log_to_file(f"[local-llm] download ended: {result.get('state')}"
                             + (" (cancelled)" if result.get("cancelled") else "")
                             + (" (failed)" if result.get("error") else ""))
                _local_llm_changed()
                if result.get("ok"):
                    _local_llm.warm()       # this is the download's own thread
            result = _local_llm.start_download(tell, done)
            if result.get("started"):
                _log_to_file(f"[local-llm] download started: {result.get('model')} "
                             f"({result.get('bytes_total', 0) / 1e6:.0f} MB)")
            return result
        except Exception as e:
            _log_to_file(f"[local-llm] download not started: {type(e).__name__}: {e}")
            return {"ok": False, "error": _local_llm.DOWNLOAD_FAILED}

    def local_llm_cancel(self) -> dict:
        """Stop the download. What arrived is kept, so downloading again
        carries on from there."""
        try:
            return {"ok": True, "was_downloading": _local_llm.cancel_download()}
        except Exception as e:
            _log_to_file(f"[local-llm] cancel failed: {type(e).__name__}: {e}")
            return {"ok": False, "error": "The download couldn't be stopped."}

    def local_llm_remove(self) -> dict:
        """Delete the writing model from this computer (and from memory).
        Tidying and notes then need a key again, as before it was added."""
        try:
            result = _local_llm.remove_model()
            _log_to_file(f"[local-llm] model removed ({result.get('freed_bytes', 0) / 1e6:.0f} MB)")
            _local_llm_changed()
            return result
        except Exception as e:
            _log_to_file(f"[local-llm] remove failed: {type(e).__name__}: {e}")
            return {"ok": False, "error": "The writing model couldn't be removed."}

    def get_settings(self) -> dict:
        """Return current settings for the UI."""
        from style_layer import cleanup_mode, signature_settings, styles_by_category
        from transforms import window_view as window_view_transforms
        from command_mode import window_view as window_view_command
        from shortcut_settings import window_view as window_view_shortcuts
        from stats_insights import typing_wpm_of
        from mic_ranking import ranking_of as mic_ranking_of
        from idle_pill import enabled as idle_pill_enabled
        stored = self._load_settings_file()
        key = os.getenv("OPENAI_API_KEY", "")
        groq_key = os.getenv("GROQ_API_KEY", "")
        cerebras_key = os.getenv("CEREBRAS_API_KEY", "")

        def _mask(k):
            if len(k) > 12:
                return k[:8] + "…" + k[-4:]
            elif k:
                return "*" * len(k)
            return ""

        # Speech to text on this computer (src/local_stt.py). The setting is
        # the truth here, so the page is right the moment it is saved; the
        # transcriber reads it again for every recording.
        import local_stt as _lstt
        import platform as _plat
        local_mode = _lstt.mode_is_local(stored)
        local_whisper_active = bool(_pipeline) and local_mode
        from style_openai import _normalize_provider_order
        transcription_backend = "unknown"
        styling_backend = "unknown"
        if _pipeline:
            # Report the provider each stage tries first: the first one in the
            # user's order that has a key. This used to name Cerebras for
            # clean-up whenever a Cerebras key existed, even with Groq first,
            # and ignored the order for speech.
            transcriber = _pipeline.transcriber
            transcription_backend = getattr(transcriber, "_backend", "api")
            if transcription_backend not in ("local", "mlx", "faster"):
                has_stt = {"groq": bool(getattr(transcriber, "_groq_client", None)),
                           "openai": bool(getattr(transcriber, "client", None))}
                first = next((p for p in (getattr(transcriber, "_cloud_order", None)
                                          or ["groq", "openai"]) if has_stt.get(p)), None)
                transcription_backend = {"groq": "groq", "openai": "api"}.get(first, "none")
            styler = _pipeline.styler
            has_cleanup = {"groq": bool(getattr(styler, "_use_groq", False)),
                           "cerebras": bool(getattr(styler, "_use_cerebras", False)),
                           "openai": bool(getattr(styler, "client", None))}
            order = _normalize_provider_order(getattr(styler, "_provider_order", None))
            styling_backend = next((p for p in order if has_cleanup.get(p)), "none")
        if local_mode:
            # The two names the page has for "on this Mac" and "on this
            # computer" (ui/logic.js SPEECH_IDS). They were the names of two
            # earlier local engines; they now only say where the work is done,
            # so the page never names a provider that is not being sent audio.
            transcription_backend = "mlx" if _plat.system() == "Darwin" else "faster"
        # Tidying on this computer (src/local_llm.py): when the writing model
        # is here and there is no key, or the person chose it, it is what
        # cleans up, and the page says so instead of naming a provider.
        import local_llm as _lllm
        if _lllm.should_use(has_key=bool(key or groq_key or cerebras_key), stored=stored):
            styling_backend = _lllm.PROVIDER
        # Waffler Plus is the chosen way and there to use: then no key's
        # provider is doing the work, and the page names none as "In use".
        try:
            plus_active = bool(_account_mod().plus_ready(stored))
        except Exception:
            plus_active = False
        import meeting_assist as _ma
        return {
            "api_key_set":           bool(key),
            "api_key_masked":        _mask(key),
            "groq_key_set":          bool(groq_key),
            "groq_key_masked":       _mask(groq_key),
            "cerebras_key_set":      bool(cerebras_key),
            "cerebras_key_masked":   _mask(cerebras_key),
            # "cloud" or "local" (on this computer, no key). The model's
            # state comes from local_stt_status().
            "transcription_mode":    _lstt.mode_of(stored),
            # Waffler Plus is the way dictation runs (src/account.py
            # PLUS_SETTING; only an account that has Plus can set it).
            "dictation_plus":        stored.get("dictation_plus") is True,
            "plus_active":           plus_active,
            # "local" when the person chose the writing model on this
            # computer over their key, else "cloud" (src/local_llm.py).
            "writing_mode":          _lllm.mode_of(stored),
            # The same two facts under their older names.
            "local_whisper":         local_mode,
            "local_whisper_active":  local_whisper_active,
            "transcription_backend": transcription_backend,
            "styling_backend":       styling_backend,
            "language":              stored.get("language") or _languages.effective(None),
            "dialect":               stored.get("dialect", "auto"),
            "auto_paste":            stored.get("auto_paste", True),
            # "restore": put the user's own clipboard back after a paste
            # (the default); "keep": leave the dictation on it (what 3.15.1
            # did). macOS only; Windows always keeps it.
            "clipboard_after_paste": ("keep" if stored.get("clipboard_after_paste") == "keep"
                                      else "restore"),
            # Sound cues (src/sounds.py sounds_enabled): off until asked for.
            # Tips (src/notifier.py tips_enabled): on until turned off.
            # Anything but a real True / False in settings.json means the
            # default. Written out here because tests lift this method alone.
            "sounds":                stored.get("sounds") is True,
            "tips":                  stored.get("tips") is not False,
            # The engine's own default and clean-up, so Settings shows the
            # order Waffler really uses (it showed groq, cerebras, openai
            # while the engine ran groq, openai, cerebras).
            "provider_order":        _normalize_provider_order(stored.get("provider_order")),
            # Style (src/style_layer.py): clean-up "on" or "off", a style for
            # each kind of app ("auto" until chosen), and the email signature
            # (off, empty). Anything unreadable in settings.json is the default.
            "cleanup":               cleanup_mode(stored),
            "style_by_category":     styles_by_category(stored),
            "email_signature":       signature_settings(stored),
            # Transforms (src/transforms.py): off, no shortcut, Polish with
            # its default rules. Anything unreadable in settings.json is that.
            "transforms":            window_view_transforms(stored),
            # Command mode (src/command_mode.py): off, no shortcut, Perplexity.
            "command_mode":          window_view_command(stored),
            # Settings, Usage: how fast the person types, for the minutes-saved
            # estimate (src/stats_insights.py). 40 until set; 10 to 200.
            "typing_wpm":            typing_wpm_of(stored),
            # Vocabulary: suggest words from the edits made in the Journal
            # (src/learn_words.py). Off unless exactly true (it was on by
            # default until the owner's review); suggestions only, nothing is
            # added without a click.
            "learn_from_edits":      stored.get("learn_from_edits") is True,
            # Shortcuts, double-tap to go hands-free (src/double_tap.py): off
            # unless exactly true.
            "double_tap_handsfree":  stored.get("double_tap_handsfree") is True,
            # Two taps of the hotkey record a meeting: on unless switched off.
            "meeting_double_tap":    stored.get("meeting_double_tap") is not False,
            # Claude may read dictations as well as meetings: on unless switched off.
            "claude_dictations":     stored.get("claude_dictations") is not False,
            **_ma.settings_view(stored),     # Notice calls, Use my calendar
            # Microphones (src/mic_ranking.py): the ranked list, best first, as
            # [{name, id?}]. Empty follows the system's microphone.
            "mic_ranking":           mic_ranking_of(stored),
            # The pill between dictations, with its hover menu
            # (src/idle_pill.py): off unless exactly true. Mac only.
            "idle_pill":             idle_pill_enabled(stored),
            # Shortcuts (src/shortcut_settings.py): the Paste last and Copy last
            # shortcuts (none until set) and the cancel key (Esc until changed),
            # with the shortcuts as they are shown. The page itself is drawn
            # from get_shortcuts().
            **window_view_shortcuts(stored),
        }

    def save_settings(self, settings: dict) -> dict:
        """Save settings — updates .env and/or settings.json, applies live where possible."""
        try:
            notes  = []
            # Checked before anything is changed, so a refused value saves
            # none of the payload. The picker only offers known codes; this
            # keeps a bad one out of settings.json, where it would reach
            # speech to text as a language no provider accepts.
            if "language" in settings and not (
                    isinstance(settings["language"], str)
                    and _languages.is_valid(settings["language"])):
                return {"ok": False, "error": "Waffler doesn't know that language. "
                                              "Pick one from the list."}
            # The same for the clipboard choice: only the two it has.
            if "clipboard_after_paste" in settings and \
                    settings["clipboard_after_paste"] not in ("restore", "keep"):
                return {"ok": False, "error": CLIPBOARD_CHOICE_UNKNOWN}
            # How speech is turned into text: "cloud" or "local" (on this
            # computer). The cloud needs a key, one already saved or one in
            # this same save (src/local_stt.py).
            import local_stt as _lstt
            problem = _lstt.settings_problem(settings, has_key=bool(
                os.getenv("GROQ_API_KEY", "").strip() or os.getenv("OPENAI_API_KEY", "").strip()
                or (settings.get("groq_key") or "").strip() or (settings.get("api_key") or "").strip()))
            if problem:
                return {"ok": False, "error": problem}
            # Waffler Plus as the way dictation runs ("dictation_plus",
            # src/account.py PLUS_SETTING): a true or a false, and true only
            # on a computer signed in to an account that has Plus.
            if "dictation_plus" in settings:
                _acct = _account_mod()
                if not isinstance(settings["dictation_plus"], bool):
                    return {"ok": False, "error": _acct.FAILED}
                _has = _acct.status()
                if settings["dictation_plus"] and not (_has.get("signed_in") and _has.get("plan") == "plus"):
                    return {"ok": False, "error": _acct.PLUS_REQUIRED}
            # Who tidies text and writes notes when there is a key too:
            # "cloud" (the key) or "local" (the model on this computer).
            import local_llm as _lllm
            problem = _lllm.settings_problem(settings)
            if problem:
                return {"ok": False, "error": problem}
            # Sounds and tips are switches: a true or a false, nothing else
            # (a string "false" would otherwise count as on).
            if "sounds" in settings and not isinstance(settings["sounds"], bool):
                return {"ok": False, "error": SOUNDS_UNKNOWN}
            if "tips" in settings and not isinstance(settings["tips"], bool):
                return {"ok": False, "error": TIPS_UNKNOWN}
            import meeting_assist as _ma
            if _ma.settings_problem(settings):
                return {"ok": False, "error": _ma.settings_problem(settings)}
            # Style (Settings, Style): clean-up On or Off, a style for each
            # kind of app, the email signature. A refused value saves none of
            # the payload.
            import style_layer as _sl
            problem = _sl.settings_problem(settings)
            if problem:
                return {"ok": False, "error": problem}
            # Suggest words from my edits (Vocabulary): a true or a false.
            import learn_words as _lw
            problem = _lw.settings_problem(settings)
            if problem:
                return {"ok": False, "error": problem}
            # Typing speed (Settings, Usage): a whole number from 10 to 200.
            import stats_insights as _si
            problem = _si.settings_problem(settings)
            if problem:
                return {"ok": False, "error": problem}
            # Transforms (Settings, Transforms): switch, shortcut, Polish
            # rules, the outline, the person's own transforms. Checked as a
            # whole, including the shortcut against the dictation hotkey.
            import transforms as _tf
            if "transforms" in settings:
                problem = _tf.settings_problem(settings, self._load_settings_file())
                if problem:
                    return {"ok": False, "error": problem}
            # Command mode (Settings, Command mode): switch, hold-to-talk
            # shortcut, search engine. Checked as a whole too, including the
            # shortcut against the dictation hotkey and the Transform shortcut.
            import command_mode as _cm
            if "command_mode" in settings:
                problem = _cm.settings_problem(settings, self._load_settings_file())
                if problem:
                    return {"ok": False, "error": problem}
            # Double-tap to go hands-free (Settings, Shortcuts): a true or a
            # false (src/double_tap.py).
            import double_tap as _dt
            problem = _dt.settings_problem(settings)
            if problem:
                return {"ok": False, "error": problem}
            # The ranked list of microphones (Settings, General): at most 8,
            # each a name, none twice (src/mic_ranking.py).
            import mic_ranking as _mr
            problem = _mr.settings_problem(settings)
            if problem:
                return {"ok": False, "error": problem}
            # Show the pill when idle (Settings, General): a true or a false
            # (src/idle_pill.py).
            import idle_pill as _ipl
            problem = _ipl.settings_problem(settings)
            if problem:
                return {"ok": False, "error": problem}
            # Paste last, Copy last, the cancel key (Settings, Shortcuts): each
            # checked by the same rules as the two above, against the dictation
            # hotkey, the cancel key and every other shortcut.
            import shortcut_settings as _sc
            if _sc.touches(settings):
                problem = _sc.settings_problem(settings, self._load_settings_file())
                if problem:
                    return {"ok": False, "error": problem}
            with self._editing_settings() as stored:
                # ── OpenAI API key ────────────────────────────────────────────────
                new_key = (settings.get("api_key") or "").strip()
                if new_key and not new_key.startswith("sk-…"):
                    self._update_env_var("OPENAI_API_KEY", new_key)
                    os.environ["OPENAI_API_KEY"] = new_key
                    from openai import OpenAI as _OAI
                    if _pipeline:
                        _pipeline.transcriber.api_key = new_key
                        _pipeline.transcriber.client  = _OAI(api_key=new_key)
                        _pipeline.styler.api_key      = new_key
                        _pipeline.styler.client       = _OAI(api_key=new_key)
                    notes.append("OpenAI API key updated")

                # ── Groq API key ─────────────────────────────────────────────────
                new_groq = (settings.get("groq_key") or "").strip()
                if new_groq and not new_groq.startswith("gsk_…"):
                    self._update_env_var("GROQ_API_KEY", new_groq)
                    os.environ["GROQ_API_KEY"] = new_groq
                    _use_new_key_now("groq", new_groq)          # from the next dictation, no restart
                    notes.append("Groq API key updated")

                # ── Speech to text: on this computer, or a provider ──────────────
                # Read again for every recording (transcribe_whisper
                # _refresh_backend), so no restart. The model itself is
                # downloaded with local_stt_download().
                if _lstt.touches(settings):
                    stored[_lstt.MODE_SETTING] = settings[_lstt.MODE_SETTING]
                    notes.append("Speech to text: " + (
                        "on this computer" if settings[_lstt.MODE_SETTING] == _lstt.MODE_LOCAL
                        else "cloud"))
                    # One way is chosen: picking this one unpicks Waffler Plus.
                    stored.pop("dictation_plus", None)

                # ── Dictation through Waffler Plus (checked above) ───────────
                # Read for every dictation (transcribe_whisper _choose_plus),
                # so no restart. What ran before stays in transcription_mode:
                # it is what a dictation falls back to if Plus goes.
                if settings.get("dictation_plus") is True:
                    stored["dictation_plus"] = True
                    notes.append("Dictation: Waffler Plus")
                elif "dictation_plus" in settings:
                    stored.pop("dictation_plus", None)

                # ── Tidying and notes: this computer or the key ──────────────
                # Read for every dictation and every note (src/local_llm.py
                # should_use), so no restart.
                if _lllm.MODE_SETTING in settings:
                    stored[_lllm.MODE_SETTING] = settings[_lllm.MODE_SETTING]
                    notes.append("Tidying and notes: " + (
                        "on this computer" if settings[_lllm.MODE_SETTING] == _lllm.MODE_LOCAL
                        else "with the key"))

                # ── Language ─────────────────────────────────────────────────────
                if "language" in settings:
                    stored["language"] = settings["language"]
                    notes.append(f"Language: {settings['language']}")

                # ── Dialect / Spelling ───────────────────────────────────────────
                if "dialect" in settings:
                    stored["dialect"] = settings["dialect"]
                    notes.append(f"Spelling: {settings['dialect']}")

                # ── Auto-paste ───────────────────────────────────────────────────
                if "auto_paste" in settings:
                    stored["auto_paste"] = bool(settings["auto_paste"])
                    notes.append(f"Auto-paste: {'on' if settings['auto_paste'] else 'off'}")

                # ── Clipboard after paste ("restore" | "keep") ───────────────────
                if "clipboard_after_paste" in settings:
                    stored["clipboard_after_paste"] = settings["clipboard_after_paste"]
                    notes.append(f"Clipboard after paste: {settings['clipboard_after_paste']}")

                # ── Sound cues, and tips (read per use: no restart) ───────────────
                if "sounds" in settings:
                    stored["sounds"] = settings["sounds"]
                    notes.append(f"Sounds: {'on' if settings['sounds'] else 'off'}")
                if "tips" in settings:
                    stored["tips"] = settings["tips"]
                    notes.append(f"Tips: {'on' if settings['tips'] else 'off'}")

                # ── Vocabulary: suggest words from the edits made in the Journal ─
                if "learn_from_edits" in settings:
                    stored["learn_from_edits"] = settings["learn_from_edits"]
                    notes.append(f"Suggest words from edits: {'on' if settings['learn_from_edits'] else 'off'}")

                # ── Style: clean-up, a style per kind of app, the signature ──────
                # Read again for every dictation: no restart. The signature's
                # text is never put in the notes (they come back to the page).
                if "cleanup" in settings:
                    stored["cleanup"] = settings["cleanup"]
                    notes.append(f"Clean-up: {settings['cleanup']}")
                if "style_by_category" in settings:
                    stored["style_by_category"] = _sl.merged_styles(stored, settings)
                    notes.append("Styles: " + ", ".join(
                        f"{k} {v}" for k, v in stored["style_by_category"].items()))
                if "email_signature" in settings:
                    stored["email_signature"] = _sl.merged_signature(stored, settings)
                    notes.append(f"Email signature: {'on' if stored['email_signature']['enabled'] else 'off'}")

                # ── Typing speed: read again by every count of the stats, so
                # Settings, Usage shows the new estimate at once.
                if "typing_wpm" in settings:
                    stored["typing_wpm"] = _si.clean_typing_wpm(settings["typing_wpm"])
                    notes.append(f"Typing speed: {stored['typing_wpm']} words a minute")

                # ── Transforms: read again for every run; the shortcut and the
                # menu item are applied live (below). The notes never carry
                # the person's own wording.
                if "transforms" in settings:
                    stored["transforms"] = _tf.merged(stored, settings)
                    notes.append(f"Transforms: {'on' if stored['transforms']['enabled'] else 'off'}")

                # ── Command mode: read again for every command; the shortcut is
                # applied live (below).
                if "command_mode" in settings:
                    stored["command_mode"] = _cm.merged(stored, settings)
                    notes.append(f"Command mode: {'on' if stored['command_mode']['enabled'] else 'off'}")

                # ── Double-tap to go hands-free: applied live below, no restart.
                if _dt.touches(settings):
                    stored[_dt.SETTING] = settings[_dt.SETTING]
                    notes.append(f"Double-tap to go hands-free: {'on' if settings[_dt.SETTING] else 'off'}")

                # ── Two taps for a meeting: applied live below, no restart.
                if "meeting_double_tap" in settings:
                    stored["meeting_double_tap"] = bool(settings["meeting_double_tap"])
                    notes.append(f"Two taps for a meeting: {'on' if stored['meeting_double_tap'] else 'off'}")
                notes.extend(_ma.apply_settings(stored, settings))

                # ── Claude reads dictations too: read by the connector on each call.
                if "claude_dictations" in settings:
                    stored["claude_dictations"] = bool(settings["claude_dictations"])
                    notes.append(f"Claude reads dictations: {'on' if stored['claude_dictations'] else 'off'}")

                # ── Microphones: the ranked list, applied live below ─────────────
                if _mr.touches(settings):
                    stored[_mr.SETTING] = _mr.merged(settings)
                    notes.append(f"Microphones: {len(stored[_mr.SETTING])} ranked")

                # ── The pill between dictations: applied live below ───────────────
                if _ipl.touches(settings):
                    stored[_ipl.SETTING] = settings[_ipl.SETTING]
                    notes.append(f"Show the pill when idle: {'on' if settings[_ipl.SETTING] else 'off'}")

                # ── Shortcuts: Paste last, Copy last, the cancel key. Applied
                # live below (the cancel key by making the hotkey listener
                # again, since that is what listens for it).
                cancel_changed = False
                if _sc.touches(settings):
                    import action_hotkeys as _ah
                    cancel_before = _ah.cancel_key_of(stored)
                    for name, value in _sc.merged(stored, settings).items():
                        if value is None:
                            stored.pop(name, None)      # back to the default: no key in the file
                        else:
                            stored[name] = value
                    cancel_changed = _ah.cancel_key_of(stored) != cancel_before
                    notes.append("Shortcuts updated")

                # ── Provider fallback order ──────────────────────────────────────
                # A list like ["cerebras","groq","openai"]. Persisted AND applied
                # live to the running pipeline so reordering takes effect on the
                # very next dictation — no restart needed.
                if "provider_order" in settings and isinstance(settings["provider_order"], list):
                    from style_openai import _normalize_provider_order
                    order = _normalize_provider_order(settings["provider_order"])
                    stored["provider_order"] = order
                    if _pipeline:
                        try:
                            _pipeline.styler._provider_order = order
                            _pipeline.transcriber._cloud_order = [
                                p for p in order if p in ("groq", "openai")
                            ]
                        except Exception as _e:
                            _log_to_file(f"provider_order live-apply failed: {_e}")
                    notes.append(f"Provider order: {' → '.join(order)}")

            if _lstt.touches(settings):
                self._apply_transcription_mode(settings[_lstt.MODE_SETTING])
            if settings.get("dictation_plus") is True and _pipeline is None and _is_setup_complete():
                # No key and no model here: Waffler was waiting. It can listen now.
                threading.Thread(target=_initialize_pipeline, daemon=True,
                                 name="PipelineInit").start()
            if settings.get(_lllm.MODE_SETTING) == _lllm.MODE_LOCAL:
                # Chosen over the key: have it in memory before the next dictation.
                threading.Thread(target=_lllm.warm, daemon=True, name="LocalLLMWarm").start()
            if "transforms" in settings and _pipeline is not None:
                try:
                    _pipeline.apply_transform_settings()
                except Exception as _e:
                    _log_to_file(f"[transform] settings not applied live: {type(_e).__name__}")
            if "command_mode" in settings and _pipeline is not None:
                try:
                    _pipeline.apply_command_settings()
                except Exception as _e:
                    _log_to_file(f"[command] settings not applied live: {type(_e).__name__}")
            if _mr.touches(settings) and _pipeline is not None:
                try:
                    _pipeline.apply_mic_preferences()
                except Exception as _e:
                    _log_to_file(f"[mic] ranking not applied live: {type(_e).__name__}")
            if "meeting_double_tap" in settings and _pipeline is not None:
                _pipeline.apply_meeting_tap()          # never raises
            if _dt.touches(settings) and _pipeline is not None:
                try:
                    _pipeline.apply_double_tap()
                except Exception as _e:
                    _log_to_file(f"[double-tap] setting not applied live: {type(_e).__name__}")
            if _ipl.touches(settings) and _pipeline is not None:
                try:
                    _pipeline.apply_pill_settings()
                except Exception as _e:
                    _log_to_file(f"[pill] setting not applied live: {type(_e).__name__}")
            if _sc.touches(settings) and _pipeline is not None:
                try:
                    if cancel_changed:
                        self._restart_hotkey_listener()     # re-applies every shortcut when it is up
                    else:
                        _pipeline.apply_last_result_shortcuts()
                        _pipeline.apply_meeting_tap()             # two taps: a meeting (the listener may be new)
                except Exception as _e:
                    _log_to_file(f"[shortcut] settings not applied live: {type(_e).__name__}")

            return {"ok": True, "notes": notes}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    # ── Diagnostics / bug-report bundle ───────────────────────────────────────

    def download_logs(self) -> dict:
        """Bundle what support needs into a single zip on the user's Desktop,
        then open Finder/Explorer to it. Designed for "my friend's Waffler is
        broken, send me your logs" workflows. Nothing in it says who the
        person is or what they said.

        Includes:
          - logs/app.log, crash.log, hotkey.log  (runtime log, Python crash
                                             dumps, Windows' keyboard listener;
                                             each the last 2 MB at most)
          - config/settings.json            (the email signature and the
                                             Transforms' wording taken out,
                                             microphone identifiers dropped)
          - config/config.json, setup_complete.json
          - crashes-system/*.ips            (macOS: the last 5 crash reports)
          - sysinfo.txt                     (version, OS, pipeline, hotkey,
                                             audio devices, key presence,
                                             how many vocabulary entries)

        In every text file the home folder becomes "~", the user name
        "<user>", the computer's name "<computer>", and a device named after
        its owner ("Sam's AirPods") "<name>'s AirPods" (src/privacy_data.py).

        Deliberately EXCLUDES:
          - .env                            (API keys)
          - history.json                    (user transcripts)
          - vocab.json, vocab_sounds.json,
            vocab_stars.json                (the person's own names and terms;
                                             sysinfo says how many there are)
          - snippets.json                   (can hold an address or signature)
          - notifications.json              (which tips were shown: counters
                                             only, nothing a bug report needs)
          - mic_devices.json                (which new microphones Waffler
                                             asked about: names and answers)
          - usage.jsonl                     (what each call cost: not needed)
          - inflight.json                   (which takes were being turned into
                                             text: file names and times only)
          - audio_restarts.json             (when Waffler restarted itself
                                             because the audio system stopped
                                             answering: times only)
          - meetings (meetings.db, recordings)

        Returns:
          {"ok": True, "path": "<Desktop>/waffler-logs-...zip"}
          {"ok": False, "error": str}
        """
        import zipfile
        import platform as _plat

        try:
            from src import __version__ as _ver
        except ImportError:
            _ver = "unknown"

        try:
            home = Path.home()
            desktop = home / "Desktop"
            if not desktop.exists():
                # Headless / containerised envs may not have Desktop; fall back to home.
                desktop = home
            stamp = datetime.now().strftime("%Y-%m-%dT%H-%M-%S")
            zip_path = desktop / f"waffler-logs-{stamp}.zip"
            pairs = _privacy.personal_strings(home=home)

            def _scrubbed(text: str) -> str:
                return _privacy.scrub_for_bundle(text, pairs)

            with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                # 1) Logs from DATA_DIR, the last 2 MB of each at most so the
                # zip stays sharable over chat.
                for name in ("app.log", "crash.log", "hotkey.log"):
                    src_path = DATA_DIR / name
                    if not src_path.exists():
                        continue
                    try:
                        size = src_path.stat().st_size
                        with open(src_path, "rb") as f:
                            if size > 2 * 1024 * 1024:
                                f.seek(-2 * 1024 * 1024, 2)
                                arc = f"logs/{name}.tail"
                            else:
                                arc = f"logs/{name}"
                            zf.writestr(arc, _privacy.scrub_bytes(f.read(), pairs))
                    except Exception as e:
                        zf.writestr(f"logs/{name}.READ_ERROR", _scrubbed(str(e)))

                # 2) Settings (no keys; the signature and Transforms' wording
                # taken out). No vocabulary: its words are the person's own.
                for name in ("settings.json", "config.json", "setup_complete.json"):
                    src_path = DATA_DIR / name
                    if src_path.exists():
                        try:
                            raw = src_path.read_text(encoding="utf-8-sig")
                            if name == "settings.json":
                                raw = _privacy.settings_for_logs(raw)
                            zf.writestr(f"config/{name}", _scrubbed(raw))
                        except Exception as e:
                            zf.writestr(f"config/{name}.READ_ERROR", _scrubbed(str(e)))

                # 3) macOS system crash reports (last 5). Each .ips is ~70 KB.
                if _plat.system() == "Darwin":
                    reports_dir = home / "Library" / "Logs" / "DiagnosticReports"
                    if reports_dir.is_dir():
                        try:
                            ips_files = sorted(
                                reports_dir.glob("Waffler-*.ips"),
                                key=lambda p: p.stat().st_mtime,
                                reverse=True,
                            )[:5]
                            for ips in ips_files:
                                zf.writestr(f"crashes-system/{ips.name}",
                                            _privacy.scrub_bytes(ips.read_bytes(), pairs))
                        except Exception as e:
                            zf.writestr("crashes-system.READ_ERROR", _scrubbed(str(e)))

                # 4) Synthesised one-page system snapshot.
                try:
                    # Best-effort — every line wrapped so a single failure
                    # doesn't kill the whole snapshot.
                    def _safe(thunk, default="<error>"):
                        try:
                            return thunk()
                        except Exception:
                            return default

                    def _vocab_count():
                        data = json.loads((DATA_DIR / "vocab.json").read_text(encoding="utf-8-sig"))
                        return len(data) if isinstance(data, (list, dict)) else "?"

                    lines = [
                        f"Waffler version : {_ver}",
                        f"Generated       : {datetime.now().isoformat(timespec='seconds')}",
                        f"OS              : {_plat.system()} {_plat.release()} ({_plat.machine()})",
                        f"Python          : {sys.version.splitlines()[0]}",
                        f"DATA_DIR        : {DATA_DIR}",
                        f"PROJECT_ROOT    : {PROJECT_ROOT}",
                        "",
                        "── Pipeline ────────────────────────────────",
                        f"Pipeline init   : {_safe(lambda: _pipeline is not None)}",
                        f"Transcribe back : {_safe(lambda: getattr(_pipeline.transcriber, '_backend', '?'))}",
                        f"Style back      : {_safe(lambda: getattr(_pipeline.styler, '_backend', '?'))}",
                        f"Style model     : {_safe(lambda: getattr(_pipeline.styler, 'model', '?'))}",
                        f"Vocabulary      : {_safe(_vocab_count, 'none')} entries (the words are not included)",
                        "",
                        "── Hotkey ──────────────────────────────────",
                        f"Current config  : {_safe(lambda: self.get_hotkey_config())}",
                        "",
                        "── Audio ───────────────────────────────────",
                        f"Sample rate     : {_safe(lambda: getattr(_pipeline.recorder, 'sample_rate', '?'))}",
                        f"Devices         : {_safe(lambda: self.get_audio_devices())}",
                        "",
                        "── API keys (presence only) ───────────────",
                        f"GROQ_API_KEY    : {'set' if (os.environ.get('GROQ_API_KEY') or '').strip() else 'unset'}",
                        f"CEREBRAS_API_KEY: {'set' if (os.environ.get('CEREBRAS_API_KEY') or '').strip() else 'unset'}",
                        f"OPENAI_API_KEY  : {'set' if (os.environ.get('OPENAI_API_KEY') or '').strip() else 'unset'}",
                    ]
                    zf.writestr("sysinfo.txt", _scrubbed("\n".join(lines)))
                except Exception as e:
                    zf.writestr("sysinfo.ERROR", _scrubbed(str(e)))

                # 5) A README for the recipient — what's in here, what's NOT,
                # and how to read it.
                zf.writestr("README.txt",
                    "Waffler diagnostic bundle\n"
                    "=========================\n\n"
                    f"Generated by Waffler v{_ver} on {datetime.now().isoformat(timespec='seconds')}.\n\n"
                    "Contents:\n"
                    "  logs/app.log              — runtime log (the last 2 MB at most)\n"
                    "  logs/crash.log            — Python crash dumps\n"
                    "  logs/hotkey.log           — Windows keyboard listener\n"
                    "  config/                   — settings, with personal text taken out\n"
                    "  crashes-system/           — macOS system crash reports (.ips)\n"
                    "  sysinfo.txt               — one-page system snapshot\n\n"
                    "In every file the home folder is written ~, the user name <user>, the\n"
                    "computer's name <computer>, and a device named after its owner <name>'s.\n\n"
                    "NOT included (intentional):\n"
                    "  - API keys (.env)\n"
                    "  - Transcript history (history.json)\n"
                    "  - Vocabulary (vocab*.json): only how many entries there are\n"
                    "  - Snippets (snippets.json)\n"
                    "  - Meetings, their transcripts and recordings\n"
                    "  - The text of your email signature (left out of config/settings.json)\n"
                    "  - The wording of your Transforms (left out of config/settings.json)\n"
                    "  - Which tips were shown (notifications.json)\n"
                    "  - Which new microphones Waffler asked about (mic_devices.json)\n"
                    "  - What each call cost (usage.jsonl)\n"
                    "  - Which takes were being processed (inflight.json)\n"
                    "  - When Waffler restarted itself (audio_restarts.json)\n\n"
                    "Share this zip when reporting a bug to https://github.com/jbf-tars/Waffler/issues\n"
                )

            _log_to_file(f"[download_logs] wrote {zip_path}")

            # Open Finder/Explorer to the saved file so the user can see + share it.
            # `subprocess` is imported here because this method never had it in
            # scope: it was only imported inside OTHER methods, so both Popen
            # calls below raised NameError, which the bare `except` swallowed.
            # Net effect: the zip was written but the folder never opened and
            # nothing said why. pyflakes had been reporting this as an
            # undefined name, but the CI lint step could never fail.
            import subprocess
            try:
                if _platform.system() == "Darwin":
                    subprocess.Popen(["open", "-R", str(zip_path)])
                elif _platform.system() == "Windows":
                    subprocess.Popen(["explorer", "/select,", str(zip_path)])
            except Exception:
                pass  # File still saved; just couldn't auto-reveal.

            return {"ok": True, "path": str(zip_path)}
        except Exception as e:
            _log_to_file(f"[download_logs] failed: {e}")
            return {"ok": False, "error": str(e)}

    # ── History utilities ─────────────────────────────────────────────────────

    def export_history(self, fmt=None) -> dict:
        """Export the Journal as a file on the Desktop, then show it in its
        folder (src/history_export.py), the way download_logs does with its
        zip. ``fmt`` is "json" (every kept field), "csv" (timestamp, app,
        language, words, text; a spreadsheet will not run a cell as a
        formula) or "txt" (dated paragraphs).

        Returns {"ok": True, "path", "format", "count"} or {"ok": False,
        "error": a plain sentence, "reason"}. With no ``fmt`` it answers as it
        it always did: {"ok", "content", "count"}, the text format, and
        nothing is written."""
        history = load_history()
        if not history:
            return {"ok": False, "reason": "empty", "error": "Your Journal is empty, so there is nothing to export."}
        if fmt is None:
            return {"ok": True, "count": len(history),
                    "content": _history_export.render_txt(history)}
        if fmt not in _history_export.FORMATS:
            return {"ok": False, "reason": "format", "error": "Pick JSON, CSV or Plain text."}
        try:
            path = _history_export.write_file(
                history, fmt, _history_export.desktop_folder())
        except Exception as e:
            _log_to_file(f"[export] failed ({type(e).__name__}: {e})")
            return {"ok": False, "reason": "error",
                    "error": "Couldn't save the file. Try again."}
        _log_to_file(f"[export] wrote {path.name} ({len(history)} entries)")
        _history_export.reveal_in_folder(path, _platform.system())
        return {"ok": True, "path": str(path), "format": fmt, "count": len(history)}

    # ── One entry: delete, undo, redo ─────────────────────────────────────

    def delete_history_item(self, item_id=None, timestamp="", text="") -> dict:
        """Delete one Journal entry, and the recording kept with it.

        The entry is found by its ``item_id`` (entries saved with an id), or,
        for an older one without an id, by its ``timestamp`` and ``text``.
        It goes from history.json at once, in one atomic write; what was
        removed is kept in memory for a few seconds so the window can offer
        Undo (undo_history_change). Not sent cards have their own delete
        (delete_unsent), which also removes their file.

        Returns {"ok": True, "undo": token} or {"ok": False, "reason"}."""
        try:
            with _history_lock:
                history = _load_history_for_update()
                idx = _history_ops.find(history, item_id, timestamp, text)
                if idx < 0:
                    return {"ok": False, "reason": "not_found"}
                entry = history[idx]
                if entry.get("failed"):
                    return {"ok": False, "reason": "not_sent"}
                del history[idx]
                save_history(history)
        except Exception as e:
            _log_to_file(f"[history] could not delete an entry ({type(e).__name__}: {e})")
            return {"ok": False, "reason": "error"}
        _history_cache.invalidate()
        taken = None
        name = entry.get("audio")
        if name:
            taken = _recent_audio.take_out(DATA_DIR, name)
        token = _history_ops.SHELF.put(_history_ops.DELETED, entry, audio=taken)
        if _pipeline:
            _pipeline.swap_last_text(_history_meta.final_text(entry))
        _log_to_file(f"[history] entry deleted by the user"
                     f"{' with its recording' if taken else ''}")
        return {"ok": True, "undo": token}

    def undo_history_change(self, token) -> dict:
        """Undo the last delete or redo the window offered Undo for: the
        entry goes back where its time says (or, for a redo, the old words
        replace the new ones), with its recording if it had one. Works for a
        few seconds after; {"ok": False, "reason": "expired"} after that.
        Returns {"ok": True, "kind", "item"}."""
        record = _history_ops.SHELF.take(token)
        if record is None:
            return {"ok": False, "reason": "expired"}
        entry = record["entry"]
        try:
            with _history_lock:
                history = _load_history_for_update()
                if record["kind"] == _history_ops.DELETED:
                    if (_history_ids.is_id(entry.get("id"))
                            and _history_ops.find(history, entry["id"]) >= 0):
                        return {"ok": False, "reason": "expired"}   # already back
                    _history_ops.insert_in_order(history, entry)
                else:
                    new = record.get("now") or {}
                    idx = _history_ops.find(history, new.get("id"), new.get("timestamp", ""),
                                            new.get("text", ""))
                    if idx < 0:
                        return {"ok": False, "reason": "not_found"}
                    history[idx] = entry
                save_history(history)
        except Exception as e:
            _log_to_file(f"[history] could not undo ({type(e).__name__}: {e})")
            return {"ok": False, "reason": "error"}
        _history_cache.invalidate()
        if record["audio"]:
            _recent_audio.put_back(DATA_DIR, record["audio"])
        if _pipeline and record["kind"] == _history_ops.REPLACED:
            _pipeline.swap_last_text(_history_meta.final_text(record.get("now") or {}),
                                     _history_meta.final_text(entry))
        item = dict(entry)
        if item.get("audio") and item["audio"] in _recent_audio.names(DATA_DIR):
            item["can_redo"] = True
        return {"ok": True, "kind": record["kind"], "item": item}

    def edit_history_text(self, item_id=None, timestamp="", text="", new_text="") -> dict:
        """"Edit text" on a Journal card: keep what the person made of a
        dictation as ``edited_text`` on its entry (src/history_edit.py). The
        words that were pasted and the words the speech service wrote are not
        touched. The entry is found as delete_history_item finds it, and
        written in one atomic write under the history lock. "Copy" and "Paste
        last" use the edited text from now on.

        Returns {"ok": True, "state": "edited" | "cleared" | "unchanged",
        "item": the entry, "suggestions": [{word, sounds_like}]} or
        {"ok": False, "reason", "error": a plain sentence}. Suggestions are
        Vocabulary words the edit points to (src/learn_words.py), only when
        "Suggest words from my edits" is on; nothing is added by this call."""
        cleaned, why = _history_edit.clean(new_text)
        if why:
            return {"ok": False, "reason": why,
                    "error": EDIT_TOO_LONG if why == "too_long" else EDIT_EMPTY}
        try:
            with _history_lock:
                history = _load_history_for_update()
                idx = _history_ops.find(history, item_id, timestamp, text)
                if idx < 0:
                    return {"ok": False, "reason": "not_found", "error": EDIT_NOT_FOUND}
                old = history[idx]
                if not _history_edit.is_editable(old):
                    return {"ok": False, "reason": "not_editable", "error": EDIT_NOT_EDITABLE}
                new, state = _history_edit.apply(old, cleaned)
                if state != _history_edit.UNCHANGED:
                    history[idx] = new
                    save_history(history)
        except Exception as e:
            _log_to_file(f"[history] could not save an edit ({type(e).__name__})")
            return {"ok": False, "reason": "error", "error": EDIT_FAILED}
        if state != _history_edit.UNCHANGED:
            _history_cache.invalidate()
            if _pipeline:
                _pipeline.swap_last_text(_history_meta.final_text(old), _history_meta.final_text(new))
            _log_to_file(f"[history] a dictation's text was {state} by the user")
        suggestions = []
        if state == _history_edit.EDITED:
            # The review list on Settings, Words (src/vocab_review.py): asked
            # whatever the switch says, in the background, never in the way.
            import vocab_review as _vr
            _vr.soon(_vr.after_journal_edit, dict(new), cleaned)
            try:
                import learn_words as _lw
                if _lw.enabled(self._load_settings_file()):
                    words, sounds, _stars = self._vocab_state()
                    suggestions = _lw.suggest_for_entry(new, cleaned, words, sounds)
            except Exception as e:
                _log_to_file(f"[vocab] suggestions skipped ({type(e).__name__})")
        return {"ok": True, "state": state, "item": new, "suggestions": suggestions}

    def redo_history_item(self, item_id=None, timestamp="", text="") -> dict:
        """"Redo this take": send the entry's kept recording through speech to
        text and the clean-up again and replace the words with the result,
        in the same place (WafflerPipeline.redo_take). Nothing is pasted.
        Returns {"ok", "item", "undo"} or {"ok": False, "reason"}."""
        if not _pipeline:
            return {"ok": False, "reason": "not_ready"}
        try:
            return _pipeline.redo_take(item_id, timestamp, text)
        except Exception as e:
            _log_to_file(f"[redo] failed ({type(e).__name__}: {e})")
            return {"ok": False, "reason": "error"}

    # ── Recordings that were not sent (Journal "Not sent" cards) ─────────

    def retry_unsent(self, unsent_id: str) -> dict:
        """Try again: send a saved recording to speech to text, with the
        user's own keys. The words go into its Journal card; nothing is
        pasted. Returns {"ok", "item", "reason"} (see WafflerPipeline.resend_unsent)."""
        if not _pipeline:
            return {"ok": False, "reason": "not_ready"}
        try:
            return _pipeline.resend_unsent(str(unsent_id or ""), auto=False)
        except Exception as e:
            _log_to_file(f"[unsent] Try again failed ({type(e).__name__}: {e})")
            return {"ok": False, "reason": "error"}

    def retry_all_unsent(self) -> dict:
        """Settings' "Send now": try every waiting recording once."""
        if not _pipeline:
            return {"ok": False, "reason": "not_ready", "sent": 0, "total": 0}
        waiting = _unsent.pending(load_history(), DATA_DIR / _unsent.UNSENT_DIRNAME,
                                  include_cancelled=False)
        sent = 0
        for uid, _entry, _path in waiting:
            r = _pipeline.resend_unsent(uid, auto=False)
            if r.get("ok"):
                sent += 1
            elif r.get("reason") in (_unsent.REASON_OFFLINE, _unsent.REASON_BLOCKED,
                                     _unsent.REASON_TIMEOUT, _unsent.REASON_RATE_LIMITED):
                break   # still unreachable: no point trying the rest now
        return {"ok": True, "sent": sent, "total": len(waiting)}

    def delete_all_unsent(self) -> dict:
        """Settings' "Delete" next to Try again: every recording waiting to
        be sent goes, with its Journal card. The ones cancelled with Esc
        are not counted as waiting, so they stay (each card has Delete)."""
        if not _pipeline:
            return {"ok": False, "reason": "not_ready", "deleted": 0, "total": 0}
        waiting = _unsent.pending(load_history(), DATA_DIR / _unsent.UNSENT_DIRNAME,
                                  include_cancelled=False)
        deleted = 0
        for uid, _entry, _path in waiting:
            if _pipeline.delete_unsent(uid).get("ok"):
                deleted += 1
        if _pipeline._unsent_waiting == 0 and _tray_state_now == _tray_state.NOT_SENT:
            _set_tray_state(_tray_state.IDLE)
        return {"ok": deleted == len(waiting), "deleted": deleted, "total": len(waiting)}

    def delete_unsent(self, unsent_id: str, timestamp: str = "") -> dict:
        """Delete a Not sent recording and its Journal card.

        A card whose recording could not be saved, or whose file has gone,
        has no id: then only its Journal entry is removed, found by its
        time, and only if it is a Not sent entry."""
        if unsent_id:
            if _pipeline:
                return _pipeline.delete_unsent(str(unsent_id))
            return {"ok": False, "reason": "not_ready"}
        unsent_dir = DATA_DIR / _unsent.UNSENT_DIRNAME
        try:
            with _history_lock:
                history = _load_history_for_update()
                for i in range(len(history) - 1, -1, -1):
                    h = history[i]
                    if (isinstance(h, dict) and h.get("failed")
                            and str(h.get("timestamp", "")) == str(timestamp or "")
                            and _unsent.resolve_file(unsent_dir, _unsent.entry_id(h)) is None):
                        del history[i]
                        save_history(history)
                        return {"ok": True}
        except Exception as e:
            _log_to_file(f"[unsent] could not remove the entry: {e}")
            return {"ok": False, "reason": "error"}
        return {"ok": False, "reason": "not_found"}

    def reveal_unsent(self, unsent_id: str) -> dict:
        """Show the file: open its folder with the recording selected."""
        path = _unsent.resolve_file(DATA_DIR / _unsent.UNSENT_DIRNAME, str(unsent_id or ""))
        if path is None:
            return {"ok": False, "reason": "missing"}
        import subprocess
        try:
            if _platform.system() == "Windows":
                # One string: explorer parses /select,"<path>" itself, and a
                # Windows path cannot contain a double quote.
                subprocess.Popen(f'explorer /select,"{path}"')
            elif _platform.system() == "Darwin":
                subprocess.Popen(["open", "-R", str(path)])
            else:
                subprocess.Popen(["xdg-open", str(path.parent)])
            return {"ok": True}
        except Exception as e:
            _log_to_file(f"[unsent] could not show the file: {e}")
            return {"ok": False, "reason": "error"}

    def get_unsent_summary(self) -> dict:
        """How many recordings are waiting to be sent (Settings, Data)."""
        try:
            waiting = _unsent.pending(load_history(), DATA_DIR / _unsent.UNSENT_DIRNAME,
                                      include_cancelled=False)
        except Exception:
            waiting = []
        return {
            "count": len(waiting),
            "automatic": sum(1 for _u, e, _p in waiting if _unsent.will_auto_retry(e)),
            "provider": _pipeline._speech_provider_name() if _pipeline else "",
        }

    # ── Privacy and data (3.15) ──────────────────────────────────────────

    def get_recent_audio(self) -> dict:
        """Recent recordings (src/recent_audio.py): whether Waffler keeps
        the last few, how many are kept now, and the limit."""
        try:
            return _recent_audio.summary(DATA_DIR, self._load_settings_file())
        except Exception as e:
            _log_to_file(f"[recent audio] summary failed: {e}")
            return {"enabled": True, "count": 0, "keep": _recent_audio.KEEP}

    def set_recent_audio(self, on) -> dict:
        """Switch keeping recent recordings on or off. Off stops new ones
        being kept; delete_recent_audio removes the ones already there."""
        try:
            with self._editing_settings() as stored:
                stored[_recent_audio.SETTING] = bool(on)
            return {"ok": True, **_recent_audio.summary(DATA_DIR, stored)}
        except Exception as e:
            _log_to_file(f"[recent audio] could not save the switch: {e}")
            return {"ok": False, "error": "Couldn't change that setting. Try again."}

    def delete_recent_audio(self) -> dict:
        """Delete now: every kept recording goes, and the takes kept on disk
        while they recorded (src/take_spool.py)."""
        try:
            n = _recent_audio.delete_all(DATA_DIR)
            if _pipeline is not None:
                _pipeline._delete_spooled_takes()
            else:
                _take_spool.delete_all(DATA_DIR)
            _log_to_file(f"[recent audio] deleted {n} recording(s) on request")
            return {"ok": True, "deleted": n, **_recent_audio.summary(DATA_DIR, self._load_settings_file())}
        except Exception as e:
            _log_to_file(f"[recent audio] delete failed: {e}")
            return {"ok": False, "error": "Couldn't delete them. Try again."}

    def get_history_retention(self) -> dict:
        """How long the Journal keeps dictations: 0 keeps everything."""
        return {"keep_days": _privacy.history_keep_days(self._load_settings_file()),
                "choices": list(_privacy.HISTORY_CHOICES)}

    def preview_history_retention(self, days) -> dict:
        """How many dictations a shorter retention would delete now, so the
        window can ask before it does."""
        try:
            days = int(days)
        except (TypeError, ValueError):
            days = 0
        try:
            return {"would_delete": _privacy.count_older(load_history(), days)}
        except Exception:
            return {"would_delete": 0}

    def set_history_retention(self, days) -> dict:
        """Save the retention and apply it at once."""
        try:
            days = int(days)
        except (TypeError, ValueError):
            days = -1
        if days not in _privacy.HISTORY_CHOICES:
            return {"ok": False, "error": "Couldn't change that setting. Try again."}
        try:
            with self._editing_settings() as stored:
                stored[_privacy.HISTORY_SETTING] = days
            with _history_lock:
                history = _load_history_for_update()
                kept = _retain_history(history, force=True)
                if len(kept) != len(history):
                    save_history(kept)
            return {"ok": True, "keep_days": days, "deleted": len(history) - len(kept)}
        except Exception as e:
            _log_to_file(f"[history] could not change retention: {e}")
            return {"ok": False, "error": "Couldn't change that setting. Try again."}

    def delete_my_data(self) -> dict:
        """Delete all my data: history, usage, recent recordings, recordings
        not sent and the logs (src/privacy_data.py). Keys, the words list
        and settings stay; deleting keys too is factory_reset, which the
        window asks about separately. Waffler keeps running."""
        lock = getattr(_pipeline, "_unsent_lock", None) if _pipeline else None
        if lock is not None and not lock.acquire(timeout=2.0):
            return {"ok": False, "error": "Waffler is sending a recording. Try again in a moment."}
        _restore_input_source_shortcuts("delete all my data")
        try:
            with _history_lock:
                result = _privacy.delete_my_data(DATA_DIR)
            if _pipeline:
                _pipeline._unsent_waiting = 0
                _pipeline.forget_last_result()    # nothing left to "paste last"
                _pipeline.forget_notifier()       # tips and counters start afresh
            if _tray_state_now == _tray_state.NOT_SENT:
                _set_tray_state(_tray_state.IDLE)
            if not result["ok"]:
                _log_to_file(f"[privacy] delete all my data: could not delete {result['failed']}")
                return {"ok": False, "error": "Some of it couldn't be deleted. Close anything "
                                              "using Waffler's files and try again."}
            return {"ok": True}
        except Exception as e:
            _log_to_file(f"[privacy] delete all my data failed: {type(e).__name__}: {e}")
            return {"ok": False, "error": "Couldn't delete your data. Try again."}
        finally:
            if lock is not None:
                lock.release()

    def get_cleanup_pause(self) -> dict:
        """The clean-up pause the Journal shows at the top, or None."""
        try:
            return _cleanup_pause.view(_cleanup_pause_now, datetime.now())
        except Exception:
            return None

    def clear_history(self) -> dict:
        """Wipe all saved transcriptions."""
        try:
            with _history_lock:
                # The Undo shelf holds the entries (and recordings) deleted in
                # the last few seconds, and a token that would put one back
                # into the Journal just emptied. "Delete all my data" clears it
                # too (src/privacy_data.py).
                try:
                    _history_ops.SHELF.clear()
                except Exception:       # noqa: BLE001 - clearing the shelf never stops the Journal being cleared
                    pass
                save_history([])
            if _pipeline:
                _pipeline.forget_last_result()
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def open_url(self, url: str):
        """Open a URL in the system browser (non-blocking, with scheme validation)."""
        from urllib.parse import urlparse
        import subprocess
        import webbrowser

        # Validate URL scheme (security: only allow http/https)
        parsed = urlparse(url)
        if parsed.scheme not in ('http', 'https'):
            _log_to_file(f"open_url blocked: invalid scheme '{parsed.scheme}' in URL: {url}")
            return

        _log_to_file(f"open_url: {url[:120]}")
        try:
            if _platform.system() == "Darwin":
                subprocess.Popen(["/usr/bin/open", url])
            elif _platform.system() == "Windows":
                os.startfile(url)
            else:
                webbrowser.open(url)
        except Exception as e:
            _log_to_file(f"open_url error: {e}")
            webbrowser.open(url)

    def get_onboarding_status(self) -> dict:
        """Returns whether the app needs first-run setup."""
        openai_key = os.getenv("OPENAI_API_KEY", "").strip()
        groq_key = os.getenv("GROQ_API_KEY", "").strip()
        has_any_key = bool(openai_key or groq_key)
        setup_done = _is_setup_complete()
        # No key is needed when speech is turned into text on this computer
        # (transcription_mode "local"): that person is not sent back to setup.
        import local_stt as _lstt
        can_transcribe = has_any_key or _lstt.mode_is_local(self._load_settings_file())
        if not can_transcribe:
            # Nor when Waffler Plus is the way dictation runs (src/account.py).
            try:
                can_transcribe = _plus_chosen_here()
            except Exception:  # noqa: BLE001
                pass
        needs_setup = not setup_done or not can_transcribe
        # Where setup was left, so a Mac "Quit & Reopen" after a permission
        # carries on from the same screen. Only while setup is still needed.
        resume = ""
        if needs_setup:
            try:
                resume = str(self._load_settings_file().get("setup_step") or "")
            except Exception:
                resume = ""
        # The version an update just installed (main: the update's outcome),
        # handed over once, and only when Home is what opens: Home says
        # "Updated to Waffler <version>" with a way to what is new.
        just_updated = "" if needs_setup else str(globals().pop("_UPDATE_DONE_NOTICE", "") or "")
        return {
            "needs_setup": needs_setup,
            "just_updated": just_updated,
            "has_key": has_any_key,
            "has_openai_key": bool(openai_key),
            "has_groq_key": bool(groq_key),
            "setup_complete": setup_done,
            "resume_step": resume,
            # "local": the free way was chosen (on this computer, no key), so
            # setup opens on that and not on "add a key". Else "cloud".
            "transcription_mode": _lstt.mode_of(self._load_settings_file()),
        }

    # ── First-run setup (3.15) ──────────────────────────────────────────

    _SETUP_STEPS = ("connect", "permissions", "try", "anywhere")

    def save_setup_step(self, step: str) -> dict:
        """Remember the setup screen on show (see get_onboarding_status)."""
        if step not in self._SETUP_STEPS:
            return {"ok": False}
        try:
            with self._editing_settings() as stored:
                stored["setup_step"] = step
            return {"ok": True}
        except Exception as e:
            _log_to_file(f"[setup] step not saved: {e}")
            return {"ok": False}

    def get_start_at_login(self) -> dict:
        """{"supported", "enabled", "reason"}, read from the operating system
        (src/login_item.py), never from a remembered copy."""
        try:
            return LoginItem().status()
        except Exception as e:
            _log_to_file(f"[login item] status failed: {e}")
            return {"supported": False, "enabled": False,
                    "reason": "Couldn't check whether Waffler starts at sign-in."}

    def set_start_at_login(self, on) -> dict:
        """Switch starting at sign-in on or off. Returns {"ok", "enabled"} and,
        when it couldn't, an "error" sentence."""
        try:
            result = LoginItem().set(bool(on))
        except Exception as e:
            _log_to_file(f"[login item] set failed: {e}")
            result = {"ok": False, "enabled": False,
                      "error": "Couldn't change starting at sign-in. Try again."}
        _log_to_file(f"[login item] start at sign-in {'on' if on else 'off'}: "
                     f"ok={result.get('ok')} enabled={result.get('enabled')}")
        return result

    def start_dictation_for_setup(self) -> dict:
        """Start the real hotkey before setup's last screen sends the user to
        Notepad or TextEdit to try it. The practice listener stops first, so
        only one listener ever watches the keys."""
        try:
            self.wizard_stop_hotkey_test()
        except Exception:
            pass
        if _pipeline_running_or_starting():
            return {"ok": True}
        threading.Thread(target=_initialize_pipeline, daemon=True,
                         name="PipelineInitSetup").start()
        return {"ok": True}

    def open_licences(self) -> dict:
        """Settings > About > Licences: the bundled THIRD-PARTY-NOTICES.txt
        (src/notices.py), opened in the computer's text viewer."""
        try:
            import notices as _notices
            path = _notices.notices_path()
            if path is None:
                return {"ok": False, "error": "The licences file isn't in this copy of Waffler."}
            import subprocess
            if _platform.system() == "Darwin":
                subprocess.Popen(["/usr/bin/open", "-t", str(path)])
            elif _platform.system() == "Windows":
                os.startfile(str(path))
            else:
                return {"ok": False, "error": f"The licences are in {path}."}
            return {"ok": True}
        except Exception as e:
            _log_to_file(f"[about] licences did not open: {e}")
            return {"ok": False, "error": "Couldn't open the licences."}

    def open_practice_editor(self) -> dict:
        """Open Notepad (Windows) or TextEdit (Mac), an empty page to dictate
        into, with the real hotkey already listening."""
        self.start_dictation_for_setup()
        import subprocess
        try:
            if _platform.system() == "Darwin":
                page = _practice_page()
                subprocess.Popen(["/usr/bin/open", "-a", "TextEdit"] + ([str(page)] if page else []))
            elif _platform.system() == "Windows":
                subprocess.Popen(["notepad.exe"])
            else:
                return {"ok": False, "error": "There's no practice editor on this computer."}
            return {"ok": True}
        except Exception as e:
            _log_to_file(f"[setup] practice editor did not open: {e}")
            name = "TextEdit" if _platform.system() == "Darwin" else "Notepad"
            return {"ok": False, "error": f"Couldn't open {name}. Open any app you type in instead."}

    def request_permission(self, name: str) -> dict:
        """Setup's Allow buttons (Mac): show macOS's own prompt for one
        permission (src/mac_permissions.py). A second press after a refusal
        opens that permission's pane, because macOS won't ask twice."""
        asked = getattr(self, "_perm_asked", None)
        if asked is None:
            asked = self._perm_asked = set()
        again = name in asked
        asked.add(name)
        if name == "microphone":
            result = _mac_perms.request_microphone()
        elif name == "input_monitoring":
            result = _mac_perms.request_input_monitoring(already_asked=again)
        elif name == "accessibility":
            result = _mac_perms.request_accessibility(already_asked=again)
        else:
            return {"ok": False}
        _log_to_file(f"[permissions] asked for {name}: {result}")
        return result

    def get_fn_key_conflict(self) -> dict:
        """Mac: whether holding Fn (the hotkey) also opens the emoji picker or
        another job. Read only; Waffler never changes the setting."""
        if _platform.system() != "Darwin":
            return {"conflict": False, "title": "", "detail": ""}
        try:
            keys = self.get_hotkey_config().get("keys") or ["fn"]
            return _mac_perms.fn_conflict(_mac_perms.read_fn_usage(), keys)
        except Exception as e:
            _log_to_file(f"[fn key] check failed: {e}")
            return {"conflict": False, "title": "", "detail": ""}

    def open_keyboard_settings(self) -> dict:
        return _mac_perms.open_pane("keyboard")

    # Key shapes we will lift from the clipboard. Deliberately strict: this
    # reads the user's clipboard, so it must be incapable of returning anything
    # that is not obviously an API key. Anything not matching these is ignored
    # and never leaves the function.
    _KEY_PATTERNS = (
        # Each is anchored so it cannot match inside another key: without
        # the lookbehind, a Cerebras "csk-..." key matches the OpenAI
        # "sk-..." pattern and is filed under the wrong provider.
        ("groq",     r"(?<![A-Za-z0-9])gsk_[A-Za-z0-9]{20,}"),
        ("cerebras", r"(?<![A-Za-z0-9])csk-[A-Za-z0-9_\-]{20,}"),
        ("openai",   r"(?<![A-Za-z0-9])sk-(?:proj-)?[A-Za-z0-9_\-]{20,}"),
    )

    def peek_clipboard_key(self) -> dict:
        """Return an API key sitting on the clipboard, if there is one.

        Setup's most annoying moment is the hand-off: the user creates a key on
        the provider's site, copies it, alt-tabs back, finds the field and
        pastes. The copy has already happened, so the app can simply notice.

        Privacy: this only ever returns text matching a known key shape. Normal
        clipboard contents are never read back into the UI, never logged, and
        never stored. Returns {"found": False} for anything else.
        """
        try:
            from src.clipboard import ClipboardManager
            import re as _re
            text = (ClipboardManager.paste() or "").strip()
            if not text or len(text) > 300:
                return {"found": False}
            for provider, pattern in self._KEY_PATTERNS:
                m = _re.search(pattern, text)
                if m:
                    return {"found": True, "provider": provider, "key": m.group(0)}
            return {"found": False}
        except Exception:
            # A clipboard that cannot be read is not an error worth surfacing;
            # the user can always paste by hand.
            return {"found": False}

    def validate_api_key(self, api_key: str) -> dict:
        """Validate an OpenAI API key by making a lightweight API call."""
        api_key = (api_key or "").strip()
        if not api_key:
            return {"ok": False, "error": "No API key provided"}
        if not api_key.startswith("sk-"):
            return {"ok": False, "error": "Key should start with sk-"}
        try:
            from openai import OpenAI
            client = OpenAI(api_key=api_key)
            client.models.list()
            # Key is valid — persist it
            self._update_env_var("OPENAI_API_KEY", api_key)
            os.environ["OPENAI_API_KEY"] = api_key
            return {"ok": True, "message": "API key is valid"}
        except Exception as e:
            _log_to_file(f"[keys] OpenAI key check failed: {type(e).__name__}: {str(e)[:160]}")
            return {"ok": False, "error": key_check_error("OpenAI", e)}

    def validate_groq_key(self, api_key: str) -> dict:
        """Validate a Groq API key by listing models."""
        api_key = (api_key or "").strip()
        if not api_key:
            return {"ok": False, "error": "No API key provided"}
        if not api_key.startswith("gsk_"):
            return {"ok": False, "error": "Key should start with gsk_"}
        try:
            import groq
            client = groq.Groq(api_key=api_key)
            models = client.models.list()
            # Key is valid — persist it, and use it from the next dictation
            self._update_env_var("GROQ_API_KEY", api_key)
            os.environ["GROQ_API_KEY"] = api_key
            _use_new_key_now("groq", api_key)
            # The same answer lists the models this key can use, so setup
            # can say "Speech to text: working" and "Clean-up: working"
            # (src/first_run.py) rather than only "the key is valid".
            try:
                services = _first_run.groq_services(_first_run.model_ids(models))
            except Exception:
                services = []
            return {"ok": True, "message": "Groq key is valid", "services": services}
        except ImportError:
            return {"ok": False, "error": "Groq SDK not installed"}
        except Exception as e:
            _log_to_file(f"[keys] Groq key check failed: {type(e).__name__}: {str(e)[:160]}")
            # "kind" lets setup try again by itself after a busy moment.
            return {"ok": False, "error": key_check_error("Groq", e),
                    "kind": classify_request_error(e)}

    def validate_cerebras_key(self, api_key: str) -> dict:
        """Validate a Cerebras API key by doing a minimal chat-completions
        round-trip. We can't use the /models endpoint because some scoped
        keys lack the 'models:read' permission but still have
        text_to_speech / chat permissions."""
        api_key = (api_key or "").strip()
        if not api_key:
            return {"ok": False, "error": "No API key provided"}
        # v3.14.40 — match the prefix-check pattern used for Groq (gsk_) and
        # OpenAI (sk-). Cerebras keys always start with "csk-" (Cerebras
        # Secret Key); without this check, pasting a Groq key here previously
        # produced a confusing "Invalid Cerebras API key" from the round-trip
        # instead of the obvious "wrong provider" diagnostic.
        if not api_key.startswith("csk-"):
            return {"ok": False, "error": "Key should start with csk-"}
        try:
            from openai import OpenAI as _OpenAI
            client = _OpenAI(api_key=api_key, base_url="https://api.cerebras.ai/v1")
            # Tiny ping — 5 token budget on the smallest free-tier model.
            client.chat.completions.create(
                model="llama-3.1-8b",
                messages=[{"role": "user", "content": "Reply with just OK"}],
                max_tokens=5,
                temperature=0,
            )
            self._update_env_var("CEREBRAS_API_KEY", api_key)
            os.environ["CEREBRAS_API_KEY"] = api_key
            _use_new_key_now("cerebras", api_key)
            return {"ok": True, "message": "Cerebras key is valid"}
        except Exception as e:
            error_msg = str(e)
            lower = error_msg.lower()
            _log_to_file(f"[keys] Cerebras key check failed: {type(e).__name__}: {error_msg[:160]}")
            kind = classify_request_error(e)
            if kind in ("unauthorized", "forbidden"):
                return {"ok": False, "error": key_check_error("Cerebras", e)}
            elif "429" in error_msg or "high traffic" in lower:
                # The validation hit Cerebras's load-shedding. The key is
                # probably valid; we just can't confirm right now. Accept
                # provisionally so the user isn't blocked at setup time.
                self._update_env_var("CEREBRAS_API_KEY", api_key)
                os.environ["CEREBRAS_API_KEY"] = api_key
                _use_new_key_now("cerebras", api_key)
                return {"ok": True, "message": "Cerebras rate-limited the check; key saved (will retry on next dictation)"}
            elif "404" in error_msg and "model" in lower:
                # Specific model not on this tier — but the key is valid
                # if the auth path got us as far as a model check.
                self._update_env_var("CEREBRAS_API_KEY", api_key)
                os.environ["CEREBRAS_API_KEY"] = api_key
                _use_new_key_now("cerebras", api_key)
                return {"ok": True, "message": "Key saved (your tier may not include some models, that's fine)"}
            else:
                return {"ok": False, "error": key_check_error("Cerebras", e)}

    def test_hotkey(self) -> dict:
        """Return hotkey configuration info for the current platform."""
        import platform as plat

        # Get actual hotkey configuration for both platforms
        config = self.get_hotkey_config()
        display = config.get("display", "Win + Ctrl" if plat.system() == "Windows" else "Fn")

        return {
            "ok": True,
            "platform": plat.system(),
            "hotkey": display,
            "mode": "hold",
            "description": (
                f"Hold {display} to record. Release to stop. Press Space while holding to lock recording on (sticky mode). "
                f"Press {display} again to stop sticky mode."
            ),
        }

    def open_accessibility_settings(self) -> dict:
        """Open System Settings to the Accessibility permission panel."""
        import platform as plat
        if plat.system() != "Darwin":
            return {"ok": True, "message": "Not needed on this platform"}

        try:
            import subprocess
            # Open System Settings to Privacy & Security > Accessibility
            subprocess.run([
                "open",
                "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"
            ])
            return {"ok": True, "message": "Opening Accessibility settings"}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def open_input_monitoring_settings(self) -> dict:
        """Open System Settings to the Input Monitoring permission panel."""
        import platform as plat
        if plat.system() != "Darwin":
            return {"ok": True, "message": "Not needed on this platform"}

        try:
            import subprocess
            # Open System Settings to Privacy & Security > Input Monitoring
            subprocess.run([
                "open",
                "x-apple.systempreferences:com.apple.preference.security?Privacy_ListenEvent"
            ])
            return {"ok": True, "message": "Opening Input Monitoring settings"}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def get_input_source_popup(self) -> dict:
        """Settings: "Stop the keyboard-language popup when I hold Fn". Mac
        only; shown when it is on or would help (src/input_source_popup.py)."""
        if _platform.system() != "Darwin":
            return {"show": False, "on": False, "would_help": False, "inherited": False}
        try:
            import input_source_popup as _isp
            return _isp.view(DATA_DIR, self._load_settings_file().get("hotkey_keys"))
        except Exception as e:
            _log_to_file(f"[input source] view failed: {e}")
            return {"show": False, "on": False, "would_help": False, "inherited": False}

    def set_input_source_popup(self, on) -> dict:
        """Turn the switch on (remember macOS's input-source shortcuts, then
        switch them off) or off (put back what was remembered)."""
        if _platform.system() != "Darwin":
            return {"ok": False, "error": "This is for a Mac."}
        try:
            import input_source_popup as _isp
            result = _isp.turn_on(DATA_DIR) if on is True else _isp.turn_off(DATA_DIR)
            _log_to_file(f"[input source] switch {'on' if on is True else 'off'}: ok={result.get('ok')}")
            if not result.get("ok"):
                return {"ok": False, "on": result.get("on"),
                        "error": "macOS didn't take the change. Try again."}
            return {"ok": True, "on": result.get("on")}
        except Exception as e:
            _log_to_file(f"[input source] switch failed: {e}")
            return {"ok": False, "error": "macOS didn't take the change. Try again."}

    def factory_reset(self) -> dict:
        """Clear all Waffler data and quit the app."""
        try:
            import shutil
            data_dir = DATA_DIR
            if _pipeline:
                _pipeline.forget_last_result()
            # The record of the shortcuts Waffler changed is in the folder
            # about to go: put them back first.
            _restore_input_source_shortcuts("factory reset")
            if data_dir.exists():
                shutil.rmtree(data_dir)
                _log_to_file("[factory reset] Data directory cleared via UI")
            # Back to a first launch: nothing starts Waffler at sign-in until
            # setup switches it on again.
            try:
                LoginItem().disable()
            except Exception:
                pass

            # Delay window destruction to avoid crash
            # (can't destroy window while inside API callback - JS bridge is still active)
            def delayed_quit():
                time.sleep(0.5)  # Wait for response to be sent to JS
                global _should_quit
                _should_quit = True
                if _window_ref:
                    try:
                        _window_ref.destroy()
                        _log_to_file("[factory reset] Window destroyed successfully")
                    except Exception as e:
                        _log_to_file(f"[factory reset] Window destroy error: {e}")

            threading.Thread(target=delayed_quit, daemon=True, name="FactoryResetQuit").start()
            _log_to_file("[factory reset] Scheduled delayed quit")

            return {"ok": True, "message": "Factory reset complete"}
        except Exception as e:
            _log_to_file(f"[factory reset] Error: {e}")
            return {"ok": False, "error": str(e)}

    # ── Hotkey Config APIs ───────────────────────────────────────────────

    def _get_mac_hotkey_display(self, keys) -> str:
        """Convert Mac hotkey keys to display string."""
        if not keys:
            return "Fn"

        key_map = {
            "fn": "Fn",
            "cmd": "Command",
            "command": "Command",
            "shift": "Shift",
            "option": "Option",
            "alt": "Option",
            "control": "Control",
            "ctrl": "Control",
            "space": "Space"
        }

        parts = []
        for key in keys:
            display_key = key_map.get(key.lower(), key.capitalize())
            parts.append(display_key)

        return " + ".join(parts) if len(parts) > 1 else parts[0] if parts else "Fn"

    def get_hotkey_config(self) -> dict:
        """Return current hotkey configuration (and the key that cancels, which
        the window names wherever it says what cancels a recording)."""
        try:
            import action_hotkeys as _ah
            stored = self._load_settings_file()
            keys = stored.get("hotkey_keys")
            cancel = _ah.cancel_key_of(stored)
            cancel_display = _ah.display([cancel], _platform.system())
            if _platform.system() == "Windows":
                from windows_hotkey import KEY_TO_VK, DEFAULT_HOTKEY
            else:
                # Mac: Default to Fn (only reliable option until modifier detection is fixed)
                if not keys:
                    keys = ["fn"]
                display = self._get_mac_hotkey_display(keys)
                return {"ok": True, "keys": keys, "display": display,
                        "cancel_key": cancel, "cancel_display": cancel_display}
            if not keys or not isinstance(keys, list):
                keys = DEFAULT_HOTKEY
            for k in keys:
                if k not in KEY_TO_VK:
                    _log_to_file(f"Invalid hotkey key '{k}', falling back to default")
                    keys = DEFAULT_HOTKEY
                    break
            from hotkey_rules import display as _hk_display, WINDOWS as _HK_WIN
            return {"ok": True, "keys": keys, "display": _hk_display(keys, _HK_WIN),
                    "cancel_key": cancel, "cancel_display": cancel_display}
        except Exception:
            return {"ok": True, "keys": ["win", "ctrl"], "display": "Win + Ctrl"}

    def save_hotkey_config(self, keys) -> dict:
        """Save hotkey config and restart the listener.

        Returns {"ok": True, "keys": [...], "display": "..."} with the keys
        actually saved, or {"ok": False, "error": "<one sentence>"}. The rules
        live in src/hotkey_rules.py; the key table comes from the platform's
        own listener, so only keys it can watch are accepted."""
        try:
            if isinstance(keys, str):
                try:
                    keys = json.loads(keys)
                except ValueError:
                    keys = None

            # Platform-specific key tables
            from hotkey_rules import check as _check_hotkey
            if _platform.system() == "Windows":
                from windows_hotkey import KEY_TO_VK, MODIFIER_KEYS
                KEY_MAP = KEY_TO_VK
            elif _platform.system() == "Darwin":
                from mac_hotkey_monitor import KEY_TO_KEYCODE, MODIFIER_FLAGS
                KEY_MAP = {**KEY_TO_KEYCODE, **{k: v for k, v in MODIFIER_FLAGS.items()}}
                MODIFIER_KEYS = set(MODIFIER_FLAGS.keys())
            else:
                return {"ok": False, "error": "Changing the hotkey isn't supported on this computer."}

            verdict = _check_hotkey(keys, _platform.system(), KEY_MAP, MODIFIER_KEYS)
            if not verdict["ok"]:
                _log_to_file(f"Hotkey not saved ({keys!r}): {verdict['error']}")
                return verdict
            keys = verdict["keys"]

            # A new dictation hotkey must not overlap the Transform shortcut or
            # the Command shortcut (src/action_hotkeys.py): holding it would
            # also press the other.
            import action_hotkeys as _ah
            stored_now = self._load_settings_file()
            clash = _ah.dictation_clash_message(
                keys, list(_ah.saved_shortcuts(stored_now).values()), _platform.system(),
                cancel_key=_ah.cancel_key_of(stored_now))
            if clash:
                _log_to_file(f"Hotkey not saved ({keys!r}): it overlaps an action shortcut")
                return {"ok": False, "error": clash}

            # Save to settings.json
            with self._editing_settings() as stored:
                stored["hotkey_keys"] = keys
            _log_to_file(f"Hotkey config saved: {keys}")

            # Restart listener if pipeline is running
            if _pipeline and hasattr(_pipeline, 'hotkey_listener') and _pipeline.hotkey_listener:
                self._restart_hotkey_listener()

            return {"ok": True, "keys": keys, "display": verdict["display"]}
        except Exception as e:
            _log_to_file(f"save_hotkey_config error: {e}")
            return {"ok": False, "error": "Couldn't save the hotkey. Please try again."}

    def _restart_hotkey_listener(self):
        """Make the dictation hotkey's listener again from settings.json (the
        hotkey and the cancel key) and start it, as a change to either needs.
        The action shortcuts join the new listener before it starts (a Mac
        listens to them through its one event tap). Does nothing before the
        pipeline is up. The listener's own rules are not touched: this only
        builds it with different keys.

        One restart at a time (src/hotkey_restart.py): two quick changes used
        to stop the same listener twice and build two, which on a Mac is two
        event taps in one process. A request that a newer one has overtaken
        steps aside, and the newer one reads the settings as they are by then."""
        if not (_pipeline and hasattr(_pipeline, 'hotkey_listener') and _pipeline.hotkey_listener):
            return
        import action_hotkeys as _ah
        import hotkey_restart as _hr
        mine = _hr.SWAP.ask()
        _log_to_file("Restarting hotkey listener with new keys...")

        def _restart():
            with _hr.SWAP.turn(mine) as newest:
                if not newest:
                    _log_to_file("Hotkey listener restart superseded by a newer change")
                    return
                _pipeline.hotkey_listener.stop()        # whichever one runs now, not the one asked about
                time.sleep(0.3)  # wait for old hook to uninstall
                stored = self._load_settings_file()
                keys = stored.get("hotkey_keys")
                cancel_key = _ah.cancel_key_of(stored)
                double_tap = _double_tap.enabled(stored)
                if _platform.system() == "Windows":
                    from windows_hotkey import WindowsHotkeyListener
                    _pipeline.hotkey_listener = WindowsHotkeyListener(
                        on_press=_pipeline.on_hotkey_press,
                        on_release=_pipeline.on_hotkey_release,
                        on_cancel=_pipeline._on_hotkey_cancel,   # Esc (see its docstring)
                        keys=keys,
                        on_lock=_pipeline._on_hands_free_lock,
                        cancel_key=cancel_key,
                        double_tap=double_tap,
                    )
                elif _platform.system() == "Darwin":
                    from smart_hotkey import SmartHotkeyListener
                    _pipeline.hotkey_listener = SmartHotkeyListener(
                        on_press=_pipeline.on_hotkey_press,
                        on_release=_pipeline.on_hotkey_release,
                        on_cancel=_pipeline._on_hotkey_cancel,   # Esc (see its docstring)
                        keys=keys,
                        on_lock=_pipeline._on_hands_free_lock,
                        cancel_key=cancel_key,
                        double_tap=double_tap,
                    )
                # The action shortcuts listen through this listener's tap on a Mac,
                # so they join the new one (before start(), which on Windows does
                # not return).
                try:
                    _pipeline.apply_transform_settings()
                    _pipeline.apply_command_settings()
                    _pipeline.apply_last_result_shortcuts()
                    _pipeline.apply_meeting_tap()             # two taps: a meeting (the listener may be new)
                except Exception as _e:
                    _log_to_file(f"[shortcut] action shortcuts not re-attached: {type(_e).__name__}")
                _log_to_file("New hotkey listener starting...")
                if _platform.system() == "Windows":
                    # start() runs the hook's message loop and does not return:
                    # on a thread of its own, so the next change is not kept
                    # waiting for it. (A stop() that comes first is remembered
                    # by the listener, which then never installs its hook.)
                    threading.Thread(target=_pipeline.hotkey_listener.start, daemon=True,
                                     name="HotkeyListener").start()
                else:
                    _pipeline.hotkey_listener.start()   # returns at once; inside the turn, so it is never stopped unstarted

        threading.Thread(target=_restart, daemon=True, name="HotkeyRestart").start()

    def save_transform_hotkey(self, keys) -> dict:
        """Set the Transform shortcut (Settings, Transforms), or clear it with
        an empty list. The window's key recorder calls this with the keys it
        heard. Returns what save_hotkey_config does: {"ok": True, "keys",
        "display"} or {"ok": False, "error": "<one sentence>"}; the rules are
        src/action_hotkeys.py's."""
        try:
            if isinstance(keys, str):
                try:
                    keys = json.loads(keys)
                except ValueError:
                    return {"ok": False, "error": "Hold the keys you want, then save."}
            if keys is None:
                keys = []           # nothing given clears it, as an empty list does
            saved = self.save_settings({"transforms": {"hotkey": keys}})
            if not saved.get("ok"):
                return {"ok": False, "error": saved.get("error") or "Couldn't save the shortcut. Please try again."}
            view = _transforms.window_view(self._load_settings_file())
            return {"ok": True, "keys": view["hotkey"], "display": view["hotkey_display"]}
        except Exception as e:
            _log_to_file(f"save_transform_hotkey error: {type(e).__name__}")
            return {"ok": False, "error": "Couldn't save the shortcut. Please try again."}

    def suggest_transform_hotkey(self) -> dict:
        """Transforms is on and has no shortcut: give it the first free one of
        a short list for this kind of computer (src/action_hotkeys.py
        SUGGESTIONS). Returns {"ok", "set": True, "keys", "display"} when it
        set one, {"ok": True, "set": False} when there was nothing to do
        (off, a shortcut already, or none free). Never raises."""
        return self._suggest_action_hotkey("transform", self.save_transform_hotkey)

    def suggest_command_hotkey(self) -> dict:
        """The same for Command mode's hold-to-talk shortcut."""
        return self._suggest_action_hotkey("command", self.save_command_hotkey)

    def _suggest_action_hotkey(self, action_id: str, save) -> dict:
        try:
            stored = self._load_settings_file()
            if not _action_hotkeys.feature_on(stored, action_id) or _action_hotkeys.stored_keys(stored, action_id):
                return {"ok": True, "set": False}
            pick = _action_hotkeys.suggest(action_id, _platform.system(), stored)
            if not pick.get("ok"):
                return {"ok": True, "set": False}
            out = save(pick["keys"])
            if out.get("ok"):
                _log_to_file(f"[shortcuts] {action_id}: no shortcut was set, so it was given one")
            return {**out, "set": bool(out.get("ok"))}
        except Exception as e:
            _log_to_file(f"[shortcuts] suggest {action_id} failed: {type(e).__name__}")
            return {"ok": False, "set": False}

    def save_command_hotkey(self, keys) -> dict:
        """Set the Command shortcut (Settings, Command mode), the keys held
        while speaking an instruction, or clear it with an empty list. The
        window's key recorder calls this with the keys it heard. Returns what
        save_transform_hotkey does: {"ok": True, "keys", "display"} or
        {"ok": False, "error": "<one sentence>"}; the rules are
        src/action_hotkeys.py's, and the shortcut may not overlap the dictation
        hotkey or the Transform shortcut."""
        try:
            if isinstance(keys, str):
                try:
                    keys = json.loads(keys)
                except ValueError:
                    return {"ok": False, "error": "Hold the keys you want, then save."}
            if keys is None:
                keys = []           # nothing given clears it, as an empty list does
            saved = self.save_settings({"command_mode": {"hotkey": keys}})
            if not saved.get("ok"):
                return {"ok": False, "error": saved.get("error") or "Couldn't save the shortcut. Please try again."}
            view = _command_mode.window_view(self._load_settings_file())
            return {"ok": True, "keys": view["hotkey"], "display": view["hotkey_display"]}
        except Exception as e:
            _log_to_file(f"save_command_hotkey error: {type(e).__name__}")
            return {"ok": False, "error": "Couldn't save the shortcut. Please try again."}

    # ── Try it here (Settings, Transforms and Command mode; src/try_it.py) ────

    def _try_it_hooks(self, purpose: str) -> dict:
        """The styler's own model call and helpers, the ones a transform and a
        command use (WafflerPipeline._transform_hooks), for src/try_it.py."""
        styler = _pipeline.styler

        def usage(reply):
            record_usage_safely("gpt", input_tokens=reply.input_tokens,
                                output_tokens=reply.output_tokens, provider=reply.provider,
                                purpose=purpose)

        return dict(chat=lambda *a, **k: styler._chat(*a, **k),
                    dashes=lambda text: styler._strip_em_dashes(text),
                    profanity=lambda styled, raw: styler._restore_censored_profanity(styled, raw),
                    record_usage=usage, log=_log_to_file)

    def try_it_status(self) -> dict:
        """Can "Try it here" run? {"ok": True, "ready": bool, "needs": "" |
        "key"}: it needs a provider the styler can ask, which is what a
        transform and a command need. Never raises."""
        try:
            return _try_it.status(getattr(_pipeline, "styler", None))
        except Exception as e:
            _log_to_file(f"[try-it] status failed: {type(e).__name__}")
            return {"ok": True, "ready": False, "needs": "key"}

    def try_transform(self, text="") -> dict:
        """Settings, Transforms, "Polish it": run Polish on the text typed into
        the page's box, the way the shortcut does once it has read a selection
        (src/try_it.py). The text goes to the person's provider and the call is
        counted in Usage; nothing is read from an app, pasted or kept in the
        Journal. {"ok": True, "changed", "text"} or {"ok": False, "error": one
        sentence}. Never raises."""
        try:
            if not _try_it.ready(getattr(_pipeline, "styler", None)):
                return {"ok": False, "error": _try_it.NEEDS_KEY}
            return _try_it.transform(text, stored=self._load_settings_file(),
                                     **self._try_it_hooks("transform"))
        except Exception as e:
            _log_to_file(f"[try-it] transform failed: {type(e).__name__}")
            return {"ok": False, "error": _try_it.FAILED}

    def try_command(self, text="", instruction="") -> dict:
        """Settings, Command mode, "Do it": carry out the typed instruction on
        the text in the page's box, the way a spoken command is once it has
        been heard (src/try_it.py). {"ok": True, "action": "edit" | "draft",
        "changed", "text"}; a question is {"ok": True, "action": "ask",
        "query", "engine", "url"} and opens nothing; or {"ok": False, "error":
        one sentence}. Never raises."""
        try:
            if not _try_it.ready(getattr(_pipeline, "styler", None)):
                return {"ok": False, "error": _try_it.NEEDS_KEY}
            return _try_it.command(text, instruction, stored=self._load_settings_file(),
                                   **self._try_it_hooks("command"))
        except Exception as e:
            _log_to_file(f"[try-it] command failed: {type(e).__name__}")
            return {"ok": False, "error": _try_it.FAILED}

    def open_command_search(self, query="") -> dict:
        """Open the search "Try it here" showed for a question, in the search
        engine chosen in Settings. The page hands over the words of the
        question, never an address. {"ok": bool}. Never raises."""
        try:
            words = " ".join(str(query or "").split()) if isinstance(query, str) else ""
            if not words:
                return {"ok": False}
            engine = _command_mode.settings(self._load_settings_file())["web_engine"]
            import webbrowser
            return {"ok": bool(webbrowser.open(_command_mode.search_url(engine, words), new=2))}
        except Exception as e:
            _log_to_file(f"[try-it] search not opened: {type(e).__name__}")
            return {"ok": False}

    # ── Shortcuts (Settings, Shortcuts; src/shortcut_settings.py) ─────────────

    @staticmethod
    def _keys_argument(keys):
        """The keys a recorder sends: a list, or the JSON of one. None when it
        is neither."""
        if isinstance(keys, str):
            try:
                keys = json.loads(keys)
            except ValueError:
                return None
        if keys is None:
            return []                   # nothing given clears it, as an empty list does
        return keys if isinstance(keys, list) else None

    def get_shortcuts(self) -> dict:
        """Every shortcut for the Shortcuts page: a row each for Hold to
        dictate, Hands-free, Cancel, Transform, Command mode, Paste last and
        Copy last (their keys, whether their feature is on, and a plain
        sentence if a saved one no longer passes the rules), and the rules
        and the refused combinations, in words. {"ok": True, "platform",
        "rows", "rules"}."""
        try:
            import shortcut_settings as _sc
            stored = self._load_settings_file()
            page = _sc.view(stored)
            # The switch for double-tap to go hands-free sits under the
            # Hands-free row (src/double_tap.py): off unless exactly true.
            page["double_tap_handsfree"] = stored.get("double_tap_handsfree") is True
            # Under it, "Double-tap to record a meeting": on unless switched off.
            page["meeting_double_tap"] = stored.get("meeting_double_tap") is not False
            return page
        except Exception as e:
            _log_to_file(f"get_shortcuts error: {type(e).__name__}")
            return {"ok": False, "error": "Couldn't read your shortcuts. Please try again."}

    def check_shortcut(self, action_id, keys) -> dict:
        """Would these keys be accepted for this action? The same rules as a
        save, and nothing is saved: the key-recording dialog asks it when the
        keys are let go. {"ok": True, "keys", "display"} or {"ok": False,
        "error": "<one sentence>"} (src/shortcut_settings.py check_one)."""
        try:
            import shortcut_settings as _sc
            return _sc.check_one(action_id, self._keys_argument(keys), self._load_settings_file(),
                                 _platform.system())
        except Exception as e:
            _log_to_file(f"check_shortcut error: {type(e).__name__}")
            return {"ok": False, "error": "Couldn't check the shortcut. Please try again."}

    def save_shortcut(self, action_id, keys) -> dict:
        """Set one shortcut from the Shortcuts page, or clear it with an empty
        list (the cancel key goes back to Esc; the dictation hotkey cannot be
        cleared). Each goes through the call that has always saved it, so the
        rules are the same wherever it is set: {"ok": True, "keys", "display"}
        or {"ok": False, "error": "<one sentence>"}."""
        try:
            import shortcut_settings as _sc
            import user_messages as _um
            keys = self._keys_argument(keys)
            if keys is None:
                return {"ok": False, "error": _um.SHORTCUT_HOLD_KEYS}
            if action_id == "dictation":
                return self.save_hotkey_config(keys)
            if action_id == "transform":
                return self.save_transform_hotkey(keys)
            if action_id == "command":
                return self.save_command_hotkey(keys)
            if action_id not in ("paste_last", "copy_last", "cancel"):
                return {"ok": False, "error": _um.SHORTCUT_UNKNOWN}
            if action_id == "cancel":
                if len(keys) > 1:
                    return {"ok": False, "error": _um.SHORTCUT_ONE_KEY}
                payload = {"cancel_key": keys[0] if keys else "esc"}
            else:
                payload = {f"{action_id}_hotkey": keys}
            saved = self.save_settings(payload)
            if not saved.get("ok"):
                return {"ok": False, "error": saved.get("error") or _um.SHORTCUT_NOT_SAVED}
            return _sc.saved_view(action_id, self._load_settings_file(), _platform.system())
        except Exception as e:
            _log_to_file(f"save_shortcut error: {type(e).__name__}")
            return {"ok": False, "error": "Couldn't save the shortcut. Please try again."}

    def reset_pill_position(self) -> dict:
        """Settings, General, "Reset pill position": forget where the pill was
        dragged on every screen (pill_position.json, src/idle_pill.py), so the
        idle pill and the recording pill sit where they always did."""
        try:
            import idle_pill as _ipl
            _ipl.PillPositions(DATA_DIR / _ipl.POSITIONS_FILE).clear()
            _log_to_file("[pill] position reset")
            if _pipeline is not None:
                _pipeline.apply_pill_settings()
            return {"ok": True, "message": _user_messages.PILL_POSITION_RESET}
        except Exception as e:
            _log_to_file(f"[pill] position not reset: {type(e).__name__}")
            return {"ok": False, "error": _user_messages.PILL_POSITION_NOT_RESET}

    def reset_shortcuts(self) -> dict:
        """Put every shortcut back: the dictation hotkey to its default, Esc to
        cancel, and no shortcut for Transform, Command mode, Paste last and
        Copy last (their switches stay as they are). Returns get_shortcuts()."""
        try:
            import action_hotkeys as _ah
            import shortcut_settings as _sc
            with self._editing_settings() as stored:
                before = (stored.get("hotkey_keys"), _ah.cancel_key_of(stored))
                _sc.reset(stored)
                listener_changed = before != (stored.get("hotkey_keys"), _ah.cancel_key_of(stored))
            _log_to_file("Shortcuts reset")
            if listener_changed:
                # The hotkey or the cancel key changed: the new listener takes
                # every action shortcut with it (and before there is one,
                # start_hotkey applies them all).
                self._restart_hotkey_listener()
            elif _pipeline is not None:
                for apply in (_pipeline.apply_transform_settings, _pipeline.apply_command_settings,
                              _pipeline.apply_last_result_shortcuts):
                    try:
                        apply()
                    except Exception as _e:
                        _log_to_file(f"[shortcut] not applied after the reset: {type(_e).__name__}")
            return self.get_shortcuts()
        except Exception as e:
            _log_to_file(f"reset_shortcuts error: {type(e).__name__}")
            return {"ok": False, "error": "Couldn't reset your shortcuts. Please try again."}

    def shortcut_recording(self, active) -> dict:
        """The key-recording dialog is open (True) or closed (False): while it
        is, shortcuts neither run nor keep their keys from the dialog, so a
        combination that is already in use can be pressed to be replaced."""
        try:
            if _pipeline is not None:
                _pipeline._action_hotkeys.set_recording(bool(active))
            return {"ok": True}
        except Exception as e:
            _log_to_file(f"shortcut_recording error: {type(e).__name__}")
            return {"ok": False}

    # ── Permission APIs ─────────────────────────────────────────────────

    def check_permissions(self) -> dict:
        """Enhanced permission checking with detailed feedback."""
        # Use direct checks instead of PermissionsManager (more reliable)
        accessibility = self.check_accessibility_permission()
        input_monitoring = self.check_input_monitoring_permission()
        # The microphone is asked for in setup too (3.15). It used to be
        # reported as never granted, so the first practice recording was the
        # moment macOS asked, mid-hold, and it came back silent.
        mic_status = _mac_perms.microphone_status()
        mic = mic_status in ("granted", "not_applicable")

        result = {
            "ok": True,
            "platform": "Darwin" if sys.platform == "darwin" else sys.platform,
            "accessibility_granted": accessibility,
            "input_monitoring_granted": input_monitoring,
            "mic_granted": mic,
            "mic_status": mic_status,
            # Windows' own switch (src/mic_users.py): it explains silence, and is no reason to wait.
            "mic_blocked": _mac_perms.mic_blocked(),
            "all_granted": accessibility and input_monitoring and mic,
        }

        return result

    def get_permission_explanations(self) -> dict:
        """Get explanations for why each permission is needed."""
        permissions_mgr = PermissionsManager()
        return permissions_mgr.PERMISSION_EXPLANATIONS

    def request_accessibility_permission(self) -> dict:
        """Enhanced accessibility permission request with step-by-step guidance."""
        permissions_mgr = PermissionsManager()
        return permissions_mgr.request_accessibility_permission()

    def open_permission_settings(self, permission_type: str) -> dict:
        """Open the relevant system settings page for the given permission."""
        permissions_mgr = PermissionsManager()
        return permissions_mgr.open_permission_settings(permission_type)

    def request_input_monitoring_permission(self) -> dict:
        """Request input monitoring permission for Fn key detection."""
        permissions_mgr = PermissionsManager()
        result = permissions_mgr.check_input_monitoring_permission()
        
        if result.status.value == "granted":
            return {"ok": True, "message": "Input monitoring already granted"}
        elif result.status.value == "not_applicable":
            return {"ok": True, "message": "Not needed on this platform"}
        else:
            # Open settings for manual grant
            return permissions_mgr.open_permission_settings("input_monitoring")

    def request_mic_permission(self) -> dict:
        """Enhanced microphone permission request."""
        permissions_mgr = PermissionsManager()
        return permissions_mgr.request_microphone_permission()

    def trigger_permission_requests(self) -> dict:
        """
        Trigger macOS permission prompts by attempting to use the APIs.
        This causes macOS to show system dialogs and add Waffler to permission lists.
        Only runs on macOS. Fails silently on other platforms.
        """
        if sys.platform != "darwin":
            _log_to_file("[INFO] Permission triggers skipped (not macOS)")
            return {"ok": True, "platform": sys.platform, "triggered": False}

        try:
            _log_to_file("[INFO] Triggering macOS permission requests...")

            # Trigger Accessibility permission prompt
            from ApplicationServices import AXIsProcessTrusted
            AXIsProcessTrusted()
            _log_to_file("[INFO] Accessibility permission trigger called")

            # Note: Input Monitoring permission will be triggered automatically
            # when the user first tries to use the Fn key hotkey. No need to
            # create event taps here as it can interfere with the actual hotkey listener.

            return {"ok": True, "platform": "darwin", "triggered": True}

        except Exception as e:
            _log_to_file(f"[INFO] Permission trigger error: {e}")
            # Fail silently - users can still use "Open System Settings" buttons
            return {"ok": True, "platform": "darwin", "triggered": False, "error": str(e)}

    # ── Wizard Hotkey Test API ─────────────────────────────────────────────

    def wizard_init_step2(self) -> dict:
        """Start hotkey monitor for wizard Step 2 (hotkey detection feedback)."""
        global _wizard_step2_monitor
        try:
            # Clean up any existing monitor
            if _wizard_step2_monitor:
                try:
                    _wizard_step2_monitor.stop()
                except Exception:
                    pass
                _wizard_step2_monitor = None

            _log_to_file("Starting hotkey monitor for wizard Step 2...")
            stored = self._load_settings_file()
            keys = stored.get("hotkey_keys")

            if _platform.system() == "Windows":
                _wizard_step2_monitor = WindowsHotkeyListener(
                    on_press=lambda: None,  # No action needed - just monitoring state
                    on_release=lambda: None,
                    keys=keys,
                )
                threading.Thread(target=_wizard_step2_monitor.start, daemon=True, name="WizardStep2Monitor").start()
            else:
                _wizard_step2_monitor = SmartHotkeyListener(
                    on_press=lambda: None,  # No action needed - just monitoring state
                    on_release=lambda: None,
                )
                _wizard_step2_monitor.start()

            _log_to_file("Wizard Step 2 hotkey monitor started")
            return {"ok": True}
        except Exception as e:
            _log_to_file(f"Wizard Step 2 init error: {e}")
            return {"ok": False, "error": str(e)}

    def wizard_cleanup_step2(self) -> dict:
        """Stop hotkey monitor for wizard Step 2."""
        global _wizard_step2_monitor
        try:
            if _wizard_step2_monitor:
                _wizard_step2_monitor.stop()
                _wizard_step2_monitor = None
                _log_to_file("Wizard Step 2 monitor stopped")
            return {"ok": True}
        except Exception as e:
            _log_to_file(f"Wizard Step 2 cleanup error: {e}")
            return {"ok": False, "error": str(e)}

    def wizard_start_hotkey_test(self, device_index) -> dict:
        """Start setup's practice: its own hotkey listener, recorder,
        transcriber and styler, so holding the hotkey on the "Hold ... and
        talk" screen runs a full dictation (transcription and clean-up) into
        the screen instead of into another app."""
        global _wizard_recorder, _wizard_hotkey, _wizard_transcriber, _wizard_styler
        global _wizard_recording, _wizard_result, _wizard_overlay
        try:
            # The real hotkey is already listening (setup's last screen was
            # reached and then left with Back): two listeners would both
            # record, so the practice doesn't start.
            if _pipeline_running_or_starting():
                return {"ok": False, "error": "Waffler is already listening. Hold the hotkey in "
                                              "any app to try it there."}
            # Starting again (after a hotkey change) replaces the old
            # listener rather than adding a second one.
            if _wizard_hotkey is not None or _wizard_recorder is not None:
                self.wizard_stop_hotkey_test()

            # Keys come first: without one there is nothing to try.
            openai_key = os.getenv("OPENAI_API_KEY", "")
            groq_key = os.getenv("GROQ_API_KEY", "")
            # (Unless speech is turned into text on this computer: then the
            # practice needs no key, like every dictation after it.)
            if not openai_key and not groq_key and not _local_stt.mode_is_local():
                # Keys are the step before this one (step 2 of 3 on Windows,
                # 3 of 4 on a Mac); this used to say "Complete Step 1".
                # (Nor is one needed with Waffler Plus the chosen way: the
                # practice goes through it, like every dictation after it.)
                if not _plus_chosen_here():
                    return {"ok": False, "error": "No API key found. Go back a step and add your key."}

            # A Mac that refused the microphone opens a stream that only
            # ever delivers silence. Say so before the user tries.
            if _mac_perms.microphone_status() in ("denied", "restricted"):
                return {"ok": False, "mic": "denied",
                        "error": "Waffler isn't allowed to use the microphone. Allow it in "
                                 "System Settings, then come back."}

            try:
                device_index = int(device_index) if device_index is not None else None
            except (TypeError, ValueError):
                device_index = None
            _wizard_result = None
            _wizard_recording = False

            # The practice recorder uses the microphone picked on screen; it
            # used to ignore it and always record from the default one. Left
            # alone, it chooses as dictations do (the ranking, else the
            # system's microphone), not by a saved index.
            # The microphone picked on screen is kept by NAME, not by its
            # PortAudio index: the list is renumbered each time a stream is made
            # (PortAudio is started again), so an index pinned now could be a
            # different microphone by the time the practice records.
            _picked = None
            if device_index is not None:
                try:
                    import mic_devices as _md_pick
                    _picked = _mic_ranking.name_at_index(device_index, _md_pick.pa_inputs())
                except Exception as _e:
                    _log_to_file(f"Wizard microphone pick not read: {type(_e).__name__}")
            _wizard_recorder = AudioRecorder(
                sample_rate=16000, channels=1, device_index=None,
                device_resolver=_mic_ranking.open_resolver(
                    lambda: _mic_ranking.with_pick_first(_read_settings_now(), _picked),
                    read_legacy=get_selected_device_index))

            # Create overlay for wizard Step 4 visual feedback.
            # Previously skipped due to threading-crash concerns, but the
            # overlay launches as a SUBPROCESS so it's GIL-independent.
            # Wrap in try/except so any spawn failure doesn't take down the
            # wizard — recording still works, just without the waffle pill.
            _wizard_overlay = None
            try:
                from src.overlay import RecordingOverlay
                _wizard_overlay = RecordingOverlay(on_quit_request=_on_overlay_quit_request)
                _wizard_overlay.prestart()
                _log_to_file("Wizard overlay started for Try-It step")
            except Exception as _e:
                _log_to_file(f"Wizard overlay init failed (recording still works): {_e}")
                _wizard_overlay = None

            _wizard_transcriber = WhisperTranscriber(
                api_key=openai_key, groq_api_key=groq_key,
            )
            # The practice is a dictation: through Waffler Plus when that is
            # the chosen way (src/transcribe_whisper.py _choose_plus).
            _wizard_transcriber.plus_allowed = True
            # The same clean-up every dictation gets (setup used to stop at
            # the transcription, so it never showed what Waffler does).
            try:
                _wizard_styler = OpenAIStyler(
                    api_key=openai_key,
                    max_tokens=1024,
                    prompt_style=getattr(_config, "prompt_style", "normal") or "normal",
                    groq_api_key=groq_key,
                    cerebras_api_key=os.getenv("CEREBRAS_API_KEY", ""),
                )
            except Exception as _e:
                _log_to_file(f"Wizard styler init failed (words shown as said): {_e}")
                _wizard_styler = None

            # Create temporary hotkey listener
            stored = self._load_settings_file()
            keys = stored.get("hotkey_keys")
            if _platform.system() == "Windows":
                _wizard_hotkey = WindowsHotkeyListener(
                    on_press=_wizard_on_press,
                    on_release=_wizard_on_release,
                    keys=keys,
                )
                threading.Thread(
                    target=_wizard_hotkey.start, daemon=True, name="WizardHotkeyThread"
                ).start()
            else:
                # The saved keys, so a hotkey picked on this screen is the one
                # the practice listens for.
                _wizard_hotkey = SmartHotkeyListener(
                    on_press=_wizard_on_press,
                    on_release=_wizard_on_release,
                    keys=keys,
                )
                # Start directly - pynput creates its own thread internally
                # Running in background thread causes macOS dispatch queue crashes
                _wizard_hotkey.start()

            config = self.get_hotkey_config()
            display = config.get("display", "Win + Ctrl")
            _log_to_file("Wizard hotkey test started")
            return {"ok": True, "message": f"Press {display} to start recording"}
        except Exception as e:
            _log_to_file(f"Wizard hotkey test error: {e}")
            return {"ok": False, "error": "Couldn't start the test recording. Try again, or skip "
                                          "for now and try it from the Journal."}

    def wizard_stop_hotkey_test(self) -> dict:
        """Stop the temporary wizard hotkey listener and clean up.

        CRITICAL: the wizard's ``_wizard_recorder`` owns its own
        ``sd.InputStream``. Setting ``_wizard_recorder = None`` without
        first draining the stream is the wizard→pipeline handoff segfault
        (Bug B v3): CoreAudio's HAL thread can fire one last callback
        into the freed CFFI closure while ``WafflerPipeline`` is
        constructing its own InputStream a few ms later. We MUST call
        ``shutdown()`` (full stop → drain → close sequence under
        ``_STREAM_LOCK``) before dropping the reference. ``shutdown()``
        is bounded by an internal 2s watchdog so a wedged audio device
        can't block the wizard close.
        """
        global _wizard_hotkey, _wizard_recorder, _wizard_transcriber, _wizard_styler
        global _wizard_recording, _wizard_overlay
        try:
            if _wizard_hotkey:
                _wizard_hotkey.stop()
                _wizard_hotkey = None
            if _wizard_recorder:
                if _wizard_recording:
                    try:
                        _wizard_recorder.stop()
                    except Exception:
                        pass
                    _wizard_recording = False
                # Fully tear down the InputStream BEFORE dropping the
                # Python reference. Without this, the HAL thread can fire
                # into the freed CFFI closure when the main pipeline
                # creates its own stream a few ms later.
                try:
                    _wizard_recorder.shutdown()
                except Exception as _e:
                    _log_to_file(f"Wizard recorder shutdown failed: {_e}")
            if _wizard_overlay:
                _wizard_overlay.stop()
                _wizard_overlay = None
            _wizard_recorder = None
            _wizard_transcriber = None
            _wizard_styler = None
            _log_to_file("Wizard hotkey test stopped (recorder drained)")
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def complete_setup(self) -> dict:
        """Called when the setup wizard finishes. Initializes the pipeline
        in a background thread so the IPC returns immediately and the
        webview doesn't block while pipeline init runs (which can take
        2-3 seconds for OpenAI/Cerebras client construction).

        Earlier versions ran this synchronously to dodge an SSL crash
        from PyInstaller-bundled httpx on Windows worker threads — but
        that long-blocking IPC then crashed EdgeChromium's GUI thread
        in C code (different crash, no Python frame in the dump). With
        the main-thread SSL context monkey-patch from main() in place,
        background-thread pipeline init is now safe again: every httpx
        client reuses the pre-built context regardless of which thread
        constructs it.
        """
        try:
            _mark_setup_complete()
            # Setup is over: nothing to resume next time.
            try:
                with self._editing_settings() as stored:
                    stored.pop("setup_step", None)
            except Exception:
                pass
            threading.Thread(
                target=_initialize_pipeline,
                daemon=True,
                name="PipelineInit",
            ).start()
            return {"ok": True, "message": "Setup complete! Waffler is ready."}
        except Exception as e:
            _log_to_file(f"complete_setup error: {e}")
            import traceback
            _log_to_file(traceback.format_exc())
            return {"ok": False, "error": str(e)}

    # ── Snippets API ──────────────────────────────────────────────────────────

    def _snippets_file(self):
        return DATA_DIR / "snippets.json"

    def get_snippets(self) -> list:
        """The saved snippets, [{trigger, expansion}], in the order they were
        saved (src/snippets.py)."""
        return _snippets.load(self._snippets_file())

    def set_snippets(self, snippets: list) -> dict:
        """Save the snippets (snippets.json, UTF-8, written atomically).

        The list is tidied first (src/snippets.py clean: outer space
        stripped, empty ones dropped, a trigger already there in other
        capitals dropped) and held to the limits; the saved list comes back
        as ``snippets``, so the page shows what was kept. A list that is over
        a limit is refused whole with one plain sentence, and nothing is
        saved. The next dictation reads the file, so no restart is needed."""
        cleaned, error = _snippets.clean(snippets)
        if error:
            return {"ok": False, "error": error}
        try:
            sf = self._snippets_file()
            sf.parent.mkdir(parents=True, exist_ok=True)
            with _snippets_lock:
                # A snippets.json that can't be read (a hand edit gone wrong)
                # is kept aside, not written over; one that is locked stops
                # the save.
                read_json_for_update(sf, list)
                write_json_atomic(sf, cleaned)
            return {"ok": True, "count": len(cleaned), "snippets": cleaned}
        except Exception as e:
            _log_to_file(f"[snippets] not saved: {type(e).__name__}: {e}")
            return {"ok": False, "error": "Couldn't save your snippets. Try again."}

    def export_snippets(self, fmt="csv") -> dict:
        """Save the snippets as a file on the Desktop: ``fmt`` "csv" (trigger
        and expansion; spreadsheet-safe, UTF-8 with a byte order mark) or "json"
        (the shape snippets.json has). Shown in its folder, like the other
        exports (src/snippets_io.py, src/export_files.py).

        Returns {"ok": True, "path", "format", "count"} or {"ok": False,
        "reason", "error"}."""
        if fmt not in _snippets_io.FORMATS:
            return {"ok": False, "reason": "format", "error": EXPORT_FORMAT_UNKNOWN}
        try:
            items = self.get_snippets()
            if not items:
                return {"ok": False, "reason": "empty", "error": SNIPPETS_EXPORT_EMPTY}
            path = _export_files.save(_snippets_io.export_bytes(items, fmt), "waffler-snippets", fmt)
        except Exception as e:
            _log_to_file(f"[export] snippets failed ({type(e).__name__})")
            return {"ok": False, "reason": "error", "error": EXPORT_FAILED}
        _log_to_file(f"[export] wrote {path.name} ({len(items)} snippets)")
        _export_files.reveal_in_folder(path, _platform.system())
        return {"ok": True, "path": str(path), "format": fmt, "count": len(items)}

    def preview_snippets_import(self, content, is_base64=False) -> dict:
        """What importing this file would do to the snippets, without doing it
        (src/snippets_io.py plan_import). ``content`` is the text of a CSV or
        JSON file, or its bytes as base64. Nothing is saved.

        Returns {"ok": True, **preview_view} or {"ok": False, "error"}."""
        try:
            plan = _snippets_io.plan_from_payload(content, is_base64, self.get_snippets())
        except _table_io.TableError as e:
            return {"ok": False, "error": str(e)}
        except Exception as e:
            _log_to_file(f"[snippets] import preview failed ({type(e).__name__})")
            return {"ok": False, "error": IMPORT_FAILED}
        return dict(_snippets_io.preview_view(plan), ok=True)

    def import_snippets(self, content, is_base64=False) -> dict:
        """Import the file into the snippets: the preview's plan, saved through
        set_snippets (so the editor's tidying and limits hold). It only adds;
        a phrase that is already a snippet keeps its text. ``before`` is the
        list as it was, for the page's Undo, which puts it back through
        set_snippets.

        Returns {"ok": True, "changed", "snippets", "before", **preview_view}
        or {"ok": False, "error"}."""
        try:
            before = self.get_snippets()
            plan = _snippets_io.plan_from_payload(content, is_base64, before)
        except _table_io.TableError as e:
            return {"ok": False, "error": str(e)}
        except Exception as e:
            _log_to_file(f"[snippets] import failed ({type(e).__name__})")
            return {"ok": False, "error": IMPORT_FAILED}
        view = _snippets_io.preview_view(plan)
        if not plan["counts"]["new"]:
            return dict(view, ok=True, changed=False, snippets=before, before=before)
        saved = self.set_snippets(plan["snippets"])
        if not saved.get("ok"):
            return {"ok": False, "error": saved.get("error") or IMPORT_FAILED}
        _log_to_file(f"[snippets] import: {plan['counts']['new']} added, {plan['counts']['skipped']} left out")
        return dict(view, ok=True, changed=True, snippets=saved["snippets"], before=before)

    # ── Usage Tracking API ─────────────────────────────────────────────────
    def get_usage_stats(self) -> dict:
        """Return usage statistics for display in Settings.

        Now includes today / this-week / this-month buckets and a
        per-provider breakdown (Groq · Cerebras · OpenAI) so the
        Usage card in Settings can show where the money is going.
        """
        usage = load_usage()

        now = datetime.now()
        today_iso = now.strftime("%Y-%m-%d")
        current_month = now.strftime("%Y-%m")
        # ISO week start (Monday)
        from datetime import timedelta as _td
        week_start = (now - _td(days=now.weekday())).strftime("%Y-%m-%d")

        # Aggregates
        total_cost = 0.0
        month_cost = 0.0
        week_cost = 0.0
        today_cost = 0.0
        # Rewrites of selected text (record_usage purpose "transform") are
        # real spend and stay in every total, but they are not dictations:
        # "about X a dictation" must not count them.
        transform_cost = 0.0
        transform_count = 0
        # The same for spoken commands (purpose "command"): the speech to text
        # of the instruction and the model's answer. A command is counted once,
        # by its model call; its speech is not one of the "transcriptions".
        command_cost = 0.0
        command_count = 0
        command_speech = 0
        whisper_count = 0
        gpt_count = 0
        total_duration = 0.0
        total_input_tokens = 0
        total_output_tokens = 0

        # Per-provider buckets: { provider: { cost, count, type counts } }
        by_provider: dict = {}

        for entry in usage:
            provider = (entry.get("provider") or "unknown").lower()
            # Done on this computer ("local", "ondevice"; MODEL_RATES): free,
            # whatever an older row says it cost (before 4.0.1 these were
            # priced at OpenAI's rate).
            cost = 0.0 if provider in ("local", "ondevice") else entry.get("cost_usd", 0)
            total_cost += cost
            purpose = entry.get("purpose")
            if purpose == "transform":
                transform_cost += cost
                transform_count += 1
            etype = entry.get("type")
            if purpose == "command":
                command_cost += cost
                if etype == "gpt":
                    command_count += 1

            if etype == "whisper":
                if purpose == "command":
                    command_speech += 1
                else:
                    whisper_count += 1
                    total_duration += entry.get("duration_seconds", 0)
            elif etype == "gpt":
                gpt_count += 1
                total_input_tokens += entry.get("input_tokens", 0)
                total_output_tokens += entry.get("output_tokens", 0)

            # Bucket by date
            ts = entry.get("timestamp", "")
            if ts.startswith(current_month):
                month_cost += cost
            if ts[:10] >= week_start:
                week_cost += cost
            if ts.startswith(today_iso):
                today_cost += cost

            # Per-provider running totals
            bucket = by_provider.setdefault(provider, {
                "cost_usd": 0.0,
                "count": 0,
                "whisper_count": 0,
                "gpt_count": 0,
                # Calls priced at an unpublished rate (Cerebras). The panel
                # marks the provider's cost as an estimate when this is > 0.
                "estimated_count": 0,
            })
            bucket["cost_usd"] += cost
            bucket["count"] += 1
            if _entry_rate_is_estimate(entry):
                bucket["estimated_count"] += 1
            if etype == "whisper":
                bucket["whisper_count"] += 1
            elif etype == "gpt":
                bucket["gpt_count"] += 1

        # Round per-provider costs for clean display
        for p, b in by_provider.items():
            b["cost_usd"] = round(b["cost_usd"], 6)

        transcription_count = whisper_count
        avg_cost = ((total_cost - transform_cost - command_cost) / transcription_count
                    if transcription_count > 0 else 0)

        return {
            "total_cost_usd": round(total_cost, 4),
            "month_cost_usd": round(month_cost, 4),
            "week_cost_usd": round(week_cost, 4),
            "today_cost_usd": round(today_cost, 4),
            "transcription_count": transcription_count,
            "gpt_count": gpt_count,
            "total_duration_seconds": round(total_duration, 2),
            "total_input_tokens": total_input_tokens,
            "total_output_tokens": total_output_tokens,
            "avg_cost_per_transcription": round(avg_cost, 4),
            "transform_count": transform_count,
            "transform_cost_usd": round(transform_cost, 6),
            "command_count": command_count,
            "command_cost_usd": round(command_cost, 6),
            "by_provider": by_provider,
        }

    def reset_usage(self) -> dict:
        """Reset/clear all usage statistics."""
        try:
            save_usage([])
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def restart_app(self) -> dict:
        """Quit and relaunch Waffler.

        Used after settings changes that require a fresh process to
        pick up — most notably API key changes, since the styler's
        client objects (OpenAI / Groq / Cerebras) are constructed once
        at pipeline init and don't re-read the keys on the fly. Without
        a restart the user saves a new Cerebras key, expects it to take
        over fallback duties, and is confused when Groq is still being
        called with the old key.

        Strategy per platform:
          - **macOS (v3.14.30)** — spawn a *detached* shell that polls
            our PID, and once we're gone, calls ``/usr/bin/open -n`` on
            the .app bundle. This is the Sparkle-updater pattern. The
            previous implementation called ``open -n`` *while we were
            still running*, which Launch Services sometimes collapses
            into a "bring existing to front" no-op for signed/notarized
            bundles — even with ``-n``. The 600ms hard exit then
            killed us with no new instance ever spawned. Waiting for the
            old PID to die first removes the race: by the time
            ``open -n`` runs, Launch Services has nothing to collapse.
          - **Windows** — re-spawn ``sys.executable`` directly. The
            Windows installer puts ``Waffler.exe`` at the same path
            we're running from, and there's no instance management
            overhead.

        While a meeting is recorded or written up the restart waits for it
        (``deferred``, with a sentence for the window) and happens by itself
        once the meeting is saved. It ends through the safe stop
        (src/safe_exit.py, _relaunch_and_exit), never by a bare hard exit.
        """
        try:
            if _restart_deferred[0]:
                return {"ok": True, "deferred": True, "message": RESTART_WAITING_MEETING}

            def later():
                try:
                    _relaunch_and_exit()
                except Exception as e:
                    _log_to_file(f"restart_app error: {e}")
                finally:
                    _restart_deferred[0] = False

            if _safe_stop.busy():
                _restart_deferred[0] = True
                _safe_exit.run_when_idle(_safe_stop.busy, later, log=_log_to_file)
                return {"ok": True, "deferred": True, "message": RESTART_WAITING_MEETING}
            _safe_exit.run_when_idle(_safe_stop.busy, _relaunch_and_exit, log=_log_to_file)
            return {"ok": True}
        except Exception as e:
            _log_to_file(f"restart_app error: {e}")
            return {"ok": False, "error": str(e)}

    # ── Permission Checking API ────────────────────────────────────────

    def check_accessibility_permission(self) -> bool:
        """Check if Accessibility permission is granted (live).

        The plain ``AXIsProcessTrusted()`` PyObjC binding has a long-standing
        issue under PyInstaller-bundled Python apps: once it returns ``False``
        early in the process lifetime it tends to keep returning ``False``
        even after the user toggles Accessibility ON in System Settings —
        the result appears to be cached inside PyObjC's interop layer for
        the running process.

        This made the wizard pill never tick green for Accessibility, while
        Input Monitoring worked fine (because it goes through ``IOHIDCheckAccess``
        via raw ctypes, bypassing the cache).

        Fix: query via ctypes against the ApplicationServices framework,
        which calls the C function fresh each time
        (``mac_permissions.accessibility_trusted``). We try, in order:

            1. ``AXIsProcessTrustedWithOptions(NULL)`` via ctypes — modern API,
               explicitly designed for repeated polling.
            2. ``AXIsProcessTrusted()`` via ctypes — older fallback.
            3. PyObjC ``AXIsProcessTrusted()`` — last-resort fallback for
               environments where ApplicationServices.framework can't be
               dlopened (very rare).
        """
        if sys.platform != "darwin":
            return True  # Not applicable

        # The ctypes paths first (src/mac_permissions.py): they bypass any
        # PyObjC caching. The hotkey pre-check and the paste use the same call.
        result = _mac_perms.accessibility_trusted()
        if result is not None:
            _log_to_file(f"[DEBUG] Accessibility trusted (ctypes) returned: {result}")
            return result
        _log_to_file("[DEBUG] ctypes Accessibility check unavailable; trying PyObjC")

        # Last resort: PyObjC binding (the original implementation).
        try:
            from ApplicationServices import AXIsProcessTrusted
            result = bool(AXIsProcessTrusted())
            _log_to_file(f"[DEBUG] AXIsProcessTrusted (PyObjC fallback) returned: {result}")
            return result
        except Exception as e:
            _log_to_file(f"[ERROR] All Accessibility checks failed: {e}")
            return False

    def check_input_monitoring_permission(self) -> bool:
        """Check Input Monitoring permission using Apple's canonical
        IOHIDCheckAccess API.

        The previous implementation used CGEventTapCreate, which returns
        non-null even when Input Monitoring is denied (as long as
        Accessibility is granted). That always reported "granted" once
        Accessibility was on, which is why detection was unreliable and
        was effectively unused.

        IOHIDCheckAccess(kIOHIDRequestTypeListenEvent) is the canonical
        API Apple uses internally. Returns:
            0 = kIOHIDAccessTypeGranted
            1 = kIOHIDAccessTypeDenied
            2 = kIOHIDAccessTypeUnknown (not yet requested)
        We treat only 0 as "granted".
        """
        if sys.platform != "darwin":
            return True  # Not applicable on non-macOS
        try:
            import ctypes
            iokit = ctypes.cdll.LoadLibrary(
                "/System/Library/Frameworks/IOKit.framework/IOKit"
            )
            iokit.IOHIDCheckAccess.restype = ctypes.c_uint32
            iokit.IOHIDCheckAccess.argtypes = [ctypes.c_uint32]
            # kIOHIDRequestTypeListenEvent = 1
            result = iokit.IOHIDCheckAccess(ctypes.c_uint32(1))
            granted = (result == 0)
            _log_to_file(f"[DEBUG] IOHIDCheckAccess returned: {result} (granted={granted})")
            return granted
        except Exception as e:
            _log_to_file(f"[ERROR] IOHIDCheckAccess failed: {e}")
            print(f"Error checking input monitoring permission: {e}")
            return False


# ── Global refs ───────────────────────────────────────────────────────
_window   = None
_api      = None
_pipeline = None   # set after WafflerPipeline is created
# Setup's last screen and its Done button can both start the pipeline, and
# WafflerPipeline takes a second or more to build. The lock and flag make the
# second call a no-op while the first is still building, so only one hotkey
# listener ever starts (two would paste, bill and log every dictation twice).
_pipeline_init_lock = threading.Lock()
_pipeline_initialising = False
_config   = None   # set in main()
_device_monitor = None   # v3.14.47 — default-input-device watcher (audio_device_monitor.AudioDeviceMonitor)

# ── Wizard temporary state ────────────────────────────────────────────
_wizard_recorder      = None   # temporary AudioRecorder for wizard
_wizard_hotkey        = None   # temporary hotkey listener for wizard (Step 4)
_wizard_step2_monitor = None   # temporary hotkey monitor for Step 2 detection
_wizard_transcriber   = None   # temporary WhisperTranscriber for wizard
_wizard_styler        = None   # temporary OpenAIStyler for the practice clean-up
_wizard_overlay       = None   # temporary overlay for wizard
_wizard_recording     = False  # is wizard currently recording?
_wizard_result        = None   # transcription result

SETUP_FILE = DATA_DIR / "setup_complete.json"


def _is_setup_complete() -> bool:
    """Check if the setup wizard has been completed before."""
    try:
        if SETUP_FILE.exists():
            data = json.loads(SETUP_FILE.read_text(encoding="utf-8-sig"))
            return data.get("complete", False)
    except Exception:
        pass
    return False


def _mark_setup_complete():
    """Persist that setup wizard has been completed."""
    SETUP_FILE.parent.mkdir(parents=True, exist_ok=True)
    SETUP_FILE.write_text(json.dumps({
        "complete": True,
        "completed_at": datetime.now().isoformat(timespec="seconds"),
    }, indent=2), encoding="utf-8")


def _log_to_file(msg: str):
    """Write a debug line to ~/.waffler-hosted/app.log (visible even with console=False)."""
    try:
        log_path = DATA_DIR / "app.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime('%H:%M:%S')
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(f"{ts}  {msg}\n")
    except Exception:
        pass
    print(msg)


def _transcripts_loggable() -> bool:
    """True only when the user opted into transcript text in app.log.

    Fails closed while `_config` is still None, so anything logged during early
    startup cannot leak speech even if config later turns the flag on.
    """
    return bool(_config and _config.log_transcripts)


def _wizard_on_press():
    """Wizard hotkey press — start recording."""
    global _wizard_recording, _wizard_result
    if _wizard_recording:
        return
    _wizard_recording = True
    _wizard_result = None
    if _wizard_recorder:
        try:
            _wizard_recorder.start()
        except Exception as e:
            # Said now: without this the page waited and then "heard silence".
            _wizard_recording = False
            _log_to_file(f"Wizard: the microphone did not open: {type(e).__name__}")
            if _mac_perms.mic_blocked():
                _push_wizard_js("wizOnMicBlocked", None)
            else:
                _push_wizard_error(_user_messages.PRACTICE_MIC_FAILED)
            return
    _log_to_file("Wizard: recording started")
    # Show overlay pill
    if _wizard_overlay:
        try:
            _wizard_overlay.show()
        except Exception as e:
            _log_to_file(f"Wizard overlay show error: {e}")
    # Level feed for the overlay and setup's meter.
    threading.Thread(target=_wizard_level_loop, daemon=True, name="WizLevelLoop").start()
    if _window:
        try:
            _window.evaluate_js("window.wizOnRecordingStart && window.wizOnRecordingStart()")
        except Exception:
            pass


def _wizard_level_loop():
    """Feed live audio level to the wizard overlay at ~30fps while recording."""
    tick = 0
    while _wizard_recording and _wizard_recorder:
        lvl = _wizard_recorder.get_level()
        if _wizard_overlay:
            try:
                _wizard_overlay.update_level(lvl)
            except Exception:
                pass
        # Setup's own meter (the waffle by the microphone name) gets the
        # same level, a few times a second, so a dead mic shows before the
        # keys come up.
        if tick % 3 == 0:
            _push_wizard_js("wizOnLevel", round(float(lvl or 0), 3))
        tick += 1
        time.sleep(0.033)


def _wizard_on_release():
    """Wizard hotkey release — stop recording and transcribe."""
    global _wizard_recording, _wizard_result
    if not _wizard_recording:
        return
    _wizard_recording = False
    _log_to_file("Wizard: recording stopped, transcribing...")

    # Hide overlay pill
    if _wizard_overlay:
        try:
            _wizard_overlay.hide()
        except Exception:
            pass

    if _window:
        try:
            _window.evaluate_js("window.wizOnRecordingStop && window.wizOnRecordingStop()")
        except Exception:
            pass

    try:
        audio_bytes = _wizard_recorder.stop() if _wizard_recorder else b""
        if not audio_bytes:
            _wizard_result = None
            _push_wizard_silent()
            return

        # Silence detection — windowed check so pauses don't dilute speech
        is_silent = False
        if len(audio_bytes) < 8000:  # Reduced from 16044 to allow shorter words (0.25s instead of 0.5s)
            is_silent = True
            _log_to_file(f"Wizard: recording too short ({len(audio_bytes)} bytes)")
        else:
            try:
                import numpy as np
                audio_arr = np.frombuffer(audio_bytes[44:], dtype=np.int16).astype(np.float32)
                samples_per_window = 16000  # 1 second at 16kHz
                is_silent = True
                for i in range(0, len(audio_arr), samples_per_window):
                    window = audio_arr[i:i + samples_per_window]
                    if len(window) < 1600:
                        break
                    # Lowered threshold from 30 to 15 to catch quieter/quicker speech
                    if float(np.sqrt(np.mean(window ** 2))) >= 15:
                        is_silent = False
                        break
                if is_silent:
                    _log_to_file("Wizard: no speech window detected")
                    if not len(audio_arr) or float(np.max(np.abs(audio_arr))) < 1.0:
                        # Not one sample of sound: a stream opened while the
                        # microphone was blocked (or gone) stays like that, so
                        # the next hold opens a new one.
                        _wizard_recorder.force_rebuild()
            except Exception:
                pass

        if is_silent:
            _wizard_result = None
            _push_wizard_silent()
            return

        try:
            transcript = _wizard_transcriber.transcribe_sync(audio_bytes) if _wizard_transcriber else ""
        except Exception as e:
            _log_to_file(f"Wizard transcription error: {type(e).__name__}: {str(e)[:160]}")
            _push_wizard_error(_wizard_practice_error(e))
            return
        transcript = (transcript or "").strip()
        _wizard_result = transcript or "(Empty transcription)"
        # Length only unless logging.log_transcripts is on. app.log ships inside
        # the "Download Logs" bundle, so speech stays out of it by default.
        _log_to_file(
            f"Wizard transcription: "
            f"{transcript_for_log(_wizard_result, allowed=_transcripts_loggable())}"
        )
        if not transcript:
            _push_wizard_silent()
            return
        _wizard_finish_practice(transcript, len(audio_bytes) / 32000.0)
    except Exception as e:
        _wizard_result = None
        _log_to_file(f"Wizard practice error: {type(e).__name__}: {e}")
        _push_wizard_error(_user_messages.PRACTICE_FAILED)


def _wizard_practice_error(exc) -> str:
    """What to say when the practice couldn't be turned into text: about the
    way that was chosen. Free on this computer and Waffler Plus have no key,
    so neither is told that a key was refused."""
    if _local_stt.mode_is_local():
        return _local_stt.plain_reason(exc) or _local_stt.TRANSCRIBE_FAILED
    try:
        sentence = _account_mod().plus_sentence(exc)
    except Exception:
        sentence = ""
    if sentence:
        return sentence
    if _plus_chosen_here():
        return _user_messages.PRACTICE_FAILED
    return key_check_error("Groq" if os.getenv("GROQ_API_KEY") else "OpenAI", exc)


def _wizard_plus_words(transcriber):
    """What Waffler Plus tidied the practice into, when the practice went
    through it and it did; else None (the clean-up every other way gets)."""
    plus = getattr(transcriber, "last_plus", None)
    if isinstance(plus, dict) and plus.get("cleaned") and plus.get("text"):
        return plus["text"]
    return None


def _wizard_finish_practice(transcript: str, audio_seconds: float):
    """The rest of setup's practice dictation: the clean-up every dictation
    gets, "You said" next to "Waffler wrote" on screen, and the result saved
    as the first Journal entry (src/first_run.py). Nothing is pasted: the
    user is looking at Waffler's own window."""
    _push_wizard_js("wizOnCleaning", transcript)
    styler = _wizard_styler
    # The practice honours the clean-up switch in Settings, as every dictation
    # does: with it Off no model is asked and the words come back as said.
    # On this computer with no key at all there is no clean-up model either:
    # that is the clean-up Off, as for every dictation (_no_cleanup_key), and
    # the speech is counted as local, not as a provider's.
    local_speech = False
    try:
        import local_stt as _lstt
        _settings_now = _read_settings_now()
        local_speech = _lstt.mode_is_local(_settings_now)
        cleanup_off = _style_layer.cleanup_is_off(_settings_now) or (
            local_speech and not any(os.getenv(k, "").strip() for k in (
                "GROQ_API_KEY", "OPENAI_API_KEY", "CEREBRAS_API_KEY")))
    except Exception:
        cleanup_off = False

    # Through Waffler Plus the service tidied it in the same request
    # (last_plus): that text is what Waffler wrote, and no model is asked.
    try:
        through_plus = isinstance(getattr(_wizard_transcriber, "last_plus", None), dict)
        plus_words = None if cleanup_off else _wizard_plus_words(_wizard_transcriber)
    except Exception:
        through_plus, plus_words = False, None

    def _style(text):
        if plus_words is not None:
            return plus_words, {"input_tokens": 0, "output_tokens": 0, "api_used": False, "provider": "plus"}
        if cleanup_off or through_plus:
            return (text or "").strip(), _style_layer.off_usage()
        if styler is None:
            raise RuntimeError("no styling providers configured")
        return styler.style(text)

    def _plain(text):
        try:
            return styler._format_email_layout(styler._basic_clean(text)) if styler else text
        except Exception:
            return text

    result = _first_run.finish_practice(transcript, _style, _plain)
    usage = result["usage"]
    provider = "plus" if through_plus else "local" if local_speech else (
        "groq" if os.getenv("GROQ_API_KEY") else "openai")
    record_usage_safely("whisper", duration_seconds=audio_seconds, provider=provider)
    if usage.get("api_used"):
        record_usage_safely("gpt", input_tokens=usage.get("input_tokens", 0),
                            output_tokens=usage.get("output_tokens", 0),
                            provider=usage.get("provider", "openai"))
    saved = append_history_safely(_first_run.journal_entry(result["said"], result["wrote"]))
    _log_to_file(f"Wizard practice finished: cleaned={result['cleaned']} "
                 f"provider={usage.get('provider', 'none')} saved={saved}")
    _push_wizard_js("wizOnPracticeResult", {
        "said": result["said"], "wrote": result["wrote"],
        "cleaned": result["cleaned"], "note": result["note"], "saved": saved,
    })


def _push_wizard_js(fn: str, payload):
    """Call window.<fn>(payload) in the setup page, if it is there."""
    if _window:
        try:
            _window.evaluate_js(f"window.{fn} && window.{fn}({json.dumps(payload)})")
        except Exception:
            pass


def _push_wizard_error(message: str):
    _push_wizard_js("wizOnPracticeError", message)


def _push_wizard_silent():
    """Nothing was heard in setup's practice: because the microphone is
    switched off for Waffler when that is known, else silence."""
    _push_wizard_js("wizOnMicBlocked" if _mac_perms.mic_blocked() else "wizOnSilentRecording", None)


def _practice_page():
    """An empty page for TextEdit to open in setup, or None. Opened with
    nothing, TextEdit shows iCloud's file picker on most Macs, not a page. In
    the temporary folder; what was dictated into it is kept if it is opened
    again."""
    import tempfile
    try:
        page = Path(tempfile.gettempdir()) / "Waffler" / "Try Waffler here.txt"
        page.parent.mkdir(parents=True, exist_ok=True)
        page.touch(exist_ok=True)
        return page
    except OSError as e:
        _log_to_file(f"[setup] no practice page: {type(e).__name__}")
        return None


def _pipeline_running_or_starting() -> bool:
    """True once the real pipeline exists or is being built, so nothing
    starts a second hotkey listener alongside it."""
    return _pipeline is not None or _pipeline_initialising


def _initialize_pipeline():
    """Create pipeline and start hotkey after setup is complete. Safe to call
    from several threads at once: only the first call builds the pipeline."""
    global _pipeline_initialising
    with _pipeline_init_lock:
        if _pipeline is not None or _pipeline_initialising:
            _log_to_file("Pipeline already initialized or starting, skipping")
            return
        _pipeline_initialising = True
    try:
        _build_pipeline()
    finally:
        with _pipeline_init_lock:
            _pipeline_initialising = False


# A start that failed: tried once more by itself, then said (it was only ever
# a line in the log, under a "Waffler is ready").
_PIPELINE_RETRY_S = 3.0
_pipeline_start_failures = 0


def _dictation_did_not_start() -> None:
    """WafflerPipeline could not be made. The first time, try again in a
    moment (a sound system or a disk still waking up); after that bring the
    window up and say so, or the shortcut would do nothing, unexplained."""
    global _pipeline_start_failures
    _pipeline_start_failures += 1
    if _pipeline_start_failures == 1:
        again = threading.Timer(_PIPELINE_RETRY_S, _initialize_pipeline)
        again.daemon = True
        again.start()
        return
    try:
        if _window is not None:
            _window.show()
    except Exception as e:
        _log_to_file(f"[start] window not shown: {type(e).__name__}")
    _post_js("window.waffler_not_listening && window.waffler_not_listening()")


def _build_pipeline():
    """The body of _initialize_pipeline; only ever runs under its guard."""
    global _pipeline, _pipeline_start_failures

    _config.reload_env()

    if not _config.has_api_key and not _local_stt.mode_is_local() and not _plus_chosen_here():
        _log_to_file("Cannot initialize pipeline: no API key found")
        return

    try:
        _log_to_file("Creating WafflerPipeline...")
        try:
            pipeline = WafflerPipeline(_config)
        except Exception:
            _dictation_did_not_start()
            raise                       # logged below, as ever
        _pipeline = pipeline
        _pipeline_start_failures = 0
        _refresh_tray_menu()    # "Paste last" can now see the last result
        _log_to_file("Pipeline created, starting hotkey thread...")

        hotkey_thread = threading.Thread(
            target=pipeline.start_hotkey,
            daemon=True,
            name="HotkeyThread"
        )
        hotkey_thread.start()
        _log_to_file(f"Hotkey thread started (config key: {_config.hotkey})")
        try:                                # Notice calls, Use my calendar (src/meeting_assist.py)
            import meeting_assist as _ma
            _ma.attach(_get_meetings(), pipeline, _read_settings_now, _log_to_file)
        except Exception as e:
            _log_to_file(f"[meetings] notice calls not started: {type(e).__name__}")

        # v3.14.47 — default-input-device monitor. User report: "When
        # Waffler is open and I add my wireless mic, Settings sees it
        # but Waffler doesn't — I have to close and reopen the app."
        # Cause: ``sd.InputStream`` binds to whatever PortAudio considered
        # the default at the moment it was created, and the monitoring
        # stream we start above never gets re-created. Fix: poll the
        # default input device every 2 s; on change, tear down + recreate
        # the stream via the existing ``stop_monitoring`` /
        # ``start_monitoring`` path on ``AudioRecorder``.
        try:
            from src.audio_device_monitor import (
                AudioDeviceMonitor as _ADM, restart_stream_when_idle as _restart_stream_when_idle,
                stream_can_stay as _stream_can_stay)
        except ImportError:
            from audio_device_monitor import (
                AudioDeviceMonitor as _ADM, restart_stream_when_idle as _restart_stream_when_idle,
                stream_can_stay as _stream_can_stay)

        def _on_default_input_changed(old_name: str, new_name: str) -> None:
            """Recreate the monitoring stream so the new device is used
            immediately. Skipped if a recording is in flight — restarting
            mid-recording would lose the captured audio."""
            if _pipeline is None or not getattr(_pipeline, "audio", None):
                return
            # The recorder checks that nothing is recording and re-opens in one
            # step; a separate check could be overtaken by a key coming up or a
            # Command hold. If a take IS being recorded the restart is tried
            # again on every poll until it is over: it used to be logged as
            # deferred and never done, which left the stream on a microphone
            # that had stopped delivering (AirPods connecting mid-take).
            # Not when the stream is already on the best ranked microphone that
            # is here (AirPods coming and going beside a ranked built-in one):
            # a restart would open the same microphone again.
            def _stays() -> bool:
                return _stream_can_stay(_pipeline.audio, _device_monitor.last_devices,
                                        _mic_ranking.ranking_of(_pipeline._read_settings()))
            _restart_stream_when_idle(_pipeline.audio, _device_monitor, new_name, _log_to_file,
                                      keep=_stays)

        global _device_monitor
        _device_monitor = _ADM(
            on_change=_on_default_input_changed, log_fn=_log_to_file
        )
        # The same poll carries the list of inputs to the pipeline (S12): a new
        # microphone is asked about once, and a change of who is plugged in
        # re-evaluates the ranking (src/mic_supervisor.py).
        def _on_devices(devices) -> None:
            if _pipeline is not None:
                _pipeline.on_mic_devices(devices)
            # A meeting's lost microphone is tried again at once when one is
            # plugged in (src/meetings_ctl.py on_input_devices; never raises).
            if _meetings is not None:
                _meetings.on_input_devices(devices)
        _device_monitor.on_devices = _on_devices

        def _on_wake() -> None:
            """The computer was asleep: the stream may have died with it, and a
            press no longer opens a new one just because time has passed, so
            say so. The next press opens one, once."""
            if _pipeline is not None and getattr(_pipeline, "audio", None):
                _pipeline.audio.note_devices_changed()
        _device_monitor.on_wake = _on_wake

        def _on_awake() -> None:
            """The person is back at a Mac that slept (it has been awake a few
            seconds and a key or the mouse has been used since): open the
            flagged stream again now, so the next press is on a warm one and
            keeps its half second of pre-roll. Never while anything is using
            the microphone or a paste is putting the clipboard back; a press
            that got there first has opened it already."""
            audio = getattr(_pipeline, "audio", None) if _pipeline is not None else None
            if audio is not None and hasattr(audio, "reopen_if_stale"):
                audio.reopen_if_stale(busy=lambda: bool(_update_would_interrupt(_pipeline)))
        _device_monitor.on_awake = _on_awake

        def _on_poll_tick() -> None:
            """Windows: PortAudio's list of microphones is only as new as the
            stream, so an idle stream is opened again here, between presses
            (at 30 s of quiet, 2 minutes, then every 5), and the next press
            keeps its pre-roll (a Mac does nothing: src/audio.py
            ``recycle_when_idle``). Never while anything
            is using the microphone or a paste is putting the clipboard back."""
            audio = getattr(_pipeline, "audio", None) if _pipeline is not None else None
            if audio is not None and hasattr(audio, "recycle_when_idle"):
                audio.recycle_when_idle(busy=lambda: bool(_update_would_interrupt(_pipeline)))
        _device_monitor.on_tick = _on_poll_tick
        _device_monitor.start()
    except Exception as e:
        _log_to_file(f"Pipeline init error: {e}")
        import traceback
        traceback.print_exc()


def set_window(w):
    global _window
    _window = w


# ── Python to page notifications ─────────────────────────────────────
# evaluate_js waits for the page to answer. pywebview's Cocoa backend waits on
# a semaphore with no timeout, and on Windows each call took about 0.44 s on
# the hot path (and caused COM re-entrancy crashes from background threads).
# notify_js_status("processing") ran in the release handler BEFORE the
# processing thread was started, so a slow page delayed every dictation and a
# page that never answered stopped it altogether, with the pill frozen.
#
# Now every notification goes onto one queue that one thread drains. The
# dictation never waits for the page; if the page stops answering, updates
# queue up to a limit and are then dropped, and the dictation carries on.
_JS_QUEUE_MAX = 200
_js_queue = queue.Queue(maxsize=_JS_QUEUE_MAX)
_js_thread = None
_js_thread_lock = threading.Lock()
_js_dropped = [0]


def _js_drain():
    while True:
        script = _js_queue.get()
        w = _window
        if not w:
            continue
        try:
            w.evaluate_js(script)
        except Exception:
            pass


def _post_js(script: str) -> bool:
    """Queue a script for the page. Never blocks. False when dropped."""
    global _js_thread
    if not _window:
        return False
    try:
        _js_queue.put_nowait(script)
    except queue.Full:
        _js_dropped[0] += 1
        if _js_dropped[0] in (1, 100, 1000):
            _log_to_file(f"[js] the window is not answering; {_js_dropped[0]} "
                         f"update(s) dropped so dictation is not held up")
        return False
    with _js_thread_lock:
        if _js_thread is None or not _js_thread.is_alive():
            _js_thread = threading.Thread(target=_js_drain, daemon=True, name="JsNotify")
            _js_thread.start()
    return True


def notify_js_status(status: str):
    """Tell the JS frontend about recording status (safely escaped).
    Queued, never blocking (see _post_js)."""
    _post_js(f"window.waffler_status && window.waffler_status({json.dumps(status)})")


def notify_js_item_updated(unsent_id: str, item: dict):
    """A Not sent entry changed: a retry failed again, or it was sent and is
    now a normal entry. The page swaps the card in place."""
    _post_js("window.waffler_item_updated && window.waffler_item_updated("
             f"{json.dumps(unsent_id)}, {json.dumps(item)})")


def notify_js_window_visible(visible: bool):
    """Tell the page whether its window can be seen, so it pauses every
    animation while hidden in the tray or menu bar, or minimised
    (ui/app.js waffler_window_visible). Sent from its own thread:
    evaluate_js waits for the page, and the callers include pywebview's
    window event handlers, which must not block."""
    w = _window
    if not w:
        return
    js = ("window.waffler_window_visible && window.waffler_window_visible(%s)"
          % ("true" if visible else "false"))

    def _send():
        try:
            w.evaluate_js(js)
        except Exception:
            pass

    threading.Thread(target=_send, daemon=True, name="JsWindowVisible").start()


def notify_js_new_item(item: dict):
    """Push a new transcript item to the JS frontend. Queued, never blocking."""
    _post_js(f"window.waffler_refresh && window.waffler_refresh({json.dumps(item)})")


# Clean-up paused by a provider's limit (src/cleanup_pause.py): the Journal
# says so at the top until it ends. Kept in memory only; a restart forgets it,
# as the styler forgets its own cooldown.
_cleanup_pause_now = None


def _set_cleanup_pause(pause):
    """Remember a clean-up pause and tell the window (never blocks)."""
    global _cleanup_pause_now
    _cleanup_pause_now = pause
    view = _cleanup_pause.view(pause, datetime.now()) if pause else None
    _post_js("window.waffler_cleanup_paused && window.waffler_cleanup_paused("
             f"{json.dumps(view)})")


# ── Tray / menu bar state ─────────────────────────────────────────────
_tray_state_now = _tray_state.IDLE
_tray_working_ico = None     # Path of the generated "working" icon, once made


def _app_icon_path():
    """icon.ico for the tray and the title bar (dev or installed), or one
    built from ui/logo-icon.png when the build left icon.ico out."""
    candidates = [PROJECT_ROOT / "icon.ico"]
    if hasattr(sys, "_MEIPASS"):
        candidates.append(Path(sys._MEIPASS) / "icon.ico")
    candidates.append(Path(sys.executable).parent / "_internal" / "icon.ico")
    return _tray_state.find_app_icon(candidates, PROJECT_ROOT / "ui" / "logo-icon.png",
                                     DATA_DIR / "app-icon.ico")


def _tray_working_icon_path():
    """The Windows tray icon with an amber dot, made once from icon.ico."""
    global _tray_working_ico
    if _tray_working_ico is not None:
        return _tray_working_ico or None
    try:
        src = _app_icon_path()
        if src is None:
            raise FileNotFoundError("no app icon")
        _tray_working_ico = _tray_state.make_working_icon(src, DATA_DIR / "tray-working.ico")
    except Exception as e:
        _log_to_file(f"[tray] working icon not made ({type(e).__name__}: {e})")
        _tray_working_ico = ""
    return _tray_working_ico or None


def _set_tray_state(state: str):
    """Mirror the dictation in the tray (Windows) or menu bar (Mac) icon:
    the tooltip names the state; while working the Windows icon gets an
    amber dot and the Mac icon dims. Never raises, never blocks for long."""
    global _tray_state_now
    if state == _tray_state_now:
        return
    _tray_state_now = state
    icon = _tray_icon
    if icon is None:
        return
    tip = _tray_state.tip_for(state)
    try:
        if _platform.system() == "Windows":
            icon.title = tip
            want = _tray_working_icon_path() if _tray_state.shows_working_icon(state) else None
            current = getattr(icon, "_waffler_ico_override", None)
            if want != current:
                icon._waffler_ico_override = want
                icon.icon = icon.icon      # reloads through the patched loader
        elif _platform.system() == "Darwin":
            from PyObjCTools import AppHelper

            def _apply():
                try:
                    button = icon.button()
                    if button is not None:
                        button.setToolTip_(tip)
                        button.setAppearsDisabled_(_tray_state.shows_working_icon(state))
                except Exception as e:
                    _log_to_file(f"[tray] menu bar state not shown: {e}")
            AppHelper.callAfter(_apply)
    except Exception as e:
        _log_to_file(f"[tray] state not shown ({type(e).__name__}: {e})")


# ── Pipeline ──────────────────────────────────────────────────────────
# Minimum measured speech in a sub-500ms press for it to count as a real
# dictation rather than a brush of the hotkey. A deliberate "Yes" runs to
# roughly 0.3s of voiced audio; an accidental tap has essentially none.
_MIN_TAP_SPEECH_S = 0.15


def _store_setting(key, value):
    """Set one key in settings.json from outside the window (the idle pill's
    "Hide the pill"), with the same lock and the same care as
    Api._editing_settings: an unreadable file is kept aside, not lost."""
    with _settings_lock:
        sf = DATA_DIR / "settings.json"
        sf.parent.mkdir(parents=True, exist_ok=True)
        stored, kept = read_json_for_update(sf, dict)
        if kept is not None:
            _log_to_file(f"[settings] settings.json could not be read; kept as {kept.name}")
        if stored.get(key) != value or kept is not None:
            stored[key] = value
            write_json_atomic(sf, stored)


def _read_settings_now() -> dict:
    """settings.json as it is on disk now ({} when missing or unreadable): what
    the recorder reads, at the moment it opens a stream, to choose a
    microphone."""
    try:
        sf = DATA_DIR / "settings.json"
        if sf.exists():
            data = json.loads(sf.read_text(encoding="utf-8-sig"))
            return data if isinstance(data, dict) else {}
    except Exception:
        pass
    return {}


def _new_recorder(config):
    """The recorder for dictations. It is given no microphone: each time it
    opens a stream it asks which one (src/mic_ranking.py): the highest-ranked
    microphone that is plugged in, else the system's own, minus a Bluetooth
    headset Waffler avoids. With nothing saved this is the system's
    microphone. It used to be handed the default input's index as if the
    person had chosen it, which defeated all of that, and an index is only
    good until PortAudio starts again. The index saved by an older Waffler is
    still read, as a ranking of one, until the ranking exists."""
    return AudioRecorder(
        sample_rate=config.sample_rate,
        channels=config.channels,
        device_index=None,
        device_resolver=_mic_ranking.open_resolver(
            _read_settings_now, read_legacy=get_selected_device_index),
    )


class WafflerPipeline:
    def __init__(self, config: Config):
        self.config = config
        # The microphone is chosen each time a stream is opened (_new_recorder),
        # not once here: the picker once stored a selection that never reached
        # stream creation, and a pinned index went stale.
        self.audio = _new_recorder(config)
        # If macOS's audio system stops answering (every call into it then
        # blocks for ever, and nothing in this process can free it), the
        # recorder and the device monitor say so once, and Waffler keeps what was
        # being recorded and opens itself again (src/wedge_recovery.py). Set
        # before anything touches the microphone, so the pre-warm below is
        # covered; the recorder's own lines go to app.log from here on.
        self._wedge_recovery = self._make_wedge_recovery()
        self._pill_lock = threading.Lock()      # ordering of the recording pill's show and hide
        self.audio.log = _log_to_file
        self.audio.on_wedge = self._on_audio_wedge
        _audio_guard.set_logger(_log_to_file)
        _audio_guard.set_handler(self._on_audio_wedge)
        # Pre-warm the audio input stream at pipeline init so the FIRST
        # hotkey press is instant. The stream stays alive across recordings
        # and feeds a 500ms pre-roll buffer that gets spliced into every
        # new recording — eliminates the "first 1-2 syllables clipped"
        # symptom caused by Windows InputStream.start() taking 50-300ms
        # to actually begin producing samples.
        try:
            self.audio.start_monitoring()
            _log_to_file("Audio stream pre-warmed (continuous monitor + pre-roll)")
        except Exception as e:
            _log_to_file(f"Audio pre-warm failed (will create stream on first hotkey): {e}")

        groq_key = config.groq_api_key or ""
        openai_key = config.openai_api_key or ""

        # No key is fine when speech is turned into text on this computer
        # (Settings, transcription_mode "local"; src/local_stt.py): the
        # clean-up, Transforms and Command mode then wait for a key.
        # Nor is one needed when Waffler Plus is the way dictation runs.
        if not groq_key and not openai_key and not _local_stt.mode_is_local() and not _plus_chosen_here():
            raise ValueError("At least one API key is required (Groq or OpenAI)")

        # User-configurable provider fallback order (Settings → Provider
        # order). Read once here and handed to both the transcriber and the
        # styler. None -> each uses its canonical default (Groq first).
        _provider_order = None
        try:
            _sf = DATA_DIR / "settings.json"
            if _sf.exists():
                _provider_order = json.loads(_sf.read_text(encoding="utf-8-sig")).get("provider_order")
        except Exception:
            _provider_order = None

        # Transcriber — Groq Whisper (fast) → OpenAI Whisper (fallback), in the
        # user's configured order (Cerebras auto-skipped — no speech-to-text).
        # OpenAI model defaults to gpt-transcribe (gpt-4o-mini-transcribe is
        # retired on 26 February 2027). Override via OPENAI_WHISPER_MODEL.
        self.transcriber = WhisperTranscriber(
            api_key=openai_key,
            groq_api_key=groq_key,
            provider_order=_provider_order,
        )
        _log_to_file(f"Transcriber backend: {self.transcriber._backend}")
        # On this computer: load the model now, in the background, so the
        # first dictation does not wait for it (src/local_stt.py warm).
        if self.transcriber._backend == "local":
            threading.Thread(target=_local_stt.warm, daemon=True, name="LocalSTTWarm").start()

        # Styler: a fallback chain in the user's provider order (default
        # Groq gpt-oss-120b, then OpenAI gpt-6-luna, then Cerebras
        # gpt-oss-120b; see src/style_openai.py).
        # Same prompt sent everywhere so behaviour is consistent.
        # DO NOT pass model= here — the OpenAIStyler ctor default is
        # gpt-6-luna and overriding it silently was a real bug.
        cerebras_key = getattr(config, "cerebras_api_key", "") or ""
        self.styler = OpenAIStyler(
            api_key=openai_key,
            max_tokens=1024,
            prompt_style=config.prompt_style,
            groq_api_key=groq_key,
            cerebras_api_key=cerebras_key,
            provider_order=_provider_order,
        )
        # The writing model on this computer, when it is the one that tidies
        # (no key, or chosen): loaded now, in the background, with the
        # clean-up's long prompt read (src/local_llm.py warm).
        try:
            if self.styler._local_cleanup():
                threading.Thread(target=_local_llm.warm, daemon=True, name="LocalLLMWarm").start()
        except Exception:
            pass
        _log_to_file(
            f"Styler chain: cerebras={'yes' if self.styler._use_cerebras else 'no'}"
            f" groq={'yes' if self.styler._use_groq else 'no'}"
            f" openai={'yes' if self.styler.client else 'no'}"
            f" (default openai model: {self.styler.model})"
        )
        # Legacy log line kept for log-grep compatibility — superseded by the
        # 'Styler chain:' line above which shows all three tiers.
        # Order matches the actual style() routing: Groq → Cerebras → OpenAI.
        primary = "groq" if self.styler._use_groq else ("cerebras" if self.styler._use_cerebras else "openai")
        _log_to_file(f"Styler backend: {primary}")

        self.clipboard = ClipboardManager()
        _pasteboard.set_logger(_log_to_file)
        _text_context.set_logger(_log_to_file)
        # Safe paste (src/pasteboard.py): what "Paste last" pastes, the gate
        # that keeps a failed-paste message to one every 30 s, and the check
        # of the microphone and Accessibility each time the hotkey goes down
        # (src/mac_permissions.py).
        self._last_result = _pasteboard.LastResult(history_loader=_history_cache.items)
        # Every toast and tip asks the notifier first (src/notifier.py): one
        # slot, caps and gaps, what was dismissed. Its counters are kept in
        # notifications.json. The permission check and the failed-paste
        # message take their gaps from the same place.
        self._notifier = _notifier.Notifier(
            store=_notifier.FileStore(), context=self._notifier_context, log=_log_to_file)
        self._precheck = _mac_perms.PermissionPrecheck(notifier=self._notifier)
        # The microphone while Waffler runs (src/mic_supervisor.py): a new
        # microphone is asked about once, a take is watched for silence and for
        # the microphone leaving, and a closed lid is noticed. Idle until the
        # device monitor and the recording loop call it.
        self._mic = _mic_supervisor.MicSupervisor(self._mic_hooks())
        # The tip that says when the microphone is set too low, on a Mac or
        # Windows (src/quiet_mic.py): told each saved take's level, idle otherwise.
        self._quiet_mic = _quiet_mic.QuietMicAdvisor(self._quiet_mic_hooks())
        # Optional sound cues (src/sounds.py), and the press that locked
        # hands-free (the "Don't tap, hold" hint is not for those).
        self._cues = _sound_cues.CuePlayer(settings=self._read_settings, log=_log_to_file)
        self._hands_free_press_id = 0
        # Transforms (Settings, Transforms): rewrite the selected text. The
        # shortcut that starts one (src/action_hotkeys.py) and the run itself
        # (src/transform_action.py). Off by default; both are idle until the
        # person turns it on.
        self._action_hotkeys = _action_hotkeys.ActionHotkeys(log=_log_to_file)
        self._transforms = _transform_action.TransformRunner(self._transform_hooks())
        # Command mode (Settings, Command mode): hold a shortcut, say what you
        # want, and the selection is edited, text is drafted, or a web search
        # opens (src/command_action.py). Off by default; idle until switched on.
        self._commands = _command_action.CommandRunner(self._command_hooks())
        threading.Thread(target=self._warm_paste_deps, daemon=True, name="PasteWarm").start()
        self.is_recording = False
        self._is_paused = False
        self._recording_session = 0  # incremented each press; guards _show_no_audio_toast
        self._recording_start_time = None  # Track when recording started

        # Floating recording overlay
        self.overlay = RecordingOverlay(
            on_cancel=self._on_overlay_cancel,
            on_stop=self._on_overlay_stop,
            on_cancel_request=self._on_overlay_cancel_request,
            on_toast_action=self._on_toast_action,
            on_quit_request=_on_overlay_quit_request,
            on_pill_event=self._on_pill_event,
        )
        # The pill between dictations and where the pill was dragged
        # (src/idle_pill.py). Handed to the overlay before it starts; off with
        # nothing saved, the overlay is told nothing at all.
        self._pill_positions = _idle_pill.PillPositions(DATA_DIR / _idle_pill.POSITIONS_FILE)
        self.apply_pill_settings()
        # Pre-start overlay subprocess so first recording has no delay
        threading.Thread(target=self.overlay.prestart, daemon=True).start()
        self._prev_window = None  # focused window before recording starts

        # Which microphone is decided when a stream is opened (src/mic_ranking.py).
        self._device_index = None

        # Cancellation tracking for _process() thread
        self._processing_cancelled = threading.Event()
        self._processing_id = 0  # Bumps on each PRESS (a new generation)
        self._current_press_id = 0  # id of the in-flight recording, set on press
        self._processing_lock = threading.Lock()
        # The take being recorded, kept on disk while it records so a crash
        # loses none of it (src/take_spool.py), by press id.
        self._take_spools = {}
        self._spool_lock = threading.Lock()
        # A long take sent for text in parts while it records
        # (src/transcribe_parts.py), by press id.
        self._take_parts = {}
        # Each take's own session in the recorder (AudioRecorder.start), so its
        # stop never touches a newer take's audio, by press id.
        self._take_sessions = {}
        # Dictations go into the app in the order they were said: an older one
        # overtaken by a newer take waits its turn instead of being left out
        # (src/paste_order.py).
        self._paste_turns = _paste_order.PasteOrder()
        # Takes the app stopped itself because their key-up never came
        # (src/take_guard.py), by press id: why, for _process.
        self._stop_reasons = {}

        # One watchdog over every dictation's processing (src/pipeline_watchdog.py):
        # the working pill, the "still working" offer, deadlines, cancel.
        self._watchdog = _pw.PipelineWatchdog(
            on_begin=self._ui_begin,
            on_working=self._ui_working,
            on_offer=self._ui_offer,
            on_withdraw_offer=self._ui_withdraw_offer,
            on_finished=self._ui_finished,
            on_stuck=self._ui_stuck,
            is_current=self._run_is_current,
            log=_log_to_file,
        )

        # Recordings that were not sent (src/unsent.py). One resend at a
        # time; the drain thread sends them again when the provider answers.
        self._unsent_lock = threading.Lock()
        self._drain_lock = threading.Lock()
        # Speech requests Waffler stopped waiting for that are still running,
        # by unsent id (see _collect_late_words).
        self._unsent_in_flight = {}
        self._in_flight_lock = threading.Lock()
        # Where an email signature was added lately, for the apps that do not
        # show the text before the cursor (src/style_layer.py). Memory only.
        self._signature_memory = _style_layer.SignatureMemory()
        self._unsent_waiting = self._count_unsent()
        threading.Thread(target=self._unsent_drain_loop, daemon=True,
                         name="UnsentDrain").start()

    # ── Safe paste, "Paste last", permission check ────────────────────────

    def _warm_paste_deps(self):
        """Do the slow first-time work (the microphone status, loading
        Accessibility) off the hotkey's path. Best effort."""
        try:
            self._precheck.warm()
            _pasteboard.warm_up()
            self._cues.warm()
            _text_context.warm()     # the first call loads AppKit and Accessibility (about 70 ms)
        except Exception as e:
            _log_to_file(f"[paste] warm-up skipped: {type(e).__name__}")

    def _read_settings(self) -> dict:
        """settings.json as it is now, for the paste and the permission check
        ({} when missing or unreadable). Read per use: Settings changes apply
        to the next dictation."""
        try:
            sf = DATA_DIR / "settings.json"
            if sf.exists():
                data = json.loads(sf.read_text(encoding="utf-8-sig"))
                return data if isinstance(data, dict) else {}
        except Exception:
            pass
        return {}

    def _show_toast_safe(self, style, heading, body, buttons=None, timeout=None,
                         reposition=False):
        """overlay.show_toast that never raises. Call it off the thread that
        must not wait (the overlay may be restarting)."""
        try:
            self.overlay.show_toast(style=style, heading=heading, body=body, buttons=buttons,
                                    timeout=timeout, reposition=reposition)
        except Exception as e:
            _log_to_file(f"[overlay] toast failed: {type(e).__name__}")

    def _toast_allowed(self, kind_id: str) -> bool:
        """May this message be shown now? Every toast and tip asks here first;
        src/notifier.py decides (one slot, caps, gaps, tips waiting for a
        quiet moment) and counts what it lets through. An error always passes
        unless it is a duplicate inside its gap. If the notifier itself
        fails, the message is shown: it must never cost anyone an error."""
        try:
            decision = self._notifier.request(kind_id)
        except Exception as e:
            _log_to_file(f"[notifier] skipped ({type(e).__name__}); showing {kind_id}")
            return True
        if not decision.show:
            _log_to_file(f"[notifier] {kind_id} not shown ({decision.reason})")
            return False
        if decision.sound:
            self._play_cue(decision.sound)
        return True

    def _notifier_context(self):
        """Is this a quiet moment for a tip? Asked by the notifier, for tips
        only: not while recording or processing, not before setup is done, and
        not with "Show tips" off."""
        run = self._watchdog.current_run()
        return _notifier.Context(
            recording=bool(self.is_recording),
            processing=run is not None,
            setup_done=bool(_is_setup_complete()),
            tips_enabled=_notifier.tips_enabled(self._read_settings()),
        )

    def _play_cue(self, name: str):
        """A sound cue, when the person has sounds on. The recorder is told
        to ignore the moments the cue sounds in first, so the microphone never
        hears it (src/sounds.py, AudioRecorder.deafen_for). A recorder that
        cannot be told gets no cue. Never raises."""
        try:
            deafen = getattr(self.audio, "deafen_for", None)
            if deafen is None:
                return
            self._cues.play(name, deafen=deafen)
        except Exception as e:
            _log_to_file(f"[sounds] {name} cue skipped ({type(e).__name__})")

    def _on_hands_free_lock(self):
        """The hotkey listener saw Space while the key was held: recording is
        locked on. Remembers which press, and gives the lock tick."""
        self._hands_free_press_id = self._current_press_id
        self._play_cue(_sound_cues.LOCK)

    def _hotkey_name(self) -> str:
        """The person's hotkey as the Hotkey page shows it ("Fn", "Win + Ctrl")."""
        return _hold_hint.hotkey_name(self._read_settings().get("hotkey_keys"), _platform.system())

    def _maybe_hold_hint(self, processing_id: int, duration_s: float):
        """A quick tap was just dropped as an accidental press. Say what to do,
        quietly, once in a while. On a thread: it waits for a second press
        before saying anything. Never raises."""
        try:
            hands_free = self._hands_free_press_id == processing_id
            if not _hold_hint.wants_hint(duration_s, hands_free):
                return
            if not _notifier.tips_enabled(self._read_settings()):
                return          # no need to wait to find that out
            threading.Thread(target=self._hold_hint_later, args=(processing_id,),
                             daemon=True, name="HoldHint").start()
        except Exception as e:
            _log_to_file(f"[hint] skipped ({type(e).__name__})")

    def _hold_hint_later(self, processing_id: int):
        try:
            time.sleep(_hold_hint.SETTLE_S)
            if time.time() - getattr(self, "_meeting_tap_at", 0.0) < 5.0:
                _log_to_file("[hint] the taps were a meeting double tap: no hint")
                return
            with self._processing_lock:
                alone = processing_id == self._processing_id and not self.is_recording
            if not alone:
                _log_to_file("[hint] a second press followed the tap: no hint")
                return
            if not self._toast_allowed("hold_hint"):
                return
            heading, body = hold_hint_message(self._hotkey_name())
            self.overlay.show_toast(style="info", heading=heading, body=body,
                                    buttons=_notifier.tip_buttons("hold_hint"),
                                    timeout=_hold_hint.HINT_SECONDS)
        except Exception as e:
            _log_to_file(f"[hint] not shown ({type(e).__name__})")

    def _announce_permission_problem(self, problem):
        """One toast whose button opens the pane that fixes it."""
        threading.Thread(
            target=lambda: self._show_toast_safe(
                "error", problem.heading, problem.body,
                buttons=[{"label": problem.button_label, "action": problem.action,
                          "kind": "primary"},
                         {"label": "Dismiss", "action": "dismiss", "kind": "secondary"}],
                timeout=12,
                reposition=True),    # nothing was recorded: the cursor's screen
            daemon=True, name="PermissionToast",
        ).start()

    def _permissions_block_recording(self) -> bool:
        """The hotkey has just gone down. Is the microphone (or, with
        auto-paste on, Accessibility) known to be switched off?

        If so: one toast whose button opens the exact Privacy pane, and True,
        because recording would capture silence (or paste nowhere) and the
        recording pill would hide the toast anyway. A check that errors, a
        permission not asked for yet (the system prompt comes on first use)
        and anything within the 60 s gap per permission all return False:
        recording starts exactly as before. Never raises; microseconds when
        everything is granted."""
        if _platform.system() != "Darwin":
            return False
        try:
            stored = self._read_settings()
            problem = self._precheck.check(need_accessibility=bool(stored.get("auto_paste", True)))
        except Exception as e:
            _log_to_file(f"[precheck] skipped: {type(e).__name__}")
            return False
        if problem is None:
            return False
        _log_to_file(f"[precheck] {problem.permission} is {problem.status}: "
                     f"toast shown, not recording")
        self._announce_permission_problem(problem)
        # Nothing started, so keep the hotkey's state in step (the same
        # reset the cancel paths do).
        listener = getattr(self, "hotkey_listener", None)
        if listener is not None and hasattr(listener, "reset_state"):
            try:
                listener.reset_state()
            except Exception:
                pass
        return True

    def _watch_listener(self):
        """Mac: every few seconds, is the key listener still delivering keys,
        and is Accessibility still on?

        A permission taken away while Waffler runs (or never given) leaves a
        listener that gets no key press at all, so the check at key-down can
        never see it. This asks the listener itself, and says so once with a
        button to the pane that fixes it (a dead listener again every ten
        minutes: src/mac_permissions.py check_idle). It also keeps the
        microphone answer the key-down check uses fresh, so a switch turned
        off while Waffler sat idle is caught by the very next press."""
        time.sleep(10)          # the listener is up within a second
        while True:
            try:
                self._precheck.warm()
                listener = getattr(self, "hotkey_listener", None)
                alive = listener.is_alive() if hasattr(listener, "is_alive") else None
                problem = self._precheck.check_idle(
                    alive, need_accessibility=bool(self._read_settings().get("auto_paste", True)))
                if problem is not None:
                    _log_to_file(f"[precheck] {problem.permission} while idle "
                                 f"(key listener alive: {alive}): toast shown")
                    self._announce_permission_problem(problem)
            except Exception as e:
                _log_to_file(f"[precheck] listener check failed: {type(e).__name__}")
            time.sleep(10)

    def _announce_paste_failure(self, outcome, reposition=False):
        """One message (at most every 30 s) when a paste failed. The words are
        already on the clipboard and in the Journal. ``reposition`` puts it on
        the cursor's screen: for "Paste last", where no recording has just put
        the pill there."""
        platform = "darwin" if _platform.system() == "Darwin" else "win32"
        toast = _pasteboard.report_paste_failure(outcome, self._notifier, platform)
        if toast is None:
            if outcome is not None and outcome.status == _pasteboard.FAILED:
                _log_to_file("[paste] failure message suppressed (once every 30 s)")
            return
        self._show_toast_safe("warn", toast["heading"], toast["body"], buttons=toast["buttons"],
                              reposition=reposition)

    def _settle_paste(self, result, ticket, announce=True):
        """What the paste step left behind: ``(on_clipboard, pasted)``, with
        the message when the words did not land. ``result`` is the watchdog's
        CallResult for ``clipboard.paste_text``: what the paste reported, which
        for a dictation can come before the user's clipboard is put back.
        ``announce`` False keeps the messages back: an older take typed in its
        turn (src/paste_order.py) must not cover the newer take's pill, and
        its caller says what happened once that take is over.

        After a paste that went in, the clipboard is the user's own again
        (put back, or about to be), so ``on_clipboard`` is False. A paste
        that outlived its deadline is told to stop: ``ticket.abandon()``
        decides, under a lock, whether it will leave the words on the
        clipboard (the message says so, and it is true) or had already begun
        putting the old clipboard back, which means it went in."""
        if result.ok:
            outcome = result.value
            if not isinstance(outcome, _pasteboard.PasteOutcome):
                return False, True      # not told otherwise: it went in
            if outcome.status == _pasteboard.FAILED and announce:
                # Shown now, before the pill ends, so the pill skips its
                # tick: this one needs the user to act.
                self._announce_paste_failure(outcome)
            return outcome.on_clipboard, outcome.status != _pasteboard.FAILED
        if not ticket.abandon():
            _log_to_file(f"[pipeline] paste ran past its deadline but had gone in "
                         f"({result.status})")
            return False, True
        _log_to_file(f"[pipeline] paste did not finish ({result.status}"
                     f"{': ' + repr(result.error) if result.error else ''}); "
                     f"the text is left on the clipboard and in History")
        if not announce:
            return True, False
        platform = "darwin" if _platform.system() == "Darwin" else "win32"
        heading, body = paste_timed_out_message(platform)
        try:
            if self._toast_allowed("paste_timed_out"):
                self.overlay.show_toast(style="warn", heading=heading, body=body)
        except Exception:
            pass
        return True, False

    def _tell_superseded_later(self, wait_s: float = 120.0, why: str = ""):
        """An older dictation finished after a newer take had started and its
        words are in the Journal, not pasted (``why``: see
        user_messages.superseded_kept_message). Say so once the newer take is
        over and nothing is being processed (waiting ``wait_s`` at most), on
        a thread of its own. Never raises."""
        def wait_and_tell():
            try:
                end = time.monotonic() + wait_s
                while time.monotonic() < end:
                    if not self.is_recording and self._watchdog.current_run() is None:
                        break
                    time.sleep(0.1)
                else:
                    _log_to_file("[pipeline] an earlier dictation is in the Journal, not pasted "
                                 "(no quiet moment to say so)")
                    return
                if self._toast_allowed("superseded_kept"):
                    heading, body = _user_messages.superseded_kept_message(why)
                    self._show_toast_safe("warn", heading, body, buttons=[
                        {"label": "Show in Journal", "action": "open_journal", "kind": "primary"},
                        {"label": "Dismiss", "action": "dismiss", "kind": "secondary"}])
            except Exception as e:
                _log_to_file(f"[pipeline] superseded notice skipped ({type(e).__name__})")
        try:
            threading.Thread(target=wait_and_tell, daemon=True, name="SupersededNotice").start()
        except RuntimeError:
            pass

    def _release_window(self):
        """The window in front as a take ends (Windows: its handle; a Mac has
        none and gives None). Never raises."""
        try:
            return self.clipboard.get_focused_window()
        except Exception:
            return None

    def _front_app_now(self):
        """The app in front now, as an AppContext (UNKNOWN when it cannot be
        told). No window title: only which app it is. Never raises."""
        try:
            return _text_context.frontmost_app(read_title=False)
        except Exception:
            return _text_context.UNKNOWN

    def _moved_on(self, ctx) -> bool:
        """Is another app in front now than ``ctx``, the one in front when
        the take ended? Only when both are known: not knowing is no reason to
        hold back a paste the person is waiting for. Letter case is ignored
        (Windows gives a program's name). Never raises."""
        try:
            now = self._front_app_now()
            if not (ctx is not None and ctx.known and now.known):
                return False

            def key(c):
                return ((c.bundle_id or "").strip().lower(), (c.name or "").strip().lower())

            if key(now) == key(ctx):
                return False
            _log_to_file("[paste] another app is in front than when the take ended; not typed")
            return True
        except Exception as e:
            _log_to_file(f"[paste] app check skipped ({type(e).__name__})")
            return False

    def _keep_on_clipboard(self, run, text: str, why: str = "moved_on") -> bool:
        """The words are not to be typed: the person moved to another app while
        the dictation was turned into text (``why`` "moved_on"), or Waffler
        stopped the take itself after a long silence ("stopped",
        src/take_guard.py). Put them on the clipboard and say so. True when
        they are on the clipboard. They are in the Journal either way (the
        caller saves them)."""
        _copy = run.call(self.clipboard.copy, text, stage=_pw.PASTING,
                         deadline=_pw.PASTE_DEADLINE_S)
        copied = bool(_copy.ok and _copy.value)
        platform = "darwin" if _platform.system() == "Darwin" else "win32"
        if why == "stopped":
            heading, body = _user_messages.stopped_listening_message(platform, copied)
            kind = "stopped_listening"
        else:
            heading, body = _user_messages.dictation_moved_on_message(platform, copied)
            kind = "paste_moved_on"
        try:
            if self._toast_allowed(kind):
                self.overlay.show_toast(style="warn", heading=heading, body=body,
                                        buttons=[{"label": "Show in Journal", "action": "open_journal",
                                                  "kind": "primary"},
                                                 {"label": "Dismiss", "action": "dismiss",
                                                  "kind": "secondary"}])
        except Exception as e:
            _log_to_file(f"[paste] moved-on message failed: {type(e).__name__}")
        return copied

    # ── Dictations in the order they were said (src/paste_order.py) ───────

    def _turns(self):
        """The order book of takes in flight (src/paste_order.py)."""
        turns = getattr(self, "_paste_turns", None)
        if turns is None:
            turns = self._paste_turns = _paste_order.PasteOrder()
        return turns

    def _target_gone(self, job) -> bool:
        """Is the place take ``job`` was dictated into no longer in front: another
        app (``_moved_on``), or on Windows another window than the one the take
        ended in? Only when both sides are known. Never raises."""
        if self._moved_on(job.get("release_ctx")):
            return True
        want = job.get("window")
        if want:
            now = self._release_window()
            if now and now != want:
                _log_to_file("[order] another window is in front than when the take ended; not typed")
                return True
        return False

    def _type_in_turn(self, run, job, current: bool = True):
        """Put take ``job``'s words into the app in their turn: once every older
        take is settled (``ORDER_WAIT_S`` at most), and never after a newer take
        has gone in (src/paste_order.py).

        ``current``: this is the newest take, which owns the pill, the window and
        the clipboard, and it pastes exactly as a dictation always has (the app
        it ended in brought forward on Windows; moved on, its words go on the
        clipboard; auto-paste off, they are copied). An older one is typed only
        where it was dictated, with nothing brought to the front, checked again
        right before the keystroke, and when it cannot go in it puts nothing on
        the clipboard (the newer take owns it): it stays in the Journal and the
        person is told once the newer take is over. A take stopped after a long
        silence is never typed.

        ``run`` bounds the paste (the dictation's own, or one made for a take
        that waited). Returns ``(paste label, on clipboard, pasted, step ran)``,
        or None when a newer take began recording while this one waited for its
        turn: the caller then waits for that recording to end (``_paste_later``)."""
        turns = self._turns()
        gen = job["gen"]
        if turns.older_open(gen):
            # Nothing to choose while waiting: the words are ready and kept.
            run.enter(_pw.PASTING)
            if not turns.wait_for_older(gen, _paste_order.ORDER_WAIT_S):
                _log_to_file(f"[order] dictation {gen}: an earlier one is still not ready after "
                             f"{_paste_order.ORDER_WAIT_S:.0f}s; this one goes in first")
        # A newer take may have begun while this one waited: it owns the window
        # and the clipboard now, and nothing is typed while it is being spoken.
        with self._processing_lock:
            newer = gen != self._processing_id
            newer_recording = newer and bool(self.is_recording)
        if newer_recording:
            return None
        if newer:
            current = False
        stored = job.get("settings") or {}
        auto = stored.get("auto_paste", True)
        text = job["text"]
        not_pasted = (_history_meta.PASTE_NOT_PASTED, False, False, False)
        if not current:
            why = ""
            if not auto:
                why = "copy_only"
            elif job.get("stopped"):
                why = "stopped"
            elif self._target_gone(job):
                why = "moved_on"
            elif not turns.claim(gen):
                why = "newer_first"
            if why:
                _log_to_file(f"Processing {gen} not pasted (superseded: {why}); "
                             f"transcript still saved to History")
                self._tell_superseded_later(why="" if why == "copy_only" else why)
                return not_pasted
            ticket = _pasteboard.PasteTicket()
            # Checked again right before the keystroke, inside the paste: the
            # waits before it (the clipboard, the keys) leave time to move on.
            result = run.call(self.clipboard.paste_text, text, None,
                              restore=_pasteboard.restore_after_paste(stored),
                              ticket=ticket, stage=_pw.PASTING,
                              deadline=_pw.PASTE_DEADLINE_S, early=ticket,
                              guard=lambda: not self._target_gone(job))
            on_clipboard, pasted = self._settle_paste(result, ticket, announce=False)
            if not pasted:
                gone = result.ok and getattr(result.value, "reason", "") == "target_gone"
                self._tell_superseded_later(why="moved_on" if gone else "failed")
            return _history_meta.paste_label(result, pasted), on_clipboard, pasted, True
        if job.get("stopped") and auto:
            # Waffler stopped this take itself after a long silence
            # (src/take_guard.py): nobody is waiting at the cursor for these
            # words, which may be minutes old. On the clipboard, not typed.
            written = self._keep_on_clipboard(run, text, why="stopped")
            return ((_history_meta.PASTE_COPIED if written else _history_meta.PASTE_NOT_PASTED),
                    written, False, written)
        if auto and self._moved_on(job.get("release_ctx")):
            # Another app is in front now than when the take ended: the
            # person moved on while it was turned into text. Nothing is typed
            # into it (a Transform and a Command already refused this); the
            # words go on the clipboard and are in the Journal.
            written = self._keep_on_clipboard(run, text)
            return ((_history_meta.PASTE_COPIED if written else _history_meta.PASTE_NOT_PASTED),
                    written, False, written)
        if auto:
            # Claimed only now that it will be typed: a take whose words only
            # went to the clipboard leaves an older one free to go in.
            if not turns.claim(gen):
                _log_to_file(f"Processing {gen} not pasted: a newer dictation went in first")
                return not_pasted
            # The window the take ended in, read when its processing began: a
            # newer press's window is someone else's.
            ticket = _pasteboard.PasteTicket()
            result = run.call(self.clipboard.paste_text, text, job.get("window"),
                              restore=_pasteboard.restore_after_paste(stored),
                              ticket=ticket, stage=_pw.PASTING,
                              deadline=_pw.PASTE_DEADLINE_S, early=ticket)
            # Where the words are now: once the user's clipboard is put back
            # they are not on it, and the messages must not say so.
            on_clipboard, pasted = self._settle_paste(result, ticket)
            return _history_meta.paste_label(result, pasted), on_clipboard, pasted, True
        # Auto-paste is off: the words just go on the clipboard.
        copied = run.call(self.clipboard.copy, text, stage=_pw.PASTING,
                          deadline=_pw.PASTE_DEADLINE_S)
        written = bool(copied.ok and copied.value)
        if not written:
            _log_to_file(f"Clipboard write FAILED ({copied.status})")
            try:
                if self._toast_allowed("clipboard_copy_failed"):
                    threading.Thread(target=lambda: self.overlay.show_toast(
                        style="warn", heading="Couldn't copy to the clipboard",
                        body="Your text is saved in the Journal. Copy it from there.",
                    ), daemon=True).start()
            except Exception:
                pass
        return ((_history_meta.PASTE_COPIED if written else _history_meta.PASTE_FAILED),
                written, False, written)

    def _paste_later(self, job, item=None) -> bool:
        """An older take whose words were ready while a newer take was being
        recorded: wait for that recording to end (the key coming up, or a
        cancel), then type them in their turn (``_type_in_turn``), before the
        newer take's words, and mark its Journal entry ``item`` with how it
        went. Waits ``DEFER_MAX_S`` at most (a take begun meanwhile is waited
        for too, within it); then it stays in the Journal and the person is
        told. On a thread of its own; True when that started. Never raises."""
        gen = job["gen"]

        def wait_and_type():
            label = None
            try:
                end = time.monotonic() + _paste_order.DEFER_MAX_S
                while True:
                    while True:
                        with self._processing_lock:
                            recording = bool(self.is_recording)
                        if not recording:
                            break
                        if time.monotonic() >= end:
                            _log_to_file(f"Processing {gen} not pasted (superseded: the newer "
                                         f"take ran on); transcript still saved to History")
                            self._tell_superseded_later(why="waited")
                            return
                        time.sleep(0.02)
                    result = self._type_in_turn(_pw.DictationRun(f"queued:{gen}"), job,
                                                current=False)
                    if result is not None:
                        label, _on_clipboard, pasted, _ran = result
                        break
                if pasted:
                    _log_to_file(f"[order] dictation {gen} went in once the newer take's "
                                 f"recording ended")
            except Exception as e:
                _log_to_file(f"[order] dictation {gen} not pasted ({type(e).__name__}); "
                             f"it is in the Journal")
            finally:
                self._turns().settle(gen)
            if item is not None and label and label != item.get("paste"):
                self._mark_paste_label(item, label)

        try:
            threading.Thread(target=wait_and_type, daemon=True, name=f"PasteInTurn-{gen}").start()
            return True
        except RuntimeError:
            return False

    def _mark_paste_label(self, item, label) -> bool:
        """Set the ``paste`` field of Journal entry ``item`` (found by its id)
        to ``label``, and nothing else: the entry is read as it is now, so an
        edit made meanwhile stays. Never raises."""
        try:
            with _history_lock:
                history = _load_history_for_update()
                idx = _history_ops.find(history, item.get("id"), item.get("timestamp", ""),
                                        item.get("text", ""))
                if idx < 0:
                    return False
                if history[idx].get("paste") != label:
                    history[idx] = dict(history[idx], paste=label)
                    save_history(history)
            _history_cache.invalidate()
            return True
        except Exception as e:
            _log_to_file(f"[order] Journal entry not marked ({type(e).__name__})")
            return False

    def _remember(self, text: str):
        """Keep the newest result for "Paste last", and refresh the tray menu."""
        self._last_result.set(text)
        _refresh_tray_menu()

    def forget_last_result(self):
        """Nothing to paste again: the user deleted their data."""
        self._last_result.clear()
        _refresh_tray_menu()

    def swap_last_text(self, old: str, new: str = ""):
        """An entry was deleted (``new`` empty) or redone: if "Paste last" was
        holding its old words, it must not paste them any more."""
        self._last_result.swap(old, new)
        _refresh_tray_menu()

    def forget_notifier(self):
        """The user deleted their data: what the notifier remembers (which
        tips were shown, hidden or closed) goes with it, and so does which new
        microphones Waffler has asked about, and the levels and the input
        volume the quiet-microphone tip kept (src/quiet_mic.py)."""
        self._notifier.forget()
        mic = getattr(self, "_mic", None)
        if mic is not None:
            mic.forget()
        quiet = getattr(self, "_quiet_mic", None)
        if quiet is not None:
            quiet.forget()

    # ── The quiet-microphone tip (src/quiet_mic.py) ───────────────────────

    def _quiet_mic_hooks(self):
        """What the quiet-microphone tip needs from this app. Late-bound."""
        def quiet():
            return not self.is_recording and self._watchdog.current_run() is None

        def show(heading, body, buttons, timeout):
            self._show_toast_safe("info", heading, body, buttons=buttons, timeout=timeout)

        system = _platform.system()
        return _quiet_mic.Hooks(
            platform={"Darwin": "darwin", "Windows": "win32"}.get(system, sys.platform),
            history=load_history,
            could_show=self._notifier.could_show, quiet=quiet,
            toast_allowed=self._toast_allowed, show=show,
            read_volume=_quiet_mic.read_input_volume,
            read_input=_quiet_mic.read_windows_input, log=_log_to_file,
            store=_quiet_mic.VolumeLog(DATA_DIR / _quiet_mic.STATE_FILE))

    def _note_mic_level(self, level_db):
        """A dictation is saved: hand its speech level to the quiet-microphone
        tip, on its own thread (it may read the input volume, and it waits
        for a quiet moment). On a Mac or Windows. Never raises."""
        try:
            if _platform.system() not in ("Darwin", "Windows"):
                return
            advisor = getattr(self, "_quiet_mic", None)
            if advisor is None:         # a pipeline made without __init__ (the tests' harness)
                advisor = self._quiet_mic = _quiet_mic.QuietMicAdvisor(self._quiet_mic_hooks())
            threading.Thread(target=advisor.take_done, args=(level_db,), daemon=True,
                             name="QuietMic").start()
        except Exception as e:
            _log_to_file(f"[mic] level not noted ({type(e).__name__})")

    # ── The microphone (src/mic_supervisor.py) ────────────────────────────

    def _mic_hooks(self):
        """What the microphone supervisor needs from this app, as the pipeline's
        own methods. Late-bound, so a replaced recorder or overlay is the one
        used."""
        def show(style, heading, body, buttons=None, timeout=None):
            self._show_toast_safe(style, heading, body, buttons=buttons, timeout=timeout)

        def hide(style=None):
            try:
                self.overlay.hide_toast(style=style)
            except Exception as e:
                _log_to_file(f"[overlay] toast not hidden: {type(e).__name__}")

        def promote(entry):
            Api()._change_mic_ranking(lambda ranking: _mic_ranking.promote(ranking, entry))

        def rebuild_idle():
            # Open the always-on stream again so the next dictation and the
            # Settings meter are on the microphone now chosen. Never during a
            # take: that would lose what has been recorded. The recorder
            # checks that and re-opens in one step (a key coming up, a
            # Command hold or a start can land between two separate ones).
            try:
                if self.audio.rebuild_if_idle():
                    _log_to_file("[mic] the stream was opened again for the microphone now chosen")
                else:
                    _log_to_file("[mic] a take is under way: the stream will be opened again for the next one")
            except Exception as e:
                _log_to_file(f"[mic] stream not reopened: {type(e).__name__}")

        def rebuild_after_take():
            # A ranking or a microphone changed while a take is recorded: open the
            # stream again on the next poll after the take is over (it used to be
            # left until the next change).
            try:
                from src.audio_device_monitor import restart_stream_when_idle as _restart_stream_when_idle
            except ImportError:
                from audio_device_monitor import restart_stream_when_idle as _restart_stream_when_idle
            _restart_stream_when_idle(self.audio, _device_monitor, "the microphone now chosen", _log_to_file,
                                      busy=taking, system_input=False)

        def taking():
            # Anything that holds the microphone or is about to be handed what
            # it recorded: a dictation (the pipeline's flag goes down at the key
            # coming up, before the recorder has copied the audio, so the
            # recorder's own is asked too), a Transform or Command hold, or a
            # take still being turned into text.
            for source in (lambda: self.is_recording,
                           lambda: getattr(self.audio, "is_recording", False),
                           lambda: self._commands.busy(),
                           lambda: self._transforms.busy(),
                           lambda: self._watchdog.active()):
                try:
                    if source():
                        return True
                except Exception:
                    return True         # not sure: do not tear a stream down
            return False

        def stop_take():
            # As the key coming up would: one atomic check, so a take is turned
            # into text once however it is ended (on_hotkey_release), and the
            # hotkey's own idea of the take is put back.
            self.on_hotkey_release()
            listener = getattr(self, "hotkey_listener", None)
            if listener is not None and hasattr(listener, "reset_state"):
                try:
                    listener.reset_state()
                except Exception:
                    pass

        return _mic_supervisor.Hooks(
            settings=self._read_settings,
            recording=taking,
            busy=lambda: bool(self._watchdog.active()),
            toast_allowed=self._toast_allowed,
            show_toast=show,
            hide_toast=hide,
            release_toast=lambda kind: self._notifier.release(kind),
            health=lambda: self.audio.health(),
            reopen=lambda: self.audio.reopen_stream(),
            opened_device=lambda: self.audio.opened_device(),
            stop_take=stop_take,
            ranking=lambda: _mic_ranking.ranking_of(self._read_settings()),
            promote=promote,
            note_changed=lambda: self.audio.note_preference_changed(),
            note_devices_changed=lambda: self.audio.note_devices_changed(),
            rebuild_idle=rebuild_idle,
            rebuild_after_take=rebuild_after_take,
            memory=_mic_hotplug.DeviceMemory(),
            log=_log_to_file,
            platform="darwin" if _platform.system() == "Darwin" else "win32",
        )

    def on_mic_devices(self, devices):
        """The device monitor's look at the inputs the system lists (every
        couple of seconds). Never raises."""
        mic = getattr(self, "_mic", None)
        if mic is not None:
            mic.on_devices(devices)

    def apply_mic_preferences(self):
        """The ranking of microphones was saved (Settings, or "Use it"): the
        next dictation, and the Settings meter, use the one now chosen. Never
        raises."""
        mic = getattr(self, "_mic", None)
        if mic is not None:
            mic.preferences_changed()

    def last_transcript_titles(self):
        """(paste line, copy line, has a result) for the menu: a word count,
        never the text, because menus show on screen shares."""
        words = self._last_result.word_count()
        return (last_transcript_title("Paste", words), last_transcript_title("Copy", words),
                words > 0)

    def paste_last(self, aim_at_last_app: bool = True) -> dict:
        """Paste the last transcript into the app in front (menu bar, bridge,
        and the Paste last shortcut), the same safe paste as a dictation.
        ``aim_at_last_app`` is for Windows' tray menu, which leaves a window of
        ours in front; a shortcut leaves nothing of ours in front, so it passes
        False and pastes where the person is."""
        text = self._last_result.get()
        if not text:
            _log_to_file("[paste-last] nothing to paste yet")
            return {"ok": False, "error": "no_transcript"}
        stored = self._read_settings()
        # Windows: the tray menu leaves a hidden window of ours in front, so
        # aim at the app the user last dictated into. macOS pastes into
        # whatever has focus (opening a menu bar menu does not take it).
        target = self._prev_window if (aim_at_last_app and _platform.system() == "Windows") else None
        # The menu has just closed: give the focus a moment to settle.
        outcome = self.clipboard.paste_text(
            text, window_handle=target, restore=_pasteboard.restore_after_paste(stored),
            settle_delay=0.2)
        _log_to_file(f"[paste-last] outcome={outcome.status} words={len(text.split())}")
        self._announce_paste_failure(outcome, reposition=True)
        return {"ok": outcome.ok, "outcome": outcome.status}

    def copy_last(self) -> dict:
        """Put the last transcript on the clipboard."""
        text = self._last_result.get()
        if not text:
            return {"ok": False, "error": "no_transcript"}
        ok = self.clipboard.copy(text)
        _log_to_file(f"[copy-last] ok={ok} words={len(text.split())}")
        return {"ok": bool(ok)}

    # ── Paste last and Copy last as shortcuts (src/shortcut_settings.py) ──────

    def _last_result_blocked(self) -> bool:
        """Is something else using the microphone, the model or the paste: a
        dictation being recorded or processed, a command being spoken or
        carried out, or a transform running? Paste last and Copy last wait
        for it, as a transform and a command do."""
        rewrite = getattr(self, "_transforms", None)
        return bool(self._dictation_busy()) or (rewrite is not None and bool(rewrite.busy()))

    def _last_result_say(self, message):
        """A short notice from the Paste last or Copy last shortcut, through the
        governor (src/notifier.py). The menu bar items stay silent, as they were."""
        heading, body = message
        if self._toast_allowed("last_result_notice"):
            self._show_toast_safe("info", heading, body, timeout=3, reposition=True)

    def _on_paste_last_shortcut(self):
        """The Paste last shortcut, once the keys are up: the same safe paste as
        the menu bar item, unless Waffler is busy (then it says so and pastes
        nothing, so it never types into a dictation in progress) or there is
        nothing to paste."""
        if self._last_result_blocked():
            _log_to_file("[paste-last] shortcut refused: busy")
            self._last_result_say(_user_messages.LAST_BUSY)
            return
        if _platform.system() == "Windows":
            # Ctrl+V is sent while a modifier of the shortcut may still be down
            # (macOS' paste waits for them itself): Shift would make it Ctrl+Shift+V.
            _action_hotkeys.wait_for_modifiers_up(_action_hotkeys.windows_modifiers_down, 0.8)
        result = self.paste_last(aim_at_last_app=False)     # no tray menu left a window of ours in front
        if result.get("error") == "no_transcript":
            self._last_result_say(_user_messages.LAST_NOTHING_TO_PASTE)

    def _on_copy_last_shortcut(self):
        """The Copy last shortcut: the last result on the clipboard, with a
        short notice (a copy shows nothing by itself), unless Waffler is busy
        or there is nothing to copy."""
        if self._last_result_blocked():
            _log_to_file("[copy-last] shortcut refused: busy")
            self._last_result_say(_user_messages.LAST_BUSY)
            return
        result = self.copy_last()
        if result.get("error") == "no_transcript":
            self._last_result_say(_user_messages.LAST_NOTHING_TO_COPY)
        elif result.get("ok"):
            self._last_result_say(_user_messages.LAST_COPIED)
        else:
            self._last_result_say(_user_messages.LAST_COPY_FAILED)

    def apply_meeting_tap(self):
        """Two quick taps of the hotkey start or finish a meeting. On unless
        settings.json says `meeting_double_tap` is false. Never raises."""
        try:
            listener = getattr(self, "hotkey_listener", None)
            setter = getattr(listener, "set_meeting_double_tap", None)
            if setter is not None:
                on = self._read_settings().get("meeting_double_tap") is not False
                setter(self._on_meeting_double_tap if on else None)
        except Exception as e:
            _log_to_file(f"[meetings] double tap not set ({type(e).__name__})")

    def _finish_meeting_soon(self):
        """Off the overlay's reader thread: finishing saves audio and can take a moment."""
        threading.Thread(target=self._finish_meeting_from_bar, daemon=True,
                         name="MeetingFinish").start()

    def _finish_meeting_from_bar(self):
        """Finish was clicked on the meeting bar. Only ever finishes: a stray
        second click must not start a new meeting."""
        try:
            if _get_meetings().state()["recording"]:
                self._on_meeting_double_tap()
        except Exception as e:
            _log_to_file(f"[meetings] finish from the bar failed: {type(e).__name__}")

    def _on_meeting_double_tap(self):
        """The hotkey was tapped twice: start a meeting, or finish it."""
        self._meeting_tap_at = time.time()          # keeps the "Don't tap, hold" tip away
        result = _get_meetings().toggle()
        key = self._hotkey_name()
        if result.get("ignored"):
            _log_to_file("[meetings] a second toggle straight after the first: ignored")
        elif not result.get("ok"):
            self._say_meeting_failed(result)
        elif _platform.system() == "Darwin":
            # The meeting bar says both: it appears with the time when a
            # meeting starts, and reads "Writing the notes" when it is
            # finished. A pop-up on top of that is one thing too many.
            pass
        # Windows has no meeting bar, so there the two lines stay, as the
        # small pill: a tick and three words, two seconds.
        elif result.get("started"):
            self._show_toast_safe("info", "Recording the meeting",
                                  f"Tap {key} twice again to finish. You can still hold it to dictate.",
                                  timeout=6)
        else:
            self._show_toast_safe("info", "Meeting finished",
                                  "The notes are being written. They will be in Waffler in a moment.",
                                  timeout=6)

    def apply_double_tap(self):
        """Give the running hotkey listener the double-tap setting as
        settings.json has it now (Settings, Shortcuts): on or off at once, with
        no restart. A take already locked hands-free is left alone."""
        listener = getattr(self, "hotkey_listener", None)
        setter = getattr(listener, "set_double_tap", None)
        if setter is not None:
            setter(_double_tap.enabled(self._read_settings()))

    def apply_last_result_shortcuts(self):
        """Make the Paste last and Copy last shortcuts match settings.json:
        register each that is set, drop each that is not, and join the
        dictation hotkey's listener (a Mac listens to keys through its one
        event tap). Paste last starts when the keys come back up, because it
        types into the app in front. Called at start, after the dictation
        hotkey is rebuilt, and after a save. Never raises."""
        try:
            stored = self._read_settings()
            platform = "Windows" if _platform.system() == "Windows" else "Darwin"
            self._action_hotkeys.set_cancel_key(_action_hotkeys.cancel_key_of(stored))
            ptt = _action_hotkeys.dictation_keys(stored, platform)
            for action_id, register, callback in (
                    ("paste_last", self._action_hotkeys.register_on_release, self._on_paste_last_shortcut),
                    ("copy_last", self._action_hotkeys.register, self._on_copy_last_shortcut)):
                keys = _action_hotkeys.stored_keys(stored, action_id)
                if not keys:
                    self._action_hotkeys.unregister(action_id)
                    continue
                verdict = register(action_id, keys, callback, ptt)
                if not verdict["ok"]:
                    self._action_hotkeys.unregister(action_id)
                    _log_to_file(f"[{action_id.replace('_', '-')}] the saved shortcut is not usable: "
                                 + verdict["error"])
            listener = getattr(self, "hotkey_listener", None)
            if listener is not None:
                self._action_hotkeys.attach_listener(listener)
            if self._action_hotkeys.registered():
                self._action_hotkeys.start()
        except Exception as e:
            _log_to_file(f"[shortcut] Paste last and Copy last not applied: {type(e).__name__}")

    # ── Transforms: rewrite the selected text (src/transform_action.py) ────

    def _transform_hooks(self):
        """What a transform run needs from this app, as the pipeline's own
        methods. Late-bound, so a replaced styler or clipboard is the one used."""
        def usage(reply):
            record_usage_safely("gpt", input_tokens=reply.input_tokens,
                                output_tokens=reply.output_tokens, provider=reply.provider,
                                purpose="transform")

        def refocus():
            if _platform.system() == "Windows":
                proc = getattr(self.overlay, "_process", None)
                _transform_action.refocus_last_app(
                    {getattr(proc, "pid", None)}, log=_log_to_file)

        def busy():
            # A dictation ends when its words land, up to a second before its
            # paste has put the user's clipboard back. A transform may read
            # the selection by copying it, which waits for the clipboard and
            # eats into its time, so it waits as it did while the dictation ran.
            pasting = getattr(self.clipboard, "paste_in_progress", None)
            return self._dictation_busy() or bool(pasting is not None and pasting())

        return _transform_action.Hooks(
            settings=self._read_settings,
            dictation_busy=busy,
            read_selection=lambda: _text_context.read_selection(allow_copy_fallback=True),
            reread_selection=lambda method: _text_context.read_selection(
                allow_copy_fallback=(method == _text_context.METHOD_COPY), timeout=0.9),
            front_app=lambda: _text_context.frontmost_app(),
            window=lambda: self.clipboard.get_focused_window(),
            own_window=_own_window_in_front,
            refocus=refocus,
            chat=lambda *a, **k: self.styler._chat(*a, **k),
            dashes=lambda text: self.styler._strip_em_dashes(text),
            profanity=lambda styled, raw: self.styler._restore_censored_profanity(styled, raw),
            paste=lambda text, window, restore, ticket: self.clipboard.paste_text(
                text, window, restore=restore, ticket=ticket),
            settle_paste=self._settle_paste,
            copy=lambda text: self.clipboard.copy(text),
            remember=self._remember,
            record_usage=usage,
            save_history=append_history_safely,
            announce_item=notify_js_new_item,
            say=self._transform_say,
            ui_begin=self._transform_ui_begin,
            ui_tick=self._transform_ui_tick,
            ui_end=self._transform_ui_end,
            log=_log_to_file,
            platform="darwin" if _platform.system() == "Darwin" else "win32",
        )

    def _dictation_busy(self) -> bool:
        """A dictation is being recorded or processed, or a command is being
        spoken or carried out (a transform waits for either)."""
        spoken = getattr(self, "_commands", None)
        return (bool(self.is_recording) or bool(self._watchdog.active())
                or self._turns().waiting()
                or (spoken is not None and spoken.busy()))

    def transforms_enabled(self) -> bool:
        return bool(_transforms.settings(self._read_settings())["enabled"])

    def run_transform(self, origin: str = "shortcut"):
        """Rewrite the text selected in the app in front with the chosen
        transform. Returns at once; the work is on its own thread. Never raises."""
        try:
            return self._transforms.start(origin)
        except Exception as e:
            _log_to_file(f"[transform] not started: {type(e).__name__}")
            return None

    def apply_transform_settings(self):
        """Make the shortcut and the menu item match settings.json: register
        the shortcut when Transforms is on and one is set, drop it otherwise,
        and join the dictation hotkey's listener (a Mac listens to keys
        through its one event tap). Called at start, after the dictation
        hotkey is rebuilt, and after a save. Never raises."""
        try:
            stored = self._read_settings()
            view = _transforms.settings(stored)
            platform = "Windows" if _platform.system() == "Windows" else "Darwin"
            self._action_hotkeys.set_cancel_key(_action_hotkeys.cancel_key_of(stored))
            if view["enabled"] and view["hotkey"]:
                verdict = self._action_hotkeys.register(
                    "transform", view["hotkey"], self._on_transform_shortcut,
                    _action_hotkeys.dictation_keys(stored, platform))
                if not verdict["ok"]:
                    self._action_hotkeys.unregister("transform")
                    _log_to_file("[transform] the saved shortcut is not usable: " + verdict["error"])
            else:
                self._action_hotkeys.unregister("transform")
            listener = getattr(self, "hotkey_listener", None)
            if listener is not None:
                self._action_hotkeys.attach_listener(listener)
            if self._action_hotkeys.registered():
                self._action_hotkeys.start()
        except Exception as e:
            _log_to_file(f"[transform] shortcut not applied: {type(e).__name__}")
        _refresh_tray_menu()

    def _on_transform_shortcut(self):
        self.run_transform("shortcut")

    def _transform_say(self, kind, style, heading, body, buttons=None, timeout=None):
        """A transform's message, through the governor (src/notifier.py)."""
        if self._toast_allowed(kind):
            self._show_toast_safe(style, heading, body, buttons=buttons, timeout=timeout,
                                  reposition=True)

    def _transform_ui_begin(self, run):
        """The pill turns to its working look (elapsed time and an X) and the
        window says it is working. Esc is armed: until the paste starts it
        stops the run (_on_hotkey_cancel)."""
        notify_js_status("processing")
        _set_tray_state(_tray_state.WORKING)
        self._set_listener_processing(True)
        try:
            self.overlay.show()
            self.overlay.show_working(0.0, reliable=True)
        except Exception as e:
            _log_to_file(f"[overlay] working pill not shown: {e}")

    def _transform_ui_tick(self, run, seconds):
        try:
            self.overlay.show_working(seconds)
        except Exception:
            pass

    def _transform_ui_end(self, run, outcome):
        self._set_listener_processing(False)
        try:
            self.overlay.end_working("done" if outcome == _pw.DONE else "quiet")
        except Exception as e:
            _log_to_file(f"[overlay] working pill not ended: {e}")
        notify_js_status("done" if outcome == _pw.DONE else "idle")
        _set_tray_state(_tray_state.IDLE)

    # ── Command mode: speak an instruction (src/command_action.py) ──────────

    def _command_hooks(self):
        """What a command run needs from this app, as the pipeline's own
        methods. Late-bound, so a replaced styler, recorder or clipboard is the
        one used."""
        def usage(reply):
            record_usage_safely("gpt", input_tokens=reply.input_tokens,
                                output_tokens=reply.output_tokens, provider=reply.provider,
                                purpose="command")

        def speech_usage(seconds, info):
            provider = _heard_by(info, getattr(self.transcriber, "_backend", ""))
            if seconds > 0:
                record_usage_safely("whisper", duration_seconds=seconds, provider=provider,
                                    purpose="command")

        def apply_vocab(text):
            # The Vocabulary corrects the spoken instruction like any words (no
            # clean-up pass, no snippets, no style).
            from transcribe_whisper import load_vocab, load_sounds_like, apply_vocab_changes
            vocab = load_vocab()
            if not vocab or not text:
                return text
            sounds = load_sounds_like(vocab)
            fixed, _changes = (apply_vocab_changes(text, vocab, sounds) if sounds
                               else apply_vocab_changes(text, vocab))
            return fixed

        def open_url(url):
            import webbrowser
            return bool(webbrowser.open(url, new=2))

        def no_audio():
            threading.Thread(target=self._show_no_audio_toast, daemon=True, name="NoAudioToast").start()

        def classify_speech_error(error):
            # Waffler Plus says why in a sentence of its own (src/account.py);
            # a provider's failure is sorted as before.
            try:
                sentence = _account_mod().plus_sentence(str(error))
            except Exception:
                sentence = ""
            return f"PLUS|{sentence}" if sentence else _unsent.classify_reason(_unsent.reason_text(error))

        return _command_action.Hooks(
            settings=self._read_settings,
            busy_elsewhere=self._command_blocked,
            permissions_ok=lambda: not self._permissions_block_recording(),
            start_audio=lambda: self.audio.start(),
            stop_audio=lambda: self.audio.stop(),
            level=lambda: self.audio.get_level(),
            transcribe=lambda audio: self._transcribe_with_provenance(audio, tidy=False),
            apply_vocab=apply_vocab,
            classify_speech_error=classify_speech_error,
            speech_provider=self._speech_provider_name,
            read_selection=lambda copy: _text_context.read_selection(allow_copy_fallback=copy),
            read_context=lambda chars: _text_context.get_text_around_cursor(chars),
            reread_selection=lambda method: _text_context.read_selection(
                allow_copy_fallback=(method == _text_context.METHOD_COPY), timeout=0.9),
            front_app=lambda: _text_context.frontmost_app(),
            window=lambda: self.clipboard.get_focused_window(),
            chat=lambda *a, **k: self.styler._chat(*a, **k),
            dashes=lambda text: self.styler._strip_em_dashes(text),
            profanity=lambda styled, raw: self.styler._restore_censored_profanity(styled, raw),
            paste=lambda text, window, restore, ticket: self.clipboard.paste_text(
                text, window, restore=restore, ticket=ticket),
            settle_paste=self._settle_paste,
            copy=lambda text: self.clipboard.copy(text),
            remember=self._remember,
            record_usage=usage,
            record_speech=speech_usage,
            save_history=append_history_safely,
            announce_item=notify_js_new_item,
            own_window=_own_window_in_front,
            open_url=open_url,
            cue=lambda name: self._play_cue(name),
            no_audio=no_audio,
            say=self._command_say,
            ui_begin=self._command_ui_begin,
            ui_level=self._command_ui_level,
            ui_working=self._command_ui_working,
            ui_tick=self._command_ui_tick,
            ui_end=self._command_ui_end,
            log=_log_to_file,
            platform="darwin" if _platform.system() == "Darwin" else "win32",
        )

    def _command_blocked(self) -> bool:
        """Something else has the microphone or the model: a dictation being
        recorded or processed, or a transform running."""
        rewrite = getattr(self, "_transforms", None)
        return (bool(self.is_recording) or bool(self._watchdog.active())
                or (rewrite is not None and rewrite.busy()))

    def command_enabled(self) -> bool:
        return bool(_command_mode.settings(self._read_settings())["enabled"])

    def apply_command_settings(self):
        """Make the Command shortcut match settings.json: register it (a
        hold-to-talk combination) when Command mode is on and one is set, drop
        it otherwise, and join the dictation hotkey's listener (a Mac listens to
        keys through its one event tap). Called at start, after the dictation
        hotkey is rebuilt, and after a save. Never raises."""
        try:
            stored = self._read_settings()
            view = _command_mode.settings(stored)
            platform = "Windows" if _platform.system() == "Windows" else "Darwin"
            self._action_hotkeys.set_cancel_key(_action_hotkeys.cancel_key_of(stored))
            if view["enabled"] and view["hotkey"]:
                verdict = self._action_hotkeys.register_hold(
                    "command", view["hotkey"], self._commands.down, self._commands.up,
                    _action_hotkeys.dictation_keys(stored, platform))
                if not verdict["ok"]:
                    self._action_hotkeys.unregister("command")
                    _log_to_file("[command] the saved shortcut is not usable: " + verdict["error"])
            else:
                self._action_hotkeys.unregister("command")
            listener = getattr(self, "hotkey_listener", None)
            if listener is not None:
                self._action_hotkeys.attach_listener(listener)
            if self._action_hotkeys.registered():
                self._action_hotkeys.start()
        except Exception as e:
            _log_to_file(f"[command] shortcut not applied: {type(e).__name__}")

    def _command_say(self, kind, style, heading, body, buttons=None, timeout=None):
        """A command's message, through the governor (src/notifier.py)."""
        if self._toast_allowed(kind):
            self._show_toast_safe(style, heading, body, buttons=buttons, timeout=timeout,
                                  reposition=True)

    def _command_ui_begin(self, run):
        """The keys are down and the microphone is on: the recording pill, the
        status, and Esc armed (until the paste starts it stops the command,
        _on_hotkey_cancel)."""
        notify_js_status("listening")
        _set_tray_state(_tray_state.RECORDING)
        self._set_listener_processing(True)
        try:
            self.overlay.show()
        except Exception as e:
            _log_to_file(f"[overlay] recording pill not shown: {e}")

    def _command_ui_level(self, level):
        try:
            self.overlay.update_level(level)
        except Exception:
            pass

    def _command_ui_working(self, run):
        """The keys are up: the recording pill turns to the working look."""
        notify_js_status("processing")
        _set_tray_state(_tray_state.WORKING)
        try:
            self.overlay.show_working(0.0, reliable=True)
        except Exception as e:
            _log_to_file(f"[overlay] working pill not shown: {e}")

    def _command_ui_tick(self, run, seconds):
        try:
            self.overlay.show_working(seconds)
        except Exception:
            pass

    def _command_ui_end(self, run, outcome):
        self._set_listener_processing(False)
        try:
            shown = getattr(run, "shown", "")
            if shown == "working":
                self.overlay.end_working("done" if outcome == _pw.DONE else "quiet")
            elif shown == "recording":
                self.overlay.hide()
        except Exception as e:
            _log_to_file(f"[overlay] pill not put back: {e}")
        notify_js_status("done" if outcome == _pw.DONE else "idle")
        _set_tray_state(_tray_state.IDLE)

    def set_device(self, device_index: int):
        """Update the audio device used for future recordings.

        Forwards to the recorder. Storing it here alone was the bug: the
        picker reported success while capture carried on using the OS default.
        """
        self._device_index = device_index
        try:
            self.audio.set_device(device_index)
        except Exception as e:
            _log_to_file(f"Failed to apply device {device_index} to recorder: {e}")
        _log_to_file(f"Audio device changed to index {device_index}")

    def _on_overlay_cancel(self):
        """User confirmed cancel: discard the recording.

        The clipboard is left alone. It used to be cleared "to prevent paste of
        cancelled transcription", but the transcript is only copied after
        styling, and _process checks for a cancel before that, so clearing
        protected nothing and wiped whatever the user had copied themselves
        (23 times in one user's log)."""
        # The pill is shared: its X stops a transform or a command too. They
        # and a dictation never overlap, so this leaves the dictation alone.
        for action in (getattr(self, "_transforms", None), getattr(self, "_commands", None)):
            if action is not None and action.busy() and not self.is_recording:
                action.cancel()
                return
        # Flip is_recording and arm cancellation under one lock so a
        # concurrent release can't slip a _process() through between them.
        with self._processing_lock:
            was_recording = self.is_recording
            self.is_recording = False
            self._processing_cancelled.set()
            cancelled_press = getattr(self, "_current_press_id", None)
        if was_recording:
            self.audio.stop()
            # The take is thrown away, and so is its copy on disk (src/take_spool.py).
            discard = getattr(self, "_discard_take_spool", None)
            if discard is not None:
                discard(cancelled_press)
            drop = getattr(self, "_drop_take_parts", None)
            if drop is not None:
                drop(cancelled_press)
            self.overlay.hide()
            notify_js_status("idle")
            _log_to_file("Recording cancelled by user")
            # Reset hotkey listener state to prevent sticky mode desync
            if hasattr(self, 'hotkey_listener') and self.hotkey_listener:
                if hasattr(self.hotkey_listener, 'reset_state'):
                    self.hotkey_listener.reset_state()
            return
        # Not recording: the working pill's X cancels the dictation that is
        # being processed. Its wait ends at once (the watchdog run wakes it)
        # and nothing is pasted or kept. Once the paste has started it is too
        # late, and the words are kept. (Esc goes to _on_hotkey_cancel, which
        # keeps the recording.)
        watchdog = getattr(self, "_watchdog", None)
        run = watchdog.current_run() if watchdog is not None else None
        if run is not None:
            if run.decide(_pw.CANCEL):
                _log_to_file(f"Dictation {run.generation} cancelled by user during {run.stage}")
            else:
                _log_to_file(f"Cancel during {run.stage} ignored: too late, keeping the words")

    def _on_hotkey_cancel(self):
        """Esc, from the hotkey listener.

        While recording it discards the recording, as it always has. While a
        dictation is being processed it acts only once the "still working"
        offer is on screen, and even then it keeps the recording (or the
        words) in the Journal and pastes nothing. Esc also reaches the app
        in front, so a reflex Esc straight after letting go (closing the
        emoji picker a Mac's Fn key opens, the Start menu, an autocomplete
        list) used to throw the dictation away without a trace. The pill's
        X and the offer's Cancel are clicks on Waffler itself: they still
        discard."""
        with self._processing_lock:
            recording = self.is_recording
        if recording:
            self._on_overlay_cancel()
            return
        # Esc stops a transform or a command too (armed while one runs):
        # nothing is replaced, and the key is not a dictation's.
        for action in (getattr(self, "_transforms", None), getattr(self, "_commands", None)):
            if action is not None and action.cancel():
                return
        watchdog = getattr(self, "_watchdog", None)
        run = watchdog.current_run() if watchdog is not None else None
        if run is None:
            return
        if not run.offer_on_screen():
            _log_to_file(f"Esc during {run.stage} left to the app in front "
                         f"(no offer on screen)")
            return
        if run.decide(_pw.CANCEL, keep=True):
            _log_to_file(f"Dictation {run.generation} stopped with Esc during {run.stage}; "
                         f"nothing pasted, the recording is kept")
        else:
            _log_to_file(f"Esc during {run.stage} ignored: too late, keeping the words")

    def _on_overlay_stop(self):
        """User clicked ■ on overlay — stop & process."""
        if self.is_recording:
            self.on_hotkey_release()
            # Reset hotkey listener state to prevent sticky mode desync
            if hasattr(self, 'hotkey_listener') and self.hotkey_listener:
                if hasattr(self.hotkey_listener, 'reset_state'):
                    self.hotkey_listener.reset_state()

    def _on_overlay_cancel_request(self):
        """User clicked X on overlay: directly cancel without confirmation.
        While recording it discards the recording; on the working pill it
        cancels the dictation being processed."""
        # Skip toast confirmation - directly cancel
        self._on_overlay_cancel()

    def _on_toast_action(self, action: str):
        """Handle toast button clicks from overlay."""
        _log_to_file(f"Toast action: {action}")
        # Whatever was clicked, that message is answered and gone.
        self._notifier.release()
        tip = _notifier.parse_tip_action(action)
        if tip is not None:
            # A tip's own buttons: "Got it" counts as a dismissal (two and it
            # stays away), "Don't show again" is for good.
            verb, kind_id = tip
            if verb == _notifier.TIP_MUTE:
                self._notifier.mute(kind_id)
            else:
                self._notifier.dismiss(kind_id)
            self.overlay.hide_toast()
        elif action == "confirm":
            # User confirmed cancel
            self._on_overlay_cancel()
        elif action == "dismiss":
            # User wants to keep recording — just hide toast
            self.overlay.hide_toast()
        elif action in (_pw.KEEP_WAITING, _pw.PASTE_RAW, _pw.SEND_LATER, "cancel_processing"):
            # An answer to the "still working" offer (_ui_offer). The toast
            # has already closed itself and the working pill is back, so Esc
            # goes back to the app in front.
            self._set_listener_processing(False)
            run = self._watchdog.current_run()
            if run is None:
                return
            choice = _pw.CANCEL if action == "cancel_processing" else action
            if not run.decide(choice):
                _log_to_file(f"Offer answer '{action}' came too late ({run.stage})")
            run.close_offer()
        elif action == "open_journal":
            self._show_journal()
        elif action == _pill.KEYS_ACTION:
            # "Add key" and "Settings" on a pill: Settings, Keys and providers.
            self._show_settings_section("keys")
        elif action == _pill.RESTART_ACTION:
            # "Restart" on "Mic is stuck": quit and open Waffler again, which
            # is what the old message asked the person to do by hand. Off the
            # overlay's reader thread.
            threading.Thread(target=self._restart_from_pill, daemon=True,
                             name="RestartFromPill").start()
        elif action.startswith("show_transform"):
            # A transform's "Show in Journal": the Journal opens on its entry,
            # with the before and after (ui/app.js waffler_show_transform).
            self._show_journal()
            entry_id = _history_ids.parse(action.partition(":")[2])
            if entry_id is not None:
                _post_js("window.waffler_show_transform && "
                         f"window.waffler_show_transform({int(entry_id)})")
        elif action.startswith("show_command"):
            # A command's "Show in Journal": the Journal opens on its entry
            # (ui/app.js waffler_show_command).
            self._show_journal()
            entry_id = _history_ids.parse(action.partition(":")[2])
            if entry_id is not None:
                _post_js("window.waffler_show_command && "
                         f"window.waffler_show_command({int(entry_id)})")
        elif action == "update_now":
            # "Waffler 4.0.3 is ready" (src/update_check.py): Update runs the
            # in-app update, as Settings, About does.
            self.overlay.hide_toast()
            threading.Thread(target=_tray_check_for_updates, daemon=True, name="UpdateNow").start()
        elif action == "update_later":
            self.overlay.hide_toast()
        elif str(action).startswith("meeting_"):
            import meeting_assist as _ma        # "Record", "Finish", "Not now"
            _ma.answer(action)
        elif str(action).startswith("loose_ends_"):
            _loose_ends_call("on_pill_action", action)     # Loose Ends' morning reminder: "Show"
        elif action == _quiet_mic.OPEN_SOUND_ACTION:
            # The quiet-microphone tip's button: Sound settings at Input (on
            # Windows, the Sound page), off the overlay's reader thread.
            # Waffler never sets the volume.
            self.overlay.hide_toast()
            threading.Thread(target=_quiet_mic.open_sound_settings, daemon=True,
                             name="OpenSoundSettings").start()
        elif action in _mac_perms.PANE_ACTIONS:
            # A permission message's button: open the exact Privacy pane. Off
            # the overlay's reader thread (it waits for `open` to answer).
            threading.Thread(target=_mac_perms.open_pane,
                             args=(_mac_perms.PANE_ACTIONS[action],),
                             daemon=True, name="OpenPrivacyPane").start()
        elif action == "copy_last":
            # The failed-paste message's "Copy again", off the overlay's
            # reader thread: it may have to wait behind a paste.
            threading.Thread(target=self.copy_last, daemon=True, name="CopyAgain").start()
        elif action.startswith(("mic_use:", "mic_later:")):
            # The "use it?" tip for a new microphone (src/mic_supervisor.py).
            # The answer writes settings, so not on the overlay's reader thread.
            self.overlay.hide_toast()
            threading.Thread(target=self._mic.answer, args=(action,), daemon=True,
                             name="MicAnswer").start()
        elif action in ("select_mic", _mic_supervisor.CHOOSE_ACTION):
            # v3.14.35 — bring Waffler to front and open Settings, where
            # the in-app mic picker lives. Previously this called
            # ``start ms-settings:privacy-microphone`` which is
            # *Windows-only* syntax — on macOS ``start`` isn't a command,
            # ``Popen`` failed, the broad ``except`` swallowed the error,
            # the toast hid, and the user saw nothing happen at all
            # (then had to quit + relaunch). The new behaviour is the
            # same on both platforms and strictly more useful: the user
            # sees Waffler's own device dropdown so they can immediately
            # switch to a different mic without leaving the app.
            try:
                if _window is not None:
                    try:
                        _window.show()
                        # restore() only exists on some pywebview versions
                        if hasattr(_window, "restore"):
                            _window.restore()
                    except Exception as e:
                        _log_to_file(f"[select_mic] window restore failed: {e}")
                    try:
                        _window.evaluate_js(
                            "if (window.waffler_show_microphone) { window.waffler_show_microphone(); }"
                            " else if (typeof showPage === 'function') { showPage('settings'); }"
                        )
                    except Exception as e:
                        _log_to_file(f"[select_mic] navigate-to-settings failed: {e}")
                else:
                    _log_to_file("[select_mic] no window reference — toast button click lost")
            except Exception as e:
                _log_to_file(f"select_mic action failed: {e}")
            self.overlay.hide_toast()

    def _show_settings_section(self, section: str):
        """Bring the window forward at a section of Settings. Never raises."""
        try:
            if _window is None:
                _log_to_file("[pill] no window to show Settings in")
                return
            _window.show()
            if hasattr(_window, "restore"):
                _window.restore()
            _window.evaluate_js(
                "if (typeof showPage === 'function') { showPage('settings'); }"
                f" if (typeof showSettingsSection === 'function') {{ showSettingsSection({json.dumps(section)}); }}")
        except Exception as e:
            _log_to_file(f"[pill] Settings not shown: {type(e).__name__}")

    def _restart_from_pill(self):
        try:
            _log_to_file("[pill] restarting Waffler: the person pressed Restart")
            Api().restart_app()
        except Exception as e:
            _log_to_file(f"[pill] restart failed: {type(e).__name__}")

    def _say_meeting_failed(self, result):
        """The one message for a meeting that could not be recorded, whether
        it was started with two taps of the hotkey or from the window."""
        self._show_toast_safe("error", "The meeting couldn't be recorded",
                              (result or {}).get("error") or "Try again.", timeout=8,
                              reposition=True)

    # ── The pill between dictations and its hover menu (src/idle_pill.py) ─────
    # Mac only. The overlay draws the idle pill and the menu; these answer it.

    def apply_pill_settings(self):
        """Tell the overlay whether the idle pill is on and where the pill was
        dropped on each screen. Off with nothing saved, the overlay hears
        nothing (RecordingOverlay.set_pill_config). Never raises."""
        try:
            if _platform.system() != "Darwin":
                return
            store = getattr(self, "_pill_positions", None)
            positions = store.load() if store is not None else {}
            self.overlay.set_pill_config(_idle_pill.enabled(self._read_settings()), positions)
        except Exception as e:
            _log_to_file(f"[pill] settings not applied: {type(e).__name__}")

    def _pill_menu_items(self):
        """The menu's lines now: Paste last and Copy last greyed while there is
        nothing to paste, and the microphone the stream is on."""
        try:
            has_last = self._last_result.word_count() > 0
        except Exception:
            has_last = False
        try:
            mic = self.audio.opened_device()
        except Exception:
            mic = None
        return _idle_pill.menu_items(has_last=has_last, mic_name=mic)

    def _on_pill_event(self, name, data):
        """The idle pill, on the overlay's reader thread: "hover" wants the
        menu, "action" is a click on one of its lines, "moved" is a drop.
        Anything that can wait (a paste, a file) goes on a thread of its own."""
        data = data if isinstance(data, dict) else {}
        if name == "meeting_finish":               # Finish on the meeting bar
            self._finish_meeting_soon()
            return
        if name == "meeting_notice":               # Tell them on the meeting bar (src/meeting_notice.py)
            import meeting_assist as _ma
            _ma.answer(_ma.NOTICE_ACTION)
            return
        if name == "hover":
            self.overlay.show_pill_menu(self._pill_menu_items())
        elif name == "action":
            threading.Thread(target=self._run_pill_action, args=(str(data.get("action", "")),),
                             daemon=True, name="PillAction").start()
        elif name == "moved":
            threading.Thread(target=self._save_pill_position,
                             args=(data.get("screen"), data.get("cx"), data.get("y")),
                             daemon=True, name="PillMoved").start()

    def _run_pill_action(self, action):
        """A line of the menu. Paste last, Copy last and Hide the pill leave the
        app in front where it is (the menu never takes the focus); Open
        Waffler and the microphone line bring the window forward, which is
        what they are for."""
        _log_to_file(f"[pill] menu: {action}")
        try:
            done = _idle_pill.route(
                action,
                paste_last=self._pill_paste_last,
                copy_last=self.copy_last,
                open_window=_tray_show_window,
                open_microphones=self._open_microphone_settings,
                hide_pill=self._hide_idle_pill,
            )
            if done is None:
                _log_to_file(f"[pill] unknown menu action ignored: {action!r}")
        except Exception as e:
            _log_to_file(f"[pill] menu action failed: {type(e).__name__}: {e}")

    def _pill_paste_last(self):
        """Paste last from the menu: where the person is typing (the menu left
        that app in front), unless a dictation or a transform is under way."""
        if self._last_result_blocked():
            _log_to_file("[pill] paste last refused: busy")
            return
        self.paste_last(aim_at_last_app=False)

    def _open_microphone_settings(self):
        """The microphone line: the window, on Settings at Microphones."""
        _tray_show_window()
        _post_js("if (window.waffler_show_microphone) { window.waffler_show_microphone(); }"
                 " else if (typeof showPage === 'function') { showPage('settings'); }")

    def _hide_idle_pill(self):
        """Hide the pill: the setting goes off, as if switched off in Settings."""
        _store_setting(_idle_pill.SETTING, False)
        self.apply_pill_settings()
        _post_js("window.waffler_pill_idle_changed && window.waffler_pill_idle_changed(false)")

    def _save_pill_position(self, screen, cx, y):
        try:
            store = getattr(self, "_pill_positions", None)
            if store is None or not store.save(screen, cx, y):
                _log_to_file("[pill] position not kept (not readable)")
        except Exception as e:
            _log_to_file(f"[pill] position not saved: {type(e).__name__}")

    def _press_target(self, press_id):
        """The app that was in front when press ``press_id`` began, as an
        ``AppContext`` (``UNKNOWN`` when it was not captured, or belongs to
        another press). Read once at the start of ``_process`` so a newer
        press cannot change it."""
        pc = getattr(self, "_press_context", None)
        if pc and pc[0] == press_id:
            return pc[1]
        pa = getattr(self, "_press_app", None)      # the older shape: (press id, name)
        if pa and pa[0] == press_id and pa[1]:
            return _text_context.make_context("", pa[1])
        return _text_context.UNKNOWN

    def on_hotkey_press(self):
        """Start recording."""
        # Never beside a transform (src/transform_action.py): the hotkey is
        # told why, and the listener's state is put back, as for a blocked
        # permission below.
        def busy_action():
            for action in (getattr(self, "_transforms", None), getattr(self, "_commands", None)):
                if action is not None and action.busy():
                    return action
            return None

        def refuse(action):
            action.refuse_dictation()
            listener = getattr(self, "hotkey_listener", None)
            if listener is not None and hasattr(listener, "reset_state"):
                try:
                    listener.reset_state()
                except Exception:
                    pass

        blocker = busy_action()
        if blocker is not None:
            refuse(blocker)
            return
        # Permissions first, and cheap: a microphone or Accessibility switched
        # off gets one message with a button to the right pane, instead of a
        # silent recording or a paste that goes nowhere.
        if not self.is_recording and self._permissions_block_recording():
            return
        # The writing model on this computer is released after five idle
        # minutes: start loading it again now, while the person is talking.
        _warm = getattr(self, "_warm_writing_model", None)
        if _warm is not None:
            _warm()
        # Claim the recording slot + open a new generation atomically. Doing
        # the is_recording check+flip and the id bump under one lock closes
        # two races: (a) two near-simultaneous presses both starting a
        # recording, and (b) a stale _process() pasting cancelled text — by
        # bumping _processing_id HERE (it used to bump on release), any
        # in-flight _process from a previous generation is immediately
        # superseded (see _is_cancelled). The old code bumped on release and
        # cleared the cancel flag on press, which let a quick re-press clear
        # the flag out from under the old thread → it pasted the cancelled
        # transcript into the user's app.
        # The look at the other actions is made again here, together with the
        # claim and under the one gate they claim through: a Command or
        # Transform that started since the first look must not share the
        # microphone (src/activity_gate.py).
        with _activity_gate.GATE:
            blocker = busy_action()
            if blocker is None:
                with self._processing_lock:
                    if self.is_recording:
                        return
                    self.is_recording = True
                    self._processing_id += 1
                    self._current_press_id = self._processing_id
                    self._processing_cancelled.clear()
        if blocker is not None:
            refuse(blocker)             # outside the gate: it shows a message
            return
        # Connect to the providers now, while the person speaks, so the
        # requests leave the moment the key comes up (src/provider_link.py).
        self._warm_connections()
        # Capture focused window BEFORE overlay takes focus
        self._prev_window = self.clipboard.get_focused_window()
        # And the app in front, for the Journal and for the clean-up
        # (src/text_context.py: its name, identifier and kind, plus the
        # window's title for a browser). Kept with this press's id: the next
        # press must not rename this dictation's app, and neither must
        # whatever is in front when processing ends.
        try:
            self._press_context = (self._current_press_id, _text_context.frontmost_app())
        except Exception:
            self._press_context = (self._current_press_id, _text_context.UNKNOWN)
        _log_to_file("Recording started")
        self._recording_session += 1
        # Track recording start time for duration checks
        import time
        self._recording_start_time = time.time()
        press_id = self._current_press_id
        # What the person sees, and the longest take, come BEFORE anything that
        # touches the microphone. Both used to follow ``audio.start()``, and
        # when macOS's audio system stopped answering that call never returned:
        # no pill, the app looking idle while it listened, and takes that ran
        # for 670 s and 1,760 s with nothing to stop them. The pill is the
        # app's own state; it must never depend on the recorder.
        notify_js_status("listening")
        _set_tray_state(_tray_state.RECORDING)
        # And not the other way round either: the pill is shown on a thread of
        # its own, because a stalled overlay (its pipe full, or a restart of
        # its process) takes seconds to answer, and the first words of the take
        # are lost for each of them if the recorder waits for it.
        try:
            threading.Thread(target=self._show_recording_pill, args=(press_id,), daemon=True,
                             name="RecordingPill").start()
        except RuntimeError:
            self._show_recording_pill(press_id)
        self._arm_take_timer()
        if not self._start_audio(press_id):
            return
        # The take goes to disk while it records, a piece every couple of
        # seconds, so a crash loses none of it (src/take_spool.py).
        self._start_take_spool(press_id)
        # A long one goes for text in parts while it records, so the wait at
        # the end stays short (src/transcribe_parts.py).
        self._start_take_parts(press_id)
        # The check on this take's microphone (src/mic_supervisor.py), and a
        # look at the lid, off this thread.
        mic = getattr(self, "_mic", None)
        if mic is not None:
            mic.take_started(press_id)
        # Not for a take the key has already ended while the recorder started
        # (a tap): its pill is the working one by now.
        with self._processing_lock:
            still_recording = self.is_recording and self._current_press_id == press_id
        if not still_recording:
            return
        # The start cue, now that the microphone is live (src/sounds.py).
        self._play_cue(_sound_cues.START)
        # Start VU level feed thread
        threading.Thread(target=self._level_loop, daemon=True, name="LevelLoop").start()

    def _show_recording_pill(self, press_id):
        """Show the recording pill for press ``press_id``, unless that take is
        already over (the key came up, or the recorder failed): the pill then
        belongs to the dictation or to nobody. Under ``_pill_lock``, which
        ``_abort_press`` takes to hide it, so a late show can never follow a
        hide and leave a pill with no take behind it."""
        with self._pill_lock:
            with self._processing_lock:
                current = self.is_recording and self._current_press_id == press_id
            if not current:
                return
            try:
                self.overlay.show()
            except Exception as e:
                _log_to_file(f"[overlay] show failed: {type(e).__name__}: {e}")

    def _start_audio(self, press_id) -> bool:
        """Start the recorder, bounded. True when it is recording.

        The recorder bounds each call it makes into PortAudio and CoreAudio
        (src/audio.py), but the press must not be held by anything it does not
        control either: this waits WEDGE_DEADLINE_S at most
        (src/pipeline_watchdog.py), through the same bounded call every other
        step of a dictation uses. A recorder that raises, or does not answer,
        undoes the press (``_abort_press``); one that does not answer is a
        wedge and goes to the recovery (src/wedge_recovery.py), and if it
        comes back late, the take it started is ended again so nothing is
        recording that nobody is listening to."""
        run = _pw.DictationRun(press_id)
        result = run.call(self.audio.start, stage=_pw.PREPARING, deadline=_pw.WEDGE_DEADLINE_S)
        if result.ok:
            # The take's own session, so its stop can never take a newer
            # take's audio, and a newer take can never wipe this one's.
            if isinstance(result.value, int) and not isinstance(result.value, bool):
                try:
                    with self._spool_lock:
                        self._take_sessions[press_id] = result.value
                except Exception:
                    pass
            return True
        if result.status == _pw.DEADLINE:
            _log_to_file(f"[pipeline] starting the recording took over {_pw.WEDGE_DEADLINE_S:.0f}s")
            if result.late is not None:
                result.late.when_done(lambda value, error: self._discard_late_start(press_id))
            threading.Thread(target=self._on_audio_wedge, args=("starting the recording",),
                             daemon=True, name="AudioWedge").start()
        else:
            _log_to_file(f"[pipeline] the recording did not start ({type(result.error).__name__})")
            # A wedge has already been told to the recovery, by the recorder, which
            # says what is happening itself; any other failure is a microphone
            # that could not be opened.
            if not isinstance(result.error, AudioWedged):
                threading.Thread(target=self._show_no_audio_toast, daemon=True,
                                 name="NoAudioToast").start()
        self._abort_press(press_id)
        return False

    def _abort_press(self, press_id):
        """A press whose recorder did not start: no take, no pill, no status
        left behind, and the hotkey's own idea of the take put back (hands-free
        on would otherwise outlive a take that never began). Only if this press
        is still the take: a key that came up meanwhile has started its own
        processing, which ends the pill itself."""
        with self._processing_lock:
            mine = self.is_recording and self._current_press_id == press_id
            if mine:
                self.is_recording = False
        if not mine:
            return
        timer = getattr(self, "_take_timer", None)
        if timer is not None:
            timer.cancel()
        with self._pill_lock:
            try:
                self.overlay.hide()
            except Exception as e:
                _log_to_file(f"[overlay] hide failed: {type(e).__name__}: {e}")
        notify_js_status("error")
        _set_tray_state(_tray_state.IDLE)
        listener = getattr(self, "hotkey_listener", None)
        if listener is not None and hasattr(listener, "reset_state"):
            try:
                listener.reset_state()
            except Exception:
                pass

    def _discard_late_start(self, press_id):
        """``audio.start()`` returned after the press was given up on: end the
        take it began. Not if a newer press has begun its own (the recorder
        itself ignores a start that a newer one has superseded)."""
        with self._processing_lock:
            newer = self.is_recording or self._current_press_id != press_id
        if newer:
            return
        try:
            self.audio.stop()
        except Exception as e:
            _log_to_file(f"[pipeline] a late start was not ended ({type(e).__name__})")

    # ── The take on disk while it records (src/take_spool.py) ─────────────

    def _start_take_spool(self, press_id):
        """Keep take ``press_id`` on disk while it records, a piece every
        couple of seconds, so a crash, a power cut or a force quit in the
        middle of it loses none of it: the next start brings it back as a Not
        sent card (_recover_spooled_takes). Only with Recent recordings on
        (Settings, Privacy and data); off, nothing is written. Only while this
        press is still the take being recorded: a key that came up while the
        recorder started has begun its processing, which removes the spool, so
        none may be made after that. Never raises: a take that cannot be
        spooled records as it always did."""
        try:
            reader = getattr(self.audio, "take_chunks", None)
            if reader is None or not _recent_audio.enabled(self._read_settings()):
                return None
            ctx = self._press_target(press_id)
            spool = _take_spool.TakeSpool(
                DATA_DIR, reader,
                sample_rate=int(getattr(self.audio, "sample_rate", 16000) or 16000),
                channels=int(getattr(self.audio, "channels", 1) or 1),
                info={"app": ctx.name, "app_bundle": ctx.bundle_id, "category": ctx.category},
                interval=_take_spool.SEGMENT_S, log=_log_to_file)
            with self._processing_lock:
                current = self.is_recording and self._current_press_id == press_id
                if current:
                    with self._spool_lock:
                        self._take_spools[press_id] = spool
            if not current:
                return None
            spool.start()
            return spool
        except Exception as e:
            _log_to_file(f"[spool] not started ({type(e).__name__})")
            return None

    def _take_spool_for(self, press_id):
        """The spool of take ``press_id``, or None. Never raises."""
        try:
            with self._spool_lock:
                return self._take_spools.get(press_id)
        except Exception:
            return None

    def _discard_take_spool(self, press_id):
        """Take ``press_id`` no longer needs its copy on disk: its words are on
        their way (the kept recording and the take marker have it), it was
        kept as Not sent, or it was thrown away. Never raises."""
        try:
            with self._spool_lock:
                spool = self._take_spools.pop(press_id, None)
            if spool is not None:
                spool.discard()
        except Exception as e:
            _log_to_file(f"[spool] not removed ({type(e).__name__})")

    # ── A long take in parts while it records (src/transcribe_parts.py) ───

    def _start_take_parts(self, press_id):
        """Send take ``press_id`` for text in parts while it records, once it
        is long enough to have any (src/transcribe_parts.py), so the wait at
        the end stays near a short take's. Only through a provider with a key
        (WhisperTranscriber.parts_allowed); only while this press is still the
        take being recorded. Never raises: a take with no parts is sent whole
        at the end, as it always was."""
        try:
            reader = getattr(self.audio, "take_chunks", None)
            allowed = getattr(self.transcriber, "parts_allowed", None)
            if reader is None or allowed is None or not allowed():
                return None
            session = _transcribe_parts.PartsSession(
                reader, self.transcriber.piece_hearer(), _speech_seconds,
                sample_rate=int(getattr(self.audio, "sample_rate", 16000) or 16000),
                log=_log_to_file, interval=_transcribe_parts.READ_EVERY_S)
            with self._processing_lock:
                current = self.is_recording and self._current_press_id == press_id
                if current:
                    with self._spool_lock:
                        self._take_parts[press_id] = session
            if not current:
                return None
            session.start()
            return session
        except Exception as e:
            _log_to_file(f"[parts] not started ({type(e).__name__})")
            return None

    def _take_parts_for(self, press_id):
        """The parts session of take ``press_id``, or None. Never raises."""
        try:
            with self._spool_lock:
                return self._take_parts.get(press_id)
        except Exception:
            return None

    def _drop_take_parts(self, press_id):
        """Take ``press_id`` is over: no more parts are cut or sent for it.
        Never raises."""
        try:
            with self._spool_lock:
                session = self._take_parts.pop(press_id, None)
            if session is not None:
                session.cancel()
        except Exception as e:
            _log_to_file(f"[parts] not stopped ({type(e).__name__})")

    def _delete_spooled_takes(self) -> int:
        """Settings' "Delete them now" for recent recordings: the takes on
        disk go too, a take still being recorded included (it records on,
        only no longer to disk). Returns how many went. Never raises."""
        try:
            return _take_spool.delete_all(DATA_DIR)
        except Exception as e:
            _log_to_file(f"[spool] delete failed ({type(e).__name__})")
            return 0

    def _arm_take_timer(self):
        """The longest take's own timer (src/take_limit.py TakeTimer), started
        at the press: the minute's warning and the stop, from a thread that asks
        nothing of the recorder, the pill or the microphone. It ends with the
        take (the key coming up, or a newer take)."""
        previous = getattr(self, "_take_timer", None)
        if previous is not None:
            previous.cancel()
        session = self._recording_session
        self._take_timer = _take_limit.TakeTimer(
            self._take_watch(), on_warn=self._warn_take_limit, on_stop=self._stop_at_take_limit,
            is_current=lambda: bool(self.is_recording) and self._recording_session == session)

    # ── The audio system stops answering (src/audio_guard.py, src/wedge_recovery.py) ──

    def _on_audio_wedge(self, op):
        """A call into PortAudio or CoreAudio did not come back (``op`` names
        it): the recorder's own report, the device monitor's, or a start or a
        stop that is still not done after WEDGE_DEADLINE_S. Nothing in the
        process can free that, so this hands it to the recovery, which acts
        once whoever tells it. Never raises, and is run off every thread that
        must not wait."""
        recovery = getattr(self, "_wedge_recovery", None)
        if recovery is None:
            return
        try:
            recovery.handle(op)
        except Exception as e:
            _log_to_file(f"[wedge] recovery failed ({type(e).__name__})")

    def _make_wedge_recovery(self):
        """The recovery, with what it needs from this app as late-bound
        functions: whether a take is being recorded or a dictation is being
        turned into text, the recorder's buffer (read without touching the
        stream), where to keep a recording, and how to say what is happening."""
        return _wedge_recovery.WedgeRecovery(
            platform="darwin" if _platform.system() == "Darwin" else "win32",
            frozen=bool(getattr(sys, "frozen", False)),
            executable=sys.executable,
            state_path=DATA_DIR / _wedge_recovery.FILE,
            take_in_progress=lambda: bool(self.is_recording) or bool(getattr(self.audio, "is_recording", False)),
            busy=lambda: bool(self._watchdog.active()),
            salvage=lambda: self.audio.salvage_wav(),
            keep=self._keep_wedged_take,
            show=self._show_wedge_message,
            still_stuck=lambda: bool(self.audio.is_stuck()),
            on_cleared=self._clear_audio_wedge,
            mic_alive=lambda: bool(self.audio.is_delivering()),
            log=_log_to_file,
        )

    def _clear_audio_wedge(self):
        """The wedge was a call that was only slow, and it came back: forget it,
        in the recorder and in the guard, so the next one is a new wedge."""
        try:
            self.audio.clear_wedge()
        except Exception as e:
            _log_to_file(f"[wedge] could not be cleared ({type(e).__name__})")
        _audio_guard.forget_report()

    def _keep_wedged_take(self, wav) -> bool:
        """The take that was being recorded when the audio system stopped
        answering, kept as Not sent, so the dictation is sent for text by itself
        when Waffler is back. True when it is kept, or when there was nothing in
        it to keep (no speech: the same rule as a recording that was slow to
        stop). Its words are never in the log."""
        try:
            speech = _speech_seconds(wav)
        except Exception:
            speech = _MIN_TAP_SPEECH_S     # can't tell: keep it rather than lose it
        if speech < _MIN_TAP_SPEECH_S:
            _log_to_file("[wedge] the recording in progress has no speech in it; not kept")
            self._discard_take_spool(self._current_press_id)
            return True
        kept = bool(self._handle_failed_transcription(wav, _unsent.REASON_STUCK, toast=False))
        if kept:
            # Kept as Not sent: the copy on disk would bring it back twice.
            self._discard_take_spool(self._current_press_id)
        return kept

    def _show_wedge_message(self, heading, body):
        """The message that Waffler is restarting itself (or that it is stuck),
        through the notifier like every other. It stays up long enough to be read
        if Waffler cannot restart itself."""
        if self._toast_allowed("audio_wedged"):
            self.overlay.show_toast(style="warn", heading=heading, body=body, timeout=12,
                                    reposition=True)

    def on_hotkey_release(self):
        """In toggle mode this fires on hotkey-up but is also called on second press."""
        # Atomic check+flip so only the FIRST of two racing release events
        # (overlay ■ click + hotkey-up, or the auto-stop at the longest take racing a
        # manual release) wins and spawns _process — otherwise both fire and
        # produce a double transcription + double paste. The generation id was
        # assigned on press, so we reuse it here.
        with self._processing_lock:
            if not self.is_recording:
                return
            self.is_recording = False
            current_id = self._current_press_id
        # In flight from now: a newer take's words wait for this one's
        # (src/paste_order.py).
        self._turns().begin(current_id)
        _log_to_file("Recording stopped, processing")
        self._is_paused = False
        # Start processing FIRST. Overlay writes go to the overlay child's
        # stdin, and if that child is alive but has stopped reading, the pipe
        # fills and the write blocks. Touching the overlay before this line
        # meant a wedged overlay stopped the audio ever being snapshotted,
        # losing a recording the user had already finished speaking. Nothing
        # about keeping the user's words should depend on the UI being
        # responsive.
        #
        # The pill is no longer hidden here: _process's watchdog run turns it
        # into the working pill (elapsed time and an X) straight away, and
        # ends it with a tick or a message. Hiding it here, then drawing the
        # progress on the hidden pill, is why nothing showed that Waffler was
        # working. It is only hidden if processing cannot start at all.
        try:
            threading.Thread(target=lambda: self._process(current_id), daemon=True,
                             name=f"Process-{current_id}").start()
        except RuntimeError as e:
            # "can't start new thread": the process is out of threads. Keep
            # the recording as Not sent rather than lose it, and let the next
            # take's words go in without waiting for this one's
            # (src/paste_order.py).
            _log_to_file(f"Could not start processing the recording: {e}")
            self._turns().settle(current_id)
            self._drop_take_parts(current_id)
            try:
                self.overlay.hide()
            except Exception as e2:
                _log_to_file(f"[overlay] hide failed: {type(e2).__name__}: {e2}")
            try:
                _audio = self.audio.stop()
                if _audio and self._handle_failed_transcription(_audio, "error"):
                    # Kept as Not sent: its copy on disk would come back as a second card.
                    self._discard_take_spool(current_id)
            except Exception as e3:
                _log_to_file(f"Could not keep the recording either: {e3}")
            notify_js_status("error")

    def toggle_pause(self):
        """Toggle pause state during recording."""
        if not self.is_recording:
            return
        self._is_paused = not self._is_paused
        self.audio.toggle_pause()
        
        # Update overlay state
        if self._is_paused:
            self.overlay.update_state("paused")
            notify_js_status("paused")
            _log_to_file("Recording paused")
        else:
            self.overlay.update_state("recording")
            notify_js_status("listening")
            _log_to_file("Recording resumed")

    def _take_watch(self):
        """The length check for the recording that has just begun
        (src/take_limit.py): the minute's warning and the stop. Its own method
        so a test can give it a clock."""
        return _take_limit.TakeWatch(self._recording_start_time or time.time())

    def _level_loop(self):
        """Feed live audio level to the overlay at ~30fps while recording, and
        watch the microphone (src/mic_supervisor.py). It ends when the
        recording does, or when a newer recording has begun, which has a loop
        of its own. The length of the take is not checked here: this loop is
        started only once the recorder has begun, and the limit has to hold
        when it never does (``_arm_take_timer``, src/take_limit.py)."""
        import time as _time
        session = self._recording_session
        press = self._current_press_id
        mic = getattr(self, "_mic", None)
        # A take whose key-up never came, or that hears nothing for long, is
        # stopped (src/take_guard.py).
        guard = self._new_take_guard()
        # A take longer than the providers' kept connection connects again
        # now and then (src/provider_link.py).
        next_warm = _time.monotonic() + _provider_link.WARM_EVERY_S
        while self.is_recording and self._recording_session == session:
            lvl = self.audio.get_level()
            try:
                self.overlay.update_level(lvl)
            except Exception:
                pass

            # The microphone: silence for 5 s opens the stream again, 15 s says
            # so, and a microphone that left ends the take (src/mic_watch.py).
            if mic is not None and mic.tick(press) == _mic_supervisor.LOST:
                break

            if _time.monotonic() >= next_warm:
                next_warm += _provider_link.WARM_EVERY_S
                self._warm_connections()

            if guard is not None:
                try:
                    # A paused take is quiet on purpose: not silence.
                    verdict = guard.tick(1.0 if self._is_paused else lvl)
                except Exception:
                    verdict = _take_guard.NOTHING
                if verdict != _take_guard.NOTHING:
                    self._end_runaway_take(press, session, verdict, guard)
                    break

            _time.sleep(0.033)  # ~30 fps

    def _warm_connections(self):
        """Connect to the speech and the clean-up provider now, each on a
        thread of its own, so their requests leave the moment the key comes
        up instead of first opening a connection (src/provider_link.py; round
        two of the dictation audit). Not the clean-up when it is off, nor
        when Waffler Plus does both. Never raises, never waits."""
        transcriber = getattr(self, "transcriber", None)
        styler = getattr(self, "styler", None)

        def speech():
            try:
                transcriber.warm_connection()
            except Exception:
                pass

        def cleanup():
            try:
                plus = getattr(transcriber, "_plus_would_take_it", None)
                if plus is not None and plus():
                    return
                if _style_layer.cleanup_is_off(self._read_settings()):
                    return
                styler.warm_connection()
            except Exception:
                pass

        for target, who in ((speech, transcriber), (cleanup, styler)):
            if who is None or not hasattr(who, "warm_connection"):
                continue
            try:
                threading.Thread(target=target, daemon=True, name="WarmConnection").start()
            except RuntimeError:
                pass

    def _new_take_guard(self):
        """The watch over the take that has just begun (src/take_guard.py):
        the hotkey's physical state, read from the listener, and whether the
        take is locked on. None when it cannot be made (the take then runs
        as it always did). Never raises."""
        try:
            listener = getattr(self, "hotkey_listener", None)
            key_down = getattr(listener, "key_is_down", None)
            locked = getattr(listener, "is_hands_free", None)
            return _take_guard.TakeGuard(
                key_down=key_down,
                hands_free=(lambda: bool(locked())) if locked is not None else None)
        except Exception as e:
            _log_to_file(f"[guard] not started ({type(e).__name__})")
            return None

    def _end_runaway_take(self, press, session, verdict, guard):
        """The guard says take ``press`` is running on: its key-up was missed
        (``KEY_UP``: it ends as a release and its words are pasted, about
        half a second late), or it has heard nothing for long (``SILENCE``:
        it ends, and its words go on the clipboard and into the Journal, not
        typed: nobody is waiting for them). The listener is told the take is
        over (and, unless the key reads as held, that the key is up), so the
        next press starts a new take. Only while ``press`` is still the take
        being recorded. Never raises."""
        try:
            with self._processing_lock:
                current = (self.is_recording and self._current_press_id == press
                           and self._recording_session == session)
                if current and verdict == _take_guard.SILENCE:
                    self._stop_reasons[press] = verdict
            if not current:
                return
            if verdict == _take_guard.KEY_UP:
                _log_to_file(f"[guard] the hotkey has been up {_take_guard.KEY_UP_S:.1f}s and its "
                             f"key-up was missed: the take ends as if it had come")
            else:
                _log_to_file(f"[guard] {guard.silent_for():.0f}s with no voice "
                             f"({'hands-free' if guard.silence_limit() == _take_guard.HANDS_FREE_SILENCE_S else 'held'}): "
                             f"the take is stopped, its words kept, nothing typed")
            listener = getattr(self, "hotkey_listener", None)
            missed = getattr(listener, "release_was_missed", None)
            if missed is not None:
                try:
                    missed(key_up=not guard.key_verified_held)
                except Exception as e:
                    _log_to_file(f"[guard] the listener was not told ({type(e).__name__})")
            self.on_hotkey_release()
        except Exception as e:
            _log_to_file(f"[guard] the take was not stopped ({type(e).__name__})")

    def _warn_take_limit(self):
        """One minute left: say so once, through the notifier. On a thread of
        its own, so the level feed does not wait on the overlay."""
        _log_to_file(f"Recording has one minute left of {_take_limit.minutes()} minutes")
        try:
            if not self._toast_allowed("long_recording"):
                return
            heading, body = _user_messages.take_limit_warning()
            threading.Thread(target=self._show_toast_safe, args=("warn", heading, body),
                             kwargs={"timeout": 6}, daemon=True, name="TakeLimitWarning").start()
        except Exception as e:
            _log_to_file(f"Warning toast failed: {type(e).__name__}")

    def _stop_at_take_limit(self):
        """The longest take is reached: stop it and turn what was said into
        text, exactly as if the key had been let go, so nothing is lost. The
        hotkey's own idea of the take (hands-free on) is put back too, as the
        pill's stop does, so the next press starts a new one."""
        _log_to_file(f"Recording auto-stopped at {_take_limit.minutes()} minutes (the longest take)")
        try:
            if self._toast_allowed("recording_limit"):
                heading, body = _user_messages.take_limit_stopped(_take_limit.minutes())
                threading.Thread(target=self._show_toast_safe, args=("warn", heading, body),
                                 daemon=True, name="TakeLimitStopped").start()
        except Exception as e:
            _log_to_file(f"Stop toast failed: {type(e).__name__}")
        # Trigger stop via hotkey release
        self.on_hotkey_release()
        listener = getattr(self, "hotkey_listener", None)
        if listener is not None and hasattr(listener, "reset_state"):
            try:
                listener.reset_state()
            except Exception:
                pass

    def _say_stopped_listening(self):
        """Waffler stopped a take itself after a long silence and nothing was
        said in it (src/take_guard.py): say so, without blaming the
        microphone. On a thread of its own. Never raises."""
        def say():
            try:
                if self._toast_allowed("stopped_listening"):
                    platform = "darwin" if _platform.system() == "Darwin" else "win32"
                    heading, body = _user_messages.stopped_listening_message(platform)
                    self.overlay.show_toast(style="info", heading=heading, body=body)
            except Exception as e:
                _log_to_file(f"[guard] message not shown ({type(e).__name__})")
        try:
            threading.Thread(target=say, daemon=True, name="StoppedListening").start()
        except RuntimeError:
            pass

    def _show_no_audio_toast(self):
        """Show 'We couldn't hear you' toast on the overlay.

        v3.14.69 — previously this called self.overlay.show() before show_toast,
        which set _visible=True in the overlay subprocess. The toast's own
        _show_toast then orderOut'd the pill (to make room), but when the user
        dismissed the toast, _hide_toast saw _visible=True and orderFront'd the
        pill BACK — so the waffle visibly reappeared with no Fn press. Removed
        the spurious show()/hide() pair; show_toast handles subprocess-alive on
        its own, and the toast positions itself from the last-recording's
        _waffle_x/_waffle_y, which is exactly the screen the user just spoke
        on. The pill semantically does not belong in this code path: the
        recording is already over.
        """
        try:
            # Windows' own switch is off: that is why, and there is a button
            # for it, so it is said even after the message during the take.
            if _mac_perms.windows_mic_blocked():
                if self._toast_allowed("no_audio"):
                    heading, body = _user_messages.PERMISSION_MESSAGES["microphone_windows"]
                    self.overlay.show_toast(
                        style="error", heading=heading, body=body,
                        buttons=[{"label": "Open Settings", "action": "open_mic_settings", "kind": "primary"},
                                 {"label": "Dismiss", "action": "dismiss", "kind": "secondary"}])
                return
            # Already told, during the take itself, that the microphone could
            # not be heard (src/mic_supervisor.py): once is enough.
            mic = getattr(self, "_mic", None)
            if mic is not None and mic.told_cant_hear(self._current_press_id):
                return
            if not self._toast_allowed("no_audio"):
                return
            # "Didn't hear you", with one button for the microphone. It has a
            # button, so it stays until that or its cross is used; the next
            # press of the hotkey takes it down as well.
            self.overlay.show_toast(
                style="error",
                heading="We couldn't hear you",
                body="Check your mic is connected and not muted.",
            )
        except Exception as e:
            _log_to_file(f"[overlay] no-audio toast failed: {e}")

    def _process(self, processing_id: int):
        """Process audio: transcribe, style, copy to clipboard, paste.

        Every blocking step runs through this dictation's watchdog run
        (src/pipeline_watchdog.py): a hung provider, a hung paste or an
        exception on a worker thread ends in a tick or a plain message, never
        in a pill that sits on "Processing". The working pill's X can stop it
        at any point before the paste; Esc can while the "still working"
        offer is on screen, and then the recording or words are kept."""

        # One watchdog run per dictation. It shows the working pill at once
        # and is ended in the finally below with how the dictation ended.
        run = self._watchdog.begin(processing_id)
        _outcome = _pw.NOTHING
        # In flight until its words are typed, kept or found to be none
        # (src/paste_order.py); the finally settles it, or the thread that
        # types it later does.
        self._turns().begin(processing_id)
        # Stopped by Waffler itself after a long silence (src/take_guard.py)?
        # Then its words are kept, not typed.
        with self._processing_lock:
            _reasons = getattr(self, "_stop_reasons", None)
            _stopped_for_silence = bool(_reasons) and \
                _reasons.pop(processing_id, None) == _take_guard.SILENCE
        _turn_handed_on = False    # its words wait for a newer take's recording to end
        _turn_worker = False       # ...and the thread that types them has started
        # Where this dictation's time goes, from the key coming up: one line
        # in app.log at the end, numbers only (pipeline_watchdog.StageClock).
        _clock = _pw.StageClock()

        # These two were previously one predicate, which is what discarded
        # finished work: pressing the hotkey again while the previous dictation
        # was still processing looked identical to the user cancelling it, so
        # the completed transcript was thrown away without ever being saved.
        # They mean different things and now have different consequences (see
        # src/pipeline_policy.py).
        def _is_superseded():
            """A NEWER recording has started. This generation must not paste,
            because the newer one owns the focus and the clipboard, but what it
            produced is still the user's words."""
            with self._processing_lock:
                return processing_id != self._processing_id

        def _is_cancelled_explicitly():
            """The user cancelled THIS generation (the overlay's X or Cancel)."""
            with self._processing_lock:
                if processing_id != self._processing_id:
                    return False
                return self._processing_cancelled.is_set()

        # This take's own session in the recorder (_start_audio), when it has
        # one: its stop then returns this take's audio even after a newer take
        # has begun (src/audio.py stop(session=...)).
        try:
            with self._spool_lock:
                _session = self._take_sessions.pop(processing_id, None)
        except Exception:
            _session = None

        def _is_cancelled():
            """Abort-early predicate for the stages BEFORE a result exists: a
            cancel, or a run the watchdog gave up on (its recording has been
            kept as Not sent). A newer take is no reason to stop: this take's
            audio is the person's words, and it goes in, in its turn
            (src/paste_order.py). Round two of the dictation audit: a press for
            the next take before this one had been stopped threw it away. Only
            a recorder that cannot stop this take alone (no session) still
            makes a newer take stop it before its stop, which would otherwise
            take the newer take's audio."""
            if _is_superseded() and _session is None and not _stopped_already:
                return True
            return _is_cancelled_explicitly() or run.abandoned

        # Snapshot the paste target NOW. self._prev_window is overwritten by
        # the next press, so reading it later could send this dictation's paste
        # into the window the user opened for the following one. The window in
        # front as the take ended comes first (Windows: the paste brings it
        # forward again): with hands-free the take may have started in another
        # window, and the words go where the person stopped it, as on a Mac.
        _target_window = self._release_window() or self._prev_window
        # The app that was in front when this press began (for the Journal
        # and the clean-up), and the name of this take's kept recording once
        # there is one.
        _target_ctx = self._press_target(processing_id)
        _target_app = _target_ctx.name
        run.app_context = _target_ctx
        # The app in front as the take ended: the one the words are for (with
        # hands-free the person may start anywhere and click into the right
        # box before stopping). If another one is in front when the words are
        # ready, nothing is typed into it (see _moved_on).
        _release_ctx = self._front_app_now()
        _ring_name = ""
        # Set once the styled text is on the clipboard (not after a paste
        # that put the user's own clipboard back). After that point the error
        # handler must not "salvage" the raw transcript over it.
        _clipboard_written = False
        _pasted = False    # set when the words went into the user's app
        transcript = None  # for the error handler, whatever fails first
        styled = None
        _history_written = False   # this dictation is in the Journal
        _spool_waits = False       # the copy on disk waits for a slow stop
        _stopped_already = False   # this take's audio has been taken from the recorder
        try:
            # Calculate recording duration for error suppression
            import time
            recording_duration = time.time() - self._recording_start_time if self._recording_start_time else 0
            _log_to_file(f"Recording duration: {recording_duration:.2f}s")

            # Early abort if already cancelled. (Every exit from here on hands
            # its outcome to the watchdog in the finally below, which sets the
            # window's status and ends the pill, but only while this dictation
            # still owns them. The old per-exit notify_js_status("idle") calls
            # also fired for a superseded dictation and reset the NEXT
            # recording's "Recording" label.)
            if _is_cancelled():
                _log_to_file(f"Processing {processing_id} aborted: cancelled before start")
                _outcome = _pw.CANCELLED if _is_cancelled_explicitly() else _pw.NOTHING
                return

            # v3.14.36 — silently discard very short taps (< 0.5 s).
            # Two failure modes this prevents:
            #   1. Spam-Fn → 20 "We couldn't hear you" toasts stacking up
            #   2. Spam-Fn → 20 transcription API calls → rate limit hit
            #      almost immediately on Groq free tier (20 req/min)
            # 0.5 s is comfortably below any deliberate dictation but well
            # above the typical Fn-mistap duration. We still drain the
            # audio buffer (otherwise the next press would start with
            # stale samples) and ping the JS status back to idle, but
            # everything downstream — stop_audio's RMS check, toast,
            # transcription, styling, history — is skipped entirely.
            #
            # Note: the previous byte-count check (< 0.3 s) at this site
            # was *dead code*: the 500 ms pre-roll buffer guarantees every
            # recording has > 0.3 s of bytes regardless of physical
            # press duration. The duration field is what actually tracks
            # press-to-release time, so the check moves up here.
            transcript = None  # init for error handler
            _log_to_file("[pipeline] stopping audio capture...")
            # Bounded: stop() waits on the recorder's stream lock, which a
            # stream rebuild on a dead device could hold indefinitely.
            _stop_deadline = min(_pw.PREPARE_DEADLINE_S, _pw.WEDGE_DEADLINE_S)
            _stopped = run.call(self.audio.stop, stage=_pw.PREPARING,
                                deadline=_stop_deadline,
                                **({"session": _session} if _session is not None else {}))
            if _stopped.status == _pw.CANCEL:
                _log_to_file(f"Processing {processing_id} cancelled while stopping the recording")
                _outcome = _pw.CANCELLED
                return
            if _stopped.status == _pw.DEADLINE and _stopped.late is not None:
                # The recording is finished; only stop() is still waiting for
                # the recorder (a device being rebuilt can hold its lock).
                # Before the deadline existed the dictation waited for it and
                # went through, so its bytes are not thrown away now: when
                # stop() returns they are kept as Not sent and sent from there.
                _log_to_file(f"[pipeline] stopping the recording took over "
                             f"{_stop_deadline:.0f}s; it will be kept if it finishes")
                # Its copy on disk stays until then (src/take_spool.py).
                _spool_waits = True
                _stopped.late.when_done(
                    lambda value, error, _pid=processing_id: self._keep_late_recording(
                        value, error, press_id=_pid))
                # A recorder that has not stopped in this long is stuck inside
                # CoreAudio (its own calls are bounded well below it): the
                # recovery keeps what is in its buffer and restarts Waffler.
                threading.Thread(target=self._on_audio_wedge, args=("stopping the recording",),
                                 daemon=True, name="AudioWedge").start()
                try:
                    if self._toast_allowed("mic_slow_to_stop"):
                        self.overlay.show_toast(
                            style="warn", heading="Your mic was slow to stop",
                            body="Nothing was pasted. If the recording comes through, "
                                 "Waffler keeps it in the Journal and sends it from there.")
                except Exception:
                    pass
                _outcome = _pw.ERROR
                return
            if not _stopped.ok:
                raise RuntimeError(
                    f"stopping the recording did not finish ({_stopped.status}"
                    f"{': ' + repr(_stopped.error) if _stopped.error else ''})")
            audio_bytes = _stopped.value
            _stopped_already = True
            run.audio_bytes = audio_bytes or None
            run.set_audio_seconds(len(audio_bytes or b"") / 32000.0)
            _clock.mark("stop")
            # The stop cue, now the recording is safely captured: sounding
            # earlier would put it in the recording. Not if a newer press has
            # started recording (its audio is not ours to silence).
            if not _is_superseded() and not self.is_recording:
                self._play_cue(_sound_cues.STOP)

            # Accidental-tap guard. This used to discard ANY press under 500 ms
            # on press duration alone, before looking at the audio at all, so a
            # deliberate short answer ("Yes", "No", a date, a number) was
            # deleted outright: no transcription, no history, no toast, not
            # even debug audio. A brush of the hotkey and a real one-word
            # dictation are only distinguishable by what was actually captured,
            # so the decision now rests on measured speech.
            if recording_duration < 0.5:
                try:
                    _tap_speech = _speech_seconds(audio_bytes) if audio_bytes else 0.0
                except Exception:
                    _tap_speech = 0.0
                if _tap_speech < _MIN_TAP_SPEECH_S:
                    _log_to_file(
                        f"Short press ({recording_duration:.2f}s) with "
                        f"{_tap_speech:.2f}s of speech — discarding as accidental tap"
                    )
                    # Say what to do, once in a while (src/hold_hint.py).
                    self._maybe_hold_hint(processing_id, recording_duration)
                    return
                _log_to_file(
                    f"Short press ({recording_duration:.2f}s) but {_tap_speech:.2f}s "
                    f"of real speech — transcribing it rather than discarding"
                )
            _log_to_file(f"[pipeline] audio captured: {len(audio_bytes) if audio_bytes else 0} bytes")
            # Keep the last few recordings on disk (LOCAL ONLY — same privacy
            # class as history.json; never leaves the machine, excluded from
            # the Download Logs bundle). Exists because "the transcript is
            # missing half my speech" reports are undiagnosable without the
            # audio: v3.14.78 proved this once, then the capability was
            # removed and the next incident (2026-07-29: 57s of speech -> 18
            # words) was guesswork again. Date-stamped names + mtime pruning
            # fix v3.14.78's rotation bug (HHMMSS-only names sorted wrongly
            # across days and deleted the newest files).
            # 3.15: said in Settings, Privacy and data, with a switch to stop
            # keeping them (keep_recent_audio) and "Delete now" (src/recent_audio.py).
            try:
                if audio_bytes:
                    _stored = {}
                    _sf = DATA_DIR / "settings.json"
                    try:
                        if _sf.exists():
                            _stored = json.loads(_sf.read_text(encoding="utf-8-sig"))
                    except Exception:
                        pass
                    _kept = _recent_audio.keep(DATA_DIR, audio_bytes, _stored)
                    if _kept is not None:
                        _ring_name = _kept.name
                        run.audio_name = _ring_name
                        # Marked as being turned into text: if Waffler stops
                        # before the dictation ends, the next start brings
                        # it back as a card (src/take_marker.py). The copy
                        # written while it recorded (src/take_spool.py, made
                        # durable piece by piece) stays until the dictation
                        # ends, and the mark names it, so the next start
                        # brings the take back once, from the fuller copy.
                        _spool = self._take_spool_for(processing_id)
                        _take_marker.note_safely(DATA_DIR, _ring_name, _log_to_file,
                                                 spool=_spool.take_id if _spool else "")
            except Exception as _e:
                _log_to_file(f"[pipeline] debug-audio save failed: {_e}")
            if not audio_bytes:
                _log_to_file("No audio bytes captured")
                # Only show error toast if recording was held for > 1 second
                if recording_duration >= 1.0:
                    threading.Thread(target=self._show_no_audio_toast, daemon=True).start()
                return

            # Check if audio is effectively silent.
            # Windowed peak-RMS: if ANY short window passes, proceed.
            # 0.25 s windows (was 1.0 s) stop a 0.5 s "hello" from being
            # diluted by surrounding silence to below threshold.
            # RMS threshold 12 (was 30) matches quieter mics / soft speech
            # without letting genuine room tone through — room tone
            # typically sits around 3-8 on a well-gained mic.
            try:
                import numpy as np
                audio_arr = np.frombuffer(audio_bytes[44:], dtype=np.int16).astype(np.float32)
                samples_per_window = 4000  # 0.25 s at 16 kHz
                min_rms = 12.0
                is_silent = True
                for i in range(0, len(audio_arr), samples_per_window):
                    window = audio_arr[i:i + samples_per_window]
                    if len(window) < 400:  # skip a tiny trailing chunk (< 25 ms)
                        break
                    wrms = float(np.sqrt(np.mean(window ** 2)))
                    if wrms >= min_rms:
                        is_silent = False
                        break
                if is_silent:
                    overall_rms = float(np.sqrt(np.mean(audio_arr ** 2)))
                    _log_to_file(f"Audio too quiet (overall RMS={overall_rms:.0f}, no 250ms window >= {min_rms})")
                    # DEAD-STREAM DETECTION: a real mic in a silent room always
                    # has a noise floor of ~3-10. overall RMS ≈ 0 means the
                    # stream is delivering zero-filled buffers — the device went
                    # stale (Mac sleep/wake, mic hot-swap). The stream stays
                    # ".active" so start() keeps reusing it and EVERY following
                    # recording is silent too, until the user force-quits. Break
                    # the loop: hard-rebuild the stream so the next press
                    # re-acquires the device, and tell the user to retry.
                    rms_is_dead = overall_rms < 1.0 and len(audio_arr) > 4000
                    if rms_is_dead:
                        _log_to_file("Dead audio stream (RMS≈0) — rebuilding so next press re-acquires the mic")
                        try:
                            self.audio.force_rebuild()
                        except Exception as _e:
                            _log_to_file(f"force_rebuild failed: {_e}")
                    if _stopped_for_silence and not rms_is_dead:
                        # Waffler stopped it after a long silence: nothing is
                        # wrong with the microphone, nothing was said.
                        self._say_stopped_listening()
                    elif recording_duration >= 1.0:
                        if rms_is_dead and _mac_perms.windows_mic_blocked():
                            # Not a sleeping microphone: Windows is keeping it from Waffler.
                            threading.Thread(target=self._show_no_audio_toast, daemon=True).start()
                        elif rms_is_dead:
                            if self._toast_allowed("mic_reset"):
                                threading.Thread(
                                    target=lambda: self.overlay.show_toast(
                                        style="warn",
                                        heading="Mic reset",
                                        body="Your mic stopped responding after sleep or a device "
                                             "change. It has been reset: press and speak again.",
                                    ),
                                    daemon=True,
                                ).start()
                        else:
                            _log_to_file("Showing 'couldn't hear you' toast")
                            threading.Thread(target=self._show_no_audio_toast, daemon=True).start()
                    else:
                        _log_to_file("Suppressing error toast (quick tap)")
                    return
                # The whole take as floats (77 MB for 20 minutes) is not needed
                # again; the two arrays of these checks would otherwise be held
                # until the paste.
                del audio_arr
            except Exception:
                pass  # If numpy check fails, continue with transcription

            # PARTIAL-DEAD-STREAM DETECTION + per-recording audio diagnostics.
            # The fully-silent check above only fires when the WHOLE recording
            # is dead. But the mic stream can also go dead PART-WAY through a
            # long hands-free recording — CoreAudio keeps the stream ".active"
            # but starts handing back zero-filled buffers. The first half
            # transcribes fine; the back half is digital silence, so Whisper
            # returns only ~half the words.
            #
            # The original test — ">=30% of windows are digital silence" —
            # assumed a real mic always has a noise floor, so exact zeros could
            # only mean a dead stream. Modern capture breaks that assumption:
            # noise suppression (Windows Voice Focus, headset DSP, Krisp-style
            # filters) emits EXACT zeros whenever you are not speaking, so
            # pausing to think looked identical to the mic dying. Measured over
            # 861 real recordings it fired 4 times and was wrong all 4 times —
            # every one transcribed completely, at 1.56-3.05 words per second
            # of live audio, while telling the user to re-record.
            #
            # What separates the two is SHAPE, not amount: gated pauses are many
            # short dead runs with speech after each, a dead stream is one long
            # run that never recovers. mic_dropout_signal() measures that, and
            # even then we do not alarm the user on audio alone — a speaker who
            # stops talking before releasing the hotkey also ends on silence.
            # The warning is deferred until the transcript can confirm it.
            # This take's own (a take processed at the same time has its own;
            # it used to be kept on the pipeline, where one overwrote the other).
            _mic_dropout = None
            try:
                import numpy as _np
                from src.quality import mic_dropout_signal as _mic_signal
                _arr = _np.frombuffer(audio_bytes[44:], dtype=_np.int16).astype(_np.float32)
                _win = 4000  # 0.25 s
                _rms_windows = []
                for _i in range(0, len(_arr), _win):
                    _w = _arr[_i:_i + _win]
                    if len(_w) < 400:
                        break
                    _rms_windows.append(float(_np.sqrt(_np.mean(_w ** 2))))
                _sig = _mic_signal(_rms_windows, window_s=_win / 16000.0)
                _speech = sum(1 for _r in _rms_windows if _r >= 12.0)
                _log_to_file(
                    f"[pipeline] audio diag: {recording_duration:.1f}s, "
                    f"{len(_rms_windows)} windows, "
                    f"digital-silence={_sig['dead_fraction']*100:.0f}%, "
                    f"speech-windows={_speech}, "
                    f"longest-dead-run={_sig['longest_dead_run_s']:.1f}s, "
                    f"terminal={_sig['terminal']}"
                )
                if _sig["suspected"]:
                    _log_to_file(
                        f"⚠️  Possible dead stream: {_sig['longest_dead_run_s']:.1f}s "
                        f"unbroken digital silence to end of take. Rebuilding for "
                        f"next press; warning deferred until the transcript is in."
                    )
                    # Rebuilding is cheap and harmless, so it happens on
                    # suspicion. Only the user-facing alarm waits for evidence.
                    try:
                        self.audio.force_rebuild()
                    except Exception as _e:
                        _log_to_file(f"force_rebuild (partial) failed: {_e}")
                    _mic_dropout = _sig
                del _arr
            except Exception:
                pass

            # Check cancellation before expensive transcription
            if _is_cancelled():
                _log_to_file(f"Processing {processing_id} aborted: cancelled before transcription")
                _outcome = _pw.CANCELLED if _is_cancelled_explicitly() else _pw.NOTHING
                return

            # Transcribe. Bounded by the watchdog run: the pill shows the
            # elapsed time, the "still working" offer comes after
            # max(8 s, 0.4 x the recording), and speech to text as a whole
            # has one deadline (pipeline_watchdog.transcribe_deadline_s). A
            # single request used to be able to run for 240 s, a fallback and
            # a retry could chain three, and nothing could stop it.
            _clock.mark("checks")
            _t0 = time.time()
            # On this computer (the local model) the budget is longer, and a
            # 20-minute take gets the time its ten pieces need (see
            # pipeline_watchdog.transcribe_deadline_s).
            run.local_stt = self._stt_is_local()
            # Most of a long take may have gone for text while it was spoken
            # (src/transcribe_parts.py): then only the rest is sent now.
            _parts = self._take_parts_for(processing_id)
            _asr = run.call(self._transcribe_with_provenance, audio_bytes,
                            stage=_pw.TRANSCRIBING,
                            deadline=_pw.transcribe_deadline_s(run.audio_seconds, run.local_stt),
                            **({"parts": _parts} if _parts is not None else {}))
            if _asr.status == _pw.CANCEL and not run.cancel_keeps:
                _log_to_file(f"Processing {processing_id} cancelled during transcription")
                _outcome = _pw.CANCELLED
                return
            if not _asr.ok:
                # Plus is the chosen way, was not there, and there was nothing
                # to use instead (the message below says why the recording
                # was kept).
                if _asr.status == "error":
                    self._plus_gone(getattr(self.transcriber, "last_plus_gone", ""))
                # No transcription engine could turn the audio into text: a
                # failure (often a VPN exit IP that Groq blocks), the
                # deadline, the user chose "Send later", or Esc while the
                # offer was up. The recording is kept as a Not sent card in
                # the Journal, and sent again when the provider answers
                # (src/unsent.py); one cancelled with Esc waits for Try again.
                if _asr.status == _pw.CANCEL:
                    _why = _unsent.REASON_CANCELLED
                elif _asr.status == _pw.SEND_LATER:
                    _why = _unsent.REASON_LATER
                elif _asr.status == _pw.DEADLINE:
                    _why = (f"deadline: no answer in "
                            f"{_pw.transcribe_deadline_s(run.audio_seconds, run.local_stt):.0f}s")
                else:
                    _why = _unsent.reason_text(_asr.error)
                _log_to_file(f"[pipeline] transcription not finished ({_asr.status}), "
                             f"keeping the recording: {_why[:160]}")
                run.enter(_pw.SAVING)
                if not run.abandoned:
                    _uid = self._handle_failed_transcription(audio_bytes, _why,
                                                             audio_name=_ring_name,
                                                             app_context=_target_ctx)
                    run.saved_as_unsent = True
                    # The request itself is still running and will probably
                    # be billed: its answer goes into the card, and nothing
                    # sends this recording again while it runs.
                    self._collect_late_words(_uid, _asr.late, run.audio_seconds)
                _outcome = _pw.CANCELLED if _asr.status == _pw.CANCEL else _pw.NOT_SENT
                return
            transcript, _asr_info = _asr.value
            _t_transcribe = (time.time() - _t0) * 1000
            _clock.mark("speech")
            _log_to_file(f"[pipeline] transcription: {_t_transcribe:.0f}ms")
            # Waffler Plus is the chosen way and was not there: this
            # dictation went through the key or this computer. Said once.
            self._plus_gone(_asr_info.get("last_plus_gone"), _asr_info.get("backend") or "api")
            if not transcript:
                _log_to_file("Empty transcription result")
                # A clear voice and no words: the provider sent nothing, or a
                # filter threw its words away. Kept as a Not sent card with Try
                # again, not "We couldn't hear you": the microphone did.
                _voiced = _asr_info.get("last_voiced_seconds")
                if (isinstance(_voiced, (int, float))
                        and _voiced >= _unsent.NO_WORDS_MIN_VOICED_S):
                    _log_to_file(f"[pipeline] {_voiced:.1f}s of clear voice and no words; "
                                 f"keeping the recording")
                    run.enter(_pw.SAVING)
                    if not run.abandoned:
                        self._handle_failed_transcription(audio_bytes, _unsent.REASON_NO_WORDS,
                                                          audio_name=_ring_name,
                                                          app_context=_target_ctx)
                        run.saved_as_unsent = True
                    _outcome = _pw.NOT_SENT
                    return
                # Only show error toast if recording was held for > 1 second
                if _stopped_for_silence:
                    self._say_stopped_listening()
                elif recording_duration >= 1.0:
                    _log_to_file("Showing 'couldn't hear you' toast")
                    threading.Thread(target=self._show_no_audio_toast, daemon=True).start()
                else:
                    _log_to_file("Suppressing error toast (quick tap)")
                return
            run.transcript = transcript

            # Apply vocabulary fuzzy matching corrections. What changed is
            # kept with the Journal entry ("vocab_changes") so the card can
            # show it; before 3.15 it was only in app.log.
            # Never fatal: a Vocabulary that cannot be applied must not cost
            # the words (as Try again already did).
            _vocab_changes = []
            try:
                from transcribe_whisper import load_vocab, load_sounds_like, apply_vocab_changes
                vocab = load_vocab()
                if vocab:
                    # With no "sounds like" saved, the same call as before 3.15.
                    _sounds = load_sounds_like(vocab)
                    _fixed, _vocab_changes = (
                        apply_vocab_changes(transcript, vocab, _sounds) if _sounds
                        else apply_vocab_changes(transcript, vocab))
                    transcript = _fixed
                    run.transcript = transcript
                    if _vocab_changes:
                        # How many, never which: what was heard and the entry
                        # it became are the person's words, and app.log goes
                        # out with a bug report (the Journal entry keeps them).
                        _log_to_file(f"Vocabulary corrections applied: {len(_vocab_changes)}")
            except Exception as e:
                _vocab_changes = []
                _log_to_file(f"Vocabulary step skipped ({type(e).__name__})")

            _clock.mark("vocab")
            # Record Whisper usage - calculate from audio bytes (works for all backends)
            # Audio is 16kHz, 16-bit mono = 32000 bytes/second
            whisper_duration = len(audio_bytes) / 32000.0
            whisper_provider = _heard_by(_asr_info, self.transcriber._backend)
            if whisper_duration > 0:
                record_usage_safely("whisper", duration_seconds=whisper_duration,
                                    provider=whisper_provider)

            # Style. The styler stops itself at 30 s; the watchdog run is the
            # backstop, and lets the user choose "Paste as is" once the wait
            # passes the offer threshold. Any failure here pastes the words
            # as they were said rather than failing the dictation.
            _t1 = time.time()
            # The Style section (Settings, Style), read once for this
            # dictation: clean-up On or Off, a style for the kind of app, the
            # email signature (src/style_layer.py).
            _settings = self._read_settings()
            # A dictation that is only a snippet's trigger is that snippet:
            # no model call, and nothing to clean up (src/snippets.py).
            _whole_snippet = self._whole_snippet(transcript)
            if _whole_snippet is not None:
                _sty = _pw.CallResult("ok", value=(_whole_snippet, {
                    "input_tokens": 0, "output_tokens": 0, "api_used": False,
                    "provider": "snippet"}))
            elif (_plus := self._plus_words(transcript, _asr_info, _settings)) is not None:
                # Waffler Plus heard it and tidied it in one request: its
                # text is the clean-up, and no model is asked here.
                _sty = _pw.CallResult("ok", value=_plus)
            elif _style_layer.cleanup_is_off(_settings) or self._no_cleanup_key(_settings):
                # Clean-up is off (or, on this computer with no key at all,
                # there is no model to ask): no model is asked. The words are what the
                # speech service heard (after the Vocabulary above and the
                # Snippets below), with nothing taken out: not even the
                # filler words the plain tidy-up removes. Its own provider
                # tag, so nothing reads it as a clean-up that failed. British
                # spelling when the person chose it (src/spelling.py): only the
                # AI clean-up used to apply it.
                _sty = _pw.CallResult("ok", value=(_spelling.apply(transcript.strip(), _settings),
                                                   _style_layer.off_usage()))
            else:
                run.local_llm = self._styler_is_local()
                _sty = run.call(self.styler.style, transcript, stage=_pw.STYLING,
                                deadline=_pw.style_deadline_s(run.local_llm),
                                app_context=_target_ctx)
            if _sty.status == _pw.CANCEL and not run.cancel_keeps:
                _log_to_file(f"Processing {processing_id} cancelled during styling")
                _outcome = _pw.CANCELLED
                return
            if _sty.ok:
                styled, gpt_usage = _sty.value
            else:
                # Includes Esc while the offer was up: the words exist, so
                # they are kept (as said) and saved below, but not pasted.
                styled = self._unstyled(transcript)
                gpt_usage = {"input_tokens": 0, "output_tokens": 0,
                             "api_used": False, "provider": "basic_clean"}
                if _sty.status == _pw.DEADLINE:
                    gpt_usage["fallback_reason"] = (
                        f"TIMEOUT|clean-up took longer than "
                        f"{_pw.style_deadline_s(run.local_llm):.0f}s - pasted raw")
                elif _sty.status == "error":
                    gpt_usage["fallback_reason"] = f"{type(_sty.error).__name__}: {_sty.error}"
                _log_to_file(f"[pipeline] styling not used ({_sty.status}); "
                             f"pasting the words as said")
            _t_style = (time.time() - _t1) * 1000
            _clock.mark("cleanup")
            _log_to_file(f"[pipeline] styling ({gpt_usage.get('provider', 'local')}): {_t_style:.0f}ms")
            if not styled:
                styled = transcript

            # Say so when the words were pasted without the clean-up, in
            # plain words (src/user_messages.py cleanup_skipped_message):
            # "Clean-up paused for about 17 minutes" after a limit, and a
            # sentence for a block, no connection, running out of time or no
            # key. The styler's raw reason stays in the log. Not after Esc:
            # that dictation gets its own message below.
            _as_said = ""
            if gpt_usage.get("fallback_reason") and not run.cancel_keeps:
                reason = gpt_usage["fallback_reason"]
                heading, body = cleanup_skipped_message(reason)
                try:
                    _pause = _cleanup_pause.from_reason(reason, datetime.now())
                    if _pause:
                        _as_said = _cleanup_pause.LIMIT_TAG
                        _set_cleanup_pause(_pause)
                except Exception as _e:
                    _log_to_file(f"[pipeline] clean-up pause note failed: {_e}")
                _log_to_file(f"[pipeline] styling fell back to basic_clean: {reason}")
                try:
                    if self._toast_allowed("cleanup_skipped"):
                        self.overlay.show_toast(style="warn", heading=heading, body=body)
                except Exception as _e:
                    _log_to_file(f"[pipeline] fallback toast failed: {_e}")

            # Record GPT usage (if API was used)
            if gpt_usage.get("api_used"):
                record_usage_safely(
                    "gpt",
                    input_tokens=gpt_usage.get("input_tokens", 0),
                    output_tokens=gpt_usage.get("output_tokens", 0),
                    provider=gpt_usage.get("provider", "openai"),
                )

            # The style for this kind of app, as code (src/style_post.py), then
            # the snippets (text expansion). Neither touches a whole-snippet
            # dictation: its text is already the expansion, a trigger inside
            # it must not set another off, and it is pasted exactly. The
            # style comes first so that what a snippet pastes is never
            # restyled, and it is not applied when the clean-up is off
            # ("exactly what was heard").
            _style_used = ""
            if _whole_snippet is None:
                if gpt_usage.get("provider") != _style_layer.PROVIDER_OFF:
                    styled, _style_used = self._style_words(styled, _target_ctx, _settings)
                styled = self._apply_snippets(styled)
            # The words the speaker said, finished: what the quality checks
            # and the word count look at. The signature is added below.
            _body = styled
            # The email signature (opt-in): under a new email in an email
            # app. Not for a snippet, and not for a dictation that will not be
            # pasted because a newer one has started or this one was cancelled.
            if not (_is_superseded() or _is_cancelled_explicitly() or run.abandoned or run.cancelled):
                styled, _ = self._add_signature(run, styled, _target_ctx, _settings,
                                                snippet=_whole_snippet is not None)

            # One decision, taken once, for both remaining side effects.
            # Pasting is about the present (whose window and clipboard is
            # this?); keeping is about the past (did the user get words out of
            # it?). Deciding them together under the lock also closes the gap
            # where a cancel landing between two separate checks let the paste
            # through anyway.
            #
            # This used to come after an early "if _is_cancelled(): return"
            # that also fired for a SUPERSEDED dictation, so pressing the
            # hotkey again while one was still being cleaned up threw its
            # finished words away, the very loss src/pipeline_policy.py was
            # written to stop. Only an explicit cancel discards now. It also
            # comes before the copy: a superseded dictation must not write
            # the clipboard either, because the newer one owns it. A run the
            # watchdog gave up on is treated like a superseded one.
            _clock.mark("finish")
            from src.pipeline_policy import decide as _decide
            with self._processing_lock:
                _newer = processing_id != self._processing_id
                _newer_recording = _newer and bool(self.is_recording)
                _superseded = _newer or run.abandoned
                _cancelled = ((not _superseded) and self._processing_cancelled.is_set()) \
                    or run.cancelled
            # Esc while the offer was up is treated like a superseded one too:
            # the words are kept in the Journal and nothing is pasted, because
            # Esc also reaches the app in front and may not have been meant
            # for Waffler. A click on the X or Cancel still discards.
            _esc_kept = run.cancelled and run.cancel_keeps
            if _esc_kept:
                _superseded, _cancelled = True, False
            # A newer take means "not now", not "never" (src/paste_order.py,
            # round two of the dictation audit): these words go in, in their
            # turn, before the newer take's. Esc and a run the watchdog gave up
            # on still never paste.
            _in_turn = _newer and not run.abandoned and not _esc_kept and not _cancelled
            _policy = _decide(superseded=_superseded and not _in_turn, cancelled=_cancelled)

            if not _policy["save_history"]:
                _log_to_file(f"Processing {processing_id} discarded: cancelled by the user")
                _outcome = _pw.CANCELLED
                return

            # Paste. One step, bounded by the watchdog run: a clipboard that
            # stays locked or a paste keystroke that never returns used to
            # hold the dictation (and the History save after it) for good.
            # On a Mac it keeps the user's own clipboard, puts the words on it
            # for a moment, pastes, and puts it back (src/pasteboard.py);
            # either way it says whether the paste went in. A failed clipboard
            # write never goes on to "paste", which once replaced the user's
            # selection with whatever unrelated text was on the clipboard
            # already. The transcript is saved to History below either way, so
            # the words are never lost.
            #
            # The dictation goes on as soon as the paste reports how it went
            # (``early``): at the keystroke for an app whose text cannot be
            # read, most of them. It used to wait too for the second the
            # words stay on the clipboard after that, so the pill, the
            # Journal and the tick came a second after the words. The paste's
            # own thread still puts the user's clipboard back, with the
            # clipboard lock held until it has, so the next paste or copy
            # waits for it.
            _t2 = time.time()
            _t_paste = 0.0
            _step_ran = False
            # It is kept either way (only a cancel returned above): "Paste
            # last" can reach it, whatever goes wrong below.
            self._remember(styled)
            _paste_label = _history_meta.PASTE_NOT_PASTED     # for the Journal entry
            _turn_job = None
            if _policy["paste"]:
                _turn_job = {"gen": processing_id, "text": styled, "release_ctx": _release_ctx,
                             "window": _target_window, "settings": self._read_settings(),
                             "stopped": _stopped_for_silence}
            if _turn_job is not None and _in_turn and _newer_recording:
                # A newer take is being recorded: these words wait for it to
                # end and then go in, before its own (src/paste_order.py). The
                # thread that types them starts once the Journal has them.
                _turn_handed_on = True
                self._turns().defer(processing_id)
                _log_to_file(f"Processing {processing_id} waits to be pasted until the newer "
                             f"take's recording ends")
            elif _turn_job is not None:
                _typed = self._type_in_turn(run, _turn_job, current=not _in_turn)
                if _typed is None:
                    # A newer take began recording while this one waited for
                    # its turn: it waits for that recording to end too.
                    _turn_handed_on = True
                    self._turns().defer(processing_id)
                    _log_to_file(f"Processing {processing_id} waits to be pasted until the "
                                 f"newer take's recording ends")
                else:
                    _paste_label, _clipboard_written, _pasted, _step_ran = _typed
            elif _policy["reason"] != "ok":
                _log_to_file(
                    f"Processing {processing_id} not pasted ({_policy['reason']})"
                    + ("; transcript still saved to History"
                       if _policy["save_history"] else "")
                )

            if _step_ran:
                # Until the paste reported, not until the user's clipboard was
                # back (the paste's own "[paste] outcome=" line says when).
                _t_paste = (time.time() - _t2) * 1000
                _clock.words_ready()
                _log_to_file(f"[pipeline] clipboard+paste: {_t_paste:.0f}ms")
                _log_to_file(f"[pipeline] TOTAL: {_t_transcribe + _t_style + _t_paste:.0f}ms")

            # Save to history.
            #
            # PROVENANCE — "text" is the FILTERED transcript, not the raw
            # speech-recognition response. transcribe_sync() applies the
            # hallucination filter and the vocab-echo / boilerplate discards
            # before returning, so what the UI labels "original" has always
            # been a processed artifact. When filtering actually changed
            # something we now also store the untouched provider words under
            # "asr_text" so a filtering mistake stays recoverable, and stamp
            # "text_is" so the meaning of this field is explicit rather than
            # assumed. Entries WITHOUT "text_is" pre-date this change: their
            # "text" is also filtered, but by an older filter whose exact
            # behaviour is not recorded — they must not be presented as
            # recovered originals.
            #
            # The provenance comes from _asr_info, a snapshot taken on the
            # transcription's own thread the moment it returned. Reading the
            # transcriber's attributes here instead could pick up a later
            # dictation's values, now that a request given up on can finish in
            # the background.
            _clock.mark("paste")
            run.enter(_pw.SAVING)
            item = {
                "timestamp": datetime.now().isoformat(timespec="seconds"),
                "text": transcript,
                "styled": styled,
                # The words dictated: a signature added under them is not.
                "word_count": len(_body.split()),
                "text_is": "asr_filtered",
            }
            # What else is known about this take (src/history_meta.py), every
            # field optional: its length, the speech in it, the language, who
            # heard and tidied it, what became of the paste, the app, and its
            # kept recording ("Redo this take").
            try:
                item.update(_history_meta.take_fields(
                    audio_seconds=whisper_duration,
                    speech_seconds=_asr_info.get("last_speech_seconds", 0.0),
                    speech_db=_asr_info.get("last_speech_dbfs"),
                    language=self._read_settings().get("language", "en"),
                    stt=whisper_provider, cleanup=(gpt_usage or {}).get("provider", ""),
                    paste=_paste_label, app=_target_app, audio=_ring_name,
                    app_bundle=_target_ctx.bundle_id, category=_target_ctx.category,
                    style=_style_used))
            except Exception as _e:
                _log_to_file(f"[pipeline] take details not kept: {type(_e).__name__}")
            if _as_said:
                # The Journal tags it "As said: limit reached".
                item["as_said"] = _as_said
            if _vocab_changes:
                # The Journal shows "Vocabulary: Malek → Malak" under the card.
                item["vocab_changes"] = [[h, u] for h, u in _vocab_changes]
            try:
                _asr_raw = _asr_info.get("last_asr_response", "") or ""
                if _asr_info.get("last_asr_filtered", False) and _asr_raw != transcript:
                    item["asr_text"] = _asr_raw
                    _log_to_file(
                        f"[pipeline] ASR filter changed the transcript "
                        f"({len(_asr_raw.split())} -> {len(transcript.split())} words); "
                        f"untouched response preserved in history"
                    )
            except Exception as _e:
                _log_to_file(f"[pipeline] provenance capture failed: {_e}")

            # A suspected mic dropout is only reported once the transcript
            # agrees something is missing. If the words came back at a normal
            # rate for the audio that DID have signal, nothing was lost and a
            # "please re-record" toast would be a false alarm — which is what
            # every previous firing of this warning turned out to be.
            try:
                if _mic_dropout:
                    _live_s = max(
                        0.1,
                        recording_duration * (1.0 - _mic_dropout["dead_fraction"]),
                    )
                    _wps = len((transcript or "").split()) / _live_s
                    if _wps < 1.0:
                        if self._toast_allowed("mic_dropped_out"):
                            threading.Thread(
                                target=lambda: self.overlay.show_toast(
                                    style="warn",
                                    heading="Mic dropped out",
                                    body="Your mic cut out partway through - some of this "
                                         "may be missing. Mic reset; please re-record.",
                                ),
                                daemon=True,
                            ).start()
                        _log_to_file(
                            f"[pipeline] mic dropout CONFIRMED by transcript "
                            f"({_wps:.2f} words/live-second)"
                        )
                    else:
                        _log_to_file(
                            f"[pipeline] mic dropout suspected but transcript is "
                            f"healthy ({_wps:.2f} words/live-second) - no warning shown"
                        )
            except Exception as _e:
                _log_to_file(f"[pipeline] dropout confirmation failed: {_e}")

            # ── Quality signals ────────────────────────────────────────────
            # Computed locally from MEASURED audio and from what the pipeline
            # actually did - never from a judgement about the prose, because
            # reading a transcript cannot reveal what is missing from it.
            # Flag, never block: the paste already happened above.
            try:
                from src.quality import assess as _assess
                _q = _assess(
                    speech_seconds=_asr_info.get("last_speech_seconds", 0.0),
                    transcript_words=len((transcript or "").split()),
                    styled_words=len((_body or "").split()),
                    asr_filtered=_asr_info.get("last_asr_filtered", False),
                    styling_provider=(gpt_usage or {}).get("provider", ""),
                    styled_text=_body or "",
                    retry_fired=_asr_info.get("last_retry_fired", False),
                    deadline_fired="TIMEOUT" in str((gpt_usage or {}).get("fallback_reason", "")),
                    retry_rejected=_asr_info.get("last_retry_rejected", False),
                    # Casual and very casual drop the last full stop on
                    # purpose; a signature is not the end of what was said.
                    ending_dropped_on_purpose=_style_used in ("casual", "very_casual"),
                )
                if _q["level"] != "ok":
                    item["quality"] = _q
                    _log_to_file(
                        f"[quality] {_q['level']}: {','.join(_q['flags'])} "
                        f"({_q['words_per_speech_second']} w/s)"
                    )
                # Metadata-only quality log. Deliberately contains NO transcript
                # text: it sits beside history.json but must stay safe to read,
                # share and aggregate. Bounded so it cannot grow without limit.
                try:
                    _qlog = DATA_DIR / "quality.jsonl"
                    if _qlog.exists() and _qlog.stat().st_size > 2_000_000:
                        _keep = _qlog.read_text(encoding="utf-8").splitlines()[-5000:]
                        _qlog.write_text("\n".join(_keep) + "\n", encoding="utf-8")
                    with open(_qlog, "a", encoding="utf-8") as _f:
                        _f.write(json.dumps({
                            "timestamp": item["timestamp"],
                            "level": _q["level"],
                            "flags": _q["flags"],
                            "speech_s": round(float(
                                _asr_info.get("last_speech_seconds", 0.0) or 0.0), 1),
                            "transcript_words": len((transcript or "").split()),
                            "styled_words": len((_body or "").split()),
                            "words_per_speech_second": _q["words_per_speech_second"],
                            "styling_provider": (gpt_usage or {}).get("provider", ""),
                            "asr_provider": _asr_info.get("_last_cloud_provider", "") or "",
                        }) + "\n")
                except Exception as _e:
                    _log_to_file(f"[quality] log write failed: {_e}")
            except Exception as _e:
                _log_to_file(f"[quality] assessment failed: {_e}")
            _clock.mark("quality")
            _saved = append_history_safely(item)
            _clock.mark("save")
            _history_written = _saved
            if _turn_handed_on:
                # Its turn comes when the newer take's recording ends.
                _turn_worker = self._paste_later(_turn_job, item if _saved else None)
            if (_saved and _policy["reason"] == "superseded" and not _esc_kept
                    and not run.abandoned):
                # A newer take started before these words were ready, so they
                # were not pasted. Said once that one is over (never while the
                # person speaks, nor over its pill), so they are not just missing.
                self._tell_superseded_later()
            if _esc_kept:
                # Said only while this dictation still owns the pill.
                if self._run_is_current(run) and self._toast_allowed("cancelled_kept"):
                    try:
                        self.overlay.show_toast(
                            style="warn", heading="Cancelled",
                            body=("Nothing was pasted. Your words are in the Journal if "
                                  "you want them after all." if _saved else
                                  "Nothing was pasted, and Waffler couldn't save your "
                                  "words to the Journal."),
                            buttons=([{"label": "Show in Journal", "action": "open_journal",
                                       "kind": "primary"},
                                      {"label": "Dismiss", "action": "dismiss",
                                       "kind": "secondary"}] if _saved else None))
                    except Exception:
                        pass
            elif not _saved:
                # The words were pasted (or are on the clipboard); only the
                # History copy is missing. Say so, and leave the clipboard.
                try:
                    if self._toast_allowed("history_not_saved"):
                        threading.Thread(target=lambda: self.overlay.show_toast(
                            style="warn", heading="Not saved to History",
                            body="Your text was pasted, but Waffler couldn't save it to History.",
                        ), daemon=True).start()
                except Exception:
                    pass

            # Notify JS. The "done" status itself (and the pill's tick) comes
            # from the watchdog in the finally below, only while this
            # dictation still owns the pill.
            if _saved:
                notify_js_new_item(item)

            # How loud this take arrived, for the tip that says when the
            # microphone is set too low (src/quiet_mic.py). Its own thread,
            # after the save: never on the way to the words.
            self._note_mic_level(_asr_info.get("last_speech_dbfs"))

            # When another provider had to do the work because the first could
            # not be reached from this network, say so once (src/net_health.py).
            # After the paste, so it never delays the words.
            if not _esc_kept:
                self._announce_failover(run, _asr_info, gpt_usage)

            # Metadata only. app.log is what the "Download Logs" diagnostic
            # bundle ships, so logging content here would leak the user's
            # dictations to anyone they send logs to. Setting
            # logging.log_transcripts: true adds the styled text on the line
            # below - opt-in, for chasing truncation bugs like v3.14.78's.
            _log_to_file(_clock.line())
            _log_to_file(f"Done: {len(_body.split())} words, {len(_body)} chars")
            if _transcripts_loggable():
                _log_to_file(f"Styled text: {styled}")
            _outcome = _pw.CANCELLED if _esc_kept else _pw.DONE

            # A dictation just went through, so the speech service answers:
            # send any recordings that are waiting (src/unsent.py).
            self._drain_unsent_soon("a dictation just went through")

        except Exception as e:
            error_msg = str(e)
            _log_to_file(f"Pipeline error: {error_msg}")
            import traceback
            traceback.print_exc()
            _outcome = _pw.ERROR

            # Nothing was turned into text yet, but the recording exists:
            # keep it as Not sent rather than lose it.
            if not transcript and run.audio_bytes and not run.saved_as_unsent:
                try:
                    self._handle_failed_transcription(run.audio_bytes, error_msg,
                                                      audio_name=_ring_name,
                                                      app_context=_target_ctx)
                    run.saved_as_unsent = True
                    _outcome = _pw.NOT_SENT
                except Exception as _e:
                    _log_to_file(f"[pipeline] could not keep the recording: {_e}")

            # The words exist but something after speech to text failed:
            # put them in the Journal, so they are not lost with the error.
            _journal_saved = _history_written
            if transcript and not _history_written and not run.saved_as_unsent:
                _words = styled or transcript
                try:
                    self._remember(_words)    # so "Paste last" is these words
                except Exception:
                    pass
                _entry = {
                    "timestamp": datetime.now().isoformat(timespec="seconds"),
                    "text": transcript,
                    "styled": _words,
                    "word_count": len(_words.split()),
                }
                try:
                    _entry.update(_history_meta.take_fields(
                        audio_seconds=run.audio_seconds, app=_target_app, audio=_ring_name,
                        app_bundle=_target_ctx.bundle_id, category=_target_ctx.category))
                except Exception:
                    pass
                _journal_saved = append_history_safely(_entry)
                if _journal_saved:
                    _log_to_file("[pipeline] the words were kept in the Journal after the error")
                    try:
                        notify_js_new_item(_entry)
                    except Exception:
                        pass

            # Show user-visible error toast with specific message
            try:
                # Only genuine mic-level errors get the `error` style with
                # the Select-mic button. Everything else uses `warn` (single
                # Dismiss) so the action matches the problem.
                if _outcome == _pw.NOT_SENT:
                    pass    # _handle_failed_transcription has said so
                elif "RATE_LIMIT" in error_msg or "429" in error_msg:
                    # The provider named in "RATE_LIMIT|<limit>|<wait>|<details>"
                    # and its wait, in plain words: "Groq says you've reached
                    # your limit for now. Try again in about 17 minutes."
                    heading, body = limit_reached_message(error_msg)
                    if self._toast_allowed("limit_reached"):
                        self.overlay.show_toast(style="warn", heading=heading, body=body)
                elif "CONNECTION" in error_msg or "Connection error" in error_msg or "timeout" in error_msg.lower():
                    if self._toast_allowed("connection_failed"):
                        self.overlay.show_toast(
                            style="warn",
                            heading="Connection failed",
                            body="Couldn't reach the server. Check your internet or VPN.",
                        )
                elif "403" in error_msg or "Access denied" in error_msg:
                    # Most common cause on a working install is a VPN exit IP
                    # that Groq blocks at the network layer. Without an
                    # OpenAI key set, transcription has no fallback and the
                    # whole pipeline 403s. Tell the user the actual fix.
                    _has_openai = bool(
                        os.environ.get("OPENAI_API_KEY") or os.environ.get("openai_api_key")
                    )
                    if _has_openai:
                        body = "API key may be invalid, or your VPN server's IP is blocked. Try a different VPN server."
                    else:
                        body = "Your VPN server's IP is blocked by Groq. Switch to a different VPN server/location and try again."
                    if self._toast_allowed("access_denied"):
                        self.overlay.show_toast(
                            style="warn",
                            heading="Access denied",
                            body=body,
                        )
                    # Salvage: if a transcript already existed when the error
                    # hit, don't throw the user's words away — copy the raw
                    # text to the clipboard so it's at least recoverable.
                    # Never over the styled text already put there.
                    if transcript and not _clipboard_written and not _pasted:
                        try:
                            self.clipboard.copy(transcript)
                        except Exception:
                            pass
                else:
                    # Still try to salvage: paste the raw transcript, unless
                    # the styled text is already on the clipboard. The toast
                    # used to say the text was copied even when there was no
                    # text at all.
                    _salvaged = False
                    if transcript and not _clipboard_written and not _pasted:
                        try:
                            _salvaged = bool(self.clipboard.copy(transcript))
                        except Exception:
                            pass
                    if self._toast_allowed("pipeline_error"):
                        self.overlay.show_toast(
                            style="warn",
                            heading="Something went wrong",
                            body=_words_kept_message(_salvaged or _clipboard_written,
                                                     _journal_saved,
                                                     pasted=_pasted and not _clipboard_written),
                        )
            except Exception:
                pass
        finally:
            # Every exit, early return or exception, ends this dictation's
            # watchdog run exactly once. That sets the window's status, ends
            # the working pill (with a tick when it worked) and the tray
            # icon, so nothing can be left showing "processing". If the
            # watchdog already gave up on this run, this does nothing.
            try:
                self._watchdog.end(run, _outcome)
            except Exception as _e:
                _log_to_file(f"[pipeline] could not end the dictation cleanly: {_e}")
            # Done with the app, unless its words wait for a newer take's
            # recording to end: the thread that types them settles it then.
            if not _turn_worker:
                self._turns().settle(processing_id)
            # However it ended, this take is no longer waiting for its words
            # (a hard stop never gets here: that is what the mark is for).
            if _ring_name:
                _take_marker.clear_safely(DATA_DIR, _ring_name, _log_to_file)
            # Nor does it need its copy on disk any more (src/take_spool.py),
            # unless the recorder is still stopping: that one goes once the
            # recording is kept (_keep_late_recording).
            if not _spool_waits:
                self._discard_take_spool(processing_id)
            self._drop_take_parts(processing_id)

    # ── Steps the watchdog runs on worker threads ────────────────────────

    def _transcribe_with_provenance(self, audio_bytes: bytes, plus: bool = True, tidy: bool = True,
                                    parts=None):
        """transcribe_sync, plus a snapshot of what it recorded about itself,
        taken on the same thread the moment it returns. A request the
        watchdog gave up on can finish later in the background and overwrite
        the transcriber's attributes; the snapshot keeps each dictation's
        provenance and quality signals its own.

        ``plus``: the recording may go through Waffler Plus when that is the
        chosen way (src/transcribe_whisper.py _choose_plus). ``tidy`` False
        is the spoken instruction of a command: Plus hears it and tidies
        nothing, so no model is asked for it. ``parts``: the take's parts
        session (src/transcribe_parts.py), when it was sent in parts while it
        recorded; what they came to is handed to transcribe_sync on this
        thread, which sends only the rest."""
        t = self.transcriber
        t.plus_allowed = bool(plus)
        t.plus_tidy = bool(tidy)
        if parts is not None:
            heard = None
            try:
                heard = parts.finish()
            except Exception as e:
                _log_to_file(f"[parts] not used ({type(e).__name__})")
            with _transcribe_whisper.parts_heard(heard):
                text = t.transcribe_sync(audio_bytes)
        else:
            text = t.transcribe_sync(audio_bytes)
        info = {name: getattr(t, name, default) for name, default in (
            ("last_asr_response", ""), ("last_asr_filtered", False),
            ("last_speech_seconds", 0.0), ("last_retry_fired", False),
            ("last_retry_rejected", False), ("_last_cloud_provider", ""),
            ("last_failovers", ()), ("_backend", ""), ("last_speech_dbfs", None),
            ("last_plus", None), ("last_plus_gone", ""), ("last_voiced_seconds", None),
        )}
        info["backend"] = info.pop("_backend")
        # A copy: a request the watchdog gave up on can still finish later and
        # add to the transcriber's own list, which is now someone else's.
        info["last_failovers"] = list(info["last_failovers"] or ())
        return text, info

    def _announce_failover(self, run, asr_info, gpt_usage):
        """Another provider did the work because the first could not be
        reached from this network (usually a VPN). It used to be said in a
        pop-up ("Used OpenAI instead"); it is not a pop-up any more: it just
        happens, and one line in the log says so. The transcriber and the
        styler only RECORD it (``last_failovers``, the clean-up's
        ``failovers``). A key that is no longer accepted is said, once a week:
        it stays broken until the person puts a new one in. Never raises."""
        try:
            events = list((asr_info or {}).get("last_failovers") or ())
            events += list((gpt_usage or {}).get("failovers") or ())
            for event in _net_health.notice_candidates(events):
                _log_to_file(f"[net] {event['provider']} {event['kind']}: {event['used']} used "
                             f"for the {event['stage']} (no message: it just happens)")
            for event in _net_health.refused_keys(events):
                if self._toast_allowed(_net_health.REFUSED_KEY_KINDS[event["provider"]]):
                    heading, body = key_refused_message(event["provider"], event["used"])
                    self.overlay.show_toast(style="warn", heading=heading, body=body)
                    break
        except Exception as _e:
            _log_to_file(f"[net] note skipped ({type(_e).__name__})")

    def _unstyled(self, transcript: str) -> str:
        """The words as said, with only the regex tidy-up the styler falls
        back to itself, and British spelling when the person chose it
        (src/spelling.py). Used for "Paste as is" and when the clean-up fails."""
        try:
            text = self.styler._format_email_layout(self.styler._basic_clean(transcript))
        except Exception:
            text = transcript
        try:
            return _spelling.apply(text, self._read_settings())
        except Exception:
            return text

    def _plus_words(self, transcript: str, info, settings=None):
        """The clean-up step of a dictation that went through Waffler Plus:
        (words to paste, usage), or None for any other dictation (and for one
        with the clean-up switched off: the service was asked for no tidying,
        and the words go in as heard like any other with it off). The service
        tidied the text in the same request, so no model is asked here.
        ``cleaned`` False with a ``code`` (today's allowance is used, or its
        model could not be reached) is the "pasted without the clean-up"
        case: the words as said, and the reason for the message. With the
        month's writing used up and something else here to clean up with, None
        too: that does it, as for a dictation without Plus."""
        plus = (info or {}).get("last_plus")
        if not isinstance(plus, dict) or _style_layer.cleanup_is_off(settings):
            return None
        if plus.get("code") == "month_used" and not plus.get("cleaned") and self._has_own_cleanup():
            return None
        usage = {"input_tokens": 0, "output_tokens": 0, "api_used": False, "provider": "plus"}
        # Words this computer took out of what was heard (a made-up ending,
        # say) are still in the service's text: then the words as heard go in.
        # So are ones it took off before the clean-up step and could not find in
        # the service's text ("trimmed": transcribe_whisper._plus_heard).
        if plus.get("cleaned") and plus.get("text") and not info.get("last_asr_filtered") \
                and not plus.get("trimmed"):
            # The service's clean-up is a model too: an answer to what was
            # said, or something else, is refused as the styler refuses one
            # (style_openai.cleanup_rewrite_reason), and the words go in as said.
            try:
                from style_openai import cleanup_rewrite_reason
                rewrite = cleanup_rewrite_reason(plus["text"], transcript)
            except Exception:
                rewrite = ""
            if not rewrite:
                return plus["text"], usage
            _log_to_file(f"[plus] rewrite-guard ({rewrite}); the words go in as said")
            return self._unstyled(transcript), dict(usage, provider="basic_clean",
                                                    rewrite_guard=rewrite)
        if plus.get("code"):
            usage["fallback_reason"] = f"PLUS|{plus['code']}"
        return self._unstyled(transcript), usage

    def _plus_gone(self, why: str, backend: str = "") -> None:
        """Waffler Plus is the chosen way and was not there for this
        dictation: the account is free again ("ended"), this computer was
        signed out, the service could not be reached ("offline") or broke
        ("unavailable"), or the month is used up ("used_up"). The
        dictation went the way it would have before, and nothing is changed:
        Plus stays the chosen way and is used again by itself when it works.
        So it is said in a small pill once, with what was used, and again
        only if the reason changes or Plus has worked in between (``why``
        empty). ``backend`` is what did the work ("" when nothing could:
        the Not sent message says why). Never raises."""
        if not why:
            self._plus_gone_said = ""
            return
        try:
            local = backend in ("local", "mlx", "faster")
            if why == "ended" and _account_mod().billing().get("payment_due"):
                why = "payment"                          # a new card brings it back: say that
            _log_to_file(f"[plus] not there ({why}); using {backend or 'nothing'}")
            if backend and getattr(self, "_plus_gone_said", "") != why:
                heading, body = _user_messages.plus_gone_message(why, local)
                if self._toast_allowed("plus_gone"):
                    self.overlay.show_toast(style="warn", heading=heading, body=body)
                self._plus_gone_said = why
        except Exception as e:
            _log_to_file(f"[plus] fallback not noted: {type(e).__name__}")
        try:
            _account_plan_soon()      # is it back? Asked in the background, every few minutes at most
        except Exception:
            pass

    def _stt_is_local(self) -> bool:
        """Is speech to text done on this computer (the local model) rather
        than by a provider? It then gets a longer deadline."""
        return getattr(getattr(self, "transcriber", None), "_backend", "") in ("local", "mlx", "faster")

    def _has_own_cleanup(self) -> bool:
        """Is there something besides Waffler Plus to clean words up with: a
        provider with a key, or the writing model on this computer?"""
        try:
            s = self.styler
            if not (hasattr(s, "_use_groq") and hasattr(s, "_use_cerebras") and hasattr(s, "client")):
                return s is not None
            if s._use_groq or s._use_cerebras or s.client:
                return True
            import local_llm as _lllm
            return bool(_lllm.should_use(has_key=False))
        except Exception:
            return False

    def _no_cleanup_key(self, settings=None) -> bool:
        """Speech is turned into text on this computer AND there is nothing
        to clean up with: no provider has a key, and the writing model for
        this computer is not downloaded (a Waffler used with no key at all)?
        The words then go in as they were heard, exactly as with the clean-up
        switched off, instead of a "no key" message and a flagged Journal
        card after every dictation. With a provider chosen for speech nothing
        changes, and with the writing model here it does the clean-up
        (src/local_llm.py)."""
        try:
            if not _local_stt.mode_is_local(settings if isinstance(settings, dict) else None):
                return False
            s = getattr(self, "styler", None)
            if not (s is not None and hasattr(s, "_use_groq") and hasattr(s, "_use_cerebras")
                    and hasattr(s, "client")
                    and not (s._use_groq or s._use_cerebras or s.client)):
                return False
            import local_llm as _lllm
            return not _lllm.should_use(has_key=False)
        except Exception:
            return False

    def _styler_is_local(self) -> bool:
        """Is the writing model on this computer the one that tidies this
        dictation (so the clean-up gets the longer budget)? Never raises."""
        try:
            return bool(self.styler._local_cleanup())
        except Exception:
            return False

    def _warm_writing_model(self) -> None:
        """Load the writing model on this computer if it is the one that
        tidies and it is not in memory (it is released when idle), on a
        thread: called as a recording starts, so it is back by the time the
        words are. Never raises, never waits."""
        try:
            if _local_llm.is_loaded():
                return
            s = getattr(self, "styler", None)
            if s is None or not s._local_cleanup():
                return
            threading.Thread(target=_local_llm.warm, daemon=True, name="LocalLLMWarm").start()
        except Exception:
            pass

    def _speech_provider_name(self) -> str:
        """The speech-to-text provider a dictation goes to first, by name
        ("" when the model on this computer does it: no provider is asked)."""
        t = getattr(self, "transcriber", None)
        if t is None:
            return ""
        if getattr(t, "_backend", "") in ("local", "mlx", "faster"):
            return ""
        if getattr(t, "_backend", "") == "plus":
            return "Waffler Plus"
        for prov in (getattr(t, "_cloud_order", None) or ["groq", "openai"]):
            if prov == "groq" and getattr(t, "_groq_client", None) is not None:
                return "Groq"
            if prov == "openai" and getattr(t, "client", None) is not None:
                return "OpenAI"
        return ""

    def _show_journal(self):
        """Bring the window forward on the Journal (a toast's "Show in
        Journal" button)."""
        global _window_hidden
        if _window is None:
            return
        try:
            _window_hidden = False
            _window.show()
            if hasattr(_window, "restore"):
                _window.restore()
        except Exception as e:
            _log_to_file(f"[open_journal] window restore failed: {e}")
        notify_js_window_visible(True)
        _post_js("if (typeof showPage === 'function') showPage('home');")

    # ── What the user sees while a dictation is processed ─────────────────
    # Callbacks for the PipelineWatchdog made in __init__. They run on the
    # dictation's thread (begin, finished) or the watchdog's (the rest).

    def _run_is_current(self, run) -> bool:
        """The pill and the window's status belong to ``run`` until a newer
        recording starts."""
        with self._processing_lock:
            return run.generation == self._processing_id and not self.is_recording

    def _set_listener_processing(self, active: bool):
        """Arm Esc for the dictation being processed (the listener passes it
        to _on_hotkey_cancel). Armed only while the "still working" offer is
        on screen; the rest of the time Esc belongs to the app in front."""
        listener = getattr(self, "hotkey_listener", None)
        if listener is not None and hasattr(listener, "set_processing"):
            try:
                listener.set_processing(active)
            except Exception as e:
                _log_to_file(f"[hotkey] set_processing failed: {e}")

    def _ui_begin(self, run):
        if not self._run_is_current(run):
            return
        # Esc is not armed here: straight after letting go it is far more
        # likely meant for the app in front. _ui_offer arms it.
        notify_js_status("processing")
        _set_tray_state(_tray_state.WORKING)
        try:
            # The recording pill turns into the working pill: it stays on
            # screen with the elapsed time and one X, instead of vanishing.
            self.overlay.show_working(0.0, reliable=True)
        except Exception as e:
            _log_to_file(f"[overlay] working pill not shown: {e}")

    def _ui_working(self, run, seconds):
        self.overlay.show_working(seconds)

    def _ui_offer(self, run, stage):
        """The wait passed max(8 s, 0.4 x audio): say so, and offer choices."""
        provider = self._speech_provider_name() or "The speech service"
        if stage == _pw.TRANSCRIBING:
            heading = "Still working on it"
            body = (f"{provider} is slow to answer. Your recording is safe: "
                    f"keep waiting, or let Waffler send it later.")
            # One button now, and a cross (src/pill.py): "Send later" is the
            # button and Cancel is the cross. "Keep waiting" needs no button:
            # it is what happens when the pill is left alone.
            buttons = [
                {"label": "Send later", "action": _pw.SEND_LATER, "kind": "primary"},
                {"label": "Cancel", "action": "cancel_processing", "kind": "danger"},
            ]
        elif stage == _pw.STYLING:
            heading = "Still cleaning up"
            body = ("The clean-up is slow. You can paste your words as you "
                    "said them instead.")
            # "Paste as is" is the button, Cancel the cross; left alone, the
            # clean-up is waited for.
            buttons = [
                {"label": "Paste as is", "action": _pw.PASTE_RAW, "kind": "primary"},
                {"label": "Cancel", "action": "cancel_processing", "kind": "danger"},
            ]
        else:
            return
        if self._toast_allowed("still_working"):
            self.overlay.show_toast(style="info", heading=heading, body=body, buttons=buttons)
        # While the offer is up, Esc stops the wait (keeping the recording).
        run.offer_shown()
        self._set_listener_processing(True)

    def _ui_withdraw_offer(self, run):
        if self._run_is_current(run):
            self._set_listener_processing(False)
            # Only an "info" toast: a message that replaced the offer stays.
            self.overlay.hide_toast(style="info")
            self._notifier.release("still_working")

    def _ui_finished(self, run, outcome):
        """End of a dictation, exactly once: a tick, or back to Ready."""
        if not self._run_is_current(run):
            return   # a newer recording owns the pill and the status now
        self._set_listener_processing(False)
        try:
            self.overlay.end_working("done" if outcome == _pw.DONE else "quiet")
        except Exception as e:
            _log_to_file(f"[overlay] working pill not ended: {e}")
        if outcome == _pw.DONE:
            notify_js_status("done")
        elif outcome == _pw.CANCELLED:
            notify_js_status("cancelled")
        elif outcome == _pw.NOT_SENT:
            notify_js_status("not_sent")
        elif outcome in (_pw.ERROR, _pw.STUCK):
            notify_js_status("error")
        else:
            notify_js_status("idle")
        _set_tray_state(_tray_state.NOT_SENT if outcome == _pw.NOT_SENT
                        else _tray_state.IDLE)
        # A take whose microphone left was ended and turned into text with what
        # there was; now, with the words in, say so (src/mic_supervisor.py).
        mic = getattr(self, "_mic", None)
        if mic is not None:
            mic.announce_lost(run.generation, outcome == _pw.DONE)

    def _ui_stuck(self, run):
        """The watchdog gave up on a dictation that stopped making progress
        outside any bounded step. Keep what exists of the user's words."""
        saved = False
        if run.audio_bytes and not run.transcript and not run.saved_as_unsent:
            run.saved_as_unsent = True
            saved = bool(self._handle_failed_transcription(
                run.audio_bytes, _unsent.REASON_STUCK, toast=False,
                audio_name=getattr(run, "audio_name", ""),
                app_context=getattr(run, "app_context", None)))
            if saved:
                self._discard_take_spool(getattr(run, "generation", None))
        if not self._run_is_current(run):
            return
        heading, body = _unsent.toast_text(_unsent.REASON_STUCK, saved=True)
        if not saved:
            body = ("Waffler stopped waiting. If your words come through, "
                    "they'll be in the Journal.")
        try:
            if self._toast_allowed("pipeline_stuck"):
                self.overlay.show_toast(style="warn", heading=heading, body=body)
        except Exception:
            pass

    # ── Recordings that were not sent (src/unsent.py) ─────────────────────

    def _save_unsent_recording(self, audio_bytes: bytes):
        """Persist the raw WAV of a recording we couldn't transcribe to
        ``unsent/`` in the data folder so it is never lost. ``audio_bytes`` is
        already a complete WAV (44-byte header + PCM), so it is written
        verbatim. Returns the Path, or None on failure. Names are unique:
        two failures in the same second used to share one file name, and the
        second overwrote the first."""
        try:
            unsent_dir = DATA_DIR / _unsent.UNSENT_DIRNAME
            unsent_dir.mkdir(parents=True, exist_ok=True)
            wav_path = _unsent.new_unsent_path(unsent_dir)
            with open(wav_path, "xb") as f:
                f.write(audio_bytes)
            _log_to_file(
                f"[pipeline] saved unsent recording: {wav_path.name} "
                f"({len(audio_bytes)} bytes)"
            )
            return wav_path
        except Exception as e:
            _log_to_file(f"[pipeline] failed to save unsent recording: {e}")
            return None

    def _handle_failed_transcription(self, audio_bytes: bytes, reason: str,
                                     toast: bool = True, audio_name: str = "",
                                     app_context=None) -> str:
        """Speech to text produced no text (no connection, a VPN block, a
        limit, the watchdog's deadline, or the user chose "Send later").

        The recording is saved and a "Not sent" card goes into the Journal
        with Try again, Show the file and Delete (ui/app.js). Waffler also
        sends it again by itself once the provider answers (_drain_unsent).
        Returns the recording's unsent id, or "" when it could not be saved.
        """
        wav_path = self._save_unsent_recording(audio_bytes)
        kind = _unsent.classify_reason(reason)
        provider = self._speech_provider_name()
        uid = wav_path.name if wav_path else ""

        # Journal entry. The raw error stays in "error" for the logs; the
        # card shows a plain sentence built from not_sent_reason.
        try:
            item = {
                "timestamp": datetime.now().isoformat(timespec="seconds"),
                "text": "",
                "styled": _unsent.STYLED_NOTE if uid else _unsent.STYLED_NOTE_NO_FILE,
                "word_count": 0,
                "failed": True,
                "error": str(reason)[:200],
                "audio_path": str(wav_path) if wav_path else "",
                "unsent_id": uid,
                "not_sent_reason": kind,
                "provider_name": provider,
            }
            item["will_retry"] = bool(uid) and _unsent.will_auto_retry(item)
            # How long it was, and which kept recording it is, so a card that
            # a crash left behind is not made again at the next start
            # (src/take_marker.py).
            try:
                ctx = app_context or _text_context.UNKNOWN
                item.update(_history_meta.take_fields(
                    audio_seconds=max(0, len(audio_bytes) - 44) / 32000.0,
                    audio=audio_name, app=ctx.name, app_bundle=ctx.bundle_id,
                    category=ctx.category))
            except Exception:
                pass            # the card matters more than its details
            append_history(item)
            if uid and _unsent.is_waiting(item):
                self._unsent_waiting += 1
            try:
                notify_js_new_item(item)
            except Exception:
                pass
        except Exception as e:
            _log_to_file(f"[pipeline] failed to journal failed transcription: {e}")

        if toast:
            heading, body = _unsent.toast_text(kind, provider, saved=bool(uid))
            # The model on this computer says what it needs itself (it is not
            # downloaded yet, say): no provider was asked, so none is named.
            local_note = _local_stt.plain_reason(reason)
            try:
                # So does Waffler Plus (src/account.py): one sentence of its own.
                local_note = local_note or _account_mod().plus_sentence(reason)
            except Exception:
                pass
            if local_note and uid:
                body = f"{local_note} Your recording is saved in the Journal."
            buttons = None
            if uid:
                buttons = [
                    {"label": "Show in Journal", "action": "open_journal", "kind": "primary"},
                    {"label": "Dismiss", "action": "dismiss", "kind": "secondary"},
                ]
            try:
                if self._toast_allowed("not_sent"):
                    self.overlay.show_toast(style="warn", heading=heading, body=body,
                                            buttons=buttons)
            except Exception:
                pass
        return uid

    def _count_unsent(self) -> int:
        try:
            return len(_unsent.pending(load_history(), DATA_DIR / _unsent.UNSENT_DIRNAME,
                                       include_cancelled=False))
        except Exception:
            return 0

    def _replace_unsent_entry(self, unsent_id: str, new_entry) -> bool:
        """Swap the Not sent entry for ``unsent_id`` with ``new_entry`` (or
        remove it when ``new_entry`` is None). True when saved."""
        try:
            with _history_lock:
                history = _load_history_for_update()
                idx, _entry = _unsent.find_entry(history, unsent_id)
                if idx < 0:
                    return False
                if new_entry is None:
                    del history[idx]
                else:
                    history[idx] = new_entry
                save_history(history)
            return True
        except Exception as e:
            _log_to_file(f"[unsent] Journal not updated ({type(e).__name__}: {e})")
            return False

    def resend_unsent(self, unsent_id: str, auto: bool = False) -> dict:
        """Send a saved recording again: speech to text, clean-up, and the
        words into its Journal card. Nothing is pasted.

        Returns {"ok": True, "item": ...} once the card holds the words, or
        {"ok": False, "reason": ..., "item": ...}. Bounded like a dictation,
        so a provider that still does not answer cannot hang it.

        While a request Waffler stopped waiting for is still running for this
        recording, Try again waits for that answer instead of sending the
        recording (and paying for it) a second time, and the automatic
        sending leaves it alone.
        """
        with self._unsent_lock:
            try:
                history = load_history()
            except Exception:
                history = []
            _idx, entry = _unsent.find_entry(history, unsent_id)
            if entry is None:
                return {"ok": False, "reason": "not_found"}
            path = _unsent.resolve_file(DATA_DIR / _unsent.UNSENT_DIRNAME, unsent_id)
            if path is None:
                return {"ok": False, "reason": "missing", "item": entry}
            late = self._in_flight(unsent_id)
            if late is not None and auto:
                return {"ok": False, "reason": "in_flight", "item": entry}
            try:
                audio_bytes = path.read_bytes()
            except Exception as e:
                _log_to_file(f"[unsent] could not read {unsent_id}: {e}")
                return {"ok": False, "reason": "missing", "item": entry}

            _log_to_file(f"[unsent] sending {unsent_id} again "
                         f"({'automatic' if auto else 'Try again'})")
            run = _pw.DictationRun(f"resend:{unsent_id}")
            run.set_audio_seconds(len(audio_bytes) / 32000.0)
            deadline = _pw.transcribe_deadline_s(run.audio_seconds, self._stt_is_local())
            asr = None
            if late is not None:
                _log_to_file(f"[unsent] {unsent_id}: an earlier request is still running; "
                             f"waiting for its answer instead of sending it again")
                if not late.wait(deadline):
                    asr = _pw.CallResult(_pw.DEADLINE)
                elif late.error is None:
                    asr = _pw.CallResult("ok", value=late.value)
                # That request failed: send the recording again below.
            if asr is None:
                asr = run.call(self._transcribe_with_provenance, audio_bytes,
                               stage=_pw.TRANSCRIBING, deadline=deadline)
                if not asr.ok:
                    self._collect_late_words(unsent_id, asr.late, run.audio_seconds)
            transcript = asr.value[0] if asr.ok and asr.value else ""
            if not asr.ok or not transcript:
                if asr.ok:
                    kind = _unsent.REASON_EMPTY   # it went through, but nothing was heard
                elif asr.status == _pw.DEADLINE:
                    kind = _unsent.REASON_TIMEOUT
                else:
                    kind = _unsent.classify_reason(_unsent.reason_text(asr.error))
                _log_to_file(f"[unsent] {unsent_id} still not sent ({asr.status}, {kind})")
                updated = _unsent.with_attempt(entry, auto=auto, reason=kind)
                if kind == _unsent.REASON_EMPTY:
                    updated["will_retry"] = False
                if self._replace_unsent_entry(unsent_id, updated):
                    notify_js_item_updated(unsent_id, updated)
                return {"ok": False, "reason": kind, "item": updated}
            return self._fill_unsent_card(unsent_id, entry, path, asr.value,
                                          run.audio_seconds)

    def _tidy_transcript(self, transcript: str, info: dict, audio_seconds: float,
                         label: str, style: bool = True, app_context=None):
        """The words a recording sent again is turned into: the Vocabulary,
        what the speech cost, the clean-up (or none, when it is off), the
        style for the kind of app it was dictated in and the snippets, as a
        dictation gets (but never pasted, and never with the email signature,
        which is for a paste). Used by Try again on a Not sent card and by
        "Redo this take". ``label`` names the step for the watchdog;
        ``app_context`` is the app the take was dictated in, if its entry
        recorded one (the clean-up is told, as for a dictation).

        Returns (transcript, styled, vocab_changes, stt, cleanup, style): the
        words as heard (after the Vocabulary), as cleaned up, what the
        Vocabulary changed, who heard and who tidied them, and the style the
        words were finished in (``""`` for none)."""
        vocab_changes = []
        try:
            from transcribe_whisper import load_vocab, load_sounds_like, apply_vocab_changes
            vocab = load_vocab()
            if vocab:
                sounds = load_sounds_like(vocab)
                transcript, vocab_changes = (
                    apply_vocab_changes(transcript, vocab, sounds) if sounds
                    else apply_vocab_changes(transcript, vocab))
        except Exception as e:
            _log_to_file(f"[unsent] vocabulary step skipped: {e}")
        provider = _heard_by(info)
        record_usage_safely("whisper", duration_seconds=audio_seconds, provider=provider)

        styled = ""
        cleanup = ""
        settings = self._read_settings()
        # A recording that is only a snippet's trigger is that snippet, as in
        # _process: no clean-up, and its text is not searched for triggers.
        whole_snippet = self._whole_snippet(transcript)
        if whole_snippet is not None:
            styled = whole_snippet
            cleanup = "snippet"
        elif style and (plus := self._plus_words(transcript, info, settings)) is not None:
            # Through Waffler Plus, as in _process: its text is the clean-up.
            styled, cleanup = plus[0], "plus"
        elif _style_layer.cleanup_is_off(settings) or self._no_cleanup_key(settings):
            # Off (or no key at all), as in _process: the words as heard, no
            # model, in British spelling when that is the person's choice.
            styled = _spelling.apply(transcript.strip(), settings)
            cleanup = _style_layer.PROVIDER_OFF
        elif style:
            run = _pw.DictationRun(label)
            run.local_llm = self._styler_is_local()
            sty = run.call(self.styler.style, transcript, stage=_pw.STYLING,
                           deadline=_pw.style_deadline_s(run.local_llm), app_context=app_context)
            if sty.ok and sty.value and sty.value[0]:
                styled, usage = sty.value
                cleanup = usage.get("provider", "")
                if usage.get("api_used"):
                    record_usage_safely("gpt", input_tokens=usage.get("input_tokens", 0),
                                        output_tokens=usage.get("output_tokens", 0),
                                        provider=usage.get("provider", "openai"))
        if not styled:
            styled = self._unstyled(transcript)
            cleanup = cleanup or "basic_clean"
        style_used = ""
        if whole_snippet is None:
            if cleanup != _style_layer.PROVIDER_OFF:
                styled, style_used = self._style_words(styled, app_context, settings)
            styled = self._apply_snippets(styled)
        return transcript, styled, vocab_changes, (provider or "groq"), cleanup, style_used

    def _fill_unsent_card(self, unsent_id: str, entry: dict, path, asr_value,
                          audio_seconds: float, style: bool = True) -> dict:
        """Speech to text answered for a Not sent recording: tidy the words,
        put them into its card (a normal Journal entry from then on) and
        remove the file. Call with _unsent_lock held."""
        transcript, info = asr_value
        transcript, styled, vocab_changes, stt, cleanup, style_used = self._tidy_transcript(
            transcript, info, audio_seconds, f"fill:{unsent_id}", style,
            app_context=_history_meta.context_of(entry))

        new_item = _unsent.resolved(entry, transcript=transcript, styled=styled)
        if vocab_changes:
            new_item["vocab_changes"] = [[h, u] for h, u in vocab_changes]
        try:
            new_item.update(_history_meta.take_fields(
                speech_seconds=(info or {}).get("last_speech_seconds", 0.0),
                speech_db=(info or {}).get("last_speech_dbfs"),
                language=self._read_settings().get("language", "en"),
                stt=stt, cleanup=cleanup, style=style_used))
        except Exception as e:
            _log_to_file(f"[unsent] take details not kept: {type(e).__name__}")
        if not self._replace_unsent_entry(unsent_id, new_item):
            return {"ok": False, "reason": "not_saved", "item": entry}
        if path is not None:
            try:
                path.unlink()
            except Exception as e:
                _log_to_file(f"[unsent] sent, but {unsent_id} could not be removed: {e}")
        self._unsent_waiting = self._count_unsent()
        _log_to_file(f"[unsent] {unsent_id} sent: {len(styled.split())} words")
        notify_js_item_updated(unsent_id, new_item)
        if self._unsent_waiting == 0 and _tray_state_now == _tray_state.NOT_SENT:
            _set_tray_state(_tray_state.IDLE)
        return {"ok": True, "item": new_item}

    def _replace_history_entry(self, old: dict, new: dict) -> bool:
        """Swap a Journal entry (found by id, else by time and words) for
        ``new``, in one atomic write. True when saved."""
        try:
            with _history_lock:
                history = _load_history_for_update()
                idx = _history_ops.find(history, old.get("id"), old.get("timestamp", ""),
                                        old.get("text", ""))
                if idx < 0:
                    return False
                history[idx] = new
                save_history(history)
            _history_cache.invalidate()
            return True
        except Exception as e:
            _log_to_file(f"[history] entry not replaced ({type(e).__name__}: {e})")
            return False

    def redo_take(self, item_id=None, timestamp="", text="") -> dict:
        """"Redo this take": send an entry's kept recording (src/recent_audio.py)
        through speech to text and the clean-up again, and put the new words
        in its place. Like Try again on a Not sent card, nothing is pasted,
        and it fails the same way (no connection, a block, a limit, the
        watchdog's deadline). If it does, or nothing is heard, the entry
        is left as it was. The old words are kept for Undo for a few seconds.

        Returns {"ok": True, "item", "undo"} or {"ok": False, "reason"}.
        """
        # Never alongside a dictation or a spoken command: they share the
        # speech and clean-up clients (the drain of Not sent cards leaves them
        # alone the same way).
        if self._dictation_busy():
            return {"ok": False, "reason": "busy"}
        # One resend at a time, whichever kind.
        if not self._unsent_lock.acquire(timeout=2.0):
            return {"ok": False, "reason": "busy"}
        try:
            try:
                history = load_history()
            except Exception:
                history = []
            idx = _history_ops.find(history, item_id, timestamp, text)
            if idx < 0 or history[idx].get("failed") or not _history_meta.is_dictation(history[idx]):
                return {"ok": False, "reason": "not_found"}     # a rewrite or a command has no take to redo
            entry = history[idx]
            path = _recent_audio.resolve(DATA_DIR, entry.get("audio"))
            if path is None:
                return {"ok": False, "reason": "missing"}
            try:
                audio_bytes = path.read_bytes()
            except Exception as e:
                _log_to_file(f"[redo] could not read the recording: {e}")
                return {"ok": False, "reason": "missing"}

            _log_to_file("[redo] sending a kept recording again")
            run = _pw.DictationRun(f"redo:{path.name}")
            run.set_audio_seconds(len(audio_bytes) / 32000.0)
            asr = run.call(self._transcribe_with_provenance, audio_bytes,
                           stage=_pw.TRANSCRIBING,
                           deadline=_pw.transcribe_deadline_s(run.audio_seconds,
                                                              self._stt_is_local()))
            transcript = asr.value[0] if asr.ok and asr.value else ""
            if not asr.ok or not transcript:
                if asr.ok:
                    kind = _unsent.REASON_EMPTY      # it went through, nothing was heard
                elif asr.status == _pw.DEADLINE:
                    kind = _unsent.REASON_TIMEOUT
                else:
                    kind = _unsent.classify_reason(_unsent.reason_text(asr.error))
                _log_to_file(f"[redo] not done ({asr.status}, {kind}); the entry is as it was")
                return {"ok": False, "reason": kind}
            info = asr.value[1]
            transcript, styled, changes, stt, cleanup, style_used = self._tidy_transcript(
                transcript, info, run.audio_seconds, f"redo:{path.name}",
                app_context=_history_meta.context_of(entry))
            new_item = _history_meta.redone_entry(
                entry, transcript=transcript, styled=styled, vocab_changes=changes,
                redone_at=datetime.now().isoformat(timespec="seconds"),
                speech_seconds=(info or {}).get("last_speech_seconds", 0.0),
                speech_db=(info or {}).get("last_speech_dbfs"),
                language=self._read_settings().get("language", "en"),
                stt=stt, cleanup=cleanup, style=style_used)
            if not self._replace_history_entry(entry, new_item):
                return {"ok": False, "reason": "not_saved"}
            token = _history_ops.SHELF.put(_history_ops.REPLACED, entry, replaced_by=new_item)
            self.swap_last_text(_history_meta.final_text(entry), _history_meta.words_of(new_item))
            _log_to_file(f"[redo] done: {len(styled.split())} words")
            return {"ok": True, "item": dict(new_item, can_redo=True), "undo": token}
        finally:
            self._unsent_lock.release()

    # ── Answers that arrive after Waffler stopped waiting ─────────────────
    # DictationRun.call stops waiting at a deadline or a choice, but the step
    # runs on until its own timeout (at least 60 s for a speech request, past
    # the 45 s deadline). A speech request answered then has been billed, and
    # its words used to be thrown away while the automatic resend sent (and
    # billed) the same audio again.

    def _in_flight(self, unsent_id: str):
        """The request still running for this recording, or None."""
        with self._in_flight_lock:
            late = self._unsent_in_flight.get(unsent_id)
        return late if late is not None and not late.done else None

    def _collect_late_words(self, unsent_id: str, late, audio_seconds: float):
        """Keep a speech request Waffler stopped waiting for. While it runs
        nothing sends this recording again, and the words it brings back go
        into the recording's Not sent card."""
        if not unsent_id or late is None:
            return
        with self._in_flight_lock:
            self._unsent_in_flight[unsent_id] = late
        late.when_done(lambda value, error: self._late_words_arrived(
            unsent_id, late, value, error, audio_seconds))

    def _late_words_arrived(self, unsent_id: str, late, value, error,
                            audio_seconds: float):
        """The request finished after Waffler had stopped waiting for it."""
        try:
            if error is not None:
                _log_to_file(f"[unsent] the late request for {unsent_id} failed too "
                             f"({type(error).__name__}); the card stays")
                return
            with self._unsent_lock:
                try:
                    history = load_history()
                except Exception:
                    history = []
                _idx, entry = _unsent.find_entry(history, unsent_id)
                if entry is None:
                    _log_to_file(f"[unsent] words for {unsent_id} arrived after its card "
                                 f"was sent or deleted")
                    return
                transcript = value[0] if value else ""
                if not transcript:
                    # It was heard, and nothing was said: don't pay to send it again.
                    updated = _unsent.with_attempt(entry, auto=False,
                                                   reason=_unsent.REASON_EMPTY)
                    updated["will_retry"] = False
                    if self._replace_unsent_entry(unsent_id, updated):
                        notify_js_item_updated(unsent_id, updated)
                    self._unsent_waiting = self._count_unsent()
                    _log_to_file(f"[unsent] the late request for {unsent_id} heard no words")
                    return
                path = _unsent.resolve_file(DATA_DIR / _unsent.UNSENT_DIRNAME, unsent_id)
                # The clean-up never competes with a dictation for the styler:
                # while one is running, the words go in as said.
                busy = self._dictation_busy()
                result = self._fill_unsent_card(unsent_id, entry, path, value,
                                                audio_seconds, style=not busy)
                if result.get("ok"):
                    _log_to_file(f"[unsent] {unsent_id}: the late answer filled its card")
        except Exception as e:
            _log_to_file(f"[unsent] late answer for {unsent_id} not used "
                         f"({type(e).__name__}: {e})")
        finally:
            with self._in_flight_lock:
                if self._unsent_in_flight.get(unsent_id) is late:
                    del self._unsent_in_flight[unsent_id]

    def _keep_late_recording(self, value, error, press_id=None):
        """stop() returned after the dictation stopped waiting for it (see
        _process): keep the finished recording as Not sent, and send it.
        ``press_id`` is the take's, whose copy on disk (src/take_spool.py)
        goes once the recording is kept, or found to hold nothing; with no
        recording at all it stays, for the next start to bring back."""
        if error is not None or not value:
            why = f" ({type(error).__name__})" if error is not None else ""
            _log_to_file(f"[pipeline] the slow stop ended without a recording{why}")
            return
        try:
            speech = _speech_seconds(value)
        except Exception:
            speech = _MIN_TAP_SPEECH_S     # can't tell: keep it rather than lose it
        if speech < _MIN_TAP_SPEECH_S:
            _log_to_file("[pipeline] the slow stop's recording has no speech in it; not kept")
            if press_id is not None:
                self._discard_take_spool(press_id)
            return
        uid = self._handle_failed_transcription(value, _unsent.REASON_STUCK, toast=False)
        if not uid:
            return
        if press_id is not None:
            self._discard_take_spool(press_id)
        _log_to_file(f"[pipeline] the slow stop's recording is kept as {uid}")
        if not self.is_recording and not self._watchdog.active():
            _set_tray_state(_tray_state.NOT_SENT)
        self._drain_unsent_soon("a recording that was slow to stop was kept")

    def delete_unsent(self, unsent_id: str) -> dict:
        """Delete a Not sent recording and its Journal card."""
        # A resend holds this lock for as long as the provider takes; the
        # card should not freeze behind it, so say it is busy instead.
        if not self._unsent_lock.acquire(timeout=2.0):
            return {"ok": False, "reason": "busy"}
        try:
            if not _unsent.is_valid_id(unsent_id):
                return {"ok": False, "reason": "not_found"}
            path = _unsent.resolve_file(DATA_DIR / _unsent.UNSENT_DIRNAME, unsent_id)
            removed = self._replace_unsent_entry(unsent_id, None)
            if path is not None:
                try:
                    path.unlink()
                except Exception as e:
                    _log_to_file(f"[unsent] could not delete {unsent_id}: {e}")
                    return {"ok": False, "reason": "locked"}
            if removed or path is not None:
                self._unsent_waiting = self._count_unsent()
                _log_to_file(f"[unsent] {unsent_id} deleted by the user")
                return {"ok": True}
            return {"ok": False, "reason": "not_found"}
        finally:
            self._unsent_lock.release()

    def _drain_unsent(self, why: str, ignore_backoff: bool = False):
        """Send waiting recordings again, oldest first, within the limits in
        src/unsent.py. Stops at the first one the provider still refuses, so
        a service that is down is not hammered. Never runs while a dictation
        is recording or being processed."""
        if not self._drain_lock.acquire(blocking=False):
            return
        try:
            try:
                history = load_history()
            except Exception:
                return
            waiting = _unsent.pending(history, DATA_DIR / _unsent.UNSENT_DIRNAME,
                                      include_cancelled=False)
            self._unsent_waiting = len(waiting)
            # One still on its way (a request Waffler stopped waiting for) is
            # left to that request: sending it again would pay for it twice.
            due = [uid for uid, entry, _p in waiting
                   if _unsent.auto_retry_due(entry, ignore_backoff=ignore_backoff)
                   and self._in_flight(uid) is None]
            if not due:
                return
            _log_to_file(f"[unsent] {len(due)} recording(s) to send again ({why})")
            for uid in due:
                if self._dictation_busy():
                    _log_to_file("[unsent] a dictation started; sending the rest later")
                    return
                result = self.resend_unsent(uid, auto=True)
                if not result.get("ok") and result.get("reason") in (
                        _unsent.REASON_OFFLINE, _unsent.REASON_BLOCKED,
                        _unsent.REASON_TIMEOUT, _unsent.REASON_RATE_LIMITED):
                    return
        except Exception as e:
            _log_to_file(f"[unsent] drain failed ({type(e).__name__}: {e})")
        finally:
            self._drain_lock.release()

    def _drain_unsent_soon(self, why: str):
        """Start a drain in the background, if anything is waiting. The
        provider just answered, so the usual wait between tries is skipped
        (the limit on tries still applies)."""
        if self._unsent_waiting <= 0:
            return
        threading.Thread(target=self._drain_unsent, args=(why,),
                         kwargs={"ignore_backoff": True}, daemon=True,
                         name="UnsentDrainNow").start()

    def _unsent_drain_loop(self):
        """Every 30 s, while recordings are waiting, try the ones that are
        due. History is only read when the count says something waits."""
        time.sleep(20)
        while True:
            try:
                if self._unsent_waiting > 0 and not self._dictation_busy():
                    self._drain_unsent("the regular check")
            except Exception as e:
                _log_to_file(f"[unsent] check failed: {e}")
            time.sleep(30)

    def _apply_snippets(self, text: str) -> str:
        """Replace snippet triggers in ``text`` with their expansions
        (src/snippets.py). Never fatal: a snippets file that can't be read
        leaves the text as it is."""
        try:
            return _snippets.apply(text, _snippets.load(DATA_DIR / "snippets.json"))
        except Exception as e:
            _log_to_file(f"[snippets] not applied ({type(e).__name__}: {e})")
            return text

    def _whole_snippet(self, text: str):
        """The expansion when the whole dictation is one snippet's trigger
        (any case, any punctuation), else None. That dictation is pasted as
        the snippet and is not sent to the clean-up: there is nothing to
        clean up, and a model must not rephrase a signature."""
        try:
            return _snippets.whole_utterance(text, _snippets.load(DATA_DIR / "snippets.json"))
        except Exception as e:
            _log_to_file(f"[snippets] not checked ({type(e).__name__}: {e})")
            return None

    # ── The Style section (src/style_layer.py, src/style_post.py) ─────────

    def _style_words(self, text: str, ctx, settings=None):
        """``(text, style)``: the style Settings, Style has for the kind of app
        the words are for, applied as code after the clean-up, and the style
        that was applied (``""`` for Auto, and for text or a language the rules
        do not style). Not for a snippet (the caller never asks) and not when
        the clean-up is off. Never fatal: a style that cannot be applied leaves
        the words as they are."""
        try:
            s = settings if isinstance(settings, dict) else self._read_settings()
            category = getattr(ctx, "category", "") or "other"
            if _style_layer.style_for(s, category) == _style_layer.AUTO:
                return text, ""      # today's behaviour: nothing is read, nothing runs
            language = _languages.effective(s.get("language"))
            from transcribe_whisper import load_vocab
            return _style_layer.finish_style(text, settings=s, category=category, language=language,
                                             protected_words=load_vocab())
        except Exception as e:
            _log_to_file(f"[style] not applied ({type(e).__name__})")
            return text, ""

    def _signature_reader(self, run, ctx):
        """The function the signature decision calls to see the text before the
        cursor: ``read(chars)`` gives that text, ``""`` for an empty field,
        None when it could not be read, or FIELD_MOVED when another app is in
        front now. The one place Waffler reads the field around the cursor, and
        only when the email signature is on and everything else says yes. The
        read goes through the watchdog run; what it finds is compared with the
        signature and dropped, never stored or logged."""
        def _same_app(front):
            if ctx.bundle_id and front.bundle_id:
                return ctx.bundle_id.lower() == front.bundle_id.lower()
            return bool(ctx.name and front.name) and ctx.name.lower() == front.name.lower()

        def read(chars):
            def _read():
                front = _text_context.frontmost_app(read_title=False)
                if front.known and not _same_app(front):
                    return _style_layer.FIELD_MOVED
                before, _after = _text_context.get_text_around_cursor(
                    chars, _style_layer.FIELD_READ_TIMEOUT_S)
                return before
            got = run.call(_read, stage=_pw.STYLING, deadline=_style_layer.FIELD_READ_DEADLINE_S)
            return got.value if got.ok else None
        return read

    def _add_signature(self, run, text: str, ctx, settings=None, snippet: bool = False):
        """``(text, added)``: ``text`` with the email signature under it when
        Settings, Style has one, the app is an email app, the dictation is the
        start of a message and the signature is not there yet (see
        src/style_layer.py decide_signature). Never for a snippet. Never
        fatal."""
        try:
            s = settings if isinstance(settings, dict) else self._read_settings()
            sig = _style_layer.signature_settings(s)
            if not sig["enabled"] or not sig["text"]:
                return text, False
            key = (ctx.bundle_id or ctx.name or "").strip().lower()
            choice = _style_layer.decide_signature(
                settings=s, category=ctx.category, text=text, snippet=snippet,
                read_before=self._signature_reader(run, ctx), app_key=key,
                memory=self._signature_memory)
            if choice.reason not in (_style_layer.REASON_NOT_EMAIL, _style_layer.REASON_DISABLED):
                _log_to_file(f"[signature] {choice.reason}")
            if not choice.add:
                return text, False
            self._signature_memory.note(key)
            return _style_layer.with_signature(text, sig["text"]), True
        except Exception as e:
            _log_to_file(f"[signature] not added ({type(e).__name__})")
            return text, False

    def start_hotkey(self):
        """Start the hotkey listener — platform-specific."""
        try:
            # Load configured keys from settings
            keys = None
            cancel_key = None
            double_tap = False
            try:
                sf = DATA_DIR / "settings.json"
                if sf.exists():
                    stored = json.loads(sf.read_text(encoding="utf-8-sig"))
                    keys = stored.get("hotkey_keys")
                    cancel_key = _action_hotkeys.cancel_key_of(stored)      # Esc unless an F key was chosen
                    double_tap = _double_tap.enabled(stored)                # off unless switched on
            except Exception:
                pass

            if _platform.system() == "Windows":
                _log_to_file("Creating WindowsHotkeyListener...")
                self.hotkey_listener = WindowsHotkeyListener(
                    on_press=self.on_hotkey_press,
                    on_release=self.on_hotkey_release,
                    on_cancel=self._on_hotkey_cancel,   # Esc (see its docstring)
                    keys=keys,
                    on_lock=self._on_hands_free_lock,
                    cancel_key=cancel_key,
                    double_tap=double_tap,
                )
            else:
                _log_to_file(f"Creating SmartHotkeyListener with keys: {keys}")
                self.hotkey_listener = SmartHotkeyListener(
                    on_press=self.on_hotkey_press,
                    on_release=self.on_hotkey_release,
                    on_cancel=self._on_hotkey_cancel,   # Esc (see its docstring)
                    keys=keys,
                    on_lock=self._on_hands_free_lock,
                    cancel_key=cancel_key,
                    double_tap=double_tap,
                )
            # The action shortcuts, those that are on. Before start(): on a Mac
            # they listen through this listener's tap, and on Windows start()
            # does not return until the hook ends.
            self.apply_transform_settings()
            self.apply_command_settings()
            self.apply_last_result_shortcuts()
            self.apply_meeting_tap()             # two taps: a meeting (the listener may be new)
            _log_to_file("Calling hotkey.start()...")
            self.hotkey_listener.start()
            if _platform.system() == "Darwin":
                # A permission taken away leaves a listener that gets no key,
                # so the check at key-down never sees it: watch it from here.
                threading.Thread(target=self._watch_listener, daemon=True,
                                 name="ListenerWatch").start()
            self.hotkey_listener.join()
        except Exception as e:
            _log_to_file(f"start_hotkey CRASHED: {e}")
            import traceback
            traceback.print_exc()
            heading, body = _user_messages.SHORTCUT_NOT_STARTED
            self._show_toast_safe("error", heading, body, buttons=[
                {"label": "Restart Waffler", "action": _pill.RESTART_ACTION, "kind": "primary"},
                {"label": "Dismiss", "action": "dismiss", "kind": "secondary"}])


# ── System Tray ──────────────────────────────────────────────────────
_tray_icon = None
_window_ref = None
_should_quit = False

# macOS NSStatusItem strong refs — set by _create_mac_menubar_icon().
# Held at module scope so PyObjC's garbage collector doesn't reclaim them
# once the constructor function returns (without these, the menu bar icon
# silently disappears after a GC cycle).
_mac_menubar_status_item = None
_mac_menubar_target = None
_mac_menubar_menu = None

# Dock-reopen support. When the window is closed it hides to the menu bar
# (v3.14.52) and the app keeps running. _window_hidden tracks that state so
# the activation observer below knows to bring the window back when the user
# clicks the Dock icon. _mac_reopen_observer holds the observer (strong ref
# so PyObjC doesn't GC it, same pattern as the menu-bar refs above).
_window_hidden = False
_mac_reopen_observer = None
# A start at sign-in (--hidden) keeps the window hidden. macOS can still
# activate the app while it launches, which the Dock-reopen handler would
# read as a Dock click; activations before this monotonic time are ignored.
_HIDDEN_START_GRACE_S = 5.0
_hidden_start_until = 0.0


def _reopen_should_show(window_hidden: bool, now: float, hidden_start_until: float) -> bool:
    """Whether an app activation should bring the hidden window back."""
    return bool(window_hidden) and now >= hidden_start_until


# "Paste last / Copy last transcript" menu bar items (macOS): (paste, copy).
_mac_last_items = None
# "Transform selected text" (macOS): shown only while Transforms is on.
_mac_transform_item = None


def _transform_async():
    """Menu bar or tray: rewrite the selected text. Off the menu's thread; the
    run itself is on another (the menu thread must never wait for a model)."""
    if _pipeline is not None:
        threading.Thread(target=_pipeline.run_transform, args=("menu",), daemon=True,
                         name="TransformMenu").start()


def _transforms_enabled() -> bool:
    """Is Transforms on? For the menu, read just as it opens. False if the
    app is not ready or settings.json cannot be read."""
    try:
        return bool(_pipeline is not None and _pipeline.transforms_enabled())
    except Exception:
        return False


def _refresh_transform_item():
    """Show or hide "Transform selected text". On the main thread, just
    before the menu opens (its delegate)."""
    if _mac_transform_item is not None:
        _mac_transform_item.setHidden_(not _transforms_enabled())


def _paste_last_async():
    """Menu bar or tray: paste the last transcript, off the menu's thread (the
    safe paste waits a second or so for the app in front)."""
    if _pipeline is not None:
        threading.Thread(target=_pipeline.paste_last, daemon=True, name="PasteLast").start()


def _copy_last_async():
    if _pipeline is not None:
        threading.Thread(target=_pipeline.copy_last, daemon=True, name="CopyLast").start()


def _last_transcript_menu():
    """(paste line, copy line, enabled) for the menu: the word count of the
    last result, never its text (menus show on screen shares). Both lines
    plain and disabled while there is none, or the app is not ready."""
    try:
        if _pipeline is not None:
            return _pipeline.last_transcript_titles()
    except Exception as e:
        _log_to_file(f"[menu] last transcript not read ({type(e).__name__})")
    return last_transcript_title("Paste", 0), last_transcript_title("Copy", 0), False


def _refresh_last_transcript_items():
    """Set the two menu bar lines from the last result. On the main thread:
    just before the menu opens (its delegate), and when the result changes."""
    if not _mac_last_items:
        return
    paste_item, copy_item = _mac_last_items
    paste_title, copy_title, enabled = _last_transcript_menu()
    paste_item.setTitle_(paste_title)
    copy_item.setTitle_(copy_title)
    paste_item.setEnabled_(enabled)
    copy_item.setEnabled_(enabled)


def _refresh_tray_menu():
    """The last result changed: update the menu's lines. The Mac menu also
    refreshes just before it opens; pystray builds the Windows menu once, so
    it is rebuilt here. Never raises."""
    try:
        if _platform.system() == "Windows":
            if _tray_icon is not None:
                _tray_icon.update_menu()
        elif _platform.system() == "Darwin" and _mac_last_items:
            from PyObjCTools import AppHelper
            AppHelper.callAfter(_refresh_last_transcript_items)
    except Exception:
        pass


def _create_tray_icon():
    """Create a status-area icon so the app can run in background.
    Windows: pystray system tray icon.
    Mac: rumps menu-bar icon (top-right, next to Wi-Fi/battery).
    """
    if _platform.system() == "Darwin":
        return bool(_create_mac_menubar_icon())
    if _platform.system() == "Windows":
        return bool(_create_windows_tray_icon())
    return False


def _create_mac_menubar_icon():
    """Create a macOS menu bar icon — must be called on the MAIN THREAD
    BEFORE webview.start() blocks the NSRunLoop.

    Uses NSStatusBar / NSStatusItem directly via PyObjC instead of rumps,
    because rumps wants to own the NSApplication (its `app.run()` calls
    NSApplication.shared().run()), which collides head-on with pywebview's
    own NSApp event loop and produces NSInternalInconsistencyException.

    NSStatusItem attaches to whatever NSApp is already running. Once
    registered, the menu's action callbacks are dispatched by the existing
    NSRunLoop — the same one pywebview uses — so menu clicks work
    cooperatively while the app's window is open, hidden, or even fully
    closed. That makes "close the window → app keeps running, click menu
    bar to bring it back" finally work on Mac.
    """
    global _tray_icon, _mac_menubar_status_item, _mac_menubar_target, _mac_menubar_menu
    global _mac_last_items, _mac_transform_item

    try:
        from AppKit import (
            NSStatusBar, NSImage, NSMenu, NSMenuItem, NSVariableStatusItemLength,
        )
        from Foundation import NSObject
        import objc

        # 1) Resolve the menu bar icon. We prefer a *template* image
        # (monochrome PNG with template=true) because that's the macOS
        # convention — it auto-renders correctly in both light and dark
        # menu-bar modes. Fall back to the regular icon if the template
        # asset isn't found.
        icon_path = PROJECT_ROOT / "menubar_icon_template.png"
        is_template = True
        if not icon_path.exists() and hasattr(sys, '_MEIPASS'):
            icon_path = Path(sys._MEIPASS) / "menubar_icon_template.png"
        if not icon_path.exists():
            icon_path = Path(sys.executable).parent / "_internal" / "menubar_icon_template.png"
        if not icon_path.exists():
            # Fall back to full-color icon
            is_template = False
            icon_path = PROJECT_ROOT / "icon.icns"
            if not icon_path.exists() and hasattr(sys, '_MEIPASS'):
                icon_path = Path(sys._MEIPASS) / "icon.icns"
            if not icon_path.exists():
                icon_path = Path(sys.executable).parent / "_internal" / "icon.icns"

        # 2) Create the status item with variable length (so the icon
        # determines its width, not a hardcoded square).
        status_bar = NSStatusBar.systemStatusBar()
        status_item = status_bar.statusItemWithLength_(NSVariableStatusItemLength)

        button = status_item.button()
        if icon_path.exists() and button is not None:
            ns_image = NSImage.alloc().initWithContentsOfFile_(str(icon_path))
            if ns_image is not None:
                # Resize to fit the menu bar (NSStatusBar height ≈ 22pt;
                # 18×18 leaves a touch of padding and matches Slack /
                # Discord menu-bar icons).
                ns_image.setSize_((18, 18))
                ns_image.setTemplate_(is_template)
                button.setImage_(ns_image)
            else:
                # Image load failed — fall back to a textual indicator
                # so the menu is at least findable.
                button.setTitle_("🧇")
        elif button is not None:
            button.setTitle_("🧇")

        # 3) Action-handler NSObject. The selectors look weird (snake-case
        # turned into camelCase with trailing colon and underscore) — that's
        # how PyObjC maps Python identifiers to Objective-C selectors. The
        # underscore at the end of e.g. `show_` becomes the `:` in the
        # Objective-C selector `show:`, marking it as taking one argument
        # (the sender).
        class WafflerMenuTarget(NSObject):
            def show_(self, _sender):  # noqa: N802 — Cocoa selector form
                _tray_show_window()

            def pasteLast_(self, _sender):  # noqa: N802
                _paste_last_async()

            def copyLast_(self, _sender):  # noqa: N802
                _copy_last_async()

            def transformSelected_(self, _sender):  # noqa: N802
                _transform_async()

            def checkForUpdates_(self, _sender):  # noqa: N802
                _tray_check_for_updates()

            def menuNeedsUpdate_(self, _menu):  # noqa: N802 — NSMenuDelegate
                # Just before the menu opens: the word count of the last result.
                try:
                    _refresh_last_transcript_items()
                    _refresh_transform_item()
                except Exception as e:
                    _log_to_file(f"menu refresh failed: {type(e).__name__}")

            def meeting_(self, _sender):  # noqa: N802
                threading.Thread(target=lambda: _pipeline and _pipeline._on_meeting_double_tap(),
                                 daemon=True, name="MeetingMenu").start()

            def checkMeeting_(self, _sender):  # noqa: N802 — Check before a meeting (src/preflight.py)
                _preflight_open("menu")

            def factoryReset_(self, _sender):  # noqa: N802
                _perform_factory_reset()

            def quit_(self, _sender):  # noqa: N802
                _tray_quit()

        target = WafflerMenuTarget.alloc().init()

        # 4) Build the menu. Each item references the target + a selector
        # by name. The empty string key-equivalent means "no keyboard
        # shortcut" — menu-bar shortcuts in a non-frontmost app are
        # finicky on macOS so we leave them off rather than ship a
        # half-broken shortcut.
        menu = NSMenu.alloc().init()
        # The paste last / copy last lines are enabled and titled by hand
        # (menuNeedsUpdate_), not by the system's validation.
        menu.setAutoenablesItems_(False)
        menu.setDelegate_(target)

        item_show = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            "Show Waffler", b"show:", ""
        )
        item_show.setTarget_(target)
        menu.addItem_(item_show)

        item_meeting = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            "Start or finish a meeting", b"meeting:", ""
        )
        item_meeting.setTarget_(target)
        menu.addItem_(item_meeting)

        # Check before a meeting: the window comes up on the check.
        item_check = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            "Check before a meeting…", b"checkMeeting:", ""
        )
        item_check.setTarget_(target)
        menu.addItem_(item_check)

        menu.addItem_(NSMenuItem.separatorItem())

        # Paste last / copy last transcript. The title carries a word count,
        # never the text: menus are visible on screen shares.
        item_paste_last = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            last_transcript_title("Paste", 0), b"pasteLast:", ""
        )
        item_paste_last.setTarget_(target)
        item_paste_last.setEnabled_(False)
        menu.addItem_(item_paste_last)

        item_copy_last = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            last_transcript_title("Copy", 0), b"copyLast:", ""
        )
        item_copy_last.setTarget_(target)
        item_copy_last.setEnabled_(False)
        menu.addItem_(item_copy_last)

        # Transform selected text (beta): rewrite the selection in the app in
        # front. Hidden until Transforms is switched on in Settings; the menu
        # delegate shows it as the menu opens.
        item_transform = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            "Transform selected text", b"transformSelected:", ""
        )
        item_transform.setTarget_(target)
        item_transform.setHidden_(True)
        menu.addItem_(item_transform)

        menu.addItem_(NSMenuItem.separatorItem())

        item_update = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            "Check for Updates...", b"checkForUpdates:", ""
        )
        item_update.setTarget_(target)
        menu.addItem_(item_update)

        item_reset = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            "Factory Reset...", b"factoryReset:", ""
        )
        item_reset.setTarget_(target)
        menu.addItem_(item_reset)

        menu.addItem_(NSMenuItem.separatorItem())

        item_quit = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            "Quit Waffler", b"quit:", ""
        )
        item_quit.setTarget_(target)
        menu.addItem_(item_quit)

        status_item.setMenu_(menu)

        # 5) Hold strong references on module-level globals so PyObjC's
        # garbage collector doesn't reclaim them once this function
        # returns. Without these, the menu-bar icon vanishes after a
        # garbage-collection cycle.
        _mac_last_items = (item_paste_last, item_copy_last)
        _mac_transform_item = item_transform
        _mac_menubar_status_item = status_item
        _mac_menubar_target = target
        _mac_menubar_menu = menu
        _tray_icon = status_item  # legacy global for _tray_quit() etc.

        _log_to_file("Mac menu bar (NSStatusItem) installed")
        return True
    except Exception as e:
        _log_to_file(f"Mac menu bar error: {e}")
        return False


def _create_windows_tray_icon():
    """Create a Windows system tray icon — bypasses pystray's image pipeline.

    pystray normally converts PIL Image → temp ICO file → LoadImage.
    We monkeypatch _assert_icon_handle to load the HICON directly from
    icon.ico via Win32 LoadImageW, which is the same proven approach
    that works for the window title bar icon.

    Returns True when the icon is up. main() only lets the close button
    hide the window, and a sign-in start begin hidden, when it is: without
    a tray icon a hidden window could only be ended in Task Manager.
    """
    global _tray_icon
    try:
        import pystray
        from pystray._util import win32 as pw32
        from PIL import Image
        import types

        _ico_path = _app_icon_path()
        if _ico_path is None:
            _log_to_file("icon.ico not found for tray icon")
            return False

        _log_to_file(f"Tray icon: using {_ico_path}")
        ico_str = str(_ico_path)
        probe = pw32.LoadImage(None, ico_str, pw32.IMAGE_ICON, 0, 0,
                               pw32.LR_DEFAULTSIZE | pw32.LR_LOADFROMFILE)
        if not probe:
            _log_to_file(f"Tray icon: Windows could not load {_ico_path.name}")
            return False
        try:
            import ctypes
            ctypes.windll.user32.DestroyIcon(probe)
        except Exception:
            pass

        # We still need a PIL Image for pystray's constructor (it stores it),
        # but we'll bypass its ICO serialization when creating the HICON.
        img = Image.open(ico_str).convert('RGBA')

        # Paste last / copy last transcript, with a word count and never the
        # text. pystray calls the text and enabled functions when it (re)builds
        # the menu: _refresh_tray_menu does that when the last result changes.
        menu = pystray.Menu(
            pystray.MenuItem("Show Waffler", _tray_show_window, default=True),
            pystray.MenuItem("Start or finish a meeting",
                             lambda icon=None, item=None: threading.Thread(
                                 target=lambda: _pipeline and _pipeline._on_meeting_double_tap(),
                                 daemon=True, name="MeetingMenu").start()),
            pystray.MenuItem("Check before a meeting",
                             lambda icon=None, item=None: _preflight_open("menu")),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(lambda item=None: _last_transcript_menu()[0],
                             lambda icon=None, item=None: _paste_last_async(),
                             enabled=lambda item=None: _last_transcript_menu()[2]),
            pystray.MenuItem(lambda item=None: _last_transcript_menu()[1],
                             lambda icon=None, item=None: _copy_last_async(),
                             enabled=lambda item=None: _last_transcript_menu()[2]),
            # Transform selected text (beta), only while Transforms is on.
            pystray.MenuItem("Transform selected text",
                             lambda icon=None, item=None: _transform_async(),
                             visible=lambda item=None: _transforms_enabled()),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Check for updates", _tray_check_for_updates),
            pystray.MenuItem("Quit", _tray_quit),
        )
        _tray_icon = pystray.Icon("Waffler", img, "Waffler", menu)

        # Monkeypatch: replace pystray's _assert_icon_handle so it loads
        # the HICON directly from icon.ico instead of PIL→tempICO→LoadImage.
        def _patched_assert_icon_handle(self):
            if self._icon_handle:
                return
            # _set_tray_state swaps in the "working" icon (an amber dot) while
            # a dictation is processed, and back again afterwards.
            path = getattr(self, "_waffler_ico_override", None) or ico_str
            self._icon_handle = pw32.LoadImage(
                None, str(path), pw32.IMAGE_ICON, 0, 0,
                pw32.LR_DEFAULTSIZE | pw32.LR_LOADFROMFILE)
            if not getattr(self, "_waffler_icon_logged", False):
                self._waffler_icon_logged = True
                _log_to_file(f"Tray HICON loaded direct from .ico: handle={self._icon_handle}")

        _tray_icon._assert_icon_handle = types.MethodType(
            _patched_assert_icon_handle, _tray_icon)

        _tray_icon.run_detached()
        _log_to_file("System tray icon created (patched pipeline)")
        # Make the "working" icon now, off the dictation's path.
        threading.Thread(target=_tray_working_icon_path, daemon=True,
                         name="TrayWorkingIcon").start()
        return True

    except Exception as e:
        _log_to_file(f"Tray icon error: {e}")
        _tray_icon = None
        return False


def _tray_show_window(icon=None, item=None):
    """Show the main window — from the menu bar, tray, Dock reopen, or the
    duplicate-launch focus signal. Clears the hidden flag so the activation
    observer treats the window as visible again."""
    global _window_hidden
    _window_hidden = False
    if _window_ref:
        try:
            _window_ref.show()
            _window_ref.restore()
        except Exception as e:
            _log_to_file(f"Tray show error: {e}")
    notify_js_window_visible(True)


def _preflight_open(origin: str = "menu") -> None:
    """Bring the window up on the check before a meeting: the menu bar or
    tray item, and "Check" on the offer before a calendar meeting
    (src/meeting_assist.py). The window opens the check (ui/preflight.js);
    nothing starts until the person presses Start there. Never raises."""
    try:
        _tray_show_window()
        if not _post_js(f"window.wafflerPreflightOpen && window.wafflerPreflightOpen({json.dumps(str(origin))})"):
            _log_to_file("[check] the window did not take the check")
    except Exception as e:  # noqa: BLE001
        _log_to_file(f"[check] window not brought up: {type(e).__name__}")


if _preflight is not None:
    _preflight.set_opener(_preflight_open)


def _tray_check_for_updates(icon=None, item=None):
    """Menu bar or tray: bring the window up and check for an update there. The
    window does the rest: if one is found its dialog downloads it, installs it and
    opens Waffler again, and if not it says "You're up to date"."""
    _tray_show_window()
    if not _post_js("if (window.checkForUpdatesManual) checkForUpdatesManual();"):
        _log_to_file("[update] the window did not take the check from the menu")


_update_notice = None


def _update_notice_show(offer) -> bool:
    """Say once that ``offer`` (src/update_check.py Offer) is ready: the pill
    with Update, through the notifier like every message, and the Journal's
    notice. True once asked: a notifier that holds it back (it was said in the
    last 20 hours) is not asked again every half minute."""
    import json as _json
    _post_js("window.waffler_update_ready && window.waffler_update_ready(%s)" % _json.dumps(offer.version))
    pipeline = _pipeline
    if pipeline is None:
        return True
    try:
        from src import update_check as _uc
    except ImportError:
        import update_check as _uc
    if not pipeline._toast_allowed(_uc.NOTICE_KIND):
        return True
    heading, body, buttons = _uc.notice_text(offer.version)
    pipeline._show_toast_safe("info", heading, body, buttons=buttons, timeout=30, reposition=True)
    return True


def _update_notice_busy() -> str:
    """Not while a dictation or a meeting is recorded or written up."""
    return _update_would_interrupt(_pipeline) or _safe_stop.busy()


def _start_update_notice() -> None:
    """The check for a newer Waffler made without being asked: a little after
    Waffler opens, then every six hours (src/update_check.py). Never raises."""
    global _update_notice
    try:
        from src import __version__ as _v
        from src import update_check as _uc
        import platform as _plat
        if _update_notice is None:
            _update_notice = _uc.UpdateNotice(_v, _plat.system(), _update_notice_show,
                                              busy=_update_notice_busy, log=_log_to_file)
            _update_notice.start()
    except Exception as e:  # noqa: BLE001
        _log_to_file(f"[update] background check not started: {type(e).__name__}")


def _tray_quit(icon=None, item=None):
    """Actually quit the app: the Mac menu bar's Quit, or the Windows tray's."""
    _quit_from_menu("Quit from the menu bar or tray")


# ── Quitting ──────────────────────────────────────────────────────────
# Every way of quitting runs the same shutdown (src/quit_flow.py), which also
# ends the process outright if it is still running 2 s later, or once a
# meeting has had time to be saved (src/safe_exit.py) when one is running.
_quit_controller = None
_quit_controller_lock = threading.Lock()


def _quit_steps():
    """The shutdown every quit runs, in order. A meeting is saved first, and
    only then may the window go (``_should_quit``)."""
    def save_meeting():
        _safe_stop.run()

    def mark_quitting():
        global _should_quit
        _should_quit = True  # the closing handler now lets the window go

    def stop_tray():
        if not _tray_icon:
            return
        if _platform.system() == "Darwin":
            # The Mac's menu bar item is an NSStatusItem, which has no stop()
            # (that is pystray's, on Windows): it is taken out of the status bar.
            _remove_mac_status_item(_tray_icon)
        else:
            _tray_icon.stop()

    def end_app():
        if _platform.system() == "Darwin":
            # AppKit's terminate: — the route Cmd-Q takes — rather than closing
            # the window and waiting for webview.start() to return and Python
            # to wind down. Queued on the main thread: a quit can be asked from
            # the overlay's reader thread, and from inside AppKit's own
            # applicationShouldTerminate:, where the queued call never runs
            # because AppKit has already ended the process.
            from PyObjCTools import AppHelper
            from AppKit import NSApplication
            AppHelper.callAfter(NSApplication.sharedApplication().terminate_, None)
        elif _window_ref:
            _window_ref.destroy()

    return [("meeting", save_meeting), ("mark quitting", mark_quitting), ("tray", stop_tray),
            ("end app", end_app)]


def _remove_mac_status_item(item):
    """Take the menu bar item out of the status bar, on the main thread (AppKit
    objects are not touched from another), queued before the terminate that
    follows it."""
    from PyObjCTools import AppHelper
    from AppKit import NSStatusBar
    AppHelper.callAfter(lambda: NSStatusBar.systemStatusBar().removeStatusItem_(item))


def _quit_app(reason):
    """Quit Waffler, whoever asked. True the first time, False if already quitting."""
    global _quit_controller
    with _quit_controller_lock:
        if _quit_controller is None:
            _quit_controller = _quit_flow.QuitController(
                _quit_steps(), log=_log_to_file,
                grace_s=lambda: _safe_stop.grace_s(_quit_flow.QUIT_GRACE_S))
    return _quit_controller.quit(reason)


def _quit_from_menu(reason):
    """The menu bar's Quit runs on the main thread: a meeting being saved
    there would freeze Waffler, so the quit runs on a thread of its own."""
    if _safe_stop.busy():
        threading.Thread(target=_quit_app, args=(reason,), daemon=True,
                         name="quit-saving-meeting").start()
        return
    _quit_app(reason)


def _quit_from_appkit(reason):
    """A quit AppKit is asking about (Cmd-Q, the app menu, the Dock, log out,
    AppleScript). True lets the app terminate now.

    With a meeting to save, this terminate is turned down and the quit runs
    on a thread: AppKit waits on the main thread, so saving there would
    freeze the window. Once the meeting is saved the quit's last step asks
    AppKit to terminate again, and with ``_should_quit`` set it goes. A
    second Cmd-Q while the meeting is saved does not cut it short."""
    if _quit_controller is not None and _quit_controller.quitting and not _should_quit:
        return False
    if _safe_stop.busy():
        threading.Thread(target=_quit_app, args=(reason,), daemon=True,
                         name="quit-saving-meeting").start()
        return False
    _quit_app(reason)
    return True


def _on_overlay_quit_request():
    """The overlay process was told to quit from outside (AppleScript, the
    Dock). It is the same executable as the app, so the system can deliver a
    quit meant for Waffler to it. It passes the request here instead of exiting."""
    _quit_app("a quit that reached the overlay (AppleScript or the Dock)")


def _perform_factory_reset():
    """Clear all Waffler data and restart from setup."""
    try:
        import rumps

        # Show confirmation dialog
        response = rumps.alert(
            title="Factory Reset",
            message="This will delete all Waffler data including:\n\n• Recording history\n• Configuration settings\n• Usage statistics\n• Logs\n\nThe app will quit and restart from setup on next launch.\n\nThis cannot be undone.",
            ok="Reset Everything",
            cancel="Cancel"
        )

        if response == 1:  # User clicked "Reset Everything"
            if _pipeline:
                _pipeline.forget_last_result()
            # Clear data directory
            data_dir = DATA_DIR
            if data_dir.exists():
                import shutil
                shutil.rmtree(data_dir)
                _log_to_file("[factory reset] Data directory cleared")
            try:
                LoginItem().disable()
            except Exception:
                pass

            # Show success message
            rumps.alert(
                title="Reset Complete",
                message="All data has been cleared. Waffler will now quit.\n\nOn next launch, you'll go through setup again.",
                ok="Quit Now"
            )

            # Quit the app
            global _should_quit
            _should_quit = True
            rumps.quit_application()

    except Exception as e:
        _log_to_file(f"[factory reset] Error: {e}")
        try:
            import rumps
            rumps.alert(
                title="Reset Failed",
                message=f"Factory reset failed: {e}",
                ok="OK"
            )
        except:
            pass


def _on_window_closing():
    """Intercept window close: hide window, keep running in background.
    Both Mac and Windows have a status icon (menu bar / tray) to restore or quit.
    """
    global _window_hidden
    if _should_quit:
        return True  # Allow close

    # Distinguish a genuine quit from the red-X close. pywebview routes BOTH
    # through this single `closing` event, and since v3.14.52 we return False
    # on a red-X to hide-to-menu-bar. v3.14.66 let a Cmd-Q key-down through;
    # every other quit (the app menu's Quit clicked, the Dock's Quit, log out,
    # `tell application "Waffler" to quit`) still hid the window and cancelled
    # the quit, so the app kept running. Now any close asked from AppKit's
    # applicationShouldTerminate: is a quit, with the key-down and the quit
    # Apple Event checked as well (src/quit_flow.py). A red-X click or Cmd-W
    # comes from the window delegate instead and falls through to hide.
    if _platform.system() == "Darwin":
        in_terminate = cmd_q = quit_event = False
        try:
            in_terminate = _quit_flow.inside_app_terminate()
        except Exception as e:
            _log_to_file(f"[quit] terminate check failed (ignored): {e}")
        try:
            from AppKit import (
                NSApplication, NSEventTypeKeyDown, NSEventModifierFlagCommand,
            )
            ev = NSApplication.sharedApplication().currentEvent()
            if ev is not None and ev.type() == NSEventTypeKeyDown:
                chars = ev.charactersIgnoringModifiers()
                cmd_q = bool(chars and chars.lower() == "q"
                             and (ev.modifierFlags() & NSEventModifierFlagCommand))
        except Exception as e:
            _log_to_file(f"[quit] Cmd-Q detection failed (ignored): {e}")
        try:
            from Foundation import NSAppleEventManager
            ae = NSAppleEventManager.sharedAppleEventManager().currentAppleEvent()
            if ae is not None:
                quit_event = _quit_flow.is_quit_apple_event(ae.eventClass(), ae.eventID())
        except Exception as e:
            _log_to_file(f"[quit] Apple Event check failed (ignored): {e}")
        reason = _quit_flow.quit_reason(in_terminate=in_terminate, cmd_q=cmd_q,
                                        quit_event=quit_event)
        if reason:
            # True: allow the app to actually terminate (after saving a meeting).
            return _quit_from_appkit(reason)

    # Otherwise (red-X) → hide window, keep running in background.
    if _window_ref:
        try:
            _window_ref.hide()
        except Exception:
            pass
    _window_hidden = True
    notify_js_window_visible(False)
    return False  # Prevent close


def _install_mac_reopen_handler():
    """Bring the window back when the user clicks the Dock icon after the
    window was closed to the menu bar.

    Since v3.14.52 the red close-button hides the window instead of quitting;
    the app keeps running with a Dock icon + menu-bar item. But pywebview owns
    the NSApplication delegate and does NOT re-show an orderOut'd window on
    reopen, so clicking the Dock icon did nothing — the ONLY way back was the
    menu-bar 'Show Waffler'. We can't cleanly replace pywebview's delegate, so
    instead we observe NSApplicationDidBecomeActive (posted on a Dock-icon
    click / Cmd-Tab back) and, if the window is currently hidden, bring it
    forward — restoring the standard macOS "click the Dock icon to get the
    window" behaviour. The _window_hidden guard makes a normal activation
    (window already visible) a no-op, so we never fight the user mid-use.
    """
    global _mac_reopen_observer
    try:
        from Foundation import NSObject, NSNotificationCenter
        import objc  # noqa: F401 — ensures the PyObjC bridge is initialised

        class _WafflerReopenObserver(NSObject):
            def appBecameActive_(self, _notification):  # noqa: N802 — Cocoa selector
                if _reopen_should_show(_window_hidden, time.monotonic(), _hidden_start_until):
                    _log_to_file("[reopen] Dock activation with hidden window — showing")
                    _tray_show_window()
                elif _window_hidden:
                    _log_to_file("[reopen] activation while starting hidden at sign-in, ignored")

        obs = _WafflerReopenObserver.alloc().init()
        NSNotificationCenter.defaultCenter().addObserver_selector_name_object_(
            obs,
            b"appBecameActive:",
            "NSApplicationDidBecomeActiveNotification",
            None,
        )
        _mac_reopen_observer = obs  # strong ref — PyObjC would GC it otherwise
        _log_to_file("Mac Dock-reopen handler installed")
        return True
    except Exception as e:
        _log_to_file(f"Mac reopen handler error: {e}")
        return False


# ── Main ──────────────────────────────────────────────────────────────
def _request_input_monitoring_permission():
    """Request Input Monitoring permission on macOS (required for Fn key detection)"""
    try:
        from AppKit import NSEvent
        # Attempt to create a global monitor - this triggers permission prompt
        mask = 4096  # NSEventMaskFlagsChanged
        test_monitor = NSEvent.addGlobalMonitorForEventsMatchingMask_handler_(
            mask,
            lambda event: None
        )
        if test_monitor:
            NSEvent.removeMonitor_(test_monitor)
            _log_to_file("✅ Input Monitoring permission granted")
        else:
            _log_to_file("⚠️  Input Monitoring permission required")
            _log_to_file("   Enable in: System Preferences > Security & Privacy > Input Monitoring")
    except Exception as e:
        _log_to_file(f"⚠️  Could not request Input Monitoring permission: {e}")


def _restore_input_source_shortcuts(why: str) -> None:
    """Put back the input-source shortcuts Waffler switched off, if it did."""
    if _platform.system() != "Darwin":
        return
    try:
        import input_source_popup as _isp
        if _isp.is_on(DATA_DIR):
            r = _isp.restore_and_forget(DATA_DIR)
            _log_to_file(f"[input source] shortcuts put back ({why}): ok={r.get('ok')}")
    except Exception as e:
        _log_to_file(f"[input source] could not put the shortcuts back ({why}): {e}")


def _adopt_legacy_input_source_change():
    """Mac: an older Waffler switched off the input-source shortcuts on every
    launch, with no say. Nothing is changed now unless the person turns on
    "Stop the keyboard-language popup when I hold Fn" in Settings; if an older
    Waffler already changed them, that is recorded once (read only) so the
    switch shows as on and can be undone (src/input_source_popup.py)."""
    try:
        import input_source_popup as _isp
        if _isp.adopt_legacy_change(DATA_DIR):
            _log_to_file("[input source] an older Waffler had turned off the input-source "
                         "shortcuts; Settings shows that and can put them back")
    except Exception as e:
        _log_to_file(f"[input source] legacy check skipped: {e}")


def _keep_hands_free_taps():
    """Start-up, once per data folder: someone who had switched on
    "Double-tap to go hands-free" before two taps could also record a meeting
    keeps their hands-free taps (src/double_tap.py keep_hands_free_taps). Only
    a settings.json that is there and readable is looked at; nothing else is
    written. Never raises."""
    try:
        with _settings_lock:
            sf = DATA_DIR / "settings.json"
            if not sf.exists():
                return
            stored = json.loads(sf.read_text(encoding="utf-8-sig"))
            before = stored.get(_double_tap.MEETING_SETTING) if isinstance(stored, dict) else None
            if _double_tap.keep_hands_free_taps(stored):
                write_json_atomic(sf, stored)
                if stored.get(_double_tap.MEETING_SETTING) is False and before is None:
                    _log_to_file("[double-tap] hands-free taps kept from before meetings: "
                                 "two taps for a meeting is off (Settings, Shortcuts)")
    except Exception as e:
        _log_to_file(f"[double-tap] upgrade check skipped: {type(e).__name__}")


def main():
    global _config, _window_ref, _window_hidden, _hidden_start_until

    # Load config (reads .env from project root via dotenv)
    os.chdir(PROJECT_ROOT)  # so config.yaml and .env are found

    # v3.14.45 — single-instance lock. The 08:31:54 reproduction in the
    # user's app.log showed THREE simultaneous main-mode Waffler.exe
    # processes after an in-app update, each installing its own keyboard
    # hook → Win+Ctrl press fired three on_release callbacks → three
    # _process threads → three pastes per dictation. Root cause was Inno
    # Setup's /RESTARTAPPLICATIONS flag relaunching more processes than
    # Restart Manager had killed. Defence-in-depth at the app layer:
    # acquire a named-mutex lock on Windows / fcntl.flock on POSIX. If
    # any other Waffler main-mode process is already running, exit
    # immediately before touching the pipeline / hotkey listener / audio
    # stream. Crash-safe: the kernel releases the lock on process exit
    # even on hard kill, so the lock can never get stuck.
    #
    # Taken FIRST, before the banner, the update reconciliation and VPN
    # detection. It used to come after them, so a duplicate launch wrote a
    # start-up banner, probed the network adapters and could read (and
    # consume) the pending-update marker meant for the running instance,
    # all before exiting.
    try:
        from src.single_instance import acquire as _acquire_lock, signal_focus_to_existing as _signal_focus
    except ImportError:
        from single_instance import acquire as _acquire_lock, signal_focus_to_existing as _signal_focus
    if not _acquire_lock():
        # v3.14.46 — Slack-style focus-existing-window UX. The second
        # instance signals the first to bring its window to the front
        # (via ~/.waffler-hosted/focus.signal — a polled file the first
        # instance's watcher thread is waiting on) then exits. So a
        # double-click of the Waffler icon while it's already running
        # surfaces the existing window rather than silently doing
        # nothing.
        _log_to_file(
            "[single-instance] another Waffler main-mode process is already "
            "running — signalling it to bring its window to front, then exiting."
        )
        _signal_focus()
        sys.exit(0)

    # A termination signal (kill, a shutdown script) quits the normal way, so
    # a meeting being recorded is saved first, not cut off (src/safe_exit.py).
    _safe_exit.install_signal_handlers(_quit_app, log=_log_to_file)

    # 3.15.1: once, keep the vocabulary fixes this person relied on that
    # 3.15's stricter matcher stopped making (e.g. Whisper's "waffle" for
    # Waffler). Reads app.log before the tidy below may rotate it.
    _vr_flag = DATA_DIR / "vocab_corrections_restored"
    if not _vr_flag.exists():
        try:
            from transcribe_whisper import restore_lost_corrections
            _added = restore_lost_corrections([DATA_DIR / "app.log", DATA_DIR / "app.log.1"])
            if _added:
                # How many, never which: they are the person's words.
                _log_to_file(f"[vocab] kept earlier fixes as 'sounds like' spellings: {len(_added)}")
            _vr_flag.write_text("3.15.1\n", encoding="utf-8")
        except Exception as _e:
            _log_to_file(f"[vocab] restoring earlier fixes failed: {type(_e).__name__}")

    # NVIDIA's libraries that a removal could not delete while they were open
    # (src/gpu_pack.py): gone now, before the speech engine loads them.
    try:
        if _gpu_pack.finish_pending_removal():
            _log_to_file("[gpu-pack] finished removing the graphics card files")
    except Exception as _e:
        _log_to_file(f"[gpu-pack] pending removal failed: {type(_e).__name__}")

    # 3.15 (plan SR9): once, remove the transcript lines that versions before
    # the redaction wrote to app.log, then start a new log when it is over
    # 5 MB; and apply the chosen history retention. Before anything else
    # writes to the log; the result is logged as counts only.
    try:
        _tidy = _privacy.tidy_logs_at_start(DATA_DIR, DATA_DIR / "settings.json",
                                            redact_vocab=_vr_flag.exists())
        if _tidy.get("vocab_redacted"):
            _log_to_file(f"[privacy] {_tidy['vocab_redacted']} old vocabulary line(s) in the logs "
                         f"now give a count, not the words")
        if _tidy.get("scrubbed"):
            _log_to_file(f"[privacy] removed {_tidy['scrubbed']} old transcript line(s) from app.log")
        if _tidy.get("rotated"):
            _log_to_file("[privacy] app.log was over 5 MB: the old one is app.log.1")
    except Exception as _e:
        _log_to_file(f"[privacy] log tidy failed: {type(_e).__name__}")
    try:
        with _history_lock:
            _h = _load_history_for_update()
            _kept = _retain_history(_h, force=True)
            if len(_kept) != len(_h):
                save_history(_kept)
    except Exception as _e:
        _log_to_file(f"[history] retention at start-up failed: {type(_e).__name__}")

    # The usage record is appended to (usage.jsonl), not rewritten.
    threading.Thread(target=_move_old_usage, daemon=True, name="UsageMove").start()
    # A take that Waffler was stopped in the middle of comes back as a
    # Not sent card, before the window first asks for the Journal: one being
    # turned into text (the marker), then one still being recorded (the
    # copy kept on disk while it recorded, src/take_spool.py).
    _recover_spooled_takes(_recover_interrupted_takes())

    # v3.14.30 — stamp the running version into the banner so every
    # "is this the right build?" question becomes a 1-second grep
    # against app.log instead of a separate `grep __version__` against
    # the installed bundle.
    try:
        from src import __version__ as _waffler_version
    except Exception:
        _waffler_version = "unknown"
    _log_to_file(
        f"=== Waffler starting === (v{_waffler_version}, "
        f"PROJECT_ROOT={PROJECT_ROOT})"
    )

    # Reconcile the last update attempt against what is actually running.
    # Without this an update that silently did nothing looked exactly like one
    # that worked: on 2026-07-29 a v3.14.85 install passed digest and
    # Authenticode verification, restarted, and came back on v3.14.84 with no
    # error anywhere. The result is logged unconditionally and surfaced to the
    # UI on failure, so "I updated and it is the same version" is now provable
    # from app.log instead of being a matter of the user's word against ours.
    try:
        from src import updater as _upd
        _pending = _upd.check_pending_update(_waffler_version)
        if _pending:
            _log_to_file(
                f"[update] {'OK' if _pending['ok'] else 'FAILED'}: {_pending['message']}"
            )
            if not _pending["ok"]:
                globals()["_UPDATE_FAILURE_NOTICE"] = _pending
            else:
                # Home says it once: "Updated to Waffler 4.0.0", with the way
                # to Settings, About's "New in" (get_onboarding_status).
                globals()["_UPDATE_DONE_NOTICE"] = _pending["expected"]
    except Exception as _e:
        _log_to_file(f"[update] pending-update check failed: {_e}")

    # v3.14.48 — diagnostic VPN detection. User reported "Waffler doesn't
    # work or is very slow with a VPN. Having this issue with NordVPN."
    # The underlying cause (VPN exit IPs blocked by Groq / Cerebras, or
    # added latency on every request) isn't always fixable from inside
    # Waffler — but a one-line ``[vpn]`` entry in the startup banner makes
    # future "why is this slow?" investigations one-grep instead of
    # guessing. It now asks the system where traffic to the public
    # internet goes (src/vpn_detect.py), so a tunnel that is only present
    # (Tailscale) is no longer called a VPN: ``[vpn] off``, ``[vpn] a tunnel
    # (utun4) is present but internet traffic does not use it (Tailscale?)``
    # or ``[vpn] full tunnel via utun4: providers may be slower or block
    # requests``. Best-effort and never blocks startup (short timeouts).
    try:
        from src.vpn_detect import describe as _describe_vpn, is_vpn_active as _is_vpn_active
    except ImportError:
        from vpn_detect import describe as _describe_vpn, is_vpn_active as _is_vpn_active
    try:
        _log_to_file(_describe_vpn().log_line())
        if _is_vpn_active():        # the answer just read is reused (kept for a minute)
            _log_to_file("[vpn] a provider that cannot be reached from here shows up "
                         "below as a [net] line")
    except Exception as _e:
        _log_to_file(f"[vpn] detection failed: {_e}")

    # v3.14.31 — log the actual macOS mic TCC status at startup. The
    # existing PermissionsManager.check_microphone_permission() opens an
    # sd.InputStream and returns GRANTED if no exception is raised — but
    # that's wrong: a TCC-denied app on macOS gets a stream that opens
    # silently and delivers zero-valued samples (no exception). That's
    # the "bytes captured: 26668, RMS=0" signature in the 17:45 chaos
    # log. The only reliable way to detect mic denial is to ask AVFoundation
    # via PyObjC. Status codes:
    #   0 = NotDetermined (will prompt on first capture)
    #   1 = Restricted (parental controls / MDM, can't be changed)
    #   2 = Denied (user actively denied)
    #   3 = Authorized
    if sys.platform == "darwin":
        try:
            from AVFoundation import (
                AVCaptureDevice,
                AVMediaTypeAudio,
            )
            _av_status = AVCaptureDevice.authorizationStatusForMediaType_(
                AVMediaTypeAudio
            )
            _av_status_name = {
                0: "NotDetermined",
                1: "Restricted",
                2: "Denied",
                3: "Authorized",
            }.get(_av_status, f"Unknown({_av_status})")
            _log_to_file(f"[mic-tcc] AVCaptureDevice mic status: {_av_status_name}")
            if _av_status == 2:
                _log_to_file(
                    "[mic-tcc] WARNING: mic permission DENIED. "
                    "Streams will open but deliver zero samples. "
                    "Fix: System Settings → Privacy & Security → Microphone → enable Waffler."
                )
        except Exception as _e:
            _log_to_file(f"[mic-tcc] AVFoundation check failed: {_e}")

    # Pre-warm Python's SSL stack on the MAIN thread to prevent a
    # PyInstaller-related crash on Windows. The OpenAI / Groq / Cerebras
    # clients all go through httpx, which calls ssl.create_default_context()
    # in its HTTPTransport.__init__ — i.e. once per client instance. When
    # that call happens on a background thread in a PyInstaller-bundled
    # process on Windows, the underlying Windows cert-store load can
    # segfault the whole process.
    #
    # The naive fix (just calling ssl.create_default_context() once on
    # the main thread, like v3.14.5 did) does NOT work — httpx creates
    # a fresh context per client, so the warm-up was discarded.
    #
    # The real fix: build ONE SSL context on the main thread using
    # certifi's bundled cert PEM (avoiding the Windows cert-store call
    # that's actually crashing), then monkey-patch httpx._config.create_ssl_context
    # so every client reuses that same context regardless of which
    # thread the client is constructed on.
    try:
        import ssl
        import certifi
        _MAIN_SSL_CTX = ssl.create_default_context(cafile=certifi.where())
        _log_to_file(f"SSL context pre-built on main thread (cafile={certifi.where()})")
        try:
            import httpx._config as _httpx_config
            def _waffler_ssl_factory(*_args, **_kwargs):
                return _MAIN_SSL_CTX
            _httpx_config.create_ssl_context = _waffler_ssl_factory
            _log_to_file("Patched httpx.create_ssl_context → main-thread context")
        except Exception as _e:
            _log_to_file(f"httpx SSL patch skipped ({_e}); fallback warm-up only")
    except Exception as _e:
        _log_to_file(f"SSL pre-warm failed (continuing): {_e}")

    try:
        config = Config()
    except Exception as e:
        _log_to_file(f"Config error: {e}")
        sys.exit(1)

    _config = config
    _log_to_file(f"Config loaded: has_api_key={config.has_api_key}, setup_complete={_is_setup_complete()}")

    # Request Input Monitoring permission for Fn key on Mac
    if _platform.system() == "Darwin":
        _request_input_monitoring_permission()
        _adopt_legacy_input_source_change()

    # Before the hotkey listener is made: an older Waffler's hands-free
    # double-tap is not taken over by the meeting tap.
    _keep_hands_free_taps()

    # Only auto-initialize pipeline if setup was already completed
    # On this computer (transcription_mode "local") needs no key.
    if (config.has_api_key or _local_stt.mode_is_local() or _plus_chosen_here()) and _is_setup_complete():
        _initialize_pipeline()
    else:
        _log_to_file("Skipping pipeline init (no key or setup incomplete)")

    # Create pywebview window (always — wizard runs inside it)
    api = Api()
    _api_ref = api  # keep reference
    # The microphone an older Waffler saved (an index) becomes rank 1 of the
    # ranking, once; the old key is left for an older Waffler to read. On a
    # thread: it reads the device list, which waits if a stream is being made.
    threading.Thread(target=api.migrate_mic_ranking, daemon=True, name="MicMigrate").start()

    ui_dir = PROJECT_ROOT / "ui"
    html_path = ui_dir / "index.html"

    # Paint the native window in the theme's own background, so opening the
    # app no longer flashes dark under the default Cream theme.
    try:
        from theme import window_background, os_prefers_dark
        _theme = api._load_settings_file().get("theme", "cream")
        _window_bg = window_background(
            _theme, os_prefers_dark() if _theme == "auto" else None)
    except Exception as _e:
        _log_to_file(f"[theme] window background fell back to cream: {_e}")
        _window_bg = "#FDFCFC"

    # Started at sign-in (src/login_item.py passes --hidden): wait in the
    # tray or menu bar with the hotkey ready instead of opening the window
    # on every login. Only once setup is done; before that the window is
    # where setup happens.
    # The Windows tray icon is made first (it does not need the window), so
    # a start at sign-in only stays hidden, and closing the window only hides
    # it, when the icon to bring it back is really there. Before 3.15 the
    # installer left icon.ico out, the tray never came up, and a hidden
    # Waffler could only be ended in Task Manager.
    _windows_tray_up = False
    if _platform.system() == "Windows":
        _windows_tray_up = _create_windows_tray_icon()
        if not _windows_tray_up:
            _log_to_file("No tray icon: the close button quits and the window opens at sign-in")
    can_hide = _windows_tray_up or _platform.system() == "Darwin"
    start_hidden = (_HIDDEN_FLAG in sys.argv
                    and (config.has_api_key or _local_stt.mode_is_local() or _plus_chosen_here())
                    and _is_setup_complete() and can_hide)
    if start_hidden:
        _window_hidden = True
        _hidden_start_until = time.monotonic() + _HIDDEN_START_GRACE_S
        _log_to_file("Started at sign-in: window stays hidden until opened")
    # An update can install to a new folder; keep an existing start-at-sign-in
    # entry pointing at this copy. Never switches it on by itself.
    try:
        if LoginItem().refresh():
            _log_to_file("[login item] start at sign-in now points at this copy")
    except Exception as _e:
        _log_to_file(f"[login item] refresh skipped: {_e}")

    window = webview.create_window(
        title="Waffler",
        url=str(html_path),
        width=1100,
        height=780,
        min_size=(900, 640),
        resizable=True,
        background_color=_window_bg,
        # The page reaches only the Api methods named in src/bridge_gate.py:
        # js_api resolves nothing, and each allowed method is exposed by name.
        js_api=_bridge_gate.ClosedApi(),
        frameless=False,
        easy_drag=False,
        hidden=start_hidden,
    )

    _bridge_gate.expose(window, api)
    set_window(window)
    _window_ref = window

    # v3.14.46 — start the focus-existing-window watcher. When a second
    # main-mode Waffler attempts to launch, its single_instance.acquire()
    # call fails and it touches ~/.waffler-hosted/focus.signal before
    # exiting; the daemon thread we start here polls that file every
    # 200 ms and calls window.show() (+ window.restore() if available)
    # so the existing window comes to front. Slack/Discord/VS Code all
    # do the same thing on duplicate-launch.
    try:
        from src.single_instance import start_focus_watcher
    except ImportError:
        from single_instance import start_focus_watcher
    start_focus_watcher(window, log_fn=_log_to_file)

    # Intercept close → hide to menu bar / tray.
    # v3.14.52 — Mac now installs an NSStatusItem directly into pywebview's
    # existing NSApp (rumps wanted to own a separate NSApplication, which
    # collided with pywebview's and corrupted the run loop, hence the long-
    # standing comment about skipping the Mac path). The status item must
    # be created on the MAIN THREAD before webview.start() takes it, which
    # is exactly where we are right now.
    if _platform.system() == "Darwin":
        if _create_mac_menubar_icon():
            # Only intercept close → hide if the menu bar actually came up;
            # otherwise the user has no way to reopen the window and the
            # app becomes invisible/unrecoverable.
            window.events.closing += _on_window_closing
            # Let a Dock-icon click reopen the window too, not just the
            # menu-bar 'Show Waffler' item.
            _install_mac_reopen_handler()
    elif _platform.system() == "Windows" and _windows_tray_up:
        window.events.closing += _on_window_closing

    def _on_shown():
        """Set the window icon after pywebview has created the native window."""
        if _platform.system() != "Windows":
            return
        try:
            import ctypes
            user32 = ctypes.windll.user32

            ico_path = _app_icon_path()
            if ico_path is None:
                _log_to_file("icon.ico not found for window icon")
                return

            ico_str = str(ico_path)
            IMAGE_ICON = 1
            LR_LOADFROMFILE = 0x0010

            # Load large (32x32) and small (16x16) icons
            big = user32.LoadImageW(0, ico_str, IMAGE_ICON, 32, 32,
                                    LR_LOADFROMFILE)
            small = user32.LoadImageW(0, ico_str, IMAGE_ICON, 16, 16,
                                      LR_LOADFROMFILE)

            if not big and not small:
                _log_to_file(f"LoadImageW failed for {ico_str}")
                return

            # Find the pywebview window by title
            hwnd = user32.FindWindowW(None, "Waffler")
            if not hwnd:
                _log_to_file("FindWindowW('Waffler') returned 0")
                return

            WM_SETICON = 0x0080
            ICON_BIG = 1
            ICON_SMALL = 0
            if big:
                user32.SendMessageW(hwnd, WM_SETICON, ICON_BIG, big)
            if small:
                user32.SendMessageW(hwnd, WM_SETICON, ICON_SMALL, small)
            _log_to_file("Window icon set successfully")
        except Exception as e:
            _log_to_file(f"Window icon error: {e}")

    window.events.shown += _on_shown

    # Minimised windows can still count as visible to the page, so say so:
    # the page pauses its animations until the window is restored. The
    # handlers take no arguments, so pywebview calls them as they are.
    def _on_minimized():
        notify_js_window_visible(False)

    def _on_restored():
        notify_js_window_visible(True)

    if getattr(window.events, "minimized", None) is not None:
        window.events.minimized += _on_minimized
    if getattr(window.events, "restored", None) is not None:
        window.events.restored += _on_restored

    # Signed in to an account: the meetings sync a few seconds after the app
    # opens, then every couple of minutes. Signed out (or no account service
    # named), nothing is started and nothing is contacted.
    _account_begin_sync(delay_s=5.0)
    # Meetings left unfinished (Waffler closed during one) are finished now.
    _warm_up_meetings(delay_s=3.0)
    # So is the speech model's download, when dictation waits for it.
    _finish_model_download(api, delay_s=4.0)
    # A newer Waffler: checked a little after opening and every six hours,
    # and said once with an Update button (src/update_check.py).
    _start_update_notice()
    # Loose Ends (src/loose_ends_app.py): what it may use of the app. Nothing runs until later.
    _loose_ends_call("start", dict(
        read_settings=_read_settings_now, store_setting=_store_setting, log=_log_to_file, post_js=_post_js,
        meetings=lambda: getattr(_meetings, "_service", None), pipeline=lambda: _pipeline,
        try_command=api.try_command, writer_ready=lambda: bool(api.try_it_status().get("ready")),
        try_it_hooks=api._try_it_hooks))

    print("Waffler window launching...")
    # Start webview — this blocks until window is closed
    # debug=True enables right-click Inspect Element and JS console
    webview.start(debug=False)

    # Clean up tray
    if _tray_icon:
        try:
            _tray_icon.stop()
        except Exception:
            pass

    print("Window closed.")


if __name__ == "__main__":
    # `--load-check`: every line above ran, so this build can start. Asked of a
    # built app by scripts/check_built_app.py; opens no window, records nothing.
    # (--self-check answers near the top of this file, before most of it loads,
    # so it could pass on a build that then failed here.)
    if "--load-check" in sys.argv:
        try:
            print(json.dumps({"loaded": True}))
        except Exception:
            pass                      # a windowed build may have nowhere to print
        sys.exit(0)
    main()
