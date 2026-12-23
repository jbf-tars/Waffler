"""When the practice in setup, or a dictation, doesn't work: the true reason.

  * Windows has a switch that keeps every desktop app from the microphone. With
    it off a recording opens and is silent, and Waffler said "your microphone
    may be muted" (or that it had been reset). It says the microphone is
    blocked now, with a button to the switch. Only after silence: a reading of
    the switch never stops a recording.
  * A microphone that won't open at all said "heard silence" in setup.
  * Free, on this computer, or through Waffler Plus, a practice that failed
    blamed a Groq or OpenAI key the person never had.
"""
import ast
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

import account  # noqa: E402
import local_stt  # noqa: E402
import mac_permissions as mp  # noqa: E402
import mic_users as mu  # noqa: E402
import preflight  # noqa: E402
import user_messages as um  # noqa: E402
from _pipeline_harness import make_pipeline, wait_for  # noqa: E402

APP = (ROOT / "app.py").read_text(encoding="utf-8")
JS = (ROOT / "ui" / "app.js").read_text(encoding="utf-8")
K = mu.CONSENT_KEY


class Reg:
    def __init__(self, **values):
        self.values = {K: values.get("apps"), K + "\\NonPackaged": values.get("desktop")}

    def value(self, path, name):
        return self.values.get(path) if name == "Value" else None


@pytest.mark.parametrize("mine, machine, blocked", [
    (Reg(apps="Allow", desktop="Allow"), Reg(apps="Allow"), False),
    (Reg(), Reg(), False),                                      # never touched: nothing written
    (Reg(apps="Deny", desktop="Allow"), Reg(apps="Allow"), True),
    (Reg(apps="Allow", desktop="Deny"), Reg(apps="Allow"), True),
    (Reg(apps="Allow", desktop="Allow"), Reg(apps="Deny"), True),
    (Reg(apps="Prompt"), Reg(), False),
])
def test_the_switches_in_windows_settings_are_read(mine, machine, blocked):
    assert mu.windows_mic_blocked(mine, machine) is blocked


def test_a_registry_that_cannot_be_read_blames_nothing():
    class Broken:
        def value(self, *_a):
            raise OSError("no")
    assert mu.windows_mic_blocked(Broken(), Broken()) is False
    assert mp.windows_mic_blocked(platform="darwin", read=lambda: True) is False, "a Mac has its own answer"
    assert mp.windows_mic_blocked(platform="win32", read=lambda: True) is True


def test_the_settings_button_opens_windows_own_page():
    opened = []
    assert mp.open_pane("microphone", platform="win32", start=opened.append) == {"ok": True}
    assert opened == ["ms-settings:privacy-microphone"]
    assert mp.open_pane("accessibility", platform="win32", start=opened.append) == {"ok": False}
    assert mp.request_microphone(platform="win32", start=opened.append)["ok"] is True
    assert len(opened) == 1, "nothing to allow while it is not blocked"
    r = mp.request_microphone(platform="win32", start=opened.append, blocked=lambda: True)
    assert r["opened_settings"] is True and len(opened) == 2


# ── an ordinary dictation ───────────────────────────────────────────────────

def test_a_silent_dictation_on_windows_says_the_microphone_is_blocked(tmp_path, monkeypatch):
    p = make_pipeline(tmp_path)
    p._current_press_id = 1
    monkeypatch.setattr(mp, "windows_mic_blocked", lambda *a, **k: True)
    p._show_no_audio_toast()
    assert wait_for(lambda: p.overlay.toasts())
    (toast,) = p.overlay.toasts()
    assert (toast["heading"], toast["body"]) == um.PERMISSION_MESSAGES["microphone_windows"]
    assert toast["buttons"][0]["action"] == "open_mic_settings"
    assert mp.PANE_ACTIONS["open_mic_settings"] == "microphone"


def test_a_dead_silent_take_is_not_called_a_reset_when_windows_blocked_it():
    dead = APP[APP.index("                        if rms_is_dead and "):]
    dead = dead[:dead.index('heading="Mic reset"')]
    assert "windows_mic_blocked()" in dead and "_show_no_audio_toast" in dead


def test_the_ready_check_knows_it_too(monkeypatch):
    check = types.SimpleNamespace(deps=types.SimpleNamespace(mic_permission=None, platform="win32"))
    monkeypatch.setattr(preflight._import("mac_permissions"), "windows_mic_blocked", lambda *a, **k: True)
    assert preflight.Check._mic_permission(check) == "denied"
    monkeypatch.setattr(preflight._import("mac_permissions"), "windows_mic_blocked", lambda *a, **k: False)
    assert preflight.Check._mic_permission(check) == "not_applicable"


# ── setup's practice ────────────────────────────────────────────────────────

NAMES = ("_wizard_on_press", "_wizard_on_release", "_push_wizard_silent", "_push_wizard_error",
         "_wizard_practice_error")


