"""A take whose key-up was never seen is stopped, not left to run on for minutes.

Round two of the dictation audit (December 2026). Hold-to-talk ends when the
key-up event arrives. On a Mac that event is lost when the system switches the
event tap off for a moment, when a password field turns on secure input, or
across a sleep, and the take then ran on until the next press: everything in
between went into it and was pasted.

src/take_guard.py now watches every take: the key's physical state (a key read
as up for 0.6 s, after it was seen down in this take, is a missed key-up: the
take ends as a release and is pasted), and silence (a take that hears no voice
for long is stopped and its words are kept on the clipboard and in the Journal,
not typed). The listener forgets the press, so the next press starts a take.

The guard runs on a fake clock; the pipeline part runs the real methods from
app.py against tests/_pipeline_harness.py; the Mac listener part runs in a
process of its own with the real event-tap module and fake key reads.
"""
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

import _pipeline_harness as H  # noqa: E402
import take_guard as tg  # noqa: E402
from _pipeline_harness import history, make_pipeline, wait_for  # noqa: E402
from test_double_tap import MAC_RIG, isolated, mac_only  # noqa: E402

VOICE, QUIET = 0.3, 0.005


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class Key:
    def __init__(self, state=True):
        self.state = state

    def __call__(self):
        return self.state


def run_for(guard, clock, seconds, level=VOICE, step=0.033):
    """Tick the guard for ``seconds`` of fake time; the first verdict that is
    not NOTHING, with the time it came, or (NOTHING, None)."""
    end = clock.t + seconds
    while clock.t < end:
        clock.t += step
        verdict = guard.tick(level)
        if verdict != tg.NOTHING:
            return verdict, clock.t
    return tg.NOTHING, None


# ── the guard ───────────────────────────────────────────────────────────────

def test_a_key_read_as_up_after_it_was_held_ends_the_take_as_a_release():
    clock, key = Clock(), Key(True)
    g = tg.TakeGuard(key_down=key, clock=clock)
    assert run_for(g, clock, 5.0) == (tg.NOTHING, None)     # held, speaking
    key.state = False                                       # let go; the key-up event was lost
    up_at = clock.t
    verdict, at = run_for(g, clock, 2.0)
    assert verdict == tg.KEY_UP
    assert tg.KEY_UP_S <= at - up_at <= tg.KEY_UP_S + 2 * tg.POLL_S


def test_the_fn_flag_flickering_during_a_hold_does_not_end_the_take():
    clock, key = Clock(), Key(True)
    g = tg.TakeGuard(key_down=key, clock=clock)
    for _ in range(40):                                     # 60-250 ms dips, as macOS sends
        key.state = False
        assert run_for(g, clock, 0.25)[0] == tg.NOTHING
        key.state = True
        assert run_for(g, clock, 0.3)[0] == tg.NOTHING


def test_a_reader_that_never_saw_the_key_down_never_ends_a_take():
    clock, key = Clock(), Key(False)                         # this keyboard's key cannot be seen
    g = tg.TakeGuard(key_down=key, clock=clock)
    assert run_for(g, clock, 30.0) == (tg.NOTHING, None)


def test_a_read_that_fails_is_never_taken_for_an_up_key():
    clock, key = Clock(), Key(True)
    g = tg.TakeGuard(key_down=key, clock=clock)
    run_for(g, clock, 1.0)
    reads = iter([False, None] * 200)
    g._key_down = lambda: next(reads)
    assert run_for(g, clock, 10.0) == (tg.NOTHING, None)


def test_hands_free_is_never_ended_for_the_key_being_up():
    clock, key = Clock(), Key(True)
    locked = {"on": False}
    g = tg.TakeGuard(key_down=key, hands_free=lambda: locked["on"], clock=clock)
    run_for(g, clock, 1.0)
    locked["on"] = True                                     # Space or a double tap locked it
    key.state = False
    assert run_for(g, clock, 30.0) == (tg.NOTHING, None)


def test_a_hands_free_take_that_hears_nothing_for_two_minutes_is_stopped():
    clock = Clock()
    g = tg.TakeGuard(key_down=None, hands_free=lambda: True, clock=clock)
    assert run_for(g, clock, 60.0)[0] == tg.NOTHING
    run_for(g, clock, 1.0, level=VOICE)                     # a word
    assert run_for(g, clock, tg.HANDS_FREE_SILENCE_S - 1, level=QUIET)[0] == tg.NOTHING
    assert run_for(g, clock, 2.0, level=QUIET)[0] == tg.SILENCE


