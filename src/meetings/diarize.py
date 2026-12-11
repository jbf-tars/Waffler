"""Grouping a meeting's lines by voice, all at once.

speakers.py keeps one measurement per line (voices.py `features`) and asks
this module which lines are one voice. Three steps:

1. The measurements are put on this meeting's own scale: each number is
   divided by how much it varies in this meeting (with a floor, so a
   meeting with one voice does not blow its small differences up). What
   is left is what makes one voice unlike the others in the same meeting,
   not what all speech (or the one call line) has in common.
2. How many voices: the lines are joined two groups at a time, always the
   pair whose joining spreads the groups least (Ward), which gives one way
   of cutting the meeting into 1, 2, 3 ... groups. Of those, the one that
   explains the lines best for its size wins (`_pick`: a Bayesian
   information criterion, each number's spread inside the groups against
   PENALTY x the cost of one more centre). The step before this one (until
   December 2026) joined groups while they were more alike than not, which
   on calls with five or more people joined most of them: measured, four
   in five people shared a speaker with someone else.
3. That count leans a little towards too many groups. Two groups are kept
   apart only if their centres are clearly further apart than the lines
   inside each group are from their own centre (`APART`, a ratio, so it
   does not depend on how loud, noisy or long the meeting is). A group
   with fewer than three lines borrows the meeting's typical spread, so a
   single odd line is never a new person on its own, and one voice is
   never split.

Groups with less than `SMALL_S` seconds of speech are joined to the group
they are nearest to unless they are very clearly apart (`SMALL_APART`): one
short odd line is far more often the same person on a bad moment than
someone new.

A trained model's voiceprints (no usual spread) are first reduced to their
main directions in this meeting (at most MODEL_DIMS), so the count does not
drown in hundreds of numbers, and a voice costs MODEL_PENALTY there. Measured
with the real voice model (WeSpeaker ResNet34-LM, 10 Dec 2026): counted in 16
directions at the built-in measurement's cost, whole calls of five and six
people became one speaker (synthetic dev set: error 6.7% with the built-in
measurement, 14.4% with the model); in 12 directions at 1.5: 7.3% on that
set, 8.4% (built-in 9.2%) on the many-voice one, and on the accuracy
benchmark 2.4 words in 100 under the wrong person and the right number of
people in 52 of 55 meetings (built-in: 3.2 and 50). Fewer directions or a
lower cost split one person in two on the benchmark (8 directions: 8
meetings with one speaker too many); more merged people again.

Measured with scripts/eval_speakers.py (synthetic voices, 1 to 8 speakers,
similar voices, phone audio, noise, overlaps): see the docstring of
speakers.py for the figures. numpy only; nothing leaves this computer.
"""
from __future__ import annotations

import numpy as np

FLOOR = 0.25        # a number's spread in a meeting is counted as at least this share of its usual spread
PENALTY = 1.75      # step 2: the cost of one more voice, in units of the usual information criterion
COUNT_MIN_LINES = 8  # ... counted so only with at least this many lines; fewer start from FIRST (below)
CORE_MIN_S = 2.0    # lines shorter than this do not vote in the count (they join the nearest voice after)
REFINE = 0.8        # a line moves to another voice when its distance there is at most this share of its own
FIRST = 0.0         # with fewer lines: groups joined while their average cosine is at least this
MAX_K = 12          # step 2 looks at 1 to this many voices
MODEL_DIMS = 12     # a trained model's voiceprints are counted in at most this many directions ...
MODEL_PENALTY = 1.5  # ... and one more voice costs this there (PENALTY's units)
APART = 1.5         # step 3 keeps two groups apart when centre distance / spread inside is at least this
BORROW = 2.0        # lines' worth of the meeting's typical spread a small group borrows
SMALL_S = 8.0       # a group with less speech than this joins the group it is nearest to ...
SMALL_APART = 8.0   # ... unless it is at least this far apart (step 3's measure; two lines alone give 6), or, with at
NEW_MIN_S = 2.0     # least this much speech, plainly unlike in absolute terms (DIFFERENT)
DIFFERENT = 0.5     # groups whose usual voiceprints (voices.py) are less alike than this are never joined
MAX_LINES = 600     # step 2 runs on at most this many lines (the longest); the rest go to the nearest group


