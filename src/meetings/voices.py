"""Telling voices apart: a short piece of speech as a list of numbers (a
"voiceprint") that is close for the same voice and further for another.

Two ways, behind one small interface (`Embedder.embed(audio) -> vector or
None`; `name` is the kind of voiceprint, kept with every measurement so
prints of different kinds are never compared):

* `SpectralEmbedder`, the FALLBACK, always there: numpy only, no download.
  It measures the shape of the voice (how the sound's energy is spread
  across pitches, frame by frame, as mel-cepstral numbers) and the speaking
  pitch, and keeps their averages and spread. It tells most people apart
  within one call, but it is a measurement, not a trained model: across
  meetings (another line, another microphone) it says almost nothing about
  who it is (people_memory.CALIBRATION), so it never names anyone by itself.
* `OnnxEmbedder`: a trained speaker model, when its file is in the app's
  models folder (`model_path`). The one chosen (NOT downloaded; it needs
  the owner's yes, then `python scripts/fetch_voice_model.py`): WeSpeaker
  ResNet34-LM trained on VoxCeleb, `voxceleb_resnet34_LM.onnx` (about
  26.5 MB, CC BY 4.0: commercial use and redistribution with credit), from
  huggingface.co/Wespeaker/wespeaker-voxceleb-resnet34-LM. Its input is
  Kaldi-style filterbanks (`kaldi_fbank`: 80 bands, 25 ms frames every
  10 ms, each band's average taken off) shaped [1, frames, 80]; its output
  a 256-number voiceprint. It runs with onnxruntime when that is installed,
  else with onnx_lite.py (numpy only; the app leaves onnxruntime out).

`default_embedder()` picks the model when it is there, its SHA-256 is the
pinned one (MODEL_SHA256: with none pinned, no model file is used) and it
passes a quick self-test, else the fallback; it never raises.
`backend_status()` says which, for the page and the logs.

Audio is 16 kHz mono float32, as everywhere in the meetings engine.
Nothing here keeps or sends audio; a voiceprint cannot be turned back into
speech.
"""
from __future__ import annotations

import hashlib
import json
import math
import sys
import threading
from pathlib import Path

import numpy as np

RATE = 16000
FRAME = 400            # 25 ms
HOP = 160              # 10 ms
NFFT = 512
MIN_VOICED_S = 0.8     # less speech than this gives no voiceprint
# Which frames are speech is judged against the line itself (`voiced`): a
# frame is speech when it is within 30 dB of the line's loudest part, above
# the line's own background (its quietest frames: the noise between words)
# by up to NOISE_MARGIN_DB, and never below SILENT_DB (digital silence, a
# 16-bit recording's own floor). The margin is full when the line's loudest
# part is at least MARGIN_FULL_DB above its background (it has pauses with
# only the background in them) and nothing below MARGIN_FROM_DB: a line
# whose loudness hardly varies is speech from end to end, or speech barely
# above a loud background, and leaving out its quieter frames would leave
# too little to measure (round one's synthetic sets, 8-15 dB below the
# speech: diarisation error 8% -> 22% with the full margin always). The
# margin starts only well above the range of ordinary lines: over a steady
# background one person's louder lines stand further above it than their
# quieter ones, and a margin that came and went between them measured the
# two on different frames, so one person became two (round one's sets with
# the margin from 10 dB: a person split in 3.3% of dev calls, against 1.7%
# with none; from 13 dB, 1.7%).
# Until December 2026 a fixed -55 dBFS floor did this: a quiet call side
# then had too little "speech" to measure (in the accuracy benchmark's
# quiet meetings 40 in 100 of the other side's words had no speaker), while
# on a noisy call the noise between words passed and became part of "the
# voice", so one person's lines with more pauses sounded like someone else.
NOISE_MARGIN_DB = 6.0
MARGIN_FROM_DB, MARGIN_FULL_DB = 13.0, 20.0
# The voice model is given every frame above the line's background (no
# margin): it was trained on whole utterances and takes each band's average
# off itself. Measured on the real model (10 Dec 2026), the margin above,
# set for the built-in measurement, cost it words: on the accuracy benchmark
# 2.4 -> 1.8 in 100 under the wrong person without it (the phone line 7.2 ->
# 3.8, music 5.2 -> 1.4), on the synthetic sets 7.3 -> 7.1% and 8.4 -> 8.0%.
MODEL_NOISE_MARGIN_DB = 0.0
SILENT_DB = -90.0
# The spectral measurement is taken as if each line's loud part were at this
# loudness (log_mel's frame loudness; a normal call line is about here), so
# the fixed floor of its logarithm sits as far below a quiet line's speech
# as below a loud one's.
LEVEL_DB = -33.0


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


