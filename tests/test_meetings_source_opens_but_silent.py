"""A source that opens again but gives no sound is not "back".

Found end to end (scripts/e2e/more_checks.py, a stand-in microphone helper
that stays open and sends nothing): the recorder started the microphone
again every few seconds, each time called it back the moment it opened, and
so never said it was lost. The person was never told that "Me" was missing
from the transcript. The real helper does much the same with a device that
opens and then never calls back: it says ready, then exits two seconds later.

Now a restarted source is back only once it gives sound; one that opens and
stays silent counts as still down, so the person is told after
LOST_NOTICE_S, and its audio, when it does come, is still in step."""
import threading

import numpy as np

from _meeting_fakes import FastSource, flaky_backend, isolate, speech, wait_for
from meetings import recorder as rec
from meetings.service import Service
from meetings.store import Store


class OpensButSilent(FastSource):
    """Gives sound until `stop_after`, then nothing; opening it again works
    but it stays silent until `heal` is set."""

    def __init__(self, name, stop_after):
        super().__init__(name, per_pull=1.0, stop_after=stop_after)
        self.heal = threading.Event()

    def pull(self):
        if self.given >= self.stop_after and not self.heal.is_set():
            return np.zeros(0, dtype=np.float32)
        self.given += self.per_pull
        return speech(self.per_pull)


def _service(sources, monkeypatch, stall_s=1.0):
    isolate(monkeypatch)
    monkeypatch.setattr(rec, "STALL_S", stall_s)
    monkeypatch.setattr(rec, "RESTART_AFTER_S", (0.2, 0.5, 1.0))
    monkeypatch.setattr(rec, "LOST_NOTICE_S", 3.0)
    store = Store()
    store.set_settings({"auto_enhance": False})
    hold = threading.Event()
    svc = Service(store=store, source_factory=lambda s: sources, transcribe_backend=flaky_backend(block=hold))
    return svc, hold


def test_a_microphone_that_opens_but_stays_silent_is_shown_as_lost(monkeypatch):
    mic = OpensButSilent("mic", stop_after=4)
    system = FastSource("system", per_pull=1.0)
    svc, hold = _service([mic, system], monkeypatch, stall_s=2.0)
    try:
        svc.start_recording()
        assert wait_for(lambda: mic.starts >= 2, timeout=8), "it is opened again"
        # Told once it has been gone LOST_NOTICE_S (3 s here), counting the
        # time it was open but silent, not only the moments between tries.
        assert wait_for(lambda: "mic" in svc.state()["sources_down"], timeout=3.3), \
            f"never shown as lost: {svc.state()['warnings']}"
        assert any(w.startswith("Microphone lost") for w in svc.state()["warnings"])
        mic.heal.set()
        assert wait_for(lambda: svc.state()["sources_down"] == [], timeout=8), "back once it gives sound"
        assert any("back" in w for w in svc.state()["warnings"]), svc.state()["warnings"]
        b = svc.recorder._buffers
        assert wait_for(lambda: abs(len(b["mic"]) - len(b["system"])) / 16000 < 2.5, timeout=5), \
            "its audio carries on in step with the other side"
    finally:
        svc.stop_recording()
        hold.set()


def test_the_last_bit_read_from_a_stopped_microphone_helper_is_not_taken_as_sound_again(tmp_path, monkeypatch):
    """The real reason the stand-in microphone came back: the reader takes
    the helper's output 4096 bytes at a time, and the part read when the old
    helper closed landed after the restart, so the new, silent helper looked
    as if it gave sound."""
    import sys
    import time as _t
    from meetings.recorder import MicSource
    talker = tmp_path / "talk.py"
    talker.write_text("import sys,time\nsys.stderr.write('ready 16000\\n'); sys.stderr.flush()\n"
                      "sys.stdout.buffer.write(b'\\x01\\x00' * 1000); sys.stdout.flush()\n"
                      "sys.stdin.buffer.read()\n")
    silent = tmp_path / "silent.py"
    silent.write_text("import sys\nsys.stderr.write('ready 16000\\n'); sys.stderr.flush()\nsys.stdin.buffer.read()\n")
    monkeypatch.setenv("MEETINGS_MIC_COMMAND", f"'{sys.executable}' '{talker}'")
    mic = MicSource()
    mic.start()
    _t.sleep(0.5)                      # 2000 bytes written: less than one read, still held by the reader
    monkeypatch.setenv("MEETINGS_MIC_COMMAND", f"'{sys.executable}' '{silent}'")
    mic.restart()
    _t.sleep(0.5)
    got = mic.pull()
    mic.stop()
    assert len(got) == 0, f"{len(got)} samples from the helper that was stopped"