def meeting_scale(feats: np.ndarray, usual_spread=None) -> np.ndarray:
    """Each number divided by its spread in this meeting, never by less than
    FLOOR x its usual spread (`usual_spread`; None: no floor and no
    division, for a trained model's voiceprints, already on one scale)."""
    feats = np.asarray(feats, dtype=np.float64)
    if usual_spread is None or len(feats) == 0:
        return feats
    spread = feats.std(axis=0) if len(feats) > 1 else np.zeros(feats.shape[1])
    usual = np.asarray(usual_spread, dtype=np.float64)
    return feats / np.sqrt(spread ** 2 + (FLOOR * usual) ** 2)


def _first_step(Z: np.ndarray) -> np.ndarray:
    """Average-linkage grouping on cosine after the meeting's average is
    taken off; joins while the best pair is at least FIRST alike. With few
    lines there is no spread to count voices by (step 2): this is the
    start then."""
    n = len(Z)
    X = Z - Z.mean(axis=0)
    X = X / np.maximum(np.linalg.norm(X, axis=1, keepdims=True), 1e-9)
    sim = X @ X.T
    np.fill_diagonal(sim, -np.inf)
    size = np.ones(n)
    alive = np.ones(n, dtype=bool)
    owner = np.arange(n)
    while alive.sum() > 1:
        flat = int(np.argmax(sim))
        i, j = divmod(flat, n)
        if sim[i, j] < FIRST:
            break
        # j joins i (Lance-Williams update for average linkage)
        new = (size[i] * sim[i] + size[j] * sim[j]) / (size[i] + size[j])
        sim[i, :] = new
        sim[:, i] = new
        sim[i, i] = -np.inf
        sim[j, :] = -np.inf
        sim[:, j] = -np.inf
        size[i] += size[j]
        alive[j] = False
        owner[owner == j] = i
    _, labels = np.unique(owner, return_inverse=True)
    return labels


def _ward(X: np.ndarray, kmax: int) -> dict:
    """{k: labels} for k = 1..kmax: the lines joined two groups at a time,
    always the pair whose joining adds least to the spread inside the
    groups (Ward; Lance-Williams update of that cost)."""
    n = len(X)
    sq = (X ** 2).sum(1)
    cost = np.maximum(sq[:, None] + sq[None, :] - 2 * X @ X.T, 0.0) / 2.0   # two single lines: |a-b|^2 / 2
    np.fill_diagonal(cost, np.inf)
    size = np.ones(n)
    owner = np.arange(n)
    alive = n
    out = {}
    if n <= kmax:
        out[n] = np.arange(n)
    while alive > 1:
        flat = int(np.argmin(cost))
        i, j = divmod(flat, n)
        if not np.isfinite(cost[i, j]):
            break
        ni, nj = size[i], size[j]
        nk = size
        new = ((ni + nk) * cost[i] + (nj + nk) * cost[j] - nk * cost[i, j]) / (ni + nj + nk)
        cost[i, :] = new
        cost[:, i] = new
        cost[i, i] = np.inf
        cost[j, :] = np.inf
        cost[:, j] = np.inf
        size[i] += size[j]
        size[j] = 0
        owner[owner == j] = i
        alive -= 1
        if alive <= kmax:
            out[alive] = np.unique(owner, return_inverse=True)[1]
    return out


