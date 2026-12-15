"""Who-said-what again, from the lines a benchmark run already wrote down:
the same chunks, the same lines and the same audio, labelled by another
checkout's speaker code. So two versions of the speaker code are compared on
exactly the same input (src/meetings/recorder.py calls speakers.label_chunk
for each chunk and the engine calls speakers.settle when the meeting ends;
this does the same, in the same order).

    python scripts/bench/replay.py speakers --repo REPO --results RUN_RESULTS --out DIR [--only m8]
    python scripts/bench/replay.py people   --repo REPO --results RUN_RESULTS --out FILE
                                            [--learn clean --test phone,room_noise]
    python scripts/bench/replay.py room     --repo REPO --results RUN_RESULTS --out FILE
                                            [--mode split|auto] [--mic-only]

`--embedder model:PATH` (or onnx:PATH, spectral) measures every line with
that embedder instead of the one the app would choose, as
scripts/eval_speakers.py does (`--cache FILE` keeps what was measured).

`room`: every meeting with the microphone split into voices too
(split_room_voices): how much of the owner's microphone speech goes under a
name that is not "Me", and in how many meetings it happens at all.

`speakers`: one result file per meeting in DIR, in the same shape as the
run's, so score.py scores it. `people`: the meetings in order in one store
(people_memory.py): after each meeting a simulated person names every
speaker who is clearly one real person; counted are the names Waffler gave
by itself (right or wrong), the names it offered, and how far the built-in
voice measurement's scores separate the same person from someone else.

No speech model is used and nothing leaves this computer.
"""
from __future__ import annotations

import argparse
import copy
import io
import json
import os
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
RATE = 16000
ORDER = ["m2", "m3", "m4", "m6", "m8"]


def use_embedder(repo: Path, spec: str, cache: str) -> None:
    """Every line measured with `spec` (scripts/eval_speakers.py get_embedder)."""
    if not spec:
        return
    import importlib.util
    from src.meetings import speakers as SP
    s = importlib.util.spec_from_file_location("_eval_speakers_replay", repo / "scripts" / "eval_speakers.py")
    ev = importlib.util.module_from_spec(s)
    s.loader.exec_module(ev)
    SP._EMBEDDER = ev.get_embedder(spec, cache)


def setup(repo: Path) -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="bench-replay-"))
    for sub in ("data", "meetings", "home"):
        (tmp / sub).mkdir()
    for k in list(os.environ):
        if k.endswith("_API_KEY"):
            os.environ.pop(k)
    os.environ.update(WAFFLER_DATA_DIR=str(tmp / "data"), WAFFLER_MEETINGS_HOME=str(tmp / "meetings"),
                      HOME=str(tmp / "home"), NATTER_NO_KEYRING="1")
    sys.path.insert(0, str(repo / "src"))
    sys.path.insert(0, str(repo))
    return tmp


def tracks_for(audio: Path, item: str, pads: dict):
    import numpy as np
    import soundfile as sf
    truth = json.loads((audio / "items" / item / "truth.json").read_text())
    out = {}
    for name in ("mic", "system"):
        a, r = sf.read(str(audio / "items" / item / truth["files"][name]), dtype="float32", always_2d=False)
        out[name] = np.concatenate([np.zeros(int(pads.get(name, 0)), dtype=np.float32), a])
    return truth, out


