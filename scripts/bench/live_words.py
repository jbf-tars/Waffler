"""Live words, measured on the benchmark's meetings at the speed of speech.

    $PY scripts/bench/live_words.py meeting --repo REPO --item ITEM_DIR --run RUN_DIR --out RESULT.json \\
        --manifest MANIFEST [--model DIR --model-name small.en] [--live on|off] [--engine quick|usual|cloud]
    $PY scripts/bench/live_words.py summary RESULT.json [RESULT.json ...]

A meeting is played into Waffler's own meetings engine (Service, Recorder,
the transcript made as always, with the model on this computer) in real
time, one second of audio a second, with live words (src/meetings/live.py)
on or off, as worker.py does for the accuracy benchmark (its isolation: a
data folder of the run's own, no keys, no network). It records:

* live words as the page would see them: their state polled every 50 ms
  (the page asks every 250 ms), each line's words and the stretch they cover;
* how soon words are on screen: for each line really said, the first moment
  a live line on its side reaches 0.3 s into it ("first words"), and the
  moment one reaches its end ("whole line"), both from when it was said;
* how the drafts compare with the transcript that replaced them (word error
  of the live words against the transcript's lines over the same stretches),
  and both against what was really said;
* the recording's own loop: the gaps between its ticks (0.2 s when on time),
  and every sample of each side in its chunk files exactly once;
* how long each chunk took from its cut to its lines being stored, and the
  process's processor time, for comparing live words on and off;
* `--engine usual`: the engine's usual call for live windows (the encoder fed
  Whisper's thirty seconds), not its quick way; `--engine cloud`: live words
  with a key, the provider stood in for (it answers after 0.6 s with the
  script's words; nothing leaves the computer), counting what would be sent.

`summary` prints the delays (median, 90th percentile), agreement, the
transcript compared between live-on and live-off runs of the same meeting,
and the processor time.
"""
from __future__ import annotations

import argparse
import json
import os
import resource
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import worker as W  # noqa: E402
import textnorm  # noqa: E402

RATE = 16000


