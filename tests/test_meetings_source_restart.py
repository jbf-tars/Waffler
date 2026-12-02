"""A microphone or system-audio stream that dies in the middle of a meeting
(AirPods taken out, the Mac asleep, a device unplugged, the system-audio
helper stopping) is noticed, started again, and the person is told during
the meeting, not only at its start (waffler-reliability.md, defect 5)."""
import sys
import textwrap
import threading

import numpy as np

from _meeting_fakes import FastSource, flaky_backend, isolate, wait_for
from meetings import recorder as rec
from meetings.paths import audio_dir
from meetings.recorder import _CHUNK, MacSystemSource, MicSource
from meetings.service import Service
from meetings.store import Store


def _chunk_starts(note_id, source):
    out = []
    for f in audio_dir(note_id).iterdir():
        m = _CHUNK.match(f.name)
        if m and m.group(3) == source:
            out.append(int(m.group(2)) / 1000)
    return sorted(out)


def _service(sources, monkeypatch, notice_s=0.0):
    """`notice_s` 0: the person is told the moment a source drops."""
    isolate(monkeypatch)
    monkeypatch.setattr(rec, "STALL_S", 1.0)
    monkeypatch.setattr(rec, "RESTART_AFTER_S", (0.2, 0.5, 1.0))
    monkeypatch.setattr(rec, "LOST_NOTICE_S", notice_s, raising=False)
    store = Store()
    store.set_settings({"auto_enhance": False})
    hold = threading.Event()
    svc = Service(store=store, source_factory=lambda s: sources,
                  transcribe_backend=flaky_backend(block=hold))
    return svc, hold


def test_a_microphone_that_stops_is_started_again_and_the_person_is_told(monkeypatch):
    mic = FastSource("mic", per_pull=1.0, stop_after=10)
    svc, hold = _service([mic], monkeypatch)
    told = []
    svc.on_change = lambda: told.append(list(svc.state()["warnings"]))
    try:
        note = svc.start_recording()
        assert wait_for(lambda: mic.starts >= 2, timeout=5), "started again within a few seconds"
        warnings = svc.state()["warnings"]
        assert any(w.startswith("Microphone") for w in warnings), warnings
        assert told, "the page is told as soon as it happens"
        assert wait_for(lambda: mic.given >= 40, timeout=20)
    finally:
        svc.stop_recording()
        hold.set()
    assert any(s > 10 for s in _chunk_starts(note["id"], "mic")), "audio after the restart is kept"


class GoneMic(FastSource):
    """Stops after a few seconds and cannot be opened again."""

    def start(self):
        if self.starts:
            raise RuntimeError("no device")
        self.starts += 1


def test_while_the_microphone_is_down_the_state_says_so(monkeypatch):
    mic = GoneMic("mic", per_pull=1.0, stop_after=4)
    svc, hold = _service([mic], monkeypatch)
    try:
        svc.start_recording()
        assert wait_for(lambda: svc.state()["sources_down"] == ["mic"], timeout=5)
        assert svc.state()["recording"], "the meeting carries on"
    finally:
        svc.stop_recording()
        hold.set()


def test_the_microphone_comes_back_in_step_with_the_system_audio(monkeypatch):
    mic = FastSource("mic", per_pull=1.0, stop_after=6)
    system = FastSource("system", per_pull=1.0)
    svc, hold = _service([mic, system], monkeypatch)
    try:
        svc.start_recording()
        assert wait_for(lambda: mic.starts >= 2, timeout=5)
        assert wait_for(lambda: svc.state()["sources_down"] == [], timeout=5)
        b = svc.recorder._buffers
        gap = abs(len(b["mic"]) - len(b["system"])) / 16000
        assert gap < 3, f"the mic's new audio is placed after the gap, not in it ({gap:.1f} s apart)"
    finally:
        svc.stop_recording()
        hold.set()


def test_a_quick_reconnect_shows_nothing(monkeypatch):
    """Zoom or Teams switching AirPods to call mode drops the microphone for
    a moment. Back within a few seconds, nothing is said; the audio is
    handled just the same."""
    mic = FastSource("mic", per_pull=1.0, stop_after=4)
    svc, hold = _service([mic], monkeypatch, notice_s=5.0)
    told, down_seen = [], []
    svc.on_change = lambda: told.append(list(svc.state()["warnings"]))
    try:
        note = svc.start_recording()
        while not wait_for(lambda: mic.starts >= 2 and not svc.recorder._down, timeout=0.05):
            down_seen.append(svc.state()["sources_down"])
            if len(down_seen) > 200:
                break
        assert mic.starts >= 2, "it was started again"
        assert svc.state()["warnings"] == [] and told == []
        assert not any(down_seen), "the page never showed it as stopped"
        assert wait_for(lambda: mic.given >= 40, timeout=20)
    finally:
        svc.stop_recording()
        hold.set()
    assert any(s > 4 for s in _chunk_starts(note["id"], "mic")), "audio after the restart is kept"


def test_a_microphone_still_gone_after_a_few_seconds_is_shown(monkeypatch):
    mic = GoneMic("mic", per_pull=1.0, stop_after=2)
    svc, hold = _service([mic], monkeypatch, notice_s=1.5)
    try:
        svc.start_recording()
        assert wait_for(lambda: svc.recorder._down, timeout=5)
        assert svc.state()["warnings"] == [] and svc.state()["sources_down"] == [], "not at once"
        assert wait_for(lambda: svc.state()["sources_down"] == ["mic"], timeout=5)
        assert svc.state()["warnings"] == ["Microphone lost. Trying to reconnect."]
    finally:
        svc.stop_recording()
        hold.set()