class Recorder:
    def __init__(self, audio=b"", fails=None):
        self.audio, self.fails, self.rebuilt = audio, fails, 0

    def start(self):
        if self.fails:
            raise self.fails

    def stop(self):
        return self.audio

    def get_level(self):
        return 0

    def force_rebuild(self):
        self.rebuilt += 1


def practice(monkeypatch, recorder, hear=None, local=False, plus=False, blocked=False):
    """app.py's own practice functions with a pretend recorder and transcriber."""
    import os
    import threading
    tree = ast.parse(APP)
    nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in NAMES]
    assert {n.name for n in nodes} == set(NAMES)
    said = []
    monkeypatch.setattr(mp, "mic_blocked", lambda *a, **k: blocked)

    class Ears:
        def transcribe_sync(self, _audio):
            raise hear
    ns = dict(_wizard_recording=False, _wizard_result=None, _wizard_recorder=recorder, _wizard_overlay=None,
              _wizard_transcriber=Ears(), _window=None, os=os, threading=threading, _mac_perms=mp,
              _local_stt=types.SimpleNamespace(mode_is_local=lambda *a: local, plain_reason=local_stt.plain_reason,
                                               TRANSCRIBE_FAILED=local_stt.TRANSCRIBE_FAILED),
              _account_mod=lambda: account, _plus_chosen_here=lambda: plus, _log_to_file=lambda *_: None,
              _wizard_level_loop=lambda: None, key_check_error=um.key_check_error, _user_messages=um,
              _push_wizard_js=lambda fn, payload=None: said.append((fn, payload)))
    exec(compile(ast.Module(nodes, []), "<practice>", "exec"), ns)
    ns["_wizard_on_press"]()
    ns["_wizard_on_release"]()
    return said, ns


def loud():
    import numpy as np
    return b"\0" * 44 + (np.ones(16000, dtype=np.int16) * 3000).tobytes()


QUIET = b"\0" * 44 + b"\0" * 32000


def test_the_practice_says_the_microphone_is_blocked(monkeypatch):
    said, _ = practice(monkeypatch, r := Recorder(QUIET), blocked=True)
    assert [s[0] for s in said] == ["wizOnMicBlocked"]
    assert r.rebuilt == 1, "a stream opened while blocked stays silent: the next hold opens a new one"
    said, _ = practice(monkeypatch, r := Recorder(QUIET))
    assert [s[0] for s in said] == ["wizOnSilentRecording"] and r.rebuilt == 1


def test_a_microphone_that_will_not_open_is_said_and_the_next_hold_tries_again(monkeypatch):
    said, ns = practice(monkeypatch, Recorder(fails=OSError("Error opening InputStream")))
    assert said == [("wizOnPracticeError", um.PRACTICE_MIC_FAILED)]
    assert ns["_wizard_recording"] is False
    said, _ = practice(monkeypatch, Recorder(fails=OSError("no")), blocked=True)
    assert [s[0] for s in said] == ["wizOnMicBlocked"]


def test_free_on_this_computer_never_blames_a_key(monkeypatch):
    for exc in (local_stt.LocalSTTError(local_stt.LOAD_FAILED, "load"), RuntimeError("401 unauthorized")):
        ((fn, words),) = practice(monkeypatch, Recorder(loud()), hear=exc, local=True)[0]
        assert fn == "wizOnPracticeError"
        assert words == (str(exc) if isinstance(exc, local_stt.LocalSTTError) else local_stt.TRANSCRIBE_FAILED)


def test_waffler_plus_never_blames_a_key(monkeypatch):
    ((_, words),) = practice(monkeypatch, Recorder(loud()), hear=RuntimeError(account.PLUS_OFFLINE), plus=True)[0]
    assert words == account.PLUS_OFFLINE
    ((_, words),) = practice(monkeypatch, Recorder(loud()), hear=RuntimeError("boom"), plus=True)[0]
    assert words == um.PRACTICE_FAILED
    monkeypatch.setenv("GROQ_API_KEY", "x")
    ((_, words),) = practice(monkeypatch, Recorder(loud()), hear=ConnectionError("no"))[0]
    assert words == um.key_check_error("Groq", ConnectionError("no")), "with a key it is still about the key"


def test_setup_shows_it_and_carries_on_once_it_is_allowed():
    assert "window.wizOnMicBlocked = function" in JS
    watch = JS[JS.index("async function wizWatchMic()"):]
    watch = watch[:watch.index("\n}")]
    assert "check_permissions()" in watch and "mic_granted" in watch and "mic_blocked" in watch
    assert "wizSetState('try', 'wait')" in watch and "wizStartPractice()" in watch
    html = (ROOT / "ui" / "index.html").read_text(encoding="utf-8")
    assert 'id="obNoMicWhere"' in html and "obNoMicWhere" in JS
    body = APP[APP.index("    def check_permissions("):APP.index("    def get_permission_explanations(")]
    assert '"mic_blocked"' in body
