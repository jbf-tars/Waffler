"""Run the real dictation pipeline from app.py with fakes.

app.py imports pywebview, audio hardware and the provider SDKs at module
scope, so, as in tests/test_bookkeeping_never_fails_dictation.py, the
functions under test are lifted out of its source and run in a namespace
where every module-level name they use is either the real module (the
watchdog, the unsent rules, the history writers) or a fake (the page, the
tray, the log). The fakes stand in for everything with a side effect: no
network, no keys, no real clipboard, no overlay process, no private data.

Not a test module itself (no test_ prefix); imported by the tests.
"""
import ast
import io
import json
import math
import os
import struct
import sys
import threading
import time
import types
import wave
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from src import account  # noqa: E402
import action_hotkeys  # noqa: E402
import activity_gate  # noqa: E402
import atomic_json  # noqa: E402
import audio  # noqa: E402
import audio_guard  # noqa: E402
import cleanup_pause  # noqa: E402
import command_action  # noqa: E402
import command_mode  # noqa: E402
import double_tap  # noqa: E402
import history_ids  # noqa: E402
import history_meta  # noqa: E402
import languages  # noqa: E402
import history_ops  # noqa: E402
import hold_hint  # noqa: E402
import mac_permissions  # noqa: E402
import mic_hotplug  # noqa: E402
import mic_ranking  # noqa: E402
import mic_supervisor  # noqa: E402
import net_health  # noqa: E402
import notifier  # noqa: E402
import paste_order  # noqa: E402
import provider_link  # noqa: E402
import pasteboard  # noqa: E402
import pipeline_watchdog as pw  # noqa: E402
import privacy_data  # noqa: E402
import quiet_mic  # noqa: E402
import recent_audio  # noqa: E402
import snippets  # noqa: E402
import spelling  # noqa: E402
import style_layer  # noqa: E402
import sounds  # noqa: E402
import take_guard  # noqa: E402
import take_limit  # noqa: E402
import take_marker  # noqa: E402
import take_spool  # noqa: E402
import text_context  # noqa: E402
import transform_action  # noqa: E402
import transforms  # noqa: E402
import tray_state  # noqa: E402
import transcribe_parts  # noqa: E402
import transcribe_whisper  # noqa: E402
import unsent  # noqa: E402
import user_messages  # noqa: E402
import wedge_recovery  # noqa: E402
import idle_pill  # noqa: E402
import pill  # noqa: E402
import local_stt  # noqa: E402

_TREE = ast.parse((ROOT / "app.py").read_text(encoding="utf-8"))
_PIPELINE = next(n for n in _TREE.body
                 if isinstance(n, ast.ClassDef) and n.name == "WafflerPipeline")

