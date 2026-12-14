"""Paragraphs for a long dictation tidied by the model on this computer.

The clean-up prompt (prompts/normal.txt) asks for paragraphs at topic shifts,
but a small model on this computer (src/local_llm.py) can still return a
two-minute thought as one block of 300 words (the prompt used to say "default
to one paragraph" and the small model obeyed it to the letter). This is the
backstop: it puts the breaks in, in code, after the model has answered and its answer has
passed the guards (src/style_openai.py _style_local). Nothing but whitespace
between two sentences changes: no word is added, moved or removed.

Only prose is touched. A block that is already a list, a greeting or a
sign-off, or that already has a line break in it, is left as the model wrote
it, and so is any answer shorter than ``MIN_WORDS``.
"""
from __future__ import annotations

import re

# A block shorter than this is one thought on any reading.
MIN_WORDS = 85
# A paragraph is closed once it has this many words and the next sentence
# opens a new subject (a marker below), or once it is this long whatever the
# next sentence opens with.
SOFT_WORDS = 40
HARD_WORDS = 85
# A paragraph is never left with fewer words than this, or fewer sentences
# than two: that is the one-sentence-per-paragraph failure the prompt forbids.
MIN_PARAGRAPH_WORDS = 25
MIN_PARAGRAPH_SENTENCES = 2

# Sentence openings that really do turn to a new subject. "So", "And", "But",
# "Then", "Yeah" and "Okay" are not here: they are only how people speak.
_TURNS = re.compile(
    r"^(?:anyway|anyhow|moving on|on another note|on a different note|separately|"
    r"meanwhile|finally|lastly|last thing|one more thing|the other thing|another thing|"
    r"by the way|as for|in terms of|next up|next,|secondly|thirdly|second,|third,|"
    r"in other news|switching gears|to wrap up|to sum up|in summary|in conclusion)\b",
    re.IGNORECASE)

# Words that end in a full stop without ending a sentence.
_ABBREVIATIONS = frozenset(
    "mr mrs ms dr prof sr jr st vs etc eg ie e.g i.e no nos fig approx inc ltd co "
    "jan feb mar apr jun jul aug sep sept oct nov dec".split())

_SENTENCE_END = re.compile(r"(?<=[.!?…])[\"'”’)\]]*\s+(?=[\"'“‘(\[]*[A-Z0-9])")
_LIST_LINE = re.compile(r"^\s*(?:[-*•]\s|\d{1,2}[.)]\s)")


def _sentences(block: str) -> list:
    """The block cut after each full stop, question mark or exclamation mark
    that really ends a sentence (not "Dr.", "e.g." or "3.5")."""
    pieces, start = [], 0
    for m in _SENTENCE_END.finditer(block):
        head = block[start:m.start() + 1].rstrip()
        last = re.findall(r"[\w.]+", head)[-1:] or [""]
        word = last[0].rstrip(".").lower()
        if block[m.start()] == "." and (word in _ABBREVIATIONS or len(word) == 1):
            continue
        pieces.append(block[start:m.end()].strip())
        start = m.end()
    tail = block[start:].strip()
    if tail:
        pieces.append(tail)
    return pieces


def _words(text: str) -> int:
    return len(text.split())


def _split_block(block: str) -> str:
    sentences = _sentences(block)
    if len(sentences) < 2 * MIN_PARAGRAPH_SENTENCES:
        return block
    counts = [_words(s) for s in sentences]
    groups, cur, cur_words = [], [], 0
    for i, (sentence, n) in enumerate(zip(sentences, counts)):
        left = sum(counts[i:])
        if cur:
            turn = bool(_TURNS.match(sentence))
            long_enough = cur_words >= HARD_WORDS or (cur_words >= SOFT_WORDS and turn)
            # A hard break is taken at the sentence that would carry the
            # paragraph past the limit, never inside a sentence.
            over = cur_words + n > HARD_WORDS + SOFT_WORDS // 2 and cur_words >= SOFT_WORDS
            if (long_enough or over) and left >= MIN_PARAGRAPH_WORDS \
                    and len(cur) >= MIN_PARAGRAPH_SENTENCES:
                groups.append(cur)
                cur, cur_words = [], 0
        cur.append(sentence)
        cur_words += n
    groups.append(cur)
    # A last paragraph that is too small rejoins the one before it.
    if len(groups) > 1 and (len(groups[-1]) < MIN_PARAGRAPH_SENTENCES
                            or sum(_words(s) for s in groups[-1]) < MIN_PARAGRAPH_WORDS):
        groups[-2].extend(groups.pop())
    return "\n\n".join(" ".join(g) for g in groups)


def paragraphise(text: str) -> str:
    """``text`` with blank lines between the paragraphs of a long run of prose.
    Anything it is unsure of comes back exactly as it went in. Never raises."""
    try:
        if not isinstance(text, str) or _words(text) < MIN_WORDS:
            return text
        blocks = re.split(r"(\n{2,})", text)
        out = []
        for block in blocks:
            if (block.strip() and "\n" not in block.strip() and _words(block) >= MIN_WORDS
                    and not _LIST_LINE.match(block)):
                out.append(_split_block(block))
            else:
                out.append(block)
        return "".join(out)
    except Exception:           # noqa: BLE001 - the model's own answer stands
        return text
