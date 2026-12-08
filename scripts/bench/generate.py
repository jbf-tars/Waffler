"""Build the benchmark's speech material: one command rebuilds all of it.

    python scripts/bench/generate.py [--out DIR] [--quick] [--only m4]

Meetings (2, 3, 4, 6 and 8 people) and dictation clips are spoken by the
macOS voices already installed (`say`, content.py), assembled on a
timeline with turn-taking, short replies, interruptions and overlaps, and
put through each condition (audio_fx.py). Meetings are two channels, as
Waffler records them: "mic" (Me, one voice) and "system" (everyone else,
mixed). Every item gets `truth.json`: each line, who said it, when, on which
channel, and the words.

Deterministic: `say` gives the same audio for the same voice and words when
lines are spoken one at a time, and every random choice (gaps, levels,
noise) comes from SEED. Lines are spoken one after another on purpose: with
several `say` at once, the neural voice ("Tara") came back different, once
garbled into nonsense (checked: serial renders are byte-identical run to run). A second run
reuses the spoken lines it already has (cache/). The default folder is
$WAFFLER_BENCH_AUDIO, else ~/waffler-work/bench-audio; it is never put in git.

Nothing is downloaded: a voice that is not installed stops the run.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import soundfile as sf

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import audio_fx as fx  # noqa: E402
import content  # noqa: E402

GEN_VERSION = 1
SEED = 20261207
RATE = 16000
TARGET_DB = -22.0           # each line's speech level before the conditions
MIN_FREE_GB = 8.0
MAX_TOTAL_GB = 1.5

MEETING_CONDITIONS = ["clean", "room_noise", "music_bed", "low_level", "clipped", "long_silence",
                      "one_side_silent", "phone", "speed_fast", "echo", "clean_novocab"]
DICTATION_CONDITIONS = ["clean", "room_noise", "music_bed", "low_level", "clipped", "speed_fast", "speed_slow",
                        "bt_narrowband", "clean_novocab"]
SPEED = {"speed_fast": 1.3, "speed_slow": 0.8}
SILENCE_S = {"m2": 120.0, "m3": 180.0, "m4": 240.0, "m6": 300.0, "m8": 180.0, "q3": 4.0}

CONDITION_TEXT = {
    "clean": "clean: each side as it was spoken (a faint noise floor on the microphone)",
    "room_noise": "office noise: hum, fan, keyboard taps; 12 dB below Me, 22 dB below the call",
    "music_bed": "music playing: 10 dB below Me, 18 dB below the call",
    "low_level": "quiet: microphone 28 dB down (about -50 dBFS speech), call 18 dB down",
    "clipped": "too loud: microphone driven 20 dB into clipping, call 12 dB",
    "long_silence": "a long silence (2 to 5 minutes, room tone and taps only) in the middle",
    "one_side_silent": "only the call side talks; the microphone hears the room and nothing else",
    "phone": "the other side on a phone line (300-3,400 Hz, 8 kHz, mu-law)",
    "speed_fast": "everyone speaks 1.3 times faster (pitch kept)",
    "speed_slow": "speaks 0.8 times as fast (pitch kept)",
    "echo": "no headphones: the microphone also hears the call through the speakers (-16 dB, room echo)",
    "bt_narrowband": "a Bluetooth headset in call mode (8 kHz, to 3.6 kHz)",
    "clean_novocab": "clean, with the Vocabulary list empty",
}


def default_out() -> Path:
    env = os.environ.get("WAFFLER_BENCH_AUDIO", "").strip()
    return Path(env).expanduser() if env else Path.home() / "waffler-work" / "bench-audio"


def rng_for(*parts) -> np.random.Generator:
    """A generator for one named purpose, the same on every run."""
    return np.random.default_rng([SEED] + [zlib.crc32(str(p).encode()) for p in parts])


# ── speaking the lines ──────────────────────────────────────────────────────

def installed_voices() -> set[str]:
    out = subprocess.run(["say", "-v", "?"], capture_output=True, text=True, check=True).stdout
    names = set()
    for row in out.splitlines():
        # "Flo (English (UK))  en_GB    # Hello! ..." : the name is everything before the locale
        head = row.split("#", 1)[0].rstrip()
        parts = head.rsplit(None, 1)
        if len(parts) == 2:
            names.add(parts[0].strip())
    return names


def _key(voice: str, text: str) -> str:
    return hashlib.sha1(f"{voice}\n{text}\nv{GEN_VERSION}".encode()).hexdigest()[:20]


def _trim(a: np.ndarray) -> np.ndarray:
    loud = np.nonzero(np.abs(a) > 0.008)[0]
    if not len(loud):
        return a
    lo, hi = max(0, loud[0] - int(0.03 * RATE)), min(len(a), loud[-1] + int(0.05 * RATE))
    return a[lo:hi]


def render(voice: str, text: str, cache: Path) -> Path:
    """One line spoken by one voice, trimmed, as a FLAC file in the cache."""
    path = cache / f"{_key(voice, text)}.flac"
    if path.exists():
        return path
    with tempfile.TemporaryDirectory() as tmp:
        src, wav = Path(tmp) / "line.txt", Path(tmp) / "line.wav"
        src.write_text(text, encoding="utf-8")
        subprocess.run(["say", "-v", voice, "-f", str(src), "-o", str(wav), "--data-format=LEI16@16000"],
                       check=True, timeout=180, capture_output=True)
        a, r = sf.read(str(wav), dtype="float32", always_2d=False)
    if r != RATE:
        raise RuntimeError(f"say gave {r} Hz for {voice}")
    if a.ndim > 1:
        a = a[:, 0]
    tmp_path = path.with_suffix(".tmp.flac")
    sf.write(str(tmp_path), _trim(a), RATE, subtype="PCM_16")
    tmp_path.replace(path)
    return path


def person_offset_db(who: str) -> float:
    """People are not all equally loud on a call: a fixed -3..+3 dB each."""
    return float(rng_for("level", who).uniform(-3.0, 3.0))


def line_audio(cache: Path, who: str, text: str, n: int, speed: float = 1.0) -> np.ndarray:
    voice = content.PEOPLE[who][1]
    a, _ = sf.read(str(render(voice, text, cache)), dtype="float32", always_2d=False)
    level = fx.active_rms(a)
    jitter = float(rng_for("line", who, n, text[:20]).uniform(-1.5, 1.5))
    if level > 0:
        a = a * (fx.db(TARGET_DB + person_offset_db(who) + jitter) / level)
    if abs(speed - 1.0) > 1e-6:
        a = fx.wsola(a, speed)
    return a.astype(np.float32)


# ── a meeting on its timeline ───────────────────────────────────────────────

def _entry(e):
    who, text = e[0], e[1]
    opts = e[2] if len(e) > 2 else {}
    return who, text, opts


def timeline(scenario: str, script: list, durs: list[float], speed: float = 1.0) -> list[dict]:
    """When each line is said. Gaps are drawn once per scenario (the same in
    every condition) and scaled with the speed."""
    rng = rng_for("gaps", scenario)
    draws = [(float(rng.uniform(0.2, 0.75)), float(rng.uniform(0.35, 0.8))) for _ in script]
    lines: list[dict] = []
    prev = None
    latest = 0.0
    for i, e in enumerate(script):
        who, text, opts = _entry(e)
        d = durs[i]
        name, voice = content.PEOPLE[who]
        base = {"n": i, "who": who, "name": name, "voice": voice, "channel": "mic" if who == content.ME else "system",
                "text": text}
        if opts.get("bc"):
            host = prev
            start = host["start"] + float(opts.get("at", 0.6)) * (host["end"] - host["start"])
            lines.append({**base, "start": start, "end": start + d, "kind": "backchannel", "host": host["n"]})
            continue
        kind = "turn"
        if prev is None:
            start = 1.0
        elif "overlap" in opts:
            start = latest - float(opts["overlap"]) / speed
            kind = "overlap"
        elif prev.get("cut"):
            start = prev["end"] - 0.35 / speed
            kind = "interrupts"
        else:
            other, same = draws[i]
            gap = float(opts["pause"]) if "pause" in opts else (same if who == prev["who"] else other)
            start = latest + gap / speed
        line = {**base, "start": start, "end": start + d, "kind": kind}
        if opts.get("cut"):
            line["cut"] = True
        lines.append(line)
        latest = max(latest, line["end"])
        prev = line
    for ln in lines:
        ln["start"], ln["end"] = round(ln["start"], 3), round(ln["end"], 3)
    return lines


def insert_silence(lines: list[dict], seconds: float) -> tuple[list[dict], list[float]]:
    """A long silence in the middle: at a gap no line spans, every later line moves on."""
    total = max(ln["end"] for ln in lines)
    mains = [ln for ln in lines if ln["kind"] != "backchannel"]
    for k in range(2, len(mains)):
        if mains[k]["start"] < 0.5 * total:
            continue
        before = max(ln["end"] for ln in lines if ln["start"] < mains[k]["start"])
        if before >= mains[k]["start"]:
            continue                                   # overlapping here: try the next gap
        t = round((before + mains[k]["start"]) / 2, 3)
        if any(ln["start"] < t < ln["end"] for ln in lines):
            continue
        out = []
        for ln in lines:
            if ln["start"] >= t:
                ln = {**ln, "start": round(ln["start"] + seconds, 3), "end": round(ln["end"] + seconds, 3)}
            out.append(ln)
        return out, [t, round(t + seconds, 3)]
    raise RuntimeError("no place for the silence")


def mix(lines: list[dict], audio: dict[int, np.ndarray], length: int) -> dict[str, np.ndarray]:
    tracks = {"mic": np.zeros(length, dtype=np.float32), "system": np.zeros(length, dtype=np.float32)}
    for ln in lines:
        a = audio[ln["n"]]
        i = int(round(ln["start"] * RATE))
        tracks[ln["channel"]][i:i + len(a)] += a[:max(0, length - i)]
    return tracks


def meeting_condition(cond: str, tracks: dict, item: str) -> dict:
    mic, sysm = tracks["mic"], tracks["system"]
    n = len(mic)
    r = lambda what: rng_for(item, what)  # noqa: E731
    floor = fx.pink(n, r("floor")) * fx.db(-68)
    if cond in ("clean", "clean_novocab", "speed_fast"):
        mic = mic + floor
    elif cond == "room_noise":
        mic = fx.add_at_snr(mic, fx.room_noise(n, r("room")), 12.0)
        sysm = fx.add_at_snr(sysm, fx.pink(n, r("far")), 22.0)
    elif cond == "music_bed":
        mic = fx.add_at_snr(mic, fx.music_bed(n, r("music")), 10.0)
        sysm = fx.add_at_snr(sysm, fx.music_bed(n, r("music2")), 18.0)
    elif cond == "low_level":
        mic = fx.gain(mic, -28.0) + fx.pink(n, r("floor")) * fx.db(-88)
        sysm = fx.gain(sysm, -18.0)
    elif cond == "clipped":
        mic = fx.clip(mic + floor, 20.0)
        sysm = fx.clip(sysm, 12.0)
    elif cond == "long_silence":
        mic = mic + fx.pink(n, r("floor")) * fx.db(-64) + fx.clicks(n, r("taps"), per_min=6, peak=fx.db(-40))
        sysm = sysm + fx.pink(n, r("comfort")) * fx.db(-82)
    elif cond == "one_side_silent":
        mic = fx.pink(n, r("floor")) * fx.db(-58) + fx.clicks(n, r("taps"), per_min=10, peak=fx.db(-38))
    elif cond == "phone":
        mic = mic + floor
        sysm = fx.telephone(sysm, r("line"))
    elif cond == "echo":
        mic = mic + fx.room_echo(sysm, r("ir")) + fx.pink(n, r("floor")) * fx.db(-64)
    else:
        raise ValueError(cond)
    return {"mic": mic.astype(np.float32), "system": sysm.astype(np.float32)}


def write_flac(path: Path, audio: np.ndarray) -> None:
    tmp = path.with_suffix(".tmp.flac")
    sf.write(str(tmp), np.clip(audio, -1.0, 1.0), RATE, subtype="PCM_16")
    tmp.replace(path)


def build_meeting(out: Path, cache: Path, scenario: str, script: list, cond: str, title: str) -> dict:
    item = f"{scenario}__{cond}"
    folder = out / "items" / item
    folder.mkdir(parents=True, exist_ok=True)
    truth_path = folder / "truth.json"
    if cond == "clean_novocab":                    # the clean audio, heard with an empty Vocabulary
        clean = json.loads((out / "items" / f"{scenario}__clean" / "truth.json").read_text())
        truth = {**clean, "id": item, "condition": cond, "vocab": False,
                 "files": {k: f"../{scenario}__clean/{v}" for k, v in clean["files"].items()},
                 "condition_text": CONDITION_TEXT[cond]}
        truth_path.write_text(json.dumps(truth, indent=1))
        return truth
    speed = SPEED.get(cond, 1.0)
    keep = [(i, e) for i, e in enumerate(script)
            if not (cond == "one_side_silent" and _entry(e)[0] == content.ME)]
    audio = {i: line_audio(cache, _entry(e)[0], _entry(e)[1], i, speed) for i, e in keep}
    durs = [len(audio[i]) / RATE if i in audio else 0.0 for i in range(len(script))]
    lines = timeline(scenario, script, durs, speed)
    lines = [ln for ln in lines if ln["n"] in audio]
    silence = []
    if cond == "long_silence":
        lines, window = insert_silence(lines, SILENCE_S.get(scenario, 180.0))
        silence = [window]
    length = int((max(ln["end"] for ln in lines) + 1.5) * RATE)
    tracks = meeting_condition(cond, mix(lines, audio, length), item)
    for name, a in tracks.items():
        write_flac(folder / f"{name}.flac", a)
    who = sorted({ln["who"] for ln in script_people(script)})
    truth = {"id": item, "kind": "meeting", "scenario": scenario, "condition": cond, "title": title,
             "condition_text": CONDITION_TEXT[cond], "rate": RATE, "length_s": round(length / RATE, 3),
             "files": {"mic": "mic.flac", "system": "system.flac"}, "speed": speed, "vocab": True,
             "people": {w: {"name": content.PEOPLE[w][0], "voice": content.PEOPLE[w][1],
                            "channel": "mic" if w == content.ME else "system"} for w in who},
             "lines": lines, "silence": silence, "seed": SEED, "version": GEN_VERSION}
    truth_path.write_text(json.dumps(truth, indent=1))
    return truth


def script_people(script):
    return [{"who": _entry(e)[0]} for e in script]


# ── dictation clips ─────────────────────────────────────────────────────────

def dictation_condition(cond: str, a: np.ndarray, item: str) -> np.ndarray:
    n = len(a)
    r = lambda what: rng_for(item, what)  # noqa: E731
    floor = fx.pink(n, r("floor")) * fx.db(-68)
    if cond in ("clean", "clean_novocab", "speed_fast", "speed_slow"):
        return a + floor
    if cond == "room_noise":
        return fx.add_at_snr(a, fx.room_noise(n, r("room")), 12.0)
    if cond == "music_bed":
        return fx.add_at_snr(a, fx.music_bed(n, r("music")), 10.0)
    if cond == "low_level":
        return fx.gain(a, -28.0) + fx.pink(n, r("floor")) * fx.db(-88)
    if cond == "clipped":
        return fx.clip(a + floor, 20.0)
    if cond == "bt_narrowband":
        return fx.narrowband(a, r("bt"))
    raise ValueError(cond)


def build_dictation(out: Path, cache: Path, clip_id: str, who, text, pause: float, cond: str) -> dict:
    item = f"{clip_id}__{cond}"
    folder = out / "items" / item
    folder.mkdir(parents=True, exist_ok=True)
    if cond == "clean_novocab":
        clean = json.loads((out / "items" / f"{clip_id}__clean" / "truth.json").read_text())
        truth = {**clean, "id": item, "condition": cond, "vocab": False,
                 "files": {k: f"../{clip_id}__clean/{v}" for k, v in clean["files"].items()},
                 "condition_text": CONDITION_TEXT[cond]}
        (folder / "truth.json").write_text(json.dumps(truth, indent=1))
        return truth
    speed = SPEED.get(cond, 1.0)
    sentences = text if isinstance(text, list) else ([text] if text else [])
    rng = rng_for("dictation-pauses", clip_id)
    pieces, spans, t = [], [], 0.6
    lead = np.zeros(int(0.6 * RATE), dtype=np.float32)
    pieces.append(lead)
    for k, s in enumerate(sentences):
        a = line_audio(cache, who, s, k, speed)
        if k:
            gap = (pause * float(rng.uniform(0.6, 1.4)) if pause else 0.0) + 0.25
            gap /= speed
            pieces.append(np.zeros(int(gap * RATE), dtype=np.float32))
            t += gap
        pieces.append(a)
        spans.append([round(t, 3), round(t + len(a) / RATE, 3)])
        t += len(a) / RATE
    tail = 0.8 if sentences else 4.4
    pieces.append(np.zeros(int(tail * RATE), dtype=np.float32))
    audio = dictation_condition(cond, np.concatenate(pieces), item)
    write_flac(folder / "audio.flac", audio)
    truth = {"id": item, "kind": "dictation", "scenario": clip_id, "condition": cond,
             "condition_text": CONDITION_TEXT[cond], "rate": RATE, "length_s": round(len(audio) / RATE, 3),
             "files": {"audio": "audio.flac"}, "speed": speed, "vocab": True,
             "who": who, "voice": content.PEOPLE[who][1] if who else None,
             "text": " ".join(sentences), "sentences": sentences, "speech": spans, "seed": SEED,
             "version": GEN_VERSION}
    (folder / "truth.json").write_text(json.dumps(truth, indent=1))
    return truth


# ── the whole set ───────────────────────────────────────────────────────────

def check_disk(out: Path) -> None:
    free = shutil.disk_usage(out if out.exists() else out.parent).free / 1e9
    if free < MIN_FREE_GB:
        raise SystemExit(f"Only {free:.1f} GB free: stopping (the benchmark needs {MIN_FREE_GB:.0f} GB free).")


def folder_size(p: Path) -> int:
    return sum(f.stat().st_size for f in p.rglob("*") if f.is_file() and not f.is_symlink())


def build(out: Path, quick: bool = False, jobs: int = 1, only: str = "") -> dict:
    out.mkdir(parents=True, exist_ok=True)
    check_disk(out)
    cache = out / "cache"
    cache.mkdir(exist_ok=True)
    if quick:
        meetings = {"q3": {"title": "Quick check (3 people)", "script": content.QUICK}}
        dictation = content.QUICK_DICTATION
        m_conds, d_conds = ["clean"], ["clean"]
    else:
        meetings, dictation = content.MEETINGS, content.DICTATION
        m_conds, d_conds = MEETING_CONDITIONS, DICTATION_CONDITIONS
    if only:
        meetings = {k: v for k, v in meetings.items() if k == only}
        dictation = [d for d in dictation if d[0] == only]
    have = installed_voices()
    used = {content.PEOPLE[_entry(e)[0]][1] for m in meetings.values() for e in m["script"]} | \
           {content.PEOPLE[d[1]][1] for d in dictation if d[1]}
    missing = sorted(v for v in used if v not in have)
    if missing:
        raise SystemExit(f"Voices not installed (not downloading them): {missing}")
    # every line once per voice, spoken in parallel
    todo = {(content.PEOPLE[_entry(e)[0]][1], _entry(e)[1]) for m in meetings.values() for e in m["script"]}
    for clip_id, who, text, _ in dictation:
        if who:
            for s in (text if isinstance(text, list) else [text]):
                todo.add((content.PEOPLE[who][1], s))
    with ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
        list(pool.map(lambda vt: render(vt[0], vt[1], cache), sorted(todo)))
    items = []
    for scenario, m in meetings.items():
        for cond in m_conds:
            t = build_meeting(out, cache, scenario, m["script"], cond, m["title"])
            items.append({"id": t["id"], "kind": "meeting", "scenario": scenario, "condition": cond,
                          "length_s": t["length_s"]})
            print(f"  {t['id']:28s} {t['length_s'] / 60:5.1f} min", flush=True)
    for clip_id, who, text, pause in dictation:
        for cond in d_conds:
            t = build_dictation(out, cache, clip_id, who, text, pause, cond)
            items.append({"id": t["id"], "kind": "dictation", "scenario": clip_id, "condition": cond,
                          "length_s": t["length_s"]})
    manifest = {"version": GEN_VERSION, "seed": SEED, "quick": quick, "items": items,
                "people": {k: {"name": v[0], "voice": v[1]} for k, v in content.PEOPLE.items()},
                "vocab": content.VOCAB, "sounds_like": content.SOUNDS_LIKE, "other_names": content.OTHER_NAMES,
                "lookalikes": content.LOOKALIKES, "uk_words": content.UK_WORDS,
                "conditions": CONDITION_TEXT}
    if not only:
        (out / ("manifest.quick.json" if quick else "manifest.json")).write_text(json.dumps(manifest, indent=1))
    size = folder_size(out) / 1e9
    print(f"{len(items)} items, {size:.2f} GB in {out}")
    if size > MAX_TOTAL_GB:
        print(f"WARNING: over {MAX_TOTAL_GB} GB", file=sys.stderr)
    return manifest


def main(argv=None) -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--out", default="", help="where the audio goes (default $WAFFLER_BENCH_AUDIO or ~/waffler-work/bench-audio)")
    p.add_argument("--quick", action="store_true", help="the 20-second version only (for the test)")
    p.add_argument("--jobs", type=int, default=1,
                   help="lines spoken at once (keep 1: parallel `say` changed a neural voice's audio)")
    p.add_argument("--only", default="", help="one scenario (m4, d03_email, ...)")
    a = p.parse_args(argv)
    build(Path(a.out).expanduser() if a.out else default_out(), quick=a.quick, jobs=a.jobs, only=a.only)


if __name__ == "__main__":
    main()