PIPELINE_METHODS = (
    "_process", "on_hotkey_release", "_on_overlay_cancel", "_on_overlay_cancel_request",
    "_on_toast_action", "_show_no_audio_toast", "_apply_snippets", "_whole_snippet",
    "_transcribe_with_provenance", "_unstyled", "_speech_provider_name", "_show_journal",
    "_run_is_current", "_set_listener_processing", "_ui_begin", "_ui_working",
    "_ui_offer", "_ui_withdraw_offer", "_ui_finished", "_ui_stuck",
    "_save_unsent_recording", "_handle_failed_transcription", "_count_unsent",
    "_replace_unsent_entry", "resend_unsent", "delete_unsent", "_drain_unsent",
    "_drain_unsent_soon", "_on_hotkey_cancel", "_fill_unsent_card", "_in_flight",
    "_collect_late_words", "_late_words_arrived", "_keep_late_recording",
    # Safe paste (src/pasteboard.py), "Paste last", the hotkey's permission check.
    "_read_settings", "_show_toast_safe", "_settle_paste", "_announce_paste_failure",
    # Nothing is typed into an app the person moved to while the words were
    # being made (the dictation audit, December 2026).
    "_front_app_now", "_moved_on", "_keep_on_clipboard", "_release_window",
    "_tell_superseded_later",
    "_remember", "forget_last_result", "last_transcript_titles", "paste_last", "copy_last",
    "_announce_permission_problem", "_permissions_block_recording",
    # The notifier (src/notifier.py): every toast asks first. Sound cues
    # (src/sounds.py) and the "Don't tap, hold" hint (src/hold_hint.py).
    "_toast_allowed", "_notifier_context", "_play_cue", "_on_hands_free_lock",
    "_hotkey_name", "_maybe_hold_hint", "_hold_hint_later",
    # History details: "Redo this take" shares Try again's step that
    # turns a transcript into words; "Paste last" is told when its words go.
    "_tidy_transcript", "_replace_history_entry", "redo_take", "swap_last_text",
    # Context (src/text_context.py): the app captured when the key goes down,
    # and the helper _process reads it with.
    "on_hotkey_press", "_press_target",
    # The Style section (src/style_layer.py): a style for the kind of app,
    # the email signature, and the one read of the text before the cursor.
    "_style_words", "_add_signature", "_signature_reader",
    # Transforms (src/transform_action.py): what a run needs from the app, the
    # shortcut, and the pill and messages it uses.
    "_transform_hooks", "_dictation_busy", "transforms_enabled", "run_transform",
    "apply_transform_settings", "_on_transform_shortcut", "_transform_say",
    "_transform_ui_begin", "_transform_ui_tick", "_transform_ui_end",
    # Command mode (src/command_action.py): what a run needs from the app, the
    # hold-to-talk shortcut, and the pill and messages it uses.
    "_command_hooks", "_command_blocked", "command_enabled", "apply_command_settings",
    "_command_say", "_command_ui_begin", "_command_ui_level", "_command_ui_working",
    "_command_ui_tick", "_command_ui_end",
    # Paste last and Copy last as shortcuts (src/shortcut_settings.py): the
    # shortcuts, what they refuse, and the short notices they give.
    "_last_result_blocked", "_last_result_say", "_on_paste_last_shortcut",
    "_on_copy_last_shortcut", "apply_last_result_shortcuts",
    # The longest take (src/take_limit.py): the recording loop's length check,
    # its warning and its stop; and the speech deadline's "on this computer".
    "_take_watch", "_level_loop", "_warn_take_limit", "_stop_at_take_limit", "_stt_is_local", "_styler_is_local",
    # On this computer with no key at all: the words go in as heard (src/local_stt.py).
    "_no_cleanup_key",
    # Waffler Plus (src/account.py): the clean-up step of a dictation that went
    # through it, and the one notice when it is gone.
    "_plus_words", "_plus_gone", "_has_own_cleanup",
    # Double-tap to go hands-free (src/double_tap.py): the setting handed to the listener.
    "apply_double_tap",
    # The microphone (src/mic_supervisor.py): what the supervisor needs from the
    # app, the device monitor's list of inputs, a saved ranking, and what
    # "delete my data" forgets.
    "_mic_hooks", "on_mic_devices", "apply_mic_preferences", "forget_notifier",
    # A press that does not depend on the microphone, and what is done when the
    # audio system stops answering (src/audio_guard.py, src/wedge_recovery.py):
    # the bounded start, undoing a press whose recorder did not start, the
    # take's own timer, and the recovery's hooks.
    "_start_audio", "_abort_press", "_discard_late_start", "_arm_take_timer", "_show_recording_pill",
    "_on_audio_wedge", "_make_wedge_recovery", "_keep_wedged_take", "_show_wedge_message",
    "_clear_audio_wedge",
    # The notice that another provider did the work because the first could
    # not be reached from this network (src/net_health.py).
    "_announce_failover",
    # The tip that says when the Mac's microphone is set too low
    # (src/quiet_mic.py): each saved take's level, and what the tip asks.
    "_note_mic_level", "_quiet_mic_hooks",
    # The pill between dictations and its hover menu (src/idle_pill.py).
    "apply_pill_settings", "_pill_menu_items", "_on_pill_event", "_run_pill_action",
    "_pill_paste_last", "_open_microphone_settings", "_hide_idle_pill", "_save_pill_position",
    # The take kept on disk while it records (src/take_spool.py): round two of
    # the dictation audit, December 2026.
    "_start_take_spool", "_take_spool_for", "_discard_take_spool", "_delete_spooled_takes",
    # Dictations pasted in the order they were said (src/paste_order.py).
    "_turns", "_type_in_turn", "_paste_later", "_target_gone", "_mark_paste_label",
    # A take whose key-up was missed, or left running in silence (src/take_guard.py).
    "_new_take_guard", "_end_runaway_take", "_say_stopped_listening",
    # The providers connected while the person speaks (src/provider_link.py).
    "_warm_connections",
    # A long take sent for text in parts while it records (src/transcribe_parts.py).
    "_start_take_parts", "_take_parts_for", "_drop_take_parts",
)
MODULE_DEFS = ("ensure_data_dir", "load_history", "_load_history_for_update",
               "save_history", "append_history",
               "append_history_safely", "_heard_by", "_words_kept_message", "_MIN_TAP_SPEECH_S",
               "_own_window_in_front",       # is the app in front Waffler itself? (a transform's and a command's hook)
               "_history_retention_day", "_history_keep_days", "_retain_history",
               # Start-up: takes cut short by a crash (src/take_marker.py, src/take_spool.py).
               "_recover_interrupted_takes", "_recover_spooled_takes")