def _pick(X: np.ndarray, parts: dict, penalty: float | None = None) -> np.ndarray:
    """The cut that explains the lines best for its number of voices: each
    number's pooled spread inside the groups (a diagonal Gaussian per
    voice, one spread for all), less `penalty` (PENALTY unless given) x
    (centres x numbers x log lines) / 2."""
    penalty = PENALTY if penalty is None else penalty
    n, d = X.shape
    best, labels = -np.inf, np.zeros(n, dtype=int)
    for k in sorted(parts):
        if k >= n and n > 1:
            continue                                   # every line its own voice: no spread left to judge by
        lab = parts[k]
        cents = np.zeros((k, d))
        np.add.at(cents, lab, X)
        cents /= np.maximum(np.bincount(lab, minlength=k), 1)[:, None]
        # the spread inside the groups, counted fairly for how many centres were fitted
        s2 = np.maximum(((X - cents[lab]) ** 2).sum(0) / max(n - k, 1), 1e-9)
        score = -0.5 * n * float(np.log(s2).sum()) - penalty * 0.5 * k * d * np.log(n)
        if score > best:
            best, labels = score, lab
    return labels


def _count_space(Z: np.ndarray, usual_spread) -> np.ndarray:
    """What step 2 counts in: the meeting-scaled measurements, or a trained
    model's voiceprints reduced to their main directions in this meeting."""
    if usual_spread is not None or len(Z) < 3:
        return Z
    X = Z - Z.mean(axis=0)
    _, s, vt = np.linalg.svd(X, full_matrices=False)
    m = int(min(MODEL_DIMS, len(Z) - 1, len(s)))
    return X @ vt[:m].T


def _spread(Z, w, idx):
    if len(idx) < 2:
        return 0.0
    c = np.average(Z[idx], axis=0, weights=w[idx])
    return float(np.average(((Z[idx] - c) ** 2).sum(axis=1), weights=w[idx]))


def _typical(Z, w, groups) -> float:
    """The meeting's usual spread of a voice's lines around its centre."""
    big = [g for g in groups if len(g) >= 3]
    if big:
        return float(np.average([_spread(Z, w, g) for g in big], weights=[w[g].sum() for g in big]))
    return _spread(Z, w, list(range(len(Z)))) or 1.0


def _apart(Z, w, a, b, pool, P=None) -> float:
    """How far apart two groups' centres are, against the spread inside
    them (a group of few lines borrows the meeting's usual spread). With
    voiceprints `P`, two groups plainly unlike in absolute terms are always
    apart: with only a line or two each, the spread inside cannot be told."""
    if P is not None:
        pa, pb = P[a].mean(axis=0), P[b].mean(axis=0)
        if float(pa @ pb) / max(float(np.linalg.norm(pa) * np.linalg.norm(pb)), 1e-12) < DIFFERENT:
            return np.inf
    stats = []
    for g in (a, b):
        c = np.average(Z[g], axis=0, weights=w[g])
        stats.append((c, (len(g) * _spread(Z, w, g) + BORROW * pool) / (len(g) + BORROW)))
    return float(((stats[0][0] - stats[1][0]) ** 2).sum()) / ((stats[0][1] + stats[1][1]) / 2 + 1e-12)


def _second_step(Z: np.ndarray, w: np.ndarray, groups: list[list[int]], P=None) -> list[list[int]]:
    groups = [list(g) for g in groups]
    while len(groups) > 1:
        pool = _typical(Z, w, groups)
        best, pair = np.inf, None
        for a in range(len(groups)):
            for b in range(a + 1, len(groups)):
                d = _apart(Z, w, groups[a], groups[b], pool, P)
                if d < best:
                    best, pair = d, (a, b)
        if best >= APART:
            break
        a, b = pair
        groups[a] += groups[b]
        del groups[b]
    return groups


