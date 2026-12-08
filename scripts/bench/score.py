"""Score the benchmark: each item's result against its truth.

    python scripts/bench/score.py [--audio DIR] [--results DIR] [--out scores.json]

Per meeting (each channel, and both together): word error rate (textnorm.py
says what counts as the same word), names and Vocabulary words right,
numbers right, everyday words turned into names, UK spellings kept, words
written where nobody spoke, made-up phrases inside real lines, words lost
near chunk cuts, Me/Them leakage, who-said-what (time-based error rate, words
under the wrong person, speakers found against the real number), short
replies kept, what the made-up-lines guard and the echo filter removed (real
or not), what the Vocabulary's corrections fixed or broke, time and memory.
Per dictation: the same word measures, punctuation, and nothing typed for
silence.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import textnorm as tn  # noqa: E402

STOP = set("""a an the and or but if then so to of in on at by for with from as is are was were be been being it its
this that these those there here we you they he she i me my our your their them us our ours not no yes do does did
have has had will would can could should shall may might just also very really about into out up down over than
too what which who whom when where why how all any some each other such only own same can will just dont im ive
ill id thats its lets okay yeah right well one two""".split())

COLLAR = 0.25
FRAME_S = 0.01


# ── helpers ─────────────────────────────────────────────────────────────────

def tokens_of(lines: list[dict]) -> tuple[list[str], list[int]]:
    toks, owner = [], []
    for k, ln in enumerate(lines):
        t = tn.normalise(ln["text"])
        toks += t
        owner += [k] * len(t)
    return toks, owner


def word_times(lines: list[dict]) -> list[float]:
    """Each reference word's time, spread evenly over its line."""
    out = []
    for ln in lines:
        t = tn.normalise(ln["text"])
        m = len(t)
        for i in range(m):
            out.append(ln["start"] + (i + 0.5) / m * (ln["end"] - ln["start"]))
    return out


def overlap(a0, a1, b0, b1) -> float:
    return max(0.0, min(a1, b1) - max(a0, b0))


def lexicon(manifest: dict) -> dict:
    vocab = [v.lower() for v in manifest.get("vocab", [])]
    # the everyday word as the normaliser writes it ("zero" is "0")
    looks = {}
    for k, v in manifest.get("lookalikes", {}).items():
        norm = tn.normalise(k)
        looks[norm[0] if norm else k.lower()] = v.lower()
    return {"vocab": set(vocab), "other": {n.lower() for n in manifest.get("other_names", [])},
            "lookalikes": looks,
            "uk": [w.lower() for w in manifest.get("uk_words", [])]}


def _same_name(ref: str, hyp: str | None) -> bool:
    if hyp is None:
        return False
    return hyp == ref or hyp == ref + "s" or hyp + "s" == ref


def word_measures(ref: list[str], hyp: list[str], ops: list[tuple], lex: dict) -> dict:
    """Counts from one alignment: errors, names, numbers, look-alikes, made-up runs."""
    c = {"ref": len(ref), "hyp": len(hyp), "sub": 0, "del": 0, "ins": 0,
         "vocab_n": 0, "vocab_ok": 0, "other_n": 0, "other_ok": 0, "num_n": 0, "num_ok": 0,
         "lookalike_n": 0, "lookalike_named": 0, "made_up_runs": 0, "made_up_words": 0}
    misses: list[str] = []
    made_up: list[str] = []
    run: list[int] = []
    for ri, hi, op in ops + [(None, None, "end")]:
        if op == "ins":
            run.append(hi)
            c["ins"] += 1
            continue
        if len(run) >= 3:
            c["made_up_runs"] += 1
            c["made_up_words"] += len(run)
            made_up.append(" ".join(hyp[k] for k in run))
        run = []
        if op == "end":
            break
        if op in ("sub", "del"):
            c[op] += 1
        r = ref[ri]
        h = hyp[hi] if hi is not None else None
        bare = r[:-1] if r.endswith("s") and r[:-1] in lex["vocab"] | lex["other"] else r
        if bare in lex["vocab"]:
            c["vocab_n"] += 1
            ok = _same_name(bare, h)
            c["vocab_ok"] += ok
            if not ok:
                misses.append(f"{bare}->{h or '-'}")
        elif bare in lex["other"]:
            c["other_n"] += 1
            ok = _same_name(bare, h)
            c["other_ok"] += ok
            if not ok:
                misses.append(f"{bare}->{h or '-'}")
        if re.search(r"\d", r):
            c["num_n"] += 1
            c["num_ok"] += h == r
        if r in lex["lookalikes"]:
            c["lookalike_n"] += 1
            c["lookalike_named"] += h is not None and _same_name(lex["lookalikes"][r], h)
    c["name_misses"] = misses
    c["made_up_examples"] = made_up
    return c


