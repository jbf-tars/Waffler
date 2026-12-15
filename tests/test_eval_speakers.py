"""The "who said what" scorer (scripts/eval_speakers.py): error rate, two
people merged, one person split, speaker count, unsure lines."""
import importlib.util
import os
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("_eval_speakers", ROOT / "scripts" / "eval_speakers.py")
E = importlib.util.module_from_spec(_spec)
# The script points WAFFLER_DATA_DIR / WAFFLER_MEETINGS_HOME at temporary folders
# as it is loaded (so a run by hand never reads the person's own data). Loading
# it here must not leave that behind: every later test, and any process it
# starts (the import-from-Granola command line), would inherit a meetings folder
# of its own.
_env = dict(os.environ)
try:
    _spec.loader.exec_module(E)
finally:
    os.environ.clear()
    os.environ.update(_env)

TURNS = [{"speaker": "A", "start": 0, "end": 10}, {"speaker": "B", "start": 10, "end": 20},
         {"speaker": "A", "start": 20, "end": 30}]


def lines(*who):
    return [{"start": t["start"], "end": t["end"], "speaker": w} for t, w in zip(TURNS, who)]


def test_a_perfect_answer_scores_nothing_wrong_whatever_the_names():
    s = E.summarise([E.score(TURNS, lines("x", "y", "x"))])
    assert s["DER"] == 0 and s["merged"] == 0 and s["split"] == 0 and s["count_right"] == 100


def test_two_people_as_one_are_merged():
    s = E.summarise([E.score(TURNS, lines("x", "x", "x"))])
    assert s["merged"] == 100 and s["count_right"] == 0 and 30 < s["DER"] < 36


def test_one_person_as_two_is_split():
    s = E.summarise([E.score(TURNS, lines("x", "y", "z"))])
    assert s["split"] == 50 and s["merged"] == 0 and s["count_off"] == 1


def test_a_line_left_without_a_speaker_is_unassigned_not_confused():
    s = E.summarise([E.score(TURNS, lines("x", "", "x"))])
    assert s["confusion"] == 0 and s["unassigned"] > 30


def test_lines_are_cut_at_chunk_edges_as_the_recorder_does():
    got = E.chunked_lines([{"start": 18.0, "end": 23.0}], 40.0, 20.0)
    assert [(a, b, [(x["start_s"], x["end_s"]) for x in ls]) for a, b, ls in got] == \
        [(0.0, 20.0, [(18.0, 20.0)]), (20.0, 40.0, [(20.0, 23.0)])]


def test_a_room_case_is_a_long_meeting_at_one_microphone_with_the_owner_heard_most_or_alone():
    rng = np.random.default_rng(3)
    clip = np.sin(np.arange(int(1.5 * E.RATE)) / 9.0).astype(np.float32) * 0.3
    pool = {v: {"long": [clip] * len(E.SENTENCES), "short": [clip[:4000]] * len(E.SHORT)} for v in "abcd"}
    for i in range(1):
        audio, ref = E.make_room_case(rng, pool, list("abcd"), i)
        assert len(audio) / E.RATE >= 600 and "room" in ref["tags"]
        assert ref["turns"][0]["start"] >= 0 and all(t["end"] > t["start"] for t in ref["turns"])
        assert ref["lines"] and np.abs(audio).max() <= 1.0
