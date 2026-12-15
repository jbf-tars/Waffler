"""Measure "who said what" (src/meetings/speakers.py) offline.

Runs the real labelling code (speakers.label_chunk chunk by chunk, then
speakers.settle) over audio with a known answer and reports:

* DER, the diarisation error rate: the share of speech time given to the
  wrong person, missed, or given to someone when nobody spoke (collar
  0.25 s around each reference turn, overlapped speech included).
* confusion: only the wrong-person part of DER.
* merged: the share of real people who share their main "Speaker N" with
  another real person (two people turned into one).
* split: the share of real people who are the main voice of two or more
  "Speaker N" (one person turned into two).
* count: the share of meetings where the number of speakers is right, and
  the average miss.
* unassigned: the share of speech in lines left without a speaker.

Everything is deterministic and offline. Nothing is sent anywhere, and
the person's own data folder is never looked in: unless WAFFLER_DATA_DIR
and WAFFLER_MEETINGS_HOME are set, both are temporary folders.

Use
---
  python scripts/eval_speakers.py make DIR [--seed 7] [--cases 40] [--split dev|test] [--hard|--room]
      Builds a hard synthetic set from macOS `say` voices (similar voices,
      short turns, overlaps, background noise, phone-band audio, loudness
      differences). Voices are cut into two groups (dev / test) so that
      anything tuned on dev is measured on voices it never saw. `--hard`:
      calls with 4 to 8 people on the other side, look-alike pairs (one
      voice in two accents; a voice and a slightly lower or higher copy of
      it), more short replies and overlaps (make_hard_case). `--room`:
      in-person meetings of 12 to 25 minutes at one microphone, the owner
      alone or with 1 to 3 others, with noisy stretches, music for a while
      and the owner moving (make_room_case; for `room`).
  python scripts/eval_speakers.py run DIR [--json] [--embedder E] [--cache FILE]
      Scores every case folder in DIR. E: spectral (the built-in
      measurement, the default), model:PATH (the pinned voice model at
      PATH; any other file is refused) or onnx:PATH (any speaker model,
      measured by hand). A model runs as the app runs it: voices.load_model,
      numpy only (onnx_lite), with its limits. FILE keeps each line's
      voiceprint, so the same audio measured again is quick.
  python scripts/eval_speakers.py memory DIR
      Cross-meeting voice memory: every speaker of every case is named with
      their real name after the case; the names offered in later cases are
      counted right or wrong.
  python scripts/eval_speakers.py room DIR [--mode split|auto|off]
      Every case as heard by the microphone with the room split into
      voices (split: split_room_voices, chunk by chunk; auto: when the
      meeting ends, only if others are found, find_room_voices): how much
      of the owner's speech (the voice heard most) would be put under
      another name, how much of everyone else's still reads "Me",
      one-person recordings split at all, and the number of people found.
  python scripts/eval_speakers.py real DIR
      Audio with no answer (for example copies of microphone chunks): how
      many voices are found, how much speech the main voice has, and how
      stable the answer is when the same audio is cut into chunks
      differently.

A case folder holds `audio.wav` (16 kHz mono) and `ref.json`:
  {"turns": [{"speaker": "A", "start": 0.0, "end": 2.5}, ...],
   "lines": [{"start": 0.0, "end": 2.4}, ...],     # optional: the
                                                   # transcriber's lines
   "chunk_s": 20, "tags": ["n2", "phone"], "names": {"A": "Tom"}}
Without "lines", lines are made from the turns. Real audio with a known
answer can be dropped in the same way (an RTTM file `ref.rttm` is read too).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sqlite3
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

RATE = 16000


def _private_folders() -> None:
    """A script run by hand never looks in the person's own data folder
    (where a voice model, its people and meetings may be): unless the caller
    chose them, the data and meetings folders are temporary ones."""
    for var, prefix in (("WAFFLER_DATA_DIR", "evaldata_"), ("WAFFLER_MEETINGS_HOME", "evalmeet_")):
        if not os.environ.get(var):
            os.environ[var] = tempfile.mkdtemp(prefix=prefix)


_private_folders()

# ── scoring ─────────────────────────────────────────────────────────────────

FRAME_S = 0.01


def _assign(overlap: np.ndarray) -> list[tuple[int, int]]:
    """Reference/hypothesis pairs that share the most time, one to one."""
    if not overlap.size:
        return []
    try:
        from scipy.optimize import linear_sum_assignment
        r, c = linear_sum_assignment(-overlap)
        return [(int(i), int(j)) for i, j in zip(r, c) if overlap[i, j] > 0]
    except ImportError:  # greedy, still deterministic
        pairs, used_r, used_c = [], set(), set()
        for flat in np.argsort(-overlap, axis=None, kind="stable"):
            i, j = divmod(int(flat), overlap.shape[1])
            if i in used_r or j in used_c or overlap[i, j] <= 0:
                continue
            pairs.append((i, j))
            used_r.add(i)
            used_c.add(j)
        return pairs


def score(turns: list[dict], lines: list[dict], collar: float = 0.25, min_talk_s: float = 2.0) -> dict:
    """turns: reference [{speaker, start, end}]; lines: [{start, end,
    speaker}] where speaker "" is a line left without one. Returns sums
    (frames) and per-person counts so cases can be added up."""
    end = max([t["end"] for t in turns] + [ln["end"] for ln in lines] + [0.0])
    n = int(math.ceil(end / FRAME_S)) + 1
    refs = sorted({t["speaker"] for t in turns})
    hyps = sorted({ln["speaker"] for ln in lines if ln["speaker"]})
    R = np.zeros((len(refs), n), dtype=bool)
    H = np.zeros((len(hyps), n), dtype=bool)
    U = np.zeros(n, dtype=bool)                       # in a line with no speaker
    keep = np.ones(n, dtype=bool)
    for t in turns:
        a, b = int(round(t["start"] / FRAME_S)), int(round(t["end"] / FRAME_S))
        R[refs.index(t["speaker"]), a:b] = True
        c = int(round(collar / FRAME_S))
        if c:
            keep[max(0, a - c):a + c] = False
            keep[max(0, b - c):b + c] = False
    for ln in lines:
        a, b = int(round(ln["start"] / FRAME_S)), int(round(ln["end"] / FRAME_S))
        if ln["speaker"]:
            H[hyps.index(ln["speaker"]), a:b] = True
        else:
            U[a:b] = True
    Rk, Hk = R & keep, H & keep
    nref, nhyp = Rk.sum(0), Hk.sum(0)
    overlap = (Rk[:, None, :] & Hk[None, :, :]).sum(2).astype(float) if len(refs) and len(hyps) \
        else np.zeros((len(refs), len(hyps)))
    pairs = _assign(overlap)
    correct = sum(overlap[i, j] for i, j in pairs)
    total = float(nref.sum())
    miss = float(np.maximum(nref - nhyp, 0).sum())
    fa = float(np.maximum(nhyp - nref, 0).sum())
    conf = float(np.minimum(nref, nhyp).sum() - correct)
    unassigned = float((U & keep & (nref > 0)).sum())
    # merged / split, among people who talked enough to judge
    talk = R.sum(1) * FRAME_S
    real = [i for i in range(len(refs)) if talk[i] >= min_talk_s]
    full = (R[:, None, :] & H[None, :, :]).sum(2).astype(float) if len(refs) and len(hyps) \
        else np.zeros((len(refs), len(hyps)))
    main_hyp = {i: int(np.argmax(full[i])) for i in real if full.shape[1] and full[i].max() > 0}
    merged = sum(1 for i in real if i in main_hyp
                 and any(k != i and main_hyp.get(k) == main_hyp[i] for k in real))
    owners: dict[int, int] = {}
    for j in range(len(hyps)):
        if full[:, j].sum() * FRAME_S < min_talk_s:
            continue
        r = int(np.argmax(full[:, j]))
        owners[r] = owners.get(r, 0) + 1
    split = sum(1 for i in real if owners.get(i, 0) >= 2)
    return {"total": total, "miss": miss, "fa": fa, "conf": conf, "unassigned": unassigned,
            "people": len(real), "merged": merged, "split": split,
            "n_ref": len(real), "n_hyp": sum(1 for j in range(len(hyps)) if H[j].sum() * FRAME_S >= 1.0)}


def summarise(results: list[dict]) -> dict:
    if not results:
        return {}
    tot = sum(r["total"] for r in results) or 1.0
    people = sum(r["people"] for r in results) or 1
    return {
        "cases": len(results),
        "DER": round(100 * sum(r["miss"] + r["fa"] + r["conf"] for r in results) / tot, 1),
        "confusion": round(100 * sum(r["conf"] for r in results) / tot, 1),
        "merged": round(100 * sum(r["merged"] for r in results) / people, 1),
        "split": round(100 * sum(r["split"] for r in results) / people, 1),
        "count_right": round(100 * sum(r["n_ref"] == r["n_hyp"] for r in results) / len(results), 1),
        "count_off": round(sum(abs(r["n_ref"] - r["n_hyp"]) for r in results) / len(results), 2),
        "unassigned": round(100 * sum(r["unassigned"] for r in results) / tot, 1),
    }


# ── running the real code over a case ──────────────────────────────────────

def read_case(folder: Path) -> tuple[np.ndarray, dict]:
    import soundfile as sf
    audio, rate = sf.read(str(folder / "audio.wav"), dtype="float32", always_2d=False)
    if audio.ndim > 1:
        audio = audio.mean(axis=1)
    if rate != RATE:
        raise SystemExit(f"{folder}: audio must be {RATE} Hz mono")
    if (folder / "ref.json").exists():
        ref = json.loads((folder / "ref.json").read_text())
    else:
        ref = {"turns": []}
        for row in (folder / "ref.rttm").read_text().splitlines():
            p = row.split()
            if len(p) >= 8 and p[0] == "SPEAKER":
                ref["turns"].append({"speaker": p[7], "start": float(p[3]),
                                     "end": float(p[3]) + float(p[4])})
    if not ref.get("lines"):
        ref["lines"] = [{"start": t["start"], "end": t["end"]} for t in ref["turns"]]
    return audio, ref


def chunked_lines(lines: list[dict], total_s: float, chunk_s: float, offset: float = 0.0):
    """[(chunk start, chunk end, [lines inside, cut at the edges])], the
    way the recorder writes each 15-28 s chunk down on its own."""
    edges = [0.0] + [x for x in np.arange(offset or chunk_s, total_s, chunk_s)] + [total_s]
    edges = sorted(set(round(e, 3) for e in edges if 0.0 <= e <= total_s))
    out = []
    for a, b in zip(edges, edges[1:]):
        inside = []
        for ln in lines:
            s, e = max(ln["start"], a), min(ln["end"], b)
            if e - s >= 0.2:
                inside.append({"start_s": s, "end_s": e})
        out.append((a, b, inside))
    return out


ROOM_MODES = {"split": {"split_room_voices": True},                # chunk by chunk (the setting)
              "auto": {"split_room_voices": False, "find_room_voices": True},   # when it ends, if others
              "off": {"split_room_voices": False, "find_room_voices": False}}   # every line "Me"


def run_case(audio: np.ndarray, ref: dict, emb, store=None, note_title="case", source="system",
             chunk_offset: float = 0.0, room: str = "split") -> tuple[list[dict], object, str]:
    """Labels a case with the real code. Returns (lines with speaker label,
    store, note id). `room`: how the microphone is split (ROOM_MODES)."""
    from src.meetings import speakers as S
    from src.meetings.store import Store
    if store is None:
        store = Store(Path(tempfile.mkdtemp(prefix="evalspk_")) / "m.db")
    note = store.create_note(note_title)
    total_s = len(audio) / RATE
    settings = {"split_call_voices": True, **ROOM_MODES[room]}
    for a, b, inside in chunked_lines(ref["lines"], total_s, float(ref.get("chunk_s", 20)), chunk_offset):
        if not inside:
            continue
        for k, ln in enumerate(inside):
            ln.update({"text": f"line {a:.0f}-{k}", "source": source, "session_n": 1})
        piece = audio[int(a * RATE):int(b * RATE)]
        S.label_chunk(store, note["id"], {source: inside}, {source: [(a, piece)]}, settings=settings,
                      embedder_=emb)
        store.add_segments(note["id"], inside)
    S.settle(store, note["id"])
    out = []
    for s in store.segments(note["id"]):
        who = s["who"] if s["speaker"] else ""
        out.append({"start": s["start_s"], "end": s["end_s"], "speaker": who, "id": s["speaker"]})
    return out, store, note["id"]


def get_embedder(spec: str, cache: str = ""):
    """spectral, model:PATH (the pinned voice model: voices.load_model
    refuses any other file) or onnx:PATH (any speaker model, by hand); a
    model runs as in the app (onnx_lite unless onnxruntime is installed).
    `cache`: a file that keeps what was measured (Cached)."""
    from src.meetings import voices as V
    if spec.startswith("model:"):
        emb = V.load_model(Path(spec[len("model:"):]).expanduser())
    elif spec.startswith("onnx:"):
        emb = V.load_model(Path(spec[len("onnx:"):]).expanduser(), allow_unpinned=True)
    elif spec in ("", "spectral"):
        emb = V.SpectralEmbedder()
    else:
        raise SystemExit(f"Unknown embedder {spec!r}: spectral, model:PATH or onnx:PATH.")
    return Cached(emb, cache) if cache else emb


class Cached:
    """An embedder that keeps what it measured in a file (SQLite), keyed by
    the audio's bytes, the embedder's kind and the frame-selection settings
    of voices.py, so measuring the same lines again (another bar, another
    command) costs nothing and gives exactly what measuring them would."""

    def __init__(self, emb, path: str):
        self.emb, self.name = emb, emb.name
        self.usual_spread = getattr(emb, "usual_spread", None)
        self.engine = getattr(emb, "engine", "")
        self.db = sqlite3.connect(path, timeout=60)
        self.db.execute("CREATE TABLE IF NOT EXISTS m (k TEXT PRIMARY KEY, v BLOB)")

    def _settings(self) -> str:
        from src.meetings import voices as V
        names = ("NOISE_MARGIN_DB", "MARGIN_FROM_DB", "MARGIN_FULL_DB", "SILENT_DB", "LEVEL_DB", "MIN_VOICED_S",
                 "MODEL_MAX_S", "CHANGE_SIDE_S", "CHANGE_STEP_S", "MODEL_CHANGE_STEP_S")
        values = {n: getattr(V, n, "") for n in names}
        if self.name != V.SpectralEmbedder.name:              # the margin a model is measured with
            values["NOISE_MARGIN_DB"] = getattr(V, "MODEL_NOISE_MARGIN_DB", values["NOISE_MARGIN_DB"])
        return ",".join(f"{n}={v}" for n, v in values.items())

    def _get(self, what: str, audio, compute):
        from src.meetings import voices as V
        a = np.ascontiguousarray(np.asarray(audio, dtype=np.float32).reshape(-1))
        extra = f",MODEL_CHANGE_BLOCK_S={getattr(V, 'MODEL_CHANGE_BLOCK_S', '')}" if what == "change" else ""
        key = hashlib.sha1(f"{what}|{self.name}|{self._settings()}{extra}|".encode() + a.tobytes()).hexdigest()
        row = self.db.execute("SELECT v FROM m WHERE k=?", (key,)).fetchone()
        if row is not None:
            return json.loads(row[0]) if row[0] is not None else None
        out = compute(a)
        val = None if out is None else (list(out) if what == "change" else [float(x) for x in np.asarray(out).reshape(-1)])
        self.db.execute("INSERT OR REPLACE INTO m(k, v) VALUES(?, ?)", (key, None if val is None else json.dumps(val)))
        self.db.commit()
        return val

    def features(self, audio):
        v = self._get("features", audio, self.emb.features)
        return None if v is None else np.asarray(v, dtype=np.float32)

    def embed(self, audio):
        v = self._get("embed", audio, self.emb.embed)
        return None if v is None else np.asarray(v, dtype=np.float32)

    def change(self, audio):
        v = self._get("change", audio, self.emb.change)
        return None if v is None else tuple(v)

    def print_of(self, feats):
        return self.emb.print_of(feats)


def cases_in(folder: Path) -> list[Path]:
    return sorted(p for p in folder.iterdir() if p.is_dir() and (p / "audio.wav").exists())


def cmd_run(args) -> dict:
    emb = get_embedder(args.embedder, args.cache)
    groups: dict[str, list] = {"all": []}
    for case in cases_in(Path(args.dir)):
        audio, ref = read_case(case)
        hyp, store, _ = run_case(audio, ref, emb)
        store.db.close()
        r = score(ref["turns"], hyp)
        groups["all"].append(r)
        for tag in ref.get("tags", []):
            groups.setdefault(tag, []).append(r)
        if args.verbose:
            print(case.name, summarise([r]))
    table = {k: summarise(v) for k, v in groups.items()}
    if args.json:
        print(json.dumps(table, indent=1))
    else:
        cols = ["cases", "DER", "confusion", "merged", "split", "count_right", "count_off", "unassigned"]
        print(f"{'group':12s}" + "".join(f"{c:>12s}" for c in cols))
        for k, v in table.items():
            print(f"{k:12s}" + "".join(f"{v[c]:>12}" for c in cols))
    return table


# ── the microphone split into voices (split_room_voices) ───────────────────

def cmd_room(args) -> dict:
    """Each case as if it were heard by this computer's microphone, with
    the room split into voices (`--mode`: split, chunk by chunk; auto, when
    the meeting ends and only if others are found; off): the voice heard
    most is "Me" (the owner). owner_misnamed: share of the owner's speech
    put under another voice's name (the harm a split risks; 0 with it off).
    others_as_me: share of everyone else's speech still read as "Me" (100
    with it off). one_voice_split: one-person recordings where anything at
    all was not "Me". found_others: recordings of several people where
    anyone besides "Me" was found; count_right: recordings where the number
    of people (those heard for 2 seconds or more) is right, "Me" counted."""
    emb = get_embedder(args.embedder, args.cache)
    owner_s = owner_bad = other_s = other_me = 0.0
    alone = alone_split = several = found = right = 0
    off_by = 0
    for case in cases_in(Path(args.dir)):
        audio, ref = read_case(case)
        hyp, store, _ = run_case(audio, ref, emb, source="mic", room=args.mode)
        store.db.close()
        talk: dict[str, float] = {}
        for t in ref["turns"]:
            talk[t["speaker"]] = talk.get(t["speaker"], 0.0) + t["end"] - t["start"]
        owner = max(talk, key=talk.get)
        people = sum(1 for v in talk.values() if v >= 2.0)
        heard = len({ln["speaker"] or "Me" for ln in hyp}) if hyp else 1
        if len(talk) > 1:
            several += 1
            found += heard > 1
        right += heard == people
        off_by += abs(heard - people)
        if args.verbose:
            print(case.name, "people", people, "found", heard, flush=True)
        bad = 0.0
        for ln in hyp:
            for t in ref["turns"]:
                o = min(ln["end"], t["end"]) - max(ln["start"], t["start"])
                if o <= 0:
                    continue
                me = ln["speaker"] in ("", "Me")           # a line with no speaker reads "Me" on the microphone
                if t["speaker"] == owner:
                    owner_s += o
                    if not me:
                        owner_bad += o
                        bad += o
                else:
                    other_s += o
                    other_me += o if me else 0.0
        if len(talk) == 1:
            alone += 1
            alone_split += bad > 0
    n = alone + several
    out = {"mode": args.mode, "owner_misnamed": round(100 * owner_bad / max(owner_s, 1e-9), 2),
           "others_as_me": round(100 * other_me / max(other_s, 1e-9), 1),
           "one_voice_cases": alone, "one_voice_split": alone_split,
           "several_cases": several, "found_others": found, "count_right": right,
           "count_off": round(off_by / max(n, 1), 2)}
    print(json.dumps(out))
    return out


# ── voice memory across meetings ───────────────────────────────────────────

def cmd_memory(args) -> dict:
    """Older, simpler form of scripts/eval_people.py run: names offered or
    given by voice in later cases, right or wrong."""
    from src.meetings import people_memory as PM, speakers as S
    from src.meetings.store import Store
    emb = get_embedder(args.embedder, args.cache)
    store = Store(Path(tempfile.mkdtemp(prefix="evalmem_")) / "m.db")
    store.set_settings({PM.SETTING: True})
    right = wrong = offered_to = could = 0
    for case in cases_in(Path(args.dir)):
        audio, ref = read_case(case)
        names = ref.get("names") or {}
        hyp, store, note_id = run_case(audio, ref, emb, store=store, note_title=case.name)
        # who each speaker really is: the reference voice with most of their time
        truth = _truth(ref["turns"], hyp, names)
        named_before = {p["name"] for p in PM.everyone(store)}     # people known by voice (people_memory.py)
        page = S.for_page(store, note_id)
        for spk in page["speakers"]:
            real = truth.get(spk["id"])
            if real and real in named_before:
                could += 1
            hints = [spk["name"]] if spk.get("recognised") else [h["name"] for h in spk["hints"] if h["why"] == "voice"]
            if hints:
                offered_to += 1
                if real and hints[0] == real:
                    right += 1
                else:
                    wrong += 1
        for spk in page["speakers"]:                  # the person names everyone
            real = truth.get(spk["id"])
            if real:
                S.rename(store, note_id, spk["id"], real)
    out = {"offered": offered_to, "right": right, "wrong": wrong,
           "wrong_share": round(100 * wrong / offered_to, 1) if offered_to else 0.0,
           "found_of_possible": round(100 * right / could, 1) if could else 0.0, "possible": could}
    print(json.dumps(out))
    return out


def _truth(turns, hyp, names) -> dict:
    """{speaker id: real name} for speakers whose time is at least 80% one
    real voice."""
    per: dict[str, dict[str, float]] = {}
    for ln in hyp:
        if not ln["id"]:
            continue
        for t in turns:
            o = min(ln["end"], t["end"]) - max(ln["start"], t["start"])
            if o > 0:
                d = per.setdefault(ln["id"], {})
                d[t["speaker"]] = d.get(t["speaker"], 0.0) + o
    from src.meetings import speakers as S  # noqa: F401 - the ids are roots after settle
    out = {}
    for sid, d in per.items():
        top = max(d, key=d.get)
        if d[top] >= 0.8 * sum(d.values()):
            out[sid] = names.get(top, top)
    return out


# ── audio with no answer ───────────────────────────────────────────────────

def pause_lines(audio: np.ndarray, max_s: float = 12.0) -> list[dict]:
    """Lines cut at pauses, roughly as a transcriber would."""
    from src.meetings import voices as V
    _, loud = V.log_mel(audio)
    on = V.voiced(loud)
    lines, start, quiet = [], None, 0
    for i, v in enumerate(on):
        t = i * V.HOP / RATE
        if v:
            if start is None:
                start = t
            quiet = 0
        elif start is not None:
            quiet += 1
            if quiet >= 50 or t - start >= max_s:
                if t - start >= 0.6:
                    lines.append({"start": start, "end": t - quiet * V.HOP / RATE})
                start, quiet = None, 0
    if start is not None:
        lines.append({"start": start, "end": len(on) * V.HOP / RATE})
    return [ln for ln in lines if ln["end"] - ln["start"] >= 0.3]


def _agreement(a: list[str], b: list[str]) -> float:
    """Share of line pairs that both answers put together or apart alike."""
    n = len(a)
    if n < 2:
        return 1.0
    same = tot = 0
    for i in range(n):
        for j in range(i + 1, n):
            tot += 1
            same += (a[i] == a[j]) == (b[i] == b[j])
    return same / tot


def cmd_real(args) -> dict:
    import soundfile as sf
    emb = get_embedder(args.embedder, args.cache)
    files = sorted(Path(args.dir).glob("*.flac")) + sorted(Path(args.dir).glob("*.wav"))
    parts = []
    for f in files:
        a, rate = sf.read(str(f), dtype="float32", always_2d=False)
        if a.ndim > 1:
            a = a.mean(axis=1)
        if rate != RATE:
            raise SystemExit(f"{f}: {RATE} Hz needed")
        parts.append(a)
    audio = np.concatenate(parts) if parts else np.zeros(0, dtype=np.float32)
    lines = pause_lines(audio)
    ref = {"lines": lines, "chunk_s": 20}
    runs = []
    for offset in (0.0, 7.0):
        hyp, store, _ = run_case(audio, ref, emb, source=args.source, chunk_offset=offset)
        store.db.close()
        runs.append(hyp)
    out = {"minutes": round(len(audio) / RATE / 60, 1), "lines": len(lines)}
    for k, hyp in enumerate(runs):
        talk: dict[str, float] = {}
        for ln in hyp:
            talk[ln["speaker"] or "-"] = talk.get(ln["speaker"] or "-", 0.0) + ln["end"] - ln["start"]
        tot = sum(talk.values()) or 1.0
        out[f"run{k}_voices"] = len([w for w in talk if w != "-"])
        out[f"run{k}_main_share"] = round(100 * max([v for w, v in talk.items() if w != "-"] or [0]) / tot, 1)
        out[f"run{k}_unassigned"] = round(100 * talk.get("-", 0.0) / tot, 1)
    # the two runs' lines are cut differently at chunk edges: compare by time
    grid = np.arange(0, len(audio) / RATE, 0.5)

    def at(hyp, t):
        for ln in hyp:
            if ln["start"] <= t < ln["end"]:
                return ln["speaker"] or "-"
        return None
    pairs = [(at(runs[0], t), at(runs[1], t)) for t in grid]
    pairs = [p for p in pairs if p[0] and p[1]]
    out["stability"] = round(100 * _agreement([p[0] for p in pairs], [p[1] for p in pairs]), 1)
    print(json.dumps(out))
    return out


# ── the hard synthetic set ─────────────────────────────────────────────────

UK, US = "(English (UK))", "(English (US))"
PAIRED = ["Eddy", "Flo", "Grandma", "Grandpa", "Reed", "Rocko", "Sandy", "Shelley"]
SINGLE = ["Albert", "Daniel", "Fred", "Karen", "Kathy", "Moira", "Ralph", "Rishi", "Samantha",
          "Tessa", "Aman (English (India))", "Tara (English (India))", "Junior"]
DEV_BASES = {"Eddy", "Flo", "Grandma", "Rocko", "Albert", "Fred", "Karen", "Moira", "Rishi",
             "Tara (English (India))", "Junior"}

SENTENCES = [
    "Right, so let's go over the numbers from last quarter before we decide anything.",
    "I think the main problem is that the supplier keeps changing the delivery dates.",
    "Can you send me the latest version of the slides after the call?",
    "We tried that in March and it didn't really move the needle.",
    "Honestly, I'd rather we spent the money on hiring another engineer.",
    "The client asked whether we could bring the launch forward by two weeks.",
    "That's fair, but we need to check with legal first.",
    "My worry is the onboarding flow, people drop off at the second screen.",
    "So the plan is to ship the beta on Friday and gather feedback over the weekend.",
    "I spoke to Sarah yesterday and she's happy with the new pricing.",
    "Could we schedule a follow up for Thursday afternoon?",
    "The data looks odd for the northern region, I'll dig into it.",
    "We should probably write this down so nobody forgets what we agreed.",
    "If we cut the scope a little, the deadline becomes realistic.",
    "I'm not sure the survey results are representative of our actual users.",
    "Let me share my screen so everyone can see the dashboard.",
    "The budget for next year hasn't been signed off yet.",
    "Our response times have improved a lot since we changed the rota.",
    "There's a risk that the integration breaks when they update their system.",
    "I'll take that action and report back next week.",
    "What does success look like for this project in six months?",
    "We lost two customers last month and both mentioned the same issue.",
    "Can everyone hear me okay? My connection has been a bit patchy today.",
    "The warehouse in Leeds is running at about ninety percent capacity.",
    "I'd like to hear what the design team thinks before we commit.",
    "Marketing wants a short video for the website by the end of the month.",
    "It's not perfect, but it's a lot better than what we had before.",
    "Let's park that for now and come back to it at the end.",
    "The contract renewal is due in January, so we have some time.",
    "To be clear, I'm not against the idea, I just want more detail.",
    "We could run a small pilot with three clinics and see how it goes.",
    "The new hire starts on Monday and will need access to everything.",
    "I've noticed that the reports take much longer to load in the afternoon.",
    "Does anyone have any objections before we move on?",
    "That would mean rewriting most of the billing code.",
    "Thanks everyone, that was really useful.",
]
SHORT = ["Yes.", "Yeah, exactly.", "Mm-hm.", "Okay.", "Right.", "Sure, go ahead.", "No, not yet.",
         "Agreed.", "Sorry, go on.", "Got it.", "Makes sense.", "Fair enough."]


def voice_names(split: str) -> list[str]:
    out = []
    for b in PAIRED:
        if (b in DEV_BASES) == (split == "dev"):
            out += [f"{b} {UK}", f"{b} {US}"]
    for b in SINGLE:
        if (b in DEV_BASES) == (split == "dev"):
            out.append(b)
    return out


def _say(voice: str, text: str, path: Path) -> None:
    if path.exists():
        return
    tmp = path.with_suffix(".tmp.wav")
    subprocess.run(["say", "-v", voice, "-o", str(tmp), "--file-format=WAVEf",
                    "--data-format=LEI16@16000", text], check=True, capture_output=True)
    tmp.replace(path)


def render(cache: Path, voices_: list[str]) -> dict:
    """{voice: {"long": [clips], "short": [clips]}}, rendered once."""
    import soundfile as sf
    cache.mkdir(parents=True, exist_ok=True)
    jobs = []
    for v in voices_:
        key = "".join(c for c in v if c.isalnum())
        for i, t in enumerate(SENTENCES):
            jobs.append((v, t, cache / f"{key}_L{i:02d}.wav"))
        for i, t in enumerate(SHORT):
            jobs.append((v, t, cache / f"{key}_S{i:02d}.wav"))
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda j: _say(*j), jobs))
    out: dict = {}
    for v, t, p in jobs:
        a, _ = sf.read(str(p), dtype="float32")
        a = _trim(a)
        out.setdefault(v, {"long": [], "short": []})["short" if "_S" in p.stem else "long"].append(a)
    return out


def _trim(a: np.ndarray) -> np.ndarray:
    idx = np.nonzero(np.abs(a) > 0.01)[0]
    return a[max(0, idx[0] - 160):idx[-1] + 160] if len(idx) else a


def _band(a: np.ndarray, lo: float, hi: float) -> np.ndarray:
    spec = np.fft.rfft(a)
    f = np.fft.rfftfreq(len(a), 1 / RATE)
    spec[(f < lo) | (f > hi)] = 0
    return np.fft.irfft(spec, len(a)).astype(np.float32)


def _phone(a: np.ndarray) -> np.ndarray:
    a = _band(a, 300, 3400)
    mu = 255.0                                          # a little codec grit
    peak = float(np.abs(a).max()) or 1.0
    x = a / peak
    y = np.sign(x) * np.log1p(mu * np.abs(x)) / np.log1p(mu)
    y = np.round(y * 64) / 64
    return (np.sign(y) * ((1 + mu) ** np.abs(y) - 1) / mu * peak).astype(np.float32)


def _pink(n: int, rng) -> np.ndarray:
    spec = np.fft.rfft(rng.normal(0, 1, n))
    f = np.fft.rfftfreq(n, 1 / RATE)
    spec /= np.sqrt(np.maximum(f, 20.0))
    x = np.fft.irfft(spec, n)
    return (x / (np.std(x) or 1.0)).astype(np.float32)


def make_case(rng, pool: dict, split_voices: list[str], idx: int) -> tuple[np.ndarray, dict]:
    n_spk = int(rng.choice([1, 1, 2, 2, 2, 3, 3, 4, 4, 5, 6]))
    similar = n_spk >= 2 and rng.random() < 0.45
    voices_ = []
    if similar:
        pairs = [b for b in PAIRED if f"{b} {UK}" in split_voices]
        b = pairs[int(rng.integers(len(pairs)))]
        voices_ = [f"{b} {UK}", f"{b} {US}"]
    rest = [v for v in split_voices if v not in voices_]
    rng.shuffle(rest)
    voices_ += rest[:n_spk - len(voices_)]
    labels = [chr(65 + i) for i in range(n_spk)]
    tags = [f"n{n_spk}" if n_spk <= 2 else ("n3-4" if n_spk <= 4 else "n5-6")]
    if similar:
        tags.append("similar")
    phone = {lab: rng.random() < 0.35 for lab in labels}
    gain = {lab: 10 ** (rng.uniform(-14, 4) / 20) for lab in labels}
    if any(phone.values()):
        tags.append("phone")
    if max(gain.values()) / min(gain.values()) > 10 ** (10 / 20):
        tags.append("loudness")
    weights = rng.dirichlet(np.ones(n_spk) * 1.2)
    overlap_p = 0.2 if rng.random() < 0.5 else 0.0
    if overlap_p:
        tags.append("overlap")
    target = rng.uniform(150, 260)
    turns, clips, lines = [], [], []
    t, prev, prev2 = 0.5, None, None
    used = {v: 0 for v in voices_}
    while t < target:
        if n_spk == 1:
            k = 0
        elif prev2 is not None and rng.random() < 0.55:
            k = prev2
        else:
            choices = [i for i in range(n_spk) if i != prev]
            p = weights[choices] / weights[choices].sum()
            k = int(rng.choice(choices, p=p))
        v = voices_[k]
        short = rng.random() < 0.28
        if short:
            parts = [pool[v]["short"][int(rng.integers(len(SHORT)))]]
        else:
            m = int(rng.choice([1, 1, 2, 3]))
            parts = []
            for _ in range(m):
                parts.append(pool[v]["long"][used[v] % len(SENTENCES)])
                used[v] += 1 + int(rng.integers(3))
        gap = rng.normal(0.35, 0.3)
        if overlap_p and rng.random() < overlap_p and turns:
            gap = -rng.uniform(0.3, 1.5)
        gap = max(gap, 0.05) if gap >= 0 or not overlap_p else gap
        start = max(0.2, t + gap)
        cur = start
        sent_spans = []
        for j, a in enumerate(parts):
            if j:
                cur += rng.uniform(0.15, 0.45)
            clips.append((labels[k], cur, a))
            sent_spans.append((cur, cur + len(a) / RATE))
            cur += len(a) / RATE
        turns.append({"speaker": labels[k], "start": round(start, 3), "end": round(cur, 3)})
        # the transcriber's lines: sentences, sometimes joined
        group = [sent_spans[0]]
        for s in sent_spans[1:]:
            if s[1] - group[0][0] < 9 and rng.random() < 0.6:
                group.append(s)
            else:
                lines.append([group[0][0], group[-1][1]])
                group = [s]
        lines.append([group[0][0], group[-1][1]])
        if short and len(lines) >= 2 and rng.random() < 0.3 and start - lines[-2][1] < 0.6:
            lines[-2][1] = lines[-1][1]                 # a short reply run into the line before
            lines.pop()
        prev2, prev = prev, k
        t = max(t, cur)
    total = int((t + 1.0) * RATE)
    mix = np.zeros(total, dtype=np.float32)
    for lab, at, a in clips:
        x = _phone(a) if phone[lab] else a
        x = x * gain[lab]
        i = int(at * RATE)
        mix[i:i + len(x)] += x[:total - i]
    speech_rms = float(np.sqrt(np.mean(mix[mix != 0] ** 2))) if np.any(mix) else 0.1
    if rng.random() < 0.6:
        snr = rng.uniform(8, 25)
        tags.append("noisy" if snr < 15 else "noise")
        mix += _pink(total, rng) * speech_rms / (10 ** (snr / 20))
    else:
        mix += _pink(total, rng) * speech_rms / (10 ** (45 / 20))
    peak = float(np.abs(mix).max())
    if peak > 0.99:
        mix *= 0.99 / peak
    jit = lambda: float(rng.uniform(-0.15, 0.15))  # noqa: E731
    lines = [{"start": round(max(0.0, a + jit()), 3), "end": round(b + jit(), 3)} for a, b in lines]
    lines = [ln for ln in lines if ln["end"] - ln["start"] > 0.2]
    ref = {"turns": turns, "lines": lines, "chunk_s": float(rng.choice([15, 20, 25, 28])), "tags": tags,
           "names": {lab: v for lab, v in zip(labels, voices_)}}
    return mix, ref


def _stretch(a: np.ndarray, factor: float) -> np.ndarray:
    """The clip played `factor` times faster: pitch and resonances move up
    together, as from a shorter voice (a different person, alike in accent
    and manner: the hardest kind to tell apart)."""
    n = int(len(a) / factor)
    return np.interp(np.arange(n) * factor, np.arange(len(a)), a).astype(np.float32)


VARIANTS = (0.9, 1.1)      # the hard set's extra people: each voice a little lower and higher


def with_variants(pool: dict) -> dict:
    out = dict(pool)
    for v, clips in pool.items():
        for f in VARIANTS:
            out[f"{v}~{f}"] = {k: [_stretch(a, f) for a in c] for k, c in clips.items()}
    return out


def make_hard_case(rng, pool: dict, split_voices: list[str], idx: int) -> tuple[np.ndarray, dict]:
    """A call with many people on the other side: 4 to 8 voices, look-alike
    pairs (one voice's UK and US accent, a voice and its lower or higher
    variant), more short replies and more talking over each other, phone
    audio and noise. Longer than the ordinary set (4 to 7 minutes)."""
    n_spk = int(rng.choice([4, 5, 5, 6, 6, 7, 8]))
    names = list(pool)
    voices_: list[str] = []
    if rng.random() < 0.7:                                      # one voice in two accents
        pairs = [b for b in PAIRED if f"{b} {UK}" in split_voices]
        b = pairs[int(rng.integers(len(pairs)))]
        voices_ += [f"{b} {UK}", f"{b} {US}"]
    if rng.random() < 0.5:                                      # a voice and its variant
        base = [v for v in split_voices if v not in voices_]
        v = base[int(rng.integers(len(base)))]
        voices_ += [v, f"{v}~{VARIANTS[int(rng.integers(len(VARIANTS)))]}"]
    rest = [v for v in names if v not in voices_ and v.split("~")[0] not in voices_]
    rng.shuffle(rest)
    for v in rest:
        if len(voices_) >= n_spk:
            break
        if all(v.split("~")[0] != w.split("~")[0] for w in voices_):
            voices_.append(v)
    voices_ = voices_[:n_spk]
    n_spk = len(voices_)
    labels = [chr(65 + i) for i in range(n_spk)]
    tags = ["hard", f"n{n_spk}"]
    if any("~" in v for v in voices_) or sum(1 for v in voices_ if UK in v or US in v) >= 2:
        tags.append("similar")
    phone = {lab: rng.random() < 0.5 for lab in labels}
    gain = {lab: 10 ** (rng.uniform(-14, 4) / 20) for lab in labels}
    weights = rng.dirichlet(np.ones(n_spk) * 1.0)
    overlap_p = 0.3 if rng.random() < 0.7 else 0.0
    if overlap_p:
        tags.append("overlap")
    target = rng.uniform(240, 420)
    turns, clips, lines = [], [], []
    t, prev, prev2 = 0.5, None, None
    used = {v: 0 for v in voices_}
    while t < target:
        if prev2 is not None and rng.random() < 0.45:
            k = prev2
        else:
            choices = [i for i in range(n_spk) if i != prev]
            p = weights[choices] / weights[choices].sum()
            k = int(rng.choice(choices, p=p))
        v = voices_[k]
        short = rng.random() < 0.35
        if short:
            parts = [pool[v]["short"][int(rng.integers(len(SHORT)))]]
        else:
            m = int(rng.choice([1, 1, 2, 3]))
            parts = []
            for _ in range(m):
                parts.append(pool[v]["long"][used[v] % len(SENTENCES)])
                used[v] += 1 + int(rng.integers(3))
        gap = rng.normal(0.3, 0.3)
        if overlap_p and rng.random() < overlap_p and turns:
            gap = -rng.uniform(0.3, 1.5)
        gap = max(gap, 0.05) if gap >= 0 or not overlap_p else gap
        start = max(0.2, t + gap)
        cur = start
        sent_spans = []
        for j, a in enumerate(parts):
            if j:
                cur += rng.uniform(0.15, 0.45)
            clips.append((labels[k], cur, a))
            sent_spans.append((cur, cur + len(a) / RATE))
            cur += len(a) / RATE
        turns.append({"speaker": labels[k], "start": round(start, 3), "end": round(cur, 3)})
        group = [sent_spans[0]]
        for s in sent_spans[1:]:
            if s[1] - group[0][0] < 9 and rng.random() < 0.6:
                group.append(s)
            else:
                lines.append([group[0][0], group[-1][1]])
                group = [s]
        lines.append([group[0][0], group[-1][1]])
        if short and len(lines) >= 2 and rng.random() < 0.3 and start - lines[-2][1] < 0.6:
            lines[-2][1] = lines[-1][1]
            lines.pop()
        prev2, prev = prev, k
        t = max(t, cur)
    total = int((t + 1.0) * RATE)
    mix = np.zeros(total, dtype=np.float32)
    for lab, at, a in clips:
        x = _phone(a) if phone[lab] else a
        x = x * gain[lab]
        i = int(at * RATE)
        mix[i:i + len(x)] += x[:total - i]
    speech_rms = float(np.sqrt(np.mean(mix[mix != 0] ** 2))) if np.any(mix) else 0.1
    if rng.random() < 0.7:
        snr = rng.uniform(6, 20)
        tags.append("noisy" if snr < 12 else "noise")
        mix += _pink(total, rng) * speech_rms / (10 ** (snr / 20))
    else:
        mix += _pink(total, rng) * speech_rms / (10 ** (45 / 20))
    peak = float(np.abs(mix).max())
    if peak > 0.99:
        mix *= 0.99 / peak
    jit = lambda: float(rng.uniform(-0.15, 0.15))  # noqa: E731
    lines = [{"start": round(max(0.0, a + jit()), 3), "end": round(b + jit(), 3)} for a, b in lines]
    lines = [ln for ln in lines if ln["end"] - ln["start"] > 0.2]
    ref = {"turns": turns, "lines": lines, "chunk_s": float(rng.choice([15, 20, 25, 28])), "tags": tags,
           "names": {lab: v for lab, v in zip(labels, voices_)}}
    return mix, ref


def _reverb(x: np.ndarray, rt60: float, rng) -> np.ndarray:
    """A room's echo: the track convolved with decaying noise (RT60 seconds)."""
    n = int(rt60 * RATE)
    if n < 16:
        return x
    t = np.arange(n) / RATE
    ir = rng.normal(0, 1, n) * np.exp(-6.9 * t / rt60)
    ir[0] = 1.0 / 0.25                                  # the direct sound stays the loudest part
    ir *= 0.25 / np.sqrt(np.sum(ir ** 2))
    size = 1 << int(np.ceil(np.log2(len(x) + n)))
    y = np.fft.irfft(np.fft.rfft(x, size) * np.fft.rfft(ir, size), size)[:len(x)]
    return y.astype(np.float32)


