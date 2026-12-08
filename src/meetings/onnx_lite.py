"""Running a small ONNX model with numpy alone.

Waffler's app leaves onnxruntime out (85 MB, Waffler_mac.spec). The one
ONNX model the meetings engine may use is a speaker model (WeSpeaker
ResNet34, about 26 MB: convolutions, batch norms, additions, a statistics
pooling and one dense layer), so this module reads the file and runs its
graph node by node with numpy. It is not a general ONNX runtime: it knows
the operations such models are exported with (OPS) and raises Unsupported
for anything else, and voices.py then falls back to its own measurement.

The file format is protobuf; only the fields a model needs are decoded
(_Reader). Data stored outside the file ("external data") is refused.
Runs on the float32 BLAS numpy ships with; convolutions are sums of
shifted matrix products (no im2col copy), so memory stays near the size
of one layer's output.

`Session(path_or_bytes)` has the two methods voices.OnnxEmbedder uses from
onnxruntime's InferenceSession: `get_inputs()` and `run(None, feeds)`.
"""
from __future__ import annotations

import math
import struct
from pathlib import Path

import numpy as np

MAX_BYTES = 200 * 1024 * 1024
# A broken or hostile file must not take the computer's memory, or a
# processor for ever: a 270-byte graph once asked for 1.4 GB on every
# voiceprint, and a 371-byte one ran for good (security review, 8 Dec 2026).
# The app parses a model only once its SHA-256 is the pinned one
# (voices.load_model); these limits hold for any file all the same. For
# scale, WeSpeaker's ResNet34 on 8 s of speech (voices.MODEL_MAX_S) is a few
# hundred operations, about 2 million numbers in its largest layer and about
# 19 billion multiply-adds.
MAX_ELEMENTS = 64 * 1024 * 1024        # numbers in any one tensor (256 MB of float32)
MAX_WORK = 60_000_000_000              # multiply-adds, copies and numbers made in one run
MAX_KERNEL = 256                       # a convolution's or pool's window (kh * kw); speaker models use 3x3
MAX_NODES = 20_000                     # operations in one graph
MAX_LISTED = 1_000_000                 # numbers written out one by one, not as raw bytes (shapes, constants)
MAX_DIMS = 64                          # numpy's own limit on a tensor's rank


class Unsupported(Exception):
    """The model uses something this runner does not do."""


def _room(have: int, more: int) -> None:
    """A tensor or attribute written out number by number may hold at most
    MAX_LISTED: checked before the numbers are decoded into Python objects."""
    if have + more > MAX_LISTED:
        raise Unsupported("too many numbers written out")


# ── protobuf ────────────────────────────────────────────────────────────────

class _Reader:
    """Protobuf wire format: (field number, wire type, value) triples."""

    def __init__(self, data: bytes):
        self.data = memoryview(data)

    def fields(self):
        d, i, n = self.data, 0, len(self.data)
        while i < n:
            key, i = _varint(d, i)
            field, wire = key >> 3, key & 7
            if wire == 0:
                value, i = _varint(d, i)
            elif wire == 1:
                value, i = bytes(d[i:i + 8]), i + 8
            elif wire == 2:
                size, i = _varint(d, i)
                if i + size > n:
                    raise Unsupported("truncated field")
                value, i = d[i:i + size], i + size
            elif wire == 5:
                value, i = bytes(d[i:i + 4]), i + 4
            else:
                raise Unsupported(f"wire type {wire}")
            yield field, wire, value


def _varint(d, i: int) -> tuple[int, int]:
    shift = result = 0
    while True:
        if i >= len(d):
            raise Unsupported("truncated varint")
        b = d[i]
        i += 1
        result |= (b & 0x7F) << shift
        if not b & 0x80:
            return result, i
        shift += 7
        if shift > 70:
            raise Unsupported("bad varint")


def _signed(v: int) -> int:
    return v - (1 << 64) if v >= 1 << 63 else v


def _packed_varints(value) -> list[int]:
    out, i, d = [], 0, value
    while i < len(d):
        v, i = _varint(d, i)
        out.append(_signed(v))
    return out


def _str(value) -> str:
    return bytes(value).decode("utf-8", "replace")


