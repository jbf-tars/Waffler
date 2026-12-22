"""Which Vocabulary words a meeting gives a reason to know.

A notes writer was handed the whole list with "they are only spellings, never
mention one because it is on this list". From a two-second recording with three
short lines in it, it wrote a heading for eighteen of them and gave the person
eighteen things to do (16 Dec 2026). A word the writer never sees can't be made
up, so it is told only the ones that were said, or that something said sounds
like: "cooper netties" for Kubernetes, "tail scale" for Tailscale.

Sounds are compared by consonants (`skeleton`), then by all the letters. Being
generous costs little (a word too many is what every word was before); missing
one costs a spelling. The iPhone does the same: WafflerCore's
VocabularyHeard.swift, with the same cases in its tests. Nothing here raises.
"""
from __future__ import annotations

import re
import unicodedata

MOST_JOINED = 4            # words of the transcript read together ("tail scale")
LIKE = 0.62                # how alike all the letters must be, 0 to 1, once the consonants agree (measured on real meetings)

_WORD = re.compile(r"[^\W_]+(?:['’][^\W_]+)*")
_PAIRS = (("x", "ks"), ("ph", "f"), ("ck", "k"), ("sch", "sk"), ("tch", "s"), ("ch", "s"), ("sh", "s"), ("qu", "kw"))
_SAME = str.maketrans({"b": "p", "d": "t", "g": "k", "c": "k", "q": "k", "j": "k", "v": "f", "z": "s", "m": "n", "y": "i"})
_LETTERS = "aefhiklnoprstuw"          # the ones left after `letters`
_QUIET = re.compile(r"[aeiouhw]")


def letters(text: str) -> str:
    """The letters as they sound, roughly: no accents, "c" as "k", "ph" as "f"."""
    out = "".join(c for c in unicodedata.normalize("NFKD", text.casefold()) if c.isalnum() and not unicodedata.combining(c))
    for a, b in _PAIRS:
        out = out.replace(a, b)
    return out.translate(_SAME)


def skeleton(sounds: str) -> str:
    """The consonants, each run of one written once; "h", "w" and vowels are quiet."""
    out = re.sub(r"[0-9]", "", _QUIET.sub("", sounds))
    return re.sub(r"(.)\1+", r"\1", out)


def _shorter(s: str, by: int) -> set[str]:
    out = last = {s}
    for _ in range(by):
        last = {t[:i] + t[i + 1:] for t in last for i in range(len(t))}
        out = out | last
    return out


def _slack(bones: str) -> int:
    """How many consonants of a word may be missing or too many."""
    return 0 if len(bones) < 4 else 1 if len(bones) < 8 else 2


def _one_slip(s: str) -> set[str]:
    """`s` with one letter missing, added or another."""
    cuts = [(s[:i], s[i:]) for i in range(len(s) + 1)]
    return ({a + b[1:] for a, b in cuts if b} | {a + c + b for a, b in cuts for c in _LETTERS}
            | {a + c + b[1:] for a, b in cuts if b for c in _LETTERS})


def alike(a: str, b: str) -> float:
    row = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        before, row[0] = row[0], i
        for j, y in enumerate(b, 1):
            before, row[j] = row[j], min(row[j] + 1, row[j - 1] + 1, before + (x != y))
    return 1 - row[-1] / max(len(a), len(b), 1)


def heard(words: list[str], text: str) -> list[str]:
    """The words of `words`, in order, that `text` says or has something sounding like."""
    said = [letters(w) for w in _WORD.findall(text or "")]
    said = [w for w in said if w]
    joined = {"".join(said[i:i + n]) for n in range(1, MOST_JOINED + 1) for i in range(len(said) - n + 1)}
    by_bones: dict[str, set[str]] = {}
    for j in joined:
        by_bones.setdefault(skeleton(j), set()).add(j)
    # The transcript's consonants with none, one or two left out: a word looks only as far as its own length allows.
    reach: list[dict[str, set[str]]] = [{b: {b} for b in by_bones}, {}, {}]
    for by in {_slack(skeleton(letters(w))) for w in words} - {0}:
        for bones in by_bones:
            if len(bones) >= 3 * by:
                for s in _shorter(bones, by):
                    reach[by].setdefault(s, set()).add(bones)
    out = []
    for word in words:
        sounds = letters(word)
        if not sounds:
            continue
        bones = skeleton(sounds)
        by = _slack(bones)
        near = {b for s in _shorter(bones, by) for b in reach[by].get(s, ())}
        if (sounds in joined or any(alike(sounds, j) >= LIKE for b in near for j in by_bones[b])
                or (len(sounds) >= 5 and not joined.isdisjoint(_one_slip(sounds)))):
            out.append(word)
    return out
