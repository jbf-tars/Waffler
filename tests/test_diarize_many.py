"""Telling many voices apart on one call (src/meetings/diarize.py): the
number of voices is counted (Ward cuts and an information criterion), short
lines do not vote, lines are placed again once the voices are known, and
one voice is still never split."""
import numpy as np

from src.meetings import diarize as D, voices as V
from tests import _synth_voices as SV


def _clusters(rng, k, per, dim=30, spread=1.0, noise=0.15):
    centres = [rng.normal(0, spread, dim) for _ in range(k)]
    feats, truth = [], []
    for i, c in enumerate(centres):
        for _ in range(per):
            feats.append(c + rng.normal(0, noise, dim))
            truth.append(i)
    return np.array(feats), np.array(truth)


def _same_partition(a, b) -> bool:
    return all((a[i] == a[j]) == (b[i] == b[j]) for i in range(len(a)) for j in range(i + 1, len(a)))


def test_six_voices_on_a_call_are_six():
    rng = np.random.default_rng(1)
    feats, truth = _clusters(rng, 6, 7)
    got = D.cluster(feats, rng.uniform(2.5, 8, len(feats)), usual_spread=np.full(30, 1.0))
    assert _same_partition(got, truth)


def test_eight_voices_from_a_trained_model_are_eight():
    rng = np.random.default_rng(2)
    dirs = [v / np.linalg.norm(v) for v in rng.normal(0, 1, (8, 64))]
    feats, truth = [], []
    for i, d in enumerate(dirs):
        for _ in range(6):
            v = d + rng.normal(0, 0.04, 64)
            feats.append(v / np.linalg.norm(v))
            truth.append(i)
    feats = np.array(feats)
    got = D.cluster(feats, np.full(len(feats), 4.0), usual_spread=None, prints=feats)
    assert _same_partition(got, np.array(truth))


def test_short_lines_do_not_make_voices_of_their_own():
    rng = np.random.default_rng(3)
    feats, truth = _clusters(rng, 3, 8)
    short = feats[truth == 0][:4] + rng.normal(0, 0.5, (4, 30))              # four poor short lines of voice 0
    secs = np.r_[np.full(len(feats), 5.0), np.full(4, 1.2)]
    got = D.cluster(np.vstack([feats, short]), secs, usual_spread=np.full(30, 1.0))
    assert len(set(got)) == 3 and len(set(got[-4:])) == 1 and got[-1] == got[0]


def test_a_line_is_placed_again_with_the_voice_it_is_clearly_nearest():
    rng = np.random.default_rng(4)
    feats, truth = _clusters(rng, 2, 10)
    groups = [list(np.where(truth == 0)[0]) + [10], [i for i in np.where(truth == 1)[0] if i != 10]]
    w = np.full(len(feats), 5.0)
    out = D._refine(D.meeting_scale(feats, np.full(30, 1.0)), w, groups)
    lab = np.zeros(len(feats), int)
    for k, g in enumerate(out):
        lab[g] = k
    assert _same_partition(lab, truth)


def test_one_long_voice_is_still_one():
    for seed in range(4):
        rng = np.random.default_rng(10 + seed)
        c = rng.normal(0, 1, 30)
        feats = np.array([c + rng.normal(0, 0.12, 30) for _ in range(60)])
        got = D.cluster(feats, rng.uniform(1, 9, 60), usual_spread=np.full(30, 1.0))
        assert set(got) == {0}, seed


def test_five_synthetic_people_are_told_apart_by_the_built_in_measurement():
    emb = V.SpectralEmbedder()
    people = [SV.speaker(s, kind) for s, kind in ((11, "low"), (12, "high"), (13, "low"), (14, "high"), (15, "any"))]
    feats, secs, truth = [], [], []
    for i, sp in enumerate(people):
        for j in range(6):
            a = SV.say(sp, 3.0 + j % 3, seed=100 * i + j)
            feats.append(emb.features(a))
            secs.append(len(a) / 16000)
            truth.append(i)
    got = D.cluster(np.array(feats), np.array(secs), emb.usual_spread, np.array([emb.print_of(f) for f in feats]))
    truth = np.array(truth)
    # each person mostly one voice, and no voice mostly two people
    for i in range(5):
        vals, counts = np.unique(got[truth == i], return_counts=True)
        assert counts.max() >= 5, (i, got[truth == i])
    assert 4 <= len(set(got)) <= 6


def _model_meeting(seed, k=6, lines=5, d=256, shared=0.3, nuisance_dims=12, nuisance=0.18, noise=0.35):
    """A trained model's voiceprints as WeSpeaker's look on one call (same
    person about 0.64 alike, others about 0.2): every voice shares the call's
    sound (a common direction) and every line moves along the same few
    directions (what is said, the line's loudness), more than voices differ
    along any one of them."""
    rng = np.random.default_rng(seed)
    common = rng.normal(0, 1, d)
    common /= np.linalg.norm(common)
    cents = rng.normal(0, 1, (k, d))
    cents = np.sqrt(shared) * common + np.sqrt(1 - shared) * cents / np.linalg.norm(cents, axis=1, keepdims=True)
    nuis = rng.normal(0, 1, (nuisance_dims, d))
    nuis /= np.linalg.norm(nuis, axis=1, keepdims=True)
    feats, truth = [], []
    for i in range(k):
        for _ in range(lines):
            v = cents[i] + rng.normal(0, nuisance, nuisance_dims) @ nuis + rng.normal(0, noise / np.sqrt(d), d)
            feats.append(v / np.linalg.norm(v))
            truth.append(i)
    return np.array(feats), np.array(truth), rng.uniform(2.5, 8, len(feats))


def test_six_voices_sharing_one_call_line_are_not_counted_as_one_by_the_model():
    # The voice model's prints were counted in 16 directions with the built-in
    # measurement's cost of a voice: measured on the real model (10 Dec 2026),
    # whole calls of five and six people became one speaker (synthetic dev
    # set: error 6.7% -> 14.4%). Here that way finds the six in 0 of 30 such
    # calls; in 12 directions at MODEL_PENALTY, in 30 of 30.
    for seed in range(12):
        feats, truth, secs = _model_meeting(seed)
        got = D.cluster(feats, secs, usual_spread=None, prints=feats)
        assert _same_partition(got, truth), seed
