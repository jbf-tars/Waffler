"""The conditions the benchmark puts speech through: room noise, a music-like
bed, low and clipped levels, a telephone line, a Bluetooth headset, faster
or slower speech, a speaker heard by the microphone (echo).

numpy only, 16 kHz mono float32, deterministic: every random thing takes a
numpy Generator made from the benchmark's seed.
"""
from __future__ import annotations

import numpy as np

RATE = 16000


def db(x: float) -> float:
    return 10.0 ** (x / 20.0)


def active_rms(audio: np.ndarray, rate: int = RATE) -> float:
    """RMS of the parts with speech in them (30 ms windows within 30 dB of the
    loudest), so silence between lines does not pull the level down."""
    w = int(rate * 0.03)
    n = len(audio) // w
    if n == 0:
        return 0.0
    r = np.sqrt((audio[:n * w].reshape(n, w).astype(np.float64) ** 2).mean(axis=1))
    top = float(np.percentile(r, 99)) if n else 0.0
    keep = r > max(top * db(-30), 1e-6)
    return float(np.sqrt((r[keep] ** 2).mean())) if keep.any() else 0.0


def pink(n: int, rng: np.random.Generator) -> np.ndarray:
    """Pink (1/f) noise, unit RMS."""
    if n <= 0:
        return np.zeros(0, dtype=np.float32)
    spec = np.fft.rfft(rng.standard_normal(n))
    f = np.fft.rfftfreq(n, 1 / RATE)
    f[0] = f[1] if len(f) > 1 else 1.0
    spec /= np.sqrt(f)
    spec[f < 20] *= 0.1
    out = np.fft.irfft(spec, n)
    return (out / (np.sqrt(np.mean(out ** 2)) + 1e-12)).astype(np.float32)


def clicks(n: int, rng: np.random.Generator, per_min: float, peak: float) -> np.ndarray:
    """Keyboard taps and small knocks: short decaying noise bursts."""
    out = np.zeros(n, dtype=np.float32)
    count = rng.poisson(per_min * n / RATE / 60.0)
    for _ in range(int(count)):
        at = int(rng.integers(0, max(1, n - 800)))
        length = int(rng.integers(80, 400))
        burst = rng.standard_normal(length) * np.exp(-np.arange(length) / (length / 5))
        out[at:at + length] += (burst / (np.abs(burst).max() + 1e-9) * peak * rng.uniform(0.4, 1.0)).astype(np.float32)
    return out


def room_noise(n: int, rng: np.random.Generator) -> np.ndarray:
    """An office: pink noise, a little mains hum, a fan and keyboard taps. Unit RMS."""
    t = np.arange(n) / RATE
    hum = sum(np.sin(2 * np.pi * 50 * k * t + rng.uniform(0, 6.28)) / k for k in (1, 2, 3, 5))
    fan = np.sin(2 * np.pi * 120 * t) * 0.3
    base = pink(n, rng) + 0.15 * hum.astype(np.float32) + 0.1 * fan.astype(np.float32)
    base = base / (np.sqrt(np.mean(base ** 2)) + 1e-12)
    return (base + clicks(n, rng, per_min=20, peak=2.5)).astype(np.float32)