def replay_meeting(store, res: dict, tracks: dict, title: str, sources=("mic", "system")):
    """The run's chunks through this checkout's speakers.label_chunk, then
    settle. `sources`: the ones replayed (("mic",): the owner alone, no
    computer sound)."""
    import soundfile as sf
    from src.meetings import audioproc, speakers as SP
    note = store.create_note(title)
    nid = note["id"]
    settings = store.settings()
    for ch in res.get("chunks", []):
        per_source = {k: v for k, v in copy.deepcopy(ch["per_source"]).items() if k in sources}
        if not per_source:
            continue
        pieces = {}
        for src, lst in ch["pieces"].items():
            if src not in sources:
                continue
            pieces[src] = []
            for start, n in lst:
                i0 = int(round(float(start) * RATE))
                raw = tracks[src][i0:i0 + int(n)]
                if len(raw) < int(n):
                    import numpy as np
                    raw = np.pad(raw, (0, int(n) - len(raw)))
                # as the recorder hears it: written to its FLAC chunk, read back
                data, _ = sf.read(io.BytesIO(audioproc.to_flac(raw)), dtype="float32", always_2d=False)
                pieces[src].append((float(start), data))
        SP.label_chunk(store, nid, per_source, pieces, settings)
        store.add_chunk_lines(nid, [s for segs in per_source.values() for s in segs], [])
    SP.settle(store, nid)
    return nid


def lines_of(store, nid: str) -> list[dict]:
    return [{"source": s["source"], "start": s["start_s"], "end": s["end_s"], "text": s["text"],
             "speaker": s.get("speaker") or "", "who": s.get("who") or ""} for s in store.segments(nid)]


def cmd_speakers(a) -> None:
    repo = Path(a.repo).resolve()
    tmp = setup(repo)
    use_embedder(repo, a.embedder, a.cache)
    from src.meetings.store import Store
    audio, results, out = Path(a.audio), Path(a.results), Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    head = os.popen(f"git -C '{repo}' rev-parse --short HEAD").read().strip()
    for p in sorted(results.glob("m*__*.json")):
        res = json.loads(p.read_text())
        if res.get("error") or a.only not in p.stem:
            continue
        truth, tracks = tracks_for(audio, res["id"], res.get("start_pads", {}))
        store = Store(tmp / f"{res['id']}.db")
        store.set_settings({"split_call_voices": True, "split_room_voices": False, "auto_enhance": False})
        nid = replay_meeting(store, res, tracks, res["id"])
        new = {k: res[k] for k in ("id", "kind", "cuts", "timing", "status", "start_pads") if k in res}
        new.update({"lines": lines_of(store, nid), "repo_head": head, "replayed_from": str(p),
                    "speakers": _page(store, nid)})
        store.close()
        (out / p.name).write_text(json.dumps(new, indent=1))
        same = sum(1 for x, y in zip(res["lines"], new["lines"]) if x["who"] == y["who"])
        print(f"{res['id']:28s} lines {len(new['lines'])}, same label as the run: {same}/{len(res['lines'])}")


def _page(store, nid):
    from src.meetings import speakers as SP
    try:
        return SP.for_page(store, nid).get("speakers", [])
    except Exception:  # noqa: BLE001
        return []


def truth_map(truth: dict, lines: list[dict]) -> dict:
    """{speaker id: real person} for speakers whose lines are at least 80% one person."""
    by: dict[str, dict[str, float]] = {}
    for h in lines:
        if h["source"] != "system" or not h["speaker"]:
            continue
        for r in truth["lines"]:
            if r["channel"] != "system":
                continue
            o = max(0.0, min(h["end"], r["end"]) - max(h["start"], r["start"]))
            if o > 0:
                d = by.setdefault(h["speaker"], {})
                d[r["name"]] = d.get(r["name"], 0.0) + o
    out = {}
    for sid, d in by.items():
        top = max(d, key=d.get)
        if d[top] >= 0.8 * sum(d.values()):
            out[sid] = top
    return out


