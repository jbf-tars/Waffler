"""The accuracy benchmark (scripts/bench/) keeps working: its scorer counts
right, and a 20-second version runs end to end through Waffler's real
meetings engine and dictation path.

The end-to-end part needs macOS `say` (skipped without it). It uses a speech
model on this computer only when WAFFLER_BENCH_MODEL names a faster-whisper
model folder; otherwise speech to text is the benchmark's stand-in that knows
the words, so everything else (chunking, the made-up-lines guard, speakers,
the scorer) is still exercised, offline and in a few seconds.
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
BENCH = ROOT / "scripts" / "bench"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"bench_{name}", BENCH / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


tn = _load("textnorm")
score = _load("score")

LEX = {"vocab": {"nour", "kofi", "xero", "siobhan"}, "other": {"tadhg"},
       "lookalikes": {"our": "nour", "coffee": "kofi", "zero": "xero"}, "uk": ["organise", "colour"]}


def test_numbers_and_spellings_written_either_way_are_the_same_words():
    same = [("eighteen thousand pounds", "£18,000"), ("the twenty eighth of March", "the 28th of March"),
            ("zero point four percent", "0.4%"), ("version three point two point one", "version 3.2.1"),
            ("invoice eight three one five", "invoice 8315"), ("forty four and a half pence", "44.5p"),
            ("an extra hundred and fifty pounds", "an extra £150"), ("about half past eleven", "about 11:30"),
            ("organise the colour", "organize the color"), ("Mm. Yeah, okay.", "yeah OK")]
    for spoken, written in same:
        assert tn.normalise(spoken) == tn.normalise(written), (spoken, written)
    assert tn.normalise("thirty") != tn.normalise("13")


def test_word_errors_are_counted_by_alignment():
    c = tn.wer_counts(tn.normalise("send our slides to Kofi on Friday"),
                      tn.normalise("send Nour slides to coffee on Friday please"))
    assert (c["sub"], c["del"], c["ins"], c["ref"]) == (2, 0, 1, 7)


def _meeting():
    truth = {"id": "t__clean", "scenario": "t", "condition": "clean", "length_s": 30.0, "silence": [[20.0, 28.0]],
             "lines": [
                 {"who": "me", "name": "Me", "channel": "mic", "start": 1.0, "end": 4.0,
                  "text": "Hi Nour, shall we look at the Xero numbers?"},
                 {"who": "nour", "name": "Nour", "channel": "system", "start": 4.5, "end": 8.0,
                  "text": "Yes. The balance is twelve thousand pounds."},
                 {"who": "kofi", "name": "Kofi", "channel": "system", "start": 8.5, "end": 12.0,
                  "text": "And our margin is thirty two percent."},
                 {"who": "nour", "name": "Nour", "channel": "system", "start": 12.5, "end": 15.0,
                  "text": "Great, thanks Kofi."}]}
    res = {"status": "ready", "cuts": [{"start_s": 0.0, "len_s": 16.0}, {"start_s": 16.0, "len_s": 14.0}],
           "lines": [
               {"source": "mic", "start": 1.0, "end": 4.0, "text": "Hi Noor, shall we look at the Xero numbers?",
                "speaker": "", "who": "Me"},
               {"source": "system", "start": 4.5, "end": 12.0,       # two people in one line
                "text": "Yes, the balance is £12,000. And our margin is 32%.", "speaker": "s1", "who": "Speaker 1"},
               {"source": "system", "start": 12.5, "end": 15.0, "text": "Great, thanks Kofi.", "speaker": "s2",
                "who": "Speaker 2"},
               {"source": "system", "start": 22.0, "end": 24.0, "text": "Thank you for watching.",   # over silence
                "speaker": "", "who": "Them"}],
           "asr": [], "echo": [], "timing": {"asr_s": 3.0}, "speakers": []}
    return truth, res


def test_meeting_scorer_counts_names_numbers_made_up_words_and_speakers():
    truth, res = _meeting()
    s = score.score_meeting(truth, res, LEX)
    mic, sysm = s["channels"]["mic"], s["channels"]["system"]
    assert (mic["sub"], mic["del"], mic["ins"]) == (1, 0, 0)       # Noor for Nour
    assert mic["vocab_n"] == 2 and mic["vocab_ok"] == 1            # Nour wrong, Xero right
    assert sysm["num_n"] == 2 and sysm["num_ok"] == 2              # 12000 and 32, written as figures
    assert sysm["invented_words"] == 4 and sysm["invented_in_silence"] == 4
    assert sysm["made_up_words"] == 4                              # the four words over silence
    assert sysm["lookalike_n"] == 1 and sysm["lookalike_named"] == 0
    sp = s["speakers"]
    assert sp["true_people"] == 2 and sp["found"] == 2
    assert sp["mixed_lines"] == 1                                  # Nour and Kofi in one line
    assert sp["spk_wrong"] > 0 and sp["spk_none"] == 0


def test_dictation_scorer_counts_silence_typed_and_names_forced_on_everyday_words():
    silent = score.score_dictation({"id": "s", "scenario": "s", "condition": "clean", "text": "", "length_s": 5},
                                   {"final": "Thank you.", "raw": "Thank you.", "seconds": 0.4}, LEX)
    assert silent["invented_words"] == 2
    forced = score.score_dictation({"id": "d", "scenario": "d", "condition": "clean", "length_s": 4,
                                    "text": "Put the coffee order in our shared folder."},
                                   {"final": "Put the Kofi order in Nour shared folder.", "raw": "", "seconds": 1},
                                   LEX)
    assert forced["final"]["lookalike_n"] == 2 and forced["final"]["lookalike_named"] == 2
    assert forced["final"]["end_both"] == 1


def _model_dir():
    env = os.environ.get("WAFFLER_BENCH_MODEL", "").strip()
    return env if env and Path(env, "model.bin").exists() else ""


def test_the_stand_in_finds_a_chunk_that_begins_just_before_its_channel(tmp_path):
    # The Recorder lines two channels up with a few samples of quiet. From 8 of
    # them on, nothing was found and a side of the meeting read as lost.
    pytest.importorskip("resource", reason="the benchmark measures memory with a module Windows has not")
    import numpy as np
    sys.path.insert(0, str(BENCH))
    try:
        import worker
    finally:
        sys.path.remove(str(BENCH))
    rng = np.random.default_rng(1)
    track = np.repeat(rng.standard_normal(6000), 8).astype(np.float32)      # 3 s, the same at every 8th sample
    truth = {"lines": [{"channel": "system", "start": 1.0, "end": 2.0, "text": "Hello."}]}
    stand_in = worker.ScriptBackend(truth, {"system": track})
    for early in (0, 2, 8, 16, 400, 1600):
        got = stand_in(np.concatenate([np.zeros(early, np.float32), track]), "", "", "")
        assert [ln["text"] for ln in got] == ["Hello."], early
        assert abs(got[0]["start"] - (1.0 + early / 16000)) < 0.002, early


@pytest.mark.skipif(shutil.which("say") is None, reason="needs macOS `say`")
def test_twenty_second_benchmark_runs_end_to_end(tmp_path):
    audio, results = tmp_path / "audio", tmp_path / "results"
    gen = subprocess.run([sys.executable, str(BENCH / "generate.py"), "--quick", "--out", str(audio)],
                         capture_output=True, text=True, timeout=300)
    assert gen.returncode == 0, gen.stderr[-2000:]
    truth = json.loads((audio / "items" / "q3__clean" / "truth.json").read_text())
    assert 15 < truth["length_s"] < 30 and {ln["channel"] for ln in truth["lines"]} == {"mic", "system"}
    model = _model_dir()
    args = ["--model", model] if model else ["--backend", "script"]
    run = subprocess.run([sys.executable, str(BENCH / "run.py"), "--quick", "--audio", str(audio), "--results",
                          str(results), "--python", sys.executable, "--budget", "600"] + args,
                         capture_output=True, text=True, timeout=600)
    assert run.returncode == 0, run.stdout[-2000:] + run.stderr[-2000:]
    res = json.loads((results / "q3__clean.json").read_text())
    assert res["status"] == "ready" and not res.get("error"), res.get("error")
    assert res["network_blocked"] == []
    assert res["cuts"] and res["chunks"] and res["timing"]["total_s"] > 0
    s = score.score_all(audio, results, quick=True)
    assert not s["missing"]
    m = s["meetings"][0]
    words = sum(m["channels"][c]["ref"] for c in ("mic", "system"))
    errors = sum(m["channels"][c][k] for c in ("mic", "system") for k in ("sub", "del", "ins"))
    assert errors / words < (0.35 if model else 0.05)
    assert m["all"]["invented_words"] == 0
    assert m["speakers"]["true_people"] == 2 and m["speakers"]["found"] >= 1
    d = s["dictation"][0]
    assert d["final"]["ref"] > 0 and not d["empty_but_spoken"]
    # the same meeting with the microphone split into voices too (split_room_voices)
    room = subprocess.run([sys.executable, str(BENCH / "replay.py"), "room", "--repo", str(ROOT), "--audio",
                           str(audio), "--results", str(results), "--out", str(tmp_path / "room.json")],
                          capture_output=True, text=True, timeout=300)
    assert room.returncode == 0, room.stderr[-2000:]
    r = json.loads((tmp_path / "room.json").read_text())
    assert r["meetings"] == 1 and r["owner_s"] > 0 and 0 <= r["owner_misnamed_pct"] <= 100
