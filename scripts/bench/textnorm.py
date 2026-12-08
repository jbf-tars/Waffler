"""Fair word comparison: text normalised the same way on both sides, then
aligned word by word.

What counts as the same word:
  * case, punctuation, apostrophes and hyphens do not matter;
  * numbers written either way are one number: "four thousand five
    hundred pounds", "4,500 pounds" and "£4,500" are all "4500 pounds";
    "the twenty eighth" and "the 28th" are "28th"; "fifteen percent",
    "15 per cent" and "15%" are "15 percent"; "eight three one five" is
    "8315"; "three point two point one" is "3.2.1";
  * UK and US spellings are one word ("organize" is "organise");
  * fillers (um, uh, er, mm, hmm) are left out on both sides;
  * a few words written as one or two ("sign up" / "signup") are one.
Everything else (a wrong word, a missing word, an extra word) is an error.

`align(ref, hyp)` is word error rate's edit distance with the alignment
kept (numpy, quick enough for a 10-minute channel).
"""
from __future__ import annotations

import re
import unicodedata

import numpy as np

FILLERS = {"um", "umm", "uh", "uhh", "er", "erm", "hmm", "hm", "mm", "mmm", "mhm", "ah", "ha", "huh"}

UNITS = {w: i for i, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen "
    "sixteen seventeen eighteen nineteen".split())}
TENS = {w: 10 * (i + 2) for i, w in enumerate("twenty thirty forty fifty sixty seventy eighty ninety".split())}
ORD_UNITS = {w: i + 1 for i, w in enumerate(
    "first second third fourth fifth sixth seventh eighth ninth tenth eleventh twelfth thirteenth fourteenth "
    "fifteenth sixteenth seventeenth eighteenth nineteenth".split())}
ORD_TENS = {w: 10 * (i + 2) for i, w in enumerate(
    "twentieth thirtieth fortieth fiftieth sixtieth seventieth eightieth ninetieth".split())}
BIG = {"million", "billion"}

US_UK = {
    "color": "colour", "colors": "colours", "colored": "coloured", "favor": "favour", "favors": "favours",
    "favorite": "favourite", "behavior": "behaviour", "behaviors": "behaviours", "center": "centre",
    "centers": "centres", "program": "programme", "programs": "programmes", "canceled": "cancelled",
    "canceling": "cancelling", "traveled": "travelled", "traveling": "travelling", "license": "licence",
    "analyze": "analyse", "analyzed": "analysed", "neighbor": "neighbour", "neighbors": "neighbours",
    "labor": "labour", "catalog": "catalogue", "gray": "grey", "honor": "honour", "humor": "humour",
    "modeling": "modelling", "check": "check", "jewelry": "jewellery", "defense": "defence",
    "fulfill": "fulfil", "enroll": "enrol", "aluminum": "aluminium", "tire": "tyre", "cozy": "cosy",
    "theater": "theatre", "meter": "metre", "liter": "litre", "fiber": "fibre", "math": "maths",
    "ok": "okay", "alright": "all right", "til": "till", "until": "until",
}
_ISE_KEEP = {"size", "sizes", "sized", "prize", "prizes", "seize", "seized", "seizes", "capsize", "resize",
             "resized", "downsize", "downsized", "oversize", "oversized", "citizen"}
JOINS = [("sign up", "signup"), ("set up", "setup"), ("log in", "login"), ("lunch time", "lunchtime"),
         ("any one", "anyone"), ("every one", "everyone"), ("some one", "someone"), ("e mail", "email"),
         ("web site", "website"), ("on line", "online"), ("mid range", "midrange"), ("step free", "stepfree"),
         ("drop offs", "dropoffs"), ("drop off", "dropoff"), ("per cent", "percent"), ("co working", "coworking"),
         ("all right", "allright"), ("for ever", "forever"), ("on boarding", "onboarding"),
         ("i phone", "iphone"), ("post hog", "posthog"), ("super base", "supabase"), ("week end", "weekend"),
         ("team mates", "teammates"), ("new year", "newyear"), ("king s", "kings"), ("half way", "halfway")]


