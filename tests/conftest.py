"""Pytest configuration for the offline suite.

Keep `pytest tests/` free of credentials, private data and spend.

`test_e2e_real.py` and `test_model_bakeoff.py` are live benchmark SCRIPTS, not
unit tests. They contribute zero test functions, but they do real work at
MODULE level — which pytest executes merely by importing them during
collection:

  * `load_dotenv(~/.waffler-hosted/.env)` — pulls the user's real API keys
    into the test process;
  * `json.loads(~/.waffler-hosted/history.json)` — reads their private
    dictation history;
  * `test_e2e_real` additionally asserts GROQ_API_KEY is present and builds a
    live styler, so on a machine without a key collection ERRORS.

So running the "offline" suite silently depended on the maintainer's personal
credentials and recordings, and would fail for any contributor or CI runner.
Ignoring them at collection time prevents the import entirely; run them
deliberately with `python tests/test_e2e_real.py` when live testing is
intended and authorised.

The data folder
---------------
Every module finds Waffler's data folder through `src/data_paths.py`, which
honours `WAFFLER_DATA_DIR`. Before this, a test run wrote fake events (retries,
macOS `hdiutil` lines, update markers) into the real user's
`~/.waffler-hosted/app.log`, which made the real retry rate of 3.2% read as 56%.

Two layers keep the suite out of the real folder:

  * At import of this file, before any test module is collected, the variable
    points at a throwaway folder. Module-level paths computed at import time
    (`transcribe_whisper.VOCAB_FILE`, `audio_devices.CONFIG_FILE`, ...) land
    there, and `config.py` loads no real `.env`.
  * The autouse `_isolated_data_dir` fixture then gives every test its own
    empty folder under `tmp_path`, for everything resolved at call time
    (`app.log`, `hotkey.log`, update markers).
"""

import os
import shutil
import tempfile

import pytest

collect_ignore = [
    "test_e2e_real.py",
    "test_model_bakeoff.py",
]

_SESSION_DATA_DIR = tempfile.mkdtemp(prefix="waffler-test-data-")
os.environ["WAFFLER_DATA_DIR"] = _SESSION_DATA_DIR


def pytest_unconfigure(config):
    shutil.rmtree(_SESSION_DATA_DIR, ignore_errors=True)


@pytest.fixture(autouse=True)
def _isolated_data_dir(tmp_path_factory, monkeypatch):
    """Point Waffler's data folder at an empty per-test folder.

    Made with tmp_path_factory rather than inside tmp_path, so a test that
    inspects its own tmp_path finds only what it put there.
    """
    data = tmp_path_factory.mktemp("waffler-data")
    monkeypatch.setenv("WAFFLER_DATA_DIR", str(data))
    return data


@pytest.fixture(autouse=True)
def _no_real_routing_lookup():
    """No test starts `route`, `ifconfig` or PowerShell.

    The `[net]` line a failed provider call writes carries a description of
    the VPN (src/vpn_detect.py), which asks the system. In a test that would
    run a process on whatever computer the suite is on, and put its answer in
    the output. Every command "fails" here, so the answer is "unknown"; the
    tests of vpn_detect itself install their own `_run`.
    """
    import sys
    from pathlib import Path
    src = str(Path(__file__).resolve().parent.parent / "src")
    if src not in sys.path:
        sys.path.insert(0, src)
    import vpn_detect
    patched = []
    for name in ("vpn_detect", "src.vpn_detect"):
        mod = sys.modules.get(name)
        if mod is not None:
            patched.append((mod, mod._run, mod._cached))
            mod._run = lambda cmd, timeout: None
            mod._cached = None
    yield
    for mod, run, cached in patched:
        mod._run = run
        mod._cached = cached
    vpn_detect._cached = None


@pytest.fixture(autouse=True)
def _windows_copies_through_pyperclip(monkeypatch):
    """On Windows a copy is written with Win32 calls of Waffler's own, so it
    stays out of Clipboard History (src/pasteboard.py windows_put_private_text).
    In a test it goes through `pyperclip` instead, as it always did: tests
    replace pyperclip with a fake, so no test on a Windows runner touches the
    real clipboard through the new write, and that write is tested on its own
    with a fake Win32 (tests/test_trust_clipboard_private.py)."""
    import sys
    from pathlib import Path
    src = str(Path(__file__).resolve().parent.parent / "src")
    if src not in sys.path:
        sys.path.insert(0, src)
    import pasteboard  # noqa: F401 - so the name below is always replaced

    def through_pyperclip(text):
        clip = sys.modules.get("pyperclip")
        if clip is None:
            import pyperclip as clip
        clip.copy(text)

    for name in ("pasteboard", "src.pasteboard"):
        mod = sys.modules.get(name)
        if mod is not None and hasattr(mod, "_windows_private_copy"):
            monkeypatch.setattr(mod, "_windows_private_copy", through_pyperclip)
    yield


