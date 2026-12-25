"""A conversation in a loud, steady room (a train, a car) is never taken for
silence in a meeting (25 Dec 2026). The server had the same fault; its cases
are in the hosted service's tests/test_noisy_room.py."""
import numpy as np

from meetings import audioproc, recorder, transcribe as T

RATE = audioproc.RATE
REAL = "Probably just don't say it at all, there's no need."


def noise(seconds, dbfs, seed=1):
    a = np.random.default_rng(seed).standard_normal(int(seconds * RATE))
    return (a / a.std() * 10 ** (dbfs / 20)).astype(np.float32)


def talk(seconds, dbfs):
    t = np.arange(int(seconds * RATE)) / RATE
    a = np.sign(np.sin(2 * np.pi * 140 * t)) * (0.6 + 0.4 * np.sin(2 * np.pi * 4 * t))
    return (a / np.sqrt((a ** 2).mean()) * 10 ** (dbfs / 20)).astype(np.float32)


def train(voice_dbfs=-33, room_dbfs=-33):
    a = noise(30, room_dbfs)
    a[10 * RATE:15 * RATE] += talk(5, voice_dbfs)
    return a


def seg(text, start, end, no_speech=0.1, logprob=-0.4):
    return {"text": text, "start": start, "end": end, "no_speech_prob": no_speech, "avg_logprob": logprob}


def test_talk_under_a_trains_noise_is_sent_and_kept():
    audio = train()
    assert audioproc.voiced_seconds(audio) < 0.3 and not audioproc.can_judge(audio)   # the old rule sent nothing
    calls = []
    out = T.transcribe(audio, {"transcribe_provider": "groq"},
                       backend=lambda *a: calls.append(1) or [seg(REAL, 10.0, 15.0)])
    assert calls and [s["text"] for s in out] == [REAL]


def test_one_bang_does_not_cut_the_rest_of_a_loud_room_away():
    audio = train()
    audio[:RATE // 2] += talk(0.5, -3)
    assert not audioproc.can_judge(audio)
    sent = []
    T.transcribe(audio, {"transcribe_provider": "groq"},
                 backend=lambda a, *rest: sent.append(len(a) / RATE) or [seg(REAL, 10.0, 15.0)])
    assert sent and sent[0] > 29, sent


def test_in_a_loud_room_the_models_doubt_and_loops_still_go():
    loop = " ".join(["Y Llywodraeth"] * 12)
    raw = [seg(REAL, 10, 15), seg("The", 20, 22, no_speech=0.9), seg("Thank you.", 23, 24, no_speech=0.7),
           seg(loop, 25, 29)]
    assert [s["text"] for s in T.clean_segments(raw, train())] == [REAL]


def test_a_quiet_room_and_a_voice_clear_of_the_noise_are_still_judged():
    for audio in (np.zeros(30 * RATE, np.float32), noise(30, -60), train(voice_dbfs=-10, room_dbfs=-45)):
        assert audioproc.can_judge(audio)
    assert T.transcribe(noise(30, -60), {}, backend=lambda *a: 1 / 0) == []


def test_loud_room_audio_waiting_for_later_is_kept_on_disk(tmp_path, monkeypatch):
    monkeypatch.setattr(recorder, "audio_dir", lambda note_id: tmp_path)
    files, unsaved = recorder.save_chunks("n1", 1, 0.0, {"mic": train(), "system": np.zeros(30 * RATE, np.float32)})
    assert list(files) == ["mic"] and unsaved == {}
    assert len(list(tmp_path.glob("*.wait.flac"))) == 1