def fold(text: str) -> str:
    """Accents off (Zoë is Zoe), curly quotes straight."""
    text = text.replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    return "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))


def _ordinal(n: int) -> str:
    if 10 <= n % 100 <= 20:
        return f"{n}th"
    return f"{n}{ {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th') }".replace(" ", "")


def _pre(text: str) -> str:
    t = fold(text).lower()
    t = re.sub(r"[–—]", " ", t)
    # money and percentages written with symbols
    t = re.sub(r"£\s?(\d[\d,]*(?:\.\d+)?)\s*(million|billion|thousand)?",
               lambda m: f"{m.group(1)} {m.group(2) or ''} pounds ", t)
    t = re.sub(r"\$\s?(\d[\d,]*(?:\.\d+)?)\s*(million|billion|thousand)?",
               lambda m: f"{m.group(1)} {m.group(2) or ''} dollars ", t)
    t = re.sub(r"€\s?(\d[\d,]*(?:\.\d+)?)\s*(million|billion|thousand)?",
               lambda m: f"{m.group(1)} {m.group(2) or ''} euros ", t)
    t = re.sub(r"(\d)\s?%", r"\1 percent", t)
    t = re.sub(r"\b(\d+(?:\.\d+)?)p\b", r"\1 pence", t)
    while re.search(r"(\d),(\d{3})", t):
        t = re.sub(r"(\d),(\d{3})", r"\1\2", t)
    t = re.sub(r"\b(\d+)(?:\s?)(am|pm)\b", r"\1 \2", t)
    t = re.sub(r"\ba\.m\.?", "am", t)
    t = re.sub(r"\bp\.m\.?", "pm", t)
    t = re.sub(r"(\d)\s?-\s?(\d)", r"\1 to \2", t)
    t = re.sub(r"\b(\d{1,2}):(\d{2})\b", r"\1.\2", t)          # 11:30 is 11.30
    t = re.sub(r"\b(\d+)\s?gb\b", r"\1 gigabytes", t)
    t = t.replace("-", " ")
    # keep digits' dots ("3.2.1", "0.4"), drop every other piece of punctuation
    t = re.sub(r"(?<!\d)\.|\.(?!\d)", " ", t)
    t = t.replace("'", "")
    t = re.sub(r"[^\w\s.]", " ", t)
    return t


def _numbers(tokens: list[str]) -> list[str]:
    """Number words to digits (see the module's docstring)."""
    out: list[str] = []
    i = 0
    n = len(tokens)

    def is_num_start(k):
        w = tokens[k]
        if w in UNITS or w in TENS or w in ORD_UNITS or w in ORD_TENS:
            return True
        if w == "a" and k + 1 < n and tokens[k + 1] in ("hundred", "thousand"):
            return True
        return w in ("hundred", "thousand")             # "an extra hundred and fifty"

    while i < n:
        w = tokens[i]
        if not is_num_start(i):
            out.append(w)
            i += 1
            continue
        total, current, j, ordinal, last = 0, 0, i, False, ""
        while j < n:
            w = tokens[j]
            if w == "a" and j + 1 < n and tokens[j + 1] in ("hundred", "thousand") and last == "":
                current = 1
                last = "unit"
            elif w in ("hundred", "thousand") and last == "":     # a bare "hundred" is one hundred
                lead = 1
                if out and re.fullmatch(r"\d{1,3}", out[-1]):     # "11 hundred" is 1100
                    lead = int(out.pop())
                total, current = (0, 100 * lead) if w == "hundred" else (1000 * lead, 0)
                last = w
            elif w in UNITS and last in ("", "tens", "hundred", "thousand", "and"):
                if last == "tens" and UNITS[w] >= 10:
                    break
                current += UNITS[w]
                last = "unit" if last != "tens" else "tens_unit"
            elif w in TENS and last in ("", "hundred", "thousand", "and"):
                current += TENS[w]
                last = "tens"
            elif w in ORD_UNITS and last in ("", "tens", "hundred", "thousand", "and"):
                current += ORD_UNITS[w]
                ordinal = True
                j += 1
                break
            elif w in ORD_TENS and last in ("", "hundred", "thousand", "and"):
                current += ORD_TENS[w]
                ordinal = True
                j += 1
                break
            elif w == "hundred" and last in ("unit", "tens_unit", "tens"):
                current = (current or 1) * 100
                last = "hundred"
            elif w == "thousand" and last in ("unit", "tens", "tens_unit", "hundred"):
                total += (current or 1) * 1000
                current = 0
                last = "thousand"
            elif w == "and" and last in ("hundred", "thousand") and j + 1 < n and (
                    tokens[j + 1] in UNITS or tokens[j + 1] in TENS or tokens[j + 1] in ORD_UNITS
                    or tokens[j + 1] in ORD_TENS):
                last = "and"
            else:
                break
            j += 1
        value = total + current
        if j == i:                                    # nothing taken: keep the word
            out.append(tokens[i])
            i += 1
            continue
        if tokens[j - 1] == "and":                    # never end on "and"
            j -= 1
        out.append(_ordinal(value) if ordinal else str(value))
        i = j
    return out


