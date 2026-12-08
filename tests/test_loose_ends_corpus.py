"""How often Loose Ends is right, on made-up sentences (tests/loose_ends_corpus.py).

Precision matters more than recall: a list with things in it that are not
promises gets switched off. The bar is at least 9 in 10 flagged sentences
being real promises, on the sentences the rules were tuned on (DEV) and on the
two sets written afterwards and never tuned for (HELD_OUT, HELD_OUT_2).

Run with -s to see the numbers, the misses and the false alarms.
"""
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import loose_ends  # noqa: E402
import loose_ends_corpus as corpus  # noqa: E402

SAID = datetime(2026, 12, 7, 9, 30)


def measure(rows):
    tp = fp = fn = tn = 0
    misses, alarms = [], []
    for text, want in rows:
        got = bool(loose_ends.find(text, SAID, "en", "dictation"))
        if got and want:
            tp += 1
        elif got:
            fp += 1
            alarms.append(text)
        elif want:
            fn += 1
            misses.append(text)
        else:
            tn += 1
    precision = tp / (tp + fp) if tp + fp else 1.0
    recall = tp / (tp + fn) if tp + fn else 1.0
    return {"n": len(rows), "tp": tp, "fp": fp, "fn": fn, "tn": tn, "precision": precision,
            "recall": recall, "misses": misses, "alarms": alarms}


def _show(name, m):
    print(f"\n{name}: {m['n']} sentences, precision {m['precision']:.3f}, recall {m['recall']:.3f} "
          f"(tp {m['tp']}, fp {m['fp']}, fn {m['fn']}, tn {m['tn']})")
    for t in m["alarms"]:
        print("  false alarm:", t)
    for t in m["misses"]:
        print("  missed:     ", t)


def test_the_set_is_big_and_balanced_enough():
    rows = corpus.DEV + corpus.HELD_OUT + corpus.HELD_OUT_2
    assert len(rows) >= 300
    positives = sum(1 for _t, want in rows if want)
    assert positives >= 120 and len(rows) - positives >= 120
    texts = [t for t, _w in rows]
    assert len(texts) == len(set(texts)), "a sentence is in the set twice"


def test_precision_and_recall_on_the_sentences_it_was_tuned_on():
    m = measure(corpus.DEV)
    _show("DEV", m)
    assert m["precision"] >= 0.95
    assert m["recall"] >= 0.90


def test_precision_on_sentences_it_was_never_tuned_on():
    for name in ("HELD_OUT", "HELD_OUT_2"):
        m = measure(getattr(corpus, name))
        _show(name, m)
        assert m["precision"] >= 0.90, name
        assert m["recall"] >= 0.80, name


def test_everything_together_keeps_nine_in_ten():
    m = measure(corpus.DEV + corpus.HELD_OUT + corpus.HELD_OUT_2)
    _show("ALL", m)
    assert m["precision"] >= 0.90