def log_mel(audio: np.ndarray, n_mels: int = 40, level_db: float | None = None) -> tuple[np.ndarray, np.ndarray]:
    """(log mel energies [frames, n_mels], frame loudness [frames]).
    `level_db`: the energies are taken as if the clip's loud part (its
    95th-percentile frame) were at this loudness (a clip that is all
    silence is left as it is); the loudness returned is the clip's own."""
    fr = frames(audio)
    if not len(fr):
        return np.zeros((0, n_mels), dtype=np.float32), np.zeros(0, dtype=np.float32)
    power = (np.abs(np.fft.rfft(fr, NFFT)) ** 2) / NFFT
    loud = 10 * np.log10(np.maximum((fr ** 2).mean(axis=1), 1e-12))
    if level_db is not None:
        top = float(np.percentile(loud, 95))
        if top > SILENT_DB:
            power = power * 10 ** ((level_db - top) / 10)
    fb = _FILTERS.setdefault(n_mels, _mel_filters(n_mels))
    mel = np.log(np.maximum(power @ fb.T, 1e-10))
    return mel.astype(np.float32), loud.astype(np.float32)


def voiced(loud: np.ndarray, margin_db: float | None = None) -> np.ndarray:
    """Frames with speech in them, judged against the line itself: within
    30 dB of its loudest part (95th-percentile frame), above its background
    (10th-percentile frame) by the margin its range allows (`margin_db` at
    most; NOISE_MARGIN_DB unless given), and above SILENT_DB."""
    if not len(loud):
        return np.zeros(0, dtype=bool)
    margin = NOISE_MARGIN_DB if margin_db is None else margin_db
    top = float(np.percentile(loud, 95))
    floor = float(np.percentile(loud, 10))
    share = min(1.0, max(0.0, (top - floor - MARGIN_FROM_DB) / (MARGIN_FULL_DB - MARGIN_FROM_DB)))
    return (loud > top - 30.0) & (loud > floor + margin * share) & (loud > SILENT_DB)


def _dct(n_in: int, n_out: int) -> np.ndarray:
    k = np.arange(n_out)[:, None]
    n = np.arange(n_in)[None, :]
    return np.cos(math.pi / n_in * (n + 0.5) * k).astype(np.float32)


_DCT = _dct(40, 20)


def _frame_pitch(fr: np.ndarray) -> np.ndarray:
    """Each frame's pitch in Hz (autocorrelation over 70-400 Hz), 0 where
    the frame has none."""
    if not len(fr):
        return np.zeros(0)
    lo, hi = RATE // 400, RATE // 70
    spec = np.fft.rfft(fr, 2 * FRAME)
    ac = np.fft.irfft(np.abs(spec) ** 2)[:, :FRAME]
    peak = ac[:, lo:hi].max(axis=1)
    lag = ac[:, lo:hi].argmax(axis=1) + lo
    ok = peak > 0.3 * np.maximum(ac[:, 0], 1e-12)
    return np.where(ok, RATE / lag, 0.0)


def _pitch(fr: np.ndarray) -> float:
    """Median speaking pitch in Hz, or 0 with fewer than five pitched frames."""
    f0 = _frame_pitch(fr)
    f0 = f0[f0 > 0]
    return float(np.median(f0)) if len(f0) >= 5 else 0.0


def _measures(cep: np.ndarray, f0: np.ndarray) -> np.ndarray:
    """The spectral measurements of some voiced frames: their cepstra's
    averages and spread, how fast they move, and the median pitch."""
    delta = np.diff(cep, axis=0) if len(cep) > 1 else np.zeros_like(cep)
    f0 = f0[f0 > 0]
    hz = float(np.median(f0)) if len(f0) >= 5 else 0.0
    pitch = np.array([math.log(hz / 150.0) * 8.0 if hz else 0.0], dtype=np.float32)
    return np.concatenate([cep.mean(axis=0), cep.std(axis=0), delta.std(axis=0), pitch])