def _decimals(tokens: list[str]) -> list[str]:
    """3 point 2 -> 3.2 (and 3.2 point 1 -> 3.2.1); 4 and a half -> 4.5;
    4.5 thousand -> 4500; runs of three or more single digits -> one code."""
    out: list[str] = []
    i = 0
    while i < len(tokens):
        w = tokens[i]
        if re.fullmatch(r"\d+(\.\d+)*", w):
            while i + 2 < len(tokens) and tokens[i + 1] == "point" and re.fullmatch(r"\d+", tokens[i + 2]):
                w = f"{w}.{tokens[i + 2]}"
                i += 2
            if i + 3 < len(tokens) and tokens[i + 1:i + 4] == ["and", "a", "half"]:
                w = str(float(w) + 0.5) if "." not in w or w.count(".") == 1 else w
                i += 3
            if i + 1 < len(tokens) and tokens[i + 1] == "thousand" and re.fullmatch(r"\d+(\.\d+)?", w):
                v = float(w) * 1000
                w = str(int(v)) if v == int(v) else str(v)
                i += 1
            if w.endswith(".0"):
                w = w[:-2]
        out.append(w)
        i += 1
    # a code read digit by digit: "8 3 1 5" -> "8315"
    joined: list[str] = []
    run: list[str] = []
    for w in out + [""]:
        if re.fullmatch(r"\d", w):
            run.append(w)
            continue
        if len(run) >= 3:
            joined.append("".join(run))
        else:
            joined.extend(run)
        run = []
        if w:
            joined.append(w)
    return joined


def _spelling(w: str) -> str:
    w = US_UK.get(w, w)
    if w not in _ISE_KEEP:
        m = re.fullmatch(r"(\w{2,})iz(e|es|ed|ing|ation|ations|er|ers)", w)
        if m:
            w = f"{m.group(1)}is{m.group(2)}"
    return w


def normalise(text: str) -> list[str]:
    """The words of `text`, normalised for a fair comparison."""
    if not text:
        return []
    tokens = _pre(text).split()
    tokens = [t for t in tokens if t not in FILLERS]
    tokens = _numbers(tokens)
    tokens = _decimals(tokens)
    tokens = [_spelling(t) for t in tokens]
    s = " " + " ".join(tokens) + " "
    s = re.sub(r" half past (\d{1,2}) ", r" \1.30 ", s)               # half past two is 2.30
    s = re.sub(r" (\d{1,2}) oclock ", r" \1 ", s)
    for a, b in JOINS:
        s = s.replace(f" {a} ", f" {b} ")
    s = s.replace(" all right ", " allright ")
    return [t for t in s.split() if t not in FILLERS]


