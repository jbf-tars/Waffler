"""The voice measurement (src/meetings/voices.py) judges a line against its
own background: a quiet call side is measured like a loud one, and the noise
between words of a noisy call is not measured as the voice (the accuracy
benchmark, 8 Dec 2026: a fixed -55 dBFS floor left 40 in 100 of a quiet
call's words with no speaker, and split one person in two on office
noise)."""
import numpy as np

from src.meetings import voices as V
from tests import _synth_voices as SV

RATE = V.RATE


def _phrases(sp, seed, parts=4, part_s=1.2, gap_s=0.8):
    """A line of `parts` phrases with silent gaps between them."""
    out = []
    for i in range(parts):
        out += [SV.say(sp, part_s, seed=seed * 10 + i), np.zeros(int(gap_s * RATE), dtype=np.float32)]
    return np.concatenate(out)


def _pink(n, seed):
    rng = np.random.default_rng(seed)
    spec = np.fft.rfft(rng.normal(0, 1, n))
    spec /= np.sqrt(np.maximum(np.fft.rfftfreq(n, 1 / RATE), 20.0))
    x = np.fft.irfft(spec, n)
    return (x / np.std(x)).astype(np.float32)


def _office(audio, snr_db, seed=0):
    """A steady background under the whole line, `snr_db` below its speech."""
    speech = audio[np.abs(audio) > 0]
    rms = float(np.sqrt(np.mean(speech ** 2)))
    return (audio + _pink(len(audio), seed) * rms / 10 ** (snr_db / 20)).astype(np.float32)


def test_a_quiet_line_is_measured_and_sounds_like_the_same_voice():
    e = V.SpectralEmbedder()
    sp = SV.speaker(3)
    normal = SV.say(sp, 3.0, seed=5)
    loud_print = e.embed(normal)
    for gain_db in (-12, -20, -26):           # about -39, -47 and -53 dBFS: a quiet call side
        quiet = (normal * 10 ** (gain_db / 20)).astype(np.float32)
        p = e.embed(quiet)
        assert p is not None, gain_db
        assert float(p @ loud_print) > 0.95, gain_db


def test_the_background_between_phrases_is_not_measured_as_the_voice():
    """A line with pauses on a call with a steady background: the frames of
    the pauses are left out, most of the speech is kept."""
    for seed in (3, 5, 11):
        clean = _phrases(SV.speaker(seed), 1)
        speech = np.abs(clean) > 0
        _, loud = V.log_mel(_office(clean, 22))
        n = len(loud)
        pause = np.array([not speech[i * V.HOP:i * V.HOP + V.FRAME].any() for i in range(n)])
        talk = np.array([speech[i * V.HOP:i * V.HOP + V.FRAME].mean() > 0.9 for i in range(n)])
        keep = V.voiced(loud)
        assert keep[pause].mean() < 0.05, seed
        assert keep[talk].mean() > 0.5, seed


def test_one_voice_with_long_pauses_or_none_sounds_as_alike_on_a_noisy_call_as_on_a_clean_one():
    """The background between phrases no longer pulls a line with long pauses
    away from the same voice talking without a break."""
    e = V.SpectralEmbedder()
    for seed in (3, 5, 11):
        sp = SV.speaker(seed)
        gappy, full = _phrases(sp, 1, parts=3, part_s=1.0, gap_s=1.5), SV.say(sp, 4.0, seed=7)
        clean = float(e.embed(gappy) @ e.embed(full))
        noisy = float(e.embed(_office(gappy, 22, seed=1)) @ e.embed(_office(full, 22, seed=2)))
        assert noisy > clean - 0.06, seed


def test_silence_and_a_recording_floor_are_still_no_voice():
    e = V.SpectralEmbedder()
    rng = np.random.default_rng(0)
    assert e.embed(np.zeros(3 * RATE, dtype=np.float32)) is None
    assert e.embed(rng.normal(0, 10 ** (-96 / 20), 3 * RATE).astype(np.float32)) is None
    speech = SV.say(SV.speaker(3), 0.5, seed=1)                 # too little speech, however loud
    assert e.embed(np.concatenate([speech, np.zeros(2 * RATE, dtype=np.float32)])) is None


def test_voiced_frames_are_judged_against_the_line_itself():
    quiet = np.concatenate([np.full(50, -120.0), np.full(50, -45.0)])     # quiet speech between silence
    assert V.voiced(quiet)[50:].all() and not V.voiced(quiet)[:50].any()
    noisy = np.concatenate([np.full(50, -44.0), np.full(50, -20.0)])      # a background 24 dB down
    assert V.voiced(noisy)[50:].all() and not V.voiced(noisy)[:50].any()
    assert not V.voiced(np.full(100, -95.0)).any()                        # a recording's own floor


def test_a_line_whose_loudness_hardly_varies_keeps_its_quieter_frames():
    """Speech from end to end, or speech barely above a loud background:
    there is no separate background to leave out."""
    flat = np.linspace(-41.0, -36.0, 200)
    assert V.voiced(flat).mean() > 0.85


def test_a_trained_model_also_hears_a_quiet_line():
    class Session:
        def get_inputs(self):
            return [type("I", (), {"name": "feats"})()]

        def run(self, _, feeds):
            return [np.ones((1, 4)) * feeds["feats"].shape[1]]
    quiet = (SV.say(SV.speaker(3), 3.0, seed=5) * 10 ** (-26 / 20)).astype(np.float32)
    assert V.OnnxEmbedder(Session()).embed(quiet) is not None


def test_one_voices_louder_and_quieter_lines_on_a_noisy_call_sound_alike():
    """Over a steady background a louder line stands further above it than
    a quieter one of the same person; both must still be measured on the
    same kind of frames, or one person becomes two (round one's synthetic
    sets: one voice's louder lines made a speaker of their own)."""
    e = V.SpectralEmbedder()
    for seed in (3, 5, 11, 7):
        sp = SV.speaker(seed)
        a, b = SV.say(sp, 4.0, seed=1), SV.say(sp, 4.0, seed=2)
        rms = float(np.sqrt(np.mean(a[np.abs(a) > 0] ** 2)))
        bg = rms / 10 ** (12 / 20)                                # 12 dB under the quieter lines
        quiet = e.embed((a + _pink(len(a), 1) * bg).astype(np.float32))
        quiet2 = e.embed((b + _pink(len(b), 3) * bg).astype(np.float32))
        louder = e.embed((b * 10 ** (6 / 20) + _pink(len(b), 2) * bg).astype(np.float32))
        assert float(quiet @ louder) > float(quiet @ quiet2) - 0.06, seed
