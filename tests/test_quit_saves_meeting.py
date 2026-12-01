"""Quitting, updating or restarting Waffler never kills a meeting.

Before: the update check looked only at dictation, update and restart ended
with ``os._exit`` (which skips every exit handler), the meeting was saved
only from an ``atexit`` hook, and the quit backstop ended the process 2 s
after a quit while saving a meeting needs far longer. So a quit, an update
or "Restart Waffler" during a meeting lost the end of it.

Now there is one safe stop (src/safe_exit.py) that every way out goes
through: Quit (menu, Cmd-Q, Dock, AppleScript), the update, the restart and
a termination signal. It stops a running recording (its last audio goes to
disk), and the backstop gives it the few seconds that takes; the rest is
written down on the next start (tests/test_quit_during_meeting.py). An
update or a restart waits until no meeting is being recorded or written up.

Offline: fake meetings and a fake engine, no audio devices, no providers.
app.py cannot be imported in tests, so its functions are lifted from the
source, as the other app.py tests do.
"""
import ast
import os
import signal
import sys
import threading
import time
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

import quit_flow  # noqa: E402
import safe_exit  # noqa: E402
import user_messages as um  # noqa: E402

APP_PY = (ROOT / "app.py").read_text(encoding="utf-8")
_TREE = ast.parse(APP_PY)


def _node(name, cls=None):
    body = _TREE.body
    if cls:
        body = next(n for n in body if isinstance(n, ast.ClassDef) and n.name == cls).body
    return next(n for n in body if isinstance(n, ast.FunctionDef) and n.name == name)


def _lift(ns, *names, cls=None):
    nodes = [_node(n, cls) for n in names]
    exec(compile(ast.Module(nodes, []), "<app.py>", "exec"), ns)
    return ns


# ── fakes ────────────────────────────────────────────────────────────────────

class FakeMeetings:
    """The part of MeetingsController the safe stop uses."""

    def __init__(self, busy=""):
        self._busy = busy
        self.calls = []

    def busy(self):
        return self._busy

    def shutdown(self, timeout=None):
        self.calls.append(("shutdown", timeout))
        self._busy = ""


class FakeRecorder:
    def __init__(self):
        self.pending = 0
        self._finishing = set()

    def busy(self, note_id):
        return self.pending > 0 or note_id in self._finishing

    def busy_any(self):
        return self.pending > 0 or bool(self._finishing)


class FakeService:
    """The engine, as far as MeetingsController.shutdown/busy look at it.
    Stopping queues two chunks that a worker saves a little later."""

    def __init__(self, recording=True, save_each_s=0.05):
        self.recording = recording
        self.recorder = FakeRecorder()
        self.save_each_s = save_each_s
        self.stopped = 0
        self.saved = []

    def state(self):
        return {"recording": self.recording, "note_id": "n1" if self.recording else None}

    def stop_recording(self):
        self.stopped += 1
        self.recording = False
        self.recorder.pending = 2

        def worker():
            while self.recorder.pending:
                time.sleep(self.save_each_s)
                self.saved.append("chunk")
                self.recorder.pending -= 1
        threading.Thread(target=worker, daemon=True).start()
        return {"id": "n1"}


def _ctl(service):
    from src import meetings_ctl
    c = meetings_ctl.MeetingsController(log=lambda m: None)
    c._service = service
    return c, meetings_ctl


# ── MeetingsController: busy and a shutdown that saves ───────────────────────

def test_busy_says_a_meeting_is_being_recorded():
    c, mc = _ctl(FakeService(recording=True))
    assert c.busy() == mc.MEETING_RECORDING


def test_busy_says_a_meeting_is_being_written_up():
    svc = FakeService(recording=False)
    c, mc = _ctl(svc)
    assert c.busy() == ""
    svc.recorder.pending = 1                    # chunks still being saved
    assert c.busy() == mc.MEETING_WRITING
    svc.recorder.pending = 0
    svc.recorder._finishing.add("n1")           # its last part being written down
    assert c.busy() == mc.MEETING_WRITING
    svc.recorder._finishing.clear()
    c._writing.add("n1")                        # notes being written after that
    assert c.busy() == mc.MEETING_WRITING