def _module_defs(ns, names=MODULE_DEFS):
    nodes = [n for n in _TREE.body
             if (isinstance(n, ast.Assign) and getattr(n.targets[0], "id", "") in names)
             or (isinstance(n, ast.FunctionDef) and n.name in names)]
    exec(compile(ast.Module(nodes, []), "<app.py>", "exec"), ns)


def _methods(ns):
    nodes = [n for n in _PIPELINE.body
             if isinstance(n, ast.FunctionDef) and n.name in PIPELINE_METHODS]
    found = {n.name for n in nodes}
    missing = set(PIPELINE_METHODS) - found
    assert not missing, f"not in WafflerPipeline: {sorted(missing)}"
    exec(compile(ast.Module(nodes, []), "<app.py WafflerPipeline>", "exec"), ns)


# ── audio ──────────────────────────────────────────────────────────────────

def speech_wav(seconds: float = 3.0, rate: int = 16000) -> bytes:
    """A mono 16-bit WAV of a loud warbling tone: enough "speech" for the
    pipeline's silence and tap checks."""
    n = int(seconds * rate)
    frames = bytearray()
    for i in range(n):
        t = i / rate
        v = 6000 * math.sin(2 * math.pi * 220 * t) * (0.6 + 0.4 * math.sin(2 * math.pi * 3 * t))
        frames += struct.pack("<h", int(v))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(bytes(frames))
    return buf.getvalue()


# ── fakes ──────────────────────────────────────────────────────────────────

class Hang:
    """A step that blocks until released (or for ``seconds``), like a
    provider that never answers."""

    def __init__(self, seconds: float = 30.0):
        self.seconds = seconds
        self.release = threading.Event()
        self.entered = threading.Event()

    def wait(self):
        self.entered.set()
        self.release.wait(self.seconds)