# A line that holds two people (the transcriber's lines do not follow turns)
# is found by `SpectralEmbedder.change`: the line's speech is split in two
# at every CHANGE_STEP_S, each side with at least CHANGE_SIDE_S of speech,
# and each side measured by itself; where the two sides sound least alike
# is where one voice would hand over to the other. Measured on the accuracy
# benchmark's lines (1,324 lines of one person, 36 of two, 3 s or longer):
# two sides less alike than 0.4 (speakers.CHANGE_BAR) found 21 of the 36
# and 10 of the 1,324.
CHANGE_SIDE_S = 1.2
CHANGE_STEP_S = 0.25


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

    def change(self, audio: np.ndarray):
        """Where in the line one voice may hand over to another: (how alike
        the two sides sound, seconds into the line, the share of the line's
        speech before it), or None when it is not looked for or the line is
        too short to hold two people. Not looked for by default."""
        return None


class SpectralEmbedder(Embedder):
    name = "spectral"

    def raw(self, audio: np.ndarray):
        """The measurements before they are centred and scaled."""
        mel, loud = log_mel(audio, level_db=LEVEL_DB)
        keep = voiced(loud)
        if keep.sum() * HOP / RATE < MIN_VOICED_S:
            return None
        cep = mel[keep] @ _DCT.T                     # [frames, 20]
        cep = cep[:, 1:]                             # c0 is loudness, not voice
        return _measures(cep, _frame_pitch(frames(audio)[keep]))

    def change(self, audio: np.ndarray):
        """The lowest-alike split of the line's speech into two sides of at
        least CHANGE_SIDE_S each (CHANGE_STEP_S apart), each side measured
        by itself: (cosine of the two sides' voiceprints, seconds into the
        line, share of the speech before it), or None."""
        audio = np.asarray(audio, dtype=np.float32).reshape(-1)
        mel, loud = log_mel(audio, level_db=LEVEL_DB)
        keep = voiced(loud)
        need = int(math.ceil(CHANGE_SIDE_S * RATE / HOP))
        total = int(keep.sum())
        if total < 2 * need:
            return None
        cep = (mel @ _DCT.T)[:, 1:]
        f0 = _frame_pitch(frames(audio))
        before = np.cumsum(keep)
        step = max(1, int(round(CHANGE_STEP_S * RATE / HOP)))
        best = None
        for i in range(step, len(keep), step):
            if before[i - 1] < need or total - before[i - 1] < need:
                continue
            a, b = keep[:i], keep[i:]
            pa = self.print_of(_measures(cep[:i][a], f0[:i][a]))
            pb = self.print_of(_measures(cep[i:][b], f0[i:][b]))
            if pa is None or pb is None:
                continue
            alike = float(pa @ pb)
            if best is None or alike < best[0]:
                best = (alike, i * HOP / RATE, float(before[i - 1]) / total)
        return best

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


# ── Kaldi-style filterbanks, as WeSpeaker's models were trained on ──────────

_KALDI: dict[int, np.ndarray] = {}


