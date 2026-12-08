"""Proposed fixes tried offline on a finished run, without touching src/.

    python scripts/bench/experiments.py --repo REPO --results RUN_RESULTS --out DIR [--guard reanchor] [--echo time]

Each chunk is written down again from what the model already said for it
(the run keeps every chunk's raw segments), through this checkout's own
clean_segments, Vocabulary corrections, drop_echo, label_chunk and settle,
in the recorder's order. With no option it must give back the run itself
(checked and printed). The options swap in one proposed change each:

  --guard reanchor  a line the made-up-lines guard would drop only because no
                    voice is under its time, while voice in the same chunk is
                    not under any kept line, is kept and moved to that voice
                    (the model often dates a line after a silence 0.0 to 7.0 s)
  --echo time       drop_echo drops a microphone line only when the call side
                    was speaking under it (a reply that repeats the other
                    person's words, said after them, stays)
  --echo short      drop_echo as now, but a short line (6 words or fewer) said
                    while the call side was quiet stays, and an unsure line is
                    dropped for that alone only with 3+ words or shared words
  --echo seq        drop_echo drops a microphone line when it is a near copy,
                    word order and all, of a call-side line said at about the
                    same time (or an unsure line of 3+ words said over the
                    call side); a short reply repeating a few words stays

  --speakers quiet  each line measured at a normal level before its voice is
                    measured (the built-in measurement ignores frames below
                    -55 dBFS, so a quiet call side gets no speaker)
  --speakers halves[:B]  a line whose two halves sound like different people
                    (cosine of their voiceprints below B, 0.5) is not measured
  --speakers snr[:M]  only frames M dB (15) above the line's own noise floor
                    are measured
  --speakers relfloor[:M]  the -55 dBFS frame floor replaced by one M dB (6)
                    above the line's own noise floor
  --speakers apart:X  two voices kept apart only at distance ratio X
                    (diarize.APART is 1.5)

The output folder holds result files in the run's shape, for score.py.
"""
from __future__ import annotations

import argparse
import copy
import io
import json
import os
import re
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
RATE = 16000


def setup(repo: Path, vocab, sounds) -> None:
    tmp = Path(tempfile.mkdtemp(prefix="bench-exp-"))
    for sub in ("data", "meetings", "home"):
        (tmp / sub).mkdir()
    if vocab:
        (tmp / "data" / "vocab.json").write_text(json.dumps(vocab))
        (tmp / "data" / "vocab_sounds.json").write_text(json.dumps(sounds or {}))
    os.environ.update(WAFFLER_DATA_DIR=str(tmp / "data"), WAFFLER_MEETINGS_HOME=str(tmp / "meetings"),
                      HOME=str(tmp / "home"), NATTER_NO_KEYRING="1")
    sys.path.insert(0, str(repo / "src"))
    sys.path.insert(0, str(repo))
    globals()["TMP"] = tmp


def reanchored(raw, audio, kept):
    """`kept` (clean_segments' answer) plus the raw lines dropped only for
    having no voice under their time, moved onto voice no kept line covers."""
    import numpy as np
    from src.meetings import transcribe as T
    from src.meetings.audioproc import voiced_mask
    mask = voiced_mask(audio)
    w = 0.03
    covered = np.zeros(len(mask), dtype=bool)
    for s in kept:
        a, b = max(0, int((s["start_s"] - 0.3) / w)), int(np.ceil((s["end_s"] + 0.3) / w))
        covered[a:b] = True
    free = mask & ~covered
    idx = np.flatnonzero(free)
    runs = []
    if len(idx):
        a = b = idx[0]
        for i in idx[1:]:
            if (i - b) * w > 1.0:
                runs.append([a, b])
                a = i
            b = i
        runs.append([a, b])
    kept_text = {s["text"] for s in kept}
    out = list(kept)
    for seg in raw or []:
        text = " ".join(str(seg.get("text", "")).split())
        if not text:
            continue
        text = T.strip_signoffs(text)
        if text in kept_text:
            continue
        logprob = float(seg.get("avg_logprob", 0.0) or 0.0)
        no_speech = float(seg.get("no_speech_prob", 0.0) or 0.0)
        if logprob < -1.0 or (no_speech > 0.6 and logprob < -0.5) or T._loop_ratio(text) > T._LOOP_RATIO:
            continue
        if T.is_outro(text):
            continue                                    # a lone thanks or sign-off: the guard's call stands
        letters = sum(ch.isalpha() for ch in text)
        best = None
        for r in runs:
            voiced = float(mask[r[0]:r[1] + 1].sum()) * w
            if voiced < 0.3 or (letters > T._MIN_LETTERS_TO_JUDGE and letters / voiced > T._MAX_LETTERS_PER_VOICED_S):
                continue
            dist = abs(r[0] * w - float(seg.get("start", 0.0)))
            if best is None or dist < best[0]:
                best = (dist, r)
        if best is None:
            continue
        r = best[1]
        runs.remove(r)
        out.append({"start_s": r[0] * w, "end_s": (r[1] + 1) * w, "text": text, "logprob": logprob,
                    "reanchored": True})
    return sorted(out, key=lambda s: s["start_s"])


