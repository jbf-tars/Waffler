"""Running a speaker model with numpy alone (src/meetings/onnx_lite.py), and
the voice model's front end and loader (src/meetings/voices.py): the model
is found in the app's models folder, checked, run without onnxruntime, and
anything wrong falls back to the built-in measurement without raising.

Models here are built in the test (a small protobuf writer below) with the
shape WeSpeaker's ResNet exports have: filterbanks [1, frames, 80] in,
convolutions with a shortcut, mean and standard deviation over time, one
dense layer out. No model is downloaded."""
import struct

import numpy as np
import pytest

from src.meetings import onnx_lite as OL, voices as V

RATE = 16000


# ── a small protobuf writer ─────────────────────────────────────────────────

def _varint(v: int) -> bytes:
    v &= (1 << 64) - 1
    out = b""
    while True:
        b = v & 0x7F
        v >>= 7
        if v:
            out += bytes([b | 0x80])
        else:
            return out + bytes([b])


def _key(field, wire):
    return _varint((field << 3) | wire)


def _ld(field, payload: bytes) -> bytes:
    return _key(field, 2) + _varint(len(payload)) + payload


def _int(field, v):
    return _key(field, 0) + _varint(v)


def tensor(name, arr):
    arr = np.asarray(arr)
    dtype = {np.dtype(np.float32): 1, np.dtype(np.int64): 7}[arr.dtype]
    out = b"".join(_int(1, d) for d in arr.shape) + _int(2, dtype) + _ld(8, name.encode())
    return out + _ld(9, arr.astype(arr.dtype.newbyteorder("<")).tobytes())


def attr(name, value):
    out = _ld(1, name.encode())
    if isinstance(value, float):
        return out + _key(2, 5) + struct.pack("<f", value) + _int(20, 1)
    if isinstance(value, int):
        return out + _int(3, value) + _int(20, 2)
    if isinstance(value, np.ndarray):
        return out + _ld(5, tensor("", value)) + _int(20, 4)
    if isinstance(value, list):
        return out + _ld(8, b"".join(_varint(v) for v in value)) + _int(20, 7)   # packed ints
    raise TypeError(value)


def node(op, inputs, outputs, **attrs):
    out = b"".join(_ld(1, i.encode()) for i in inputs) + b"".join(_ld(2, o.encode()) for o in outputs)
    out += _ld(4, op.encode())
    return out + b"".join(_ld(5, attr(k, v)) for k, v in attrs.items())


def _tensor_type(dims, elem=1):
    """A TypeProto for a tensor (elem 1: float). Each dim is an int (fixed) or
    a str (named, any size). onnxruntime 1.20 refuses a graph input without
    one ("does not have type information", seen on Windows 8 Dec 2026); newer
    ones, and Waffler's own reader, only need the name."""
    shape = b"".join(_ld(1, _int(1, d) if isinstance(d, int) else _ld(2, d.encode())) for d in dims)
    return _ld(1, _int(1, elem) + _ld(2, shape))


def _value_info(spec) -> bytes:
    """A graph input or output: a name, or (name, dims) for a typed tensor."""
    if isinstance(spec, tuple):
        name, dims = spec
        return _ld(1, name.encode()) + _ld(2, _tensor_type(dims))
    return _ld(1, spec.encode())


def model(nodes, inits, inputs, outputs, opset=13):
    g = b"".join(_ld(1, n) for n in nodes) + _ld(2, b"g")
    g += b"".join(_ld(5, tensor(k, v)) for k, v in inits.items())
    g += b"".join(_ld(11, _value_info(i)) for i in inputs)
    g += b"".join(_ld(12, _ld(1, o.encode())) for o in outputs)
    return _int(1, 8) + _ld(8, _ld(1, b"") + _int(2, opset)) + _ld(7, g)


