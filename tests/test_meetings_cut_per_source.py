"""Each source of a meeting is cut at a pause of its own.

Found by the trust audit (round one counted it, round two fixed it): both
sources were cut at the same moment, the quietest of the two together. When
"Me" and "Them" had no pause in common there (two people never pause on
cue, and a device clock a little fast moves one's pauses over the other's),
the cut went through a word of one of them: half of it ended one chunk and
half began the next, and the word was written down twice (or lost, when one
half was too short to be heard). In the 3-hour soak, 105 of Me's 10,803
seconds were heard twice. Now the shared moment is kept for a source that
is quiet there, and a source speaking there is cut at its own nearest gap
between words, within SPLIT_S. Every sample is still in exactly one chunk
of its source, and the two sources' chunks still go together (echo, voices,
Waffler Plus parts).
"""
import numpy as np
import soundfile as sf

from _meeting_fakes import ME_HZ, THEM_HZ, StepClock, ToneSide, isolate, run_stepped, seconds_heard, speech, \
    tone_backend, tone_stream, wait_for
from meetings import audioproc
from meetings import recorder as rec
from meetings.paths import audio_dir
from meetings.recorder import chunk_name
from meetings.service import Service
from meetings.store import Store

RATE = 16000


def _meeting(monkeypatch, sides, seconds: float):
    """A meeting of `seconds` with these ToneSides, written down by the tone
    reader, the recorder ticked by the test on a clock of its own (no real
    timer or scheduling in it: the same on every machine). Returns (store,
    note)."""
    isolate(monkeypatch)
    clock = sides[0].clock
    monkeypatch.setattr(rec, "time", clock)
    monkeypatch.setattr(rec, "_TICK_S", 3600.0)          # its own loop never ticks: the test does
    store = Store()
    store.set_settings({"auto_enhance": False, "split_call_voices": False})
    svc = Service(store=store, source_factory=lambda s: list(sides), transcribe_backend=tone_backend)
    note = svc.start_recording()
    run_stepped(svc.recorder, clock, seconds)
    svc.stop_recording()
    assert wait_for(lambda: store.get_note(note["id"])["status"] == "ready", timeout=60)
    return store, note


def _check_sides(lines, seconds, sides=(("me", 0.0), ("them", 0.0))):
    problems = []
    for side, phase in sides:
        heard = seconds_heard(lines, side, phase)
        twice = sorted(j for j, at in heard.items() if len(at) > 1)
        missing = [j for j in range(1, int(seconds) - 3) if j not in heard]
        if twice:
            problems.append(f"{side}: {len(twice)} seconds heard twice ({twice[:6]})")
        if missing:
            problems.append(f"{side}: {len(missing)} seconds missing ({missing[:6]})")
    return problems


def test_two_sources_with_no_pause_in_common_double_and_lose_no_word(monkeypatch):
    clock = StepClock()
    me = ToneSide("mic", clock, ME_HZ)
    them = ToneSide("system", clock, THEM_HZ, phase_s=0.5)        # Them's pauses never fall in Me's
    store, note = _meeting(monkeypatch, [me, them], 600.0)
    problems = _check_sides(store.segments(note["id"]), 600.0, (("me", 0.0), ("them", 0.5)))
    assert not problems, "; ".join(problems)


def test_each_source_keeps_every_sample_once_in_order(monkeypatch):
    """The chunks of each source, laid end to end, are exactly what it
    gave: none missing between two chunks, none in two."""
    clock = StepClock()
    me = ToneSide("mic", clock, ME_HZ)
    them = ToneSide("system", clock, THEM_HZ, phase_s=0.5)
    store, note = _meeting(monkeypatch, [me, them], 300.0)
    for name, side in (("mic", me), ("system", them)):
        files = sorted((f for f in audio_dir(note["id"]).glob(f"s01_*_{name}.flac")),
                       key=lambda f: int(f.name.split("_")[1]))
        assert len(files) >= 8
        at = None
        parts = []
        for f in files:
            start = int(f.name.split("_")[1]) / 1000
            a, _ = sf.read(str(f), dtype="float32")
            if at is not None:
                assert abs(start - at) < 0.002, f"{name}: a gap or an overlap at {start:.3f} s (expected {at:.3f})"
            at = start + len(a) / RATE
            parts.append(a)
        got = np.concatenate(parts)
        given = np.concatenate(side.given)
        # The source that opened a moment later begins with silence for that
        # moment; the one that ended sooner, with silence to the end.
        lead = int(np.argmax(np.abs(got) > 1e-3)) - int(np.argmax(np.abs(given) > 1e-3))
        assert 0 <= lead < RATE, f"{name}: what it gave begins {lead} samples in"
        assert len(got) - lead >= len(given), f"{name}: {len(given) - (len(got) - lead)} samples it gave are missing"
        assert np.max(np.abs(got[lead:lead + len(given)] - given)) < 2e-3, \
            f"{name}: what was saved is not what it gave"
        assert not np.any(np.abs(got[lead + len(given):]) > 1e-3), f"{name}: more was saved than it gave"