def drop_echo_time(R, mic, system, system_audio=None, chunk_start_s=0.0):
    """drop_echo, with the call side required to be speaking under the line."""
    from src.meetings import audioproc
    if not mic or (not system and system_audio is None):
        return mic
    mask = audioproc.voiced_mask(system_audio) if system_audio is not None else None
    kept = []
    for m in mic:
        words = [x.lower() for x in R._WORD.findall(m["text"])]
        near = set()
        for s in system:
            if s["start_s"] <= m["end_s"] + 3 and s["end_s"] >= m["start_s"] - 3:
                near.update(x.lower() for x in R._WORD.findall(s["text"]))
        share = (sum(1 for x in words if x in near) / len(words)) if words else 0.0
        covered = 0.0
        if mask is not None:
            a, b = m["start_s"] - chunk_start_s, m["end_s"] - chunk_start_s
            covered = audioproc.voiced_between(mask, a, b) / max(0.3, b - a)
        if covered >= 0.6 and ((len(words) >= 3 and share >= 0.6) or (len(words) >= 3 and m.get("logprob", 0.0) < -0.6)):
            continue
        kept.append(m)
    return kept


def drop_echo_seq(R, mic, system, system_audio=None, chunk_start_s=0.0):
    """drop_echo, judged line against line: a microphone line goes when it is a
    near copy (word order and all) of a call-side line said at about the same
    time, or when the model was unsure of a line of three words or more said
    while the call side was speaking. A short reply that repeats a few of the
    other person's words ("Sorry, the old database?") stays."""
    import difflib
    from src.meetings import audioproc
    if not mic or (not system and system_audio is None):
        return mic
    mask = audioproc.voiced_mask(system_audio) if system_audio is not None else None
    kept = []
    for m in mic:
        words = [x.lower() for x in R._WORD.findall(m["text"])]
        copy_of = False
        for s in system:
            if s["start_s"] <= m["end_s"] + 1.5 and s["end_s"] >= m["start_s"] - 1.5:
                other = [x.lower() for x in R._WORD.findall(s["text"])]
                if len(words) >= 3 and difflib.SequenceMatcher(a=words, b=other, autojunk=False).ratio() >= 0.6:
                    copy_of = True
                    break
        if copy_of:
            continue
        if mask is not None and len(words) >= 3:
            a, b = m["start_s"] - chunk_start_s, m["end_s"] - chunk_start_s
            covered = audioproc.voiced_between(mask, a, b) / max(0.3, b - a)
            if covered >= 0.6 and m.get("logprob", 0.0) < -0.6:
                continue
        kept.append(m)
    return kept


def drop_echo_short(R, mic, system, system_audio=None, chunk_start_s=0.0):
    """drop_echo as it is, with two exceptions: a short line (six words or
    fewer) said while the call side was quiet is a reply, not an echo; and a
    line the model was unsure of is dropped for that alone only when it has
    three words or more or shares some words with the call side (so a
    "Right." said over the other person stays)."""
    from src.meetings import audioproc
    if not mic or (not system and system_audio is None):
        return mic
    mask = audioproc.voiced_mask(system_audio) if system_audio is not None else None
    kept = []
    for m in mic:
        words = [x.lower() for x in R._WORD.findall(m["text"])]
        near = set()
        for s in system:
            if s["start_s"] <= m["end_s"] + 3 and s["end_s"] >= m["start_s"] - 3:
                near.update(x.lower() for x in R._WORD.findall(s["text"]))
        share = (sum(1 for x in words if x in near) / len(words)) if words else 0.0
        covered = None
        if mask is not None:
            a, b = m["start_s"] - chunk_start_s, m["end_s"] - chunk_start_s
            covered = audioproc.voiced_between(mask, a, b) / max(0.3, b - a)
        reply = len(words) <= 6 and covered is not None and covered < 0.3
        if len(words) >= 3 and share >= 0.75 and not reply:
            continue
        if covered is not None and covered >= 0.6 and ((len(words) >= 4 and share >= 0.6)
                                                       or (m.get("logprob", 0.0) < -0.6
                                                           and (len(words) >= 3 or share >= 0.3))):
            continue
        kept.append(m)
    return kept