def speaker_model(seed=0, dim=16, opset=13):
    """A tiny ResNet-like speaker model, its weights, as WeSpeaker exports one."""
    rng = np.random.default_rng(seed)
    w = {"c1": rng.normal(0, 0.3, (4, 1, 3, 3)).astype(np.float32), "b1": rng.normal(0, 0.1, 4).astype(np.float32),
         "c2": rng.normal(0, 0.2, (8, 4, 3, 3)).astype(np.float32), "b2": rng.normal(0, 0.1, 8).astype(np.float32),
         "sc": rng.normal(0, 0.2, (8, 4, 1, 1)).astype(np.float32),
         "fc": rng.normal(0, 0.05, (dim, 2 * 8 * 40)).astype(np.float32), "fb": rng.normal(0, 0.1, dim).astype(np.float32),
         "ax1": np.array([1], dtype=np.int64), "axT": np.array([-1], dtype=np.int64),
         "two": np.array(2, dtype=np.int64), "one": np.array(1.0, dtype=np.float32),
         "eps": np.array(1e-7, dtype=np.float32), "idx": np.array(3, dtype=np.int64)}
    nodes = [
        node("Transpose", ["feats"], ["t"], perm=[0, 2, 1]),
        node("Unsqueeze", ["t", "ax1"], ["u"]) if opset >= 13 else node("Unsqueeze", ["t"], ["u"], axes=[1]),
        node("Conv", ["u", "c1", "b1"], ["x1"], kernel_shape=[3, 3], pads=[1, 1, 1, 1], strides=[1, 1]),
        node("Relu", ["x1"], ["r1"]),
        node("Conv", ["r1", "c2", "b2"], ["x2"], kernel_shape=[3, 3], pads=[1, 1, 1, 1], strides=[2, 2]),
        node("Relu", ["x2"], ["r2"]),
        node("Conv", ["r1", "sc"], ["s"], kernel_shape=[1, 1], strides=[2, 2]),
        node("Add", ["r2", "s"], ["a"]),
        node("Relu", ["a"], ["h"]),                                             # [1, 8, 40, T/2]
        node("ReduceMean", ["h"], ["mean_k"], axes=[-1], keepdims=1),
        node("Sub", ["h", "mean_k"], ["dev"]),
        node("Mul", ["dev", "dev"], ["sq"]),
        node("ReduceSum", ["sq", "axT"], ["ss"], keepdims=0) if opset >= 13
        else node("ReduceSum", ["sq"], ["ss"], axes=[-1], keepdims=0),
        node("Shape", ["h"], ["shp"]),
        node("Gather", ["shp", "idx"], ["nt"], axis=0),
        node("Sub", ["nt", "one_i"], ["nm1"]),
        node("Cast", ["nm1"], ["nm1f"], to=1),
        node("Div", ["ss", "nm1f"], ["var"]),
        node("Add", ["var", "eps"], ["var2"]),
        node("Sqrt", ["var2"], ["std"]),
        node("ReduceMean", ["h"], ["mean"], axes=[-1], keepdims=0),
        node("Flatten", ["mean"], ["mf"], axis=1),
        node("Flatten", ["std"], ["sf"], axis=1),
        node("Concat", ["mf", "sf"], ["stats"], axis=1),
        node("Gemm", ["stats", "fc", "fb"], ["embs"], transB=1),
    ]
    w["one_i"] = np.array(1, dtype=np.int64)
    inits = {k: v for k, v in w.items() if k not in ("two", "one")}
    return model(nodes, inits, [("feats", ["batch", "frames", 80])], ["embs"], opset), w


def _conv_ref(x, w, b=None, stride=1, pad=0):
    """Plain loops: the definition of a 2-D convolution."""
    x = np.pad(x, ((0, 0), (0, 0), (pad, pad), (pad, pad)))
    N, C, H, W = x.shape
    M, _, kh, kw = w.shape
    Ho, Wo = (H - kh) // stride + 1, (W - kw) // stride + 1
    out = np.zeros((N, M, Ho, Wo))
    for i in range(Ho):
        for j in range(Wo):
            patch = x[:, :, i * stride:i * stride + kh, j * stride:j * stride + kw]
            out[:, :, i, j] = np.tensordot(patch, w, axes=([1, 2, 3], [1, 2, 3]))
    return out + (b[None, :, None, None] if b is not None else 0)


def reference(feats, w):
    x = feats.transpose(0, 2, 1)[:, None]
    r1 = np.maximum(_conv_ref(x, w["c1"], w["b1"], 1, 1), 0)
    r2 = np.maximum(_conv_ref(r1, w["c2"], w["b2"], 2, 1), 0)
    h = np.maximum(r2 + _conv_ref(r1, w["sc"], None, 2, 0), 0)
    mean = h.mean(-1)
    std = np.sqrt(h.var(-1, ddof=1) + 1e-7)
    stats = np.concatenate([mean.reshape(1, -1), std.reshape(1, -1)], 1)
    return stats @ w["fc"].T + w["fb"]