def _kaldi_banks(n_mels: int, nfft: int = 512, low: float = 20.0, high: float = RATE / 2) -> np.ndarray:
    """Triangles even on Kaldi's mel scale (1127 ln(1 + f/700)), from 20 Hz
    to half the sample rate, over the FFT's bins (the last, at half the
    rate, gets none)."""
    def mel(f):
        return 1127.0 * np.log(1.0 + np.asarray(f, dtype=np.float64) / 700.0)
    lo, hi = mel(low), mel(high)
    delta = (hi - lo) / (n_mels + 1)
    bins = mel(np.arange(nfft // 2) * RATE / nfft)
    fb = np.zeros((n_mels, nfft // 2 + 1), dtype=np.float64)
    for i in range(n_mels):
        left, centre, right = lo + i * delta, lo + (i + 1) * delta, lo + (i + 2) * delta
        up = (bins - left) / (centre - left)
        down = (right - bins) / (right - centre)
        fb[i, :nfft // 2] = np.maximum(0.0, np.minimum(up, down))
    return fb


def kaldi_fbank(audio: np.ndarray, n_mels: int = 80, keep=None) -> np.ndarray:
    """Log mel filterbank energies [frames, n_mels], the way Kaldi (and
    torchaudio.compliance.kaldi.fbank with a Hamming window, no dither)
    computes them for 16 kHz audio scaled as 16-bit samples: 25 ms frames
    every 10 ms (whole frames only), each frame's average taken off, then
    pre-emphasis 0.97 within the frame, a Hamming window, a 512-point power
    spectrum, the mel triangles and the log (floored). `keep`: which frames
    to keep (a boolean mask) before each band's average over the clip is
    taken off (cepstral mean normalisation)."""
    x = np.asarray(audio, dtype=np.float64).reshape(-1) * 32768.0
    if len(x) < FRAME:
        return np.zeros((0, n_mels), dtype=np.float32)
    n = 1 + (len(x) - FRAME) // HOP
    idx = np.arange(FRAME)[None, :] + HOP * np.arange(n)[:, None]
    fr = x[idx]
    fr = fr - fr.mean(axis=1, keepdims=True)
    fr = np.concatenate([fr[:, :1] - 0.97 * fr[:, :1], fr[:, 1:] - 0.97 * fr[:, :-1]], axis=1)
    fr = fr * np.hamming(FRAME)[None, :]
    power = np.abs(np.fft.rfft(fr, NFFT)) ** 2
    fb = _KALDI.setdefault(n_mels, _kaldi_banks(n_mels))
    out = np.log(np.maximum(power @ fb.T, np.finfo(np.float32).eps))
    if keep is not None:
        out = out[np.asarray(keep, dtype=bool)[:len(out)]]
    if len(out):
        out = out - out.mean(axis=0, keepdims=True)
    return out.astype(np.float32)


MODEL_MAX_S = 8.0      # a long line is measured on its middle this long (the voiceprint is as good, and quicker)
# A line holding two people is measured whole by the model (the built-in
# measurement's change-of-voice search, SpectralEmbedder.change, is its own).
# Tried on 10 Dec 2026: the model's own search (each second of a line's
# speech measured once, the split whose sides were least alike below 0.3)
# found 7 of the benchmark's 14 such lines and flagged 2 of 1,104 others, but
# the right number of people fell from 53 to 51 of 55 (lines cut into parts
# too short to measure well made voices of their own) and the one extra
# speaker such a line made (m6__speed_fast) stayed. So it is not used.


class OnnxEmbedder(Embedder):
    """A trained speaker model. `session` is an onnxruntime session, or
    onnx_lite.Session, or anything with the same `run` and `get_inputs`,
    given kaldi_fbank's filterbanks of the voiced frames, shaped
    [1, frames, 80]. `name`: the kind of voiceprint ("model-" and the start
    of the file's SHA-256, so a different model's prints are never mixed)."""
    name = "model"

    def __init__(self, session, name: str = "model"):
        self.session = session
        self.input = session.get_inputs()[0].name
        self.name = name

    def embed(self, audio: np.ndarray):
        audio = np.asarray(audio, dtype=np.float32).reshape(-1)
        cap = int(MODEL_MAX_S * RATE)
        if len(audio) > cap:
            mid = (len(audio) - cap) // 2
            audio = audio[mid:mid + cap]
        _, loud = log_mel(audio)
        keep = voiced(loud, MODEL_NOISE_MARGIN_DB)
        if keep.sum() * HOP / RATE < MIN_VOICED_S:
            return None
        return self._run(audio, keep)

    def _run(self, audio, keep):
        feats = kaldi_fbank(audio, 80, keep)
        out = self.session.run(None, {self.input: feats[None, :, :].astype(np.float32)})[0]
        vec = np.asarray(out, dtype=np.float32).reshape(-1)
        norm = float(np.linalg.norm(vec))
        return vec / norm if norm > 0 and np.all(np.isfinite(vec)) else None


# ── the model's file ────────────────────────────────────────────────────────

MODEL_DIR = "voice"                              # in the app's models folder (local_stt.models_dir)
MODEL_FILE = "voxceleb_resnet34_LM.onnx"
# The one file Waffler uses (the owner's yes, 10 Dec 2026): this commit of the
# WeSpeaker repository, this size and this SHA-256 (the repository's own LFS
# digest; scripts/fetch_voice_model.py pins the same). Any other file, under
# any name, is refused before a byte of it is parsed (load_model).
MODEL_REVISION = "f0c48c298fd835726c27956a5d617bad7115627e"
MODEL_URL = ("https://huggingface.co/Wespeaker/wespeaker-voxceleb-resnet34-LM/resolve/"
             f"{MODEL_REVISION}/{MODEL_FILE}")
MODEL_SHA256 = "7bb2f06e9df17cdf1ef14ee8a15ab08ed28e8d0ef5054ee135741560df2ec068"
MODEL_BYTES = 26_530_309
MODEL_MIN_BYTES, MODEL_MAX_BYTES = 1_000_000, 120_000_000
LEGACY_FILE = "voice-model.onnx"                 # where an earlier build looked (meetings/models/)


def models_dir() -> Path:
    """The app's models folder (where the speech models live)."""
    try:
        from src.data_paths import data_dir
    except ImportError:
        from data_paths import data_dir
    return data_dir() / "models"


def model_path() -> Path:
    """Where the voice model is looked for first."""
    return models_dir() / MODEL_DIR / MODEL_FILE


def _candidates() -> list[Path]:
    out = [model_path()]
    try:
        from .paths import data_dir
        out.append(data_dir() / "models" / LEGACY_FILE)
    except Exception:  # noqa: BLE001
        pass
    return out


def _read_model(path: Path) -> bytes:
    """The model file's bytes, read once, and never more than
    MODEL_MAX_BYTES + 1 of them (a file that grows while it is read is
    still too large)."""
    with open(path, "rb") as f:
        return f.read(MODEL_MAX_BYTES + 1)


# The calibration measured for the pinned model (scripts/eval_people.py
# calibrate --write): how a score becomes odds, and the bars for naming and
# offering a name (people_memory.CALIBRATION explains each number). It ships
# with the app, beside this file, and is used only for the model whose
# SHA-256 it names. A calibration file in the data folder is never read: like
# the model itself, nothing there decides who a voice is (security review,
# 8 Dec 2026).
CALIBRATION_FILE = "voice_calibration.json"
CALIBRATION_KEYS = ("centre", "slope", "confident", "suggest", "margin", "guard", "min_s", "sample_min_s",
                    "consistency", "same_meeting", "floor")


def pinned_kind() -> str:
    """The kind of voiceprint the pinned model makes."""
    return "model-" + MODEL_SHA256[:12] if MODEL_SHA256 else ""


def _shipped(name: str) -> list[Path]:
    """Where a file shipped beside this module is: here in a checkout; in a
    frozen app the source folder is copied whole (Waffler_mac.spec,
    Waffler_windows.spec: ('src', 'src')), whichever way the engine was
    imported."""
    out = [Path(__file__).resolve().with_name(name)]
    base = getattr(sys, "_MEIPASS", None)
    if base:
        out.append(Path(base) / "src" / "meetings" / name)
    return out


def model_calibration(kind: str) -> dict | None:
    """The calibration measured for the pinned model, when `kind` is that
    model's: {"centre", "slope", "confident", ...}. None for any other kind,
    or when the shipped file is missing or broken."""
    if not kind or kind != pinned_kind():
        return None
    for path in _shipped(CALIBRATION_FILE):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or data.get("model_sha256") != MODEL_SHA256:
            continue
        keep = {k: (None if data[k] is None else float(data[k])) for k in CALIBRATION_KEYS
                if k in data and (data[k] is None or (isinstance(data[k], (int, float))
                                                      and not isinstance(data[k], bool)))}
        if {"centre", "slope"} <= set(keep) and keep["slope"] and keep["slope"] > 0:
            return keep
    return None


_STATUS = {"backend": "spectral", "engine": "", "model_present": False, "model_file": "", "kind": "spectral",
           "problem": ""}
_LOCK = threading.Lock()


def _self_test(emb) -> bool:
    """One second of a made-up voice gives a finite voiceprint, twice the same."""
    t = np.arange(RATE) / RATE
    tone = (0.2 * np.sin(2 * np.pi * 140 * t) * (0.6 + 0.4 * np.sin(2 * np.pi * 3 * t) ** 2)).astype(np.float32)
    a, b = emb.embed(tone), emb.embed(tone)
    return a is not None and b is not None and a.ndim == 1 and len(a) >= 16 and np.allclose(a, b, atol=1e-4)


def load_model(path: Path, expected_sha256: str = "", allow_unpinned: bool = False):
    """An OnnxEmbedder for the model file at `path`: with onnxruntime when it
    is installed, else onnx_lite. Raises when it cannot be used.

    The file's SHA-256 must be the pinned one (MODEL_SHA256, or
    `expected_sha256` from the fetch script, which has just checked the
    download), whatever the file is called, before a byte of it is parsed:
    a model is code-like input (onnx_lite runs its graph), and the data folder
    is not a place to trust a file from. With no digest pinned the model is
    refused, unless `allow_unpinned` (a script run by hand on purpose).

    The file is read once, and the bytes whose digest is checked are the
    bytes parsed: reading it again by its path to parse it would parse
    whatever file was put there after the check (security review, 11 Dec
    2026)."""
    size = path.stat().st_size
    if not MODEL_MIN_BYTES <= size <= MODEL_MAX_BYTES:
        raise ValueError(f"model file size {size} out of range")
    data = _read_model(path)
    if not MODEL_MIN_BYTES <= len(data) <= MODEL_MAX_BYTES:
        raise ValueError(f"model file size {len(data)} out of range")
    digest = hashlib.sha256(data).hexdigest()
    want = str(expected_sha256 or MODEL_SHA256 or "").strip().lower()
    if want and digest != want:
        raise ValueError("model file does not match the pinned SHA-256")
    if not want and not allow_unpinned:
        raise ValueError("no SHA-256 is pinned for the voice model (scripts/fetch_voice_model.py)")
    kind = "model-" + digest[:12]
    try:
        import onnxruntime  # noqa: PLC0415 - optional: the app leaves it out
        session, engine = onnxruntime.InferenceSession(data, providers=["CPUExecutionProvider"]), "onnxruntime"
    except ImportError:
        from . import onnx_lite
        session, engine = onnx_lite.Session(data), "numpy"
    emb = OnnxEmbedder(session, kind)
    emb.engine = engine
    if not _self_test(emb):
        raise ValueError("model self-test failed")
    return emb


def default_embedder() -> Embedder:
    """The trained model when its file is here and passes the self-test,
    else the fallback measurement. Never raises."""
    with _LOCK:
        _STATUS.update(backend="spectral", engine="", model_present=False, model_file="", kind="spectral",
                       problem="")
        for path in _candidates():
            try:
                if not path.is_file():
                    continue
                _STATUS.update(model_present=True, model_file=path.name)
                emb = load_model(path)
                _STATUS.update(backend="model", engine=emb.engine, kind=emb.name)
                return emb
            except Exception as e:  # noqa: BLE001
                _STATUS["problem"] = f"{type(e).__name__}: {str(e)[:120]}"
        return SpectralEmbedder()


_MODEL: dict = {"emb": None, "checked": False}
_MODEL_LOCK = threading.Lock()


def model_embedder(refresh: bool = False):
    """The voice model, loaded once and kept (default_embedder's checks:
    the pinned file, its self-test), or None when it is not here or cannot
    be used. speakers.py measures a meeting with it only while "Recognise
    people by voice" is on. `refresh`: look again (the model has just been
    downloaded, or the setting turned on)."""
    with _MODEL_LOCK:
        if refresh or not _MODEL["checked"]:
            emb = default_embedder()
            _MODEL.update(emb=emb if isinstance(emb, OnnxEmbedder) else None, checked=True)
        return _MODEL["emb"]


def forget_model() -> None:
    """The next model_embedder() looks at the models folder again."""
    with _MODEL_LOCK:
        _MODEL.update(emb=None, checked=False)


def backend_status() -> dict:
    """Which voiceprint is in use: {"backend": "model"|"spectral", "engine":
    "onnxruntime"|"numpy"|"", "model_present", "model_file", "kind",
    "problem"} (as of the last default_embedder())."""
    with _LOCK:
        return dict(_STATUS)


def similarity(a, b) -> float:
    a, b = np.asarray(a, dtype=np.float32), np.asarray(b, dtype=np.float32)
    na, nb = float(np.linalg.norm(a)), float(np.linalg.norm(b))
    return float(a @ b / (na * nb)) if na and nb else 0.0