def cmd_people(a) -> None:
    import numpy as np
    repo = Path(a.repo).resolve()
    tmp = setup(repo)
    use_embedder(repo, a.embedder, a.cache)
    from src.meetings import people_memory as PM, speakers as SP
    from src.meetings.store import Store
    audio, results = Path(a.audio), Path(a.results)
    store = Store(tmp / "people.db")
    store.set_settings({PM.SETTING: True, "split_call_voices": True, "split_room_voices": False,
                        "auto_enhance": False})
    phases = [("learn", c) for c in a.learn.split(",") if c] + [("test", c) for c in a.test.split(",") if c]
    c = {"meetings": 0, "speakers": 0, "known": 0, "named": 0, "right": 0, "wrong": 0, "offered": 0,
         "offered_wrong": 0, "same_meeting_hints": 0}
    pairs = []
    per_phase = []
    known_people: set[str] = set()
    for phase, cond in phases:
        pc = {"phase": phase, "condition": cond, "speakers": 0, "known": 0, "named": 0, "wrong": 0, "offered": 0,
              "offered_wrong": 0}
        for scen in ORDER:
            p = results / f"{scen}__{cond}.json"
            if not p.exists():
                continue
            res = json.loads(p.read_text())
            if res.get("error"):
                continue
            truth, tracks = tracks_for(audio, res["id"], res.get("start_pads", {}))
            nid = replay_meeting(store, res, tracks, res["id"])
            lines = lines_of(store, nid)
            real = truth_map(truth, lines)
            page = SP.for_page(store, nid)
            c["meetings"] += 1
            vs = PM.voices_of(store, nid)
            people = {pp["name"]: pp["id"] for pp in PM.everyone(store)}
            for sid, v in vs.items():
                who = real.get(sid)
                if not who or v.get("side") != "system":
                    continue
                for name, pid in people.items():
                    pr = PM.print_of(store, pid, v["kind"])
                    if pr is None or len(pr["vec"]) != len(v["vec"]):
                        continue
                    s = float(np.dot(v["vec"], pr["vec"]) / (np.linalg.norm(v["vec"]) * np.linalg.norm(pr["vec"]) + 1e-12))
                    pairs.append({"score": s, "same": name == who, "seconds": v["seconds"], "phase": phase})
            for spk in page["speakers"]:
                if spk["me"] or spk["side"] != "system":
                    continue
                who = real.get(spk["id"])
                for k in (c, pc):
                    k["speakers"] += 1
                    k["known"] += bool(who) and who in known_people
                if spk["recognised"]:
                    for k in (c, pc):
                        k["named"] += 1
                        k["wrong"] += spk["name"] != who
                    c["right"] += spk["name"] == who
                hints = [h for h in spk["hints"] if h["why"] == "voice"]
                if hints:
                    for k in (c, pc):
                        k["offered"] += 1
                        k["offered_wrong"] += hints[0]["name"] != who
                c["same_meeting_hints"] += sum(1 for h in spk["hints"] if h["why"] not in ("voice", "calendar"))
            if phase == "learn":                         # the person names everyone clearly one person
                for spk in page["speakers"]:
                    who = real.get(spk["id"])
                    if not who or spk["me"]:
                        continue
                    if spk["recognised"] and spk["name"] == who:
                        SP.confirm(store, nid, spk["id"])
                    elif not spk["name"] or spk["recognised"]:
                        SP.rename(store, nid, spk["id"], who)
                    known_people.add(who)
        per_phase.append(pc)
    sc = np.array([p["score"] for p in pairs if p["seconds"] >= 8.0]) if pairs else np.zeros(0)
    y = np.array([p["same"] for p in pairs if p["seconds"] >= 8.0], dtype=bool) if pairs else np.zeros(0, bool)

    def pct(x, q):
        return [round(float(v), 3) for v in np.percentile(x, q)] if len(x) else []
    auc = None
    if y.any() and (~y).any():
        pos, neg = sc[y], sc[~y]
        auc = round(float(((pos[:, None] > neg[None, :]).mean() + 0.5 * (pos[:, None] == neg[None, :]).mean())), 3)
    out = {"repo_head": os.popen(f"git -C '{repo}' rev-parse --short HEAD").read().strip(), "totals": c,
           "phases": per_phase, "pairs": int(len(sc)), "same": int(y.sum()), "different": int((~y).sum()),
           "same_pct_10_50_90": pct(sc[y], [10, 50, 90]) if len(sc) else [],
           "different_pct_50_90_99_max": pct(sc[~y], [50, 90, 99, 100]) if len(sc) else [],
           "auc": auc, "embedder": (SP._EMBEDDER or SP.embedder(store)).name}
    Path(a.out).write_text(json.dumps(out, indent=1))
    print(json.dumps({k: out[k] for k in ("totals", "pairs", "auc", "same_pct_10_50_90",
                                          "different_pct_50_90_99_max", "embedder")}))


