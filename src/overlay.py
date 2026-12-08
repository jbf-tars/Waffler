"""
Waffler - Floating Recording Overlay
Spawns overlay subprocess using frozen app's --overlay flag.
Uses bundled Python and PyObjC - fully self-contained.

Main API: RecordingOverlay().show() / .hide() / .update_level(0..1)
"""

import subprocess
import sys
import json
import time
import threading
import platform

try:
    from data_paths import data_dir as _data_dir
    import pill as _pill
except ImportError:  # imported as src.overlay
    from src.data_paths import data_dir as _data_dir
    from src import pill as _pill

_PLATFORM = platform.system()  # "Darwin", "Windows", "Linux"


# How long a caller may wait for the overlay write lock, and how long a single
# stdin write may take before the child is judged wedged. Both are generous for
# a healthy child (writes are sub-millisecond) and short enough that a stuck one
# cannot hold up a dictation.
_SEND_LOCK_TIMEOUT_S = 2.0
_WRITE_TIMEOUT_S = 2.0


class RecordingOverlay:
    """
    Floating pill-shaped recording overlay.
    Runs as a subprocess so its UI thread does not block the main app.

    Public API:
        show()                - make overlay visible
        hide()                - hide overlay (subprocess kept alive)
        update_level(float)   - push RMS level 0.0-1.0 for VU animation
        show_working(secs)    - after release: working look, elapsed, X
        end_working(result)   - "done" (short tick) or "quiet" (just hide)
        show_toast(...)       - show a message as the small pill (src/pill.py)
        hide_toast()          - take the small pill down
        set_pill_config(...)  - the idle pill and the saved positions (Mac)
        show_pill_menu(items) - the idle pill's hover menu, when it asked
        stop()                - terminate subprocess

    The idle pill (src/idle_pill.py) is opt-in. While it is off and no
    position is saved, set_pill_config sends nothing, so the subprocess gets
    exactly the commands it always did.
    """

    def _log(self, msg: str):
        """Centralized logging to app.log with timestamp."""
        from datetime import datetime
        try:
            log_file = _data_dir() / "app.log"
            with open(log_file, "a", encoding="utf-8") as f:
                ts = datetime.now().strftime("%H:%M:%S")
                f.write(f"{ts}  {msg}\n")
        except Exception:
            pass  # Don't crash if logging fails

    def __init__(self, on_cancel=None, on_stop=None, on_cancel_request=None,
                 on_toast_action=None, on_quit_request=None, on_pill_event=None):
        """
        Args:
            on_cancel:         Callback when user clicks X (discard recording)
            on_stop:           Callback when user clicks ■ (process recording)
            on_cancel_request: Callback when user clicks X (confirmation needed first)
            on_toast_action:   Callback(action: str) when user clicks a toast button
            on_quit_request:   Callback when the overlay process was asked to
                               quit from outside (AppleScript, Dock): it is the
                               same executable as the app, so a quit Apple
                               Event can reach it instead. The app quits.
            on_pill_event:     Callback(name, data) for the idle pill: "hover"
                               (it wants its menu), "action" (a menu item was
                               clicked, data["action"]) and "moved" (it was
                               dropped somewhere, data["screen"], ["cx"], ["y"]).
        """
        self._on_cancel = on_cancel
        self._on_stop   = on_stop
        self._on_cancel_request = on_cancel_request
        self._on_toast_action = on_toast_action
        self._on_quit_request = on_quit_request
        self._on_pill_event = on_pill_event
        # The idle pill and the saved positions (set_pill_config). None until
        # set; the default (off, nothing saved) is never sent, so a child that
        # was never told about them is exactly the overlay it always was.
        self._pill_config = None
        self._child_has_pill_config = False
        self._process   = None
        self._reader_thread = None
        self._visible   = False
        # v3.14.68 — per-show generation counter. Threaded through to the
        # subprocess in each {"type":"show","gen":N} command so the
        # parent-side and child-side log lines for a specific show can be
        # correlated end-to-end in app.log (grep `[overlay-dbg] … gen=N`).
        self._show_gen = 0

        # Thread safety and restart tracking
        self._send_lock = threading.Lock()  # Protect stdin writes
        # Serialises process creation. Callers previously protected only their
        # bookkeeping and then launched outside the lock without re-checking
        # liveness, so two of them (prestart racing show, or two restarts)
        # could each spawn a child. The second assignment to self._process
        # orphaned the first, leaving a stray overlay process running.
        self._start_lock = threading.RLock()
        self._restart_lock = threading.Lock()  # Protect restart state
        self._restart_count = 0             # Track restart attempts
        self._last_restart_time = 0         # For exponential backoff
        self._restart_window = 60           # Reset counter after 60s

    # ── Public API ────────────────────────────────────────────────────

    def prestart(self):
        """Pre-start the overlay subprocess so first show() is instant."""
        if self._is_alive():
            return
        self._log("[overlay] Pre-starting subprocess...")
        self._start_process()
        if self._is_alive():
            self._log(f"[overlay] ✓ Pre-started, PID={self._process.pid}")
        else:
            self._log("[overlay] Pre-start failed (will retry on first show)")

    def show(self):
        """Show the recording overlay."""
        import time as _t
        self._show_gen += 1
        t0 = _t.time()
        self._log(f"[overlay-dbg] event=parent.show.enter t={t0:.3f} gen={self._show_gen}")

        if self._is_alive():
            self._log("[overlay] Subprocess already alive, sending show command")
            self._send({"type": "show", "gen": self._show_gen})
            self._visible = True
            self._log(f"[overlay-dbg] event=parent.show.sent t={_t.time():.3f} "
                      f"gen={self._show_gen} elapsed_ms={(_t.time()-t0)*1000:.1f}")
            return

        # Subprocess not running, start it
        self._log("[overlay] Starting new subprocess...")
        if self._attempt_restart():
            self._send({"type": "show"})
            self._visible = True
        else:
            self._log("[overlay] ✗ ERROR: Failed to start subprocess after retries")
            print("[overlay] ERROR: Subprocess failed to start!", flush=True)

    def hide(self):
        """Hide the overlay (subprocess stays alive for reuse)."""
        if self._is_alive():
            self._send({"type": "hide"})
        self._visible = False

    def update_level(self, level: float):
        """
        Push an audio RMS level (0.0-1.0) to animate the VU bars.
        Safe to call from any thread at any rate.
        Auto-restarts subprocess if it died during recording.
        """
        # Detect subprocess death during recording
        if not self._is_alive():
            if self._visible:
                # Process died while recording — attempt auto-restart
                self._log("[overlay] Subprocess died during recording, attempting auto-restart...")

                if self._attempt_restart():
                    # Restart successful, resume showing overlay
                    self._send({"type": "show"})
                else:
                    # Max restarts exceeded, give up gracefully
                    self._visible = False
                    self._log("[overlay] Recording continues without overlay (subprocess unrecoverable)")
            return

        # Send level update (thread-safe)
        level = max(0.0, min(1.0, float(level)))
        # Cosmetic and ~30/sec: never let a VU frame queue behind a stalled
        # writer. Dropped frames are invisible; a blocked level loop is not.
        self._send({"type": "level", "value": level}, best_effort=True)

    def update_state(self, state: str):
        """
        Update overlay state: "recording" or "paused".
        Shows visual feedback for paused state.
        """
        if self._is_alive():
            self._send({"type": "state", "value": state})

    def show_working(self, elapsed_seconds: float = 0.0, reliable: bool = False):
        """Keep the pill on screen after release in its working look.

        The pill used to be hidden the moment the hotkey was released, so
        nothing showed that a dictation was being processed. Now it stays,
        with a slow syrup ripple, the elapsed time and an X that cancels.
        Sent about once a second by the pipeline watchdog; a stalled overlay
        never holds the watchdog up, because the update is dropped when the
        write lock is busy (``reliable`` waits briefly instead, for the first
        frame). A dead overlay is not restarted here: the dictation carries
        on without the pill.
        """
        if not self._is_alive():
            return False
        self._visible = True
        return self._send({"type": "working",
                           "elapsed_seconds": max(0.0, float(elapsed_seconds))},
                          best_effort=not reliable)

    def end_working(self, result: str = "quiet"):
        """End the working look. ``result`` "done" shows a short tick first
        (skipped while a toast is up); "quiet" just hides the pill. Toasts
        are left alone either way, so an error message that is already
        showing stays readable."""
        self._visible = False
        if self._is_alive():
            self._send({"type": "working_end",
                        "result": "done" if result == "done" else "quiet"})

    def set_progress(self, label: str, elapsed_seconds: float = 0.0):
        """
        Show a progress label + elapsed time on the pill overlay.
        Useful for the slow post-recording stages (transcribing, styling)
        so the user sees the app IS working and not frozen.
          label: short status string (e.g. "Transcribing", "Styling")
          elapsed_seconds: how long this stage has been running
        """
        if self._is_alive():
            self._send({
                "type": "progress",
                "label": label,
                "elapsed_seconds": float(elapsed_seconds),
            })

    def show_toast(self, style: str, heading: str, body: str, buttons=None,
                   timeout: float = None, reposition: bool = False):
        """
        Show a message as the small pill (src/pill.py).

        The caller still says what happened the long way, and the pill is
        worked out from it here, in one place:
        style: "cancel" | "error" | "warn" | "info"
        heading, body: the old card's words. They are the pill's description
            (VoiceOver reads it, the log keeps it); the pill itself shows the
            one short line the table in src/pill.py gives for them.
        buttons: the old card's buttons, a list of {"label", "action",
            "kind"}. At most one survives, as the table says; their actions
            are where the pill's button, cross and click get theirs.
        timeout: seconds, used where the pill's kind keeps the caller's time
            (a tip, a "Your call" that may go by itself).
        reposition: place the pill on the screen the cursor is on now, not
            where the dictation pill last was. For a message with no
            recording behind it.

        A message the table says is no longer a pop-up is logged and not
        sent.
        """
        made = _pill.pill_for(style, heading, body, buttons, timeout)
        # The words are logged for the warnings and errors, whose wording is
        # Waffler's own. An "info" message can carry something the person named
        # (a Transform of theirs is done, "Siobhan's AirPods detected"), and
        # the log goes into the bundle they may send for a bug report.
        if style in ("error", "warn", "cancel"):
            said = f"'{made.description if made else heading}'"
            shown = f"pill={made.kind} '{made.text}'" if made else "not a pop-up any more"
        else:
            said = f"({len(str(heading))} characters)"
            shown = f"pill={made.kind}" if made else "not a pop-up any more"
        self._log(f"[overlay.py] show_toast: style={style}, {shown}, said={said}")
        if made is None:
            return
        # Auto-restart if the subprocess died since the last interaction —
        # otherwise toasts would silently drop (was hit in the wild when
        # errors fired after the overlay had crashed). Toasts AFTER a pipeline
        # error are the most important ones to show, so restart is worth the
        # extra ~200 ms of cold-start here.
        if not self._is_alive():
            self._log("[overlay.py] Subprocess dead — attempting restart before toast")
            if not self._attempt_restart():
                self._log("[overlay.py] ERROR: Could not restart subprocess, toast dropped")
                return
            # After restart the pill should be visible too so the toast has an
            # anchor point; prior show() state is lost when the subprocess dies.
            if self._visible:
                self._send({"type": "show"})
        # The style still travels: hide_toast(style=...) withdraws by it.
        cmd = {
            "type": "show_toast",
            "style": style,
            "pill": made.as_dict(),
        }
        # Sent only when set.
        if reposition:
            cmd["reposition"] = True
        self._send(cmd)
        self._log("[overlay.py] show_toast command SENT successfully")

    def hide_toast(self, style: str = None):
        """Dismiss the toast popup. With ``style``, only a toast of that
        style is dismissed, so withdrawing the "still working" offer can
        never take down a message that replaced it."""
        if self._is_alive():
            cmd = {"type": "hide_toast"}
            if style:
                cmd["style"] = style
            self._send(cmd)

    @staticmethod
    def _pill_config_is_default(config) -> bool:
        return not config or (not config.get("idle") and not config.get("positions"))

    def set_meeting(self, on: bool, elapsed: float = 0.0, done: bool = False, hear=None):
        """The meeting bar (Mac): shown with the time while a meeting records,
        hidden when it ends. `done` is the few seconds after Finish, when it
        reads "Writing the notes" in place of the time. `hear` is whether it
        hears each side (src/meetings/hearing.py bar()), drawn as two meters.
        The app sends this a few times a second, so a restarted subprocess
        shows it again by itself. Never raises."""
        try:
            if self._is_alive():
                cmd = {"type": "meeting", "on": bool(on), "elapsed": float(elapsed), "done": bool(done)}
                if isinstance(hear, dict):
                    cmd["hear"] = hear
                self._send(cmd)
        except Exception as e:
            self._log(f"[overlay] meeting bar not updated: {type(e).__name__}")

    def set_pill_config(self, idle: bool, positions=None):
        """The idle pill on or off, and where the pill was dropped on each
        screen (src/idle_pill.py). Sent to the subprocess now if it is up, and
        again to every new one. Nothing is sent while both are at their
        default and the subprocess was never told otherwise."""
        config = {"idle": bool(idle), "positions": dict(positions or {})}
        self._pill_config = config
        default = self._pill_config_is_default(config)
        if not self._is_alive():
            return
        if default and not self._child_has_pill_config:
            return
        if self._send({"type": "pill_config", **config}):
            self._child_has_pill_config = not default

    def show_pill_menu(self, items):
        """The idle pill's menu, in answer to its "hover" event: a list of
        {action, label, enabled[, caption]}. The subprocess opens it only if
        the pointer is still there."""
        if self._is_alive():
            self._send({"type": "pill_menu", "items": list(items or [])})

    def _send_pill_config_to_new_child(self):
        """A fresh subprocess starts with no idle pill and no saved position;
        give it the current ones, unless they are the default. Written straight
        to the new pipe (a few hundred bytes, which a fresh pipe always takes)
        under the send lock, without _send's restart path, so a child that
        dies at once cannot make this recurse."""
        config = getattr(self, "_pill_config", None)
        self._child_has_pill_config = False
        if self._pill_config_is_default(config):
            return
        if not self._send_lock.acquire(timeout=_SEND_LOCK_TIMEOUT_S):
            return
        try:
            self._process.stdin.write(json.dumps({"type": "pill_config", **config}) + "\n")
            self._process.stdin.flush()
            self._child_has_pill_config = True
        except Exception as e:
            self._log(f"[overlay] pill config not sent to the new subprocess: {type(e).__name__}")
        finally:
            self._send_lock.release()

    def stop(self):
        """Terminate the overlay subprocess."""
        process = self._process
        if self._is_alive():
            self._send({"type": "quit"})
            time.sleep(0.15)
            try:
                process.terminate()
            except Exception:
                pass
            # Reap the process so it doesn't linger as a zombie — terminate()
            # only signals; without wait() the OS keeps the exit status until
            # the parent collects it. Guarded so a hung child can't block stop().
            try:
                process.wait(timeout=2)
            except Exception:
                pass
        self._process = None
        self._visible = False

    @property
    def visible(self):
        return self._visible and self._is_alive()

    # ── Context manager support ───────────────────────────────────────

    def __enter__(self):
        self.show()
        return self

    def __exit__(self, *_):
        self.stop()

    def __del__(self):
        try:
            self.stop()
        except Exception:
            pass

    # ── Internals ─────────────────────────────────────────────────────

    def _start_process(self):
        """Launch the overlay subprocess using frozen app's --overlay mode.

        Serialised, and a no-op if a live child already exists: two callers
        racing here used to produce two children, with the second overwriting
        the first and orphaning it.
        """
        with self._start_lock:
            if self._is_alive():
                self._log("[overlay] _start_process: a live child already "
                          "exists - not launching another")
                return
            self._start_process_locked()

    def _start_process_locked(self):
        self._log("[overlay] _start_process called")

        # Use CREATE_NO_WINDOW on Windows to avoid a console flash
        kwargs = {}
        if _PLATFORM == "Windows":
            CREATE_NO_WINDOW = 0x08000000
            kwargs["creationflags"] = CREATE_NO_WINDOW

        # When packaged via PyInstaller, sys.executable IS the Waffler app and
        # handles --overlay directly. When running from source ('python app.py'),
        # sys.executable is plain python.exe, which doesn't understand --overlay
        # on its own — we need to give it app.py as the script to execute.
        import os as _os
        if getattr(sys, 'frozen', False):
            cmd = [sys.executable, '--overlay']
        else:
            # Path to app.py at the repo root (one level above src/).
            _app_py = _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))), 'app.py')
            cmd = [sys.executable, _app_py, '--overlay']

        self._log(f"[overlay] Starting subprocess: {' '.join(cmd)}")

        try:
            self._process = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                # The child is this same app.py, which switches its stdout and
                # stderr to UTF-8 at start-up. Without a matching encoding here
                # Windows decodes the pipes as cp1252: non-ASCII lines are
                # garbled in app.log, and a byte cp1252 cannot map (0x81, 0x8D,
                # 0x8F, 0x90, 0x9D) raises in the reader thread and stops it.
                # errors='replace' keeps a stray bad byte from doing the same.
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                **kwargs,
            )
            self._log(f"[overlay] ✓ Subprocess started, PID={self._process.pid}")

            # Start stderr reader thread to log any errors
            # Bind the readers to THIS child. Reading self._process instead
            # meant that after a restart the old reader drained the NEW
            # child's pipes while the old one was left orphaned.
            _child = self._process
            self._stderr_thread = threading.Thread(
                target=self._read_stderr,
                args=(_child,),
                daemon=True,
                name="OverlayStderr",
            )
            self._stderr_thread.start()

            self._reader_thread = threading.Thread(
                target=self._read_stdout,
                args=(_child,),
                daemon=True,
                name="OverlayReader",
            )
            self._reader_thread.start()
            self._log("[overlay] Reader threads started")
            self._send_pill_config_to_new_child()

        except Exception as e:
            self._log(f"[overlay] ✗ EXCEPTION starting subprocess: {e}")
            print(f"[overlay] EXCEPTION: {e}", flush=True)
            import traceback
            self._log(f"[overlay] Traceback: {traceback.format_exc()}")

    def _is_alive(self) -> bool:
        return self._process is not None and self._process.poll() is None

    def _attempt_restart(self) -> bool:
        """Restart subprocess with exponential backoff.

        Strategy:
        - Track restart attempts within 60-second window
        - Reset counter if last restart was >60s ago
        - Apply exponential backoff: 0.5s, 1s, 2s
        - Give up after 3 attempts in window

        Returns:
            bool: True if restart successful, False if max attempts exceeded
        """
        # Compute the backoff delay + bump the counter UNDER the lock (the
        # shared restart state must be mutated atomically), but do NOT sleep
        # while holding it — a blocking time.sleep() under _restart_lock stalls
        # every other UI-trigger thread (update_level, show_toast, …) for up to
        # ~1s. Sleep happens outside the lock below.
        with self._restart_lock:  # Ensure atomic restart bookkeeping
            current_time = time.time()

            # Reset counter if last restart was >60s ago (stable period)
            if current_time - self._last_restart_time > self._restart_window:
                self._restart_count = 0

            self._restart_count += 1
            self._last_restart_time = current_time

            if self._restart_count > 3:
                self._log("[overlay] ✗ Max restart attempts (3) exceeded in 60s window, giving up")
                print("[overlay] ERROR: Max restart attempts exceeded", flush=True)
                return False

            # First attempt: no delay. Retries: exponential backoff 0.5s, 1s
            if self._restart_count > 1:
                delay = 0.5 * (2 ** (self._restart_count - 2))
                self._log(f"[overlay] Restarting subprocess in {delay}s (attempt {self._restart_count}/3)")
            else:
                delay = 0.0
                self._log("[overlay] Starting subprocess (attempt 1/3)")

        # Backoff sleep OUTSIDE the lock so other threads aren't blocked.
        if delay > 0:
            time.sleep(delay)

        self._start_process()
        success = self._is_alive()

        if success:
            self._log(f"[overlay] ✓ Subprocess restarted successfully, PID={self._process.pid}")
        else:
            self._log("[overlay] ✗ Subprocess restart failed")

        return success

    def _write_bounded(self, payload: str) -> bool:
        """Write to the child's stdin, giving up if it will not drain.

        A child that has DIED raises BrokenPipeError immediately, which callers
        already handle. A child that is ALIVE but has stopped reading is worse:
        the pipe buffer fills and write/flush block forever while holding the
        send lock, stalling everything behind it. That is how a wedged overlay
        could stop a finished recording ever being transcribed.

        The write runs on a short-lived thread so it can be abandoned. If it
        does not finish in time the child is killed, which breaks the pipe and
        releases the stranded thread.
        """
        done = threading.Event()
        failure = []

        def _do_write():
            try:
                self._process.stdin.write(payload)
                self._process.stdin.flush()
            except BaseException as e:      # noqa: BLE001 - handed to caller
                failure.append(e)
            finally:
                done.set()

        threading.Thread(target=_do_write, daemon=True, name="OverlayWrite").start()
        if not done.wait(_WRITE_TIMEOUT_S):
            self._log(f"[overlay] stdin write blocked for {_WRITE_TIMEOUT_S}s - "
                      f"child is not reading; terminating it")
            try:
                self._process.kill()
            except Exception:
                pass
            return False
        if failure:
            raise failure[0]
        return True

    def _send(self, data: dict, best_effort: bool = False) -> bool:
        """Write a JSON command to the subprocess stdin (thread-safe).

        Auto-restarts the subprocess on broken pipe (e.g. after sleep/wake).

        Returns:
            bool: True if command sent successfully, False otherwise
        """
        if not self._is_alive():
            return False

        # Acquire the write lock WITHOUT the risk of waiting forever behind a
        # stalled writer. Level updates arrive ~30 times a second and are purely
        # cosmetic, so they take the lock only if it is free and are dropped
        # otherwise (coalescing naturally). Everything else waits, but briefly.
        if best_effort:
            if not self._send_lock.acquire(blocking=False):
                return False
        elif not self._send_lock.acquire(timeout=_SEND_LOCK_TIMEOUT_S):
            self._log(f"[overlay] send lock busy for {_SEND_LOCK_TIMEOUT_S}s "
                      f"(type={data.get('type','')}) - dropping command")
            return False
        try:
            try:
                import time as _t
                t_before = _t.time()
                if not self._write_bounded(json.dumps(data) + chr(10)):
                    # Child alive but not draining stdin: the pipe filled and
                    # this write would have blocked forever. Treat as dead.
                    raise BrokenPipeError("write timed out - child not reading stdin")
                # v3.14.68 — log the write timing on show/_space_changed so a
                # delay between parent-flush and child-dispatch can be seen.
                _ctype = data.get("type", "")
                if _ctype in ("show", "_space_changed"):
                    self._log(
                        f"[overlay-dbg] event=parent.send t={_t.time():.3f} "
                        f"type={_ctype} gen={data.get('gen','')} "
                        f"flush_ms={(_t.time()-t_before)*1000:.2f}"
                    )
                return True
            except (BrokenPipeError, OSError) as e:
                self._log(f"[overlay] ⚠️  Broken pipe during send: {e} — restarting subprocess")
                # Kill the frozen process and restart
                try:
                    self._process.kill()
                except Exception:
                    pass
                self._process = None
        finally:
            self._send_lock.release()

        # Restart outside the send_lock to avoid deadlock
        self._log("[overlay] Auto-restarting after broken pipe...")
        self._start_process()
        if self._is_alive():
            self._log("[overlay] ✓ Auto-restart successful")
            with self._send_lock:
                try:
                    # The fresh subprocess starts hidden. If the overlay was
                    # visible, re-send `show` first — otherwise replaying a bare
                    # `level` update leaves the pill invisible and it silently
                    # vanishes mid-recording. Skip if the failed command IS a
                    # `show` (the replay below already shows it).
                    if self._visible and data.get("type") != "show":
                        self._process.stdin.write(json.dumps({"type": "show"}) + "\n")
                    # Retry the original command
                    self._process.stdin.write(json.dumps(data) + "\n")
                    self._process.stdin.flush()
                    return True
                except Exception:
                    return False
        return False

    def _read_stdout(self, proc=None):
        """Read event callbacks from subprocess stdout.

        ``proc`` is the child this thread belongs to, so a restart cannot leave
        this thread draining a different child's pipe.
        """
        proc = proc or self._process
        if not proc or not proc.stdout:
            self._log("[overlay] _read_stdout: no process or stdout")
            return

        self._log("[overlay] _read_stdout: started reading")

        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                data  = json.loads(line)
                event = data.get("event")
                self._log(f"[overlay] Received event: {event}")

                if event == "cancel" and self._on_cancel:
                    self._on_cancel()
                elif event == "cancel_request":
                    if self._on_cancel_request:
                        self._on_cancel_request()
                    elif self._on_cancel:
                        self._on_cancel()
                elif event == "stop" and self._on_stop:
                    self._on_stop()
                elif event == "toast_action" and self._on_toast_action:
                    self._on_toast_action(data.get("action", ""))
                elif event == "quit_request" and self._on_quit_request:
                    self._on_quit_request()
                elif event in ("meeting_finish", "meeting_notice"):
                    callback = getattr(self, "_on_pill_event", None)
                    if callback:
                        try:
                            callback(event, data)
                        except Exception as e:
                            self._log(f"[overlay] {event} not handled: {type(e).__name__}: {e}")
                elif event in ("pill_hover", "pill_action", "pill_moved"):
                    callback = getattr(self, "_on_pill_event", None)
                    if callback:
                        try:
                            callback(event[len("pill_"):], data)
                        except Exception as e:
                            self._log(f"[overlay] {event} not handled: {type(e).__name__}: {e}")
            except json.JSONDecodeError:
                pass

        self._log("[overlay] _read_stdout: ended (subprocess stdout closed)")

    def _read_stderr(self, proc=None):
        """Read and log errors from subprocess stderr.

        ``proc`` is the child this thread belongs to. Defaulting to the current
        one keeps older callers working, but every internal caller passes it so
        a restart cannot make this thread drain someone else's pipe.
        """
        proc = proc or self._process
        if not proc or not proc.stderr:
            return

        for line in proc.stderr:
            line = line.strip()
            if line:
                self._log(f"[overlay STDERR] {line}")