@pytest.fixture(autouse=True)
def _no_real_microphone_switch(monkeypatch):
    """Windows' own microphone switch is this computer's setting, and it is off
    on some (GitHub's Windows machines): a silent take there is rightly said to
    be blocked (src/mic_users.py). A test must not read it. One that is about
    the switch hands in its own stand-in for the record."""
    import sys
    from pathlib import Path
    src = str(Path(__file__).resolve().parent.parent / "src")
    if src not in sys.path:
        sys.path.insert(0, src)
    import mic_users  # noqa: F401 - so the name below is always replaced

    for name in ("mic_users", "src.mic_users"):
        mod = sys.modules.get(name)
        real = getattr(mod, "windows_mic_blocked", None)
        if real is None:
            continue

        def with_a_stand_in_only(reg=None, machine_reg=None, _real=real):
            return _real(reg, machine_reg) if reg is not None else False

        monkeypatch.setattr(mod, "windows_mic_blocked", with_a_stand_in_only)
    yield


@pytest.fixture(autouse=True)
def _fresh_history_state():
    """Two things app.py keeps in memory for a whole run, so a test must not
    inherit them from the one before: the highest entry id handed out
    (src/history_ids.py) and the Journal's Undo shelf (src/history_ops.py)."""
    import sys
    for name in ("history_ids", "src.history_ids"):
        mod = sys.modules.get(name)
        if mod is not None:
            mod._floor = 0
    for name in ("history_ops", "src.history_ops"):
        mod = sys.modules.get(name)
        if mod is not None:
            mod.SHELF.clear()
    yield


@pytest.fixture(autouse=True)
def _plus_not_resting():
    """After a fault on Waffler Plus's side a meeting rests Plus for some
    minutes (src/meetings/transcribe.py). That is kept in memory for a run:
    a test must not start with Plus resting from the one before."""
    import sys
    for name in ("meetings.transcribe", "src.meetings.transcribe"):
        mod = sys.modules.get(name)
        resting = getattr(mod, "_rest_until", None)   # None: a thread is importing it this moment
        if resting is not None:
            resting.clear()
    yield


@pytest.fixture(autouse=True)
def _fresh_audio_guard():
    """A bounded audio call a test left stuck (a fake CoreAudio that never
    answers) is remembered process-wide, and while one is, the next bounded call
    is not made (src/audio_guard.py). Forget it before and after every test, so
    one test's wedge cannot make another's microphone calls skip."""
    import sys

    def forget():
        for name in ("audio_guard", "src.audio_guard"):
            mod = sys.modules.get(name)
            if mod is not None:
                mod.reset()
    forget()
    yield
    forget()


# ── no test asks this computer's audio hardware ──────────────────────────────
# A live read of CoreAudio's device list (src/mac_audio_devices.py) from a test
# ran on a thread that could outlive the suite: "[audio] CoreAudio did not
# answer within 3s in coreaudio device list" was printed after pytest had
# finished, and the result depended on the machine. The loader is swapped for
# one that refuses, for the whole session (a thread a test leaves behind is
# caught too), and a test during which it was asked fails. It answers None, as
# on a Mac that cannot be asked, so the caller carries on. A test of the
# listing installs its own fake (tests/test_mac_audio_devices.py); the opt-in
# live test there uses `.real`.
#
# PortAudio's queries and streams (sounddevice) are refused the same way: they
# raise PortAudioError, as when PortAudio cannot answer. Every test of
# src/audio.py gives it a fake `sd`. Importing sounddevice still starts
# PortAudio (it does that on import), and its exit handler still stops it.
_REAL_AUDIO_ASKS = []


def _install_coreaudio_refusal():
    import sys
    import threading
    from pathlib import Path
    src = str(Path(__file__).resolve().parent.parent / "src")
    if src not in sys.path:
        sys.path.insert(0, src)
    import importlib
    for name in ("mac_audio_devices", "src.mac_audio_devices"):
        mod = importlib.import_module(name)
        real = getattr(mod._load, "real", mod._load)

        def refuse(_name=name):
            _REAL_AUDIO_ASKS.append(
                f"{_name}._load (the CoreAudio device list) on thread "
                f"{threading.current_thread().name}")
            return None

        refuse.real = real
        mod._load = refuse


_install_coreaudio_refusal()

_REFUSED_SD_CALLS = ("query_devices", "query_hostapis", "InputStream", "check_input_settings")


def _install_portaudio_refusal():
    import threading
    try:
        import sounddevice
    except Exception:  # no PortAudio on this runner: nothing to reach
        return
    for name in _REFUSED_SD_CALLS:
        real = getattr(sounddevice, name, None)
        if real is None:
            continue
        real = getattr(real, "real", real)

        def refuse(*_a, _name=name, **_k):
            _REAL_AUDIO_ASKS.append(
                f"sounddevice.{_name} on thread {threading.current_thread().name}")
            raise sounddevice.PortAudioError(f"sounddevice.{_name} is not for tests")

        refuse.real = real
        setattr(sounddevice, name, refuse)


_install_portaudio_refusal()


@pytest.fixture(autouse=True)
def _no_real_audio_hardware():
    """Fail a test during which this computer's CoreAudio was asked."""
    _REAL_AUDIO_ASKS.clear()
    yield
    asked, _REAL_AUDIO_ASKS[:] = list(_REAL_AUDIO_ASKS), []
    if asked:
        pytest.fail("a test asked the real audio hardware; give it a fake: "
                    + "; ".join(sorted(set(asked))), pytrace=False)


