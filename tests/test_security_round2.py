"""Security review, round two (8 December 2026, reports/security-round2.md):
the attacks tried on the code merged on 7-8 December, pinned so they stay
refused. Fakes, made-up models and a temporary data folder only: no device,
no provider, no clipboard, no download, no real data folder."""
import hashlib
import json
import re
import sys
import time
import unicodedata
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

import loose_ends as LE  # noqa: E402
import loose_ends_store as ST  # noqa: E402
import meeting_notice as MN  # noqa: E402
from data_paths import data_file  # noqa: E402
from meetings.paths import audio_dir  # noqa: E402
from src.meetings import onnx_lite as OL, voices as V  # noqa: E402
from test_free_meetings import call, ctl, machine  # noqa: E402,F401
from test_onnx_lite import model, node, speaker_model  # noqa: E402

RATE = 16000


# ── the Meetings page's clip route (GET /notes/<id>/clip) ───────────────────

def test_a_clip_is_only_a_known_meetings_audio_and_only_a_short_stretch(machine, ctl):
    svc = ctl._svc()
    nid = svc.store.create_note()["id"]
    sf.write(str(audio_dir(nid) / "s01_000000000_mic.flac"), np.full(RATE * 60, 0.3, np.float32), RATE,
             format="FLAC", subtype="PCM_16")
    for bad_id in ("..", "%2e%2e", "..%2F..%2Fetc", f"{nid}%2F..", "", "a" * 65):
        r = call(ctl, "GET", f"/notes/{bad_id}/clip?start=1&end=5&source=mic")
        assert r["status"] == 404, bad_id
    for bad in ("start=nan&end=5", "start=0&end=inf", "start=-1&end=5", "start=0&end=1e300",
                "start=5&end=5", "start=x&end=5"):
        assert call(ctl, "GET", f"/notes/{nid}/clip?{bad}&source=mic")["status"] == 400, bad
    assert call(ctl, "GET", f"/notes/{nid}/clip?start=0&end=5&source=..%2Fmic")["status"] == 400
    r = call(ctl, "GET", f"/notes/{nid}/clip?start=0&end=172000&source=mic")
    assert r["status"] == 200 and r["body"]["end_s"] - r["body"]["start_s"] <= 45.0    # never more than 45 s
    svc.store.delete_note(nid) if hasattr(svc.store, "delete_note") else call(ctl, "DELETE", f"/notes/{nid}")
    assert call(ctl, "GET", f"/notes/{nid}/clip?start=0&end=5&source=mic")["status"] == 404


def test_the_desktop_listens_on_no_new_socket():
    """The page reaches Python through pywebview's bridge, never a server: the
    only listeners are the ones reviewed on 7 December (the Granola sign-in's
    one-shot callback on 127.0.0.1 and the local writing model's port probe)."""
    listener = re.compile(r"HTTPServer\(|serve_forever|socketserver|create_server\(|\.listen\(|\.bind\(\(")
    found = sorted(str(p.relative_to(ROOT)) for p in list((ROOT / "src").rglob("*.py")) + [ROOT / "app.py"]
                   if listener.search(p.read_text(encoding="utf-8", errors="replace")))
    assert found == ["src/local_llm_server.py", "src/meetings/granola_import.py"]


# ── the voice model: only the pinned file, and never a bomb ─────────────────

@pytest.fixture
def no_onnxruntime(monkeypatch):
    import builtins
    real = builtins.__import__

    def fake(name, *a, **k):
        if name == "onnxruntime":
            raise ImportError("not here")
        return real(name, *a, **k)
    monkeypatch.setattr(builtins, "__import__", fake)
    monkeypatch.setattr(V, "MODEL_MIN_BYTES", 100)


