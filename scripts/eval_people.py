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

  python scripts/eval_people.py run DIR [--embedder spectral|model:PATH|onnx:PATH] [--cache FILE] [--lazy]
      --lazy: the person never ticks or corrects Waffler's own names,
      only names speakers that have none.
  python scripts/eval_people.py simulate [--seed 1] [--session 0.65] [--lazy]
      The decision rules alone, on made-up voiceprints scored like a
      trained model's (people coming back, strangers, look-alikes, partly
      wrong calendars). Says how the rules behave; measures no real model.
  python scripts/eval_people.py calibrate DIR [DIR ...] [--embedder ...] [--write PATH]
      Every meeting speaker's score against every known person's print
      (same person or not; each DIR a store of its own, the pairs pooled),
      and the straight line from score to log-odds that fits them
      (people_memory.CALIBRATION), with how many wrong names each bar would
      have given. Prints JSON. --write PATH saves the calibration the app
      reads for the pinned model (src/meetings/voice_calibration.json,
      voices.model_calibration): the fitted centre and slope, the naming
      floor (the highest score any other person got, plus --floor-gap), the
      other bars of people_memory.CALIBRATION["model"], and what it was
      measured on.

Everything is offline and deterministic. Nothing is sent anywhere.
"""
from __future__ import annotations

import argparse
import json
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


def get_embedder(spec: str, cache: str = ""):
    """As scripts/eval_speakers.py: spectral, model:PATH, onnx:PATH. The
    data folder is a temporary one (eval_speakers), so a model is named by
    its path, never looked for in the person's own folder."""
    if spec == "model":
        raise SystemExit("Name the model file: --embedder model:PATH (scripts/fetch_voice_model.py fetches it).")
    return E.get_embedder(spec, cache)


def truth_of(turns, hyp, names) -> dict:
    return E._truth(turns, hyp, names)


def cmd_run(args) -> dict:
    from src.meetings import people_memory as PM, speakers as S
    from src.meetings.store import Store
    emb = get_embedder(args.embedder, args.cache)
    store = Store(Path(tempfile.mkdtemp(prefix="evalppl_")) / "m.db")
    store.set_settings({PM.SETTING: True})       # the person turned recognising on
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
    emb = get_embedder(args.embedder, args.cache)
    pairs = []                                          # (score, same, seconds, best-of-meeting)
    for folder in args.dir:
        pairs += _calibration_pairs(Path(folder), emb)
    if not pairs:
        raise SystemExit("No pairs: nobody was known before a meeting.")
    return _fit(pairs, args, [Path(d).name for d in args.dir], emb)


def _calibration_pairs(folder: Path, emb) -> list:
    from src.meetings import people_memory as PM, speakers as S
    from src.meetings.store import Store
    store = Store(Path(tempfile.mkdtemp(prefix="evalcal_")) / "m.db")
    store.set_settings({PM.SETTING: True})
    pairs = []
    for case in E.cases_in(folder):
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
    return pairs


def _fit(pairs, args, sets, emb) -> dict:
    from src.meetings import people_memory as PM, voices as V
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
        if emb.name != V.pinned_kind():
            raise SystemExit(f"--write is for the pinned model ({V.pinned_kind()}), not {emb.name}.")
        floor = round(float(diff.max()) + args.floor_gap, 3) if len(diff) else None
        why = f"the highest score another person got, plus {args.floor_gap}"
        if args.floor is not None:
            floor, why = args.floor, args.floor_why or "set by hand"
        cal = {"model_sha256": V.MODEL_SHA256, "model_file": V.MODEL_FILE,
               **{k: v for k, v in PM.CALIBRATION["model"].items()},
               "centre": out["centre"], "slope": out["slope"], "floor": floor,
               **({"suggest": args.suggest} if args.suggest is not None else {}),
               "measured": {"how": "scripts/eval_people.py calibrate (a meeting's voice against the prints of "
                                   "people named in earlier meetings; the straight line from score to log-odds)",
                            "sets": sets, "pairs": out["pairs"], "same": out["same"], "different": out["different"],
                            "same_pct_5_25_50_75_95": out["same_pct_5_25_50_75_95"],
                            "different_pct_50_90_95_99_max": out["different_pct_50_90_95_99_max"],
                            "floor": why}}
        Path(args.write).write_text(json.dumps(cal, indent=1) + "\n", encoding="utf-8")
    print(json.dumps(out, indent=1))
    return out