def run_meeting(a) -> dict:
    item = Path(a.item)
    truth = json.loads((item / "truth.json").read_text())
    run = Path(a.run)
    model = Path(a.model) if a.model else None
    vocab = sounds = None
    if truth.get("vocab", True):
        manifest = json.loads(Path(a.manifest).read_text()) if a.manifest else {}
        vocab, sounds = manifest.get("vocab"), manifest.get("sounds_like")
    W.isolate(run, model, a.model_name, vocab, sounds)
    sys.path.insert(0, str(Path(a.repo) / "src"))
    sys.path.insert(0, str(Path(a.repo)))
    L = W.register_model(model, a.model_name)
    from src.meetings import live as LW, recorder as R, service as SV, transcribe as T
    from src.meetings.store import Store
    tracks = {"mic": W.read_audio(item / truth["files"]["mic"]), "system": W.read_audio(item / truth["files"]["system"])}

    sent = {"requests": 0, "seconds": 0.0, "groq_billed_s": 0.0}
    if a.engine == "usual":
        C = L._ct2()
        if hasattr(C.Ct2Engine, "transcribe_quick"):
            delattr(C.Ct2Engine, "transcribe_quick")         # the engine's usual call for live windows
    if a.engine == "cloud":
        script = W.ScriptBackend(truth, tracks)
        LW.choose = lambda settings, backend=None: (("cloud", "") if settings.get("live_words", True) else ("", "off"))
        LW._cloud_provider = lambda settings: "groq"
        T.keys.get_key = lambda p: "made-up-for-the-stand-in" if p == "groq" else ""

        def provider(audio, key, base_url, model_name, language, prompt=""):
            sent["requests"] += 1
            sent["seconds"] += len(audio) / RATE
            sent["groq_billed_s"] += max(10.0, len(audio) / RATE)     # Groq bills at least 10 s a request
            time.sleep(0.6)
            return script(audio, "groq", model_name, language)
        T._call_openai_compatible = provider

    cap = {"ticks": [], "cuts": [], "stored": [], "live": {}, "states": []}
    real_tick = R.Recorder._tick

    def _tick(self):
        cap["ticks"].append(time.monotonic())
        return real_tick(self)
    R.Recorder._tick = _tick
    real_cut = R.Recorder._cut

    def _cut(self, n, own_pause=None):
        cap["cuts"].append({"wall": time.monotonic(), "start_s": round(self._state.offset_s + self._consumed / RATE, 3),
                            "len_s": round(n / RATE, 3)})
        return real_cut(self, n, own_pause)
    R.Recorder._cut = _cut
    real_store = Store.add_chunk_lines

    def add_chunk_lines(self, note_id, lines, chunks):
        out = real_store(self, note_id, lines, chunks)
        starts = []
        for stem in chunks or []:
            try:
                starts.append(int(str(stem).split("_")[1]) / 1000)
            except (IndexError, ValueError):
                pass
        cap["stored"].append({"wall": time.monotonic(), "starts": starts})
        return out
    Store.add_chunk_lines = add_chunk_lines
    R.STALL_S = 3600.0

    class Played(R.Source):
        clock = {"t0": None}

        def __init__(self, name, audio):
            self.name, self.audio, self.pos, self.problem = name, audio, 0, ""

        def start(self):
            pass

        def stop(self):
            pass

        def pull(self):
            if Played.clock["t0"] is None:
                Played.clock["t0"] = time.monotonic()
            due = min(len(self.audio), int((time.monotonic() - Played.clock["t0"]) * a.speed * RATE))
            out = self.audio[self.pos:due]
            self.pos = max(self.pos, due)
            return out

        def done(self):
            return self.pos >= len(self.audio)

    store = Store(run / "meetings.db")
    store.set_settings({"transcribe_provider": "local", "auto_enhance": False, "language": "en",
                        "split_call_voices": True, "split_room_voices": False, "keep_audio": True,
                        "capture_system_audio": True, "live_words": a.live == "on",
                        "live_words_cloud": a.engine == "cloud"})
    sources = [Played("mic", tracks["mic"]), Played("system", tracks["system"])]
    def forbid_writer(*_a, **_k):
        raise RuntimeError("benchmark: the notes writer must not run")
    svc = SV.Service(store, source_factory=lambda s: sources, llm_backend=forbid_writer)
    # The model in memory before the meeting, as Waffler's start-up warm does
    # when the model is the way chosen: neither run pays for loading it.
    L.warm()
    stop_poll = threading.Event()

    def poll():
        last = {}
        while not stop_poll.is_set():
            st = svc.live.state() or {}
            t0 = Played.clock["t0"]
            m = (time.monotonic() - t0) * a.speed if t0 else 0.0
            for ln in st.get("lines", []):
                key = (ln["text"], ln["end_s"])
                if last.get(ln["id"]) != key:
                    last[ln["id"]] = key
                    cap["live"].setdefault(ln["id"], []).append(
                        {"m": round(m, 3), "source": ln["source"], "start_s": ln["start_s"], "end_s": ln["end_s"],
                         "text": ln["text"], "open": ln["open"]})
            flags = (st.get("state"), st.get("reason"), bool(st.get("behind")))
            if not cap["states"] or tuple(cap["states"][-1][1:]) != flags:
                cap["states"].append([round(m, 3), *flags])
            stop_poll.wait(0.05)
    poller = threading.Thread(target=poll, daemon=True)
    ru0 = resource.getrusage(resource.RUSAGE_SELF)
    t_start = time.monotonic()
    note = svc.start_recording()
    nid = note["id"]
    poller.start()
    while not all(s.done() for s in sources):
        time.sleep(0.05)
    time.sleep(2.0)                                         # the last words' live turn
    stats = dict(svc.live.stats)
    stop_poll.set()
    poller.join(2)
    t_fed = time.monotonic()
    svc.stop_recording()
    deadline = time.monotonic() + a.timeout
    while time.monotonic() < deadline:
        if (store.get_note(nid) or {}).get("status") == "ready":
            break
        time.sleep(0.2)
    t_ready = time.monotonic()
    ru1 = resource.getrusage(resource.RUSAGE_SELF)
    segs = store.segments(nid)
    # every sample of each side, once: the lengths of its chunk files
    from src.meetings.paths import audio_dir
    import soundfile as sf
    kept = {"mic": 0, "system": 0}
    chunk_files = []                                        # each one request of the transcript's, with a key
    for f in sorted(audio_dir(nid).glob("s*_*.flac")):
        side = "mic" if f.name.endswith("_mic.flac") or f.name.endswith("_mic.wait.flac") else "system"
        frames = sf.info(str(f)).frames
        kept[side] += frames
        chunk_files.append(round(frames / RATE, 2))
    ticks = cap["ticks"]
    gaps = sorted(b - x for x, b in zip(ticks, ticks[1:]))
    res = {
        "id": truth["id"], "live": a.live, "engine": a.engine, "model": a.model_name, "speed": a.speed,
        "length_s": truth["length_s"], "status": (store.get_note(nid) or {}).get("status"),
        "lines": [{"source": s["source"], "start": s["start_s"], "end": s["end_s"], "text": s["text"]} for s in segs],
        "live_log": cap["live"], "live_states": cap["states"], "live_stats": stats,
        "cuts": cap["cuts"], "stored": cap["stored"],
        "tick_gaps": {"n": len(gaps), "max": round(gaps[-1], 3) if gaps else None,
                      "p99": round(gaps[int(0.99 * (len(gaps) - 1))], 3) if gaps else None,
                      "over_0_5": sum(g > 0.5 for g in gaps), "over_1": sum(g > 1.0 for g in gaps)},
        "samples": {s: {"kept": kept[s], "played": int(len(tracks[s]))} for s in tracks},
        "cpu_s": round((ru1.ru_utime - ru0.ru_utime) + (ru1.ru_stime - ru0.ru_stime), 2),
        "wall_s": round(t_ready - t_start, 2), "after_stop_s": round(t_ready - t_fed, 2),
        "peak_rss_mb": round(ru1.ru_maxrss / (1e6 if sys.platform == "darwin" else 1e3), 1),
        "cloud_sent": sent, "chunk_files_s": chunk_files, "network_blocked": W.NETWORK["blocked"],
    }
    try:
        svc.close(timeout=5)
    except Exception:  # noqa: BLE001
        pass
    return res


