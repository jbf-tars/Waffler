"""The meeting's microphone is remembered by its name, and turned into a
PortAudio index only by the helper that opens it (src/meeting_mic.py), from
the list PortAudio made when that process started.

It was remembered as an index (the page stored a Number). An index is a
place in PortAudio's list, and the list changes when devices come and go;
every restart of the meeting's microphone is a new helper process with a new
list, so after an unplug and replug the same index could open another
microphone without a word. Dictation already keeps microphones by name
(src/mic_devices.py); meetings now do too.
"""
import io
import sys
import types
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

AIRPODS = "Microphone (AirPods Pro)"
REALTEK_FULL = "Microphone (Realtek High Definition Audio)"
REALTEK_MME = "Microphone (Realtek High Defini"          # Windows' MME list cuts names at 31


# ── the helper ──────────────────────────────────────────────────────────────

def _portaudio(opened):
    """PortAudio as a Windows PC lists it: MME first (the default host API),
    then WASAPI; the AirPods in both."""
    devices = [
        {"name": "Microsoft Sound Mapper - Input", "max_input_channels": 2, "hostapi": 0},
        {"name": REALTEK_MME, "max_input_channels": 2, "hostapi": 0},
        {"name": AIRPODS, "max_input_channels": 1, "hostapi": 0},
        {"name": "Speakers (Realtek High Definition Audio)", "max_input_channels": 0, "hostapi": 0},
        {"name": AIRPODS, "max_input_channels": 1, "hostapi": 1},
    ]

    class Stream:
        active = True

        def __init__(self, **kwargs):
            opened.append(kwargs["device"])

        def start(self):
            pass

        def stop(self):
            pass

        def close(self):
            pass

    def query_devices(device=None, kind=None):
        return devices if device is None else dict(devices[device], default_samplerate=16000)
    return types.SimpleNamespace(CallbackAbort=Exception, RawInputStream=Stream, query_devices=query_devices,
                                 query_hostapis=lambda: [{"name": "MME"}, {"name": "Windows WASAPI"}],
                                 default=types.SimpleNamespace(device=[1, 3], hostapi=0))


def _helper(monkeypatch, device):
    import meeting_mic
    opened = []
    monkeypatch.setitem(sys.modules, "sounddevice", _portaudio(opened))
    err = io.StringIO()

    class Out:
        buffer = io.BytesIO()

    class In:
        buffer = io.BytesIO(b"")                        # the app has closed it: the helper stops at once
    monkeypatch.setattr(sys, "stdout", Out)
    monkeypatch.setattr(sys, "stdin", In)
    monkeypatch.setattr(sys, "stderr", err)
    monkeypatch.setattr(sys, "argv", ["app", "--meeting-mic", device])
    code = meeting_mic.main()
    return code, opened, err.getvalue()


def test_the_helper_opens_the_chosen_microphone_where_portaudio_lists_it_now(monkeypatch):
    code, opened, err = _helper(monkeypatch, AIRPODS)
    assert opened == [2], "the default host API's entry for that name, in this process's list"
    assert code == 0 and err.startswith("ready "), err


def test_a_full_name_finds_the_name_windows_cut_short(monkeypatch):
    code, opened, err = _helper(monkeypatch, REALTEK_FULL)
    assert opened == [1]


def test_a_chosen_microphone_that_is_not_connected_is_said_and_no_other_is_opened(monkeypatch):
    code, opened, err = _helper(monkeypatch, "Headset (Jabra Evolve2 65)")
    assert opened == [], "never another microphone in its place, unannounced"
    assert code == 2 and err.startswith("error ") and "Jabra Evolve2 65" in err, err


def test_an_index_saved_before_names_is_still_an_index(monkeypatch):
    code, opened, err = _helper(monkeypatch, "4")
    assert opened == [4]


def test_no_choice_is_the_systems_default(monkeypatch):
    code, opened, err = _helper(monkeypatch, "")
    assert opened == [None]


# ── the recorder ────────────────────────────────────────────────────────────

def test_the_helper_is_given_the_name(monkeypatch):
    monkeypatch.delenv("MEETINGS_MIC_COMMAND", raising=False)
    from meetings.recorder import MicSource
    assert MicSource(AIRPODS)._command()[-2:] == ["--meeting-mic", AIRPODS]
    assert MicSource("")._command()[-1] == ""


def test_a_chosen_microphone_not_connected_at_the_start_records_with_the_default(monkeypatch):
    """AirPods in their case when the meeting starts: the default microphone
    records, and the person is told, instead of a meeting with no microphone."""
    from _meeting_fakes import flaky_backend, isolate
    from meetings.recorder import MicSource
    from meetings.service import Service
    from meetings.store import Store

    class Mic(MicSource):
        opened = []

        def start(self):
            Mic.opened.append(self.device)
            if self.device is not None:
                raise RuntimeError("The microphone couldn't be opened for the meeting.")

        def stop(self):
            pass

        def pull(self):
            return np.zeros(0, dtype=np.float32)

    isolate(monkeypatch)
    store = Store()
    store.set_settings({"auto_enhance": False, "mic_device": AIRPODS})
    svc = Service(store=store, source_factory=lambda s: [Mic(s.get("mic_device"))],
                  transcribe_backend=flaky_backend())
    try:
        state = svc.recorder.start(store.create_note(template_id="general")["id"])
        assert state["recording"] and state["sources"] == ["mic"]
        assert Mic.opened == [AIRPODS, None]
        assert any(AIRPODS in w and "default" in w for w in state["warnings"]), state["warnings"]
    finally:
        svc.stop_recording()


