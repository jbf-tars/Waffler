"""Check before a meeting (src/preflight.py): end to end with stand-ins.

Every device, the network and the app are stand-ins: the microphones and the
computer's sound are fake sources (silent, quiet, clipping, muted, missing,
refused), the engine answers, refuses or takes too long, the disk is full or
not, the account is signed in or out. No real microphone, speaker, helper
process, provider or Settings pane is ever reached: an autouse fixture makes
each of those raise if anything tries.
"""
import contextlib
import json
import sys
import threading
import time
from pathlib import Path

import numpy as np
import pytest

from _meeting_fakes import isolate, speech, wait_for

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import preflight as pf  # noqa: E402
from meetings import audioproc  # noqa: E402

_REAL_REACHABLE = pf.reachable
from meetings.store import Store  # noqa: E402

RATE = 16000


# ── nothing real, ever ───────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _no_real_devices_or_network(monkeypatch):
    """A test that would open a real microphone or the computer-sound helper,
    play a real sound, open a real connection or a Settings pane fails."""
    def refuse(what):
        def fail(*_a, **_k):
            raise AssertionError(f"a test reached the real {what}")
        return fail
    for name in ("meetings.recorder", "src.meetings.recorder"):
        mod = sys.modules.get(name)
        if mod is None:
            continue
        monkeypatch.setattr(mod.MicSource, "start", refuse("microphone"))
        monkeypatch.setattr(mod.MacSystemSource, "start", refuse("computer-sound helper"))
        monkeypatch.setattr(mod.SystemSource, "start", refuse("loopback"))
    import sounds
    monkeypatch.setattr(sounds.MacBackend, "play", refuse("speaker"))
    monkeypatch.setattr(sounds.WindowsBackend, "play", refuse("speaker"))
    monkeypatch.setattr(pf, "reachable", refuse("network"))
    monkeypatch.setattr(pf, "_open_url", refuse("Settings pane"))
    monkeypatch.setattr(pf, "_current", None)
    monkeypatch.setattr(pf, "_opener", None)
    monkeypatch.setattr(pf, "_meeting_at", 0.0)        # no meeting starting (another test may have started one)
    yield
    check = pf._current
    if check is not None and check.phase == "running":
        check.cancel(5.0)


@pytest.fixture(autouse=True)
def _quick(monkeypatch):
    monkeypatch.setattr(pf, "LISTEN_MAX_S", 2.5)
    monkeypatch.setattr(pf, "LISTEN_MIN_S", 0.8)
    monkeypatch.setattr(pf, "END_QUIET_S", 0.4)
    monkeypatch.setattr(pf, "BASELINE_S", 0.2)
    monkeypatch.setattr(pf, "SOUND_TAIL_S", 0.6)
    monkeypatch.setattr(pf, "OPEN_TIMEOUT_S", 2.0)
    monkeypatch.setattr(pf, "SOUND_START_TIMEOUT_S", 2.0)


# ── stand-ins ────────────────────────────────────────────────────────────────

class Clock:
    """Advances when the check sleeps, and a hair on every reading, so its
    waits end without the test waiting for real."""

    def __init__(self):
        self.t = 1000.0
        self.lock = threading.Lock()

    def __call__(self):
        with self.lock:
            self.t += 0.002
            return self.t

    def sleep(self, s):
        with self.lock:
            self.t += max(0.0, float(s))
        time.sleep(0)


class Mic:
    """A microphone: hands over `audio` 0.1 s a pull, then nothing more."""

    def __init__(self, audio=None, name="mic", fail=None, hang=None):
        self.name = name
        self.audio = np.zeros(0, dtype=np.float32) if audio is None else np.asarray(audio, dtype=np.float32)
        self.pos = 0
        self.fail = fail
        self.hang = hang
        self.started = 0
        self.stopped = 0
        self.problem = ""

    def start(self):
        if self.hang is not None:
            self.hang.wait(10)
        if self.fail:
            raise RuntimeError(self.fail)
        self.started += 1

    def stop(self):
        self.stopped += 1

    def pull(self):
        n = int(0.1 * RATE)
        out = self.audio[self.pos:self.pos + n]
        self.pos += len(out)
        return out

    @property
    def running(self):
        return self.started > self.stopped


class System:
    """The computer's sound: silence (as the real one fills gaps), plus what
    `play` sends it after `delay_s`, scaled by `gain`."""

    def __init__(self, fail=None, gain=0.3, delay_s=0.15, hears=True, background=None):
        self.name = "system"
        self.fail = fail
        self.gain = gain
        self.delay_s = delay_s
        self.hears = hears
        self.queue = np.zeros(0, dtype=np.float32)
        self.background = background
        self.started = 0
        self.stopped = 0
        self.problem = ""
        self.pos = 0

    def start(self):
        if self.fail:
            raise RuntimeError(self.fail)
        self.started += 1

    def stop(self):
        self.stopped += 1

    def heard_play(self, wav):
        if not self.hears:
            return
        import io
        import wave
        with wave.open(io.BytesIO(wav)) as w:
            rate = w.getframerate()
            pcm = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype(np.float32) / 32768.0
        tone = audioproc.resample(pcm, rate, RATE) * self.gain
        pad = np.zeros(int(self.delay_s * RATE), dtype=np.float32)
        self.queue = np.concatenate([self.queue, pad, tone.astype(np.float32)])

    def pull(self):
        n = int(0.05 * RATE)
        out = np.zeros(n, dtype=np.float32)
        take = self.queue[:n]
        out[:len(take)] += take
        self.queue = self.queue[len(take):]
        if self.background is not None:
            b = self.background[self.pos:self.pos + n]
            out[:len(b)] += b
        self.pos += n
        return out

    @property
    def running(self):
        return self.started > self.stopped


class Refusal(Exception):
    def __init__(self, message, kind):
        super().__init__(message)
        self.kind = kind