def uk_spelling(ref_text: str, hyp_text: str, lex: dict) -> dict:
    us = {v: k for k, v in tn.US_UK.items()}
    low_h = tn.fold(hyp_text).lower()
    uk_n = us_n = 0
    for w in lex["uk"]:
        if not re.search(rf"\b{w}\b", tn.fold(ref_text).lower()):
            continue
        uk_n += len(re.findall(rf"\b{w}\b", low_h))
        alt = us.get(w) or (w.replace("is", "iz") if re.search(r"is(e|es|ed|ing|ation)$", w) else None)
        if alt:
            us_n += len(re.findall(rf"\b{alt}\b", low_h))
    return {"uk_kept": uk_n, "us_written": us_n}


def add(acc: dict, c: dict) -> dict:
    for k, v in c.items():
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            acc[k] = acc.get(k, 0) + v
        elif isinstance(v, list):
            acc.setdefault(k, []).extend(v)
    return acc


# ── who said what (after scripts/eval_speakers.py's scoring) ────────────────

def _assign(ov: np.ndarray) -> list[tuple[int, int]]:
    if not ov.size:
        return []
    try:
        from scipy.optimize import linear_sum_assignment
        r, c = linear_sum_assignment(-ov)
        return [(int(i), int(j)) for i, j in zip(r, c) if ov[i, j] > 0]
    except ImportError:
        pairs, ur, uc = [], set(), set()
        for flat in np.argsort(-ov, axis=None, kind="stable"):
            i, j = divmod(int(flat), ov.shape[1])
            if i in ur or j in uc or ov[i, j] <= 0:
                continue
            pairs.append((i, j))
            ur.add(i)
            uc.add(j)
        return pairs


def speaker_frames(turns: list[dict], lines: list[dict], min_talk_s: float = 2.0) -> dict:
    """DER (collar 0.25 s around each reference turn), confusion, merged, split,
    speakers found against real. `turns`: [{speaker, start, end}];
    `lines`: [{start, end, speaker}], speaker "" when a line has none."""
    end = max([t["end"] for t in turns] + [ln["end"] for ln in lines] + [0.0])
    n = int(np.ceil(end / FRAME_S)) + 1
    refs = sorted({t["speaker"] for t in turns})
    hyps = sorted({ln["speaker"] for ln in lines if ln["speaker"]})
    R = np.zeros((len(refs), n), dtype=bool)
    H = np.zeros((len(hyps), n), dtype=bool)
    U = np.zeros(n, dtype=bool)
    keep = np.ones(n, dtype=bool)
    c = int(round(COLLAR / FRAME_S))
    for t in turns:
        a, b = int(round(t["start"] / FRAME_S)), int(round(t["end"] / FRAME_S))
        R[refs.index(t["speaker"]), a:b] = True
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
    ov = (Rk[:, None, :] & Hk[None, :, :]).sum(2).astype(float) if len(refs) and len(hyps) else \
        np.zeros((len(refs), len(hyps)))
    pairs = _assign(ov)
    correct = sum(ov[i, j] for i, j in pairs)
    total = float(nref.sum())
    miss = float(np.maximum(nref - nhyp, 0).sum())
    fa = float(np.maximum(nhyp - nref, 0).sum())
    conf = float(np.minimum(nref, nhyp).sum() - correct)
    unassigned = float((U & keep & (nref > 0)).sum())
    talk = R.sum(1) * FRAME_S
    real = [i for i in range(len(refs)) if talk[i] >= min_talk_s]
    full = (R[:, None, :] & H[None, :, :]).sum(2).astype(float) if len(refs) and len(hyps) else \
        np.zeros((len(refs), len(hyps)))
    main_hyp = {i: int(np.argmax(full[i])) for i in real if full.shape[1] and full[i].max() > 0}
    merged = sum(1 for i in real if i in main_hyp and any(k != i and main_hyp.get(k) == main_hyp[i] for k in real))
    owners: dict[int, int] = {}
    for j in range(len(hyps)):
        if full[:, j].sum() * FRAME_S < min_talk_s:
            continue
        r = int(np.argmax(full[:, j]))
        owners[r] = owners.get(r, 0) + 1
    split = sum(1 for i in real if owners.get(i, 0) >= 2)
    mapping = {hyps[j]: refs[i] for i, j in pairs}
    return {"frames": total, "miss": miss, "fa": fa, "conf": conf, "unassigned": unassigned,
            "people": len(real), "merged": merged, "split": split, "n_ref": len(real),
            "n_hyp": sum(1 for j in range(len(hyps)) if H[j].sum() * FRAME_S >= 1.0), "mapping": mapping}