def patch_speakers(spec: str) -> None:
    """Speaker-code experiments: `quiet` measures each line at a normal
    level (the built-in measurement drops frames below -55 dBFS, so a quiet
    call side gets no speaker); `apart:X` keeps two voices apart only at
    distance ratio X (diarize.APART, 1.5 today)."""
    import numpy as np
    from src.meetings import diarize, speakers as SP
    for part in [x for x in spec.split(",") if x]:
        if part == "quiet":
            real_clip = SP._clip

            def _clip(pieces, a, b):
                x = real_clip(pieces, a, b)
                if x is None or not len(x):
                    return x
                w = 480
                n = len(x) // w
                if n == 0:
                    return x
                r = np.sqrt((x[:n * w].reshape(n, w).astype(np.float64) ** 2).mean(axis=1))
                top = float(np.percentile(r, 95))
                return (x * (0.1 / top)).astype(np.float32) if top > 1e-6 else x
            SP._clip = _clip
        elif part.startswith("halves"):
            # a line whose first and second halves sound like two different
            # people is not measured (it would average two voices into a
            # third, phantom speaker); it then goes with its neighbours.
            from src.meetings import voices as VO
            bar = float(part.split(":", 1)[1]) if ":" in part else 0.5
            real_features = VO.SpectralEmbedder.features

            def features(self, audio, _real=real_features, _bar=bar):
                f = _real(self, audio)
                if f is None or len(audio) < 3 * VO.RATE:
                    return f
                half = len(audio) // 2
                a, b = _real(self, audio[:half]), _real(self, audio[half:])
                if a is None or b is None:
                    return f
                pa, pb = self.print_of(a), self.print_of(b)
                if pa is not None and pb is not None and float(pa @ pb) < _bar:
                    return None
                return f
            VO.SpectralEmbedder.features = features
        elif part.startswith("relfloor"):
            # the -55 dBFS floor replaced by one relative to the line: frames
            # within 30 dB of its loudest and M dB above its own noise floor
            # (a quiet line is measured; noise between words is not)
            from src.meetings import voices as VO
            margin = float(part.split(":", 1)[1]) if ":" in part else 6.0

            def voiced(loud, _m=margin):
                if not len(loud):
                    return np.zeros(0, dtype=bool)
                top = float(np.percentile(loud, 95))
                floor = float(np.percentile(loud, 10))
                return (loud > top - 30.0) & (loud > floor + _m) & (loud > -90.0)
            VO.voiced = voiced
        elif part.startswith("snr"):
            # only frames well above the line's own noise floor are measured
            # (noise between words otherwise becomes part of "the voice")
            from src.meetings import voices as VO
            margin = float(part.split(":", 1)[1]) if ":" in part else 15.0

            def voiced(loud, _m=margin):
                if not len(loud):
                    return np.zeros(0, dtype=bool)
                top = float(np.percentile(loud, 95))
                floor = float(np.percentile(loud, 10))
                return (loud > top - 30.0) & (loud > -55.0) & (loud > floor + _m)
            VO.voiced = voiced
        elif part.startswith("apart:"):
            diarize.APART = float(part.split(":", 1)[1])
        else:
            raise SystemExit(f"unknown speakers experiment {part}")