def music_bed(n: int, rng: np.random.Generator) -> np.ndarray:
    """Something like background music: chords of harmonic tones changing every
    two bars, a bass line, a simple beat and a melody. Unit RMS."""
    t = np.arange(n) / RATE
    bpm = 100.0
    beat = 60.0 / bpm
    chords = [(261.6, 329.6, 392.0), (196.0, 246.9, 293.7), (220.0, 261.6, 329.6), (174.6, 220.0, 261.6)]
    out = np.zeros(n, dtype=np.float64)
    bar = 4 * beat
    idx = (t // (2 * bar)).astype(int) % len(chords)
    for k in range(3):
        f = np.array([c[k] for c in chords])[idx]
        phase = 2 * np.pi * np.cumsum(f) / RATE
        for h in range(1, 6):
            out += np.sin(h * phase) / (h * 1.6) * 0.25
    fb = np.array([c[0] / 2 for c in chords])[idx]
    out += 0.5 * np.sin(2 * np.pi * np.cumsum(fb) / RATE)
    # beat: a soft kick on every beat, a hi-hat on the off-beats
    kick_len = int(0.15 * RATE)
    kick = np.sin(2 * np.pi * 60 * np.arange(kick_len) / RATE) * np.exp(-np.arange(kick_len) / (0.04 * RATE))
    hat_len = int(0.05 * RATE)
    for b in np.arange(0, n / RATE, beat):
        i = int(b * RATE)
        out[i:i + kick_len] += kick[:max(0, min(kick_len, n - i))] * 0.9
        j = int((b + beat / 2) * RATE)
        if j < n:
            hat = rng.standard_normal(hat_len) * np.exp(-np.arange(hat_len) / (0.01 * RATE))
            hat = np.diff(hat, prepend=0.0)
            out[j:j + hat_len] += hat[:max(0, min(hat_len, n - j))] * 0.25
    # melody: a note every half beat from the chord's scale
    scale = [523.3, 587.3, 659.3, 784.0, 880.0]
    note = int(beat / 2 * RATE)
    env = np.exp(-np.arange(note) / (0.12 * RATE))
    for i in range(0, n, note):
        f = scale[int(rng.integers(0, len(scale)))]
        m = min(note, n - i)
        out[i:i + m] += 0.18 * np.sin(2 * np.pi * f * np.arange(m) / RATE) * env[:m]
    out /= np.sqrt(np.mean(out ** 2)) + 1e-12
    return out.astype(np.float32)


def add_at_snr(speech: np.ndarray, noise: np.ndarray, snr_db: float, ref_rms: float | None = None) -> np.ndarray:
    """Speech with `noise` added so speech (its active level, or `ref_rms`) is
    `snr_db` above the noise."""
    level = ref_rms if ref_rms is not None else active_rms(speech)
    if level <= 0:
        level = db(-26)
    return (speech + noise[:len(speech)] * (level / db(snr_db))).astype(np.float32)


def gain(audio: np.ndarray, gain_db: float) -> np.ndarray:
    return (audio * db(gain_db)).astype(np.float32)


def clip(audio: np.ndarray, drive_db: float, ceiling: float = 0.98) -> np.ndarray:
    """Too much gain before a converter: everything louder than the ceiling is flattened."""
    return np.clip(audio * db(drive_db), -ceiling, ceiling).astype(np.float32)


def _band(audio: np.ndarray, lo: float, hi: float, slope_hz: float = 150.0) -> np.ndarray:
    """A smooth band-pass in the frequency domain."""
    n = len(audio)
    if n == 0:
        return audio
    spec = np.fft.rfft(audio.astype(np.float64))
    f = np.fft.rfftfreq(n, 1 / RATE)
    up = 0.5 * (1 + np.tanh((f - lo) / (slope_hz / 2)))
    down = 0.5 * (1 - np.tanh((f - hi) / (slope_hz / 2)))
    return np.fft.irfft(spec * up * down, n).astype(np.float32)


def _mulaw(audio: np.ndarray, bits: int = 8) -> np.ndarray:
    mu = 2 ** bits - 1
    x = np.clip(audio, -1, 1)
    y = np.sign(x) * np.log1p(mu * np.abs(x)) / np.log1p(mu)
    q = np.round((y + 1) / 2 * mu) / mu * 2 - 1
    return (np.sign(q) * (np.expm1(np.abs(q) * np.log1p(mu)) / mu)).astype(np.float32)


def telephone(audio: np.ndarray, rng: np.random.Generator) -> np.ndarray:
    """A phone line: 300 to 3,400 Hz, 8 kHz sampling, 8-bit mu-law, a little line noise."""
    x = _band(audio, 300.0, 3400.0)
    x8 = x[::2]                                   # band-limited below 4 kHz already
    x8 = _mulaw(x8 * 1.4) / 1.4
    up = np.interp(np.arange(len(audio)) / 2.0, np.arange(len(x8)), x8).astype(np.float32)
    up = _band(up, 250.0, 3500.0)
    return (up + pink(len(up), rng) * db(-58)).astype(np.float32)


def narrowband(audio: np.ndarray, rng: np.random.Generator) -> np.ndarray:
    """A Bluetooth headset in call mode: 8 kHz sampling (to about 3.6 kHz), a little hiss."""
    x = _band(audio, 120.0, 3600.0, slope_hz=250.0)
    x8 = x[::2]
    up = np.interp(np.arange(len(audio)) / 2.0, np.arange(len(x8)), x8).astype(np.float32)
    return (up + pink(len(up), rng) * db(-62)).astype(np.float32)


def room_echo(audio: np.ndarray, rng: np.random.Generator, delay_s: float = 0.03, level_db: float = -16.0,
              rt60: float = 0.35) -> np.ndarray:
    """What a laptop microphone hears of its own speakers: delayed, quieter and
    smeared by the room (an exponentially decaying impulse response)."""
    n_ir = int(rt60 * RATE)
    ir = rng.standard_normal(n_ir) * np.exp(-6.9 * np.arange(n_ir) / n_ir)
    ir[0] = 3.0
    ir /= np.sqrt(np.sum(ir ** 2))
    # convolution by FFT
    m = len(audio) + n_ir
    size = 1 << int(np.ceil(np.log2(m)))
    wet = np.fft.irfft(np.fft.rfft(audio.astype(np.float64), size) * np.fft.rfft(ir, size), size)[:len(audio)]
    d = int(delay_s * RATE)
    out = np.zeros(len(audio), dtype=np.float64)
    out[d:] = wet[:len(audio) - d]
    out = _band(out.astype(np.float32), 150.0, 7000.0, slope_hz=300.0)      # small laptop speakers
    return (out * db(level_db)).astype(np.float32)


def wsola(audio: np.ndarray, speed: float, frame: int = 640, overlap: int = 320, search: int = 160) -> np.ndarray:
    """Speech made faster (speed > 1) or slower without changing its pitch
    (waveform-similarity overlap-add)."""
    x = np.asarray(audio, dtype=np.float64)
    if abs(speed - 1.0) < 1e-6 or len(x) < frame * 2:
        return x.astype(np.float32)
    hop_out = frame - overlap
    hop_in = hop_out * speed
    win = np.hanning(2 * overlap)
    fade_in, fade_out = win[:overlap], win[overlap:]
    n_out = int(len(x) / speed) + frame
    out = np.zeros(n_out)
    pos_out = 0
    prev_tail = x[:overlap].copy()
    out[:frame] = x[:frame]
    pos_out = hop_out
    prev_tail = x[hop_out:hop_out + overlap] if hop_out + overlap <= len(x) else np.zeros(overlap)
    k = 1
    while True:
        nominal = int(round(k * hop_in))
        lo, hi = max(0, nominal - search), min(len(x) - frame, nominal + search)
        if lo >= hi or pos_out + frame > n_out:
            break
        seg = x[lo:hi + overlap]
        corr = np.correlate(seg, prev_tail, mode="valid")
        best = lo + int(np.argmax(corr))
        piece = x[best:best + frame]
        out[pos_out:pos_out + overlap] = out[pos_out:pos_out + overlap] * fade_out + piece[:overlap] * fade_in
        out[pos_out + overlap:pos_out + frame] = piece[overlap:]
        prev_tail = x[best + hop_out:best + hop_out + overlap]
        if len(prev_tail) < overlap:
            break
        pos_out += hop_out
        k += 1
    return out[:pos_out + overlap].astype(np.float32)