def speaker_words(ref_lines: list[dict], hyp_lines: list[dict], mapping: dict) -> dict:
    """Words under the wrong person: a line's words are shared among the real
    speakers it overlaps, by time; those of anyone but the one its speaker is
    matched to are under the wrong name (all of them when it matches nobody
    who spoke there). A line with no speaker counts as "no speaker"."""
    c = {"spk_words": 0, "spk_wrong": 0, "spk_none": 0, "mixed_lines": 0, "mixed_words": 0, "lines": 0}
    for ln in hyp_lines:
        words = len(tn.normalise(ln["text"]))
        if not words:
            continue
        by: dict[str, float] = {}
        for r in ref_lines:
            o = overlap(ln["start"], ln["end"], r["start"], r["end"])
            if o > 0:
                by[r["who"]] = by.get(r["who"], 0.0) + o
        if not by:
            continue
        c["lines"] += 1
        span = max(1e-6, sum(by.values()))
        if sum(1 for v in by.values() if v / span >= 0.25) >= 2:
            c["mixed_lines"] += 1
            c["mixed_words"] += words
        c["spk_words"] += words
        if not ln["speaker"]:
            c["spk_none"] += words
        else:
            # a line holding two people puts the other person's share under the wrong name
            right = by.get(mapping.get(ln["speaker"]), 0.0) / span
            c["spk_wrong"] += round(words * (1.0 - right), 2)
    return c


# ── a meeting ───────────────────────────────────────────────────────────────

def window_words(lines: list[dict], t0: float, t1: float) -> list[str]:
    out = []
    for ln in lines:
        if overlap(ln["start"], ln["end"], t0, t1) > 0:
            out += tn.normalise(ln["text"])
    return out


def _matches(words: list[str], pool: list[str]) -> float:
    if not words:
        return 0.0
    left = list(pool)
    hit = 0
    for w in words:
        if w in left:
            left.remove(w)
            hit += 1
    return hit / len(words)


