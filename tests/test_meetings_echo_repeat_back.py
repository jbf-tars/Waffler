"""Saying back what the other side said is not an echo.

Found by the trust audit (round two, a second look at what could mislabel a
meeting): without headphones the microphone also hears the speakers, so a
microphone line made mostly of the other side's words, close to theirs in
time, is dropped as their echo (drop_echo). "Close" was three seconds either
way, and that also caught the person confirming by saying it back:

    Them  0:10-0:12  "So we move the launch to the twenty eighth?"
    Me    0:13-0:15  "Yes, we move the launch to the twenty eighth."

Me's line was dropped, so the transcript and the notes lost the person's own
yes. An echo is heard while the other side is being played, at the same
time as their line; a reply comes after it. Now a line is dropped for its
shared words only when the other side's lines cover most of its own time;
an echo still goes, live and when a meeting is written down again.
"""
import numpy as np

from _meeting_fakes import isolate, speech
from meetings import audioproc
from meetings import recorder as rec
from meetings.paths import audio_dir
from meetings.recorder import chunk_name, drop_echo
from meetings.store import Store

RATE = 16000
THEM = {"start_s": 10.0, "end_s": 12.5, "text": "So we move the launch to the twenty eighth?", "source": "system"}


def test_saying_it_back_after_them_is_kept():
    me = [{"start_s": 13.0, "end_s": 15.5, "text": "Yes, we move the launch to the twenty eighth.", "source": "mic"}]
    assert drop_echo(me, [THEM]) == me


def test_saying_it_back_is_kept_when_the_audio_is_there_too():
    """Live, the other side's audio comes too: silent while Me answered."""
    me = [{"start_s": 13.0, "end_s": 15.5, "text": "Yes, we move the launch to the twenty eighth.", "source": "mic"}]
    system = np.zeros(20 * RATE, dtype=np.float32)
    system[int(10.0 * RATE):int(12.5 * RATE)] = speech(2.5)
    assert drop_echo(me, [THEM], system, 0.0) == me


def test_an_echo_at_the_same_time_is_still_dropped():
    me = [{"start_s": 10.3, "end_s": 12.8, "text": "So we move the launch to the twenty eighth?", "source": "mic"}]
    assert drop_echo(me, [THEM]) == []


def test_an_echo_split_into_other_lines_is_still_dropped():
    """The microphone's faint copy may be cut into lines elsewhere than the
    other side's: still their time, still their words."""
    them = [{"start_s": 10.0, "end_s": 11.4, "text": "So we move the launch", "source": "system"},
            {"start_s": 11.6, "end_s": 12.5, "text": "to the twenty eighth?", "source": "system"}]
    me = [{"start_s": 10.5, "end_s": 12.9, "text": "we move the launch to the twenty eighth", "source": "mic"}]
    assert drop_echo(me, them) == []


def test_written_down_again_the_reply_stays_and_the_echo_goes(monkeypatch):
    isolate(monkeypatch)
    store = Store()
    store.set_settings({"auto_enhance": False})
    note = store.create_note()
    folder = audio_dir(note["id"])
    for src in ("mic", "system"):
        (folder / (chunk_name(1, 0.0, src) + ".flac")).write_bytes(audioproc.to_flac(speech(20.0)))

    def backend(audio, provider, model, language):
        # Both sources hear the question (the microphone as an echo); only
        # the microphone hears the reply.
        out = [{"start": 10.0, "end": 12.5, "text": "So we move the launch to the twenty eighth?"}]
        if backend.mic_next:
            out.append({"start": 13.0, "end": 15.5, "text": "Yes, we move the launch to the twenty eighth."})
        backend.mic_next = not backend.mic_next
        return out
    backend.mic_next = True                                  # files are read mic first, then system
    rec.retranscribe(store, note["id"], backend=backend)
    lines = [(s["source"], s["text"]) for s in store.segments(note["id"])]
    assert lines == [("system", "So we move the launch to the twenty eighth?"),
                     ("mic", "Yes, we move the launch to the twenty eighth.")], lines