def silence_wav(seconds: float = 0.3, rate: int = 16000) -> bytes:
    """A mono 16-bit WAV of digital silence: a tap that caught no speech."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(bytes(int(seconds * rate) * 2))
    return buf.getvalue()


class FakeCueBackend:
    """Stands in for NSSound / winsound: no test ever makes a sound."""

    latency_s = 0.06

    def __init__(self):
        self.played = []

    def play(self, name, wav):
        self.played.append(name)


class FakeAudio:
    """``hang`` makes stop() wait like a recorder whose lock is held while a
    device is rebuilt. ``deafened`` is what the sound cues asked it to ignore."""

    def __init__(self, wav: bytes, hang=None, start_hang=None, start_error=None):
        self.wav = wav
        self.hang = hang
        self.start_hang = start_hang        # start() waits like a recorder stuck in CoreAudio
        self.start_error = start_error      # ...or raises (no input device, a wedge)
        self.starts = 0
        self.stops = 0
        self.deafened = []
        self.salvage = wav                  # what salvage_wav() hands over (None: unreadable)

    def deafen_for(self, seconds):
        self.deafened.append(seconds)

    def start(self):
        self.starts += 1
        if self.start_hang is not None:
            self.start_hang.wait()
        if self.start_error is not None:
            raise self.start_error

    def salvage_wav(self):
        return self.salvage

    # Whether the recorder is still wedged, and the clearing of a wedge that was
    # only slow (src/wedge_recovery.py asks, the app hands over).
    stuck = False
    cleared = 0

    def is_stuck(self):
        return self.stuck

    def clear_wedge(self):
        self.cleared += 1

    def get_level(self):
        return 0.3

    def stop(self):
        self.stops += 1
        if self.hang is not None:
            self.hang.wait()
        return self.wav

    def force_rebuild(self):
        pass

    # The recorder's account of its microphone (src/audio.py), for the
    # microphone supervisor. A healthy input unless a test says otherwise.
    def health(self, now=None):
        return {"recording": True, "reopening": False, "stream_ok": True,
                "quiet_s": 0.0, "stall_s": 0.0, "device": "Fake Microphone"}

    def reopen_stream(self):
        return True

    def opened_device(self):
        return "Fake Microphone"

    def note_preference_changed(self):
        pass

    def stop_monitoring(self):
        pass

    def start_monitoring(self):
        pass

    # The recorder's own idea of a take (the pipeline's flag goes down first),
    # and its one-step "open the idle stream again".
    is_recording = False
    rebuilds = 0
    rebuild_result = True

    def rebuild_if_idle(self):
        self.rebuilds += 1
        return self.rebuild_result


class FakeTranscriber:
    """Groq-only by default, like the recommended setup."""

    def __init__(self, text="ok so ship it on monday", hang=None, error=None):
        self.text = text
        self.hang = hang
        self.error = error
        self.calls = 0
        self._backend = "groq"
        self._groq_client = object()
        self.client = None
        self._cloud_order = ["groq", "openai"]
        self.last_asr_response = ""
        self.last_asr_filtered = False
        self.last_speech_seconds = 0.0
        self.last_retry_fired = False
        self.last_retry_rejected = False
        self._last_cloud_provider = ""

    def transcribe_sync(self, audio_bytes):
        self.calls += 1
        if self.hang is not None:
            self.hang.wait()
        if self.error is not None:
            raise self.error
        self.last_asr_response = self.text
        self.last_speech_seconds = 3.0
        self._last_cloud_provider = "groq"
        return self.text


class FakeStyler:
    def __init__(self, hang=None, error=None, fallback_reason=None):
        self.hang = hang
        self.error = error
        self.fallback_reason = fallback_reason
        self.calls = 0
        self.contexts = []      # the app_context each call was given

    def style(self, transcript, app_context=None):
        self.calls += 1
        self.contexts.append(app_context)
        if self.hang is not None:
            self.hang.wait()
        if self.error is not None:
            raise self.error
        if self.fallback_reason:
            # Every clean-up provider failed: the words as said, and why.
            return transcript, {"input_tokens": 0, "output_tokens": 0, "api_used": False,
                                "provider": "basic_clean", "fallback_reason": self.fallback_reason}
        styled = transcript[:1].upper() + transcript[1:] + "."
        return styled, {"input_tokens": 10, "output_tokens": 8, "api_used": True,
                        "provider": "groq"}

    def _basic_clean(self, text):
        return text.strip()

    def _format_email_layout(self, text):
        return text


class FakeClipboard:
    """``copies`` is what was put on the clipboard, ``pastes`` what was pasted
    into the app, as before safe paste; ``paste_text`` fills both, like the
    real one (the words go on the clipboard, then the keystroke). ``outcome``
    makes it report something other than a paste that went in and put the
    user's clipboard back; ``paste_calls`` records how it was called."""

    def __init__(self, paste_hang=None, copy_ok=True, outcome=None):
        self.copies = []
        self.pastes = []
        self.paste_calls = []
        self.paste_hang = paste_hang
        self.copy_ok = copy_ok
        self.outcome = outcome

    def copy(self, text):
        self.copies.append(text)
        return self.copy_ok

    def paste_text(self, text, window_handle=None, restore=True, settle_delay=None, ticket=None,
                   guard=None):
        self.paste_calls.append({"text": text, "window": window_handle, "restore": restore,
                                 "settle_delay": settle_delay, "ticket": ticket, "guard": guard})
        if guard is not None and not guard():
            # What the real one does: asked right before the keystroke, and no.
            return pasteboard.PasteOutcome(pasteboard.FAILED, "target_gone")
        if not self.copy_ok:
            return pasteboard.PasteOutcome(pasteboard.FAILED, "clipboard_error")
        self.copies.append(text)
        if self.paste_hang is not None:
            self.paste_hang.wait()
        if ticket is not None and ticket.abandoned:
            # What the real one does: the caller stopped waiting, so no
            # keystroke now and the words stay on the clipboard.
            return pasteboard.PasteOutcome(pasteboard.FAILED, "gave_up", on_clipboard=True)
        if self.outcome is not None:
            if self.outcome.status != pasteboard.FAILED:
                self.pastes.append(text)
            return self.outcome
        self.pastes.append(text)
        return pasteboard.PasteOutcome(pasteboard.PASTED, restored=restore, on_clipboard=not restore)

    def get_focused_window(self):
        return None


class FakeOverlay:
    """Records every call, like the overlay controller's public API."""

    def __init__(self):
        self.calls = []
        self.lock = threading.Lock()

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)

        def record(*a, **k):
            with self.lock:
                self.calls.append((name, a, k))
            return True
        return record

    def names(self):
        with self.lock:
            return [c[0] for c in self.calls]

    def toasts(self):
        with self.lock:
            return [k for n, a, k in self.calls if n == "show_toast"]