def align(ref: list[str], hyp: list[str]) -> list[tuple]:
    """[(ref index or None, hyp index or None, "ok"|"sub"|"del"|"ins")], a
    minimum-edit alignment (substitutions preferred over a deletion plus an
    insertion)."""
    n, m = len(ref), len(hyp)
    if n == 0:
        return [(None, j, "ins") for j in range(m)]
    if m == 0:
        return [(i, None, "del") for i in range(n)]
    ids: dict[str, int] = {}
    r = np.array([ids.setdefault(t, len(ids)) for t in ref], dtype=np.int64)
    h = np.array([ids.setdefault(t, len(ids)) for t in hyp], dtype=np.int64)
    D = np.zeros((n + 1, m + 1), dtype=np.int32)
    D[0] = np.arange(m + 1)
    ar = np.arange(m + 1, dtype=np.int32)
    tmp = np.empty(m + 1, dtype=np.int32)
    for i in range(1, n + 1):
        cost = (h != r[i - 1]).astype(np.int32)
        tmp[0] = i
        np.minimum(D[i - 1, 1:] + 1, D[i - 1, :-1] + cost, out=tmp[1:])
        D[i] = np.minimum.accumulate(tmp - ar) + ar
    ops = []
    i, j = n, m
    while i > 0 or j > 0:
        if i > 0 and j > 0 and D[i, j] == D[i - 1, j - 1] + (0 if r[i - 1] == h[j - 1] else 1):
            ops.append((i - 1, j - 1, "ok" if r[i - 1] == h[j - 1] else "sub"))
            i, j = i - 1, j - 1
        elif i > 0 and D[i, j] == D[i - 1, j] + 1:
            ops.append((i - 1, None, "del"))
            i -= 1
        else:
            ops.append((None, j - 1, "ins"))
            j -= 1
    return ops[::-1]


def wer_counts(ref: list[str], hyp: list[str]) -> dict:
    ops = align(ref, hyp)
    c = {"ref": len(ref), "hyp": len(hyp), "sub": 0, "del": 0, "ins": 0, "ok": 0}
    for _, _, op in ops:
        c[op] += 1
    return c


def wer(ref_text: str, hyp_text: str) -> float:
    ref, hyp = normalise(ref_text), normalise(hyp_text)
    c = wer_counts(ref, hyp)
    return (c["sub"] + c["del"] + c["ins"]) / max(1, c["ref"])


# ── punctuation (dictation) ─────────────────────────────────────────────────

_PUNCT_WORD = re.compile(r"([A-Za-z][A-Za-z']*)([.,?!;:]?)")


def punct_units(text: str) -> list[tuple[str, str]]:
    """[(lower-case word, the mark right after it or "")], digits left out."""
    return [(m.group(1).lower().replace("'", ""), m.group(2)) for m in _PUNCT_WORD.finditer(fold(text))]


def punctuation(ref_text: str, hyp_text: str) -> dict:
    """Marks after the words both sides share: sentence ends (. ? !), commas
    and question marks, counted for precision and recall."""
    import difflib
    ref, hyp = punct_units(ref_text), punct_units(hyp_text)
    sm = difflib.SequenceMatcher(a=[w for w, _ in ref], b=[w for w, _ in hyp], autojunk=False)
    c = {k: 0 for k in ("end_ref", "end_hyp", "end_both", "comma_ref", "comma_hyp", "comma_both",
                        "q_ref", "q_hyp", "q_both", "pairs")}
    for a, b, size in sm.get_matching_blocks():
        for k in range(size):
            rp, hp = ref[a + k][1], hyp[b + k][1]
            c["pairs"] += 1
            re_, he = rp != "" and rp in ".?!", hp != "" and hp in ".?!"
            c["end_ref"] += re_
            c["end_hyp"] += he
            c["end_both"] += re_ and he
            c["comma_ref"] += rp == ","
            c["comma_hyp"] += hp == ","
            c["comma_both"] += rp == "," and hp == ","
            c["q_ref"] += rp == "?"
            c["q_hyp"] += hp == "?"
            c["q_both"] += rp == "?" and hp == "?"
    return c