class Svc:
    """The meetings engine, as much of it as a check uses. It stands for the
    `meetings` copy of the engine (the one isolate() makes safe), which is
    how the check finds the engine's own modules."""
    __module__ = "meetings.stand_in"

    def __init__(self, store, sources, notices=()):
        self.store = store
        self.notices = list(notices)
        self.transcribe_backend = None
        self.recorder = type("R", (), {})()
        self.recorder._source_factory = lambda settings: sources
        self.recorder._worker = threading.Thread(target=lambda: None)
        self.recorder._worker.is_alive = lambda: True


class Ctl:
    def __init__(self, svc=None, recording=False, sync=None, reason=""):
        self._service = svc
        self.recording = recording
        self.sync = sync or {"syncing": False, "last_synced_at": "", "error": ""}
        self.reason = reason
        self.starts = 0

    def state(self):
        return {"recording": self.recording, "note_id": "n1" if self.recording else None}

    def _engine_or_reason(self):
        return (self._service, "") if self._service is not None else (None, self.reason)

    def sync_state(self):
        return dict(self.sync)


class Disk:
    def __init__(self, free):
        self.free = free

    def __call__(self, path):
        return type("U", (), {"total": 500e9, "used": 500e9 - self.free, "free": self.free})()


def said(text="Waffler, check my microphone.", way="groq", calls=None):
    def transcribe(audio, settings):
        if calls is not None:
            calls.append(len(audio))
        return [{"start": 0.0, "end": 1.5, "text": text}], way
    return transcribe


def refused(kind, message="refused"):
    def transcribe(audio, settings):
        raise Refusal(message, kind)
    return transcribe


def voice(seconds=1.6, scale=1.0, tail=1.2):
    """Someone speaking for `seconds`, then quiet (so the listening ends)."""
    return np.concatenate([speech(seconds) * scale, np.zeros(int(tail * RATE), dtype=np.float32)])


def make(monkeypatch, mic=None, system=None, others=None, transcribe=None, settings=None, recording=False,
         busy=False, disk_free=40e9, connect=True, signed_in=False, sync=None, hotkey=None, outputs=None,
         platform="darwin", permission="granted", notices=(), engine=None, mics=None, svc=True):
    isolate(monkeypatch)
    store = Store()
    store.set_settings({"auto_enhance": True, "llm_provider": "groq", **(settings or {})})
    mic = mic if mic is not None else Mic(voice())
    system = system if system is not None else System()
    sources = [mic] + ([system] if system is not False else [])
    service = Svc(store, sources, notices) if svc else None
    ctl = Ctl(service, recording=recording, sync=sync, reason="Meetings can't start: the database is damaged.")
    clock = Clock()
    made: dict = {}
    others = others or {}

    def mic_source(device):
        if device is None:
            src = made.setdefault(None, Mic(voice()))
        else:
            src = others.get(device) or made.setdefault(device, Mic(fail=f"{device} is not connected"))
        made[device] = src
        return src
    opened, played, deafened = [], [], []
    monkeypatch.setattr("meetings.keys.get_key", lambda p: "set" if p == "groq" else None, raising=False)
    deps = pf.Deps(
        controller=ctl, dictation_busy=lambda: busy, deafen=deafened.append,
        play=lambda wav: (played.append(len(wav)), system.heard_play(wav) if system else None),
        hotkey=(lambda: hotkey) if hotkey is not None else (lambda: {"alive": True, "two_taps": True, "key": "Fn"}),
        read_settings=lambda: {}, open_url=opened.append, restart=lambda: opened.append("restart"),
        platform=platform, mic_source=mic_source,
        microphones=lambda: mics if mics is not None else [{"name": "MacBook Pro Microphone", "default": True}],
        transcribe=transcribe or said(),
        engine=engine or (lambda s: {"kind": "cloud", "name": "Groq", "id": "groq"}),
        mic_permission=lambda: permission, outputs=outputs,
        disk_usage=Disk(disk_free), connect=lambda h, p, t: connect, signed_in=lambda: signed_in,
        plus_server=lambda: "https://account.example.test", local_writer_ready=lambda: True,
        history_path=Path(store.path).parent.parent / pf.HISTORY_FILE, clock=clock, sleep=clock.sleep)
    return type("World", (), dict(deps=deps, store=store, mic=mic, system=system, ctl=ctl, opened=opened,
                                  played=played, deafened=deafened, made=made, svc=service))()


def run(world, origin="settings"):
    out = pf.start(world.deps, origin)
    assert out.get("ok") is not False, out
    assert wait_for(lambda: pf._current.phase != "running", timeout=20), pf._current.view()
    return pf._current.view()


def line(view, item):
    return next(i for i in view["items"] if i["id"] == item)


# ── all green ────────────────────────────────────────────────────────────────

def test_everything_working_says_ready_for_your_meeting(monkeypatch):
    calls = []
    w = make(monkeypatch, transcribe=said(calls=calls), signed_in=True,
             sync={"syncing": False, "last_synced_at": "", "error": ""})
    view = run(w)
    states = {i["id"]: i["state"] for i in view["items"]}
    assert states == {"mic": "ok", "sound": "ok", "disk": "ok", "database": "ok", "notes": "ok", "sync": "ok",
                      "shortcut": "ok", "helpers": "ok"}, view["items"]
    assert view["verdict"]["kind"] == "ready" and view["verdict"]["title"] == "Ready for your meeting"
    assert line(view, "mic")["line"] == "Heard you clearly: “Waffler, check my microphone.”"
    assert line(view, "mic")["how"] == "Written down by Groq"
    assert "Waffler heard the test sound" in line(view, "sound")["line"]
    assert line(view, "disk")["line"].startswith("Room for ") and "hours of meetings" in line(view, "disk")["line"]
    assert line(view, "notes")["line"] == "Groq writes your notes, and it's reachable."
    assert line(view, "shortcut")["line"] == "Tap Fn twice to start a meeting, and twice to finish."
    assert len(calls) == 1 and calls[0] <= int(pf.LISTEN_MAX_S * RATE), "about three seconds, written down once"
    assert w.played and w.deafened and w.deafened[0] <= pf.DEAF_MAX_S, "the dictation microphone ignored it"
    assert not w.mic.running and not w.system.running, "every helper it started is stopped"


