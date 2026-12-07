"""Measure "who is this?" across meetings (src/meetings/people_memory.py)
offline, on the synthetic sets scripts/eval_speakers.py makes.

Every case of a set is one meeting, in order, in one store. Each meeting
is labelled by the real code (speakers.label_chunk chunk by chunk, then
speakers.settle, which recognises known voices). Then a simulated person
looks at it: a speaker whose time is at least 80% one real voice is given
that voice's name (a wrong name Waffler gave is corrected, a right one is
ticked), so the next meetings can recognise them. Counted:

* named: names Waffler gave by itself; wrong: of those, the wrong person
  (or someone never named before). false_name_rate = wrong / named.
* recall: right names given by itself / speakers whose person was known.
* offered / offered_wrong: suggestions, and suggestions of the wrong person.
* per_speaker_false: wrong names / every speaker judged (the chance a
  speaker in a meeting is given a wrong name).

  python scripts/eval_people.py run DIR [--embedder spectral|onnx:PATH|model] [--lazy]
      --lazy: the person never ticks or corrects Waffler's own names,
      only names speakers that have none.
  python scripts/eval_people.py calibrate DIR [--embedder ...]
      Every meeting speaker's score against every known person's print
      (same person or not), and the straight line from score to log-odds
      that fits them (people_memory.CALIBRATION), with how many wrong
      names each bar would have given. Prints JSON; with --write PATH the
      calibration is saved there (a model's `<model>.calibration.json`).

Everything is offline and deterministic. Nothing is sent anywhere.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import tempfile
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import importlib.util  # noqa: E402

_spec = importlib.util.spec_from_file_location("_eval_speakers", ROOT / "scripts" / "eval_speakers.py")
E = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(E)


def get_embedder(spec: str):
    from src.meetings import voices as V
    if spec == "model":
        emb = V.default_embedder()
        if emb.name == V.SpectralEmbedder.name:
            raise SystemExit("No voice model here (scripts/fetch_voice_model.py fetches it).")
        return emb
    return E.get_embedder(spec)


def truth_of(turns, hyp, names) -> dict:
    return E._truth(turns, hyp, names)


def cmd_run(args) -> dict:
    from src.meetings import people_memory as PM, speakers as S
    from src.meetings.store import Store
    emb = get_embedder(args.embedder)
    store = Store(Path(tempfile.mkdtemp(prefix="evalppl_")) / "m.db")
    named_by_person: set[str] = set()
    c = {"meetings": 0, "speakers": 0, "known": 0, "named": 0, "right": 0, "wrong": 0, "wrong_unknown": 0,
         "offered": 0, "offered_wrong": 0}
    for case in E.cases_in(Path(args.dir)):
        audio, ref = E.read_case(case)
        hyp, store, note_id = E.run_case(audio, ref, emb, store=store, note_title=case.name)
        truth = truth_of(ref["turns"], hyp, ref.get("names") or {})
        c["meetings"] += 1
        page = S.for_page(store, note_id)
        for spk in page["speakers"]:
            if spk["me"]:
                continue
            real = truth.get(spk["id"])
            c["speakers"] += 1
            known = bool(real) and real in named_by_person
            c["known"] += known
            if spk["recognised"]:
                c["named"] += 1
                if real and spk["name"] == real:
                    c["right"] += 1
                else:
                    c["wrong"] += 1
                    c["wrong_unknown"] += not known
            voice_hints = [h for h in spk["hints"] if h["why"] == "voice"]
            if voice_hints:
                c["offered"] += 1
                c["offered_wrong"] += not (real and voice_hints[0]["name"] == real)
        for spk in page["speakers"]:                    # the person looks at the meeting
            if spk["me"]:
                continue
            real = truth.get(spk["id"])
            if not real:
                continue
            if spk["recognised"]:
                if args.lazy:
                    continue
                if spk["name"] == real:
                    S.confirm(store, note_id, spk["id"])
                else:
                    S.rename(store, note_id, spk["id"], real)
            elif not spk["name"]:
                S.rename(store, note_id, spk["id"], real)
            named_by_person.add(real)
    out = dict(c)
    out["false_name_rate"] = round(100 * c["wrong"] / c["named"], 2) if c["named"] else 0.0
    out["per_speaker_false"] = round(100 * c["wrong"] / c["speakers"], 2) if c["speakers"] else 0.0
    out["recall"] = round(100 * c["right"] / c["known"], 1) if c["known"] else 0.0
    out["offered_wrong_share"] = round(100 * c["offered_wrong"] / c["offered"], 1) if c["offered"] else 0.0
    out["people"] = len(PM.everyone(store))
    print(json.dumps(out))
    return out


def cmd_calibrate(args) -> dict:
    """Scores of each meeting's speakers against the prints known before it."""
    from src.meetings import people_memory as PM, speakers as S
    from src.meetings.store import Store
    emb = get_embedder(args.embedder)
    store = Store(Path(tempfile.mkdtemp(prefix="evalcal_")) / "m.db")
    store.set_settings({PM.SETTING: True})
    pairs = []                                          # (score, same, seconds, best-of-meeting)
    for case in E.cases_in(Path(args.dir)):
        audio, ref = E.read_case(case)
        hyp, store, note_id = E.run_case(audio, ref, emb, store=store, note_title=case.name)
        truth = truth_of(ref["turns"], hyp, ref.get("names") or {})
        vs = PM.voices_of(store, note_id)
        people = {p["name"]: p["id"] for p in PM.everyone(store)}
        for sid, v in vs.items():
            real = truth.get(sid)
            if not real or v["side"] != "system":
                continue
            for name, pid in people.items():
                pr = PM.print_of(store, pid, v["kind"])
                if pr is None or len(pr["vec"]) != len(v["vec"]):
                    continue
                s = float(np.dot(v["vec"], pr["vec"]) / (np.linalg.norm(v["vec"]) * np.linalg.norm(pr["vec"])))
                pairs.append((s, name == real, v["seconds"], pr["meetings"]))
        for spk in S.for_page(store, note_id)["speakers"]:       # the person names everyone
            real = truth.get(spk["id"])
            if real and not spk["me"]:
                S.rename(store, note_id, spk["id"], real)
    if not pairs:
        raise SystemExit("No pairs: nobody was known before a meeting.")
    sc = np.array([p[0] for p in pairs])
    y = np.array([p[1] for p in pairs], dtype=float)
    secs = np.array([p[2] for p in pairs])
    keep = secs >= args.min_s
    sc, y = sc[keep], y[keep]
    # logistic regression on the score alone (Newton's method), weighted so both classes count
    # alike, with a little ridge so a set that happens to separate cleanly gives a finite slope
    n = len(y)
    w = np.where(y == 1, n / (2 * max(y.sum(), 1)), n / (2 * max((1 - y).sum(), 1)))
    a, b, ridge = 1.0, 0.0, 1e-2
    for _ in range(200):
        z = np.clip(a * sc + b, -50, 50)
        p = 1 / (1 + np.exp(-z))
        g = np.array([np.sum(w * (p - y) * sc) + ridge * a, np.sum(w * (p - y))])
        h = np.array([[np.sum(w * p * (1 - p) * sc * sc) + ridge, np.sum(w * p * (1 - p) * sc)],
                      [np.sum(w * p * (1 - p) * sc), np.sum(w * p * (1 - p)) + 1e-9]])
        step = np.linalg.solve(h, g)
        a, b = a - step[0], b - step[1]
        if np.abs(step).max() < 1e-8:
            break
    centre = -b / a if a else 0.0
    same, diff = sc[y == 1], sc[y == 0]

    def pct(x, q):
        return [round(float(v), 3) for v in np.percentile(x, q)] if len(x) else []
    out = {"pairs": int(len(sc)), "same": int(len(same)), "different": int(len(diff)),
           "same_pct_5_25_50_75_95": pct(same, [5, 25, 50, 75, 95]),
           "different_pct_50_90_95_99_max": pct(diff, [50, 90, 95, 99, 100]),
           "slope": round(float(a), 2), "centre": round(float(centre), 3)}
    # each bar on the score: how many of the same person pass, and how many others would
    bars = {}
    for t in np.round(np.arange(0.3, 1.0, 0.025), 3):
        bars[str(t)] = {"same_pass": round(float((same >= t).mean()), 3) if len(same) else 0.0,
                        "different_pass": int((diff >= t).sum())}
    out["bars"] = bars
    out["lowest_bar_with_no_other_above"] = round(float(diff.max()) + 1e-3, 3) if len(diff) else None
    if args.write:
        Path(args.write).write_text(json.dumps({"centre": out["centre"], "slope": out["slope"],
                                                "measured_on": Path(args.dir).name, "pairs": out["pairs"]}))
    print(json.dumps(out, indent=1))
    return out


def main(argv=None) -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("run", "calibrate"):
        r = sub.add_parser(name)
        r.add_argument("dir")
        r.add_argument("--embedder", default="spectral", help="spectral, model, or onnx:/path/to/model.onnx")
        r.add_argument("--lazy", action="store_true")
        r.add_argument("--min-s", type=float, default=8.0)
        r.add_argument("--write", default="")
    a = p.parse_args(argv)
    {"run": cmd_run, "calibrate": cmd_calibrate}[a.cmd](a)


if __name__ == "__main__":
    main()