def cmd_simulate(args) -> dict:
    """The recognition logic alone, on made-up voiceprints whose scores
    look like a trained model's (same person across meetings about 0.55 to
    0.85, different people about -0.2 to 0.3, look-alike pairs about 0.5 to
    0.7): many meetings, people coming back, strangers, look-alikes and
    calendars that are partly wrong. It says how the decision rules behave
    with such scores; it is NOT a measurement of any real model."""
    from src.meetings import people as P, people_memory as PM, speakers as S
    from src.meetings.store import Store
    rng = np.random.default_rng(args.seed)
    d = 256
    store = Store(Path(tempfile.mkdtemp(prefix="evalsim_")) / "m.db")
    ident = {}
    for i in range(args.people):
        v = rng.normal(0, 1, d)
        ident[f"P{i:02d}"] = v / np.linalg.norm(v)
    names = list(ident)
    for i in range(0, min(12, len(names)), 2):              # six look-alike pairs
        a, b = names[i], names[i + 1]
        o = ident[b] - (ident[b] @ ident[a]) * ident[a]
        o /= np.linalg.norm(o)
        share = rng.uniform(0.55, 0.75)
        ident[b] = share * ident[a] + np.sqrt(1 - share ** 2) * o
    c = {"meetings": 0, "speakers": 0, "known": 0, "named": 0, "right": 0, "wrong": 0, "wrong_unknown": 0,
         "offered": 0, "offered_wrong": 0}
    known = set()
    kind = "model-sim"
    for m in range(args.meetings):
        n_spk = int(rng.integers(2, 7))
        who = list(rng.choice(names, size=min(n_spk, len(names)), replace=False))
        strangers = [f"X{m:03d}_{k}" for k in range(n_spk) if rng.random() < 0.2]
        who = who[:n_spk - len(strangers)] + strangers
        note = store.create_note(f"M{m}")
        nid = note["id"]
        if rng.random() < 0.6:                              # a calendar, partly wrong
            inv = [{"name": w, "email": f"{w.lower()}@x.com"} for w in who if w in ident and rng.random() < 0.85]
            inv += [{"name": x, "email": f"{x.lower()}@x.com"} for x in rng.choice(names, 2, replace=False)]
            P.set_people(store, nid, inv, "calendar")
        S.ensure(store)
        t = 0.0
        truth = {}
        with store._write:
            for k, w in enumerate(who, 1):
                base = ident.get(w)
                if base is None:
                    base = rng.normal(0, 1, d)
                    base /= np.linalg.norm(base)
                session = rng.normal(0, args.session / np.sqrt(d), d)       # this meeting's line and microphone
                secs = float(rng.uniform(6, 120))
                lines = max(1, int(secs / 6))
                sid = f"s{k}"
                truth[sid] = w
                store.db.execute("INSERT INTO note_speakers(note_id,id,side,n,updated_at) VALUES(?,?,?,?,?)",
                                 (nid, sid, "system", k, "x"))
                for j in range(lines):
                    v = base + session + rng.normal(0, args.line / np.sqrt(d), d)
                    store.db.execute("INSERT INTO speaker_lines(note_id, side, start_s, end_s, kind, feats, speaker) "
                                     "VALUES(?,?,?,?,?,?,?)", (nid, "system", t, t + secs / lines, kind,
                                                               json.dumps([round(float(x), 4) for x in v]), sid))
                    store.db.execute("INSERT INTO segments(id,note_id,session_n,source,start_s,end_s,text,created_at,"
                                     "speaker) VALUES(?,?,?,?,?,?,?,?,?)",
                                     (f"{nid}{sid}{j}", nid, 1, "system", t, t + secs / lines, "w", "x", sid))
                    t += secs / lines
        PM.recognise(store, nid)
        c["meetings"] += 1
        page = S.for_page(store, nid)
        for spk in page["speakers"]:
            real = truth[spk["id"]]
            c["speakers"] += 1
            k_ = real in known
            c["known"] += k_
            if spk["recognised"]:
                c["named"] += 1
                if spk["name"] == real:
                    c["right"] += 1
                else:
                    c["wrong"] += 1
                    c["wrong_unknown"] += not k_
            vh = [h for h in spk["hints"] if h["why"] == "voice"]
            if vh:
                c["offered"] += 1
                c["offered_wrong"] += vh[0]["name"] != real
        for spk in page["speakers"]:                         # the person names everyone in the meeting
            real = truth[spk["id"]]
            if spk["recognised"] and args.lazy:
                continue
            if spk["recognised"] and spk["name"] == real:
                S.confirm(store, nid, spk["id"])
            elif not spk["name"] or spk["recognised"]:
                S.rename(store, nid, spk["id"], real)
            known.add(real)
    out = dict(c)
    out["false_name_rate"] = round(100 * c["wrong"] / c["named"], 2) if c["named"] else 0.0
    out["per_speaker_false"] = round(100 * c["wrong"] / c["speakers"], 2) if c["speakers"] else 0.0
    out["recall"] = round(100 * c["right"] / c["known"], 1) if c["known"] else 0.0
    out["offered_wrong_share"] = round(100 * c["offered_wrong"] / c["offered"], 1) if c["offered"] else 0.0
    print(json.dumps(out))
    return out


def main(argv=None) -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("simulate")
    s.add_argument("--seed", type=int, default=1)
    s.add_argument("--people", type=int, default=40)
    s.add_argument("--meetings", type=int, default=80)
    s.add_argument("--session", type=float, default=0.65, help="how much one meeting moves a voice")
    s.add_argument("--line", type=float, default=1.0, help="how much one line moves it")
    s.add_argument("--lazy", action="store_true")
    for name in ("run", "calibrate"):
        r = sub.add_parser(name)
        r.add_argument("dir", nargs="+" if name == "calibrate" else None)
        r.add_argument("--floor-gap", type=float, default=0.02)
        r.add_argument("--floor", type=float, default=None, help="calibrate --write: the naming floor, by hand")
        r.add_argument("--floor-why", default="", help="calibrate --write: why that floor")
        r.add_argument("--suggest", type=float, default=None,
                       help="calibrate --write: the odds to offer a name (people_memory.CALIBRATION's otherwise)")
        r.add_argument("--embedder", default="spectral", help="spectral, model:PATH or onnx:PATH")
        r.add_argument("--cache", default="", help="a file keeping what was measured (SQLite)")
        r.add_argument("--lazy", action="store_true")
        r.add_argument("--min-s", type=float, default=8.0)
        r.add_argument("--write", default="")
    a = p.parse_args(argv)
    {"run": cmd_run, "calibrate": cmd_calibrate, "simulate": cmd_simulate}[a.cmd](a)


if __name__ == "__main__":
    main()