def test_a_held_take_whose_key_cannot_be_read_stops_after_a_minute_of_silence():
    clock = Clock()
    g = tg.TakeGuard(key_down=lambda: None, clock=clock)
    assert run_for(g, clock, tg.UNSURE_SILENCE_S - 1, level=QUIET)[0] == tg.NOTHING
    assert run_for(g, clock, 2.0, level=QUIET)[0] == tg.SILENCE


def test_a_key_read_as_held_gets_longer_before_silence_stops_it():
    clock, key = Clock(), Key(True)
    g = tg.TakeGuard(key_down=key, clock=clock)
    assert run_for(g, clock, tg.HELD_SILENCE_S - 1, level=QUIET)[0] == tg.NOTHING
    assert g.key_verified_held
    assert run_for(g, clock, 2.0, level=QUIET)[0] == tg.SILENCE


def test_a_soft_voice_is_not_silence():
    clock = Clock()
    g = tg.TakeGuard(key_down=lambda: None, clock=clock)
    soft = 0.03                                             # an RMS of 24: a soft voice on a low mic
    assert run_for(g, clock, 600.0, level=soft) == (tg.NOTHING, None)


def test_each_verdict_comes_once():
    clock = Clock()
    g = tg.TakeGuard(key_down=lambda: None, clock=clock)
    assert run_for(g, clock, 100.0, level=QUIET)[0] == tg.SILENCE
    assert run_for(g, clock, 100.0, level=QUIET) == (tg.NOTHING, None)


# ── the Mac listener (real module, fake key reads, a process of its own) ───

@mac_only
def test_the_mac_listener_reads_the_fn_key_and_forgets_a_missed_press():
    got = isolated(MAC_RIG + """
flags = {'v': 0x800000}
keys = {}
m.physical_flags = lambda: flags['v']
m.physical_key_down = lambda code: keys.get(code, False)
l = make()
out = [l.key_is_down()]
flags['v'] = 0
out.append(l.key_is_down())
keys[105] = True                                   # an external keyboard's Fn (F13)
out.append(l.key_is_down())
keys.clear()
m.physical_flags = lambda: None
out.append(l.key_is_down())
# A press whose key-up never came: the Fn handler still thinks it is held.
l._fn_handler._pressed = True
l._on_hotkey_press()
l.release_was_missed(key_up=True)
out.append([l._fn_handler._pressed, l._recording, l._sticky, l.is_hands_free()])
print(json.dumps(out))
""")
    assert got == [True, False, True, None, [False, False, False, False]]


@mac_only
def test_the_mac_listener_reads_a_combination_and_keeps_a_held_key_held():
    got = isolated(MAC_RIG + """
flags = {'v': 0x100000 | 0x20000}                   # cmd + shift
keys = {49: True}                                  # space
m.physical_flags = lambda: flags['v']
m.physical_key_down = lambda code: keys.get(code, False)
l = make(keys=['cmd', 'shift', 'space'])
out = [l.key_is_down()]
keys[49] = False
out.append(l.key_is_down())
keys[49] = True
flags['v'] = 0x100000                              # shift let go
out.append(l.key_is_down())
l._hotkey_handler._active = True
l.release_was_missed(key_up=False)                 # the key reads as held: its key-up will come
out.append(l._hotkey_handler._active)
l.release_was_missed(key_up=True)
out.append(l._hotkey_handler._active)
print(json.dumps(out))
""")
    assert got == [True, False, False, True, False]


def test_the_windows_listener_never_claims_to_know_the_keys():
    src = (ROOT / "src" / "windows_hotkey.py").read_text(encoding="utf-8")
    body = src[src.index("    def key_is_down(self):"):src.index("    def is_hands_free(self)")]
    assert "return None" in body
    assert "def release_was_missed(self, key_up: bool = True):" in src


# ── through the pipeline ────────────────────────────────────────────────────

class Listener(H.FakeListener):
    def __init__(self, key=True, hands_free=False):
        super().__init__()
        self.key = key
        self.hands_free = hands_free
        self.missed = []
        self.resets = 0

    def key_is_down(self):
        return self.key

    def is_hands_free(self):
        return self.hands_free

    def release_was_missed(self, key_up=True):
        self.missed.append(key_up)

    def reset_state(self):
        self.resets += 1


class Levels(H.FakeAudio):
    def __init__(self, wav, level=VOICE):
        super().__init__(wav)
        self.level = level

    def get_level(self):
        return self.level


@pytest.fixture
def fast_guard(monkeypatch):
    monkeypatch.setattr(tg, "KEY_UP_S", 0.2)
    monkeypatch.setattr(tg, "POLL_S", 0.02)
    monkeypatch.setattr(tg, "UNSURE_SILENCE_S", 0.4)
    monkeypatch.setattr(tg, "HANDS_FREE_SILENCE_S", 0.4)
    monkeypatch.setattr(tg, "HELD_SILENCE_S", 0.6)


