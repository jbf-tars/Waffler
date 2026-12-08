"""The e2e check's stand-in transcriber writes down sentences, as a model does.

Found on the Windows test machine (Dec 2026): a chunk cut at the pause after
"Good." in "Good. And who answers the support inbox during launch week?"
left the next chunk, six seconds of voice, with no words from the stand-in
(it gave whole lines to the piece holding their middle), so the meeting was
left with a part set aside and the check failed. Now a line is split at its
sentences, timed by the voice's pauses, and a piece gets the sentences that
lie in it; the check joins a line split that way back before counting.
"""
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "e2e"))
sys.path.insert(0, str(ROOT / "scripts"))

import standin  # noqa: E402

RATE = 16000
LINE = "Good. And who answers the support inbox during launch week?"


def _voice(spans, seconds=10.0):
    a = np.zeros(int(seconds * RATE), dtype=np.float32)
    for s, e in spans:
        t = np.arange(int((e - s) * RATE)) / RATE
        a[int(s * RATE):int(s * RATE) + len(t)] = 0.3 * np.sin(2 * np.pi * 180 * t)
    return a


def test_a_line_is_timed_by_the_pause_between_its_sentences():
    track = _voice([(2.0, 2.4), (3.1, 6.0)])            # "Good." then a pause, then the question
    spans = standin.sentence_spans(LINE, 2.0, 6.0, track, RATE)
    assert [s[0] for s in spans] == ["Good.", "And who answers the support inbox during launch week?"]
    assert abs(spans[0][2] - 2.4) < 0.03 and abs(spans[1][1] - 3.1) < 0.03


def test_a_piece_cut_at_that_pause_gets_its_own_sentence_and_the_other_the_rest():
    track = _voice([(2.0, 2.4), (3.1, 6.0)])
    spans = standin.sentence_spans(LINE, 2.0, 6.0, track, RATE)
    assert standin.pick(spans, 0.0, 2.7)[0] == "Good."
    assert standin.pick(spans, 2.7, 20.0)[0] == "And who answers the support inbox during launch week?"
    assert standin.pick(spans, 0.0, 20.0)[0] == LINE, "a line wholly inside a piece is given whole"


def test_a_sentence_the_first_piece_begins_a_moment_into_is_still_given_whole():
    """The helper opens a moment after the meeting's first word (even past
    its middle): the first piece begins inside "Good.", and a model still
    writes it down. Later pieces go by the middle only."""
    track = _voice([(1.0, 1.4), (2.1, 5.0)])
    spans = standin.sentence_spans(LINE, 1.0, 5.0, track, RATE)
    assert standin.pick(spans, 1.3, 20.0)[0] == LINE
    later = standin.sentence_spans(LINE, 21.0, 25.0, _voice([(21.0, 21.4), (22.1, 25.0)], 30.0), RATE)
    assert standin.pick(later, 21.3, 20.0)[0] == "And who answers the support inbox during launch week?"


def test_the_check_joins_a_split_line_back_before_counting():
    import e2e_meeting_check as check
    script = {"lines": [{"text": LINE}, {"text": "Fine."}]}
    segs = [{"source": "mic", "start_s": 2.0, "text": "Good."},
            {"source": "system", "start_s": 2.5, "text": "Fine."},
            {"source": "mic", "start_s": 3.1, "text": "And who answers the support inbox during launch week?"}]
    assert check.whole_lines(segs, script) == [LINE, "Fine."]