def test_busy_is_empty_before_meetings_are_ever_used():
    from src import meetings_ctl
    assert meetings_ctl.MeetingsController().busy() == ""


def test_shutdown_stops_the_recording_and_leaves_the_writing_down_for_next_time():
    """The stop puts the last audio on disk; the chunks still queued for the
    transcriber are not waited for (the next start writes them down:
    tests/test_quit_during_meeting.py)."""
    svc = FakeService(recording=True, save_each_s=10)
    c, mc = _ctl(svc)
    t = time.monotonic()
    c.shutdown(timeout=5)
    assert time.monotonic() - t < 2
    assert svc.stopped == 1
    assert svc.recording is False


def test_shutdown_with_no_recording_does_nothing():
    svc = FakeService(recording=False)
    c, mc = _ctl(svc)
    c.shutdown(timeout=5)
    assert svc.stopped == 0


def test_stopping_a_meeting_counts_as_writing_up_until_the_notes_are_done(monkeypatch):
    svc = FakeService(recording=True, save_each_s=0)
    c, mc = _ctl(svc)
    seen = []
    monkeypatch.setattr(c, "_watch", lambda note_id: seen.append(note_id))
    c.stop()
    assert "n1" in c._writing and seen == ["n1"]


# ── the safe stop ────────────────────────────────────────────────────────────

def test_safe_stop_saves_a_running_meeting_and_tells_the_user():
    m = FakeMeetings(busy="a meeting is being recorded")
    told, logs = [], []
    s = safe_exit.SafeStop(lambda: m, log=logs.append, tell_user=lambda: told.append(1))
    assert s.busy()
    s.run()
    assert m.calls == [("shutdown", safe_exit.MEETING_SAVE_S)]
    assert told == [1]
    assert not s.busy()


def test_safe_stop_is_quiet_when_no_meeting_is_running():
    m = FakeMeetings()
    told = []
    s = safe_exit.SafeStop(lambda: m, tell_user=lambda: told.append(1), log=lambda _m: None)
    s.run()
    assert told == []
    assert m.calls == [("shutdown", safe_exit.MEETING_SAVE_S)]   # harmless: nothing to stop


def test_safe_stop_with_meetings_never_opened_does_nothing():
    s = safe_exit.SafeStop(lambda: None, log=lambda _m: None)
    assert s.busy() == ""
    s.run()


def test_safe_stop_survives_a_failing_shutdown():
    class Broken(FakeMeetings):
        def shutdown(self, timeout=None):
            raise RuntimeError("boom")
    logs = []
    safe_exit.SafeStop(lambda: Broken("a meeting is being recorded"), log=logs.append).run()
    assert any("boom" in m or "RuntimeError" in m for m in logs)


def test_the_grace_is_long_enough_for_the_save_while_a_meeting_is_busy():
    m = FakeMeetings(busy="a meeting is being recorded")
    s = safe_exit.SafeStop(lambda: m, log=lambda _m: None)
    assert s.grace_s(2.0) >= safe_exit.MEETING_SAVE_S + 5
    m._busy = ""
    assert s.grace_s(2.0) == 2.0


def test_exit_saves_first_then_ends_the_process():
    order = []
    m = FakeMeetings(busy="a meeting is being recorded")
    m.shutdown = lambda timeout=None: order.append("saved")
    s = safe_exit.SafeStop(lambda: m, log=lambda _m: None)
    s.exit(0, hard_exit=lambda code: order.append(f"exit {code}"))
    assert order == ["saved", "exit 0"]


# ── the quit backstop waits for the save ────────────────────────────────────

class FakeTimer:
    made = []

    def __init__(self, delay, fn):
        self.delay, self.fn, self.daemon = delay, fn, False
        FakeTimer.made.append(self)

    def start(self):
        pass