def _helper(tmp_path, name, body):
    script = tmp_path / name
    script.write_text(textwrap.dedent(body), encoding="utf-8")
    return script


HELPER = """
    import sys, time
    count = {count!r}
    n = int(open(count).read() or 0) + 1 if __import__("os").path.exists(count) else 1
    open(count, "w").write(str(n))
    sys.stderr.write("ready 16000\\n"); sys.stderr.flush()
    tone = (b"\\x00\\x10\\x00\\xf0" * 4000)
    for _ in range(5):
        sys.stdout.buffer.write(tone); sys.stdout.buffer.flush(); time.sleep(0.1)
    if n == 1:
        sys.stderr.write("error stream stopped\\n"); sys.stderr.flush()
        sys.exit(3)
    for _ in range(200):
        try:
            sys.stdout.buffer.write(tone); sys.stdout.buffer.flush()
        except (BrokenPipeError, OSError):
            break
        time.sleep(0.1)
"""


def test_the_system_audio_helper_exiting_is_started_again(monkeypatch, tmp_path):
    count = tmp_path / "starts.txt"
    script = _helper(tmp_path, "sysaudio.py", HELPER.format(count=str(count)))
    system = MacSystemSource(command=[sys.executable, str(script)])
    mic = FastSource("mic", per_pull=0.2)
    svc, hold = _service([mic, system], monkeypatch)
    try:
        svc.start_recording()
        assert wait_for(lambda: count.exists() and count.read_text() == "2", timeout=8), \
            "the helper was started again"
        assert any(w.startswith("System audio") for w in svc.state()["warnings"])
        assert wait_for(lambda: svc.state()["sources_down"] == [], timeout=5)
    finally:
        svc.stop_recording()
        hold.set()


def test_the_microphone_helper_exiting_is_noticed_and_started_again(monkeypatch, tmp_path):
    count = tmp_path / "mic-starts.txt"
    script = _helper(tmp_path, "mic.py", HELPER.format(count=str(count)))
    monkeypatch.setenv("MEETINGS_MIC_COMMAND", f'"{sys.executable}" "{script}"')
    mic = MicSource()
    svc, hold = _service([mic], monkeypatch)
    try:
        svc.start_recording()
        assert wait_for(lambda: count.exists() and count.read_text() == "2", timeout=8)
        assert any(w.startswith("Microphone") for w in svc.state()["warnings"])
    finally:
        svc.stop_recording()
        hold.set()


def test_a_dead_microphone_says_so_itself(monkeypatch, tmp_path):
    count = tmp_path / "mic-starts.txt"
    script = _helper(tmp_path, "mic.py", HELPER.format(count=str(count)))
    monkeypatch.setenv("MEETINGS_MIC_COMMAND", f'"{sys.executable}" "{script}"')
    mic = MicSource()
    mic.start()
    try:
        assert wait_for(lambda: mic.dead() != "", timeout=5), "MicSource has a problem flag now"
    finally:
        mic.stop()


def test_a_chosen_microphone_that_is_gone_falls_back_to_the_default(monkeypatch):
    mic = MicSource(device=7)
    opened = []

    def start(self=mic):
        opened.append(self.device)
        if self.device is not None:
            raise RuntimeError("no such device")
    monkeypatch.setattr(MicSource, "start", lambda self: start(self))
    monkeypatch.setattr(MicSource, "stop", lambda self: None)
    note = mic.restart()
    assert opened == [7, None] and mic.device is None
    assert "default" in note.lower()


# ── the helper process itself ─────────────────────────────────────────────────

class _FakeStream:
    def __init__(self, callback, calls):
        self.callback, self.calls, self.active = callback, calls, False

    def start(self):
        self.active = True

        def run():
            for _ in range(self.calls):
                self.callback(np.zeros(1024, dtype="<i2").tobytes(), 1024, None, 0)
        threading.Thread(target=run, daemon=True).start()

    def stop(self):
        self.active = False

    def close(self):
        pass


def test_the_mic_helper_says_the_device_is_lost_and_exits(monkeypatch):
    import io
    import types
    import meeting_mic
    fake = types.SimpleNamespace(CallbackAbort=Exception,
                                 RawInputStream=lambda **k: _FakeStream(k["callback"], 3),
                                 query_devices=lambda *a: {"default_samplerate": 16000})
    monkeypatch.setitem(sys.modules, "sounddevice", fake)
    monkeypatch.setattr(meeting_mic, "SILENT_S", 0.5)
    r, w = __import__("os").pipe()                      # stdin that never closes

    class In:
        buffer = __import__("os").fdopen(r, "rb")
    err = io.StringIO()

    class Out:
        buffer = io.BytesIO()
    monkeypatch.setattr(sys, "stdin", In)
    monkeypatch.setattr(sys, "stdout", Out)
    monkeypatch.setattr(sys, "stderr", err)
    monkeypatch.setattr(sys, "argv", ["app", "--meeting-mic", ""])
    done = {}
    t = threading.Thread(target=lambda: done.setdefault("code", meeting_mic.main()), daemon=True)
    t.start()
    t.join(5)
    __import__("os").close(w)
    assert done.get("code") == 3, "it exits when the device stops, instead of waiting for ever"
    assert "error device lost" in err.getvalue()
