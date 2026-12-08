"""Run the benchmark items through Waffler, one process per meeting and one
per dictation condition. Resumable: an item with a result is not run again.

    python scripts/bench/run.py [--audio DIR] [--results DIR] [--budget 540] [--only m4] [--kind meeting]
                                [--python PY] [--model DIR] [--model-name small.en] [--quick] [--backend script]

Run it again until it says nothing is left: each call stops starting new
items once `--budget` seconds have gone (a long run in pieces).

`--python`: an interpreter that has Waffler's packages and faster-whisper
($WAFFLER_BENCH_PYTHON, else this one). `--model`: a faster-whisper model
folder already on this computer ($WAFFLER_BENCH_MODEL, else the English
`small.en` in the Hugging Face cache if it is there). Nothing is downloaded;
with no model, use `--backend script` (a stand-in that knows the words).
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
sys.path.insert(0, str(HERE))

import generate  # noqa: E402


def default_results(audio: Path, repo: Path, quick: bool) -> Path:
    tag = "quick" if quick else "full"
    return audio.parent / "bench-results" / f"{repo.name}-{tag}"


def find_model(name: str = "small.en") -> Path | None:
    env = os.environ.get("WAFFLER_BENCH_MODEL", "").strip()
    if env:
        return Path(env).expanduser()
    hub = Path.home() / ".cache" / "huggingface" / "hub" / f"models--Systran--faster-whisper-{name}" / "snapshots"
    snaps = sorted(hub.glob("*/model.bin")) if hub.is_dir() else []
    return snaps[-1].parent if snaps else None


def ok_result(path: Path) -> bool:
    if not path.exists():
        return False
    try:
        r = json.loads(path.read_text())
    except ValueError:
        return False
    if r.get("error"):
        return False
    return r.get("status", "ready") == "ready" or r.get("kind") == "dictation"


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--audio", default="")
    p.add_argument("--results", default="")
    p.add_argument("--repo", default=str(REPO), help="the Waffler checkout whose code is run")
    p.add_argument("--python", default=os.environ.get("WAFFLER_BENCH_PYTHON", sys.executable))
    p.add_argument("--model", default="")
    p.add_argument("--model-name", default="small.en")
    p.add_argument("--backend", default="", choices=["", "script"])
    p.add_argument("--budget", type=float, default=540.0, help="seconds after which no new item starts")
    p.add_argument("--only", default="", help="items whose id contains this (several: comma-separated)")
    p.add_argument("--kind", default="all", choices=["all", "meeting", "dictation"])
    p.add_argument("--quick", action="store_true")
    p.add_argument("--speed", type=float, default=40.0)
    p.add_argument("--keep", action="store_true", help="keep each item's run folder (database, logs)")
    p.add_argument("--experiment", default="", help="a proposed fix tried at run time, e.g. pack (own results folder)")
    a = p.parse_args(argv)
    audio = Path(a.audio).expanduser() if a.audio else generate.default_out()
    repo = Path(a.repo).resolve()
    manifest_path = audio / ("manifest.quick.json" if a.quick else "manifest.json")
    if not manifest_path.exists():
        raise SystemExit(f"No {manifest_path.name} in {audio}: run generate.py first.")
    manifest = json.loads(manifest_path.read_text())
    results = Path(a.results).expanduser() if a.results else default_results(audio, repo, a.quick)
    if a.experiment and not a.results:
        results = results.with_name(results.name + f"-{a.experiment}")
    results.mkdir(parents=True, exist_ok=True)
    model = None
    if a.backend != "script":
        model = Path(a.model).expanduser() if a.model else find_model(a.model_name)
        if model is None or not (model / "model.bin").exists():
            raise SystemExit("No faster-whisper model folder found on this computer (nothing is downloaded). "
                             "Pass --model DIR, or --backend script for the stand-in.")
    started = time.monotonic()
    wanted = [w for w in a.only.split(",") if w] or [""]
    items = [i for i in manifest["items"] if any(w in i["id"] for w in wanted)]
    meetings = [i for i in items if i["kind"] == "meeting" and a.kind in ("all", "meeting")]
    dictation = [i for i in items if i["kind"] == "dictation" and a.kind in ("all", "dictation")]
    base = [a.python, str(HERE / "worker.py")]
    common = ["--repo", str(repo), "--manifest", str(manifest_path), "--model-name", a.model_name]
    if model is not None:
        common += ["--model", str(model)]
    if a.backend:
        common += ["--backend", a.backend]
    if a.experiment:
        common += ["--experiment", a.experiment]
    done = left = 0
    for it in meetings:
        out = results / f"{it['id']}.json"
        if ok_result(out):
            done += 1
            continue
        if time.monotonic() - started > a.budget:
            left += 1
            continue
        generate.check_disk(results)
        run = results / "runs" / it["id"]
        if run.exists():
            shutil.rmtree(run)
        cmd = base + ["meeting", "--item", str(audio / "items" / it["id"]), "--run", str(run), "--out", str(out),
                      "--speed", str(a.speed)] + common
        t0 = time.monotonic()
        proc = subprocess.run(cmd, capture_output=True, text=True)
        line = (proc.stdout.strip().splitlines() or [""])[-1]
        print(f"{it['id']:28s} {time.monotonic() - t0:6.1f}s {line[:160]}", flush=True)
        if proc.returncode != 0 or not out.exists():
            print(proc.stderr[-2000:], file=sys.stderr)
        if not a.keep and run.exists():
            shutil.rmtree(run)
        done += ok_result(out)
    by_cond: dict[str, list] = {}
    for it in dictation:
        by_cond.setdefault(it["condition"], []).append(it)
    for cond, its in by_cond.items():
        out = results / f"dictation__{cond}.json"
        if ok_result(out):
            done += 1
            continue
        if time.monotonic() - started > a.budget:
            left += 1
            continue
        run = results / "runs" / f"dictation__{cond}"
        if run.exists():
            shutil.rmtree(run)
        if a.experiment:
            continue                                   # the experiments are for meetings
        cmd = base + ["dictation", "--items"] + [str(audio / "items" / i["id"]) for i in its] + \
            ["--run", str(run), "--out", str(out)] + common
        t0 = time.monotonic()
        proc = subprocess.run(cmd, capture_output=True, text=True)
        line = (proc.stdout.strip().splitlines() or [""])[-1]
        print(f"dictation {cond:18s} {time.monotonic() - t0:6.1f}s {line[:140]}", flush=True)
        if proc.returncode != 0 or not out.exists():
            print(proc.stderr[-2000:], file=sys.stderr)
        if not a.keep and run.exists():
            shutil.rmtree(run)
        done += ok_result(out)
    runs = results / "runs"
    if runs.exists() and not any(runs.iterdir()):
        runs.rmdir()
    print(f"done {done}, left {left} (results in {results})")
    return 0 if left == 0 else 3


if __name__ == "__main__":
    sys.exit(main())