# ── the runner ──────────────────────────────────────────────────────────────

def test_a_speaker_model_runs_and_matches_the_definition():
    data, w = speaker_model()
    sess = OL.Session(data)
    assert [i.name for i in sess.get_inputs()] == ["feats"]
    feats = np.random.default_rng(1).normal(0, 1, (1, 37, 80)).astype(np.float32)
    got = sess.run(None, {"feats": feats})[0]
    assert got.shape == (1, 16)
    assert np.allclose(got, reference(feats, w), atol=1e-3)


def test_any_length_of_speech_runs():
    data, w = speaker_model(seed=2)
    sess = OL.Session(data)
    for frames in (12, 101, 250):
        feats = np.random.default_rng(frames).normal(0, 1, (1, frames, 80)).astype(np.float32)
        assert np.allclose(sess.run(None, {"feats": feats})[0], reference(feats, w), atol=1e-3)


def test_the_same_model_saved_with_axes_as_attributes_runs_too():
    data, w = speaker_model(seed=3, opset=11)                     # older exports: axes are attributes
    sess = OL.Session(data)
    assert sess.model["opset"] == 11
    feats = np.random.default_rng(3).normal(0, 1, (1, 30, 80)).astype(np.float32)
    assert np.allclose(sess.run(None, {"feats": feats})[0], reference(feats, w), atol=1e-3)


@pytest.mark.parametrize("stride,pad,dil", [(1, 1, 1), (2, 1, 1), (1, 0, 2), (3, 2, 1)])
def test_convolution_matches_torch_when_it_is_here(stride, pad, dil):
    torch = pytest.importorskip("torch")
    rng = np.random.default_rng(stride * 10 + pad)
    x = rng.normal(0, 1, (1, 3, 11, 17)).astype(np.float32)
    w = rng.normal(0, 1, (5, 3, 3, 3)).astype(np.float32)
    b = rng.normal(0, 1, 5).astype(np.float32)
    want = torch.nn.functional.conv2d(torch.tensor(x), torch.tensor(w), torch.tensor(b), stride=stride,
                                      padding=pad, dilation=dil).numpy()
    got = OL._conv(x, w, b, strides=[stride, stride], pads=[pad] * 4, dilations=[dil, dil])
    assert got.shape == want.shape and np.allclose(got, want, atol=1e-4)


def test_an_operation_it_does_not_know_is_refused_up_front():
    data = model([node("NonMaxSuppression", ["x"], ["y"])], {}, ["x"], ["y"])
    with pytest.raises(OL.Unsupported):
        OL.Session(data)


def test_a_file_that_is_not_a_model_is_refused():
    with pytest.raises(OL.Unsupported):
        OL.Session(b"\xff\xff\xff\xff not a model")


def test_common_operations_behave_as_numpy():
    rng = np.random.default_rng(5)
    x = rng.normal(0, 1, (2, 3, 4)).astype(np.float32)
    run = lambda op, args, **a: OL._run_node({"op": op, "attrs": a, "outputs": ["y"]}, args, 13)[0]  # noqa: E731
    assert np.allclose(run("Softmax", [x], axis=-1).sum(-1), 1)
    assert run("Slice", [x, np.array([1]), np.array([3]), np.array([2])]).shape == (2, 3, 2)
    assert run("Reshape", [x, np.array([0, -1])]).shape == (2, 12)
    assert run("Squeeze", [x[:, :1], np.array([1])]).shape == (2, 4)
    assert run("Expand", [np.ones((1, 4), np.float32), np.array([3, 1])]).shape == (3, 4)
    assert run("Pad", [x, np.array([0, 0, 1, 0, 0, 1])]).shape == (2, 3, 6)
    assert np.allclose(run("Erf", [np.array([0.5], np.float32)]), [0.5205], atol=1e-3)
    assert run("ConstantOfShape", [np.array([2, 2])], value=np.array([3.0], np.float32)).tolist() == [[3, 3], [3, 3]]


# ── the front end ───────────────────────────────────────────────────────────

