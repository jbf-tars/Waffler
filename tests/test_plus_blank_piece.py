"""One piece of a long part comes back blank through Waffler Plus.

With Plus a meeting goes in parts of up to twelve minutes, and the service
cuts each into chunks of its own. A chunk the provider answered with nothing
was simply left out, the app looked only at whether the whole part was blank,
and twenty seconds of someone talking were missing with nothing to say so.
Now a piece with clear voice in it and no words over it is asked for once
more by itself; still nothing, and its place is marked, with "Try again".
"""
import pytest

from meetings import recorder
from meetings import transcribe as mt
from meetings.paths import audio_dir
from meetings.store import Store
from test_plus_meetings import _no_keys, _speech, plus as plus_and_keys  # noqa: F401 - the fixture


@pytest.fixture
def plus(plus_and_keys, monkeypatch):  # noqa: F811
    """Plus, and nothing else to use: a second ask goes to Plus."""
    _no_keys(monkeypatch)
    return plus_and_keys


def _meeting(store, **sides):
    note = store.create_note(template_id="general")
    for source, pieces in sides.items():
        for at, audio in pieces:
            recorder._save(audio_dir(note["id"]) / f"{recorder.chunk_name(1, at, source)}.wait.flac", audio)
    return note["id"]


def _lines(store, note_id):
    return [(s["source"], s["text"]) for s in store.get_note(note_id, with_segments=True)["segments"]]


def _says(*spans):
    return [{"start_s": a, "end_s": b, "text": t} for a, b, t in spans]


THREE = [(0.0, 20.0), (20.0, 20.0), (40.0, 20.0)]


def _three():
    return [(at, _speech(n)) for at, n in THREE]


def test_a_blank_piece_is_asked_for_once_more_and_its_words_go_in_their_place(plus):
    store = Store()
    plus.hear = lambda seconds, n: _says((1, 19, "The start."), (42, 59, "The end.")) if n == 1 \
        else _says((1, 19, "The middle."))
    nid = _meeting(store, mic=_three())
    recorder.finish_waiting(store, nid)
    assert [round(t["seconds"]) for t in plus.transcriptions][1:] == [20], "only the blank piece, once"
    segs = store.get_note(nid, with_segments=True)["segments"]
    assert [s["text"] for s in segs] == ["The start.", "The middle.", "The end."]
    assert 20 <= segs[1]["start_s"] <= 22 and segs[1]["end_s"] <= 40
    assert not recorder.waiting_files(nid) and not store.get_note(nid)["error"]


def test_a_piece_blank_twice_is_marked_and_try_again_sends_just_it(plus):
    store = Store()
    plus.hear = lambda seconds, n: _says((1, 19, "The start."), (42, 59, "The end.")) if n == 1 else []
    nid = _meeting(store, mic=_three())
    recorder.finish_waiting(store, nid)
    assert len(plus.transcriptions) == 2, "one more ask, not two: each is paid for"
    assert [t for _, t in _lines(store, nid)] == ["The start.", "0:20 to 0:40 couldn't be transcribed.", "The end."]
    assert store.get_note(nid)["error"] == recorder.PART_SET_ASIDE
    assert not recorder.waiting_files(nid)
    plus.hear = lambda seconds, n: _says((1, 19, "The middle."))
    assert recorder.retry_aside(store, nid) == 1
    recorder.finish_waiting(store, nid)
    assert round(plus.transcriptions[-1]["seconds"]) == 20
    assert [t for _, t in _lines(store, nid)] == ["The start.", "The middle.", "The end."]


def test_two_blank_pieces_are_asked_for_one_by_one(plus):
    """Together, the words of one would hide that the other is still blank."""
    store = Store()
    plus.hear = lambda seconds, n: {1: _says((1, 19, "The start.")), 2: _says((1, 19, "The middle."))}.get(n, [])
    nid = _meeting(store, mic=_three())
    recorder.finish_waiting(store, nid)
    assert len(plus.transcriptions) == 3
    assert [t for _, t in _lines(store, nid)] == ["The start.", "The middle.", "0:40 to 1:00 couldn't be transcribed."]


def test_faint_voice_with_no_words_is_left_alone(plus, monkeypatch):
    """Pieces of real meetings that hold nothing had up to 3.4 s of voice."""
    store = Store()
    monkeypatch.setattr(mt, "speech_seconds", lambda audio: 3.4)
    plus.hear = lambda seconds, n: _says((1, 19, "The start."), (42, 59, "The end."))
    nid = _meeting(store, mic=_three())
    recorder.finish_waiting(store, nid)
    assert len(plus.transcriptions) == 1 and len(_lines(store, nid)) == 2
    assert not recorder.waiting_files(nid) and not store.get_note(nid)["error"]


def test_only_the_blank_side_of_a_call_goes_again_and_an_echo_in_it_is_dropped(plus):
    store = Store()
    said = "We should ship the new version on Friday morning."

    def hear(seconds, n):
        if n == 1:                                  # the microphone: its second piece is blank
            return _says((1, 19, "Hello there everyone."))
        if n == 2:                                  # the computer's sound
            return _says((1, 19, "Good morning to you."), (21, 39, said))
        return _says((1, 19, said))                 # the microphone's piece only heard the speakers
    plus.hear = hear
    two = [(0.0, _speech(20.0)), (20.0, _speech(20.0))]
    nid = _meeting(store, mic=two, system=two)
    recorder.finish_waiting(store, nid)
    assert [round(t["seconds"]) for t in plus.transcriptions][2:] == [20]
    assert [t for _, t in _lines(store, nid)].count(said) == 1, "said once, written once"
    assert not recorder.waiting_files(nid)


