"""The voice model the owner said yes to (10 Dec 2026): WeSpeaker ResNet34-LM,
pinned to one commit and one file (size and SHA-256), so Waffler uses exactly
that file and nothing else. No test downloads anything: the real file is used
only when WAFFLER_TEST_VOICE_MODEL names a copy on this computer (it is never
in git), else those tests skip and a small model built in the test stands in."""
import hashlib
import importlib.util
import os
import re
from pathlib import Path

import numpy as np
import pytest

from src.meetings import voices as V
from tests.test_onnx_lite import speaker_model

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("_fetch_voice_model_pins", ROOT / "scripts" / "fetch_voice_model.py")
F = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(F)

COMMIT = "f0c48c298fd835726c27956a5d617bad7115627e"
DIGEST = "7bb2f06e9df17cdf1ef14ee8a15ab08ed28e8d0ef5054ee135741560df2ec068"
SIZE = 26_530_309
REAL = os.environ.get("WAFFLER_TEST_VOICE_MODEL", "")


@pytest.fixture
def no_onnxruntime(monkeypatch):
    import builtins
    real = builtins.__import__

    def fake(name, *a, **k):
        if name == "onnxruntime":
            raise ImportError("not here")
        return real(name, *a, **k)
    monkeypatch.setattr(builtins, "__import__", fake)


# ── one commit, one file ────────────────────────────────────────────────────

def test_the_fetch_script_asks_for_one_commit_of_the_repository_never_a_branch():
    assert re.fullmatch(r"[0-9a-f]{40}", F.REVISION) and F.REVISION == COMMIT
    assert F.URL == ("https://huggingface.co/Wespeaker/wespeaker-voxceleb-resnet34-LM/resolve/"
                     f"{COMMIT}/voxceleb_resnet34_LM.onnx")
    assert "/resolve/main/" not in F.URL


def test_the_digest_and_size_are_pinned_in_both_places_alike():
    assert F.EXPECTED_SHA256 == V.MODEL_SHA256 == DIGEST
    assert F.EXPECTED_SIZE == V.MODEL_BYTES == SIZE
    assert V.MODEL_URL == F.URL
    assert V.MODEL_MIN_BYTES <= SIZE <= V.MODEL_MAX_BYTES


def test_any_other_file_is_refused_before_it_is_parsed(no_onnxruntime, monkeypatch):
    monkeypatch.setattr(V, "MODEL_MIN_BYTES", 100)
    data, _ = speaker_model(seed=21)
    path = V.model_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    parsed = []
    monkeypatch.setattr("src.meetings.onnx_lite.load", lambda *a, **k: parsed.append(1))
    with pytest.raises(ValueError, match="pinned"):
        V.load_model(path)
    assert parsed == []
    assert isinstance(V.default_embedder(), V.SpectralEmbedder)
    assert "pinned" in V.backend_status()["problem"]


# ── the real file, when a copy is on this computer ──────────────────────────

needs_real = pytest.mark.skipif(not (REAL and Path(REAL).is_file()),
                                reason="WAFFLER_TEST_VOICE_MODEL does not name the voice model here")


@needs_real
def test_the_real_file_is_the_pinned_one_and_runs_with_the_bounded_reader(no_onnxruntime):
    path = Path(REAL)
    assert path.stat().st_size == SIZE
    assert hashlib.sha256(path.read_bytes()).hexdigest() == DIGEST
    emb = V.load_model(path)
    assert emb.engine == "numpy" and emb.name == "model-" + DIGEST[:12]
    t = np.arange(3 * V.RATE) / V.RATE
    voice = (0.2 * np.sin(2 * np.pi * 150 * t) * (0.6 + 0.4 * np.sin(2 * np.pi * 4 * t) ** 2)).astype(np.float32)
    a, b = emb.embed(voice), emb.embed(voice)
    assert a.shape == (256,) and np.allclose(a, b) and abs(float(np.linalg.norm(a)) - 1) < 1e-5


def test_the_third_party_notices_credit_the_model_with_its_licence():
    text = (ROOT / "THIRD-PARTY-NOTICES.txt").read_text(encoding="utf-8")
    entry = text[text.index("WeSpeaker ResNet34-LM voice model"):][:1200]
    for needle in (COMMIT, DIGEST, "26,530,309 bytes", "CC BY 4.0", "creativecommons.org/licenses/by/4.0",
                   "github.com/wenet-e2e/wespeaker", "VoxCeleb", "Recognise people by voice"):
        assert needle in entry, needle
    assert "Creative Commons Attribution 4.0" in F.NOTICE and COMMIT in F.NOTICE and DIGEST in F.NOTICE