def test_one_source_is_cut_as_before():
    """With one source the quietest moment is its own: nothing changes."""
    a = speech(30.0)
    n = audioproc.quiet_cut(a[:int(28 * RATE)], 15.0, 28.0)
    assert rec._own_pause(a, n, n - 2 * RATE, n + 2 * RATE) == n


def test_a_source_speaking_at_the_shared_cut_is_cut_in_its_own_gap():
    a = tone_stream(0, 30 * RATE, ME_HZ)                 # tone 0.00-0.65 of each second, quiet after
    at = int(20.3 * RATE)                                # in the middle of second 20's tone
    cut = rec._own_pause(a, at, at - 2 * RATE, at + 2 * RATE)
    within = (cut / RATE) % 1.0
    assert 0.66 <= within <= 0.99, f"cut {cut / RATE:.3f} s is not in a pause"
    assert abs(cut - at) < 1.0 * RATE, "the nearest pause"


def test_the_two_sources_of_a_chunk_still_go_together(tmp_path):
    """Waiting chunks are written down a chunk at a time with both of its
    sources together (echo, voices): a source cut at its own pause starts a
    little earlier or later, and is still part of the same chunk."""
    files = [tmp_path / (chunk_name(1, s, src) + ".wait.flac")
             for s, src in ((0.0, "mic"), (0.0, "system"), (21.4, "mic"), (19.9, "system"),
                            (44.0, "mic"), (45.1, "system"))]
    parts = rec._parts(files, 0)
    assert [sorted(p[2]) for p in parts] == [["mic", "system"]] * 3
    assert [p[1] for p in parts] == [0.0, 19.9, 44.0]
    assert all(len(chunks) == 1 for p in parts for chunks in p[2].values())


def test_a_refused_chunk_names_its_own_stretch(monkeypatch):
    """The line for a chunk set aside says the stretch of that chunk, not up
    to where the other source's next chunk begins."""
    isolate(monkeypatch)
    store = Store()
    note = store.create_note()
    folder = audio_dir(note["id"])
    for start, src, secs in ((0.0, "mic", 30.0), (1.5, "system", 27.0)):
        (folder / (chunk_name(1, start, src) + ".wait.flac")).write_bytes(audioproc.to_flac(speech(secs)))
    mic = folder / (chunk_name(1, 0.0, "mic") + ".wait.flac")
    assert rec._set_aside(store, note["id"], [(0.0, mic)], plain=True)
    texts = [s["text"] for s in store.segments(note["id"])]
    assert texts == ["0:00 to 0:30 couldn't be transcribed."], texts


def test_transcribe_again_still_drops_the_echo_of_a_chunk_cut_at_its_own_pause(monkeypatch):
    """The microphone heard the speakers: its copy of the other side's words
    is dropped when the meeting is written down again, as it is live, even
    though the two sources' chunks begin at slightly different moments."""
    isolate(monkeypatch)
    store = Store()
    store.set_settings({"auto_enhance": False})
    note = store.create_note()
    folder = audio_dir(note["id"])
    for start, src in ((0.0, "mic"), (1.2, "system")):
        (folder / (chunk_name(1, start, src) + ".flac")).write_bytes(audioproc.to_flac(speech(20.0)))

    def same_words(audio, provider, model, language):
        return [{"start": 1.0, "end": 6.0, "text": "We ship the beta to the first ten customers on Friday."}]
    rec.retranscribe(store, note["id"], backend=same_words)
    sources = [s["source"] for s in store.segments(note["id"])]
    assert sources == ["system"], f"the microphone's echo is dropped: {sources}"


def test_a_chunks_two_sources_stay_in_one_part_at_a_plus_part_boundary(tmp_path):
    """With Waffler Plus a meeting goes in parts of twelve minutes. A source
    cut at a pause of its own begins up to SPLIT_S after the other: its part
    of the chunk at a part's edge must not fall into the next part, or the
    microphone's echo of it is no longer checked against it."""
    files = []
    t = 0.0
    while t < 760.0:                                   # one chunk at 690 s: its other half at 693 s
        files.append(tmp_path / (chunk_name(1, t, "mic") + ".wait.flac"))
        files.append(tmp_path / (chunk_name(1, t + 3.0, "system") + ".wait.flac"))
        t += 23.0
    parts = rec._parts(files, 720.0)
    assert len(parts) == 2
    for _, _, sources in parts:
        mic = sorted(round(s, 1) for s, _ in sources.get("mic", []))
        system = sorted(round(s - 3.0, 1) for s, _ in sources.get("system", []))
        assert mic == system, f"a chunk's two sources went to different parts: {mic[-2:]} / {system[-2:]}"