def _music(n: int, rng) -> np.ndarray:
    """Background music, roughly: chords of a few tones with their overtones,
    a new chord every half second, and a soft beat."""
    out = np.zeros(n, dtype=np.float32)
    step = RATE // 2
    t = np.arange(step) / RATE
    env = np.minimum(1.0, np.minimum(t, t[::-1]) * 40)
    for i in range(0, n, step):
        seg = np.zeros(step)
        for f in rng.choice([196, 220, 247, 262, 294, 330, 349, 392, 440, 494], size=3, replace=False):
            for h, a in ((1, 1.0), (2, 0.5), (3, 0.25)):
                seg += a * np.sin(2 * np.pi * f * h * t + rng.uniform(0, 6.3))
        seg *= env
        if (i // step) % 2 == 0:                        # the beat
            seg[:800] += rng.normal(0, 2.0, 800) * np.exp(-np.arange(800) / 150)
        out[i:i + step] = seg[:max(0, min(step, n - i))]
    return (out / (np.std(out) or 1.0)).astype(np.float32)


def make_room_case(rng, pool: dict, split_voices: list[str], idx: int) -> tuple[np.ndarray, dict]:
    """An in-person meeting heard by one microphone, 12 to 25 minutes: the
    owner (A, nearest the microphone, heard most) alone (a third of the
    cases: dictating, thinking aloud) or with 1 to 3 others, further away
    (quieter, more of the room's echo). What a room does to a long
    recording: a noisy stretch, music for a while, the owner moving nearer
    and further; and someone else talking on for minutes. The owner's voice
    heard differently for a while must not become a second person."""
    n_spk = int(rng.choice([1, 1, 1, 2, 2, 3, 4]))
    rest = list(split_voices)
    rng.shuffle(rest)
    voices_ = rest[:n_spk]
    labels = [chr(65 + i) for i in range(n_spk)]
    tags = ["room", f"n{n_spk}"]
    own = rng.uniform(0.4, 0.65) if n_spk > 1 else 1.0
    weights = np.concatenate([[own], rng.dirichlet(np.ones(n_spk - 1) * 2.0) * (1 - own)]) if n_spk > 1 \
        else np.ones(1)
    target = rng.uniform(720, 1500)
    talk_on = None                                      # (who, from, to): someone else holds the floor
    if n_spk > 1 and rng.random() < 0.4:
        a = rng.uniform(0.2, 0.7) * target
        talk_on = (int(rng.integers(1, n_spk)), a, a + rng.uniform(120, 240))
        tags.append("talks-on")
    turns, clips, lines = [], [], []
    t, prev = 0.5, None
    used = {v: 0 for v in voices_}
    while t < target:
        if n_spk == 1:
            k = 0
        elif talk_on and talk_on[1] <= t < talk_on[2]:
            k = talk_on[0] if prev != talk_on[0] or rng.random() < 0.8 else 0
        else:
            choices = [i for i in range(n_spk) if i != prev]
            p = weights[choices] / weights[choices].sum()
            k = int(rng.choice(choices, p=p))
        v = voices_[k]
        on = bool(talk_on and talk_on[1] <= t < talk_on[2])
        short = rng.random() < (0.6 if on and k == 0 else 0.25)
        if short:
            parts = [pool[v]["short"][int(rng.integers(len(SHORT)))]]
        else:
            m = int(rng.choice([1, 2, 2, 3, 4]))
            parts = []
            for _ in range(m):
                parts.append(pool[v]["long"][used[v] % len(SENTENCES)])
                used[v] += 1 + int(rng.integers(3))
        start = max(0.2, t + max(0.05, rng.normal(0.5, 0.4)))
        if n_spk == 1 and rng.random() < 0.2:
            start += rng.uniform(2, 12)                  # alone: pauses to think
        cur = start
        sent_spans = []
        for j, a in enumerate(parts):
            if j:
                cur += rng.uniform(0.15, 0.6)
            clips.append((k, cur, a))
            sent_spans.append((cur, cur + len(a) / RATE))
            cur += len(a) / RATE
        if turns and turns[-1]["speaker"] == labels[k] and start - turns[-1]["end"] < 1.0:
            turns[-1]["end"] = round(cur, 3)
        else:
            turns.append({"speaker": labels[k], "start": round(start, 3), "end": round(cur, 3)})
        group = [sent_spans[0]]
        for sp in sent_spans[1:]:
            if sp[1] - group[0][0] < 9 and rng.random() < 0.6:
                group.append(sp)
            else:
                lines.append([group[0][0], group[-1][1]])
                group = [sp]
        lines.append([group[0][0], group[-1][1]])
        prev = k
        t = max(t, cur)
    total = int((t + 1.0) * RATE)
    tracks = np.zeros((n_spk, total), dtype=np.float32)
    for k, at, a in clips:
        i = int(at * RATE)
        tracks[k, i:i + len(a)] += a[:total - i]
    mix = np.zeros(total, dtype=np.float32)
    for k in range(n_spk):
        far = k > 0
        x = _reverb(tracks[k], rng.uniform(0.3, 0.6) if far else rng.uniform(0.05, 0.15), rng)
        gain = 10 ** ((rng.uniform(-10, -2) if far else 0.0) / 20)
        if k == 0 and rng.random() < 0.5:                # the owner moves: up to 6 dB nearer and further
            period = rng.uniform(300, 900)
            gain = gain * 10 ** (6 * np.sin(2 * np.pi * np.arange(total) / RATE / period
                                            + rng.uniform(0, 6.3)) / 20)
            tags.append("moving")
        mix += (x * gain).astype(np.float32)
    speech_rms = float(np.sqrt(np.mean(mix[np.abs(mix) > 1e-4] ** 2))) if np.any(mix) else 0.1
    mix += _pink(total, rng) * speech_rms / (10 ** (rng.uniform(25, 40) / 20))
    dur = total / RATE
    if rng.random() < 0.5:                               # a noisy stretch
        a = int(rng.uniform(0.1, 0.7) * dur * RATE)
        b = min(total, a + int(rng.uniform(120, 360) * RATE))
        mix[a:b] += _pink(b - a, rng) * speech_rms / (10 ** (rng.uniform(6, 12) / 20))
        tags.append("noisy-stretch")
    if rng.random() < 0.4:                               # music for a while
        a = int(rng.uniform(0.1, 0.7) * dur * RATE)
        b = min(total, a + int(rng.uniform(90, 300) * RATE))
        mix[a:b] += _music(b - a, rng) * speech_rms / (10 ** (rng.uniform(6, 14) / 20))
        tags.append("music")
    peak = float(np.abs(mix).max())
    if peak > 0.99:
        mix *= 0.99 / peak
    jit = lambda: float(rng.uniform(-0.15, 0.15))  # noqa: E731
    lines = [{"start": round(max(0.0, a + jit()), 3), "end": round(b + jit(), 3)} for a, b in lines]
    lines = [ln for ln in lines if ln["end"] - ln["start"] > 0.2]
    ref = {"turns": turns, "lines": lines, "chunk_s": float(rng.choice([15, 20, 25, 28])), "tags": tags,
           "names": {lab: v for lab, v in zip(labels, voices_)}}
    return mix, ref


def cmd_make(args) -> None:
    import soundfile as sf
    out = Path(args.dir)
    out.mkdir(parents=True, exist_ok=True)
    split_voices = voice_names(args.split)
    pool = render(Path(args.cache), split_voices)
    if args.hard:
        pool = with_variants(pool)
    rng = np.random.default_rng(args.seed)
    for i in range(args.cases):
        make = make_room_case if args.room else make_hard_case if args.hard else make_case
        audio, ref = make(rng, pool, split_voices, i)
        case = out / f"{args.split}_{i:03d}"
        case.mkdir(exist_ok=True)
        sf.write(str(case / "audio.wav"), audio, RATE, subtype="PCM_16")
        (case / "ref.json").write_text(json.dumps(ref))
    print(f"{args.cases} cases in {out}")


def main(argv=None) -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("make")
    m.add_argument("dir")
    m.add_argument("--seed", type=int, default=7)
    m.add_argument("--cases", type=int, default=40)
    m.add_argument("--split", choices=["dev", "test"], default="dev")
    m.add_argument("--hard", action="store_true", help="many people on the call (make_hard_case)")
    m.add_argument("--room", action="store_true", help="long in-person meetings at one microphone (make_room_case)")
    m.add_argument("--cache", default=str(Path(tempfile.gettempdir()) / "waffler_say_cache"))
    for name in ("run", "memory", "real", "room"):
        r = sub.add_parser(name)
        r.add_argument("dir")
        r.add_argument("--embedder", default="spectral", help="spectral, model:PATH or onnx:PATH")
        r.add_argument("--cache", default="", help="a file keeping what was measured (SQLite)")
        r.add_argument("--json", action="store_true")
        r.add_argument("--verbose", action="store_true")
        r.add_argument("--source", default="mic")
        r.add_argument("--mode", choices=sorted(ROOM_MODES), default="split", help="room: how the microphone is split")
    a = p.parse_args(argv)
    {"make": cmd_make, "run": cmd_run, "memory": cmd_memory, "real": cmd_real, "room": cmd_room}[a.cmd](a)


if __name__ == "__main__":
    main()