def test_quit_controller_takes_the_grace_at_the_moment_of_quitting():
    FakeTimer.made = []
    grace = {"s": 2.0}
    qc = quit_flow.QuitController([], hard_exit=lambda c: None, log=lambda m: None,
                                  grace_s=lambda: grace["s"], timer=FakeTimer)
    grace["s"] = 45.0
    qc.quit("test")
    assert FakeTimer.made[0].delay == 45.0


def test_quit_during_a_meeting_saves_it_before_the_app_ends_and_the_backstop_waits():
    """A QuitController built from app._quit_steps with a meeting recording:
    the meeting is saved first, and the backstop is not armed shorter than
    the save may take."""
    did = []
    m = FakeMeetings(busy="a meeting is being recorded")
    m.shutdown = lambda timeout=None: (did.append("meeting saved"), setattr(m, "_busy", ""))
    stop = safe_exit.SafeStop(lambda: m, log=lambda _m: None)

    class Platform:
        @staticmethod
        def system():
            return "Windows"

    class Thing:
        def __init__(self, name):
            self.name = name

        def stop(self):
            did.append(f"{self.name}.stop")

        def destroy(self):
            did.append("end app")

    ns = _lift({"_platform": Platform, "_tray_icon": Thing("tray"), "_window_ref": Thing("w"),
                "_should_quit": False, "_safe_stop": stop}, "_quit_steps")
    steps = ns["_quit_steps"]()
    assert steps[0][0] == "meeting"
    FakeTimer.made = []
    exits = []
    qc = quit_flow.QuitController(steps, hard_exit=exits.append, log=lambda _m: None,
                                  grace_s=lambda: stop.grace_s(quit_flow.QUIT_GRACE_S),
                                  timer=FakeTimer)
    qc.quit("Cmd-Q")
    assert did == ["meeting saved", "tray.stop", "end app"]
    assert FakeTimer.made[0].delay >= safe_exit.MEETING_SAVE_S
    assert exits == []


def test_quit_app_arms_the_backstop_from_the_safe_stop():
    body = ast.get_source_segment(APP_PY, _node("_quit_app"))
    assert "grace_s=" in body and "_safe_stop" in body


def test_a_quit_from_appkit_during_a_meeting_is_finished_off_the_main_thread():
    """Cmd-Q, the Dock, AppleScript: AppKit waits on the main thread, so a
    meeting being saved there would freeze the window. The terminate is put
    off, the save runs on a thread, and the quit comes back once it's saved."""
    started = []

    class Thread:
        def __init__(self, target=None, args=(), daemon=None, name=None):
            self.target, self.args, self.daemon = target, args, daemon

        def start(self):
            started.append((self.target, self.args, self.daemon))

    quits = []
    busy = {"v": "a meeting is being recorded"}
    ns = _lift({"threading": types.SimpleNamespace(Thread=Thread),
                "_safe_stop": types.SimpleNamespace(busy=lambda: busy["v"]),
                "_quit_app": lambda r: quits.append(r) or True,
                "_quit_controller": None, "_should_quit": False},
               "_quit_from_appkit")
    assert ns["_quit_from_appkit"]("Cmd-Q") is False        # not yet: the meeting is saved first
    assert quits == [] and started and started[0][1] == ("Cmd-Q",) and started[0][2] is True
    busy["v"] = ""
    assert ns["_quit_from_appkit"]("Cmd-Q") is True          # nothing to save: quit now
    assert quits == ["Cmd-Q"]


def test_a_second_quit_while_the_meeting_is_saved_does_not_cut_it_short():
    ns = _lift({"threading": threading,
                "_safe_stop": types.SimpleNamespace(busy=lambda: ""),
                "_quit_app": lambda r: True,
                "_quit_controller": types.SimpleNamespace(quitting=True),
                "_should_quit": False},
               "_quit_from_appkit")
    assert ns["_quit_from_appkit"]("Cmd-Q") is False


def test_window_closing_hands_real_quits_to_quit_from_appkit():
    closing = ast.get_source_segment(APP_PY, _node("_on_window_closing"))
    assert "_quit_from_appkit(reason)" in closing