ROOM_MODES = {"split": {"split_room_voices": True},
              "auto": {"split_room_voices": False, "find_room_voices": True}}


def cmd_room(a) -> None:
    """Every meeting with the microphone split into voices (`--mode` split:
    split_room_voices, chunk by chunk; auto: find_room_voices, when the
    meeting ends and only if others are found): the microphone holds only
    the owner, so any of their speech under a name that is not "Me" is the
    harm a split risks. `--mic-only`: the computer's sound left out, as if
    the owner had talked alone in a room (dictating, or an in-person
    meeting with no one else)."""
    import re
    repo = Path(a.repo).resolve()
    tmp = setup(repo)
    use_embedder(repo, a.embedder, a.cache)
    from src.meetings.store import Store
    audio, results = Path(a.audio), Path(a.results)
    c = {"meetings": 0, "owner_s": 0.0, "owner_misnamed_s": 0.0, "meetings_split": 0, "per_meeting_pct": {}}
    for p in sorted(results.glob("*__*.json")):
        if p.stem.startswith("dictation"):
            continue
        res = json.loads(p.read_text())
        if res.get("error") or a.only not in p.stem:
            continue
        truth, tracks = tracks_for(audio, res["id"], res.get("start_pads", {}))
        store = Store(tmp / f"{res['id']}.db")
        store.set_settings({"split_call_voices": True, "auto_enhance": False, **ROOM_MODES[a.mode]})
        nid = replay_meeting(store, res, tracks, res["id"], ("mic",) if a.mic_only else ("mic", "system"))
        ref = [r for r in truth["lines"] if r["channel"] == "mic"]
        own = bad = 0.0
        for ln in lines_of(store, nid):
            if ln["source"] != "mic" or not re.search(r"\w", ln["text"]):
                continue
            o = sum(max(0.0, min(ln["end"], r["end"]) - max(ln["start"], r["start"])) for r in ref)
            own += o
            bad += o if ln["who"] not in ("Me", "") else 0.0
        store.close()
        c["meetings"] += 1
        c["owner_s"] += own
        c["owner_misnamed_s"] += bad
        c["meetings_split"] += bad > 0
        c["per_meeting_pct"][res["id"]] = round(100 * bad / max(own, 1e-9), 1)
    c["owner_misnamed_pct"] = round(100 * c["owner_misnamed_s"] / max(c["owner_s"], 1e-9), 2)
    c["mode"], c["mic_only"] = a.mode, bool(a.mic_only)
    c["repo_head"] = os.popen(f"git -C '{repo}' rev-parse --short HEAD").read().strip()
    Path(a.out).write_text(json.dumps(c, indent=1))
    print(json.dumps({k: v for k, v in c.items() if k != "per_meeting_pct"}))


def main(argv=None) -> None:
    sys.path.insert(0, str(HERE))
    import generate
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("speakers", "people", "room"):
        s = sub.add_parser(name)
        s.add_argument("--repo", required=True)
        s.add_argument("--audio", default=str(generate.default_out()))
        s.add_argument("--results", required=True)
        s.add_argument("--out", required=True)
        s.add_argument("--only", default="")
        s.add_argument("--learn", default="clean")
        s.add_argument("--test", default="phone,room_noise")
        s.add_argument("--embedder", default="", help="spectral, model:PATH or onnx:PATH (default: the app's choice)")
        s.add_argument("--cache", default="", help="a file keeping what was measured (SQLite)")
        s.add_argument("--mode", choices=["split", "auto"], default="split", help="room: how the microphone is split")
        s.add_argument("--mic-only", action="store_true", help="room: the computer's sound left out")
    a = p.parse_args(argv)
    {"speakers": cmd_speakers, "people": cmd_people, "room": cmd_room}[a.cmd](a)


if __name__ == "__main__":
    main()