def _refine(Z, w, groups, rounds: int = 3):
    """Each line looked at again once the voices are known: it moves to
    another voice only when clearly nearer to it (its distance at most
    REFINE x the distance to its own voice, each number counted by the
    spread inside the voices). No voice is made or split here."""
    n = len(Z)
    lab = np.full(n, -1)
    for k, g in enumerate(groups):
        lab[g] = k
    if (lab < 0).any() or len(groups) < 2:
        return groups
    for _ in range(rounds):
        ks = np.unique(lab)
        if len(ks) < 2:
            break
        cents = np.array([np.average(Z[lab == k], axis=0, weights=w[lab == k]) for k in ks])
        own = np.searchsorted(ks, lab)
        s2 = np.maximum(np.average((Z - cents[own]) ** 2, axis=0, weights=w), 1e-6)
        d = (((Z[:, None, :] - cents[None]) ** 2) / s2).sum(2)
        best = d.argmin(1)
        move = (d[np.arange(n), best] < REFINE * d[np.arange(n), own]) & (best != own)
        if not move.any():
            break
        lab[move] = ks[best[move]]
    return [list(np.where(lab == k)[0]) for k in np.unique(lab)]


def _join_small(Z, w, groups, seconds, P=None):
    """A group with little speech joins the group it is nearest to, unless
    it is very clearly another voice (SMALL_APART)."""
    groups = [g for g in groups if g]
    kept: set[int] = set()
    while len(groups) > 1:
        secs = [float(seconds[g].sum()) if i not in kept else np.inf for i, g in enumerate(groups)]
        k = int(np.argmin(secs))
        if secs[k] >= SMALL_S:
            break
        pool = _typical(Z, w, groups)
        near = [np.inf if j == k else _apart(Z, w, groups[k], groups[j], pool) for j in range(len(groups))]
        j = int(np.argmin(near))
        # With no voice heard in three lines or more, the spread inside a
        # voice is not known yet: only a plain absolute difference counts.
        trusted = any(len(g) >= 3 for g in groups)
        unlike = secs[k] >= NEW_MIN_S and _apart(Z, w, groups[k], groups[j], pool, P) == np.inf
        if unlike or (trusted and secs[k] >= NEW_MIN_S and near[j] >= SMALL_APART):
            kept.add(k)
            continue
        groups[j] += groups[k]
        del groups[k]
        kept = {i if i < k else i - 1 for i in kept if i != k}
    return groups


def cluster(feats, seconds, usual_spread=None, prints=None) -> np.ndarray:
    """Labels 0..k-1, one per line: which lines are one voice. `feats`:
    [lines, numbers]; `seconds`: each line's length; `prints`: each line's
    unit voiceprint on the usual (not the meeting's) scale, or None."""
    feats = np.asarray(feats, dtype=np.float64)
    n = len(feats)
    if n == 0:
        return np.zeros(0, dtype=int)
    if n == 1:
        return np.zeros(1, dtype=int)
    seconds = np.asarray(seconds, dtype=np.float64)
    w = np.minimum(np.maximum(seconds, 0.5), 10.0)
    P = None if prints is None else np.asarray(prints, dtype=np.float64)
    Z = meeting_scale(feats, usual_spread)
    order = np.argsort(-seconds, kind="stable")
    core = np.sort(order[:MAX_LINES])
    longer = core[seconds[core] >= CORE_MIN_S]      # short lines are measured worst: they do not vote
    if len(longer) >= max(4, len(core) // 3):
        core = longer
    if len(core) >= COUNT_MIN_LINES:
        X = _count_space(Z[core], usual_spread)
        first = _pick(X, _ward(X, min(len(core), MAX_K)), PENALTY if usual_spread is not None else MODEL_PENALTY)
    else:
        first = _first_step(Z[core])
    groups = [list(core[first == k]) for k in range(int(first.max()) + 1)]
    groups = _second_step(Z, w, groups, P)
    if len(core) < n:                               # the rest go to the nearest centre
        cents = np.array([np.average(Z[g], axis=0, weights=w[g]) for g in groups])
        rest = np.setdiff1d(np.arange(n), core)
        near = np.argmin(((Z[rest][:, None, :] - cents[None]) ** 2).sum(2), axis=1)
        for i, k in zip(rest, near):
            groups[int(k)].append(int(i))
    groups = _refine(Z, w, groups)
    groups = _join_small(Z, w, groups, seconds, P)
    labels = np.zeros(n, dtype=int)
    for k, g in enumerate(sorted(groups, key=min)):
        labels[g] = k
    return labels