def test_the_listening_ends_soon_after_the_person_stops_speaking(monkeypatch):
    w = make(monkeypatch, mic=Mic(voice(seconds=1.6, tail=3.0)))
    run(w)
    heard_s = w.mic.pos / RATE
    assert 1.6 < heard_s < pf.LISTEN_MAX_S, heard_s


def test_a_pause_after_the_first_word_does_not_end_the_listening():
    quiet, loud = 0.001, 0.1
    word = [loud] * 4
    assert not pf._spoke_then_stopped(word + [quiet] * 6), "Waffler, ... (less than a second of voice)"
    assert pf._spoke_then_stopped(word + [quiet] * 3 + [loud] * 7 + [quiet] * 8)
    assert not pf._spoke_then_stopped([loud] * 12 + [quiet] * 3), "not quiet for long enough yet"
    assert pf._spoke_then_stopped([loud] * 12 + [quiet] * 8), "speaking from the very first moment counts"


def test_it_leaves_nothing_behind(monkeypatch, _isolated_data_dir):
    w = make(monkeypatch)
    before = sorted(p.relative_to(_isolated_data_dir) for p in _isolated_data_dir.rglob("*"))
    run(w)
    after = sorted(p.relative_to(_isolated_data_dir) for p in _isolated_data_dir.rglob("*"))
    added = [str(p) for p in after if p not in before]
    assert added == [pf.HISTORY_FILE], added               # only the outcome, never audio
    assert w.store.list_notes() == [], "no meeting was made"
    kept = json.loads((_isolated_data_dir / pf.HISTORY_FILE).read_text(encoding="utf-8"))
    assert kept[-1]["kind"] == "ready" and "Waffler, check" not in json.dumps(kept), "never the words heard"
    assert not (_isolated_data_dir / "history.json").exists(), "nothing in the Journal"


def test_the_outcome_is_kept_before_the_check_says_it_is_done(monkeypatch):
    # Settings shows the last check as soon as this one is done: said first and
    # kept after, a slow disk (Windows, 22 Dec 2026) still showed the one before.
    w = make(monkeypatch)
    phases, save = [], pf._save_history

    def saving(deps, entry):
        phases.append((pf._current.phase, pf._current.step))
        save(deps, entry)
    monkeypatch.setattr(pf, "_save_history", saving)
    view = run(w)
    assert phases and phases[0][0] == "running" and phases[0][1] != "done", phases
    assert view["phase"] == "done" and pf.load_history(w.deps)[-1]["kind"] == view["verdict"]["kind"]


# ── the microphone ───────────────────────────────────────────────────────────

def test_a_muted_microphone_says_so_and_offers_to_choose_another(monkeypatch):
    w = make(monkeypatch, mic=Mic(np.zeros(int(3 * RATE), dtype=np.float32)))
    view = run(w)
    mic = line(view, "mic")
    assert mic["state"] == "fail" and "sending no sound at all" in mic["line"] and "muted" in mic["line"]
    assert mic["fix"] == {"label": "Choose a microphone", "do": "page", "target": "meeting_mic"}
    assert view["verdict"]["kind"] == "fix" and view["verdict"]["title"] == "Fix this before your meeting"


def test_zeros_with_the_permission_off_send_the_person_to_the_microphone_pane(monkeypatch):
    w = make(monkeypatch, mic=Mic(np.zeros(int(3 * RATE), dtype=np.float32)), permission="denied")
    view = run(w)
    assert line(view, "mic")["fix"] == {"label": "Open Settings", "do": "open", "target": "mic_privacy"}
    assert pf.fix(w.deps, "mic")["ok"]
    assert w.opened == [pf.PANES["mic_privacy"]["darwin"]]


def test_a_microphone_that_hears_almost_nothing(monkeypatch):
    rng = np.random.default_rng(0)
    hiss = (rng.standard_normal(int(3 * RATE)) * 0.0002).astype(np.float32)
    view = run(make(monkeypatch, mic=Mic(hiss)))
    assert line(view, "mic")["state"] == "fail" and "heard almost nothing" in line(view, "mic")["line"]


def test_the_room_but_no_voice(monkeypatch):
    rng = np.random.default_rng(1)
    room = (rng.standard_normal(int(3 * RATE)) * 0.01).astype(np.float32)
    calls = []
    view = run(make(monkeypatch, mic=Mic(room), transcribe=said(calls=calls)))
    assert "heard the room" in line(view, "mic")["line"] and line(view, "mic")["state"] == "fail"
    assert calls == [], "nothing is sent to be written down when no one spoke"


def test_the_wrong_microphone_is_found_and_the_louder_one_offered(monkeypatch):
    quiet_chosen = Mic(np.zeros(int(3 * RATE), dtype=np.float32) + 1e-5)
    usb = Mic(voice(), name="mic")
    w = make(monkeypatch, mic=quiet_chosen, others={"Studio USB Mic": usb},
             mics=[{"name": "MacBook Pro Microphone", "default": True}, {"name": "Studio USB Mic"},
                   {"name": "AirPods Pro", "bluetooth": True}, {"name": "ZoomAudioDevice", "virtual": True}])
    view = run(w)
    mic = line(view, "mic")
    assert mic["state"] == "fail" and "heard you clearly on Studio USB Mic" in mic["line"], mic
    assert mic["fix"] == {"label": "Use Studio USB Mic", "do": "use_mic"}
    assert "AirPods Pro" not in w.made and "ZoomAudioDevice" not in w.made, "never Bluetooth, never virtual"
    assert usb.started == 1 and not usb.running
    out = pf.fix(w.deps, "mic")
    assert out["ok"] and w.store.settings()["mic_device"] == "Studio USB Mic"
    assert line(out["view"], "mic")["line"] == "Meetings now use Studio USB Mic. Check again to be sure."