class FakeListener:
    def __init__(self):
        self.processing = []

    def set_processing(self, active):
        self.processing.append(active)

    def reset_state(self):
        pass


class FakeRecovery:
    """Stands in for WedgeRecovery: nothing is restarted by a test."""

    def __init__(self):
        self.told = []

    def handle(self, op):
        self.told.append(op)
        return "restart"


class Page:
    """Everything the pipeline sends to the window."""

    def __init__(self):
        self.statuses = []
        self.items = []
        self.updates = []
        self.scripts = []
        self.pauses = []


# ── the pipeline ───────────────────────────────────────────────────────────

class Pipeline:
    """A WafflerPipeline made of the real methods and the fakes above."""


def make_pipeline(data_dir: Path, *, transcriber=None, styler=None, clipboard=None,
                  wav=None, tick_s=0.05):
    ns = {}
    page = Page()
    logged = []

    ns.update(
        json=json, os=os, time=time, threading=threading, datetime=datetime,
        _pw=pw, _unsent=unsent, _tray_state=tray_state, _local_stt=local_stt,
        DATA_DIR=data_dir, HISTORY_FILE=data_dir / "history.json",
        _history_lock=threading.Lock(),
        write_json_atomic=lambda p, d: atomic_json.write_json_atomic(p, d, sleep=lambda s: None),
        read_json_for_update=atomic_json.read_json_for_update,
        _log_to_file=logged.append,
        notify_js_status=page.statuses.append,
        notify_js_new_item=page.items.append,
        notify_js_item_updated=lambda uid, item: page.updates.append((uid, item)),
        notify_js_window_visible=lambda v: None,
        _post_js=page.scripts.append,
        _set_tray_state=lambda s: None,
        _tray_state_now=tray_state.IDLE,
        record_usage_safely=lambda *a, **k: None,
        _transcripts_loggable=lambda: False,
        _window=None, _window_hidden=False,
        _platform=types.SimpleNamespace(system=lambda: "Windows"),
        cleanup_skipped_message=user_messages.cleanup_skipped_message,
        limit_reached_message=user_messages.limit_reached_message,
        key_refused_message=user_messages.key_refused_message,
        _recent_audio=recent_audio, _cleanup_pause=cleanup_pause, _privacy=privacy_data,
        _snippets=snippets, _style_layer=style_layer, _languages=languages, _spelling=spelling,
        _set_cleanup_pause=page.pauses.append,
        _pasteboard=pasteboard, _paste_order=paste_order, _provider_link=provider_link,
        _mac_perms=mac_permissions,
        _notifier=notifier, _pill=pill, _sound_cues=sounds, _hold_hint=hold_hint,
        hold_hint_message=user_messages.hold_hint_message,
        _history_ids=history_ids, _history_meta=history_meta, _history_ops=history_ops,
        _take_marker=take_marker, _take_spool=take_spool, _take_limit=take_limit,
        _take_guard=take_guard, _transcribe_parts=transcribe_parts,
        _transcribe_whisper=transcribe_whisper,
        _double_tap=double_tap,
        _mic_supervisor=mic_supervisor, _mic_ranking=mic_ranking, _mic_hotplug=mic_hotplug,
        _text_context=text_context,
        _device_monitor=None,           # app.py's module global: the watcher of the default input
        _action_hotkeys=action_hotkeys, _activity_gate=activity_gate, _transforms=transforms,
        _transform_action=transform_action,
        _command_mode=command_mode, _command_action=command_action,
        _user_messages=user_messages, _wedge_recovery=wedge_recovery, _quiet_mic=quiet_mic, _audio_guard=audio_guard, AudioWedged=audio.AudioWedged, sys=sys, _net_health=net_health,
        _history_cache=types.SimpleNamespace(invalidate=lambda: None),
        _is_setup_complete=lambda: True,
        paste_timed_out_message=user_messages.paste_timed_out_message,
        last_transcript_title=user_messages.last_transcript_title,
        _refresh_tray_menu=lambda: None,
        _idle_pill=idle_pill,
        _tray_show_window=lambda *a, **k: None,
        _store_setting=lambda key, value: None,
        _account_mod=lambda: account,
    )
    from transcribe_whisper import _speech_seconds
    ns["_speech_seconds"] = _speech_seconds
    _module_defs(ns)
    _methods(ns)

    p = Pipeline()
    for name in PIPELINE_METHODS:
        setattr(p, name, types.MethodType(ns[name], p))
    p.ns, p.page, p.logged = ns, page, logged
    p.audio = FakeAudio(wav if wav is not None else speech_wav(3.0))
    p.transcriber = transcriber or FakeTranscriber()
    p.styler = styler or FakeStyler()
    p.clipboard = clipboard or FakeClipboard()
    p.overlay = FakeOverlay()
    p.hotkey_listener = FakeListener()
    p.is_recording = False
    p._is_paused = False
    p._last_result = pasteboard.LastResult()
    p._notifier = notifier.Notifier(store=notifier.MemoryStore(), context=p._notifier_context,
                                    log=logged.append)
    p.cue_backend = FakeCueBackend()
    p._cues = sounds.CuePlayer(backend=p.cue_backend, settings=p._read_settings, log=logged.append)
    p._hands_free_press_id = 0
    p._precheck = types.SimpleNamespace(check=lambda need_accessibility=True: None)
    p._processing_lock = threading.Lock()
    p._take_spools = {}
    p._spool_lock = threading.Lock()
    p._paste_turns = paste_order.PasteOrder()
    p._take_parts = {}
    p._take_sessions = {}
    p._stop_reasons = {}
    p._processing_cancelled = threading.Event()
    p._processing_id = 1
    p._current_press_id = 1
    p._recording_start_time = time.time() - 3.0
    p._recording_session = 1
    p._prev_window = None
    p._level_loop = lambda: None
    p._wedge_recovery = FakeRecovery()
    p._take_timer = None
    p._pill_lock = threading.Lock()
    p._mic_dropout = None
    p._unsent_lock = threading.Lock()
    p._drain_lock = threading.Lock()
    p._unsent_waiting = 0
    p._unsent_in_flight = {}
    p._signature_memory = style_layer.SignatureMemory()
    p._in_flight_lock = threading.Lock()
    p._action_hotkeys = action_hotkeys.ActionHotkeys("Windows", log=logged.append,
                                                     spawn=lambda fn: fn())
    p._action_hotkeys.start = lambda: False        # never a real keyboard hook in a test
    p._transforms = transform_action.TransformRunner(p._transform_hooks())
    p._commands = command_action.CommandRunner(p._command_hooks())
    p._watchdog = pw.PipelineWatchdog(
        on_begin=p._ui_begin, on_working=p._ui_working, on_offer=p._ui_offer,
        on_withdraw_offer=p._ui_withdraw_offer, on_finished=p._ui_finished,
        on_stuck=p._ui_stuck, is_current=p._run_is_current, log=logged.append,
        tick_s=tick_s,
    )
    p._mic = mic_supervisor.MicSupervisor(p._mic_hooks())
    return p