# ── measures ────────────────────────────────────────────────────────────────

def _pct(xs, q):
    xs = sorted(xs)
    if not xs:
        return None
    k = (len(xs) - 1) * q
    lo = int(k)
    hi = min(lo + 1, len(xs) - 1)
    return xs[lo] + (xs[hi] - xs[lo]) * (k - lo)


def delays(truth: dict, res: dict) -> dict:
    """For each line really said (0.6 s or longer): the first moment a live
    line on its side reached 0.3 s into it, and the moment one reached its
    end, from when it was said."""
    snaps = [s for revs in res["live_log"].values() for s in revs if s["text"]]
    first, whole, missed = [], [], 0
    for ln in truth["lines"]:
        s, e, ch = ln["start"], ln["end"], ln["channel"]
        if e - s < 0.6:
            continue
        f = [x["m"] for x in snaps if x["source"] == ch and x["end_s"] >= s + 0.3 and x["start_s"] <= e]
        w = [x["m"] for x in snaps if x["source"] == ch and x["end_s"] >= e - 0.25 and x["start_s"] <= e]
        if not f:
            missed += 1
            continue
        first.append(min(f) - s)
        if w:
            whole.append(min(w) - e)
    return {"lines": len(first) + missed, "missed": missed, "first": first, "whole": whole}