def test_quiet_speech_is_written_down_and_said_to_be_quiet(monkeypatch):
    take = voice(scale=0.02)
    stats = pf.listen_stats(take, audioproc)
    assert pf.judge_take(stats) == "quiet", stats
    view = run(make(monkeypatch, mic=Mic(take)))
    mic = line(view, "mic")
    assert mic["state"] == "warn" and "you're quiet" in mic["line"]
    assert view["verdict"]["kind"] == "notes" and view["verdict"]["title"] == "Ready, with one thing to know"


def test_a_distorting_microphone(monkeypatch):
    loud = np.clip(voice() * 8.0, -1.0, 1.0)
    view = run(make(monkeypatch, mic=Mic(loud)))
    assert line(view, "mic")["state"] == "warn" and "distorts" in line(view, "mic")["line"]


def test_the_chosen_microphone_missing_is_said_and_the_default_used(monkeypatch):
    w = make(monkeypatch, mic=Mic(fail="The microphone couldn't be opened for the meeting."),
             settings={"mic_device": "Blue Yeti"})
    view = run(w)
    mic = line(view, "mic")
    assert mic["state"] == "warn" and mic["line"].startswith("Blue Yeti isn't connected, so a meeting would use "
                                                             "MacBook Pro Microphone")
    assert w.made[None].started == 1 and not w.made[None].running


def test_a_microphone_that_cannot_be_opened(monkeypatch):
    w = make(monkeypatch, mic=Mic(fail="The microphone couldn't be opened for the meeting."))
    view = run(w)
    assert line(view, "mic")["line"] == "Waffler couldn't open your microphone. Check it's connected, or choose another."
    assert line(view, "helpers")["state"] == "fail" and "microphone helper didn't start" in line(view, "helpers")["line"]


def test_a_microphone_that_sends_nothing_at_all(monkeypatch):
    view = run(make(monkeypatch, mic=Mic(np.zeros(0, dtype=np.float32))))
    assert line(view, "mic")["state"] == "fail" and "stopped sending sound" in line(view, "mic")["line"]


def test_words_that_are_not_the_phrase(monkeypatch):
    view = run(make(monkeypatch, transcribe=said("Is this thing on?")))
    mic = line(view, "mic")
    assert mic["state"] == "warn" and "“Is this thing on?”" in mic["line"]
    assert mic["kept"] == "Waffler heard you, but not the phrase."


@pytest.mark.parametrize("heard", ["Waffle, check my microphone.", "waffler's checking my microphone",
                                   "Check my microphone."])
def test_close_enough_is_a_match(heard):
    assert pf.match_phrase(heard, "en") == "match"


def test_another_language_takes_any_words():
    assert pf.match_phrase("Waffler, comprueba mi micrófono", "es") == "match"
    assert pf.match_phrase("", "es") == "none"
    assert pf.match_phrase("good morning everyone", "en") == "partial"


@pytest.mark.parametrize("kind,state,words,fix", [
    ("no_key", "fail", "Nothing is set up to write your words down", "keys"),
    ("no_local", "fail", "free model on this computer isn't downloaded", "keys"),
    ("auth", "fail", "Your Groq key was refused", "keys"),
    ("plus", "fail", "This month's Waffler Plus minutes are used up.", "account"),
    ("rate", "warn", "Groq is busy just now", None),
    ("network", "warn", "Waffler couldn't reach Groq", None),
    ("server", "warn", "Groq had a problem just now", None),
    ("plus_down", "warn", "had a problem just now", None),
    ("empty", "warn", "the words didn't come back", None),
    ("other", "warn", "didn't work just now", None),
])
def test_the_engine_refusing_says_why_in_plain_words(monkeypatch, kind, state, words, fix):
    message = "This month's Waffler Plus minutes are used up." if kind == "plus" else "refused"
    view = run(make(monkeypatch, transcribe=refused(kind, message)))
    mic = line(view, "mic")
    assert mic["state"] == state and words in mic["line"], mic
    assert (mic["fix"] or {}).get("target") == fix


def test_an_engine_that_takes_too_long(monkeypatch):
    monkeypatch.setattr(pf, "TRANSCRIBE_TIMEOUT_S", {"cloud": 0.3, "plus": 0.3, "local": 0.3, "none": 0.3})
    block = threading.Event()

    def slow(audio, settings):
        block.wait(10)
        return [{"text": "late"}], "groq"
    w = make(monkeypatch, transcribe=slow)
    w.deps.clock = time.monotonic                         # the time limit is real time here
    w.deps.sleep = lambda s: time.sleep(min(s, 0.01))
    try:
        view = run(w)
    finally:
        block.set()
    assert line(view, "mic")["state"] == "warn" and "took longer than" in line(view, "mic")["line"]


def test_the_real_engine_path_with_a_refused_key(monkeypatch):
    """No stand-in for the speech code: the meetings engine's own transcribe,
    whose provider answers 401 (its backend stands in for the network)."""
    class Unauthorized(Exception):
        status_code = 401
    w = make(monkeypatch)
    w.deps.transcribe = None
    w.svc.transcribe_backend = lambda audio, provider, model, language: (_ for _ in ()).throw(Unauthorized("no"))
    view = run(w)
    assert line(view, "mic")["state"] == "fail" and "key was refused" in line(view, "mic")["line"]


def test_the_real_engine_path_writes_the_words_down(monkeypatch):
    w = make(monkeypatch)
    w.deps.transcribe = None
    seen = []

    def backend(audio, provider, model, language):
        seen.append((provider, len(audio)))
        return [{"start": 0.1, "end": 1.4, "text": "Waffler, check my microphone."}]
    w.svc.transcribe_backend = backend
    view = run(w)
    assert line(view, "mic")["state"] == "ok", line(view, "mic")
    assert seen and seen[0][0] == "groq"
    assert line(view, "mic")["how"] == "Written down by Groq"


# ── the call's sound ─────────────────────────────────────────────────────────

