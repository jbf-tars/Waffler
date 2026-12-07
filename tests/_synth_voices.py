"""Deterministic synthetic speakers for tests: numpy only, no recordings,
no downloads.

A speaker is a handful of numbers (`Speaker`): speaking pitch and how much
it moves, the length of the voice's "tube" (all resonances scale with it,
as between a child, a woman and a man), a personal shift of each vowel's
resonances (an accent of sorts), how bright or breathy the voice is, how
fast it talks. An utterance is a run of vowel-like sounds and short noisy
consonants, made by adding the voice's harmonics, each as loud as the
vowel's resonances allow at its frequency (frame by frame, 10 ms), plus a
little breath noise shaped the same way. It sounds nothing like a person;
it is something a voiceprint can tell apart the way it tells people apart,
reproducibly from a seed.

`look_alike(sp, amount)` makes a second speaker close to the first;
`phone(audio)` and `noisy(audio, snr_db, seed)` put a voice through a call.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace

import numpy as np

RATE = 16000
HOP = 160

# F1, F2, F3, F4 (Hz) of a few vowels for a mid-sized voice
VOWELS = np.array([
    [730, 1090, 2440, 3400], [270, 2290, 3010, 3700], [530, 1840, 2480, 3500], [570, 840, 2410, 3300],
    [300, 870, 2240, 3300], [660, 1720, 2410, 3400], [490, 1350, 1690, 3200], [440, 1020, 2240, 3300],
], dtype=np.float64)
BANDS = np.array([90.0, 110.0, 170.0, 250.0])


@dataclass(frozen=True)
class Speaker:
    f0: float = 120.0             # Hz
    f0_range: float = 0.12        # how much the pitch moves (fraction)
    tract: float = 1.0            # resonances x this
    accent: tuple = field(default_factory=lambda: tuple([0.0] * 32))   # per vowel and resonance, fraction
    tilt: float = -10.0           # dB per octave above 500 Hz
    breath: float = 0.03          # noise against harmonics
    rate: float = 9.0             # sounds a second
    jitter: float = 0.01


def speaker(seed: int, kind: str = "any") -> Speaker:
    """A voice from a seed. kind "low" (deeper, longer tube), "high", or any."""
    rng = np.random.default_rng(seed)
    if kind == "any":
        kind = "low" if rng.random() < 0.5 else "high"
    if kind == "low":
        f0, tract = rng.uniform(85, 150), rng.uniform(0.86, 1.0)
    else:
        f0, tract = rng.uniform(165, 260), rng.uniform(1.06, 1.22)
    return Speaker(f0=float(f0), f0_range=float(rng.uniform(0.06, 0.2)), tract=float(tract),
                   accent=tuple(float(x) for x in rng.normal(0, 0.06, 32)),
                   tilt=float(rng.uniform(-14, -7)), breath=float(rng.uniform(0.01, 0.08)),
                   rate=float(rng.uniform(7, 11)), jitter=float(rng.uniform(0.005, 0.02)))


def look_alike(sp: Speaker, amount: float = 0.3, seed: int = 0) -> Speaker:
    """Another person who sounds like `sp`: every number moved by a share
    (`amount`) of how much voices usually differ."""
    rng = np.random.default_rng(seed)
    return replace(sp, f0=sp.f0 * float(np.exp(rng.normal(0, 0.15 * amount))),
                   tract=sp.tract * float(np.exp(rng.normal(0, 0.06 * amount))),
                   accent=tuple(a + float(rng.normal(0, 0.06 * amount)) for a in sp.accent),
                   tilt=sp.tilt + float(rng.normal(0, 2.5 * amount)),
                   breath=max(0.005, sp.breath * float(np.exp(rng.normal(0, 0.4 * amount)))))


def _envelope(freqs: np.ndarray, formants: np.ndarray, tilt: float) -> np.ndarray:
    """Amplitude of the vocal tract's response at `freqs` (frames x harmonics)."""
    g = np.ones_like(freqs)
    for i in range(4):
        f, b = formants[:, i:i + 1], BANDS[i]
        g = g / np.sqrt(((freqs ** 2 - f ** 2) ** 2) + (freqs * b) ** 2) * (f ** 2)
    octaves = np.log2(np.maximum(freqs, 500.0) / 500.0)
    return g * 10 ** (tilt * octaves / 20)