def _taken_at(res: dict):
    """When (on the meeting's clock) the transcript's lines took each
    stretch: [(chunk start, chunk end, when stored)]. The recorder decides to
    cut once 28 s past the last cut are in (wherever the cut then lands), on
    a tick up to 0.2 s later, so each cut's moment says where the clock was;
    the last cut (at Stop) is left out of that."""
    cuts = res.get("cuts") or []
    if not cuts:
        return []
    import statistics
    clocked = [c["wall"] - (c["start_s"] + 28.0) - 0.1 for c in cuts[:-1]] or \
              [cuts[0]["wall"] - (cuts[0]["start_s"] + cuts[0]["len_s"]) - 0.1]
    t0 = statistics.median(clocked)
    out = []
    for c in cuts:
        later = [x["wall"] for x in res["stored"] if x["wall"] >= c["wall"]
                 and any(abs(st - c["start_s"]) <= 4.5 for st in x["starts"])]
        if later:
            out.append((c["start_s"], c["start_s"] + c["len_s"], (min(later) - t0) * res.get("speed", 1.0)))
    return out


def last_texts(res: dict, as_shown: bool = False) -> list[dict]:
    """Each live line as it was last shown; `as_shown`: as it was last shown
    before the transcript's lines took its stretch (the page then swaps it
    within a quarter of a second), not what it was changed to after."""
    taken = _taken_at(res) if as_shown else []
    out = []
    for revs in res["live_log"].values():
        r = revs[-1]
        if taken:
            start = revs[0]["start_s"]
            when = next((m for a, b, m in taken if a - 0.1 <= start < b - 0.1), None)
            if when is not None:
                shown = [x for x in revs if x["m"] <= when + 0.25]
                if not shown:
                    continue                                 # taken before it ever showed
                r = shown[-1]
        out.append({"source": r["source"], "start": r["start_s"], "end": r["end_s"], "text": _shown(r["text"])})
    return sorted(out, key=lambda x: (x["source"], x["start"]))


def _shown(text: str) -> str:
    """A draft's words as this checkout's live words would show them: its
    last tidy (live._once) applied again, which changes only what is shown,
    never when; so a run made before a change to it is scored as it shows now."""
    try:
        sys.path.insert(0, str(HERE.parent.parent))
        from src.meetings import live
        return live._once(text)
    except Exception:  # noqa: BLE001
        return text


def agreement(truth: dict, res: dict, as_shown: bool = False) -> dict:
    """Word error of the live words against the transcript's lines over the
    same stretches (each side), and of both against what was really said
    there; how much of the transcript's words had a live line. `as_shown`:
    each draft as the page showed it until the transcript took its place."""
    live = last_texts(res, as_shown)
    out = {}
    tot = {"lf": [0, 0], "lt": [0, 0], "ft": [0, 0], "covered": [0, 0], "wrong": 0, "unshown": 0}
    for side in ("mic", "system"):
        lv = [x for x in live if x["source"] == side]
        fin = sorted([x for x in res["lines"] if x["source"] == side], key=lambda x: x["start"])
        tru = sorted([x for x in truth["lines"] if x["channel"] == side], key=lambda x: x["start"])

        def near(x):
            return any(x["start"] < v["end"] + 0.3 and x["end"] > v["start"] - 0.3 for v in lv)
        fin_near = [x for x in fin if near(x)]
        tru_near = [x for x in tru if near(x)]
        lw = textnorm.normalise(" ".join(x["text"] for x in lv))
        fw = textnorm.normalise(" ".join(x["text"] for x in fin_near))
        tw = textnorm.normalise(" ".join(x["text"] for x in tru_near))
        lf, lt, ft = textnorm.wer_counts(fw, lw), textnorm.wer_counts(tw, lw), textnorm.wer_counts(tw, fw)

        def err(c):
            return c["sub"] + c["del"] + c["ins"]
        all_f = textnorm.normalise(" ".join(x["text"] for x in fin))
        out[side] = {"live_vs_final": round(err(lf) / max(1, lf["ref"]), 4), "live_vs_truth": round(err(lt) / max(1, lt["ref"]), 4),
                     "final_vs_truth": round(err(ft) / max(1, ft["ref"]), 4), "final_words": len(all_f),
                     "final_words_near_live": len(fw)}
        for k, c in (("lf", lf), ("lt", lt), ("ft", ft)):
            tot[k][0] += err(c)
            tot[k][1] += c["ref"]
        tot["covered"][0] += len(fw)
        tot["covered"][1] += len(all_f)
        tot["wrong"] += lf["sub"] + lf["ins"]                 # shown, but not the transcript's words
        tot["unshown"] += lf["del"]                           # the transcript's words never shown live
    out["all"] = {"live_vs_final": round(tot["lf"][0] / max(1, tot["lf"][1]), 4),
                  "live_vs_truth": round(tot["lt"][0] / max(1, tot["lt"][1]), 4),
                  "final_vs_truth": round(tot["ft"][0] / max(1, tot["ft"][1]), 4),
                  "covered": round(tot["covered"][0] / max(1, tot["covered"][1]), 4),
                  "shown_wrong": round(tot["wrong"] / max(1, tot["lf"][1]), 4),
                  "not_shown": round(tot["unshown"] / max(1, tot["lf"][1]), 4)}
    return out


