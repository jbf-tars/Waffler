"""
Waffler Windows Hotkey — Configurable Smart Hotkey

Default: Win+Ctrl held = Push-to-talk (hold to record, release to stop)
         Win+Ctrl + Space = Sticky mode (locks recording on, can release keys)
         Win+Ctrl again   = Cancel sticky mode (stops recording)

Users can rebind the hotkey combo via Settings. Space always triggers sticky mode.

Uses SetWindowsHookEx(WH_KEYBOARD_LL) for press/release detection.
Suppresses Win/Alt key-up to prevent OS side effects when part of the combo.
Falls back to GetAsyncKeyState polling if the hook fails.

Writes debug output to ~/.waffler-hosted/hotkey.log.
"""

import ctypes
import ctypes.wintypes
import time
import threading
from pathlib import Path
from enum import Enum

try:
    from data_paths import data_dir as _data_dir
    import double_tap
except ImportError:  # imported as src.windows_hotkey
    from src.data_paths import data_dir as _data_dir
    from src import double_tap

# ── Win32 constants ───────────────────────────────────────────────────
WH_KEYBOARD_LL = 13
WM_KEYDOWN     = 0x0100
WM_KEYUP       = 0x0101
WM_SYSKEYDOWN  = 0x0104
WM_SYSKEYUP    = 0x0105
WM_QUIT        = 0x0012
VK_SPACE       = 0x20
VK_ESCAPE      = 0x1B  # v3.14.37 — Esc-cancel hotkey

# KBDLLHOOKSTRUCT
class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode",      ctypes.wintypes.DWORD),
        ("scanCode",    ctypes.wintypes.DWORD),
        ("flags",       ctypes.wintypes.DWORD),
        ("time",        ctypes.wintypes.DWORD),
        ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    ]

# Hook procedure function type
HOOKPROC = ctypes.WINFUNCTYPE(
    ctypes.c_long,
    ctypes.c_int,
    ctypes.wintypes.WPARAM,
    ctypes.wintypes.LPARAM,
)

user32   = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

user32.SetWindowsHookExW.argtypes = [
    ctypes.c_int, HOOKPROC, ctypes.wintypes.HINSTANCE, ctypes.wintypes.DWORD
]
user32.SetWindowsHookExW.restype = ctypes.wintypes.HHOOK

user32.CallNextHookEx.argtypes = [
    ctypes.wintypes.HHOOK, ctypes.c_int, ctypes.wintypes.WPARAM, ctypes.wintypes.LPARAM
]
user32.CallNextHookEx.restype = ctypes.c_long

user32.UnhookWindowsHookEx.argtypes = [ctypes.wintypes.HHOOK]
user32.UnhookWindowsHookEx.restype  = ctypes.wintypes.BOOL

user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
user32.GetAsyncKeyState.restype  = ctypes.c_short

user32.PostThreadMessageW.argtypes = [
    ctypes.wintypes.DWORD, ctypes.c_uint,
    ctypes.wintypes.WPARAM, ctypes.wintypes.LPARAM,
]
user32.PostThreadMessageW.restype = ctypes.wintypes.BOOL

kernel32.GetCurrentThreadId.argtypes = []
kernel32.GetCurrentThreadId.restype  = ctypes.wintypes.DWORD


# ── Key identifier → VK code mapping ────────────────────────────────
KEY_TO_VK = {
    "win":   [0x5B, 0x5C],          # VK_LWIN, VK_RWIN
    "ctrl":  [0x11, 0xA2, 0xA3],    # VK_CONTROL, VK_LCONTROL, VK_RCONTROL
    "alt":   [0x12, 0xA4, 0xA5],    # VK_MENU, VK_LMENU, VK_RMENU
    "shift": [0x10, 0xA0, 0xA1],    # VK_SHIFT, VK_LSHIFT, VK_RSHIFT
}

# Non-modifier function keys (F1-F24)
for _i in range(1, 25):
    KEY_TO_VK[f"f{_i}"] = [0x70 + _i - 1]
# Letter keys a-z
for _c in "abcdefghijklmnopqrstuvwxyz":
    KEY_TO_VK[_c] = [ord(_c.upper())]