def score_meeting(truth: dict, res: dict, lex: dict) -> dict:
    ref = sorted(truth["lines"], key=lambda x: (x["start"], x["end"]))
    hyp = sorted(res.get("lines", []), key=lambda x: (x["start"], x["end"]))
    cuts = sorted({c["start_s"] for c in res.get("cuts", []) if c["start_s"] > 0})
    minutes = truth["length_s"] / 60.0
    out = {"id": truth["id"], "scenario": truth["scenario"], "condition": truth["condition"],
           "minutes": round(minutes, 2), "speech_minutes": 0.0, "status": res.get("status"), "channels": {}}
    total: dict = {}
    for ch in ("mic", "system"):
        r_lines = [x for x in ref if x["channel"] == ch]
        h_lines = [x for x in hyp if x["source"] == ch]
        rt, rown = tokens_of(r_lines)
        ht, hown = tokens_of(h_lines)
        ops = tn.align(rt, ht)
        c = word_measures(rt, ht, ops, lex)
        c.update(uk_spelling(" ".join(x["text"] for x in r_lines), " ".join(x["text"] for x in h_lines), lex))
        # words where nobody spoke on this side
        inv = inv_sil = misdated = 0
        inv_text = []
        for h in h_lines:
            n = len(tn.normalise(h["text"]))
            touches = any(overlap(h["start"] - COLLAR, h["end"] + COLLAR, r["start"], r["end"]) > 0 for r in r_lines)
            if not touches:
                inv += n
                inv_text.append(h["text"][:80])
            for s0, s1 in truth.get("silence", []):
                if overlap(h["start"], h["end"], s0, s1) >= 0.5 * max(0.01, h["end"] - h["start"]):
                    if touches:
                        misdated += 1               # a real line whose time was put in the silence
                    else:
                        inv_sil += n
        c["invented_words"] = inv
        c["invented_in_silence"] = inv_sil
        c["misdated_into_silence"] = misdated
        c["invented_text"] = inv_text
        # near the chunk cuts
        times = word_times(r_lines)
        zone = [any(abs(t - x) <= 1.0 for x in cuts) for t in times]
        dels = [False] * len(rt)
        errs = [False] * len(rt)
        for ri, hi, op in ops:
            if ri is not None:
                dels[ri] = op == "del"
                errs[ri] = op != "ok"
        c["cut_zone_words"] = int(sum(zone))
        c["cut_zone_lost"] = int(sum(1 for z, d in zip(zone, dels) if z and d))
        c["cut_zone_errors"] = int(sum(1 for z, e in zip(zone, errs) if z and e))
        c["away_words"] = int(len(zone) - sum(zone))
        c["away_lost"] = int(sum(1 for z, d in zip(zone, dels) if not z and d))
        c["lines_cut_through"] = sum(1 for r in r_lines if any(r["start"] + 0.15 < x < r["end"] - 0.15 for x in cuts))
        # short replies kept (lines of three words or fewer)
        short = {k for k, r in enumerate(r_lines) if len(tn.normalise(r["text"])) <= 3}
        c["short_n"] = sum(1 for ri in range(len(rt)) if rown[ri] in short)
        c["short_ok"] = sum(1 for ri, hi, op in ops if ri is not None and rown[ri] in short and op == "ok")
        c["speech_s"] = round(sum(r["end"] - r["start"] for r in r_lines), 2)
        # words lost by kind of line: turns, overlaps, replies said over someone, interruptions
        for kind in ("turn", "overlap", "backchannel", "interrupts"):
            idx = [ri for ri in range(len(rt)) if r_lines[rown[ri]].get("kind") == kind]
            c[f"kind_{kind}_words"] = len(idx)
            c[f"kind_{kind}_lost"] = sum(1 for ri in idx if dels[ri])
        out["channels"][ch] = c
        add(total, c)
    out["all"] = total
    out["speech_minutes"] = round(total.get("speech_s", 0.0) / 60.0, 2)
    # Me/Them leakage: the other side's words written on this side
    for ch, other in (("mic", "system"), ("system", "mic")):
        leaked = content = echo_lines = 0
        for h in [x for x in hyp if x["source"] == ch]:
            words = [w for w in tn.normalise(h["text"]) if len(w) >= 4 and w not in STOP]
            if not words:
                continue
            own = set(window_words([x for x in ref if x["channel"] == ch], h["start"] - 3, h["end"] + 3))
            far = set(window_words([x for x in ref if x["channel"] == other], h["start"] - 3, h["end"] + 3))
            lk = sum(1 for w in words if w in far and w not in own)
            leaked += lk
            content += len(words)
            echo_lines += lk >= 0.6 * len(words) and len(words) >= 3
        other_words = sum(1 for x in ref if x["channel"] == other for w in tn.normalise(x["text"])
                          if len(w) >= 4 and w not in STOP)
        out["channels"][ch].update({"leak_words": leaked, "leak_content": content, "echo_lines": echo_lines,
                                    "leak_of_other": round(leaked / max(1, other_words), 4)})
    # who said what, the other side of the call
    turns = [{"speaker": x["who"], "start": x["start"], "end": x["end"]} for x in ref if x["channel"] == "system"]
    sl = [{"start": x["start"], "end": x["end"], "speaker": x["who"] if x.get("speaker") else ""}
          for x in hyp if x["source"] == "system"]
    if turns:
        f = speaker_frames(turns, sl)
        w = speaker_words([x for x in ref if x["channel"] == "system"],
                          [{**x, "speaker": x["who"] if x.get("speaker") else ""} for x in hyp if x["source"] == "system"],
                          f["mapping"])
        out["speakers"] = {**{k: v for k, v in f.items() if k != "mapping"}, **w,
                           "true_people": len({t["speaker"] for t in turns}),
                           "found": len({x["who"] for x in hyp if x["source"] == "system" and x.get("speaker")})}
    # what the made-up-lines guard took out, and whether it was real
    g = {"guard_dropped": 0, "guard_real_lines": 0, "guard_real_words": 0, "guard_madeup_lines": 0,
         "guard_madeup_words": 0, "guard_examples": []}
    vc = {"vocab_changed_lines": 0, "vocab_fixed": 0, "vocab_broke": 0, "vocab_examples": []}
    for a in res.get("asr", []):
        ch, t0 = a.get("source"), a.get("chunk_start") or 0.0
        r_lines = [x for x in ref if x["channel"] == ch]
        pool = window_words(r_lines, t0, t0 + a["len_s"])
        kept_text = {s["text"] for s in (a.get("clean") or [])}
        for s in a.get("raw") or []:
            text = " ".join(str(s.get("text", "")).split())
            if not text or text in kept_text or any(text.endswith(k) or k.endswith(text) for k in kept_text):
                continue
            words = tn.normalise(text)
            g["guard_dropped"] += 1
            real = _matches(words, pool) >= 0.5 and len(words) >= 2
            if real:
                g["guard_real_lines"] += 1
                g["guard_real_words"] += len(words)
                g["guard_examples"].append(f"{truth['id']} {ch} {t0 + float(s.get('start', 0)):.1f}s: {text[:90]}")
            else:
                g["guard_madeup_lines"] += 1
                g["guard_madeup_words"] += len(words)
        for before, after in zip(a.get("clean") or [], a.get("final") or []):
            if before.get("text") == after.get("text"):
                continue
            vc["vocab_changed_lines"] += 1
            bw, aw = tn.normalise(before["text"]), tn.normalise(after["text"])
            gone = [w for w in bw if w not in aw]
            new = [w for w in aw if w not in bw]
            fixed = sum(1 for w in new if w in pool) + sum(1 for w in gone if w not in pool)
            broke = sum(1 for w in new if w not in pool) + sum(1 for w in gone if w in pool)
            vc["vocab_fixed"] += fixed > broke
            vc["vocab_broke"] += broke > fixed
            vc["vocab_examples"].append(f"{' '.join(gone)} -> {' '.join(new)}")
    out["guard"] = g
    out["vocab_corrections"] = vc
    # the echo filter (microphone lines dropped because the call side said them)
    e = {"echo_dropped": 0, "echo_real_me": 0, "echo_true": 0}
    for ev in res.get("echo", []):
        out_text = {x["text"] for x in ev.get("mic_out", [])}
        for m in ev.get("mic_in", []):
            if m["text"] in out_text:
                continue
            e["echo_dropped"] += 1
            words = tn.normalise(m["text"])
            me = window_words([x for x in ref if x["channel"] == "mic"], m["start_s"] - 1, m["end_s"] + 1)
            far = window_words([x for x in ref if x["channel"] == "system"], m["start_s"] - 3, m["end_s"] + 3)
            if _matches(words, me) > _matches(words, far):
                e["echo_real_me"] += 1
                e.setdefault("examples", []).append(f"{truth['id']} {m['start_s']:.1f}s: {m['text'][:80]}")
            else:
                e["echo_true"] += 1
    out["echo_filter"] = e
    t = res.get("timing", {})
    out["timing"] = {"asr_s": t.get("asr_s"), "asr_per_min": round((t.get("asr_s") or 0) / max(minutes, 1e-6), 2),
                     "label_s": t.get("label_s"), "settle_s": t.get("settle_s"), "last_asr_s": t.get("last_asr_s"),
                     "peak_rss_mb": res.get("peak_rss_mb")}
    out["recognised_names"] = sum(1 for s in res.get("speakers", []) if s.get("recognised"))
    out["voice_hints"] = sum(1 for s in res.get("speakers", []) for h in s.get("hints", []) if h.get("why") == "voice")
    out["network_blocked"] = len(res.get("network_blocked", []))
    return out


