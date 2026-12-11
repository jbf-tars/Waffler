"""Security review of what Waffler gained on 10-11 December 2026
(reports/security-11dec.md): the voice model's download and loading, Claude
reading a meeting while it is recorded, and the voice-print data. Each test
here failed before its fix. Fakes, made-up models and a temporary data folder
only: no network, no real data folder."""
import hashlib
import os
import subprocess
import sys
import threading
import time
import types

import numpy as np
import pytest

from src import claude_connector as cc
from src.meetings import onnx_lite as OL, people_memory as PM, speakers as S, voices as V
from tests.test_claude_live_meeting import LAST, call, home  # noqa: F401 - the fixture
from tests.test_onnx_lite import speaker_model
from tests.test_people_memory import meeting, speaker_of, store  # noqa: F401 - the fixture

posix_only = pytest.mark.skipif(os.name == "nt", reason="Windows keeps no process id in the lock file")


@pytest.fixture
def no_onnxruntime(monkeypatch):
    import builtins
    real = builtins.__import__

    def fake(name, *a, **k):
        if name == "onnxruntime":
            raise ImportError("not here")
        return real(name, *a, **k)
    monkeypatch.setattr(builtins, "__import__", fake)


def _tone():
    t = np.arange(2 * V.RATE) / V.RATE
    return (0.2 * np.sin(2 * np.pi * 150 * t) * (0.6 + 0.4 * np.sin(2 * np.pi * 4 * t) ** 2)).astype(np.float32)


# ── the voice model: the file whose digest was checked is the one parsed ────

def test_a_model_swapped_after_its_digest_was_taken_is_never_the_one_parsed(no_onnxruntime, monkeypatch):
    """voices.load_model took the SHA-256 of the file on one read and parsed
    the file again, by its path, on another: a file put in its place between
    the two was parsed unchecked. The model is now read once, and the bytes
    whose digest was checked are the bytes parsed."""
    monkeypatch.setattr(V, "MODEL_MIN_BYTES", 100)
    good, _ = speaker_model(seed=22)
    other, _ = speaker_model(seed=23)
    path = V.model_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(good)
    monkeypatch.setattr(V, "MODEL_SHA256", hashlib.sha256(good).hexdigest())

    class SwapOnceChecked:
        """A SHA-256 that, the moment its digest is read, has another model
        put where the checked one was."""

        def __init__(self, data=b""):
            self._h = hashlib.sha256(data)

        def update(self, data):
            self._h.update(data)

        def hexdigest(self):
            digest = self._h.hexdigest()
            path.write_bytes(other)
            return digest
    monkeypatch.setattr(V, "hashlib", types.SimpleNamespace(sha256=SwapOnceChecked))

    emb = V.load_model(path)
    want = V.OnnxEmbedder(OL.Session(good)).embed(_tone())
    swapped = V.OnnxEmbedder(OL.Session(other)).embed(_tone())
    assert not np.allclose(want, swapped, atol=1e-3)                 # the two models tell apart
    assert np.allclose(emb.embed(_tone()), want, atol=1e-5)
