"""Telling voices apart: a short piece of speech as a list of numbers (a
"voiceprint") that is close for the same voice and further for another.

Two ways, behind one small interface (`Embedder.embed(audio) -> vector or
None`):

* `SpectralEmbedder`, the one always there: numpy only, no download. It
  measures the shape of the voice (how the sound's energy is spread across
  pitches, frame by frame, as mel-cepstral numbers) and the speaking pitch,
  and keeps their averages and spread. It tells a deep voice from a high
  one, and most people apart in one call, but it is a measurement, not a
  trained model: two similar voices can look alike.
* `OnnxEmbedder`: a trained speaker model (ONNX, WeSpeaker-style input:
  80 log-mel bands, frames of 25 ms every 10 ms) when the `onnxruntime`
  package and a model file are both on this computer. Neither ships with
  Waffler today, so it is never used unless someone puts them there; it is
  here so the rest of the code does not change when one is added. The
  one to try first (not downloaded; needs the owner's yes): WeSpeaker
  ResNet34-LM trained on VoxCeleb, `voxceleb_resnet34_LM.onnx` (26.5 MB,
  CC BY 4.0: commercial use and redistribution with credit), from
  huggingface.co/Wespeaker/wespeaker-voxceleb-resnet34-LM. It expects
  Kaldi-style 80-band filterbanks; check it with scripts/eval_speakers.py
  (`--embedder onnx:PATH`) before relying on these features matching.

Audio is 16 kHz mono float32, as everywhere in the meetings engine.
Nothing here keeps or sends audio; a voiceprint cannot be turned back into
speech.
"""
from __future__ import annotations

import math
from pathlib import Path

import numpy as np

RATE = 16000
FRAME = 400            # 25 ms
HOP = 160              # 10 ms
NFFT = 512
MIN_VOICED_S = 0.8     # less speech than this gives no voiceprint