def test_an_index_saved_before_names_becomes_that_microphones_name(monkeypatch):
    from _meeting_fakes import isolate
    from meetings import recorder as rec
    from meetings.service import Service
    from meetings.store import Store

    isolate(monkeypatch)
    monkeypatch.setattr(rec, "list_microphones", lambda: [
        {"id": 1, "name": REALTEK_MME, "default": True, "api": "MME"},
        {"id": 2, "name": AIRPODS, "default": False, "api": "MME"}])
    store = Store()
    store.set_settings({"mic_device": 2})
    Service(store=store)
    assert store.settings()["mic_device"] == AIRPODS
    store.set_settings({"mic_device": 9})                    # names nothing now
    Service(store=store)
    assert store.settings()["mic_device"] == ""


# ── the page ────────────────────────────────────────────────────────────────

@pytest.fixture()
def ctl(tmp_path, monkeypatch):
    monkeypatch.setenv("WAFFLER_MEETINGS_HOME", str(tmp_path / "meetings"))
    monkeypatch.setenv("NATTER_NO_KEYRING", "1")
    for name in ("GROQ_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    from src import meetings_ctl
    monkeypatch.setattr(meetings_ctl, "_share_waffler_keys", lambda: None)
    c = meetings_ctl.MeetingsController()
    yield c
    c.shutdown()


def _listed(monkeypatch, *names):
    from src.meetings import recorder
    monkeypatch.setattr(recorder, "list_microphones", lambda: [
        {"id": i, "name": n, "default": i == 1, "api": "MME"} for i, n in enumerate(names, start=1)])


def call(ctl, method, path, body=None):
    from src import meetings_bridge
    r = meetings_bridge.handle(ctl, method, path, body, waffler_theme="dark")
    assert r["status"] == 200, r
    return r["body"]


def _ids(ctl):
    return {m["name"]: m["id"] for m in call(ctl, "GET", "/devices")["microphones"]}


def test_the_page_knows_a_microphone_by_the_same_number_wherever_it_is_listed(ctl, monkeypatch):
    _listed(monkeypatch, REALTEK_MME, AIRPODS)
    before = _ids(ctl)
    _listed(monkeypatch, AIRPODS, "Microphone (USB Audio Device)", REALTEK_MME)
    after = _ids(ctl)
    assert before[AIRPODS] == after[AIRPODS] and before[REALTEK_MME] == after[REALTEK_MME]
    assert len(set(after.values())) == 3


def test_choosing_a_microphone_on_the_page_keeps_its_name(ctl, monkeypatch):
    _listed(monkeypatch, REALTEK_MME, AIRPODS)
    chosen = _ids(ctl)[AIRPODS]
    call(ctl, "PUT", "/settings", {"mic_device": chosen})
    assert ctl._svc().store.settings()["mic_device"] == AIRPODS
    _listed(monkeypatch, AIRPODS, REALTEK_MME)                  # listed elsewhere now
    assert call(ctl, "GET", "/app")["settings"]["mic_device"] == chosen, "the page shows it chosen"


def test_a_chosen_microphone_not_connected_is_still_shown_chosen(ctl, monkeypatch):
    _listed(monkeypatch, REALTEK_MME, AIRPODS)
    call(ctl, "PUT", "/settings", {"mic_device": _ids(ctl)[AIRPODS]})
    _listed(monkeypatch, REALTEK_MME)                           # AirPods in their case
    mics = call(ctl, "GET", "/devices")["microphones"]
    gone = [m for m in mics if m["name"] == f"{AIRPODS} (not connected)"]
    assert len(gone) == 1, mics
    assert call(ctl, "GET", "/app")["settings"]["mic_device"] == gone[0]["id"]
    call(ctl, "PUT", "/settings", {"mic_device": gone[0]["id"]})   # chosen again: still the AirPods
    assert ctl._svc().store.settings()["mic_device"] == AIRPODS


def test_system_default_and_a_number_the_page_does_not_know(ctl, monkeypatch):
    _listed(monkeypatch, REALTEK_MME, AIRPODS)
    call(ctl, "PUT", "/settings", {"mic_device": _ids(ctl)[AIRPODS]})
    call(ctl, "PUT", "/settings", {"mic_device": 12345})        # from a list the page had before
    assert ctl._svc().store.settings()["mic_device"] == AIRPODS, "left as it was"
    call(ctl, "PUT", "/settings", {"mic_device": ""})
    assert ctl._svc().store.settings()["mic_device"] == ""
    assert call(ctl, "GET", "/app")["settings"]["mic_device"] == ""