def run_process(p, generation=1):
    """Start _process on its own thread, as on_hotkey_release does."""
    t = threading.Thread(target=p._process, args=(generation,), daemon=True)
    t.start()
    return t


def as_pill(toast):
    """What a message the pipeline raised (the keyword arguments it gave
    overlay.show_toast) shows on screen: its small pill (src/pill.py)."""
    return pill.pill_for(toast.get("style"), toast.get("heading"), toast.get("body"),
                         toast.get("buttons"), toast.get("timeout"))


def wait_for(predicate, timeout=5.0, step=0.02):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(step)
    return bool(predicate())


def history(p):
    f = p.ns["HISTORY_FILE"]
    return json.loads(f.read_text(encoding="utf-8")) if f.exists() else []


def fast_limits(monkeypatch, **over):
    """Shrink the watchdog's limits so a "30 s hang" test takes a second."""
    limits = dict(OFFER_MIN_S=0.4, OFFER_MIN_STAGE_AGE_S=0.1,
                  TRANSCRIBE_DEADLINE_MIN_S=1.5, TRANSCRIBE_DEADLINE_BASE_S=1.5,
                  TRANSCRIBE_DEADLINE_PER_AUDIO_S=0.0, TRANSCRIBE_DEADLINE_MAX_S=1.5,
                  STYLE_DEADLINE_S=1.5, PASTE_DEADLINE_S=0.6, PREPARE_DEADLINE_S=2.0,
                  SAVE_LIMIT_S=5.0, STUCK_GRACE_S=0.5)
    limits.update(over)
    for k, v in limits.items():
        monkeypatch.setattr(pw, k, v)