# ── dictation ───────────────────────────────────────────────────────────────

def score_dictation(truth: dict, item: dict, lex: dict) -> dict:
    ref_text = truth["text"]
    out = {"id": truth["id"], "scenario": truth["scenario"], "condition": truth["condition"],
           "seconds": item.get("seconds"), "length_s": truth["length_s"], "error": item.get("error", "")}
    for key, text in (("final", item.get("final", "")), ("raw", item.get("raw", ""))):
        rt, ht = tn.normalise(ref_text), tn.normalise(text)
        ops = tn.align(rt, ht)
        c = word_measures(rt, ht, ops, lex)
        if key == "final":
            c.update(uk_spelling(ref_text, text, lex))
            c.update(tn.punctuation(ref_text, text))
        out[key] = c
    out["invented_words"] = len(tn.normalise(item.get("final", ""))) if not ref_text.strip() else 0
    out["empty_but_spoken"] = bool(ref_text.strip()) and not item.get("final", "").strip()
    out["vocab_changes"] = item.get("vocab_changes", [])
    out["text"] = item.get("final", "")
    return out


# ── everything ──────────────────────────────────────────────────────────────

def score_all(audio: Path, results: Path, quick: bool = False) -> dict:
    manifest = json.loads((audio / ("manifest.quick.json" if quick else "manifest.json")).read_text())
    lex = lexicon(manifest)
    meetings, dictation, missing = [], [], []
    for it in manifest["items"]:
        truth = json.loads((audio / "items" / it["id"] / "truth.json").read_text())
        if it["kind"] == "meeting":
            p = results / f"{it['id']}.json"
            if not p.exists():
                missing.append(it["id"])
                continue
            res = json.loads(p.read_text())
            if res.get("error"):
                missing.append(it["id"])
                continue
            meetings.append(score_meeting(truth, res, lex))
        else:
            p = results / f"dictation__{it['condition']}.json"
            if not p.exists():
                missing.append(it["id"])
                continue
            res = json.loads(p.read_text())
            item = next((x for x in res.get("items", []) if x["id"] == it["id"]), None)
            if item is None:
                missing.append(it["id"])
                continue
            dictation.append(score_dictation(truth, item, lex))
    return {"meetings": meetings, "dictation": dictation, "missing": missing,
            "repo_head": _first(results, "repo_head"), "model": _first(results, "model")}


def _first(results: Path, key: str):
    for p in sorted(results.glob("*.json")):
        try:
            v = json.loads(p.read_text()).get(key)
        except ValueError:
            continue
        if v:
            return v
    return ""


def main(argv=None) -> None:
    sys.path.insert(0, str(HERE))
    import generate
    from run import default_results
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--audio", default="")
    p.add_argument("--results", default="")
    p.add_argument("--repo", default=str(HERE.parent.parent))
    p.add_argument("--quick", action="store_true")
    p.add_argument("--out", default="")
    a = p.parse_args(argv)
    audio = Path(a.audio).expanduser() if a.audio else generate.default_out()
    results = Path(a.results).expanduser() if a.results else default_results(audio, Path(a.repo).resolve(), a.quick)
    s = score_all(audio, results, a.quick)
    out = Path(a.out) if a.out else results / "scores.json"
    out.write_text(json.dumps(s, indent=1))
    print(f"{len(s['meetings'])} meetings, {len(s['dictation'])} dictations scored; missing {len(s['missing'])} -> {out}")


if __name__ == "__main__":
    main()