def test_the_service_failing_on_the_second_ask_leaves_the_piece_waiting(plus):
    store = Store()

    def hear(seconds, n):
        if n == 1:
            return _says((1, 19, "The start."), (42, 59, "The end."))
        raise AssertionError("not reached")
    plus.hear = hear
    nid = _meeting(store, mic=_three())
    real, calls = mt._transcribe_plus, []

    def down(*a, **k):
        calls.append(1)
        if len(calls) > 1:
            raise mt.TranscribeError("Couldn't reach Waffler Plus.", "plus")
        return real(*a, **k)
    mt._transcribe_plus = down
    try:
        with pytest.raises(mt.TranscribeError):
            recorder.finish_waiting(store, nid)
    finally:
        mt._transcribe_plus = real
    assert len(recorder.waiting_files(nid)) == 1, "kept, to go again"
    assert [t for _, t in _lines(store, nid)] == ["The start.", "The end."]


def test_transcribe_again_with_a_piece_still_blank_keeps_saying_so(plus):
    store = Store()
    plus.hear = lambda seconds, n: _says((1, 19, "The start."), (42, 59, "The end.")) if seconds > 30 else []
    nid = _meeting(store, mic=_three())
    recorder.finish_waiting(store, nid)
    recorder.retranscribe(store, nid)
    assert [t for _, t in _lines(store, nid)] == ["The start.", "0:20 to 0:40 couldn't be transcribed.", "The end."]
    assert store.get_note(nid)["error"] == recorder.PART_SET_ASIDE, "the button that sends it again stays"


def test_with_a_key_there_the_second_ask_goes_to_it_and_costs_no_plus(plus_and_keys, monkeypatch):  # noqa: F811
    store = Store()
    plus_and_keys.hear = lambda seconds, n: _says((1, 19, "The start."), (42, 59, "The end."))
    monkeypatch.setattr(mt, "_call_openai_compatible",
                        lambda *a, **k: [{"start": 1.0, "end": 19.0, "text": "The middle."}])
    nid = _meeting(store, mic=_three())
    recorder.finish_waiting(store, nid)
    assert len(plus_and_keys.transcriptions) == 1
    assert [t for _, t in _lines(store, nid)] == ["The start.", "The middle.", "The end."]


# ── one side of a call blank, the other not ──────────────────────────────────

def test_a_blank_microphone_does_not_take_the_other_side_with_it(plus):
    """Someone who only listened: a cough and a chair, and all of the call lost."""
    store = Store()
    plus.hear = lambda seconds, n: [] if seconds < 25 else _says((1, 59, "Everything they said."))
    nid = _meeting(store, mic=[(0.0, _speech(5.0))], system=_three())
    recorder.finish_waiting(store, nid)
    assert ("system", "Everything they said.") in _lines(store, nid)
    assert [s for s, t in _lines(store, nid) if "couldn't be transcribed" in t] == ["mic"], "only its own side"
    assert not recorder.waiting_files(nid)
    assert store.get_note(nid)["error"] == recorder.PART_SET_ASIDE


def test_a_blank_side_of_faint_pieces_is_nothing_said(plus, monkeypatch):
    """A long listener's microphone adds up to seconds of voice, a breath at a time."""
    store = Store()
    real = mt.speech_seconds
    monkeypatch.setattr(mt, "speech_seconds", lambda a: 0.6 * len(a) / 16000 / 5 if len(a) < 16 * 16000 else real(a))
    plus.hear = lambda seconds, n: [] if seconds < 25 else _says((1, 59, "Everything they said."))
    nid = _meeting(store, mic=[(at, _speech(5.0)) for at, _ in THREE], system=_three())
    recorder.finish_waiting(store, nid)
    assert _lines(store, nid) == [("system", "Everything they said.")]
    assert not recorder.waiting_files(nid) and not store.get_note(nid)["error"]


def test_both_sides_blank_is_still_the_whole_meeting_waiting(plus):
    store = Store()
    plus.hear = lambda seconds, n: []
    nid = _meeting(store, mic=_three(), system=_three())
    with pytest.raises(mt.TranscribeError):
        recorder.finish_waiting(store, nid)
    assert len(recorder.waiting_files(nid)) == 6 and not _lines(store, nid)


# ── the service cuts elsewhere than the app does ─────────────────────────────

def test_a_neighbour_s_line_spilling_in_does_not_hide_a_blank_piece(plus):
    """The service's chunks are not the app's pieces: the words of the one
    before run a few seconds into the blank one."""
    store = Store()
    plus.hear = lambda seconds, n: _says((1, 24, "The start, and a little more."), (42, 59, "The end.")) if n == 1 \
        else _says((0.5, 3, "And a little more."), (6, 19, "The middle."))
    nid = _meeting(store, mic=_three())
    recorder.finish_waiting(store, nid)
    assert len(plus.transcriptions) == 2
    assert [t for _, t in _lines(store, nid)] == ["The start, and a little more.", "The middle.", "The end."], \
        "what was already written down is not written twice"


def test_one_line_over_two_pieces_covers_them_both(plus):
    store = Store()
    plus.hear = lambda seconds, n: _says((1, 39, "A long sentence said without a breath."), (41, 59, "The end."))
    nid = _meeting(store, mic=_three())
    recorder.finish_waiting(store, nid)
    assert len(plus.transcriptions) == 1