def test_mac_screen_recording_permission_off_opens_the_right_pane(monkeypatch):
    system = System(fail="permission: allow Waffler in System Settings → Privacy & Security → Screen & "
                         "System Audio Recording")
    w = make(monkeypatch, system=system)
    view = run(w)
    sound = line(view, "sound")
    assert sound["state"] == "fail" and "Screen & System Audio Recording" in sound["line"]
    assert sound["fix"] == {"label": "Open Settings", "do": "open", "target": "screen_recording"}
    assert w.played == [], "no sound is played when it cannot be listened for"
    assert line(view, "helpers")["state"] == "ok", "a refusal is the sound line's, not the recorder's health"
    assert pf.fix(w.deps, "sound")["ok"]
    assert w.opened == ["x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture"]


def test_a_test_sound_that_does_not_come_back(monkeypatch):
    w = make(monkeypatch, system=System(hears=False))
    view = run(w)
    sound = line(view, "sound")
    assert sound["state"] == "fail" and "didn't hear it come back" in sound["line"]
    assert "Something else was playing" not in sound["line"]
    assert sound["fix"]["target"] == "sound_output"


def test_loud_sound_already_playing_is_mentioned(monkeypatch):
    rng = np.random.default_rng(3)
    music = (rng.standard_normal(10 * RATE) * 0.2).astype(np.float32)
    view = run(make(monkeypatch, system=System(hears=False, background=music)))
    assert "Something else was playing" in line(view, "sound")["line"]


def test_the_test_sound_is_heard_under_other_sound(monkeypatch):
    rng = np.random.default_rng(4)
    hum = (rng.standard_normal(10 * RATE) * 0.01).astype(np.float32)
    view = run(make(monkeypatch, system=System(gain=0.5, background=hum)))
    assert line(view, "sound")["state"] == "ok"


def test_computer_sound_off_in_settings_offers_to_turn_it_on(monkeypatch):
    w = make(monkeypatch, settings={"capture_system_audio": False})
    view = run(w)
    sound = line(view, "sound")
    assert sound["state"] == "warn" and sound["fix"] == {"label": "Turn it on", "do": "system_audio_on"}
    assert w.played == []
    assert pf.fix(w.deps, "sound")["ok"] and w.store.settings()["capture_system_audio"] is True


def test_a_computer_that_cannot_record_its_sound(monkeypatch):
    w = make(monkeypatch, system=False)
    w.deps.system_unsupported = lambda: "This Mac can't record its own sound (it needs macOS 13 or later), so " \
                                        "only your microphone is recorded."
    view = run(w)
    assert line(view, "sound")["state"] == "fail" and "macOS 13" in line(view, "sound")["line"]


def test_windows_calls_on_another_device_than_waffler_records(monkeypatch):
    w = make(monkeypatch, platform="win32",
             outputs=lambda: ("Headphones (AirPods Stereo)", "Headset (AirPods Hands-Free AG Audio)"))
    view = run(w)
    sound = line(view, "sound")
    assert sound["state"] == "warn" and "Your headset is in call mode" in sound["line"], sound
    assert sound["fix"] == {"label": "Open Sound settings", "do": "open", "target": "sound_output"}
    assert pf.fix(w.deps, "sound")["ok"] and w.opened == ["ms-settings:sound"]


def test_windows_not_heard_and_calls_elsewhere_names_both_devices(monkeypatch):
    w = make(monkeypatch, platform="win32", system=System(hears=False),
             outputs=lambda: ("Speakers (Realtek(R) Audio)", "Jabra Evolve2 (Jabra)"))
    sound = line(run(w), "sound")
    assert sound["state"] == "fail"
    assert sound["line"] == "Calls may play through Jabra Evolve2, but Waffler listens to Speakers. Make them " \
                            "the same in Sound settings."


def test_a_meeting_starting_before_the_sound_plays_stops_it(monkeypatch):
    w = make(monkeypatch)
    real_pull = w.system.pull

    def pull():
        w.ctl.recording = True                            # someone pressed Record meanwhile
        return real_pull()
    w.system.pull = pull
    view = run(w)
    assert w.played == [], "never a sound into a meeting"
    assert line(view, "sound")["state"] == "skip"


# ── the rest ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("free,state,words", [
    (40e9, "ok", "Room for more than 100 hours of meetings."),
    (2.1e9, "ok", "Room for about 10 hours of meetings."),
    (0.75e9, "warn", "Room for about an hour of meetings. Free some space for a long one."),
    (0.52e9, "fail", "Room for less than half an hour of meetings. Free some space on this disk first."),
])
def test_disk_space_says_how_many_hours_fit(monkeypatch, free, state, words):
    disk = line(run(make(monkeypatch, disk_free=free)), "disk")
    assert (disk["state"], disk["line"]) == (state, words)