def test_kaldi_filterbanks_have_kaldis_frames_and_bands():
    audio = np.random.default_rng(0).normal(0, 0.1, RATE).astype(np.float32)
    f = V.kaldi_fbank(audio)
    assert f.shape == (1 + (RATE - 400) // 160, 80)
    assert np.allclose(f.mean(axis=0), 0, atol=1e-4)             # each band's average taken off
    banks = V._kaldi_banks(80)
    assert banks.shape == (80, 257) and banks[:, -1].sum() == 0
    centres = banks.argmax(axis=1) * RATE / 512
    assert 20 < centres[0] < 120 and 7000 < centres[-1] < 8000 and np.all(np.diff(centres) >= 0)
    assert V.kaldi_fbank(np.zeros(100, np.float32)).shape == (0, 80)


def test_a_low_tone_then_a_high_one_shows_in_their_bands():
    t = np.arange(RATE) / RATE
    audio = np.where(t < 0.5, np.sin(2 * np.pi * 500 * t), np.sin(2 * np.pi * 3000 * t)).astype(np.float32) * 0.3
    f = V.kaldi_fbank(audio)
    banks = V._kaldi_banks(80)
    low, high = banks[:, int(500 * 512 / RATE)].argmax(), banks[:, int(3000 * 512 / RATE)].argmax()
    first, second = f[:40], f[-40:]
    assert first[:, low].mean() > 0 > second[:, low].mean()
    assert second[:, high].mean() > 0 > first[:, high].mean()


# ── the model in the app's models folder ────────────────────────────────────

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


def _install(data):
    path = V.model_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def test_without_a_model_the_built_in_measurement_is_used():
    emb = V.default_embedder()
    assert isinstance(emb, V.SpectralEmbedder)
    s = V.backend_status()
    assert s["backend"] == "spectral" and not s["model_present"] and s["problem"] == ""


def test_a_model_in_the_models_folder_is_used_without_onnxruntime(no_onnxruntime, monkeypatch):
    import hashlib
    data, _ = speaker_model(seed=4)
    path = _install(data)
    monkeypatch.setattr(V, "MODEL_SHA256", hashlib.sha256(data).hexdigest())     # its digest is the pinned one
    assert path.parent.name == "voice" and path.parent.parent.name == "models"
    emb = V.default_embedder()
    assert isinstance(emb, V.OnnxEmbedder) and emb.engine == "numpy" and emb.name.startswith("model-")
    s = V.backend_status()
    assert s["backend"] == "model" and s["engine"] == "numpy" and s["kind"] == emb.name
    t = np.arange(2 * RATE) / RATE
    v = emb.embed((0.2 * np.sin(2 * np.pi * 180 * t)).astype(np.float32))
    assert v.shape == (16,) and abs(float(np.linalg.norm(v)) - 1) < 1e-5


def test_a_broken_model_file_falls_back_without_raising(no_onnxruntime):
    _install(b"\x00" * 5000)
    emb = V.default_embedder()
    assert isinstance(emb, V.SpectralEmbedder)
    s = V.backend_status()
    assert s["model_present"] and s["backend"] == "spectral" and s["problem"]


def test_a_model_that_does_not_match_the_pinned_digest_is_not_used(no_onnxruntime, monkeypatch):
    data, _ = speaker_model(seed=5)
    _install(data)
    monkeypatch.setattr(V, "MODEL_SHA256", "0" * 64)
    assert isinstance(V.default_embedder(), V.SpectralEmbedder)
    assert "SHA-256" in V.backend_status()["problem"]


def test_the_calibration_measured_for_the_pinned_model_is_used_never_one_in_the_data_folder(no_onnxruntime):
    import json
    from src.meetings import people_memory as PM
    data, _ = speaker_model(seed=6)
    path = _install(data)
    path.with_suffix(".calibration.json").write_text(json.dumps({"centre": 0.31, "slope": 35.0, "nonsense": "x"}))
    shipped = json.loads((V._shipped(V.CALIBRATION_FILE)[0]).read_text(encoding="utf-8"))
    cal = PM.calibration(V.pinned_kind())
    assert cal["centre"] == shipped["centre"] and cal["slope"] == shipped["slope"] and cal["floor"] == shipped["floor"]
    other = PM.calibration("model-abc")                     # another model's kind: the rules, not the file beside it
    assert other["centre"] == PM.CALIBRATION["model"]["centre"] and other["slope"] == PM.CALIBRATION["model"]["slope"]