# Digit keys 0-9
for _d in "0123456789":
    KEY_TO_VK[_d] = [ord(_d)]

MODIFIER_KEYS = {"win", "ctrl", "alt", "shift"}
DEFAULT_HOTKEY = ["win", "ctrl"]

# Build reverse lookup: VK code → key string ID
_VK_TO_KEY = {}
for _kid, _vks in KEY_TO_VK.items():
    for _vk in _vks:
        _VK_TO_KEY[_vk] = _kid


def _vk_to_key_id(vk):
    """Reverse lookup: VK code → key string ID, or None."""
    return _VK_TO_KEY.get(vk)


def hotkey_display(keys):
    """Format key list as display string, e.g. ['win', 'ctrl'] → 'Win + Ctrl'."""
    return " + ".join(k.capitalize() if k in MODIFIER_KEYS else k.upper() for k in keys)


# ── Debug log ─────────────────────────────────────────────────────────
def _log_file() -> Path:
    return _data_dir() / "hotkey.log"


def _log(msg: str):
    ts = time.strftime("%H:%M:%S")
    line = f"{ts}  {msg}"
    try:
        log_file = _log_file()
        log_file.parent.mkdir(parents=True, exist_ok=True)
        with open(log_file, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    print(line)


def _key_down(vk: int) -> bool:
    return bool(user32.GetAsyncKeyState(vk) & 0x8000)


def _cancel_vk_for(name) -> int:
    """The virtual-key code of the cancel key: Esc, or the F key the person
    chose in Settings. Anything else is Esc."""
    key = str(name or "").strip().lower()
    if key and key != "esc" and key.startswith("f") and key in KEY_TO_VK:
        return KEY_TO_VK[key][0]
    return VK_ESCAPE


# ── State enum ────────────────────────────────────────────────────────

class _State(Enum):
    IDLE         = "idle"
    PUSH_TO_TALK = "push_to_talk"
    STICKY       = "sticky"


# ── Listener ──────────────────────────────────────────────────────────

class WindowsHotkeyListener:
    """
    Configurable smart hotkey with push-to-talk and sticky mode.

    Hold configured keys → start recording (push-to-talk).
    Release any key → stop recording.
    Press Space while holding → sticky mode (recording locked on).
    Press configured keys again in sticky mode → cancel recording.

    Default combo: Win+Ctrl. Users can rebind via Settings.
    """

    def __init__(self, on_press, on_release, on_cancel=None, keys=None, on_lock=None,
                 cancel_key=None, double_tap=False, clock=None):
        self._on_press   = on_press
        self._on_release = on_release
        # v3.14.37 — Esc cancels an in-progress recording without firing
        # on_release (which would transcribe + paste). Same pipeline as
        # clicking X on the overlay. Optional so wizard test-listeners
        # that don't want cancellation can just leave it as None.
        self._on_cancel  = on_cancel
        # Optional: Space locked the recording on (hands-free). For the lock
        # sound cue and the "Don't tap, hold" hint.
        self._on_lock    = on_lock
        self._state      = _State.IDLE
        self._running    = False
        # Polling fallback only. A held combination is ONE activation: this
        # stays True from a transition until the keys are seen released, so
        # the still-down combo cannot read as a fresh press on the next poll.
        self._poll_awaiting_release = False
        self._hook       = None
        self._thread_id  = None
        # stop() was called. A listener is made again, never reused, so one that
        # was stopped before it began (the app made a newer one in between) must
        # not then install a hook of its own: two hooks fire every key twice.
        self._stop_requested = False

        # Configurable keys
        self._keys = keys or DEFAULT_HOTKEY
        self._key_states = {k: False for k in self._keys}
        self._suppress_vks = set()  # VK codes to suppress on key-up
        self._busy = False  # True while processing transcription
        # True while the pipeline's "still working" offer is on screen for a
        # dictation being processed. Esc then stops that wait too, not only a
        # recording in progress.
        self._processing = False
        # The key that cancels: Esc unless the person chose an F key in
        # Settings (a name in KEY_TO_VK). It is the only thing that differs.
        self._cancel_vk = _cancel_vk_for(cancel_key)

        # Double-tap to go hands-free (src/double_tap.py): None while it is
        # off, and then no line of the state machine below behaves any
        # differently.
        self._double_tap = None
        self._clock = clock
        # Two quick taps for a meeting (set_meeting_double_tap): while a
        # callback is set, the second tap calls it instead of locking the take
        # hands-free. ``_handsfree_tap`` keeps the person's own setting.
        self._meeting_tap_cb = None
        self._handsfree_tap = False
        if double_tap:
            self.set_double_tap(True)

        # Must prevent garbage collection of the callback
        self._hook_proc = HOOKPROC(self._ll_keyboard_proc)

    # ── Public API ────────────────────────────────────────────────────

    def start(self):
        """Install the hook and run a message loop (blocks)."""
        if self._stop_requested:
            _log("start() skipped — this listener was stopped before it began")
            return
        self._running   = True
        self._thread_id = kernel32.GetCurrentThreadId()
        _log(f"WindowsHotkeyListener.start() — {hotkey_display(self._keys)} smart hotkey")

        self._hook = user32.SetWindowsHookExW(
            WH_KEYBOARD_LL, self._hook_proc, None, 0
        )
        if not self._hook:
            err = ctypes.GetLastError()
            _log(f"SetWindowsHookExW failed (error {err}), using polling fallback")
            self._poll_fallback()
            return

        _log("Low-level keyboard hook installed")
        try:
            if not self._stop_requested:        # stopped while the hook was being installed
                self._message_loop()
        finally:
            user32.UnhookWindowsHookEx(self._hook)
            _log("Hook removed")

    def stop(self):
        self._stop_requested = True
        self._running = False
        if self._thread_id:
            user32.PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0)

    def reset_state(self):
        """The take was ended by something other than the keys (the pill's stop
        button, the 20-minute limit, the microphone leaving): forget it, as the
        Mac listener does. Without this the listener still believed a take was
        running, and the next press of the combination was taken for the press
        that ends hands-free mode and absorbed."""
        _log(f"reset_state() | was: {self._state.value}")
        self._state = _State.IDLE
        self._clear_key_states()
        self._double_tap_forget()

    def join(self):
        pass

    # ── A missed key-up (src/take_guard.py) ───────────────────────────

    def key_is_down(self):
        """The keys' physical state, for ending a take whose key-up was lost:
        never known here (None), so on Windows only silence ends such a take.
        GetAsyncKeyState cannot see a Win or Alt key-down this hook suppressed
        (see _clear_key_states), and it reads every key as up while an app
        running as administrator is in front: trusting it would end takes
        that are still being held."""
        return None

    def is_hands_free(self) -> bool:
        """Is the take locked on (Space, or a double tap)?"""
        return self._state == _State.STICKY

    def release_was_missed(self, key_up: bool = True):
        """The app ended the take itself because its key-up never came
        (src/take_guard.py): forget the take and the keys, as reset_state
        does, so the next press of the combination starts a new one."""
        _log("the take was ended for a missed key-up")
        self.reset_state()

    @property
    def is_combo_active(self):
        """Return True when all configured hotkey keys are held."""
        return self._all_keys_held()

    def set_double_tap(self, enabled: bool):
        """Switch double-tap on or off while the listener runs (Settings,
        Shortcuts). A hands-free take it has already locked is left alone and
        can still be ended by pressing the keys again, as any can."""
        self._handsfree_tap = bool(enabled)
        self._sync_double_tap_gate()

    def set_meeting_double_tap(self, callback):
        """Two quick taps of the hotkey call ``callback`` (start or finish a
        meeting) instead of locking a take hands-free. None switches it off
        and gives double-tap back to the hands-free setting."""
        self._meeting_tap_cb = callback
        self._sync_double_tap_gate()

    def _sync_double_tap_gate(self):
        """One gate serves both uses of a double tap; it exists while either is on."""
        if self._handsfree_tap or self._meeting_tap_cb is not None:
            if self._double_tap is None:
                self._double_tap = double_tap.DoubleTapGate(
                    clock=self._clock or time.monotonic)
        else:
            self._double_tap = None

    def _fire_meeting_tap(self):
        cb = self._meeting_tap_cb
        if cb is not None:
            threading.Thread(target=cb, daemon=True, name="MeetingTap").start()

    @property
    def double_tap_enabled(self) -> bool:
        return self._double_tap is not None

    def _double_tap_forget(self):
        dt = self._double_tap
        if dt is not None:
            dt.reset()

    def set_busy(self, busy: bool):
        """Call with True while transcription is processing, False when done."""
        self._busy = busy
        _log(f"Busy = {busy}")

    def set_processing(self, processing: bool):
        """The pipeline calls this while its "still working" offer is on
        screen, so Esc can stop that wait. The rest of the time, outside
        recording, Esc is left alone for dialogs, editors, the Start menu and
        everything else."""
        self._processing = bool(processing)

    def _esc_cancels(self) -> bool:
        return self._state != _State.IDLE or self._processing

    # ── Low-level keyboard hook procedure ─────────────────────────────

    def _all_keys_held(self):
        """Return True when all configured keys are currently held."""
        return all(self._key_states.values())

    def _ll_keyboard_proc(self, nCode, wParam, lParam):
        """Called by Windows for every keyboard event system-wide."""
        if nCode >= 0:
            kb = ctypes.cast(lParam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
            vk = kb.vkCode

            # Ignore injected/synthetic keystrokes (e.g. from auto-paste Ctrl+V)
            LLKHF_INJECTED = 0x10
            if kb.flags & LLKHF_INJECTED:
                return user32.CallNextHookEx(self._hook, nCode, wParam, lParam)

            is_down = wParam in (WM_KEYDOWN, WM_SYSKEYDOWN)
            is_up   = wParam in (WM_KEYUP, WM_SYSKEYUP)

            key_id = _vk_to_key_id(vk)

            # ── Track configured key state ──
            if key_id and key_id in self._key_states:
                if is_down and not self._key_states[key_id]:
                    self._key_states[key_id] = True
                    was_idle = self._state == _State.IDLE
                    self._check_combo_press()
                    # Suppress Win/Alt key-down only when it triggered recording
                    if key_id in ("win", "alt") and self._state != _State.IDLE and was_idle:
                        self._suppress_vks.add(vk)
                        return 1  # block — don't pass to OS
                    # Also suppress if already in our combo state
                    if key_id in ("win", "alt") and vk in self._suppress_vks:
                        return 1
                elif is_down and self._key_states[key_id]:
                    # Auto-repeat — suppress if we're suppressing this key
                    if vk in self._suppress_vks:
                        return 1
                elif is_up:
                    self._key_states[key_id] = False
                    self._check_release()
                    # Suppress key-up to prevent OS side effects (Start menu, Alt menu)
                    if vk in self._suppress_vks:
                        self._suppress_vks.discard(vk)
                        return 1

            # ── Track Space (sticky mode trigger) ──
            elif vk == VK_SPACE and is_down:
                if self._state == _State.PUSH_TO_TALK:
                    self._enter_sticky()

            # ── Esc → cancel an active recording (v3.14.37) ──
            # Fires while recording, and while the "still working" offer is up
            # for a dictation being processed; outside those, Esc only passes
            # through so dialogs, vim and file pickers still work. It always
            # passes through.
            elif vk == self._cancel_vk and is_down and self._esc_cancels():
                if self._state != _State.IDLE:
                    _log(f"Esc → CANCEL recording (was {self._state.value})")
                    self._state = _State.IDLE
                    self._double_tap_forget()
                    self._clear_key_states()  # clean slate, no stale modifiers
                else:
                    _log("Esc → stop waiting for the dictation being processed")
                self._fire_cancel()

        return user32.CallNextHookEx(self._hook, nCode, wParam, lParam)

    # ── State machine transitions ─────────────────────────────────────

    def _reset_key_states(self):
        """Reset all key states by polling actual hardware state."""
        for key_id in self._key_states:
            vk_list = KEY_TO_VK.get(key_id, [])
            self._key_states[key_id] = any(_key_down(vk) for vk in vk_list)
        self._suppress_vks.clear()

    def _clear_key_states(self):
        """Force every configured key to 'not held' and drop the suppress set.

        Called whenever a recording STOPS. Why force-clear instead of polling
        hardware (``_reset_key_states``)? Because a Win/Alt keydown gets
        SUPPRESSED (return 1) when it triggers the combo, and Windows then may
        never deliver the matching key-UP to our hook — and ``GetAsyncKeyState``
        can't see a suppressed key as down either. So both the keyup path and a
        hardware re-poll can leave a modifier stuck 'held' in the cache. A
        single later key (e.g. Ctrl alone) would then complete the combo from
        stale cache and phantom-fire a recording (the user's "press Ctrl within
        a second of finishing and Waffler goes" bug).

        A finished recording means the user let go of the combo, so a clean
        slate is correct: the next recording just needs fresh keydowns, which
        is exactly how push-to-talk should work. This touches only the cache —
        real keydowns rebuild it immediately — so it can never block a genuine
        press (unlike the reverted v3.14.75 GetAsyncKeyState guard).
        """
        for key_id in self._key_states:
            self._key_states[key_id] = False
        self._suppress_vks.clear()

    def _check_combo_press(self):
        """Called when any configured key is pressed."""
        if not self._all_keys_held():
            return

        # Block new recordings while transcription is still processing
        if self._busy and self._state == _State.IDLE:
            _log("Combo ignored — still processing")
            return

        if self._state == _State.IDLE:
            self._state = _State.PUSH_TO_TALK
            dt = self._double_tap       # read once: Settings can switch it off between two reads
            if dt is not None:
                dt.press()
            _log(f"{hotkey_display(self._keys)} → PUSH_TO_TALK, start recording")
            self._fire_press()

        elif self._state == _State.STICKY:
            # With double-tap on, the keys coming up and bouncing straight
            # back down are not a press that ends the take.
            dt = self._double_tap
            if dt is not None and dt.is_bounce():
                _log("Combo press right after the keys came up: bounce, hands-free kept")
                return
            self._state = _State.IDLE
            self._double_tap_forget()
            _log(f"{hotkey_display(self._keys)} → cancel STICKY, stop recording")
            self._fire_release()
            self._clear_key_states()

    def _check_release(self):
        """Called when any configured key is released."""
        if self._state == _State.PUSH_TO_TALK:
            if not self._all_keys_held():
                dt = self._double_tap
                if dt is not None and self._meeting_tap_cb is not None and dt.release():
                    # The second tap of two, with meetings on: end this take the
                    # ordinary way (a tap that short is dropped, nothing is
                    # pasted) and tell the app to start or finish the meeting.
                    self._state = _State.IDLE
                    self._double_tap_forget()
                    _log("Double tap → meeting toggle")
                    self._fire_release()
                    self._fire_meeting_tap()
                    self._clear_key_states()          # as a plain release does
                    return
                if dt is not None and dt.release():
                    # The second tap of two: keep recording and lock the take
                    # on, as Space does. The keys are not cleared: the take
                    # is still going, as in _enter_sticky.
                    self._state = _State.STICKY
                    _log("Double tap → STICKY mode (recording locked)")
                    self._fire_lock()
                    return
                self._state = _State.IDLE
                _log("Key released → stop PUSH_TO_TALK")
                self._fire_release()
                # Clean slate so a suppressed/missed Win key-up can't leave a
                # modifier stuck 'held' and phantom-fire on the next Ctrl press.
                self._clear_key_states()

    def _enter_sticky(self):
        """Space pressed during push-to-talk → switch to sticky."""
        self._state = _State.STICKY
        dt = getattr(self, "_double_tap", None)         # a Space lock forgets any taps before it
        if dt is not None:
            dt.reset()
        _log("Space → STICKY mode (recording locked)")
        self._fire_lock()

    # ── Callback helpers ──────────────────────────────────────────────

    def _fire_press(self):
        threading.Thread(target=self._safe_callback,
                         args=(self._on_press,), daemon=True).start()

    def _fire_release(self):
        threading.Thread(target=self._safe_callback,
                         args=(self._on_release,), daemon=True).start()

    def _fire_lock(self):
        """Hands-free just locked on. Skipped without an `on_lock` callback."""
        if self._on_lock is None:
            return
        threading.Thread(target=self._safe_callback,
                         args=(self._on_lock,), daemon=True).start()

    def _fire_cancel(self):
        """Esc-cancel — invoke the pipeline's cancel handler. Skipped when
        the constructor wasn't given an `on_cancel` callback (e.g. for
        the wizard's test listeners)."""
        if self._on_cancel is None:
            return
        threading.Thread(target=self._safe_callback,
                         args=(self._on_cancel,), daemon=True).start()

    @staticmethod
    def _safe_callback(fn):
        try:
            fn()
        except Exception as e:
            _log(f"Hotkey callback error: {e}")

    # ── Message loop (keeps the hook alive) ───────────────────────────

    def _message_loop(self):
        """Pump Windows messages to keep the low-level hook alive."""
        msg = ctypes.wintypes.MSG()
        while self._running:
            ret = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
            if ret == 0 or ret == -1:
                break
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

    # ── Polling fallback (if hook installation fails) ─────────────────

    def _poll_fallback(self):
        """Fallback: GetAsyncKeyState polling with configurable keys."""
        _log(f"Polling fallback active: {hotkey_display(self._keys)} (30ms interval)")
        while self._running:
            try:
                all_held = all(
                    any(_key_down(vk) for vk in KEY_TO_VK.get(k, []))
                    for k in self._keys
                )
                space = _key_down(VK_SPACE)
                esc = _key_down(self._cancel_vk)

                # v3.14.37 — Esc cancels any active recording. Same as the
                # hook path: discards audio, no transcription, no paste. Also
                # cancels a dictation that is still being processed.
                if esc and self._esc_cancels():
                    if self._state != _State.IDLE:
                        _log(f"[poll] Esc → CANCEL recording (was {self._state.value})")
                        self._state = _State.IDLE
                        self._double_tap_forget()
                    else:
                        _log("[poll] Esc → CANCEL the dictation being processed")
                    self._fire_cancel()
                    time.sleep(0.3)  # debounce so a held Esc doesn't re-fire
                    continue

                # A held combination is ONE activation, not a stream of them.
                # Polling only samples key state, so without this latch the
                # keys still being down after a transition read as a brand new
                # press: holding the combo produced PUSH_TO_TALK, then an
                # instant "cancel STICKY", then a fresh PUSH_TO_TALK, i.e.
                # start -> stop -> start with the user never moving a finger.
                # A fresh activation now requires the combo to be released
                # first.
                if not all_held:
                    self._poll_awaiting_release = False

                if self._state == _State.IDLE:
                    if all_held and not self._poll_awaiting_release:
                        self._state = _State.PUSH_TO_TALK
                        dt = self._double_tap
                        if dt is not None:
                            dt.press()
                        _log(f"[poll] {hotkey_display(self._keys)} → PUSH_TO_TALK")
                        self._fire_press()

                elif self._state == _State.PUSH_TO_TALK:
                    if space:
                        self._enter_sticky()
                        # The combo is still down; it must be released before
                        # it can mean "cancel".
                        self._poll_awaiting_release = True
                    elif not all_held:
                        dt = self._double_tap
                        if dt is not None and self._meeting_tap_cb is not None and dt.release():
                            self._state = _State.IDLE
                            self._double_tap_forget()
                            _log("[poll] double tap → meeting toggle")
                            self._fire_release()
                            self._fire_meeting_tap()
                        elif dt is not None and dt.release():
                            self._state = _State.STICKY
                            _log("[poll] double tap → STICKY mode (recording locked)")
                            self._fire_lock()
                        else:
                            self._state = _State.IDLE
                            _log("[poll] released → stop PUSH_TO_TALK")
                            self._fire_release()

                elif self._state == _State.STICKY:
                    dt = self._double_tap
                    if (all_held and not self._poll_awaiting_release
                            and dt is not None and dt.is_bounce()):
                        pass        # the keys bouncing straight back down, not a press
                    elif all_held and not self._poll_awaiting_release:
                        self._double_tap_forget()
                        self._state = _State.IDLE
                        _log(f"[poll] {hotkey_display(self._keys)} → cancel STICKY")
                        self._fire_release()
                        # Stop the release that ends this cancel from reading
                        # as the start of the next recording.
                        self._poll_awaiting_release = True
                        time.sleep(0.3)  # debounce

            except Exception as e:
                _log(f"Poll error: {e}")
            time.sleep(0.03)