def _recording(tmp_path, listener, level=VOICE):
    """A pipeline in the middle of take 1, with this listener and level."""
    p = make_pipeline(tmp_path)
    p.audio = Levels(H.speech_wav(3.0), level)
    p.hotkey_listener = listener
    with p._processing_lock:
        p.is_recording = True
        p._processing_id = 1
        p._current_press_id = 1
    p._recording_session = 1
    p._recording_start_time = time.time() - 3.0
    return p


def _level_loop(p):
    """The real recording loop (the harness stubs it out by default)."""
    import types
    t = threading.Thread(target=types.MethodType(p.ns["_level_loop"], p), daemon=True)
    t.start()
    return t


def test_a_missed_key_up_ends_the_take_as_a_release_and_its_words_are_pasted(tmp_path, fast_guard):
    lst = Listener(key=True)
    p = _recording(tmp_path, lst)
    _level_loop(p)
    time.sleep(0.15)
    assert p.is_recording, "held: nothing happens"
    lst.key = False                                        # let go; no key-up event came
    assert wait_for(lambda: not p.is_recording, timeout=3)
    assert lst.missed == [True]
    assert wait_for(lambda: p.clipboard.pastes == ["Ok so ship it on monday."], timeout=5)
    assert any("key-up" in m and "missed" in m for m in p.logged)


def test_a_silent_runaway_take_is_stopped_and_its_words_are_kept_not_typed(tmp_path, fast_guard):
    lst = Listener(key=None)                               # the key cannot be read
    p = _recording(tmp_path, lst, level=QUIET)
    _level_loop(p)
    assert wait_for(lambda: not p.is_recording, timeout=3)
    assert wait_for(lambda: history(p), timeout=5)
    assert p.clipboard.pastes == [], "nobody is waiting for these words: nothing is typed"
    assert p.clipboard.copies == ["Ok so ship it on monday."]
    assert history(p)[0]["styled"] == "Ok so ship it on monday."
    assert wait_for(lambda: any(t.get("heading") == "Stopped listening" for t in p.overlay.toasts()),
                    timeout=3)
    [toast] = [t for t in p.overlay.toasts() if t.get("heading") == "Stopped listening"]
    assert "clipboard" in toast["body"] and "Journal" in toast["body"]
    assert lst.missed == [True]


def test_a_silent_take_with_the_key_still_held_leaves_the_key_to_come_up(tmp_path, fast_guard):
    lst = Listener(key=True)
    p = _recording(tmp_path, lst, level=QUIET)
    _level_loop(p)
    assert wait_for(lambda: not p.is_recording, timeout=3)
    assert lst.missed == [False], "the key reads as held: its own key-up will come"


def test_a_hands_free_take_left_on_in_silence_is_stopped(tmp_path, fast_guard):
    lst = Listener(key=False, hands_free=True)
    p = _recording(tmp_path, lst, level=QUIET)
    _level_loop(p)
    assert wait_for(lambda: not p.is_recording, timeout=3)
    assert wait_for(lambda: history(p), timeout=5)
    assert p.clipboard.pastes == []


def test_a_take_stopped_for_silence_with_nothing_said_does_not_blame_the_mic(tmp_path, fast_guard):
    lst = Listener(key=None)
    p = _recording(tmp_path, lst, level=QUIET)
    p.audio = Levels(H.silence_wav(3.0), QUIET)
    _level_loop(p)
    assert wait_for(lambda: not p.is_recording, timeout=3)
    assert wait_for(lambda: p.page.statuses and p.page.statuses[-1] != "processing", timeout=5)
    time.sleep(0.2)
    headings = [t.get("heading") for t in p.overlay.toasts()]
    assert "We couldn't hear you" not in headings
    assert history(p) == []


def test_the_guard_ends_only_its_own_take(tmp_path, fast_guard):
    lst = Listener(key=True)
    p = _recording(tmp_path, lst)
    _level_loop(p)
    time.sleep(0.1)
    with p._processing_lock:                               # a newer take has begun meanwhile
        p._current_press_id = 2
        p._processing_id = 2
        p._recording_session = 2
    lst.key = False
    time.sleep(0.5)
    assert p.is_recording and lst.missed == []


def test_a_paused_take_is_not_stopped_for_silence(tmp_path, fast_guard):
    lst = Listener(key=None, hands_free=True)
    p = _recording(tmp_path, lst, level=0.0)
    p._is_paused = True                                    # the recorder gives level 0 while paused
    _level_loop(p)
    time.sleep(1.0)
    assert p.is_recording
    with p._processing_lock:
        p.is_recording = False
