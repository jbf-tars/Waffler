"""Two presses at once: Record from the page and the hotkey together, Stop
pressed twice, Stop while Record is still opening the microphone. Each is one
decision, and none may make a second recording or cut a chunk twice.

Found by the trust audit (Dec 2026): Recorder.start and Recorder.stop had no
lock. Opening the sources takes seconds (the microphone helper is a whole
process), and two starts in that time both opened sources and both started
recording into one recorder, leaving the first note "recording" for ever and
its microphone helper running. Two stops at once cut the last chunk twice:
81 s of audio written down for a 60 s meeting, its lines twice.
"""
import threading
import time

from _meeting_fakes import FastSource, isolate, wait_for
from meetings.paths import audio_dir
from meetings.service import Service
from meetings.store import Store

RATE = 16000


class SlowSource(FastSource):
    """Takes `open_s` to open, like the microphone helper starting."""

    instances = []

    def __init__(self, name="mic", open_s=1.0, **k):
        super().__init__(name, **k)
        self.open_s = open_s
        self.stopped = 0
        SlowSource.instances.append(self)

    def start(self):
        time.sleep(self.open_s)
        super().start()

    def stop(self):
        self.stopped += 1


def _service(monkeypatch, factory, backend=None):
    isolate(monkeypatch)
    store = Store()
    store.set_settings({"auto_enhance": False})
    backend = backend or (lambda a, p, m, l: [{"start": 0.2, "end": len(a) / RATE - 0.2, "text": "Said."}])
    return Service(store=store, source_factory=factory, transcribe_backend=backend), store


def test_two_starts_at_once_make_one_recording(monkeypatch):
    SlowSource.instances = []
    svc, store = _service(monkeypatch, lambda s: [SlowSource("mic", open_s=1.0, per_pull=1.0)])
    results, errors = [], []

    def press():
        try:
            results.append(svc.start_recording())
        except Exception as e:  # noqa: BLE001
            errors.append(str(e))
    threads = [threading.Thread(target=press) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    try:
        assert len(results) == 1 and errors == ["Already recording."], (len(results), errors)
        recording = [n for n in store.list_notes() if n["status"] == "recording"]
        assert len(recording) == 1, f"{len(recording)} notes say recording"
        assert len(store.list_notes()) == 1, "the second press leaves no empty note behind"
        started = [s for s in SlowSource.instances if s.starts]
        assert len(started) == 1, f"{len(started)} microphone helpers were started"
    finally:
        svc.stop_recording()
    assert all(s.stopped for s in SlowSource.instances if s.starts), "every helper started is stopped"


def test_stop_pressed_twice_at_once_cuts_each_chunk_once(monkeypatch):
    lengths = []
    lock = threading.Lock()

    def backend(audio, provider, model, language):
        with lock:
            lengths.append(len(audio) / RATE)
        return [{"start": 0.2, "end": len(audio) / RATE - 0.2, "text": f"Line {len(lengths)}."}]
    mic = FastSource("mic", per_pull=4.0)
    svc, store = _service(monkeypatch, lambda s: [mic], backend)
    note = svc.start_recording()
    assert wait_for(lambda: mic.given >= 50, timeout=20)
    barrier = threading.Barrier(2)

    def press():
        barrier.wait()
        svc.stop_recording()
    threads = [threading.Thread(target=press) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(15)
    assert wait_for(lambda: store.get_note(note["id"])["status"] == "ready", timeout=20)
    names = sorted(f.name for f in audio_dir(note["id"]).glob("*.flac"))
    starts = [n.split("_")[1] for n in names]
    assert len(starts) == len(set(starts)), f"a chunk was saved twice: {names}"
    total = sum(lengths)
    assert abs(total - mic.given) <= 5, f"{total:.0f} s written down of {mic.given:.0f} s heard"
    texts = [s["text"] for s in store.segments(note["id"])]
    assert len(texts) == len(set(texts)), "no line twice"


def test_stop_while_record_is_still_opening_stops_the_recording(monkeypatch):
    SlowSource.instances = []
    svc, store = _service(monkeypatch, lambda s: [SlowSource("mic", open_s=1.5, per_pull=1.0)])
    t = threading.Thread(target=lambda: svc.start_recording())
    t.start()
    time.sleep(0.3)
    svc.stop_recording()                 # pressed while the microphone opens
    t.join(10)
    assert wait_for(lambda: not svc.state()["recording"], timeout=10), \
        "Stop pressed during Record's start still ends the recording"
    assert all(s.stopped for s in SlowSource.instances if s.starts)


def test_asking_the_state_while_the_recording_changes_it_never_fails(monkeypatch):
    """The page and the hotkey ask for the recorder's state while its own
    thread changes which sources are down: iterating that as it changed
    raised ("dictionary changed size during iteration"), failing the
    request (a toggle that did nothing)."""
    import threading as th
    from meetings import recorder as rec
    isolate(monkeypatch)
    r = rec.Recorder(Store())
    r._state = rec.RecState(recording=True, note_id="x", session_n=1)
    stop = th.Event()

    def churn():
        i = 0
        while not stop.is_set():
            r._down[f"s{i % 4000}"] = {"told": True}
            if i % 2:
                r._down.pop(f"s{(i - 1) % 4000}", None)
            i += 1
    t = th.Thread(target=churn, daemon=True)
    t.start()
    errors = []
    try:
        for _ in range(3000):
            try:
                r.state()
            except RuntimeError as e:
                errors.append(str(e))
                break
    finally:
        stop.set()
        t.join(5)
        r._state = rec.RecState()
        r.close()
    assert not errors, errors
