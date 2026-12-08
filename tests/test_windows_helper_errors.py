"""A helper process that fails in the built Windows app shows no error box.

Seen on a Windows 11 PC on 2 Dec 2026 with the built app (one-app 3b46abf):
`Waffler.exe --meeting-mic 999`, a microphone that is not there, showed
PyInstaller's "Unhandled exception in script" box ("Failed to execute script
'app' due to unhandled exception: Error querying device 999") and waited for
it to be closed; from source the same command exits at once. MicSource waits
8 s for "ready" before it stops the helper, so while a microphone was gone in
a meeting the box came up on every try to open it again (1, 2, 5, 10, then
every 30 s), and falling back to the default microphone took 8 s longer.

The fix: the helper says why on stderr and exits (code 2), as it does when a
device goes away. The spec's disable_windowed_traceback only takes the
traceback out of PyInstaller's box; it does not stop the box (checked on
Windows on 7 Dec 2026), so the helper must catch its own errors.
"""
import io
import re
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))


def _run_helper(monkeypatch, fake_sd, device="999"):
    import meeting_mic
    monkeypatch.setitem(sys.modules, "sounddevice", fake_sd)
    err = io.StringIO()

    class Out:
        buffer = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", Out)
    monkeypatch.setattr(sys, "stderr", err)
    monkeypatch.setattr(sys, "argv", ["app", "--meeting-mic", device])
    return meeting_mic.main(), err.getvalue()


def test_a_microphone_that_cannot_be_opened_is_said_and_the_helper_exits(monkeypatch):
    def no_stream(**kwargs):
        raise RuntimeError("Error opening RawInputStream: Invalid device [PaErrorCode -9996]")

    def no_device(*args):
        raise ValueError("Error querying device 999")
    fake = types.SimpleNamespace(CallbackAbort=Exception, RawInputStream=no_stream, query_devices=no_device)
    code, err = _run_helper(monkeypatch, fake)
    assert code not in (0, None), "a failure, so MicSource stops waiting for 'ready' at once"
    assert err.startswith("error "), err
    assert "999" in err and "\n" == err[-1] and err.count("\n") == 1, "one line, for MicSource to read"


def test_a_microphone_that_will_not_start_is_said_too(monkeypatch):
    class Stream:
        def __init__(self, **kwargs):
            pass

        def start(self):
            raise RuntimeError("Error starting stream: Unanticipated host error [PaErrorCode -9999]")
    fake = types.SimpleNamespace(CallbackAbort=Exception, RawInputStream=Stream,
                                 query_devices=lambda *a: {"default_samplerate": 16000})
    code, err = _run_helper(monkeypatch, fake, device="")
    assert code not in (0, None)
    assert err.startswith("error ") and "host error" in err, err


def test_the_built_windows_app_keeps_tracebacks_out_of_pyinstallers_box():
    """`disable_windowed_traceback`: the box PyInstaller shows for an error that
    escapes app.py carries no traceback. (It still shows the box: that is why
    the helpers catch their own errors, tested above.)"""
    spec = (ROOT / "Waffler_windows.spec").read_text(encoding="utf-8")
    exe = spec[spec.index("exe = EXE("):]
    exe = exe[:exe.index("\n)")]
    assert re.search(r"^\s*disable_windowed_traceback\s*=\s*True\s*,", exe, re.M), exe
    assert re.search(r"^\s*console\s*=\s*False\s*,", exe, re.M), "it is the windowed build this is about"