def chunk_latency(res: dict) -> list[float]:
    """Seconds from each cut to its lines being stored."""
    out = []
    for c in res["cuts"]:
        later = [s["wall"] for s in res["stored"] if s["wall"] >= c["wall"] and any(abs(x - c["start_s"]) <= 4.5 for x in s["starts"])]
        if later:
            out.append(min(later) - c["wall"])
    return out


def summary(paths: list[str]) -> None:
    results = [json.loads(Path(p).read_text()) for p in paths]
    audio = Path(os.environ.get("WAFFLER_BENCH_AUDIO", Path.home() / "waffler-work" / "bench-audio"))
    by = {}
    for r in results:
        by.setdefault(r["id"], []).append(r)
    rows = []
    allf = {}
    for r in results:
        truth = json.loads((audio / "items" / r["id"] / "truth.json").read_text())
        row = {"id": r["id"], "live": r["live"], "engine": r["engine"], "model": r["model"], "cpu_per_min": round(r["cpu_s"] / (r["length_s"] / 60), 2),
               "tick_max": r["tick_gaps"]["max"], "tick_over_0_5": r["tick_gaps"]["over_0_5"],
               "samples": {k: v["kept"] - v["played"] for k, v in r["samples"].items()},
               "chunk_latency_med": round(_pct(chunk_latency(r), 0.5) or 0, 2), "chunk_latency_max": round(max(chunk_latency(r) or [0]), 2),
               "stats": r["live_stats"], "cloud": r.get("cloud_sent")}
        if r["engine"] == "cloud" and r.get("chunk_files_s"):
            files = r["chunk_files_s"]
            final_s, final_groq = sum(files), sum(max(10.0, x) for x in files)
            c = r["cloud_sent"]
            row["cloud_cost"] = {"transcript_requests": len(files), "transcript_s": round(final_s, 1),
                                 "live_requests": c["requests"], "live_s": round(c["seconds"], 1),
                                 "times_with_groq": round(c["groq_billed_s"] / max(1.0, final_groq), 2),
                                 "times_per_second_billing": round(c["seconds"] / max(1.0, final_s), 2),
                                 "live_requests_per_min": round(c["requests"] / (r["length_s"] / 60), 1)}
        if r["live"] == "on":
            d = delays(truth, r)
            key = (r["engine"], r["model"])
            allf.setdefault(key, {"first": [], "whole": [], "missed": 0, "lines": 0})
            for k in ("first", "whole"):
                allf[key][k] += d[k]
            allf[key]["missed"] += d["missed"]
            allf[key]["lines"] += d["lines"]
            row.update({"first_med": round(_pct(d["first"], 0.5), 2), "first_p90": round(_pct(d["first"], 0.9), 2),
                        "whole_med": round(_pct(d["whole"], 0.5), 2), "whole_p90": round(_pct(d["whole"], 0.9), 2),
                        "missed": f'{d["missed"]}/{d["lines"]}', "agreement": agreement(truth, r)["all"],
                        "agreement_as_shown": agreement(truth, r, as_shown=True)["all"],
                        "behind_s": round(_behind_seconds(r), 1), "paused": sorted({s[2] for s in r["live_states"] if s[1] == "paused"})})
        rows.append(row)
    for row in rows:
        print(json.dumps(row))
    for key, v in allf.items():
        print(json.dumps({"engine": key[0], "model": key[1], "lines": v["lines"], "missed": v["missed"],
                          "first_med": round(_pct(v["first"], 0.5), 2), "first_p90": round(_pct(v["first"], 0.9), 2),
                          "whole_med": round(_pct(v["whole"], 0.5), 2), "whole_p90": round(_pct(v["whole"], 0.9), 2)}))
    for item, rs in by.items():
        truth = json.loads((audio / "items" / item / "truth.json").read_text())

        def words(lines, side, key="source"):
            return textnorm.normalise(" ".join(x["text"] for x in sorted(
                [x for x in lines if x[key] == side], key=lambda x: x["start"])))

        def wer(ref, hyp):
            c = textnorm.wer_counts(ref, hyp)
            return round((c["sub"] + c["del"] + c["ins"]) / max(1, c["ref"]), 4)

        def said(r):                     # each side's words wrong against what was really said
            return {side: wer(words(truth["lines"], side, "channel"), words(r["lines"], side)) for side in ("mic", "system")}
        offs = [r for r in rs if r["live"] == "off"]
        for x in rs:
            for y in offs:
                if x is y or (x["live"] == "off" and rs.index(x) > rs.index(y)):
                    continue
                same = [(a["source"], a["text"], round(a["start"], 2)) for a in x["lines"]] == \
                       [(b["source"], b["text"], round(b["start"], 2)) for b in y["lines"]]
                print(json.dumps({"item": item, "a": f'{x["live"]}/{x["engine"]}', "b": "off",
                                  "lines_identical": same,
                                  "words_differing": {side: wer(words(y["lines"], side), words(x["lines"], side))
                                                      for side in ("mic", "system")},
                                  "wrong_vs_said_a": said(x), "wrong_vs_said_b": said(y),
                                  "cpu_a": x["cpu_s"], "cpu_b": y["cpu_s"],
                                  "extra_cores": round((x["cpu_s"] - y["cpu_s"]) / x["length_s"], 3)}))