def test_a_database_that_is_locked(monkeypatch):
    import sqlite3
    w = make(monkeypatch)
    holder = sqlite3.connect(str(w.store.path), timeout=0.1, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    try:
        view = run(w)
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert line(view, "database")["state"] == "warn" and "busy" in line(view, "database")["line"]


def test_a_damaged_database_replaced_at_start_is_said(monkeypatch):
    view = run(make(monkeypatch, notices=["Waffler's meetings database was damaged, so a new one was started."]))
    assert line(view, "database")["state"] == "warn" and "damaged" in line(view, "database")["line"]


def test_meetings_that_cannot_start_at_all(monkeypatch):
    view = run(make(monkeypatch, svc=False))
    assert line(view, "mic")["state"] == "fail" and "database is damaged" in line(view, "mic")["line"]
    assert line(view, "database")["state"] == "fail"
    assert line(view, "sound")["state"] == "skip"


def test_a_disk_that_refuses_writes_where_audio_goes(monkeypatch):
    w = make(monkeypatch)

    class Refusing:
        def __init__(self, *a, **k):
            raise OSError(28, "No space left on device")
    monkeypatch.setattr(pf.tempfile, "NamedTemporaryFile", Refusing)
    db = line(run(w), "database")
    assert db["state"] == "fail" and db["line"] == "Waffler can't save audio where meetings go (the disk is full)."


@pytest.mark.parametrize("settings,connect,state,words", [
    ({"llm_provider": "groq"}, True, "ok", "Groq writes your notes, and it's reachable."),
    ({"llm_provider": "groq"}, False, "warn", "Waffler can't reach Groq just now."),
    ({"auto_enhance": False}, True, "ok", "Notes are off"),
])
def test_the_notes_writer(monkeypatch, settings, connect, state, words):
    notes = line(run(make(monkeypatch, settings=settings, connect=connect)), "notes")
    assert notes["state"] == state and notes["line"].startswith(words), notes


def test_no_notes_writer_at_all(monkeypatch):
    w = make(monkeypatch, settings={"llm_provider": "auto"})
    monkeypatch.setattr("meetings.keys.get_key", lambda p: None, raising=False)
    import meetings.llm as llm
    monkeypatch.setattr(llm.local_llm, "should_use", lambda **k: False)
    notes = line(run(w), "notes")
    assert notes["state"] == "warn" and notes["line"].startswith("No notes writer is set up.")
    assert notes["fix"]["target"] == "keys"


def test_the_notes_writer_is_only_reached_never_asked(monkeypatch):
    asked = []
    w = make(monkeypatch)
    w.deps.connect = lambda host, port, timeout: asked.append((host, port)) or True
    run(w)
    assert asked == [("api.groq.com", 443)]


def test_reachable_opens_and_closes_a_connection_and_sends_nothing(monkeypatch):
    import socket
    events = []

    class Conn:
        def __enter__(self):
            events.append("open")
            return self

        def __exit__(self, *a):
            events.append("closed")
            return False

        def sendall(self, data):
            events.append(("sent", data))
    monkeypatch.setattr(socket, "create_connection", lambda addr, timeout: events.append(addr) or Conn())
    assert _REAL_REACHABLE("api.groq.com", 443) is True
    assert events == [("api.groq.com", 443), "open", "closed"], "connected and closed: nothing sent"

    def refused(addr, timeout):
        raise OSError("no route")
    monkeypatch.setattr(socket, "create_connection", refused)
    assert _REAL_REACHABLE("api.groq.com", 443) is False


def test_signed_in_sync_lines(monkeypatch):
    from datetime import datetime, timezone
    recent = datetime.fromtimestamp(time.time() - 180, timezone.utc).isoformat()
    old = datetime.fromtimestamp(time.time() - 7200, timezone.utc).isoformat()
    assert line(run(make(monkeypatch, signed_in=True, sync={"last_synced_at": recent})), "sync")["line"] == \
        "Synced with your account 3 minutes ago."
    pf._current = None
    late = line(run(make(monkeypatch, signed_in=True, sync={"last_synced_at": old})), "sync")
    assert late["state"] == "warn" and late["line"] == "Last synced with your account 2 hours ago."
    pf._current = None
    err = line(run(make(monkeypatch, signed_in=True, sync={"error": "The account service is busy."})), "sync")
    assert err["state"] == "warn" and err["line"] == "The account service is busy."
    pf._current = None
    out = line(run(make(monkeypatch, signed_in=False)), "sync")
    assert out["state"] == "skip"


def test_the_meeting_shortcut(monkeypatch):
    dead = line(run(make(monkeypatch, hotkey={"alive": False, "two_taps": True, "key": "Fn"})), "shortcut")
    assert dead["state"] == "warn" and dead["fix"]["target"] == "input_monitoring"
    pf._current = None
    off = line(run(make(monkeypatch, hotkey={"alive": True, "two_taps": False, "key": "Fn"})), "shortcut")
    assert off["state"] == "ok" and off["line"].startswith("Two taps for a meeting is off.")


# ── one at a time, never in the way ──────────────────────────────────────────

def test_refuses_while_a_meeting_records(monkeypatch):
    w = make(monkeypatch, recording=True)
    out = pf.start(w.deps)
    assert out["ok"] is False and out["error"] == pf.BUSY_MEETING and pf._current is None
    assert not w.mic.started


def test_refuses_while_a_dictation_runs(monkeypatch):
    out = pf.start(make(monkeypatch, busy=True).deps)
    assert out["ok"] is False and out["error"] == pf.BUSY_DICTATION


def test_one_check_at_a_time(monkeypatch):
    gate = threading.Event()
    w = make(monkeypatch, mic=Mic(voice(), hang=gate))
    first = pf.start(w.deps)
    assert first["phase"] == "running"
    second = pf.start(w.deps)
    assert second["ok"] is False and second["error"] == pf.BUSY_CHECK
    gate.set()
    assert wait_for(lambda: pf._current.phase == "done", timeout=20)


def test_cancel_stops_every_helper_before_it_answers(monkeypatch):
    class Endless(Mic):
        def pull(self):
            return (speech(0.1) * 0.5).astype(np.float32)
    mic = Endless()
    other = Endless()
    w = make(monkeypatch, mic=mic, others={"Studio USB Mic": other},
             mics=[{"name": "MacBook Pro Microphone", "default": True}, {"name": "Studio USB Mic"}])
    w.deps.sleep = lambda s: time.sleep(0.01)              # listening at a real pace
    w.deps.clock = time.monotonic
    monkeypatch.setattr(pf, "LISTEN_MAX_S", 30.0)
    pf.start(w.deps)
    assert wait_for(lambda: pf._current.view()["mic"]["step"] == "listening", timeout=10)
    assert wait_for(lambda: mic.running and other.running, timeout=10)
    out = pf.cancel()
    assert out == {"ok": True, "phase": "cancelled"}
    assert not mic.running and not other.running
    assert not Path(w.deps.history_path).exists(), "a cancelled check keeps no outcome"
    assert w.played == []


def test_a_meeting_starting_makes_a_running_check_give_way(monkeypatch):
    gate = threading.Event()
    w = make(monkeypatch, mic=Mic(voice(), hang=gate))
    pf.start(w.deps)
    threading.Timer(0.2, gate.set).start()
    pf.yield_to_meeting(wait_s=5.0)
    assert pf._current.phase in ("cancelled", "done")
    assert wait_for(lambda: w.mic.started == 1 and not w.mic.running, timeout=10), \
        "a microphone that opened after the check gave way is stopped as soon as it opens"


def test_the_live_level_moves_while_listening(monkeypatch):
    levels = []
    w = make(monkeypatch)
    real = w.mic.pull

    def pull():
        levels.append(pf._current.view()["mic"])
        return real()
    w.mic.pull = pull
    run(w)
    listening = [m for m in levels if m["step"] == "listening"]
    assert listening and max(m["level"] for m in listening) > 0.4
    assert listening[0]["left_s"] > listening[-1]["left_s"]


# ── what Settings and the panel show ─────────────────────────────────────────

def test_the_last_check_and_the_cost_are_shown(monkeypatch):
    w = make(monkeypatch)
    idle = pf.idle_view(w.deps)
    assert idle["last"] is None and idle["phrase"] == pf.PHRASE and idle["warning"] == pf.SOUND_WARNING
    assert idle["cost"] == "Each check sends about 3 seconds of your voice to Groq to be written down."
    run(w)
    w.deps.wall = lambda: time.time() + 9 * 60
    assert pf.idle_view(w.deps)["last"]["ago"] == "9 minutes ago"
    assert pf.status(w.deps)["phase"] == "idle", "an old result gives way to the start screen"


@pytest.mark.parametrize("engine,cost", [
    ({"kind": "plus", "name": "Waffler Plus"}, "Each check uses about 3 seconds of your Waffler Plus minutes."),
    ({"kind": "local", "name": "this computer"}, "Each check is written down on this computer. Nothing is sent."),
    ({"kind": "none", "name": ""}, ""),
])
def test_the_cost_line_for_each_engine(monkeypatch, engine, cost):
    w = make(monkeypatch, engine=lambda s: engine)
    assert pf.idle_view(w.deps)["cost"] == cost


def test_history_keeps_twenty_outcomes(monkeypatch):
    w = make(monkeypatch)
    path = Path(w.deps.history_path)
    path.write_text(json.dumps([{"at": 1.0, "kind": "fix"}] * 25), encoding="utf-8")
    run(w)
    kept = json.loads(path.read_text(encoding="utf-8"))
    assert len(kept) == pf.HISTORY_KEEP and kept[-1]["kind"] == "ready"


def test_fix_only_does_what_the_check_offered(monkeypatch):
    w = make(monkeypatch)
    run(w)
    assert pf.fix(w.deps, "mic")["ok"] is False, "a green line has nothing to do"
    assert pf.fix(w.deps, "../etc")["ok"] is False
    assert w.opened == []


def test_handle_answers_every_call_and_never_raises(monkeypatch):
    w = make(monkeypatch)
    assert pf.handle("status", None, w.deps)["phase"] == "idle"
    assert pf.handle("offer", {"on": "yes"}, w.deps)["ok"] is False
    assert pf.handle("offer", {"on": True}, w.deps)["ok"] is False      # no way to save settings here
    edits = {}

    @contextlib.contextmanager
    def editing():
        yield edits
    w.deps.edit_settings = editing
    assert pf.handle("offer", {"on": True}, w.deps) == {"ok": True, "on": True}
    assert edits == {pf.OFFER_SETTING: True}
    w.deps.read_settings = lambda: (_ for _ in ()).throw(RuntimeError("boom"))
    assert pf.handle("status", {}, w.deps)["ok"] is True
    assert pf.handle("cancel", {}, w.deps) == {"ok": True, "phase": "idle"}
    assert pf.handle("fix", {"item": "mic"}, w.deps)["ok"] is False


# ── the calendar offer ───────────────────────────────────────────────────────

class Event:
    def __init__(self, start, people=2, all_day=False, key="e1"):
        self.start = start
        self.attendees = tuple(range(people))
        self.all_day = all_day
        self.key = key


def test_the_offer_comes_about_five_minutes_before_a_meeting_with_others():
    now = 10_000.0
    assert pf.offer_due([Event(now + 300)], now, set()).key == "e1"
    assert pf.offer_due([Event(now + 60)], now, set()) is None, "the reminder has that slot"
    assert pf.offer_due([Event(now + 1200)], now, set()) is None, "too early"
    assert pf.offer_due([Event(now + 300, people=1)], now, set()) is None, "not a meeting with others"
    assert pf.offer_due([Event(now + 300, all_day=True)], now, set()) is None
    assert pf.offer_due([Event(now + 300)], now, {"e1"}) is None, "once"


def test_the_offer_is_off_unless_switched_on_with_the_calendar():
    assert not pf.offer_on({})
    assert not pf.offer_on({pf.OFFER_SETTING: True})
    assert not pf.offer_on({pf.OFFER_SETTING: "true", "meeting_calendar": True})
    assert pf.offer_on({pf.OFFER_SETTING: True, "meeting_calendar": True})


def test_the_offer_says_the_time_in_six_words_or_fewer():
    import datetime as dt
    start = dt.datetime(2026, 12, 9, 10, 0).timestamp()
    heading = pf.offer_heading(Event(start))
    assert heading == "Check Waffler before your 10:00?" and len(heading.split()) <= 6


def test_a_recent_pass_means_no_offer(monkeypatch):
    w = make(monkeypatch)
    assert not pf.checked_recently(w.deps)
    run(w)
    assert pf.checked_recently(w.deps)
    w.deps.wall = lambda: time.time() + pf.CHECKED_RECENTLY_S + 60
    assert not pf.checked_recently(w.deps)


def test_the_opener_is_what_the_menu_and_the_offer_call():
    seen = []
    assert pf.request_open("menu") is False
    pf.set_opener(seen.append)
    assert pf.request_open("offer") is True and seen == ["offer"]
    pf.set_opener(None)


# ── the test sound itself ────────────────────────────────────────────────────

def test_the_test_sound_is_soft_and_short_and_has_no_click():
    t = pf.tone_samples()
    assert abs(len(t) / pf.TONE_RATE - pf.TONE_S) < 0.01 and pf.TONE_S <= 0.8
    assert float(np.max(np.abs(t))) <= 0.2001
    assert float(np.max(np.abs(t[:20]))) < 0.01 and float(np.max(np.abs(t[-20:]))) < 0.01
    assert pf.PLAYBACK_LATENCY_S + pf.TONE_S + 0.06 <= pf.DEAF_MAX_S, "the dictation microphone ignores all of it"


def test_the_test_sound_is_found_at_any_level_and_nothing_else_is():
    t = audioproc.resample(pf.tone_samples(), pf.TONE_RATE, 48000)
    heard = audioproc.resample(t, 48000, RATE)              # the way computer sound reaches the recorder
    pad = np.zeros(6000, dtype=np.float32)
    for gain in (1.0, 0.1, 0.002):
        assert pf.tone_found(np.concatenate([pad, heard * gain, pad]))["heard"], gain
    rng = np.random.default_rng(5)
    notes = [523.25, 587.33, 659.25, 783.99, 880, 1046.5, 1174.66, 1318.5]
    for _ in range(60):                                    # music in the same key, alone
        m = np.zeros(32000)
        for j in range(16):
            f = notes[rng.integers(len(notes))]
            seg = np.arange(2000) / RATE
            m[j * 2000:(j + 1) * 2000] += 0.1 * np.sin(2 * np.pi * f * seg) * np.exp(-seg / 0.1)
        assert not pf.tone_found(m)["heard"]
    assert not pf.tone_found(np.zeros(32000))["heard"]
    assert not pf.tone_found(rng.standard_normal(32000) * 0.05)["heard"]
    assert not pf.tone_found(speech(2.0))["heard"]


def test_settings_still_says_when_it_was_checked_right_after_a_check(monkeypatch):
    w = make(monkeypatch)
    run(w)
    view = pf.status(w.deps)
    assert view["phase"] == "done" and view["last"]["kind"] == "ready" and view["last"]["ago"] == "just now"
    assert view["cost"].startswith("Each check sends about 3 seconds")


def test_asking_how_things_stand_never_starts_the_meetings_engine(monkeypatch):
    w = make(monkeypatch)
    started = []
    w.ctl._service = None
    w.ctl._engine_or_reason = lambda: started.append(1) or (None, "")
    idle = pf.idle_view(w.deps)
    assert started == [] and idle["cost"] == "" and idle["phase"] == "idle"


def test_with_no_default_known_no_other_microphone_is_opened(monkeypatch):
    w = make(monkeypatch, mics=[{"name": "MacBook Pro Microphone"}, {"name": "Studio USB Mic"}])
    run(w)
    assert set(w.made) == set(), "the default could be either of them: none is opened beside it"


# ── Windows: the other microphones are other microphones ────────────────────

def _pa(name, channels, api):
    return {"name": name, "max_input_channels": channels, "max_output_channels": 0, "hostapi": api}


# One Windows PC's PortAudio inputs, as it listed them on 8 Dec 2026 (the
# AirPods' name shortened): one wired headset microphone, the default, under
# MME (its name cut right after a space), DirectSound and WASAPI; Windows' two
# stand-ins for the default input; and the WDM-KS list's pins.
PC_APIS = [{"name": "MME"}, {"name": "Windows DirectSound"}, {"name": "Windows WASAPI"},
           {"name": "Windows WDM-KS"}]
PC_INPUTS = [
    _pa("Microsoft Sound Mapper - Input", 2, 0),
    _pa("Headset Microphone (Realtek(R) ", 2, 0),
    _pa("Primary Sound Capture Driver", 2, 1),
    _pa("Headset Microphone (Realtek(R) Audio)", 2, 1),
    _pa("Headset Microphone (Realtek(R) Audio)", 2, 2),
    _pa("Line In (Realtek HD Audio Line input)", 2, 3),
    _pa("PC Speaker (Realtek HD Audio 2nd output with SST)", 2, 3),
    _pa("PC Speaker (Realtek HD Audio output with SST)", 2, 3),
    _pa("Stereo Mix (Realtek HD Audio Stereo input)", 2, 3),
    _pa("Microphone (Realtek HD Audio Mic input)", 2, 3),
    _pa("Headset (AirPods Pro Hands-Free)", 1, 3),
]


def _windows_pc(monkeypatch, inputs, **kw):
    """A check on that PC, with the list of microphones the check makes for
    itself from what PortAudio lists (no stand-in list)."""
    md = pf._import("mic_devices")
    devices = md.devices_from_portaudio(inputs, PC_APIS, default_index=1, primary_api=0)
    monkeypatch.setattr(md, "current_inputs", lambda: devices)
    w = make(monkeypatch, platform="win32", outputs=lambda: ("Speakers", "Speakers"), **kw)
    w.deps.microphones = None
    return w


@pytest.mark.parametrize("chosen", [None, "Headset Microphone (Realtek(R) Audio)"])
def test_on_windows_the_default_is_never_opened_again_under_another_name(monkeypatch, chosen):
    """That PC's check opened "Microsoft Sound Mapper - Input" and "Primary
    Sound Capture Driver" beside its microphone: the same microphone twice
    more, each in a helper of its own, and no other one to compare."""
    w = _windows_pc(monkeypatch, PC_INPUTS, settings={"mic_device": chosen} if chosen else None)
    view = run(w)
    assert set(w.made) == set(), sorted(map(str, w.made))
    assert line(view, "mic")["state"] == "ok"


def test_on_windows_a_second_microphone_is_listened_to_once_under_one_name(monkeypatch):
    usb = Mic(voice(), name="mic")
    inputs = PC_INPUTS + [_pa("Microphone (Yeti Nano)", 2, 0), _pa("Microphone (Yeti Nano)", 2, 1),
                          _pa("Microphone (Yeti Nano)", 2, 2)]
    w = _windows_pc(monkeypatch, inputs, others={"Microphone (Yeti Nano)": usb})
    run(w)
    assert set(w.made) == {"Microphone (Yeti Nano)"}, sorted(map(str, w.made))
    assert usb.started == 1 and not usb.running
