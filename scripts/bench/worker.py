"""Benchmark items through Waffler's real code, in a process of their own.

    python scripts/bench/worker.py meeting   --repo REPO --item ITEM_DIR --run RUN_DIR --out RESULT.json
                                             [--model DIR --model-name small.en] [--backend script] [--speed 40]
    python scripts/bench/worker.py dictation --repo REPO --items ITEM_DIR [ITEM_DIR ...] --run RUN_DIR --out RESULT.json
                                             [--model DIR --model-name small.en] [--backend script]

A meeting is recorded by Waffler's own meetings engine (src/meetings: the
Service, its Recorder with its 15-28 s chunking at the quietest moment,
the chunk files, the transcriber with the made-up-lines guard and the
Vocabulary, echo removal, speakers chunk by chunk and regrouping and
counting when the meeting ends, people recognition). Only the capture is a
stand-in: the two channels are played into the Recorder through its Source
interface, faster than real time (where a chunk is cut depends on the
audio, not on the clock). The notes writer is never asked (auto_enhance off,
and a writer that raises if it is called).

A dictation goes through the dictation transcriber (src/transcribe_whisper.py
WhisperTranscriber.transcribe_sync, on this computer) and then the
Vocabulary step app.py applies (apply_vocab_changes); clean-up is off, which
pastes exactly that.

Isolation, set before anything of Waffler's is imported: a data folder,
meetings folder and home folder of the run's own; API key variables
removed; every network connection that is not to this computer raises; Hugging
Face offline. The speech model is read where it already is, through links in
the run's own models folder; nothing is written there.

`--backend script`: speech to text is a stand-in that knows the script
(for the quick test, where no model may be present). Everything else is real.
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import resource
import socket
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

RATE = 16000
NETWORK = {"blocked": []}


def isolate(run: Path, model: Path | None, model_name: str, vocab: list | None, sounds: dict | None) -> None:
    for sub in ("data", "meetings", "home"):
        (run / sub).mkdir(parents=True, exist_ok=True)
    for k in list(os.environ):
        if k.endswith("_API_KEY") or k.endswith("_TOKEN") or k in ("NATTER_HOME",):
            os.environ.pop(k)
    os.environ.update(
        WAFFLER_DATA_DIR=str(run / "data"), WAFFLER_MEETINGS_HOME=str(run / "meetings"), HOME=str(run / "home"),
        USERPROFILE=str(run / "home"), NATTER_NO_KEYRING="1", HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1",
        WAFFLER_LOCAL_STT_ENGINE="faster-whisper", WAFFLER_WHISPER_DEVICE="cpu", WAFFLER_LOCAL_STT_IDLE_S="0")
    settings = {"transcription_mode": "local", "language": "en"}
    if model is not None:
        folder = run / "data" / "models" / model_name
        folder.mkdir(parents=True, exist_ok=True)
        for f in sorted(model.iterdir()):
            if f.name.startswith("."):
                continue
            link = folder / f.name
            if not link.exists():
                link.symlink_to(f.resolve())            # read where it is; nothing written there
        (folder / ".ready").write_text(json.dumps({"model": model_name, "bench": True}))
        settings["local_stt_model"] = model_name
    (run / "data" / "settings.json").write_text(json.dumps(settings))
    set_vocab(run, vocab, sounds)
    _guard_network()


def set_vocab(run: Path, vocab: list | None, sounds: dict | None) -> None:
    v, s = run / "data" / "vocab.json", run / "data" / "vocab_sounds.json"
    if vocab:
        v.write_text(json.dumps(vocab))
        s.write_text(json.dumps(sounds or {}))
    else:
        for p in (v, s):
            if p.exists():
                p.unlink()


def _guard_network() -> None:
    """Anything that tries to reach another computer fails loudly."""
    local = ("127.0.0.1", "::1", "localhost", "0.0.0.0")
    real_connect, real_connect_ex, real_gai = socket.socket.connect, socket.socket.connect_ex, socket.getaddrinfo

    def check(addr):
        host = addr[0] if isinstance(addr, tuple) else addr
        if isinstance(host, str) and host not in local and not host.startswith("/"):
            NETWORK["blocked"].append(str(host))
            raise ConnectionRefusedError(f"benchmark: network blocked ({host})")

    def connect(self, addr):
        check(addr)
        return real_connect(self, addr)

    def connect_ex(self, addr):
        check(addr)
        return real_connect_ex(self, addr)

    def getaddrinfo(host, *a, **k):
        if host not in (None, *local):
            NETWORK["blocked"].append(str(host))
            raise socket.gaierror(f"benchmark: network blocked ({host})")
        return real_gai(host, *a, **k)
    socket.socket.connect, socket.socket.connect_ex, socket.getaddrinfo = connect, connect_ex, getaddrinfo


def register_model(model: Path | None, model_name: str):
    """The model on this computer, made known to src/local_stt.py under its
    own name (an English-only faster-whisper model is not in Waffler's list)."""
    from src import local_stt as L
    if model is None:
        return L
    files = tuple(L.ModelFile(f.name, "", (model / f.name).resolve().stat().st_size, "")
                  for f in sorted(model.iterdir()) if not f.name.startswith("."))
    L.MODELS[model_name] = L.ModelSpec(L.ENGINE_CT2, f"Whisper {model_name} (bench)", files)
    return L


def read_audio(path: Path):
    import numpy as np
    import soundfile as sf
    a, r = sf.read(str(path), dtype="float32", always_2d=False)
    if a.ndim > 1:
        a = a.mean(axis=1)
    assert r == RATE, r
    return np.ascontiguousarray(a, dtype=np.float32)


def git_head(repo: Path) -> str:
    try:
        return subprocess.run(["git", "-C", str(repo), "rev-parse", "--short", "HEAD"], capture_output=True,
                              text=True, timeout=10).stdout.strip()
    except Exception:  # noqa: BLE001
        return ""


def pack_voiced(audio, voiced_mask, gap_s: float = 1.0, pad_s: float = 0.3, join_s: float = 0.5):
    """EXPERIMENT `pack` (a proposed fix, tried here without touching src/):
    only the voiced stretches of a chunk go to the model, each with `pad_s`
    either side and at most `join_s` of silence between them. Returns
    (packed audio, spans [(packed start, said start, length)] in seconds)."""
    import numpy as np
    mask = voiced_mask(audio)
    w = 0.03
    idx = np.flatnonzero(mask)
    if not len(idx):
        return audio, [(0.0, 0.0, len(audio) / RATE)]
    runs, a, b = [], idx[0], idx[0]
    for i in idx[1:]:
        if (i - b) * w > gap_s:
            runs.append((a, b))
            a = i
        b = i
    runs.append((a, b))
    total = len(audio) / RATE
    spans, pieces, at, prev = [], [], 0.0, None
    for a, b in runs:
        s0, s1 = max(0.0, a * w - pad_s), min(total, (b + 1) * w + pad_s)
        if prev is not None:
            s0 = max(s0, prev)
            gap = min(max(0.0, s0 - prev), join_s)
            if gap:
                pieces.append(np.zeros(int(round(gap * RATE)), dtype=np.float32))
                at += gap
        piece = audio[int(s0 * RATE):int(s1 * RATE)]
        spans.append((at, s0, len(piece) / RATE))
        pieces.append(piece)
        at += len(piece) / RATE
        prev = s1
    return np.concatenate(pieces).astype(np.float32), spans


def unpack_time(t: float, spans, end: bool = False) -> float:
    pick = spans[0]
    for sp in spans:
        if (sp[0] < t) if end else (sp[0] <= t):
            pick = sp
        else:
            break
    return pick[1] + min(max(t - pick[0], 0.0), pick[2])


def apply_experiment(name: str, L, R) -> None:
    """Run-time patches for the fix experiments; the product code on disk is unchanged."""
    if not name:
        return
    if name == "pack":
        from src.meetings import audioproc
        real = L.transcribe_segments

        def transcribe_segments(audio, language=None, prompt=None, background=False):
            samples = L._as_samples(audio)
            packed, spans = pack_voiced(samples, audioproc.voiced_mask)
            out = real(packed, language, prompt, background)
            for s in out:
                s["start"] = unpack_time(float(s["start"]), spans)
                s["end"] = max(s["start"], unpack_time(float(s["end"]), spans, end=True))
            return out
        L.transcribe_segments = transcribe_segments
        return
    if name == "words":
        # EXPERIMENT `words`: the engine is asked for word times, and a line is
        # split where the words pause for 0.5 s or more, so each line carries
        # its real time and, more often, one person.
        C = L._ct2()                                   # the module local_stt itself loads the engine from

        def _run(self, device, compute_type, audio, language, prompt):
            model = self._open(device, compute_type)
            segments, _info = model.transcribe(
                audio, language=language or None, initial_prompt=prompt or None, vad_filter=False,
                beam_size=C.BEAM_SIZE, temperature=0.0, condition_on_previous_text=False, word_timestamps=True)
            out = []
            for s in segments:
                words = list(s.words or [])
                base = {"avg_logprob": float(s.avg_logprob), "no_speech_prob": float(s.no_speech_prob)}
                if not words:
                    out.append({"start": float(s.start), "end": float(s.end), "text": s.text, **base})
                    continue
                cur = [words[0]]
                for wd in words[1:]:
                    if float(wd.start) - float(cur[-1].end) >= 0.5:
                        out.append({"start": float(cur[0].start), "end": float(cur[-1].end),
                                    "text": "".join(x.word for x in cur), **base})
                        cur = []
                    cur.append(wd)
                out.append({"start": float(cur[0].start), "end": float(cur[-1].end),
                            "text": "".join(x.word for x in cur), **base})
            self.device = device
            return out
        C.Ct2Engine._run = _run
        return
    if name == "fallback":
        # EXPERIMENT `fallback`: Whisper's own retry when a decode goes round in
        # a loop or is very unsure (temperatures 0.2 ... 1.0, faster-whisper's
        # defaults), which a single temperature of 0.0 switches off.
        C = L._ct2()

        def _run(self, device, compute_type, audio, language, prompt):
            model = self._open(device, compute_type)
            segments, _info = model.transcribe(
                audio, language=language or None, initial_prompt=prompt or None, vad_filter=False,
                beam_size=C.BEAM_SIZE, temperature=(0.0, 0.2, 0.4, 0.6, 0.8, 1.0),
                compression_ratio_threshold=2.4, log_prob_threshold=-1.0, condition_on_previous_text=False)
            out = [{"start": float(s.start), "end": float(s.end), "text": s.text,
                    "avg_logprob": float(s.avg_logprob), "no_speech_prob": float(s.no_speech_prob)}
                   for s in segments]
            self.device = device
            return out
        C.Ct2Engine._run = _run
        return
    raise SystemExit(f"unknown experiment {name}")


class ScriptBackend:
    """Speech to text that knows the script: finds where the chunk sits in its
    channel and returns the lines said there (the quick test's stand-in)."""
    LEAD = RATE // 2                       # samples

    def __init__(self, truth: dict, tracks: dict):
        self.truth, self.tracks = truth, tracks

    def __call__(self, audio, provider, model, language):
        import numpy as np
        best = ("", 0.0, 0.0)
        q = audio[::8].astype(np.float64)
        if not np.any(q):
            return []
        # A chunk can begin a little before its channel does (the Recorder lines
        # the two up with a few samples of quiet): looked for from LEAD before.
        lead = self.LEAD // 8
        for name, track in self.tracks.items():
            t = np.concatenate([np.zeros(lead), track[::8].astype(np.float64)])
            n = 1 << int(np.ceil(np.log2(len(t) + len(q))))
            corr = np.fft.irfft(np.fft.rfft(t, n) * np.conj(np.fft.rfft(q, n)), n)[:len(t)]
            k = int(np.argmax(corr))
            seg = t[k:k + len(q)]
            score = float(corr[k] / (np.linalg.norm(q) * (np.linalg.norm(seg) + 1e-9) + 1e-9))
            if score > best[2]:
                best = (name, (k - lead) * 8 / RATE, score)
        name, off, score = best
        if score < 0.5:
            return []
        length = len(audio) / RATE
        out = []
        for ln in self.truth["lines"]:
            if ln["channel"] != name:
                continue
            mid = (ln["start"] + ln["end"]) / 2
            if off <= mid < off + length:
                out.append({"start": max(0.0, ln["start"] - off), "end": min(length, ln["end"] - off),
                            "text": ln["text"], "avg_logprob": -0.2, "no_speech_prob": 0.01})
        return out


# ── a meeting ────────────────────────────────────────────────────────────────

def run_meeting(a) -> dict:
    item = Path(a.item)
    truth = json.loads((item / "truth.json").read_text())
    run = Path(a.run)
    model = Path(a.model) if a.model else None
    vocab = sounds = None
    if truth.get("vocab", True):
        manifest = json.loads(Path(a.manifest).read_text()) if a.manifest else {}
        vocab, sounds = manifest.get("vocab"), manifest.get("sounds_like")
    isolate(run, None if a.backend == "script" else model, a.model_name, vocab, sounds)
    sys.path.insert(0, str(Path(a.repo) / "src"))
    sys.path.insert(0, str(Path(a.repo)))
    import numpy as np  # noqa: F401
    t_import = time.perf_counter()
    L = register_model(None if a.backend == "script" else model, a.model_name)
    from src.meetings import recorder as R, service as SV, speakers as SP, transcribe as T, vocab as V
    from src.meetings.store import Store
    apply_experiment(a.experiment, L, R)
    try:
        from src.meetings import people_memory as PM
    except ImportError:
        PM = None
    import_s = time.perf_counter() - t_import
    tracks = {"mic": read_audio(item / truth["files"]["mic"]), "system": read_audio(item / truth["files"]["system"])}
    backend = ScriptBackend(truth, tracks) if a.backend == "script" else None

    cap = {"cuts": [], "chunks": [], "asr": [], "echo": [], "settle_s": 0.0, "label_s": 0.0}
    local = threading.local()

    # ── observation only: each wrapper calls the real function ──
    real_cut = R.Recorder._cut

    def _cut(self, n):
        cap["cuts"].append({"start_s": round(self._state.offset_s + self._consumed / RATE, 3),
                            "len_s": round(n / RATE, 3)})
        return real_cut(self, n)
    R.Recorder._cut = _cut

    real_job = R.Recorder._transcribe_job

    def _transcribe_job(self, job):
        local.order = list(job.files) + [n for n in job.audio if n not in job.files]
        local.start = job.start_s
        return real_job(self, job)
    R.Recorder._transcribe_job = _transcribe_job

    real_clean = T.clean_segments

    def clean_segments(raw, audio):
        out = real_clean(raw, audio)
        local.raw = [{k: (float(v) if isinstance(v, (int, float)) else v) for k, v in dict(s).items()
                      if k in ("start", "end", "text", "avg_logprob", "no_speech_prob")} for s in (raw or [])]
        local.clean = copy.deepcopy(out)
        return out
    T.clean_segments = clean_segments

    real_transcribe = R.transcribe

    def transcribe(audio, settings=None, backend=None, fall_back=True):
        source = local.order.pop(0) if getattr(local, "order", None) else "?"
        local.raw, local.clean = None, None
        t0 = time.perf_counter()
        err = ""
        try:
            out = real_transcribe(audio, settings, backend=backend, fall_back=fall_back)
            return out
        except Exception as e:  # noqa: BLE001
            err = f"{type(e).__name__}: {e}"
            out = []
            raise
        finally:
            cap["asr"].append({"source": source, "chunk_start": getattr(local, "start", None),
                               "len_s": round(len(audio) / RATE, 3), "seconds": round(time.perf_counter() - t0, 3),
                               "raw": local.raw, "clean": local.clean, "final": copy.deepcopy(out), "error": err})
    R.transcribe = transcribe

    real_echo = R.drop_echo

    def drop_echo(mic, system, system_audio=None, chunk_start_s=0.0):
        out = real_echo(mic, system, system_audio, chunk_start_s)
        cap["echo"].append({"mic_in": copy.deepcopy(mic), "mic_out": copy.deepcopy(out)})
        return out
    R.drop_echo = drop_echo

    real_label = SP.label_chunk

    def label_chunk(store, note_id, per_source, pieces, settings=None, embedder_=None):
        cap["chunks"].append({"per_source": copy.deepcopy(per_source),
                              "pieces": {k: [(float(s), len(x)) for s, x in v] for k, v in pieces.items()}})
        t0 = time.perf_counter()
        try:
            return real_label(store, note_id, per_source, pieces, settings, embedder_)
        finally:
            cap["label_s"] += time.perf_counter() - t0
    SP.label_chunk = label_chunk

    real_settle = SP.settle

    def settle(store, note_id):
        t0 = time.perf_counter()
        try:
            return real_settle(store, note_id)
        finally:
            cap["settle_s"] += time.perf_counter() - t0
    SP.settle = settle

    def forbid_writer(*_a, **_k):
        raise RuntimeError("benchmark: the notes writer must not run")

    R.STALL_S = 3600.0                          # the stand-in sources pause between pulls, never stall

    class Played(R.Source):
        """A channel played into the Recorder, `speed` times faster than real time."""
        clock = {"t0": None}

        def __init__(self, name, audio, speed):
            self.name, self.audio, self.speed, self.pos = name, audio, speed, 0

        def start(self):
            pass

        def stop(self):
            pass

        def pull(self):
            if Played.clock["t0"] is None:
                Played.clock["t0"] = time.monotonic()
            due = min(len(self.audio), int((time.monotonic() - Played.clock["t0"]) * self.speed * RATE))
            out = self.audio[self.pos:due]
            self.pos = max(self.pos, due)
            return out

        def done(self):
            return self.pos >= len(self.audio)

    store = Store(run / "meetings.db")
    store.set_settings({"transcribe_provider": "local", "auto_enhance": False, "language": "en",
                        "split_call_voices": True, "split_room_voices": False, "keep_audio": False,
                        "capture_system_audio": True})
    sources = [Played("mic", tracks["mic"], a.speed), Played("system", tracks["system"], a.speed)]
    svc = SV.Service(store, source_factory=lambda s: sources, transcribe_backend=backend,
                     llm_backend=forbid_writer)
    result = {"id": truth["id"], "kind": "meeting", "repo_head": git_head(Path(a.repo)), "model": a.model_name,
              "backend": a.backend or "local", "speed": a.speed, "import_s": round(import_s, 3),
              "experiment": a.experiment}
    t0 = time.perf_counter()
    note = svc.start_recording()
    nid = note["id"]
    rec = svc.recorder
    pads = {k: len(v) for k, v in rec._buffers.items()}
    while not all(s.done() for s in sources):
        time.sleep(0.05)
    deadline = time.monotonic() + 30
    while rec._available() >= R.CHUNK_MAX_S * RATE and time.monotonic() < deadline:
        time.sleep(0.05)
    t_fed = time.perf_counter()
    svc.stop_recording()
    t_stop = time.perf_counter()
    deadline = time.monotonic() + a.timeout
    status = ""
    while time.monotonic() < deadline:
        n = store.get_note(nid) or {}
        status = n.get("status", "")
        if status == "ready":
            break
        time.sleep(0.2)
    t_ready = time.perf_counter()
    note = store.get_note(nid) or {}
    segs = store.segments(nid)
    page = SP.for_page(store, nid)
    links = {}
    if PM is not None:
        try:
            links = PM.links(store, nid)
        except Exception:  # noqa: BLE001
            links = {}
    emb = SP._EMBEDDER or SP.embedder(store, nid)
    try:
        from src.meetings import voices as VO
        voice_backend = VO.backend_status()
    except Exception:  # noqa: BLE001
        voice_backend = {}
    result.update({
        "status": status, "note_error": note.get("error", ""), "note_id": nid,
        "lines": [{"source": s["source"], "start": s["start_s"], "end": s["end_s"], "text": s["text"],
                   "speaker": s.get("speaker") or "", "who": s.get("who") or ""} for s in segs],
        "speakers": page.get("speakers", []), "people_links": links,
        "embedder": getattr(emb, "name", ""), "voice_backend": voice_backend,
        "cuts": cap["cuts"], "chunks": cap["chunks"], "asr": cap["asr"], "echo": cap["echo"],
        "start_pads": pads,
        "timing": {"feed_s": round(t_fed - t0, 3), "after_stop_s": round(t_ready - t_stop, 3),
                   "total_s": round(t_ready - t0, 3), "asr_s": round(sum(x["seconds"] for x in cap["asr"]), 3),
                   "label_s": round(cap["label_s"], 3), "settle_s": round(cap["settle_s"], 3),
                   "last_asr_s": round(sum(x["seconds"] for x in cap["asr"] if cap["cuts"] and
                                           abs((x["chunk_start"] or 0) - cap["cuts"][-1]["start_s"]) < 0.01), 3)},
        "local_stt": {k: v for k, v in L._last.items()} if hasattr(L, "_last") else {},
        "network_blocked": NETWORK["blocked"],
    })
    try:
        svc.close(timeout=5)
    except Exception:  # noqa: BLE001
        pass
    return result


# ── dictation ───────────────────────────────────────────────────────────────

def wav_bytes(audio) -> bytes:
    import io
    import wave
    import numpy as np
    pcm = (np.clip(audio, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(pcm)
    return buf.getvalue()


def run_dictation(a) -> dict:
    run = Path(a.run)
    model = Path(a.model) if a.model else None
    manifest = json.loads(Path(a.manifest).read_text()) if a.manifest else {}
    isolate(run, None if a.backend == "script" else model, a.model_name, None, None)
    sys.path.insert(0, str(Path(a.repo) / "src"))
    sys.path.insert(0, str(Path(a.repo)))
    L = register_model(None if a.backend == "script" else model, a.model_name)
    from src import transcribe_whisper as TW
    truths = [json.loads((Path(p) / "truth.json").read_text()) for p in a.items]
    if a.backend == "script":                     # stand-in: the words themselves, through the real filters
        by_len = {}
        for p, t in zip(a.items, truths):
            by_len[len(read_audio(Path(p) / t["files"]["audio"]))] = t["text"]

        def fake(audio_bytes, language=None, prompt=None, background=False):
            n = (len(audio_bytes) - 44) // 2            # transcribe_sync trims the silent end and pads
            return min(by_len.items(), key=lambda kv: abs(kv[0] - n))[1] if by_len else ""
        L.transcribe = fake
    t = TW.WhisperTranscriber(api_key="", groq_api_key="")
    out = []
    for p, truth in zip(a.items, truths):
        set_vocab(run, manifest.get("vocab") if truth.get("vocab", True) else None,
                  manifest.get("sounds_like") if truth.get("vocab", True) else None)
        audio = read_audio(Path(p) / truth["files"]["audio"])
        data = wav_bytes(audio)
        t0 = time.perf_counter()
        err = ""
        try:
            text = t.transcribe_sync(data) or ""
        except Exception as e:  # noqa: BLE001
            text, err = "", f"{type(e).__name__}: {e}"
        asr_s = time.perf_counter() - t0
        raw = getattr(t, "last_asr_response", "")
        changes = []
        final = text.strip()
        try:
            vocab = TW.load_vocab()
            if vocab and final:
                sounds = TW.load_sounds_like(vocab)
                final, changes = (TW.apply_vocab_changes(final, vocab, sounds) if sounds
                                  else TW.apply_vocab_changes(final, vocab))
                final = final.strip()
        except Exception as e:  # noqa: BLE001
            err = err or f"vocab {type(e).__name__}: {e}"
        out.append({"id": truth["id"], "raw": raw, "filtered": bool(getattr(t, "last_asr_filtered", False)),
                    "text": text, "final": final, "vocab_changes": [str(c) for c in changes],
                    "seconds": round(asr_s, 3), "length_s": truth["length_s"], "error": err,
                    "speech_s": round(float(getattr(t, "last_speech_seconds", 0.0) or 0.0), 2)})
    return {"kind": "dictation", "repo_head": git_head(Path(a.repo)), "model": a.model_name,
            "backend": a.backend or "local", "items": out, "local_stt": dict(getattr(L, "_last", {}) or {}),
            "network_blocked": NETWORK["blocked"]}


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("kind", choices=["meeting", "dictation"])
    p.add_argument("--repo", required=True)
    p.add_argument("--item", default="")
    p.add_argument("--items", nargs="*", default=[])
    p.add_argument("--run", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--manifest", default="")
    p.add_argument("--model", default="")
    p.add_argument("--model-name", default="small.en")
    p.add_argument("--backend", default="", choices=["", "script"])
    p.add_argument("--speed", type=float, default=40.0)
    p.add_argument("--timeout", type=float, default=3000.0)
    p.add_argument("--experiment", default="", help="a proposed fix tried at run time (pack)")
    a = p.parse_args(argv)
    t0 = time.perf_counter()
    try:
        res = run_meeting(a) if a.kind == "meeting" else run_dictation(a)
    except Exception as e:  # noqa: BLE001
        res = {"error": f"{type(e).__name__}: {e}", "trace": traceback.format_exc()[-4000:]}
    res["wall_s"] = round(time.perf_counter() - t0, 3)
    res["peak_rss_mb"] = round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1e6 if sys.platform == "darwin" else 1e3), 1)
    Path(a.out).write_text(json.dumps(res, indent=1, default=str))
    print(json.dumps({"id": res.get("id", a.kind), "status": res.get("status", ""), "error": res.get("error", ""),
                      "wall_s": res["wall_s"], "peak_rss_mb": res["peak_rss_mb"]}))
    sys.stdout.flush()
    os._exit(0)                                    # daemon threads and the model go with the process


if __name__ == "__main__":
    sys.exit(main())
