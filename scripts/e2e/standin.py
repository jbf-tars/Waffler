"""What the e2e's stand-in transcriber says for a piece of audio, by sentence.

A real model writes down what is said in the audio it is given, sentence by
sentence. The stand-in used to give a whole line of the script to the piece
holding the line's middle, so when a chunk was cut at the pause inside a
line ("Good. | And who answers the support inbox during launch week?"),
the next chunk, six seconds of voice, came back with no words at all: not
what a model does, and since round two that is a part set aside. Now each
line is split at its sentences, timed by the pauses the voice left between
them, and a piece gets the sentences that lie inside it (by their middle), those
of one line joined, so a line wholly inside a piece is given whole, as before.
"""
from __future__ import annotations

import re

import numpy as np

_END = re.compile(r"(?<=[.!?])\s+")


def sentences(text: str) -> list[str]:
    """A line's sentences, exactly as written ("Good." "And who ...?")."""
    return [s for s in _END.split(text.strip()) if s]


def sentence_spans(text: str, start_s: float, end_s: float, track=None, rate: int = 16000,
                   min_gap_s: float = 0.12) -> list[tuple[str, float, float]]:
    """[(sentence, start, end)] of one line said from `start_s` to `end_s`:
    the boundaries are the longest pauses the voice left inside the line in
    `track` (its channel's audio), or, without enough of them, where each
    sentence's share of the letters puts it."""
    parts = sentences(text)
    if len(parts) == 1:
        return [(parts[0], start_s, end_s)]
    gaps = []
    if track is not None:
        a, b = max(0, int(start_s * rate)), min(len(track), int(end_s * rate))
        w = rate // 100
        seg = np.asarray(track[a:b], dtype=np.float64)
        n = len(seg) // w
        if n:
            rms = np.sqrt((seg[:n * w].reshape(n, w) ** 2).mean(axis=1))
            quiet = rms < max(1e-3, 0.05 * float(rms.max()))
            voiced = np.flatnonzero(~quiet)
            i = 0
            while voiced.size and i < n:
                if quiet[i] and voiced[0] < i < voiced[-1]:
                    j = i
                    while j < n and quiet[j]:
                        j += 1
                    if (j - i) * 0.01 >= min_gap_s:
                        gaps.append((j - i, start_s + i * 0.01, start_s + j * 0.01))
                    i = j
                else:
                    i += 1
    if len(gaps) >= len(parts) - 1:
        chosen = sorted(sorted(gaps, reverse=True)[:len(parts) - 1], key=lambda g: g[1])
        bounds = [(g[1], g[2]) for g in chosen]
    else:
        letters = [max(1, sum(ch.isalpha() for ch in p)) for p in parts]
        total, at, bounds = sum(letters), start_s, []
        for n in letters[:-1]:
            at += (end_s - start_s) * n / total
            bounds.append((at, at))
    out, at = [], start_s
    for part, (stop, nxt) in zip(parts, bounds + [(end_s, end_s)]):
        out.append((part, at, stop))
        at = nxt
    return out


# A piece that begins within this of the start of its track is the first of
# a recording: the helper opened a moment (up to a couple of seconds of the
# script at --speed 4) into the meeting's first words.
FIRST_PIECE_S = 3.0


def pick(spans: list[tuple[str, float, float]], off: float, length: float) -> tuple[str, float, float] | None:
    """The sentences of one line whose middle is inside [off, off + length),
    as one piece of text with its start and end in the piece's own time
    (within the piece), or None. A cut falls at a pause, so a sentence is in
    one piece or the other. The first piece of a recording also gets the
    sentence it begins inside (FIRST_PIECE_S), which a model still writes
    down: no piece before it could."""
    inside = [s for s in spans if off <= (s[1] + s[2]) / 2 < off + length
              or (off < FIRST_PIECE_S and s[1] < off < s[2])]
    if not inside:
        return None
    return " ".join(s[0] for s in inside), max(0.0, inside[0][1] - off), min(length, inside[-1][2] - off)