_DTYPES = {1: np.float32, 2: np.uint8, 3: np.int8, 5: np.int16, 6: np.int32, 7: np.int64, 9: np.bool_,
           10: np.float16, 11: np.float64, 12: np.uint32, 13: np.uint64}


def _tensor(buf) -> tuple[str, np.ndarray]:
    dims, dtype, raw, name = [], 1, None, ""
    floats, int32s, int64s, doubles = [], [], [], []
    for f, w, v in _Reader(buf).fields():
        if f == 1:
            if len(dims) + (len(v) if w == 2 else 1) > MAX_DIMS * 10:
                raise Unsupported("too many dimensions")
            dims += _packed_varints(v) if w == 2 else [_signed(v)]
        elif f == 2:
            dtype = v
        elif f == 4:
            _room(len(floats), len(v) // 4 if w == 2 else 1)
            floats += list(np.frombuffer(bytes(v), "<f4")) if w == 2 else [struct.unpack("<f", v)[0]]
        elif f == 5:
            _room(len(int32s), len(v) if w == 2 else 1)
            int32s += _packed_varints(v) if w == 2 else [_signed(v)]
        elif f == 7:
            _room(len(int64s), len(v) if w == 2 else 1)
            int64s += _packed_varints(v) if w == 2 else [_signed(v)]
        elif f == 8:
            name = _str(v)
        elif f == 9:
            raw = bytes(v)
        elif f == 10:
            _room(len(doubles), len(v) // 8 if w == 2 else 1)
            doubles += list(np.frombuffer(bytes(v), "<f8")) if w == 2 else [struct.unpack("<d", v)[0]]
        elif f == 14 and v == 1:
            raise Unsupported("external data")
    if len(dims) > MAX_DIMS:
        raise Unsupported("too many dimensions")
    if dims and _size(dims) > MAX_ELEMENTS:
        raise Unsupported("a tensor too large")
    if dtype not in _DTYPES:
        raise Unsupported(f"tensor type {dtype}")
    dt = np.dtype(_DTYPES[dtype]).newbyteorder("<")
    if raw is not None:
        arr = np.frombuffer(raw, dtype=dt).copy()
    elif dtype == 1:
        arr = np.array(floats, dtype=np.float32)
    elif dtype == 11:
        arr = np.array(doubles, dtype=np.float64)
    elif dtype == 7:
        arr = np.array(int64s, dtype=np.int64)
    else:
        arr = np.array(int32s, dtype=np.int64).astype(_DTYPES[dtype])
    return name, arr.astype(_DTYPES[dtype]).reshape([int(x) for x in dims]) if dims else arr.reshape(())


def _attribute(buf) -> tuple[str, object]:
    name, typ, val = "", 0, {}
    ints, floats = [], []
    for f, w, v in _Reader(buf).fields():
        if f == 1:
            name = _str(v)
        elif f == 20:
            typ = v
        elif f == 2:
            val["f"] = struct.unpack("<f", v)[0]
        elif f == 3:
            val["i"] = _signed(v)
        elif f == 4:
            val["s"] = bytes(v)
        elif f == 5:
            val["t"] = _tensor(v)[1]
        elif f == 6:
            val["g"] = True
        elif f == 7:
            _room(len(floats), len(v) // 4 if w == 2 else 1)
            floats += list(np.frombuffer(bytes(v), "<f4")) if w == 2 else [struct.unpack("<f", v)[0]]
        elif f == 8:
            _room(len(ints), len(v) if w == 2 else 1)
            ints += _packed_varints(v) if w == 2 else [_signed(v)]
    if "g" in val:
        raise Unsupported(f"graph attribute {name}")
    # AttributeType: FLOAT 1, INT 2, STRING 3, TENSOR 4, FLOATS 6, INTS 7
    if typ == 6 or (floats and not typ):
        return name, [float(x) for x in floats]
    if typ == 7 or (ints and not typ):
        return name, [int(x) for x in ints]
    for k in ("f", "i", "s", "t"):
        if k in val:
            return name, val[k]
    return name, [] if typ in (6, 7) else None


def _node(buf) -> dict:
    node = {"inputs": [], "outputs": [], "op": "", "attrs": {}, "domain": ""}
    for f, _, v in _Reader(buf).fields():
        if f == 1:
            node["inputs"].append(_str(v))
        elif f == 2:
            node["outputs"].append(_str(v))
        elif f == 4:
            node["op"] = _str(v)
        elif f == 5:
            k, a = _attribute(v)
            node["attrs"][k] = a
        elif f == 7:
            node["domain"] = _str(v)
    return node


def _value_name(buf) -> str:
    for f, _, v in _Reader(buf).fields():
        if f == 1:
            return _str(v)
    return ""


def load(data: bytes) -> dict:
    """{"nodes", "init", "inputs", "outputs", "opset"} from a model file's bytes."""
    graph, opset = None, 0
    for f, _, v in _Reader(data).fields():
        if f == 7:
            graph = v
        elif f == 8:
            dom, ver = "", 0
            for g, _, x in _Reader(v).fields():
                if g == 1:
                    dom = _str(x)
                elif g == 2:
                    ver = x
            if dom in ("", "ai.onnx"):
                opset = max(opset, ver)
    if graph is None:
        raise Unsupported("no graph")
    nodes, init, inputs, outputs = [], {}, [], []
    for f, _, v in _Reader(graph).fields():
        if f == 1:
            if len(nodes) >= MAX_NODES:
                raise Unsupported("too many operations")
            nodes.append(_node(v))
        elif f == 5:
            name, arr = _tensor(v)
            init[name] = arr
        elif f == 11:
            inputs.append(_value_name(v))
        elif f == 12:
            outputs.append(_value_name(v))
        elif f == 15:
            raise Unsupported("sparse initializer")
    for n in nodes:
        if n["domain"] not in ("", "ai.onnx"):
            raise Unsupported(f"operator domain {n['domain']}")
        if n["op"] not in OPS:
            raise Unsupported(f"operator {n['op']}")
    return {"nodes": nodes, "init": init, "inputs": [i for i in inputs if i not in init],
            "outputs": outputs, "opset": opset or 13}


# ── operations ──────────────────────────────────────────────────────────────

def _conv(x, w, b=None, strides=None, pads=None, dilations=None, group=1, auto_pad="NOTSET", **_):
    if group != 1:
        raise Unsupported("grouped convolution")
    one_d = x.ndim == 3
    if one_d:
        x, w = x[:, :, None, :], w[:, :, None, :]
    if x.ndim != 4:
        raise Unsupported("convolution of this rank")
    kh, kw = w.shape[2], w.shape[3]
    sh, sw = (strides or [1, 1])[-2:] if not one_d else (1, (strides or [1])[0])
    dh, dw = (dilations or [1, 1])[-2:] if not one_d else (1, (dilations or [1])[0])
    if auto_pad not in ("NOTSET", b"NOTSET", "VALID", b"VALID"):
        raise Unsupported("auto_pad")
    p = pads or [0] * (2 if one_d else 4)
    if one_d:
        p = [0, p[0], 0, p[1]]
    x = np.pad(x, ((0, 0), (0, 0), (p[0], p[2]), (p[1], p[3])))
    N, C, H, W = x.shape
    Ho = (H - dh * (kh - 1) - 1) // sh + 1
    Wo = (W - dw * (kw - 1) - 1) // sw + 1
    M = w.shape[0]
    out = np.zeros((N, M, Ho * Wo), dtype=np.float32)
    w = w.astype(np.float32)
    for i in range(kh):
        for j in range(kw):
            patch = x[:, :, i * dh:i * dh + sh * (Ho - 1) + 1:sh, j * dw:j * dw + sw * (Wo - 1) + 1:sw]
            out += np.einsum("mc,ncp->nmp", w[:, :, i, j], patch.reshape(N, C, Ho * Wo), optimize=True) \
                if N > 1 else (w[:, :, i, j] @ patch.reshape(C, Ho * Wo))[None]
    if b is not None:
        out += b.astype(np.float32)[None, :, None]
    out = out.reshape(N, M, Ho, Wo)
    return out[:, :, 0, :] if one_d else out


def _bn(x, scale, bias, mean, var, epsilon=1e-5, **_):
    shape = [1, -1] + [1] * (x.ndim - 2)
    inv = (scale / np.sqrt(var + epsilon)).reshape(shape)
    return ((x - mean.reshape(shape)) * inv + bias.reshape(shape)).astype(x.dtype)


def _gemm(a, b, c=None, alpha=1.0, beta=1.0, transA=0, transB=0, **_):
    a = a.T if transA else a
    b = b.T if transB else b
    y = alpha * (a @ b)
    return (y + beta * c if c is not None else y).astype(np.float32)


def _axes(node_axes, inputs, i, opset_from, opset):
    """Axes given as an attribute (older opsets) or as input i."""
    if opset >= opset_from and len(inputs) > i and inputs[i] is not None:
        return [int(a) for a in np.asarray(inputs[i]).reshape(-1)]
    return node_axes


def _reduce(fn, x, axes=None, keepdims=1, noop_with_empty_axes=0):
    if axes is None or len(axes) == 0:
        if noop_with_empty_axes:
            return x
        axes = list(range(x.ndim))
    return fn(x, axis=tuple(int(a) % x.ndim for a in axes), keepdims=bool(keepdims))


def _slice(x, starts, ends, axes=None, steps=None):
    axes = list(range(len(starts))) if axes is None else [int(a) % x.ndim for a in axes]
    steps = [1] * len(starts) if steps is None else steps
    idx = [slice(None)] * x.ndim
    for s, e, a, st in zip(starts, ends, axes, steps):
        dim = x.shape[a]
        s, e, st = int(s), int(e), int(st)
        s = max(-dim - 1, min(dim, s))
        e = max(-dim - 1, min(dim, e))
        idx[a] = slice(s, e, st)
    return x[tuple(idx)]


def _reshape(x, shape, allowzero=0, **_):
    shape = [int(s) for s in np.asarray(shape).reshape(-1)]
    if not allowzero:
        shape = [x.shape[i] if s == 0 else s for i, s in enumerate(shape)]
    return x.reshape(shape)


def _pool(x, kernel_shape, strides=None, pads=None, mode="max", count_include_pad=0, ceil_mode=0, **_):
    if x.ndim != 4 or ceil_mode:
        raise Unsupported("pooling of this kind")
    kh, kw = kernel_shape
    sh, sw = strides or [1, 1]
    p = pads or [0, 0, 0, 0]
    fill = -np.inf if mode == "max" else 0.0
    xp = np.pad(x, ((0, 0), (0, 0), (p[0], p[2]), (p[1], p[3])), constant_values=fill)
    N, C, H, W = xp.shape
    Ho, Wo = (H - kh) // sh + 1, (W - kw) // sw + 1
    acc = np.full((N, C, Ho, Wo), fill, dtype=x.dtype) if mode == "max" else np.zeros((N, C, Ho, Wo), x.dtype)
    for i in range(kh):
        for j in range(kw):
            v = xp[:, :, i:i + sh * (Ho - 1) + 1:sh, j:j + sw * (Wo - 1) + 1:sw]
            acc = np.maximum(acc, v) if mode == "max" else acc + v
    if mode == "max":
        return acc
    if count_include_pad or not any(p):
        return acc / (kh * kw)
    ones = np.pad(np.ones((1, 1, x.shape[2], x.shape[3]), x.dtype), ((0, 0), (0, 0), (p[0], p[2]), (p[1], p[3])))
    cnt = sum(ones[:, :, i:i + sh * (Ho - 1) + 1:sh, j:j + sw * (Wo - 1) + 1:sw] for i in range(kh) for j in range(kw))
    return acc / cnt


def _f(x):
    return np.asarray(x)


def _run_node(node: dict, args: list, opset: int):
    op, a = node["op"], node["attrs"]
    x = args[0] if args else None
    if op in ("Identity", "Dropout"):
        return [x] if op == "Identity" else [x, np.ones(x.shape, dtype=bool)][:len(node["outputs"])]
    if op == "Constant":
        for k in ("value", "value_float", "value_floats", "value_int", "value_ints"):
            if k in a:
                v = a[k]
                return [np.asarray(v, dtype=np.float32 if "float" in k else np.int64) if k != "value" else v]
        raise Unsupported("constant of this kind")
    if op == "Conv":
        return [_conv(x, args[1], args[2] if len(args) > 2 else None, **a)]
    if op == "BatchNormalization":
        return [_bn(x, *args[1:5], epsilon=a.get("epsilon", 1e-5))]
    if op == "Relu":
        return [np.maximum(x, 0)]
    if op == "LeakyRelu":
        return [np.where(x >= 0, x, a.get("alpha", 0.01) * x).astype(x.dtype)]
    if op == "Sigmoid":
        return [(1 / (1 + np.exp(-x))).astype(x.dtype)]
    if op == "Tanh":
        return [np.tanh(x)]
    if op == "Softmax":
        ax = a.get("axis", -1 if opset >= 13 else 1)
        e = np.exp(x - x.max(axis=ax, keepdims=True))
        return [e / e.sum(axis=ax, keepdims=True)]
    if op in ("Add", "Sub", "Mul", "Div", "Pow"):
        y = args[1]
        out = {"Add": np.add, "Sub": np.subtract, "Mul": np.multiply, "Pow": np.power}.get(op)
        if op == "Div":
            r = x // y if np.issubdtype(np.asarray(x).dtype, np.integer) and np.issubdtype(np.asarray(y).dtype, np.integer) \
                else np.divide(x, y)
        else:
            r = out(x, y)
        dt = np.result_type(np.asarray(x).dtype, np.asarray(y).dtype) if op != "Pow" else np.asarray(x).dtype
        return [np.asarray(r).astype(dt)]
    if op in ("Sqrt", "Neg", "Abs", "Exp", "Log", "Reciprocal", "Floor", "Ceil", "Erf", "Not"):
        if op == "Erf":
            return [_erf(x)]
        fn = {"Sqrt": np.sqrt, "Neg": np.negative, "Abs": np.abs, "Exp": np.exp, "Log": np.log,
              "Reciprocal": np.reciprocal, "Floor": np.floor, "Ceil": np.ceil, "Not": np.logical_not}[op]
        return [fn(x)]
    if op == "Clip":
        lo = args[1] if len(args) > 1 and args[1] is not None else a.get("min", None)
        hi = args[2] if len(args) > 2 and args[2] is not None else a.get("max", None)
        return [np.clip(x, lo if lo is not None else -np.inf, hi if hi is not None else np.inf).astype(x.dtype)]
    if op in ("Equal", "Greater", "Less", "GreaterOrEqual", "LessOrEqual", "And", "Or"):
        fn = {"Equal": np.equal, "Greater": np.greater, "Less": np.less, "GreaterOrEqual": np.greater_equal,
              "LessOrEqual": np.less_equal, "And": np.logical_and, "Or": np.logical_or}[op]
        return [fn(x, args[1])]
    if op == "Where":
        return [np.where(x, args[1], args[2])]
    if op == "MatMul":
        return [np.matmul(x, args[1])]
    if op == "Gemm":
        return [_gemm(x, args[1], args[2] if len(args) > 2 else None, **a)]
    if op == "Transpose":
        return [np.transpose(x, a.get("perm"))]
    if op == "Reshape":
        return [_reshape(x, args[1], a.get("allowzero", 0))]
    if op == "Flatten":
        ax = a.get("axis", 1) % max(x.ndim, 1)
        return [x.reshape(int(np.prod(x.shape[:ax])), -1)]
    if op == "Squeeze":
        axes = _axes(a.get("axes"), args, 1, 13, opset)
        return [np.squeeze(x, axis=tuple(int(i) % x.ndim for i in axes)) if axes else np.squeeze(x)]
    if op == "Unsqueeze":
        axes = _axes(a.get("axes"), args, 1, 13, opset)
        out = x
        nd = x.ndim + len(axes)
        for ax in sorted(int(i) % nd for i in axes):
            out = np.expand_dims(out, ax)
        return [out]
    if op == "Concat":
        return [np.concatenate([np.asarray(v) for v in args], axis=a.get("axis", 0))]
    if op == "Split":
        ax = a.get("axis", 0)
        split = _axes(a.get("split"), args, 1, 13, opset)
        n = len(node["outputs"])
        if not split:
            return list(np.array_split(x, n, axis=ax))
        return list(np.split(x, np.cumsum(split)[:-1], axis=ax))
    if op == "Slice":
        if opset >= 10:
            return [_slice(x, args[1], args[2], args[3] if len(args) > 3 else None,
                           args[4] if len(args) > 4 else None)]
        return [_slice(x, a["starts"], a["ends"], a.get("axes"))]
    if op == "Gather":
        return [np.take(x, np.asarray(args[1]).astype(np.int64), axis=a.get("axis", 0))]
    if op == "Shape":
        shape = np.array(x.shape, dtype=np.int64)
        start, end = a.get("start", 0), a.get("end", None)
        return [shape[start:end]]
    if op == "Size":
        return [np.array(x.size, dtype=np.int64)]
    if op == "Cast":
        to = a.get("to", 1)
        if to not in _DTYPES:
            raise Unsupported(f"cast to type {to}")
        return [np.asarray(x).astype(_DTYPES[to])]
    if op == "ConstantOfShape":
        v = a.get("value")
        v = np.asarray(v).reshape(-1)[0] if v is not None else np.float32(0)
        return [np.full([int(s) for s in np.asarray(x).reshape(-1)], v, dtype=np.asarray(v).dtype)]
    if op == "Expand":
        shape = [int(s) for s in np.asarray(args[1]).reshape(-1)]
        return [x * np.ones(shape, dtype=x.dtype)]
    if op == "Range":
        return [np.arange(np.asarray(x).item(), np.asarray(args[1]).item(), np.asarray(args[2]).item(),
                          dtype=np.asarray(x).dtype)]
    if op in ("ReduceMean", "ReduceSum", "ReduceMax", "ReduceMin", "ReduceSumSquare", "ReduceL2", "ReduceProd"):
        start = 13 if op == "ReduceSum" else 18
        axes = _axes(a.get("axes"), args, 1, start, opset)
        fn = {"ReduceMean": np.mean, "ReduceSum": np.sum, "ReduceMax": np.max, "ReduceMin": np.min,
              "ReduceProd": np.prod, "ReduceSumSquare": lambda v, **k: np.sum(v * v, **k),
              "ReduceL2": lambda v, **k: np.sqrt(np.sum(v * v, **k))}[op]
        return [_reduce(fn, x, axes, a.get("keepdims", 1), a.get("noop_with_empty_axes", 0)).astype(x.dtype)]
    if op == "GlobalAveragePool":
        return [x.mean(axis=tuple(range(2, x.ndim)), keepdims=True)]
    if op in ("MaxPool", "AveragePool"):
        return [_pool(x, a["kernel_shape"], a.get("strides"), a.get("pads"), "max" if op == "MaxPool" else "avg",
                      a.get("count_include_pad", 0), a.get("ceil_mode", 0))]
    if op == "Pad":
        mode = a.get("mode", b"constant")
        mode = mode.decode() if isinstance(mode, bytes) else mode
        pads = [int(p) for p in (np.asarray(args[1]).reshape(-1) if opset >= 11 else a["pads"])]
        cval = args[2] if opset >= 11 and len(args) > 2 and args[2] is not None else a.get("value", 0.0)
        half = len(pads) // 2
        width = [(pads[i], pads[i + half]) for i in range(half)]
        if mode == "constant":
            return [np.pad(x, width, constant_values=np.asarray(cval).reshape(-1)[0] if np.size(cval) else 0)]
        return [np.pad(x, width, mode={"reflect": "reflect", "edge": "edge"}[mode])]
    raise Unsupported(f"operator {op}")


def _erf(x):
    # Abramowitz and Stegun 7.1.26 (about 1e-7), enough for a GELU
    s = np.sign(x)
    a = np.abs(x)
    t = 1 / (1 + 0.3275911 * a)
    y = 1 - (((((1.061405429 * t - 1.453152027) * t) + 1.421413741) * t - 0.284496736) * t + 0.254829592) * t \
        * np.exp(-a * a)
    return (s * y).astype(x.dtype)


OPS = {"Identity", "Dropout", "Constant", "Conv", "BatchNormalization", "Relu", "LeakyRelu", "Sigmoid", "Tanh",
       "Softmax", "Add", "Sub", "Mul", "Div", "Pow", "Sqrt", "Neg", "Abs", "Exp", "Log", "Reciprocal", "Floor",
       "Ceil", "Erf", "Not", "Clip", "Equal", "Greater", "Less", "GreaterOrEqual", "LessOrEqual", "And", "Or",
       "Where", "MatMul", "Gemm", "Transpose", "Reshape", "Flatten", "Squeeze", "Unsqueeze", "Concat", "Split",
       "Slice", "Gather", "Shape", "Size", "Cast", "ConstantOfShape", "Expand", "Range", "ReduceMean",
       "ReduceSum", "ReduceMax", "ReduceMin", "ReduceSumSquare", "ReduceL2", "ReduceProd", "GlobalAveragePool",
       "MaxPool", "AveragePool", "Pad"}


# ── what a node would cost, before it runs ──────────────────────────────────

def _size(shape) -> int:
    n = 1
    for d in shape:
        d = int(d)
        if d < 0:
            raise Unsupported("a negative dimension")
        n *= d
    return n


def _broadcast(*shapes) -> tuple:
    try:
        return tuple(np.broadcast_shapes(*shapes))
    except ValueError:
        raise Unsupported("shapes that do not broadcast") from None


_ELEMENTWISE = {"Add", "Sub", "Mul", "Div", "Pow", "Equal", "Greater", "Less", "GreaterOrEqual", "LessOrEqual",
                "And", "Or", "Where", "Clip"}


def _pairs(values, n: int, default: int) -> list[int]:
    out = [int(v) for v in (values or [])][-n:]
    return [default] * (n - len(out)) + out


def _window_cost(x_shape, kernel, pads, strides, dilations, out_channels, pool=False) -> tuple[int, int]:
    """(largest tensor, work) of a convolution or pool over [N, C, H, W]:
    for each place in the window, the shifted copy of the input, the product
    with the weights and the sum into the output (_conv, _pool)."""
    if len(x_shape) != 4:
        return 0, 0                                  # the operation itself refuses this rank
    n, c, h, w = (int(d) for d in x_shape)
    kh, kw = (int(k) for k in kernel)
    if kh < 1 or kw < 1 or kh * kw > MAX_KERNEL:
        raise Unsupported("a window of this size")
    p = _pairs(pads, 4, 0)
    sh, sw = _pairs(strides, 2, 1)
    dh, dw = _pairs(dilations, 2, 1)
    if min(sh, sw, dh, dw) < 1:
        raise Unsupported("a stride or dilation below one")
    h, w = h + max(0, p[0]) + max(0, p[2]), w + max(0, p[1]) + max(0, p[3])
    ho = max(0, (h - dh * (kh - 1) - 1) // sh + 1)
    wo = max(0, (w - dw * (kw - 1) - 1) // sw + 1)
    m = int(out_channels)
    padded, out = n * c * h * w, n * m * ho * wo
    per_place = 2 * c if pool else c * m + c + m
    return max(padded, out), kh * kw * n * ho * wo * per_place


def _cost(node: dict, args: list, opset: int) -> tuple[int, int]:
    """(the largest tensor this node would make, how much work it is), for
    the operations whose output can be far larger than their inputs. Worked
    out from shapes only, before anything is allocated."""
    op, a = node["op"], node["attrs"]
    if op in _ELEMENTWISE:
        out = _size(_broadcast(*[np.shape(v) for v in args if v is not None]))
        return out, out
    if op == "ConstantOfShape":
        out = _size(np.asarray(args[0]).reshape(-1))
        return out, out
    if op == "Expand":
        out = _size(_broadcast(np.shape(args[0]), tuple(int(s) for s in np.asarray(args[1]).reshape(-1))))
        return out, out
    if op == "Range":
        start, limit, delta = (float(np.asarray(v).item()) for v in args[:3])
        if delta == 0 or not all(math.isfinite(v) for v in (start, limit, delta)):
            raise Unsupported("a range of this kind")
        out = max(0, math.ceil((limit - start) / delta))
        return out, out
    if op == "Pad":
        pads = [int(p) for p in (np.asarray(args[1]).reshape(-1) if opset >= 11 else a.get("pads") or [])]
        shape, half = list(np.shape(args[0])), len(pads) // 2
        grown = [shape[i] + pads[i] + pads[i + half] if i < half else shape[i] for i in range(len(shape))]
        out = _size(max(0, d) for d in grown)
        return out, out
    if op == "Concat":
        out = sum(int(np.size(v)) for v in args if v is not None)
        return out, out
    if op == "Gather":
        shape = np.shape(args[0])
        if not shape:
            return 1, 1
        ax = int(a.get("axis", 0)) % len(shape)
        out = int(np.size(args[1])) * (_size(shape) // max(1, int(shape[ax])))
        return out, out
    if op in ("MatMul", "Gemm"):
        xs, ys = tuple(np.shape(args[0])), tuple(np.shape(args[1]))
        if op == "Gemm":
            xs = xs[::-1] if a.get("transA") else xs
            ys = ys[::-1] if a.get("transB") else ys
        xs = (1,) + xs if len(xs) == 1 else xs
        ys = ys + (1,) if len(ys) == 1 else ys
        if len(xs) < 2 or len(ys) < 2:
            return 0, 0
        out = _size(_broadcast(xs[:-2], ys[:-2])) * int(xs[-2]) * int(ys[-1])
        return out, out * int(xs[-1])
    if op == "Conv":
        x, w = np.shape(args[0]), np.shape(args[1])
        if len(x) == 3 and len(w) == 3:                # one-dimensional: as _conv does it
            p = _pairs(a.get("pads"), 2, 0)
            return _window_cost((x[0], x[1], 1, x[2]), (1, w[2]), [0, p[0], 0, p[1]],
                                [1] + _pairs(a.get("strides"), 1, 1), [1] + _pairs(a.get("dilations"), 1, 1), w[0])
        if len(w) != 4:
            return 0, 0
        return _window_cost(x, w[2:], a.get("pads"), a.get("strides"), a.get("dilations"), w[0])
    if op in ("MaxPool", "AveragePool"):
        x = np.shape(args[0])
        kernel = a.get("kernel_shape") or []
        if len(x) != 4 or len(kernel) != 2:
            return 0, 0
        return _window_cost(x, kernel, a.get("pads"), a.get("strides"), None, x[1], pool=True)
    return 0, 0


class _Input:
    def __init__(self, name):
        self.name = name


class Session:
    """The part of onnxruntime.InferenceSession voices.OnnxEmbedder uses."""

    def __init__(self, model):
        data = Path(model).read_bytes() if isinstance(model, (str, Path)) else bytes(model)
        if len(data) > MAX_BYTES:
            raise Unsupported("model too large")
        self.model = load(data)

    def get_inputs(self):
        return [_Input(n) for n in self.model["inputs"]]

    def get_outputs(self):
        return [_Input(n) for n in self.model["outputs"]]

    def run(self, output_names, feeds: dict):
        env = dict(self.model["init"])
        for k, v in feeds.items():
            env[k] = np.asarray(v)
        missing = [n for n in self.model["inputs"] if n not in env]
        if missing:
            raise ValueError(f"missing input {missing[0]}")
        left = MAX_WORK                              # this run's work, spent node by node
        for node in self.model["nodes"]:
            args = [env[i] if i else None for i in node["inputs"]]
            biggest, work = _cost(node, args, self.model["opset"])
            if biggest > MAX_ELEMENTS:
                raise Unsupported(f"{node['op']} would make a tensor too large")
            left -= work
            if left < 0:
                raise Unsupported("too much work for one run")
            outs = _run_node(node, args, self.model["opset"])
            for name, value in zip(node["outputs"], outs):
                size = int(np.size(value))
                if size > MAX_ELEMENTS:
                    raise Unsupported(f"{node['op']} made a tensor too large")
                left -= size
                if name:
                    env[name] = value
            if left < 0:
                raise Unsupported("too much work for one run")
        names = output_names or self.model["outputs"]
        return [env[n] for n in names]