def test_menu_bar_quit_does_not_hold_the_main_thread_while_saving():
    assert "_quit_from_menu(" in ast.get_source_segment(APP_PY, _node("_tray_quit"))
    started = []

    class Thread:
        def __init__(self, target=None, args=(), daemon=None, name=None):
            self.target, self.args = target, args

        def start(self):
            started.append(self.args)

    quits = []
    ns = _lift({"threading": types.SimpleNamespace(Thread=Thread),
                "_safe_stop": types.SimpleNamespace(busy=lambda: "a meeting is being recorded"),
                "_quit_app": lambda r: quits.append(r)}, "_quit_from_menu")
    ns["_quit_from_menu"]("menu")
    assert started == [("menu",)] and quits == []


def test_the_meeting_is_still_saved_by_the_exit_hook_as_a_last_resort():
    body = ast.get_source_segment(APP_PY, _node("_get_meetings"))
    assert "atexit.register" in body


# ── update waits for the meeting ─────────────────────────────────────────────

def _install(monkeypatch, meetings_busy, pipeline=None):
    installed, order = [], []
    stop = types.SimpleNamespace(busy=lambda: meetings_busy,
                                 run=lambda: order.append("safe stop"))
    logged = []
    ns = {"os": os, "_pipeline": pipeline, "_log_to_file": logged.append,
          "_safe_stop": stop, "_safe_exit": safe_exit,
          "UPDATE_INSTALL_FAILED": um.UPDATE_INSTALL_FAILED,
          "UPDATE_WAITING": um.UPDATE_WAITING,
          "UPDATE_WAITING_MEETING": um.UPDATE_WAITING_MEETING,
          "DOWNLOAD_PAGE": um.DOWNLOAD_PAGE}
    _lift(ns, "_update_would_interrupt")
    _lift(ns, "install_update_and_restart", cls="Api")
    hooks = []
    fake = types.SimpleNamespace(
        get_progress=lambda: {"path": "/t/Waffler.dmg"},
        set_before_exit=hooks.append,
        install_and_restart=lambda p: (order.append("install"), installed.append(p)))
    import src
    monkeypatch.setattr(src, "updater", fake, raising=False)
    monkeypatch.setitem(sys.modules, "src.updater", fake)
    r = ns["install_update_and_restart"](None, "/t/Waffler.dmg")
    return r, installed, order, hooks, logged


@pytest.mark.parametrize("why", ["a meeting is being recorded", "a meeting is being written up"])
def test_update_waits_while_a_meeting_is_recorded_or_written_up(monkeypatch, why):
    r, installed, order, _hooks, logged = _install(monkeypatch, why)
    assert r == {"ok": False, "busy": True, "error": um.UPDATE_WAITING_MEETING}
    assert installed == [] and order == []
    assert any(why in m for m in logged)


def test_update_goes_ahead_through_the_safe_stop_once_the_meeting_is_done(monkeypatch):
    r, installed, order, hooks, _logged = _install(monkeypatch, "")
    assert installed == ["/t/Waffler.dmg"]
    assert order == ["safe stop", "install"], "the safe stop runs before the installer"
    assert hooks, "the updater's own exit is given the safe stop too"


def test_update_waiting_message_is_plain():
    for text in (um.UPDATE_WAITING_MEETING, um.RESTART_WAITING_MEETING,
                 um.MEETING_SAVING_HEADING, um.MEETING_SAVING_BODY):
        assert "!" not in text and "Natter" not in text
    assert "Waffler" in um.UPDATE_WAITING_MEETING


def test_updater_exit_runs_the_hook_before_ending_the_process(monkeypatch):
    import updater
    order = []
    monkeypatch.setattr(updater.os, "_exit", lambda code: order.append(f"exit {code}"))
    monkeypatch.setattr(updater, "_before_exit", None)
    updater.set_before_exit(lambda: order.append("safe stop"))
    updater._exit_process(0)
    assert order == ["safe stop", "exit 0"]
    updater.set_before_exit(lambda: (_ for _ in ()).throw(RuntimeError("x")))
    order.clear()
    updater._exit_process(0)
    assert order == ["exit 0"], "a failing hook must not keep the process alive"
    updater.set_before_exit(None)