def rerun(res: dict, tracks: dict, guard: str, echo: str):
    """The run's chunks written down again; returns (lines, speakers page)."""
    import numpy as np
    import soundfile as sf
    from src.meetings import audioproc, recorder as R, speakers as SP, transcribe as T, vocab as V
    from src.meetings.store import Store
    store = Store(TMP / f"{res['id']}.db")
    store.set_settings({"split_call_voices": True, "split_room_voices": False, "auto_enhance": False})
    note = store.create_note(res["id"])
    nid = note["id"]
    settings = store.settings()
    vocab = V.words()
    by_start: dict[float, dict] = {}
    for a in res.get("asr", []):
        by_start.setdefault(float(a["chunk_start"]), {})[a["source"]] = a      # exact: a rounded start moves every clip
    new_asr, new_echo = [], []
    for start in sorted(by_start):
        calls = by_start[start]
        heard, per_source = {}, {}
        for src, a in calls.items():
            n = int(round(a["len_s"] * RATE))
            i0 = int(round(start * RATE))
            raw_audio = tracks[src][i0:i0 + n]
            if len(raw_audio) < n:
                raw_audio = np.pad(raw_audio, (0, n - len(raw_audio)))
            audio, _ = sf.read(io.BytesIO(audioproc.to_flac(raw_audio)), dtype="float32", always_2d=False)
            heard[src] = audio
            entry = dict(a)
            if a.get("raw") is None:                  # nothing was sent (no voice) or it failed
                segs = copy.deepcopy(a.get("final") or [])
            else:
                kept = T.clean_segments(a["raw"], audio)
                if guard == "reanchor":
                    kept = reanchored(a["raw"], audio, kept)
                segs = V.correct(kept, vocab)
                entry.update(clean=copy.deepcopy(kept), final=copy.deepcopy(segs))
            new_asr.append(entry)
            per_source[src] = [{"start_s": start + s["start_s"], "end_s": start + s["end_s"], "text": s["text"],
                                "source": src, "session_n": 1, "logprob": s.get("logprob", 0.0)} for s in segs]
        if "mic" in per_source:
            mic_in = copy.deepcopy(per_source["mic"])
            if echo == "time":
                per_source["mic"] = drop_echo_time(R, per_source["mic"], per_source.get("system", []),
                                                   heard.get("system"), start)
            elif echo == "short":
                per_source["mic"] = drop_echo_short(R, per_source["mic"], per_source.get("system", []),
                                                    heard.get("system"), start)
            elif echo == "seq":
                per_source["mic"] = drop_echo_seq(R, per_source["mic"], per_source.get("system", []),
                                                  heard.get("system"), start)
            else:
                per_source["mic"] = R.drop_echo(per_source["mic"], per_source.get("system", []),
                                                heard.get("system"), start)
            new_echo.append({"mic_in": mic_in, "mic_out": copy.deepcopy(per_source["mic"])})
        SP.label_chunk(store, nid, per_source, {n: [(start, x)] for n, x in heard.items()}, settings)
        store.add_chunk_lines(nid, [s for segs in per_source.values() for s in segs], [])
    SP.settle(store, nid)
    lines = [{"source": s["source"], "start": s["start_s"], "end": s["end_s"], "text": s["text"],
              "speaker": s.get("speaker") or "", "who": s.get("who") or ""} for s in store.segments(nid)]
    page = SP.for_page(store, nid).get("speakers", [])
    store.close()
    return lines, page, new_asr, new_echo


def main(argv=None) -> None:
    sys.path.insert(0, str(HERE))
    import generate
    import replay
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--repo", required=True)
    p.add_argument("--audio", default=str(generate.default_out()))
    p.add_argument("--results", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--guard", default="", choices=["", "reanchor"])
    p.add_argument("--echo", default="", choices=["", "time", "seq", "short"])
    p.add_argument("--speakers", default="", help="quiet and/or apart:X (comma-separated)")
    p.add_argument("--only", default="")
    a = p.parse_args(argv)
    audio, results, out = Path(a.audio), Path(a.results), Path(a.out)
    manifest = json.loads((audio / "manifest.json").read_text())
    setup(Path(a.repo).resolve(), manifest.get("vocab"), manifest.get("sounds_like"))
    if a.speakers:
        patch_speakers(a.speakers)
    out.mkdir(parents=True, exist_ok=True)
    for p_ in sorted(results.glob("m*__*.json")):
        if a.only not in p_.stem:
            continue
        res = json.loads(p_.read_text())
        if res.get("error"):
            continue
        truth, tracks = replay.tracks_for(audio, res["id"], res.get("start_pads", {}))
        if not truth.get("vocab", True):
            os.environ["BENCH_NOVOCAB"] = "1"
            vfile = Path(os.environ["WAFFLER_DATA_DIR"]) / "vocab.json"
            saved = vfile.read_text() if vfile.exists() else None
            if vfile.exists():
                vfile.unlink()
        else:
            saved = None
        lines, page, new_asr, new_echo = rerun(res, tracks, a.guard, a.echo)
        if saved is not None:
            (Path(os.environ["WAFFLER_DATA_DIR"]) / "vocab.json").write_text(saved)
        new = {k: res[k] for k in ("id", "kind", "cuts", "timing", "status", "start_pads", "repo_head", "model")
               if k in res}
        new.update({"lines": lines, "speakers": page, "asr": new_asr, "echo": new_echo,
                    "experiment": {"guard": a.guard, "echo": a.echo, "speakers": a.speakers}})
        (out / p_.name).write_text(json.dumps(new, indent=1))
        same = sum(1 for x, y in zip(res["lines"], lines) if x["text"] == y["text"] and x["who"] == y["who"])
        print(f"{res['id']:28s} lines {len(lines):3d} (run {len(res['lines'])}), same as the run: {same}")


if __name__ == "__main__":
    main()
