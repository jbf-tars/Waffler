"""One safe stop for every way Waffler's process ends.

Quit (the menus, Cmd-Q, the Dock, AppleScript, log out), "Restart to
update", "Restart Waffler" and a termination signal all end the process.
Each goes through ``SafeStop`` first: a meeting still recording is stopped,
which puts the last of its audio on disk, and then Waffler goes. It does not
wait for the meeting to be written down: the audio is on disk as it is
recorded, and the next start writes down what is left and writes the notes
(src/meetings/service.py finishes a meeting Waffler closed in the middle of).

An update or a restart is not something the person needs this second, so
while a meeting is recorded or written up it waits (``run_when_idle``)
instead of stopping it. A quit is asked for now, so it stops the meeting,
and the quit backstop (src/quit_flow.py) is given the few seconds that takes
(``grace_s``).

No AppKit and no meetings engine here: the caller hands in the meetings
controller, so this runs in tests on any platform.
"""
import os
import threading
import time
from typing import Callable, Optional

# How long stopping a meeting may take at a quit (MeetingsController.shutdown:
# the recorder's thread is joined and the last of the audio saved to disk).
MEETING_SAVE_S = 12.0
# How long after a quit the process may still be running while a meeting is
# stopped, before the backstop ends it.
MEETING_GRACE_S = MEETING_SAVE_S + 5.0
# How often a waiting update or restart looks again.
DEFER_POLL_S = 2.0


class SafeStop:
    """Stops and saves a running meeting before the process ends.

    ``get_meetings`` returns the meetings controller, or None when meetings
    were never opened (then there is nothing to save). ``tell_user`` is
    called once when there is a meeting to save, so the person knows why
    Waffler is taking a moment. Runs one at a time; running it again is
    harmless.
    """

    def __init__(self, get_meetings: Callable[[], object], *,
                 log: Callable[[str], None] = print,
                 tell_user: Callable[[], None] = lambda: None,
                 save_s: float = MEETING_SAVE_S):
        self._get = get_meetings
        self._log = log
        self._tell_user = tell_user
        self._save_s = float(save_s)
        self._lock = threading.Lock()

    def _meetings(self):
        try:
            return self._get()
        except Exception:
            return None

    def busy(self) -> str:
        """What a stop would cut off: "a meeting is being recorded", "a
        meeting is being written up", or "" when nothing would."""
        m = self._meetings()
        if m is None:
            return ""
        try:
            return m.busy() or ""
        except Exception:
            return ""

    def grace_s(self, idle_s: float) -> float:
        """The quit backstop: long enough to save a meeting, else ``idle_s``."""
        return MEETING_GRACE_S if self.busy() else float(idle_s)

    def run(self) -> None:
        """Stop a running meeting and wait (up to ``save_s``) until its last
        audio is on disk."""
        with self._lock:
            m = self._meetings()
            if m is None:
                return
            why = self.busy()
            if why:
                self._safe_log(f"[exit] {why}: stopping it before Waffler closes; the rest is finished next time")
                try:
                    self._tell_user()
                except Exception:
                    pass
            t = time.monotonic()
            try:
                m.shutdown(timeout=self._save_s)
            except Exception as e:  # noqa: BLE001 - the process still has to end
                self._safe_log(f"[exit] saving the meeting failed: {type(e).__name__}: {e}")
                return
            if why:
                self._safe_log(f"[exit] meeting stopped in {time.monotonic() - t:.1f}s")

    def exit(self, code: int = 0, hard_exit: Callable[[int], None] = os._exit) -> None:
        """Save, then end the process at once (restart, update)."""
        try:
            self.run()
        finally:
            hard_exit(code)

    def _safe_log(self, msg: str) -> None:
        try:
            self._log(msg)
        except Exception:
            pass


def run_when_idle(busy: Callable[[], str], action: Callable[[], None], *,
                  log: Callable[[str], None] = print,
                  poll_s: float = DEFER_POLL_S,
                  sleep: Callable[[float], None] = time.sleep) -> bool:
    """Run ``action`` now when ``busy()`` is "", else on a thread once it is.

    True when it was put off (a meeting is being recorded or written up),
    False when it ran now.
    """
    why = busy()
    if not why:
        action()
        return False
    try:
        log(f"[exit] waiting: {why}")
    except Exception:
        pass

    def wait():
        while True:
            sleep(poll_s)
            try:
                if not busy():
                    break
            except Exception:
                break
        action()

    threading.Thread(target=wait, daemon=True, name="exit-when-idle").start()
    return True


def install_signal_handlers(quit_fn: Callable[[str], object], *,
                            signal_module=None,
                            log: Callable[[str], None] = print) -> None:
    """SIGTERM (and SIGHUP where there is one) quit Waffler the normal way,
    through ``quit_fn``, instead of ending it on the spot. The quit runs on a
    thread: a signal handler must return quickly."""
    if signal_module is None:
        import signal as signal_module

    def handler(signum, _frame):
        reason = f"signal {signum}"
        threading.Thread(target=quit_fn, args=(reason,), daemon=True,
                         name="quit-on-signal").start()

    for name in ("SIGTERM", "SIGHUP"):
        sig: Optional[int] = getattr(signal_module, name, None)
        if sig is None:
            continue
        try:
            signal_module.signal(sig, handler)
        except (ValueError, OSError) as e:      # not the main thread, or not allowed here
            try:
                log(f"[exit] could not take {name}: {e}")
            except Exception:
                pass