def test_updater_never_calls_os_exit_directly():
    tree = ast.parse((ROOT / "src" / "updater.py").read_text(encoding="utf-8"))
    callers = []
    for fn in ast.walk(tree):
        if isinstance(fn, ast.FunctionDef):
            for n in ast.walk(fn):
                if (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                        and n.func.attr == "_exit"):
                    callers.append(fn.name)
    assert callers == ["_exit_process"]


# ── restart waits for the meeting ────────────────────────────────────────────

def _restart(meetings_busy):
    order, deferred = [], []
    stop = types.SimpleNamespace(busy=lambda: meetings_busy["v"])

    def run_when_idle(busy, action, **_kw):
        if busy():
            deferred.append(action)
            return True
        action()
        return False

    ns = {"_safe_stop": stop, "_log_to_file": lambda m: None,
          "_safe_exit": types.SimpleNamespace(run_when_idle=run_when_idle),
          "_relaunch_and_exit": lambda: order.append("relaunch"),
          "RESTART_WAITING_MEETING": um.RESTART_WAITING_MEETING,
          "_restart_deferred": [False]}
    _lift(ns, "restart_app", cls="Api")
    return ns, order, deferred


def test_restart_during_a_meeting_waits_until_it_is_saved():
    busy = {"v": "a meeting is being recorded"}
    ns, order, deferred = _restart(busy)
    r = ns["restart_app"](None)
    assert r == {"ok": True, "deferred": True, "message": um.RESTART_WAITING_MEETING}
    assert order == [], "no restart while the meeting runs"
    busy["v"] = ""
    deferred[0]()
    assert order == ["relaunch"]


def test_restart_with_no_meeting_goes_now():
    ns, order, _ = _restart({"v": ""})
    assert ns["restart_app"](None) == {"ok": True}
    assert order == ["relaunch"]


def test_relaunch_ends_through_the_safe_stop_not_os_exit():
    body = ast.get_source_segment(APP_PY, _node("_relaunch_and_exit"))
    assert "_safe_stop.exit(" in body and "os._exit" not in body
    assert "os._exit" not in ast.get_source_segment(APP_PY, _node("restart_app", "Api"))


def test_the_window_says_when_a_restart_waits():
    js = (ROOT / "ui" / "app.js").read_text(encoding="utf-8")
    seg = js[js.index("await pywebview.api.restart_app()") - 200:][:800]
    assert "deferred" in seg


def test_run_when_idle_runs_now_or_once_the_meeting_is_done():
    ran = []
    assert safe_exit.run_when_idle(lambda: "", lambda: ran.append("now"),
                                   log=lambda m: None) is False
    assert ran == ["now"]

    state = {"n": 3}

    def busy():
        state["n"] -= 1
        return "a meeting is being recorded" if state["n"] > 0 else ""
    done = threading.Event()
    assert safe_exit.run_when_idle(busy, lambda: (ran.append("later"), done.set()),
                                   log=lambda m: None, poll_s=0.01) is True
    assert done.wait(5)
    assert ran == ["now", "later"]


# ── a termination signal goes through the same quit ──────────────────────────

def test_signals_are_routed_to_the_shared_quit():
    registered = {}
    fake_signal = types.SimpleNamespace(
        SIGTERM=signal.SIGTERM, SIGHUP=getattr(signal, "SIGHUP", 1),
        signal=lambda sig, fn: registered.__setitem__(sig, fn))
    quits = []
    got = threading.Event()
    safe_exit.install_signal_handlers(lambda reason: (quits.append(reason), got.set()),
                                      signal_module=fake_signal, log=lambda m: None)
    assert signal.SIGTERM in registered
    registered[signal.SIGTERM](signal.SIGTERM, None)
    assert got.wait(5)
    assert quits and "signal" in quits[0]


def test_app_installs_the_signal_handlers_at_start():
    assert "_safe_exit.install_signal_handlers(_quit_app" in ast.get_source_segment(
        APP_PY, _node("main"))