# ── no test fetches the voice model ──────────────────────────────────────────
# Waffler fetches its voice model when "Recognise people by voice" is turned on
# (src/meetings/voice_download.py). Its one network call is swapped for one
# that refuses, for the whole session (a download thread a test leaves behind
# is caught too); it fails as if offline, and a test during which it was asked
# fails. A test of the download installs its own fake
# (tests/test_voice_download.py); `.real` is the real call.
_VOICE_MODEL_ASKS = []


def _install_voice_download_refusal():
    import importlib
    import sys
    import threading
    from pathlib import Path
    root = str(Path(__file__).resolve().parent.parent)
    for path in (root, str(Path(root) / "src")):
        if path not in sys.path:
            sys.path.insert(0, path)
    for name in ("src.meetings.voice_download", "meetings.voice_download"):
        mod = importlib.import_module(name)
        real = getattr(mod._http_get, "real", mod._http_get)

        def refuse(url, _name=name):
            _VOICE_MODEL_ASKS.append(f"{_name}._http_get on thread {threading.current_thread().name}")
            raise OSError("no network in tests")

        refuse.real = real
        mod._http_get = refuse


_install_voice_download_refusal()


@pytest.fixture(autouse=True)
def _no_voice_model_download():
    """Fail a test during which the voice model's real download was asked."""
    _VOICE_MODEL_ASKS.clear()
    yield
    asked, _VOICE_MODEL_ASKS[:] = list(_VOICE_MODEL_ASKS), []
    if asked:
        pytest.fail("a test asked the network for the voice model; give voice_download._http_get a fake: "
                    + "; ".join(sorted(set(asked))), pytrace=False)


# The meetings engine's own threads. Everything they touch (the data folder,
# Waffler Plus) follows the test running at that moment, so one that outlives
# its test acts on the next: on Windows, 2 Dec 2026, 23 retry loops from earlier
# tests were still running in test_plus_meetings, and an earlier test's
# transcriber worker sent its backlog to that test's stand-in for Plus.
# The controller's live loops (src/meetings_ctl.py _start_live) are the same:
# on 22 Dec 2026 an earlier test's asked the next test's account who else was
# recording, and that test counts what its account is asked.
_LIVE_THREADS = ("meetings-live", "meetings-live-others")
_ENGINE_THREADS = ("natter-retry", "natter-autosync", "natter-transcribe") + _LIVE_THREADS


def close_meeting_engines() -> None:
    """Close every meetings engine not yet closed, in both copies of the
    engine a run has (`meetings`, and `src.meetings` for the controller):
    each Service (its loops and its recorder), then any Recorder made on its
    own. Service.close and Recorder.close."""
    import sys
    import threading
    for name in ("meetings_ctl", "src.meetings_ctl"):
        ctl = getattr(sys.modules.get(name), "MeetingsController", None)
        for stop in list(getattr(ctl, "_live_loops", ())):
            stop.set()
    for t in threading.enumerate():
        if t.name in _LIVE_THREADS:
            t.join(10)
    for name in ("meetings.service", "src.meetings.service"):
        mod = sys.modules.get(name)
        for svc in list(getattr(getattr(mod, "Service", None), "_open", ())):
            svc.close()
    for name in ("meetings.recorder", "src.meetings.recorder"):
        mod = sys.modules.get(name)
        for rec in list(getattr(getattr(mod, "Recorder", None), "_open", ())):
            rec.close()


@pytest.fixture(autouse=True)
def _meeting_engines_closed():
    """Every meetings engine a test made is closed when the test ends, and
    none of its threads may still be running then."""
    import threading
    before = set(threading.enumerate())
    yield
    close_meeting_engines()
    left = sorted(t.name for t in threading.enumerate()
                  if t not in before and t.name in _ENGINE_THREADS and t.is_alive())
    if left:
        pytest.fail("meetings engine threads still running after the test (close() could not "
                    "stop them; release whatever the test left blocked): " + ", ".join(left),
                    pytrace=False)


# A test's id is also the value of an environment variable (PYTEST_CURRENT_TEST), and on
# Windows that cannot exceed 32,767 characters: a parametrized 60,000-character string
# made CI fail there with "the environment variable is longer than 32767 characters".
# Give such a case an explicit id (pytest.param(..., id="too_long")). Failing at collection
# means every machine finds it, not only the Windows runner.
_MAX_TEST_ID_CHARS = 20_000


def pytest_collection_modifyitems(items):
    too_long = [f"{len(i.nodeid)} chars: {i.nodeid[:110]}..." for i in items
                if len(i.nodeid) > _MAX_TEST_ID_CHARS]
    if too_long:
        import pytest
        raise pytest.UsageError(
            "These tests have names over %d characters, which Windows cannot carry in an "
            "environment variable. Give each case an explicit id:\n  %s"
            % (_MAX_TEST_ID_CHARS, "\n  ".join(too_long)))