def _behind_seconds(r: dict) -> float:
    """How long the page said "catching up"."""
    total, since = 0.0, None
    for m, state, reason, behind in r["live_states"]:
        if behind and since is None:
            since = m
        elif not behind and since is not None:
            total += m - since
            since = None
    return total


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("kind", choices=["meeting", "summary"])
    p.add_argument("paths", nargs="*")
    p.add_argument("--repo", default=str(HERE.parent.parent))
    p.add_argument("--item", default="")
    p.add_argument("--run", default="")
    p.add_argument("--out", default="")
    p.add_argument("--manifest", default="")
    p.add_argument("--model", default="")
    p.add_argument("--model-name", default="small.en")
    p.add_argument("--live", default="on", choices=["on", "off"])
    p.add_argument("--engine", default="quick", choices=["quick", "usual", "cloud"])
    p.add_argument("--speed", type=float, default=1.0)
    p.add_argument("--timeout", type=float, default=300.0)
    a = p.parse_args(argv)
    if a.kind == "summary":
        summary(a.paths)
        return 0
    res = run_meeting(a)
    Path(a.out).write_text(json.dumps(res, indent=1, default=str))
    print(json.dumps({"id": res["id"], "live": res["live"], "status": res["status"], "wall_s": res["wall_s"],
                      "cpu_s": res["cpu_s"], "stats": res["live_stats"], "tick_max": res["tick_gaps"]["max"]}))
    sys.stdout.flush()
    os._exit(0)


if __name__ == "__main__":
    sys.exit(main())