def say(sp: Speaker, seconds: float, seed: int = 0) -> np.ndarray:
    """`seconds` of this voice talking (float32, 16 kHz, peak about 0.3)."""
    rng = np.random.default_rng(seed)
    n = int(seconds * RATE)
    frames = max(1, n // HOP + 1)
    # which sound each frame belongs to, with smooth moves between vowels
    per = max(2, int(RATE / HOP / sp.rate))
    seq = rng.integers(0, len(VOWELS), size=frames // per + 2)
    acc = np.array(sp.accent).reshape(8, 4)
    targets = VOWELS[seq] * (1 + acc[seq]) * sp.tract
    pos = np.arange(frames) / per
    lo = np.floor(pos).astype(int)
    frac = (pos - lo)[:, None]
    smooth = 0.5 - 0.5 * np.cos(np.pi * np.clip(frac * 1.6, 0, 1))
    formants = targets[lo] * (1 - smooth) + targets[lo + 1] * smooth
    consonant = rng.random(len(seq)) < 0.25                       # a noisy sound instead of a vowel
    noisy = consonant[lo] & (frac[:, 0] < 0.5)
    # pitch: a slow phrase contour with wobble
    t = np.arange(frames) * HOP / RATE
    contour = 1 + sp.f0_range * (0.6 * np.sin(2 * np.pi * t / rng.uniform(1.2, 2.5) + rng.uniform(0, 6))
                                 - 0.4 * (t % 2.0) / 2.0)
    f0 = sp.f0 * contour * (1 + sp.jitter * rng.normal(0, 1, frames))
    # loudness: syllables, and pauses between phrases
    loud = 0.55 + 0.45 * np.sin(np.pi * np.clip(frac[:, 0], 0, 1)) ** 2
    loud *= (rng.random(len(seq)) > 0.06)[lo] * 1.0
    # harmonics, sample by sample, from the frame values
    samp = np.arange(n) / HOP
    f0_s = np.interp(samp, np.arange(frames), f0)
    phase = 2 * np.pi * np.cumsum(f0_s) / RATE
    k = np.arange(1, int(7600 / sp.f0 * 1.3) + 1)
    freqs = f0[:, None] * k[None, :]
    amp = _envelope(freqs, formants, sp.tilt) * (freqs < 7600)
    amp *= (~noisy)[:, None] * loud[:, None]
    out = np.zeros(n)
    for j, kk in enumerate(k):
        a = np.interp(samp, np.arange(frames), amp[:, j])
        if a.max() <= 0:
            continue
        out += a * np.sin(kk * phase)
    # breath and consonant noise, shaped by the same resonances (frame by frame, in the spectrum)
    noise = rng.normal(0, 1, n)
    spec_f = np.fft.rfftfreq(512, 1 / RATE)[1:]
    shaped = np.zeros(n)
    win = np.hanning(512)
    for i in range(0, n - 512, 256):
        fr = min(frames - 1, i // HOP)
        env = _envelope(spec_f[None, :], formants[fr:fr + 1] * (1.6 if noisy[fr] else 1.0), sp.tilt)[0]
        level = (0.9 if noisy[fr] else sp.breath) * loud[fr]
        spec = np.fft.rfft(noise[i:i + 512] * win)
        spec[1:] *= env * level
        spec[0] = 0
        shaped[i:i + 512] += np.fft.irfft(spec, 512)
    scale_h = np.abs(out).max() or 1.0
    scale_n = np.abs(shaped).max() or 1.0
    mix = out / scale_h + 0.5 * shaped / scale_n
    mix = mix / (np.abs(mix).max() or 1.0) * 0.3
    return mix.astype(np.float32)


def phone(audio: np.ndarray) -> np.ndarray:
    """Through a phone line: 300-3400 Hz and a little codec grit."""
    spec = np.fft.rfft(audio)
    f = np.fft.rfftfreq(len(audio), 1 / RATE)
    spec[(f < 300) | (f > 3400)] = 0
    a = np.fft.irfft(spec, len(audio))
    peak = float(np.abs(a).max()) or 1.0
    mu = 255.0
    x = a / peak
    y = np.round(np.sign(x) * np.log1p(mu * np.abs(x)) / np.log1p(mu) * 64) / 64
    return (np.sign(y) * ((1 + mu) ** np.abs(y) - 1) / mu * peak).astype(np.float32)


def noisy(audio: np.ndarray, snr_db: float, seed: int = 0) -> np.ndarray:
    rng = np.random.default_rng(seed)
    rms = float(np.sqrt(np.mean(audio ** 2))) or 1e-3
    return (audio + rng.normal(0, rms / 10 ** (snr_db / 20), len(audio))).astype(np.float32)


def meeting(voices: list[Speaker], turns: list[tuple[int, float]], seed: int = 0, gap: float = 0.3,
            channel=None) -> tuple[np.ndarray, list[dict]]:
    """[(voice index, seconds)] -> (audio, lines {start_s, end_s, who})."""
    pieces, lines, t = [], [], 0.0
    for i, (k, secs) in enumerate(turns):
        a = say(voices[k], secs, seed=seed * 1000 + i)
        if channel is not None:
            a = channel(a)
        pieces += [a, np.zeros(int(gap * RATE), dtype=np.float32)]
        lines.append({"start_s": round(t, 3), "end_s": round(t + secs, 3), "who": k})
        t += secs + gap
    return np.concatenate(pieces), lines