def _mel_filters(n_mels: int, lo: float = 60.0, hi: float = 7600.0) -> np.ndarray:
    def mel(f):
        return 2595.0 * np.log10(1.0 + f / 700.0)

    def hz(m):
        return 700.0 * (10 ** (m / 2595.0) - 1.0)
    points = hz(np.linspace(mel(lo), mel(hi), n_mels + 2))
    bins = np.floor((NFFT + 1) * points / RATE).astype(int)
    fb = np.zeros((n_mels, NFFT // 2 + 1), dtype=np.float32)
    for i in range(n_mels):
        a, b, c = bins[i], bins[i + 1], bins[i + 2]
        for k in range(a, b):
            fb[i, k] = (k - a) / max(1, b - a)
        for k in range(b, c):
            fb[i, k] = (c - k) / max(1, c - b)
    return fb


_FILTERS: dict[int, np.ndarray] = {}


def frames(audio: np.ndarray) -> np.ndarray:
    audio = np.asarray(audio, dtype=np.float32).reshape(-1)
    if len(audio) < FRAME:
        return np.zeros((0, FRAME), dtype=np.float32)
    emph = np.append(audio[0], audio[1:] - 0.97 * audio[:-1])
    n = 1 + (len(emph) - FRAME) // HOP
    idx = np.arange(FRAME)[None, :] + HOP * np.arange(n)[:, None]
    return emph[idx] * np.hamming(FRAME).astype(np.float32)


def log_mel(audio: np.ndarray, n_mels: int = 40) -> tuple[np.ndarray, np.ndarray]:
    """(log mel energies [frames, n_mels], frame loudness [frames])."""
    fr = frames(audio)
    if not len(fr):
        return np.zeros((0, n_mels), dtype=np.float32), np.zeros(0, dtype=np.float32)
    power = (np.abs(np.fft.rfft(fr, NFFT)) ** 2) / NFFT
    fb = _FILTERS.setdefault(n_mels, _mel_filters(n_mels))
    mel = np.log(np.maximum(power @ fb.T, 1e-10))
    loud = 10 * np.log10(np.maximum((fr ** 2).mean(axis=1), 1e-12))
    return mel.astype(np.float32), loud.astype(np.float32)


def voiced(loud: np.ndarray) -> np.ndarray:
    """Frames with speech in them: within 30 dB of the loudest part and not
    near silence."""
    if not len(loud):
        return np.zeros(0, dtype=bool)
    top = float(np.percentile(loud, 95))
    return (loud > top - 30.0) & (loud > -55.0)


def _dct(n_in: int, n_out: int) -> np.ndarray:
    k = np.arange(n_out)[:, None]
    n = np.arange(n_in)[None, :]
    return np.cos(math.pi / n_in * (n + 0.5) * k).astype(np.float32)


_DCT = _dct(40, 20)


def _pitch(fr: np.ndarray) -> float:
    """Median speaking pitch in Hz (autocorrelation over 70-400 Hz), or 0."""
    if not len(fr):
        return 0.0
    lo, hi = RATE // 400, RATE // 70
    spec = np.fft.rfft(fr, 2 * FRAME)
    ac = np.fft.irfft(np.abs(spec) ** 2)[:, :FRAME]
    peak = ac[:, lo:hi].max(axis=1)
    lag = ac[:, lo:hi].argmax(axis=1) + lo
    ok = peak > 0.3 * np.maximum(ac[:, 0], 1e-12)
    return float(np.median(RATE / lag[ok])) if ok.sum() >= 5 else 0.0


class Embedder:
    """`embed(audio)`: a unit-length voiceprint, or None when there is too
    little speech to say. `name` says which way it is."""
    name = "none"
    # How much each number of `features` usually varies (diarize.py puts a
    # meeting on its own scale, never finer than a share of this); None for
    # numbers already on one scale.
    usual_spread = None

    def embed(self, audio: np.ndarray):  # pragma: no cover - interface
        raise NotImplementedError

    def features(self, audio: np.ndarray):
        """What a line keeps for grouping the whole meeting (diarize.py):
        the voiceprint itself unless an embedder keeps something finer."""
        return self.embed(audio)

    def print_of(self, feats):
        """The unit voiceprint from `features`."""
        v = np.asarray(feats, dtype=np.float32)
        norm = float(np.linalg.norm(v))
        return v / norm if norm > 0 else None


class SpectralEmbedder(Embedder):
    name = "spectral"

    def raw(self, audio: np.ndarray):
        """The measurements before they are centred and scaled."""
        mel, loud = log_mel(audio)
        keep = voiced(loud)
        if keep.sum() * HOP / RATE < MIN_VOICED_S:
            return None
        cep = mel[keep] @ _DCT.T                     # [frames, 20]
        cep = cep[:, 1:]                             # c0 is loudness, not voice
        delta = np.diff(cep, axis=0) if len(cep) > 1 else np.zeros_like(cep)
        f0 = _pitch(frames(audio)[keep])
        pitch = np.array([math.log(f0 / 150.0) * 8.0 if f0 else 0.0], dtype=np.float32)
        return np.concatenate([cep.mean(axis=0), cep.std(axis=0), delta.std(axis=0), pitch])

    def embed(self, audio: np.ndarray):
        raw = self.raw(audio)
        return None if raw is None else self.print_of(raw)

    def features(self, audio: np.ndarray):
        """The measurements before centring: diarize.py scales them by the
        meeting itself."""
        return self.raw(audio)

    def print_of(self, feats):
        vec = (np.asarray(feats, dtype=np.float32) - _CENTRE) / _SCALE
        norm = float(np.linalg.norm(vec))
        return (vec / norm).astype(np.float32) if norm > 0 else None


# A fixed centre and scale for each number, so cosine similarity compares
# voices rather than "is speech" and no one number drowns the others. Set
# once (1 Dec 2026) from 18 synthetic voices (macOS text to speech), 8
# sentences each, clean and through four call-like filters with noise; the
# same for every meeting, nothing learned from the person's audio. On voices
# held out of that fit, one sentence against one sentence, same channel:
# about 3% of same-voice pairs below 0.6 and 3% of different-voice pairs
# above it. Real people on real calls vary more than synthetic voices: the
# thresholds in speakers.py lean towards keeping one person as one speaker.
_CENTRE = np.array([
    -15, -10.9, 1.06, -7.48, -6.3, -5.56, -6.71, -5.2, -4.99, -2.06, -3.6, -2.52, -2.24, -2.59, -2.07,
    -1.33, -1.98, -1.83, -0.906, 38.7, 18.7, 15.4, 11.3, 10.4, 9.1, 7.31, 6.96, 6.12, 5.56, 5.64, 5.23,
    4.96, 4.53, 4.49, 4.27, 4.09, 3.94, 3.8, 13.2, 8.48, 6.41, 5.58, 5.19, 4.73, 4.36, 4.08, 3.86, 3.7,
    3.69, 3.55, 3.47, 3.34, 3.27, 3.17, 3.07, 2.98, 2.91, 0.691], dtype=np.float32)
_SCALE = np.array([
    28.4, 13.3, 15.6, 9.23, 7.91, 4.83, 4.51, 4.02, 3.24, 3.51, 4.03, 3.1, 4.14, 3.25, 2.26, 2.34, 2.74,
    2.1, 2.59, 11.9, 4.64, 3.3, 3.35, 2.68, 2.61, 1.74, 1.73, 1.45, 1.26, 1.46, 1.26, 1.24, 1.07, 1.15,
    1.21, 1.41, 1.17, 1.2, 5.18, 2.39, 1.34, 1.41, 0.944, 0.701, 0.566, 0.393, 0.37, 0.343, 0.37, 0.36,
    0.378, 0.371, 0.364, 0.398, 0.42, 0.412, 0.371, 2.59], dtype=np.float32)
SpectralEmbedder.usual_spread = _SCALE


class OnnxEmbedder(Embedder):
    """A trained speaker model. `session` is an onnxruntime session (or
    anything with the same `run` and `get_inputs`), given 80 log-mel bands
    per frame with each band's mean taken off, shaped [1, frames, 80]."""
    name = "model"

    def __init__(self, session):
        self.session = session
        self.input = session.get_inputs()[0].name

    def embed(self, audio: np.ndarray):
        mel, loud = log_mel(audio, n_mels=80)
        keep = voiced(loud)
        if keep.sum() * HOP / RATE < MIN_VOICED_S:
            return None
        feats = mel[keep]
        feats = feats - feats.mean(axis=0, keepdims=True)
        out = self.session.run(None, {self.input: feats[None, :, :].astype(np.float32)})[0]
        vec = np.asarray(out, dtype=np.float32).reshape(-1)
        norm = float(np.linalg.norm(vec))
        return vec / norm if norm > 0 else None


MODEL_FILE = "voice-model.onnx"


def model_path() -> Path:
    from .paths import data_dir
    return data_dir() / "models" / MODEL_FILE


def default_embedder() -> Embedder:
    """The trained model when onnxruntime and its file are both here, else
    the spectral one. Never raises."""
    try:
        path = model_path()
        if path.is_file():
            import onnxruntime  # noqa: PLC0415 - optional, not shipped
            return OnnxEmbedder(onnxruntime.InferenceSession(str(path), providers=["CPUExecutionProvider"]))
    except Exception:  # noqa: BLE001
        pass
    return SpectralEmbedder()


def similarity(a, b) -> float:
    a, b = np.asarray(a, dtype=np.float32), np.asarray(b, dtype=np.float32)
    na, nb = float(np.linalg.norm(a)), float(np.linalg.norm(b))
    return float(a @ b / (na * nb)) if na and nb else 0.0