def _put(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def test_a_model_file_is_used_only_when_its_digest_is_the_pinned_one_whatever_its_name(no_onnxruntime, monkeypatch):
    from src.meetings import paths
    data, _ = speaker_model(seed=11)
    digest = hashlib.sha256(data).hexdigest()
    _put(V.model_path(), data)
    assert isinstance(V.default_embedder(), V.SpectralEmbedder)               # nothing pinned: not used
    assert "pinned" in V.backend_status()["problem"]
    monkeypatch.setattr(V, "MODEL_SHA256", digest)
    assert isinstance(V.default_embedder(), V.OnnxEmbedder)                   # the pinned file: used
    V.model_path().unlink()
    legacy = _put(paths.data_dir() / "models" / V.LEGACY_FILE, speaker_model(seed=12)[0])
    assert isinstance(V.default_embedder(), V.SpectralEmbedder)               # an older name is no way round it
    assert "SHA-256" in V.backend_status()["problem"]
    legacy.write_bytes(data)
    assert isinstance(V.default_embedder(), V.OnnxEmbedder)
    monkeypatch.setattr(V, "MODEL_SHA256", "")
    with pytest.raises(ValueError):
        V.load_model(legacy)
    assert V.load_model(legacy, expected_sha256=digest).name == "model-" + digest[:12]   # the fetch script's way
    assert V.load_model(legacy, allow_unpinned=True).name.startswith("model-")           # a script run by hand


def _graph(nodes, inits):
    """A graph that ignores its input and answers 16 numbers, as the self-test wants."""
    tail = [node("Flatten", ["feats"], ["f"], axis=1), node("ReduceMean", ["f"], ["fm"], keepdims=1),
            node("Expand", ["fm", "sixteen"], ["embs"])]
    return model(nodes + tail, {**inits, "sixteen": np.array([16], np.int64)}, ["feats"], ["embs"])


_FEEDS = {"feats": np.zeros((1, 20, 80), np.float32)}
_I64 = np.int64


@pytest.mark.parametrize("name,nodes,inits", [
    ("ConstantOfShape: 1.4 GB from 270 bytes",
     [node("ConstantOfShape", ["s"], ["big"])], {"s": np.array([350_000_000], _I64)}),
    ("Expand to a huge shape",
     [node("ConstantOfShape", ["one"], ["x"]), node("Expand", ["x", "s"], ["big"])],
     {"one": np.array([1], _I64), "s": np.array([200_000, 2_000], _I64)}),
    ("Range of a billion",
     [node("Range", ["a", "b", "c"], ["big"])],
     {"a": np.array(0, _I64), "b": np.array(1_000_000_000, _I64), "c": np.array(1, _I64)}),
    ("broadcasting a column and a row",
     [node("ConstantOfShape", ["r"], ["row"]), node("ConstantOfShape", ["c"], ["col"]),
      node("Add", ["row", "col"], ["big"])],
     {"r": np.array([1, 100_000], _I64), "c": np.array([100_000, 1], _I64)}),
    ("Pad by millions",
     [node("ConstantOfShape", ["one"], ["x"]), node("Pad", ["x", "p"], ["big"])],
     {"one": np.array([4, 4], _I64), "p": np.array([0, 0, 50_000, 50_000], _I64)}),
    ("a convolution window of 300 x 300 (371 bytes ran for good)",
     [node("ConstantOfShape", ["xs"], ["x"]), node("ConstantOfShape", ["ws"], ["w"]), node("Conv", ["x", "w"], ["y"])],
     {"xs": np.array([1, 1, 1200, 1200], _I64), "ws": np.array([1, 1, 300, 300], _I64)}),
    ("convolutions within the window limit, one after another past the work limit",
     [node("ConstantOfShape", ["xs"], ["x"]), node("ConstantOfShape", ["ws"], ["w"])]
     + [node("Conv", ["x", "w"], [f"y{i}"]) for i in range(40)],
     {"xs": np.array([1, 64, 1024, 1024], _I64), "ws": np.array([64, 64, 3, 3], _I64)}),
])
def test_a_hostile_graph_cannot_take_the_memory_or_a_processor(name, nodes, inits):
    started = time.monotonic()
    with pytest.raises(OL.Unsupported):
        OL.Session(_graph(nodes, inits)).run(None, _FEEDS)
    assert time.monotonic() - started < 3.0, name


def test_a_hostile_file_is_refused_while_it_is_read():
    def ld(field, payload):
        from test_onnx_lite import _ld
        return _ld(field, payload)
    from test_onnx_lite import _int
    many_dims = ld(1, b"\x01" * 2_000_000) + _int(2, 1) + ld(8, b"w") + ld(9, b"\x00" * 4)
    many_floats = _int(1, 3_000_000) + _int(2, 1) + ld(8, b"w") + ld(4, b"\x00" * 12_000_000)
    for tensor in (many_dims, many_floats):
        data = _int(1, 8) + ld(8, ld(1, b"") + _int(2, 13)) + ld(7, ld(5, tensor) + ld(11, ld(1, b"x")))
        started = time.monotonic()
        with pytest.raises(OL.Unsupported):
            OL.Session(data)
        assert time.monotonic() - started < 2.0
    one_node = ld(1, node("Relu", ["x"], ["x"]))
    data = _int(1, 8) + ld(8, ld(1, b"") + _int(2, 13)) + ld(7, one_node * (OL.MAX_NODES + 1))
    with pytest.raises(OL.Unsupported):
        OL.Session(data)


def test_the_real_speaker_model_fits_well_inside_the_limits():
    """WeSpeaker ResNet34 (32 channels, blocks 3-4-6-3) on 8 s of speech, by
    the same arithmetic the runner uses: at least twice under every limit."""
    frames = int(V.MODEL_MAX_S * 100) - 2
    work, biggest = 0, 0

    def conv(c, m, h, w, k, s, p):
        nonlocal work, biggest
        b, cost = OL._window_cost((1, c, h, w), (k, k), [p] * 4, [s, s], None, m)
        work, biggest = work + cost + 3 * b, max(biggest, b)
        return (h + 2 * p - k) // s + 1, (w + 2 * p - k) // s + 1
    h, w = conv(1, 32, 80, frames, 3, 1, 1)
    c = 32
    for m, blocks, s in ((32, 3, 1), (64, 4, 2), (128, 6, 2), (256, 3, 2)):
        for i in range(blocks):
            st = s if i == 0 else 1
            ho, wo = conv(c, m, h, w, 3, st, 1)
            conv(m, m, ho, wo, 3, 1, 1)
            if st != 1 or c != m:
                conv(c, m, h, w, 1, st, 0)
            h, w, c = ho, wo, m
    assert work * 2 < OL.MAX_WORK and biggest * 2 < OL.MAX_ELEMENTS and 9 <= OL.MAX_KERNEL


def test_a_small_speaker_model_still_runs_under_the_limits():
    data, _ = speaker_model(seed=13)
    out = OL.Session(data).run(None, {"feats": np.random.default_rng(1).normal(0, 1, (1, 798, 80)).astype(np.float32)})
    assert out[0].shape == (1, 16) and np.all(np.isfinite(out[0]))
