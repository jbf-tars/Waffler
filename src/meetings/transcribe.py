"""Speech to text for one chunk of audio.

Waffler's one setting decides how (`transcription_mode` in settings.json,
src/local_stt.py): "local" runs the model on this computer, the same one
dictation uses, with no key and no network; otherwise Groq `whisper-large-v3`
first (the pipeline Waffler uses: FLAC upload, verbose segments), OpenAI as the
fallback. And when Waffler Plus is the chosen way and the account has it
(src/account.py), the account service does it, with no key and no model here:
it takes a meeting in parts of PLUS_PART_S, so the recorder hands those over
instead of chunks (`part_seconds`). When the service fails on its own side
(SERVICE_FAULTS) a meeting goes the way it would have without Plus, as a
dictation does, and with nothing else to use its audio waits, to try again
(PLUS_DOWN). The end-of-audio rule is Waffler's: Whisper
invents "Thank you." and channel outros over silence, so a segment that is
only a thanks, a sign-off or an outro is dropped when the audio under it has
no voice or the model itself says nothing was said. Real thanks, said aloud,
stay. Any other line, in any language, goes when the audio shows nobody said
it (`invented`): no voice under it, far more letters than the voice under it
could carry, or one phrase over and over. Whisper writes such lines over
silence, often in another language, and the Waffler Plus answer carries no
confidence numbers to catch them by.
"""
from __future__ import annotations

import contextlib
import contextvars
import re
import time
import zlib

import numpy as np

from . import keys, route as _route, vocab as _vocab
# window_rms is not used in this file: dictation reaches it through this
# module (src/transcribe_whisper.py, m.window_rms). Do not remove it.
from .audioproc import RATE, can_judge, to_flac, voiced_between, voiced_mask, window_rms  # noqa: F401

try:
    import languages            # the app's own copy: src/ is on its path
    import local_stt
    from log_util import log as _log
except ImportError:
    from src import languages, local_stt
    from src.log_util import log as _log

MIN_VOICED_S = 0.3              # less voice than this in a chunk: not uploaded
_NO_SPEECH_PROB = 0.5
_SEGMENT_MIN_VOICED_S = 0.15
# A line's times can be a little off: its voice is looked for this far either
# side, so a short "Yes." placed late is not taken for silence.
_EDGE_S = 0.3
# More letters than this for each second of voice under a line: no one said
# it. A clear synthetic voice measured 10 to 16 (the voice meter counts only
# the loud 30 ms windows, so pauses between words make the figure higher than
# a speaking rate); very fast speech is roughly 20 to 25 letters a second (an
# estimate); a 24-letter line written over a 0.3 s click is 80. Lines of 20
# letters or fewer are left alone: a short answer under a short voice is normal.
_MAX_LETTERS_PER_VOICED_S = 60.0
_MIN_LETTERS_TO_JUDGE = 20
# Whisper's own bar for a decode that went round in a loop: the text squeezes
# to less than 1/2.4 of its size (openai-whisper compression_ratio_threshold).
_LOOP_RATIO = 2.4
# An answer with no words for audio in which someone clearly speaks is not
# taken at its word: Whisper sometimes answers a chunk with nothing, or with
# one phrase looping that clean_segments rightly throws away, and what was
# said in that chunk was then missing with nothing to say so. "Clearly
# speaks" is at least this much of the audio sounding like a voice
# (speech_seconds): a few words. Such a chunk is tried again once, another
# way when there is one; still nothing, and it is treated as a chunk the
# service refused (kind "empty"): it waits, is tried again by itself, and is
# set aside with a line saying which stretch couldn't be transcribed.
EMPTY_SPEECH_S = 1.5
# When both tries answer only a sign-off ("Thank you.") for the whole of it,
# this much voice before the meeting says that something is missing: less is
# someone in the next room, and two answers that nobody said anything to write.
SIGNOFF_SPEECH_S = 5.0
# With Waffler Plus many chunks go as one part, and one of them can come back
# with no words among others that have them. It is asked for again by itself
# from this much voice on. Measured on real meetings, 23 Dec 2026: pieces that
# held nothing had up to 3.4 s of it, the clearest ones lost had 4.4 s and more.
BLANK_PIECE_S = 4.0
EMPTY_ANSWER = ("Part of this meeting came back with no words, although someone was speaking. "
                "Waffler tries it again by itself.")
# A voice repeats itself 80 to 400 times a second for a syllable at a time;
# typing, taps and rustling do not (audioproc._has_pitch, the same bars).
_PITCH_LAGS = np.arange(max(1, RATE // 400), RATE // 80 + 1)
_PITCH_STRENGTH = 0.4
_PITCH_RUN = 3
# What a model writes for a sound that is not words: an answer of only these
# says nobody spoke, and is taken at its word.
_SOUNDS = frozenset({"music", "applause", "laughter", "laughing", "laughs", "silence", "blank audio",
                     "blank_audio", "noise", "background noise", "inaudible", "no speech", "static"})

GROQ_BASE_URL = "https://api.groq.com/openai/v1"

# Waffler Plus holds a request open while it works and stops at ten minutes,
# so a meeting goes up in parts of twelve minutes of its own clock (the
# service's reference asks for 10 to 15), each one request.
PLUS_PART_S = 720.0

_OUTRO_CREDIT_RE = re.compile(
    r"^(?:closed\s+)?(?:subtitles|captions?|captioned|captioning|transcription|transcribed"
    r"|translated|translation)\s+(?:by|provided\s+by)\s+.+$", re.IGNORECASE)
_OUTRO_SENTENCE_RE = re.compile(r"""^(?:
      (?:(?:okay|ok|so|and|well|alright|all\s+right)\s+)?(?:thank\s+you|thanks)(?:\s+\S+){0,4}
    | (?:bye(?:[\s-]+bye)?|good\s*bye|bye\s+now)(?:\s+(?:everyone|everybody|all|guys))?
    | see\s+you(?:\s+(?:next\s+time|later|soon|tomorrow|around|in\s+the\s+next\s+(?:one|video)))?
    | take\s+care
    | have\s+a\s+(?:good|nice|great|lovely)\s+(?:day|one|night|evening|weekend)
    | (?:please\s+|don'?t\s+forget\s+to\s+|remember\s+to\s+)?(?:like\s+and\s+)?subscribe
      (?:\s+to\s+(?:my|the|our)\s+channel)?
    | (?:please\s+)?(?:hit|smash)\s+(?:the|that)\s+like\s+button
    | you
    | \[?(?:music|applause|laughter|silence|blank_audio)\]?
)$""", re.IGNORECASE | re.VERBOSE)


def is_outro(text) -> bool:
    """Only a thanks, a sign-off or a known outro (up to three of them)?"""
    if not isinstance(text, str):
        return False
    t = " ".join(text.replace("’", "'").split())
    if not t or len(t.split()) > 12:
        return False
    if _OUTRO_CREDIT_RE.match(t.rstrip(".!?")):
        return True
    parts = [re.sub(r"\s*,\s*", " ", p).strip(" ,;:-") for p in re.split(r"[.!?]+", t)]
    parts = [p for p in parts if p]
    return bool(parts) and len(parts) <= 3 and all(_OUTRO_SENTENCE_RE.match(p) for p in parts)


# A sign-off as a line this long was not said: it takes a second or two.
# Whisper writes one "Thank you." over a whole stretch of room noise or far
# voices, and there is enough sound under it to pass for speech: 47 such lines
# in one real meeting of three hours (18 Dec 2026). Of 319 lines that were
# only a sign-off, 125 lasted under 6 s and 190 over 9 s, hardly any between.
_SIGNOFF_LASTS_S = 8.0
_SIGNOFF_WORDS = 4             # more words than this: judged on the sound under them


def _stretched_signoff(text: str, seconds: float, voiced: float) -> bool:
    """Is this one sign-off written over a stretch far too long for it?
    `voiced`: the seconds of sound under the line. A longer one ("Okay, thank
    you everyone, see you tomorrow. Bye.") stays when the sound could be it."""
    if seconds < _SIGNOFF_LASTS_S or not is_outro(text):
        return False
    if len(text.split()) <= _SIGNOFF_WORDS:
        return True
    return sum(ch.isalpha() for ch in text) < _MIN_LETTERS_PER_VOICED_S * voiced


def _get(obj, name, default=None):
    return obj.get(name, default) if isinstance(obj, dict) else getattr(obj, name, default)


def speech_seconds(audio: np.ndarray) -> float:
    """Seconds of `audio` that sound like someone speaking: loud above the
    audio's own floor (the voice meter, voiced_mask) and pitched as a voice
    is, in runs of a syllable or more (the pitch test audioproc makes before
    it lifts a quiet take). Typing, taps, rustling and knocks are loud but
    not pitched, and count as nothing. Never raises (0.0 when it cannot tell)."""
    try:
        audio = np.asarray(audio, dtype=np.float32)
        mask = voiced_mask(audio)
        w = int(RATE * 0.03)
        span = 2 * w
        idx = np.flatnonzero(mask)
        idx = idx[idx * w + span <= len(audio)]
        if not len(idx):
            return 0.0
        pitched = np.zeros(len(mask), dtype=bool)
        lags = _PITCH_LAGS
        for batch in np.array_split(idx, len(idx) // 512 + 1):
            if not len(batch):
                continue
            frames = np.stack([audio[i * w:i * w + span] for i in batch]).astype(np.float64)
            frames -= frames.mean(axis=1, keepdims=True)
            c = np.cumsum(frames * frames, axis=1)
            f = np.fft.rfft(frames, 2 * span, axis=1)
            ac = np.fft.irfft(f * np.conj(f), axis=1)[:, lags]
            energy = np.maximum(c[:, span - 1 - lags] * (c[:, -1:] - c[:, lags - 1]), 1e-30)
            pitched[batch] = (ac / np.sqrt(energy)).max(axis=1) > _PITCH_STRENGTH
        # Only runs of _PITCH_RUN windows or more: a knock repeats for an instant.
        edges = np.diff(np.concatenate([[0], pitched.astype(np.int8), [0]]))
        starts, ends = np.flatnonzero(edges == 1), np.flatnonzero(edges == -1)
        runs = ends - starts
        return float(runs[runs >= _PITCH_RUN].sum()) * 0.03
    except Exception:  # noqa: BLE001
        return 0.0


def _only_sounds(raw) -> bool:
    """Is a model's answer only a sound, not words ("[Music]", "(applause)",
    music notes)? Then it says nobody spoke, and is taken at its word."""
    texts = [str(_get(s, "text", "") or "").strip() for s in raw or []]
    texts = [t for t in texts if t]
    if not texts:
        return False
    for t in texts:
        if t.strip("♪♫ .,") == "" and any(ch in t for ch in "♪♫"):
            continue
        words = re.sub(r"[\[\]\(\)\*.,!?:;\-]+", " ", t).strip().lower()
        if words not in _SOUNDS:
            return False
    return True


def _heard_nothing(raw, segs, audio: np.ndarray) -> bool:
    """An answer with no words (none left once the made-up ones are thrown
    away) for audio in which someone clearly speaks? An answer that is only
    a sound ([Music]) is not one: the model says nobody spoke."""
    if segs or _only_sounds(raw):
        return False
    return speech_seconds(audio) >= EMPTY_SPEECH_S


def blank_pieces(segs: list[dict], audio: np.ndarray, spans: list[tuple[float, float, float]]) -> list[int]:
    """Which of the stretches packed in `audio` (`spans`: recorder._packed)
    came back with no words of their own although someone clearly speaks in
    them: no line of `segs` has its middle there, and what no line covers has
    BLANK_PIECE_S of voice. (The service cuts elsewhere, so a neighbour's
    line may run a few seconds in.) None when the audio is one stretch:
    _heard_nothing has judged that already."""
    out: list[int] = []
    if len(spans) < 2:
        return out
    for i, (at, _, length) in enumerate(spans):
        if any(at <= (s["start_s"] + s["end_s"]) / 2 < at + length for s in segs):
            continue
        piece = audio[int(at * RATE):int((at + length) * RATE)].copy()
        for s in segs:                         # silence where a line already is
            piece[max(0, int((s["start_s"] - at) * RATE)):max(0, int((s["end_s"] - at) * RATE))] = 0
        if speech_seconds(piece) >= BLANK_PIECE_S:
            out.append(i)
    return out


def _no_words_twice(raw, audio: np.ndarray) -> list[dict]:
    """What two answers with no words for speech come to: nothing said when
    the second (`raw`) is only a sign-off and there is little voice, else
    kind "empty" is raised and the meeting says a part is missing."""
    texts = [str(_get(s, "text", "") or "").strip() for s in raw or []]
    texts = [t for t in texts if t]
    if texts and all(is_outro(t) for t in texts) and speech_seconds(audio) < SIGNOFF_SPEECH_S:
        return []
    raise TranscribeError(EMPTY_ANSWER, "empty")


def _loop_ratio(text: str) -> float:
    """How far the text squeezes: about 1 for what people say, well over 2.4
    for one phrase repeated over and over (Whisper's compression ratio)."""
    raw = text.encode("utf-8")
    return len(raw) / len(zlib.compress(raw)) if raw else 0.0


def invented(text: str, voiced_near: float, check_loop: bool = True) -> bool:
    """Was this line written with nobody speaking? Judged on the audio under it,
    so it holds in any language and for every engine, including the Waffler
    Plus answer, which carries no confidence numbers. `voiced_near` is the
    seconds of voice under the line, _EDGE_S either side included.

    - No voice under it: the model wrote it over silence.
    - Far more letters than that voice could carry: over a cough or a click.
    - One phrase over and over: the model went round in a loop (`check_loop`
      False leaves this one out: a long dictation is many windows of text, and
      long real speech squeezes further than one window's does)."""
    if voiced_near < _SEGMENT_MIN_VOICED_S:
        return True
    letters = sum(ch.isalpha() for ch in text)
    if letters > _MIN_LETTERS_TO_JUDGE and letters / voiced_near > _MAX_LETTERS_PER_VOICED_S:
        return True
    return check_loop and _loop_ratio(text) > _LOOP_RATIO


# A sign-off the model writes at the start or the end of a line that has real
# words beside it ("Thank you for watching So that the ... stuff I need to
# sort out"). Only phrases nobody says in a meeting; the short ones that open
# or close real sentences ("Thank you.", "Bye.", "you", "Okay") are NOT here:
# those are judged on the audio under a whole line (is_outro, invented).
_SIGNOFF = (
    r"(?:(?:okay|ok|so|and|well|alright)[\s,]+)?(?:thank\s+you|thanks)(?:\s+(?:so|very)\s+much)?"
    r"\s+for\s+(?:watching|listening|viewing)(?:\s+(?:this\s+video|everyone|everybody|guys|all))?"
    r"|(?:please\s+|don'?t\s+forget\s+to\s+|remember\s+to\s+)?like\s+and\s+subscribe"
    r"(?:\s+to\s+(?:my|the|our)\s+channel)?"
    r"|(?:please\s+)?(?:hit|smash)\s+(?:the|that)\s+like\s+button"
    r"|see\s+you\s+in\s+the\s+next\s+(?:one|video)")
_SIGNOFF_AT_START = re.compile(r"^\s*(?:" + _SIGNOFF + r")(?P<gap>\s*[.!?,;:\-]+\s*|\s+)(?=\S)", re.IGNORECASE)
_SIGNOFF_AT_END = re.compile(r"(?P<lead>^|[.!?,;]\s*|\s)(?P<phrase>(?:" + _SIGNOFF + r"))[\s.!?]*$", re.IGNORECASE)
# With no punctuation after it, a sign-off is a join (two segments run
# together) only when a sentence begins straight after: one of these,
# capitalised. "Thanks for watching Sam's kids" is a sentence, not a join.
_SENTENCE_STARTERS = frozenset(
    "so and but the i i'm i'll i've it it's that that's this there we we're we'll "
    "you your they he she okay ok now well yeah yes no right alright anyway um uh "
    "let's let what why how when if then also just my our in on at for to".split())


def strip_signoffs(text: str) -> str:
    """`text` without a made-up sign-off at its start or its end, when real
    words are beside it. A line that is only a sign-off is left as it is (the
    audio rule decides it: is_outro / invented). At the start it goes when
    punctuation follows it or a new sentence begins straight after; at the
    end when it follows punctuation or is capitalised after a lower-case
    word (a join). Never raises, never returns less than the input unless it
    stripped one of the phrases above."""
    if not isinstance(text, str):
        return text
    out = " ".join(text.split())
    while True:
        m = _SIGNOFF_AT_START.match(out)
        if not m:
            break
        rest = out[m.end():]
        first = re.match(r"[\w']+", rest)
        punct = bool(re.search(r"[.!?,;:\-]", m.group("gap")))
        if not first or not any(ch.isalpha() for ch in rest):
            break
        if not punct and not (first.group(0)[0].isupper() and first.group(0).lower() in _SENTENCE_STARTERS):
            break
        out = rest[:1].upper() + rest[1:]
    while True:
        m = _SIGNOFF_AT_END.search(out)
        if not m:
            break
        head = out[:m.start("phrase")].rstrip()
        if not any(ch.isalpha() for ch in head):
            break
        joined = m.group("lead") and not re.search(r"[.!?,;]", m.group("lead")) and m.group("lead").strip() == ""
        if joined and not m.group("phrase")[0].isupper():
            break
        if joined and head[-1] in ".!?,;":
            joined = False
        out = head.rstrip(",;: ").rstrip()
    only = re.sub(r"\s*,\s*", " ", re.sub(r"[.!?]+", " ", out)).split()
    if not only or re.fullmatch(r"(?:\s*(?:" + _SIGNOFF + r")\s*)+", " ".join(only), re.IGNORECASE):
        return text                  # nothing but sign-offs: the audio rule decides, as before
    return out


def clean_segments(raw_segments, audio: np.ndarray) -> list[dict]:
    """Model segments → [{start_s, end_s, text}], hallucinations removed.
    A line dropped only for having no voice under its time (the model dated
    it wrong) is moved onto voice no kept line covers, when it fits there
    (_moved_onto_voice): a real line, not an invented one.

    In a loud, steady room (`can_judge`) no line goes for want of voice under
    it: only the model's own doubt, a loop and a glued sign-off count."""
    mask = voiced_mask(audio)
    judges = can_judge(audio)
    out: list[dict] = []
    homeless: list[dict] = []                 # no voice under its time: perhaps only misdated
    repeats = 0
    for seg in raw_segments or []:
        text = " ".join(str(_get(seg, "text", "") or "").split())
        if not text:
            continue
        text = strip_signoffs(text)
        start = float(_get(seg, "start", 0.0) or 0.0)
        end = float(_get(seg, "end", start) or start)
        no_speech = float(_get(seg, "no_speech_prob", 0.0) or 0.0)
        voiced = voiced_between(mask, start, end)
        logprob = float(_get(seg, "avg_logprob", 0.0) or 0.0)
        # Whisper's own measures of a guess: very unsure of the words, or
        # fairly unsure and it thinks nobody spoke (its standard thresholds).
        if logprob < -1.0 or (no_speech > 0.6 and logprob < -0.5):
            continue
        if is_outro(text) and ((judges and voiced < _SEGMENT_MIN_VOICED_S) or no_speech > _NO_SPEECH_PROB):
            continue
        if judges and _stretched_signoff(text, end - start, voiced):
            continue
        near = voiced_between(mask, start - _EDGE_S, end + _EDGE_S)
        # Dated from the start of the audio, with no voice there: perhaps the
        # model's way with a line said after a silence (_moved_onto_voice).
        misdated = judges and start <= _MISDATED_FROM_S and near < _SEGMENT_MIN_VOICED_S and not is_outro(text) \
            and _loop_ratio(text) <= _LOOP_RATIO
        if voiced < _SEGMENT_MIN_VOICED_S and no_speech > 0.8:
            if misdated:
                homeless.append({"start_s": start, "text": text, "logprob": logprob})
            continue
        if (invented(text, near) if judges else _loop_ratio(text) > _LOOP_RATIO):
            if misdated:
                homeless.append({"start_s": start, "text": text, "logprob": logprob})
            continue
        # A model stuck in a loop repeats one line; keep the first two.
        if out and out[-1]["text"].casefold() == text.casefold():
            repeats += 1
            if repeats >= 2:
                continue
        else:
            repeats = 0
        out.append({"start_s": start, "end_s": max(end, start), "text": text, "logprob": logprob})
    if homeless:
        out = _moved_onto_voice(out, homeless, mask)
    return out


# A line the model dates from the start of its audio (within this) with no
# voice under it may be a line said after a silence, misdated.
_MISDATED_FROM_S = 1.0
# Fewer letters than this for each second of voice: the line cannot be what
# was said there (a sign-off the model invented, put on someone's speech).
_MIN_LETTERS_PER_VOICED_S = 4.0


def _moved_onto_voice(kept: list[dict], homeless: list[dict], mask: np.ndarray) -> list[dict]:
    """Lines dated from the start of the audio and dropped only for having
    no voice under their time, each moved onto the first stretch of voice
    that no kept line covers (0.3 s either side), before every kept line,
    whose length fits its letters (not too many, not too few); a line with
    nowhere to go stays dropped. The model dates a line said after a silence
    from the start of its audio ("0.0 to 7.0 s") although the words come
    later: the words are real, only their time was wrong. A line invented
    over silence has no such stretch to go to: a real line already covers
    the voice, or its letters do not fit it."""
    w = 0.03
    covered = np.zeros(len(mask), dtype=bool)
    for s in kept:
        covered[max(0, int((s["start_s"] - 0.3) / w)):int(np.ceil((s["end_s"] + 0.3) / w))] = True
    idx = np.flatnonzero(mask & ~covered)
    runs: list[list[int]] = []
    for i in idx:
        if runs and (i - runs[-1][1]) * w <= 1.0:
            runs[-1][1] = i
        else:
            runs.append([i, i])
    texts = {s["text"] for s in kept}
    first = min((s["start_s"] for s in kept), default=float("inf"))
    out = list(kept)
    for line in homeless:
        if line["text"] in texts:
            continue
        letters = sum(ch.isalpha() for ch in line["text"])
        best = None
        for r in runs:
            voiced = float(mask[r[0]:r[1] + 1].sum()) * w
            if r[0] * w >= first or voiced < 0.3 or letters / voiced < _MIN_LETTERS_PER_VOICED_S \
                    or (letters > _MIN_LETTERS_TO_JUDGE and letters / voiced > _MAX_LETTERS_PER_VOICED_S):
                continue
            far = abs(r[0] * w - line["start_s"])
            if best is None or far < best[0]:
                best = (far, r)
        if best is None:
            continue
        runs.remove(best[1])
        texts.add(line["text"])
        out.append({"start_s": best[1][0] * w, "end_s": (best[1][1] + 1) * w, "text": line["text"],
                    "logprob": line["logprob"]})
    return sorted(out, key=lambda s: s["start_s"])


# Only the voiced part of a chunk goes to the model: its stretches of voice
# (the guard's own voice meter), each with PACK_PAD_S either side, at most
# PACK_JOIN_S of silence between two (with half a second the model ran two
# separate sentences together in lower case), and the model's times put back
# where the words were said (unpacked). Given a chunk with a long quiet
# stretch, the model dated a line after it from 0.0 s and the guard deleted a
# real line; given one nearly all silence, it went round in a loop.
PACK_GAP_S = 1.0          # stretches of voice closer than this are one
PACK_PAD_S = 0.3
PACK_JOIN_S = 1.0


# NO_HINT: the Vocabulary is not sent with a meeting's audio, by any way. As a
# Whisper prompt the word list makes it lose speech: measured 21 Dec 2026 on
# 36 chunks of real meetings with someone clearly speaking (whisper-1, 36
# words, scripts/check_missing_parts.py), 10 came back with no words with the
# list and 4 without it, 3,712 letters against 4,318, for one more Vocabulary
# word spelled right. Groq had shown the same (transcribe_whisper._transcribe_groq).
# And the second try sent the same list, so it lost the same words. Names are
# put right afterwards (_vocab.correct) and in the notes (_vocab.writer_note).


def _whole(audio: np.ndarray) -> tuple[np.ndarray, list]:
    """All of the audio, as _voiced_only answers: a second try is another
    request than the first, which came back with no words."""
    return audio, [(0.0, 0.0, len(audio) / RATE)]


def _voiced_only(audio: np.ndarray) -> tuple[np.ndarray, list]:
    """(the audio to send, spans [(where it is in what is sent, where it was
    said, its length)] in seconds, for unpacked). Audio with no voice, or
    with no silence worth taking out, goes as it is."""
    total = len(audio) / RATE
    whole = (audio, [(0.0, 0.0, total)])
    try:
        mask = voiced_mask(audio)
        idx = np.flatnonzero(mask)
        if not len(idx) or not can_judge(audio):     # a loud room: nothing is cut out
            return whole
        w = 0.03
        runs = [[idx[0], idx[0]]]
        for i in idx[1:]:
            if (i - runs[-1][1]) * w > PACK_GAP_S:
                runs.append([i, i])
            else:
                runs[-1][1] = i
        spans, pieces, at, prev = [], [], 0.0, None
        for a, b in runs:
            s0, s1 = max(0.0, a * w - PACK_PAD_S), min(total, (b + 1) * w + PACK_PAD_S)
            if prev is not None:
                s0 = max(s0, prev)
                gap = min(max(0.0, s0 - prev), PACK_JOIN_S)
                if gap:
                    pieces.append(np.zeros(int(round(gap * RATE)), dtype=np.float32))
                    at += gap
            piece = audio[int(round(s0 * RATE)):int(round(s1 * RATE))]
            spans.append((at, s0, len(piece) / RATE))
            pieces.append(piece)
            at += len(piece) / RATE
            prev = s1
        if at >= total - 0.05:
            return whole                           # nothing worth taking out
        return np.concatenate(pieces).astype(np.float32), spans
    except Exception:  # noqa: BLE001
        return whole


def unpacked(t: float, spans: list[tuple[float, float, float]], end: bool = False) -> float:
    """A time in packed audio, as the time it was said. A start belongs to the
    last stretch that began at or before it, an end to the last that began
    before it; a time in the silence between two is the edge of the one
    before it."""
    pick = spans[0]
    for sp in spans:
        if (sp[0] < t) if end else (sp[0] <= t):
            pick = sp
        else:
            break
    packed_at, said_at, length = pick
    return said_at + min(max(t - packed_at, 0.0), length)


# A line that starts this close to its stretch's last voice, or after it,
# and ends in a later stretch, begins where that later stretch does.
_AFTER_VOICE_S = 0.05


def _words_begin(s: float, e: float, spans: list) -> float | None:
    """Where a line of the voiced-only audio (_voiced_only) really begins,
    when its start is misplaced, else None. Whisper starts a line where the
    one before it ended: a reply said after a pause then starts after the
    last voice of the stretch before (in its PACK_PAD_S of room, or in the
    silence that stands for the pause), although its words are in the next
    stretch. Put back at the stretch before it, "Exactly." said after a 6 s
    pause was dated 6 s early, over the pause, and the speaker measure heard
    the room in it (a speaker of its own: the integration check, 8 Dec 2026).
    A stretch followed by another always has its full pad after its voice."""
    k = 0
    for i, sp in enumerate(spans):
        if sp[0] <= s:
            k = i
        else:
            break
    if k + 1 >= len(spans):
        return None
    packed_at, _, length = spans[k]
    voice_end = packed_at + length - PACK_PAD_S
    if s >= voice_end - _AFTER_VOICE_S and e > spans[k + 1][0]:
        return spans[k + 1][1]
    return None


def _times_back(raw, spans: list) -> list[dict]:
    """A model's segments for packed audio, with their times where the words
    were said; a line whose start fell after the last voice of a stretch, and
    whose words are in a later one, begins there (_words_begin)."""
    if len(spans) == 1 and spans[0][0] == 0.0 and spans[0][1] == 0.0:
        return list(raw or [])
    out = []
    for seg in raw or []:
        s, e = float(_get(seg, "start", 0.0) or 0.0), float(_get(seg, "end", 0.0) or 0.0)
        start = _words_begin(s, e, spans)
        if start is None:
            start = unpacked(s, spans)
        end = max(start, unpacked(e, spans, end=True))
        item = {"start": start, "end": end, "text": _get(seg, "text", "")}
        for key in ("avg_logprob", "no_speech_prob"):
            value = _get(seg, key)
            if value is not None:
                item[key] = value
        out.append(item)
    return out


# What a note says when audio came in (an imported file, say) and nothing can
# write it down yet: no key, no model on this computer, no Waffler Plus. The
# audio is kept. This is a state, not a failure: the Meetings page says it in
# its own calm words and Waffler's engine keeps the sentence for everything else.
SPEECH_NEEDS_SETUP = ("The audio is saved. Writing it down needs a speech key, the free model "
                      "or Waffler Plus.")


class TranscribeError(Exception):
    """`kind` is 'no_key', 'no_local', 'auth', 'rate', 'network', 'server', 'plus', 'plus_down',
    'empty' (no words for audio in which someone clearly speaks, EMPTY_ANSWER) or 'other'.
    `status`: the service's HTTP answer, when it gave one (400: it would not
    take this audio)."""

    def __init__(self, message: str, kind: str = "other", status: int | None = None):
        super().__init__(message)
        self.kind = kind
        self.status = status


def _classify(exc: Exception) -> str:
    status = getattr(exc, "status_code", None)
    name = type(exc).__name__.lower()
    if status in (401, 403) or "authentication" in name or "permission" in name:
        return "auth"
    if status == 429 or "ratelimit" in name:
        return "rate"
    if "connection" in name or "timeout" in name:
        return "network"
    if isinstance(status, int) and 500 <= status < 600:
        return "server"
    return "other"


def _call_openai_compatible(audio: np.ndarray, api_key: str, base_url: str | None, model: str,
                            language: str, prompt: str = "") -> list:
    from openai import OpenAI
    client = OpenAI(api_key=api_key, base_url=base_url, timeout=120.0, max_retries=1)
    kwargs = {"language": language} if language else {}
    if prompt:
        kwargs["prompt"] = prompt
    resp = client.audio.transcriptions.create(
        file=("chunk.flac", to_flac(audio), "audio/flac"), model=model,
        response_format="verbose_json", temperature=0.0, **kwargs)
    segments = _get(resp, "segments")
    if segments is None:
        text = _get(resp, "text", "") or ""
        return [{"start": 0.0, "end": len(audio) / RATE, "text": text}]
    return segments


def providers_available() -> list[str]:
    out = [p for p in ("groq", "openai") if keys.get_key(p)]
    if local_stt.is_available():
        out.append("local")
    return out


def _account():
    """src/account.py, the copy the app uses (one module, so one plan in memory)."""
    try:
        from src import account
    except ImportError:
        import account
    return account


def uses_plus() -> bool:
    """Is this for Waffler Plus? It is the chosen way and there to use: this
    computer is signed in to an account that has it (src/account.py
    plus_ready). Chosen but gone, the engine goes on as it would have before:
    the model on this computer, or a key. Never raises."""
    try:
        return bool(_account().plus_ready())
    except Exception:           # noqa: BLE001
        return False


# ── Waffler Plus failing on its own side ─────────────────────────────────────
#
# The account service's reasons (src/account.py) that are its own fault, not
# the person's: a 5xx (its provider key missing or refused, its server-wide
# spend ceiling, its queues full, a provider failing in passing, a part that
# ran out of time, its disk full) and "plus_burst", its hourly cap on Plus
# requests. On 26 Nov its provider key was refused and every meeting failed.
# A dictation then goes another way (src/transcribe_whisper.py); so does a
# meeting: the person's key, else the model on this computer. So it does when
# the month's allowance is used up (account.PLUS_USED_UP), because the price
# card says Waffler carries on; with nothing else here it says that sentence.
# The plan, a day's limit, signing out and no internet are not in this list:
# those keep the service's own sentence, and the audio waits as before.
SERVICE_FAULTS = frozenset({"busy", "transcribe_failed", "transcribe_timeout", "server_full",
                            "write_failed", "plus_burst"})
# After such a fault Plus rests this long for that job (written down, or
# written): what comes in between goes the other way at once instead of
# waiting on Plus first. Then it is tried again by itself. As for a dictation.
PLUS_REST_S = 300.0
_rest_until: dict[str, float] = {}
# What a meeting says when Plus failed on its side and there is nothing else
# to write it down with. The audio waits, and "Try again" is beside it.
PLUS_DOWN = "Waffler Plus isn't working right now. The recording is saved, so try again later."


def rest_plus(job: str) -> None:
    """Plus failed on its side for `job` ("transcribe" or "write"): rest it."""
    _rest_until[job] = time.monotonic() + PLUS_REST_S


def plus_resting(job: str) -> bool:
    return time.monotonic() < _rest_until.get(job, 0.0)


def _local_model_ready() -> bool:
    """Is the speech model on this computer downloaded, in a build that has
    the engine, whatever the setting says? Loads nothing. Never raises."""
    try:
        return bool(local_stt.is_available() and local_stt._is_ready(local_stt.selected_model()))
    except Exception:           # noqa: BLE001
        return False


def fallback_way(settings: dict | None = None) -> str:
    """What writes a meeting down when Waffler Plus cannot: "local" or
    "key", or "" when there is nothing. The way the setting says when that
    can work (the model on this computer, which then never becomes a cloud
    service; or a key); with no key, the model on this computer if it is
    downloaded. The same rule as a dictation's (_leave_plus). Never raises."""
    try:
        if uses_local(settings):
            return "local" if local_ready(settings) else ""
        if any(keys.get_key(p) for p in ("groq", "openai")):
            return "key"
    except Exception:           # noqa: BLE001
        return ""
    return "local" if _local_model_ready() else ""


def plus_for_now(settings: dict | None = None) -> bool:
    """Does Waffler Plus write this down? It is the chosen way and there to
    use, and not resting after a fault on its side with another way to go."""
    return uses_plus() and not (plus_resting("transcribe") and fallback_way(settings))


def part_seconds(settings: dict | None = None) -> float:
    """How much audio `transcribe` is handed at once. 0: chunk by chunk, as it
    is recorded. With Waffler Plus, PLUS_PART_S: the chunks wait on disk and
    go when the recording has ended, joined into parts (recorder.finish_waiting)."""
    return PLUS_PART_S if plus_for_now(settings) else 0.0


# The two sides of a call are the same minutes, sent one after the other:
# (the stretch's name, how long it lasted) while its sides are being written
# down (one_stretch), so that Waffler Plus counts them once. This thread's own.
_STRETCH: contextvars.ContextVar = contextvars.ContextVar("meeting_stretch", default=None)


@contextlib.contextmanager
def one_stretch(name: str, span_s: float):
    """What is sent to Waffler Plus in here is one stretch of a meeting, `span_s` long."""
    token = _STRETCH.set((name, span_s))
    try:
        yield
    finally:
        _STRETCH.reset(token)


def _transcribe_plus(audio: np.ndarray, language: str, can_fall_back: bool = False,
                     raw_out: list | None = None) -> list[dict]:
    """One part of a meeting, written down by the account service (POST
    /api/plus/transcribe). No key is read and no model here is asked. Too
    many in a minute: it waits as long as the service says, twice at most
    (so does the service's hourly cap when there is nothing else to use).
    A fault on the service's side (SERVICE_FAULTS) rests Plus and raises
    kind "plus_down" with PLUS_DOWN, for the caller to go another way; so
    does the month being used up, with the service's own sentence. Any
    other refusal is its one sentence (src/account.py), kind "plus", and is
    never retried with a key: the audio is kept, to try again."""
    acct = _account()
    flac = to_flac(audio)
    stretch = _STRETCH.get()
    side = {"same_time": stretch[0], "span_s": stretch[1]} if stretch else {}
    for attempt in range(3):
        answer = acct.transcribe(flac, language=language, **side)       # no Vocabulary: NO_HINT
        reason = answer.get("reason")
        waits = reason == "too_many" or (reason == "plus_burst" and not can_fall_back)
        if answer.get("ok") or not waits or attempt == 2:
            break
        time.sleep(min(max(float(answer.get("wait_s") or 20.0), 1.0), 60.0))
    if not answer.get("ok"):
        if answer.get("reason") in SERVICE_FAULTS:
            rest_plus("transcribe")
            raise TranscribeError(PLUS_DOWN, "plus_down")
        if answer.get("reason") in acct.PLUS_USED_UP:
            rest_plus("transcribe")
            raise TranscribeError(str(answer.get("error")), "plus_down")
        raise TranscribeError(str(answer.get("error") or acct.FAILED), "plus")
    # Whisper's no_speech_prob comes too, when the service sends it: the same
    # rules then judge a line as they do a provider's answer with a key.
    raw = [{"start": g["start_s"], "end": g["end_s"], "text": g["text"], "no_speech_prob": g.get("no_speech_prob")}
           for g in answer["segments"]]
    if raw_out is not None:
        raw_out.extend(raw)
    segs = clean_segments(raw, audio)
    _route.heard_by("plus")                     # where it went (route.py)
    return segs


def uses_local(settings: dict | None = None) -> bool:
    """Is this chunk for the model on this computer? Waffler's setting says so
    (`transcription_mode` "local"), or the engine's own `transcribe_provider`."""
    return (settings or {}).get("transcribe_provider") == "local" or local_stt.mode_is_local()


def local_ready(settings: dict | None = None) -> bool:
    """Can a meeting be written down on this computer now, with no key? Only
    when on-device is the way chosen and its model is downloaded, in a build
    that has the engine. Reads file sizes; loads nothing. Never raises."""
    try:
        return bool(uses_local(settings) and local_stt.is_available()
                    and local_stt._is_ready(local_stt.selected_model()))
    except Exception:           # noqa: BLE001
        return False


def _transcribe_local(audio: np.ndarray, settings: dict, language: str, backend,
                      raw_out: list | None = None, whole: bool = False) -> list[dict]:
    """On this machine only, with the model dictation uses (src/local_stt.py).
    A failure here is never retried in the cloud: the user chose on-device so
    that the audio stays on the device. The audio is kept, so the transcript
    can be made later (once the model is downloaded, say)."""
    if backend is not None:
        raw = backend(audio, "local", local_stt.selected_model(), language)
        if raw_out is not None:
            raw_out.extend(raw or [])
        segs = clean_segments(raw, audio)
        _route.heard_by("local")                # where it went (route.py)
        return segs
    try:
        # background: a dictation that arrives while a meeting is being
        # written down goes first. Only the voiced part goes (_voiced_only),
        # except on a second try (`whole`). No Vocabulary hint (NO_HINT).
        sent, spans = _whole(audio) if whole else _voiced_only(audio)
        raw = _times_back(local_stt.transcribe_segments(sent, language or None, background=True), spans)
    except local_stt.LocalSTTError as e:
        kind = "no_local" if e.kind in ("unavailable", "not_downloaded") else "other"
        raise TranscribeError(str(e), kind) from e
    except Exception as e:      # noqa: BLE001
        raise TranscribeError(
            f"On-device transcription failed ({type(e).__name__}). The audio is kept and "
            f"nothing was sent to a cloud service.", "other") from e
    if raw_out is not None:
        raw_out.extend(raw or [])
    segs = clean_segments(raw, audio)
    _route.heard_by("local")                    # where it went (route.py)
    return segs


def transcribe(audio: np.ndarray, settings: dict | None = None, backend=None,
               fall_back: bool = True, second: bool = False) -> list[dict]:
    """The chunk written down (_transcribe), with the Vocabulary's "sounds like"
    corrections applied to each line, as for a dictation (vocab.correct). The
    Vocabulary is read now, so a new transcription or a re-transcribe uses the
    list as it is today; lines already stored are never rewritten."""
    vocab = _vocab.words()
    return _vocab.correct(_transcribe(audio, settings, backend, fall_back, second=second), vocab)


def _transcribe(audio: np.ndarray, settings: dict | None, backend, fall_back: bool,
                providers: list | None = None, second: bool = False) -> list[dict]:
    """16 kHz mono float32 → [{start_s, end_s, text}] (times within the chunk).

    Returns [] without calling anyone when the chunk holds no voice.
    `second`: Waffler Plus has answered this audio with no words already, in
    a longer part (blank_pieces), so this is the second try: it goes the
    other way when there is one, else to Plus once, since each is paid for.
    With Waffler Plus the chosen way the account service does it (the audio
    is then a part of the meeting, up to PLUS_PART_S): no key, no model here.
    When it fails on its own side (SERVICE_FAULTS) this audio goes the way
    fallback_way says, or, with nothing there, TranscribeError kind
    "plus_down" says so (PLUS_DOWN) and the audio is kept. `fall_back` False
    raises "plus_down" even when there is a way: recorder.finish_waiting
    then sends the rest chunk by chunk, not a whole part at once.
    With Waffler's `transcription_mode` "local" (or `transcribe_provider`
    "local") the model on this computer does it (src/local_stt.py): no key, no
    network, and no fallback to the cloud.
    An answer with no words for audio in which someone clearly speaks
    (_heard_nothing) is asked once more, another way when there is one;
    still nothing raises TranscribeError kind "empty" (EMPTY_ANSWER), which
    the recorder treats as a chunk the service refused. On this computer
    only, the second try is this computer's model again, never the cloud.
    `backend(audio, provider, model, language)` replaces the network in
    tests; `providers`, the providers to ask in order (tests).
    """
    settings = settings or {}
    if len(audio) == 0 or (voiced_mask(audio).sum() * 0.03 < MIN_VOICED_S and can_judge(audio)):
        return []
    # The person's pick; "auto" (Detect automatically) sends none, on purpose;
    # unset or empty sends this computer's own language, never a guess.
    language = languages.resolve(settings.get("language")) or ""
    if uses_plus():
        way = fallback_way(settings)
        if not (plus_resting("transcribe") and way):
            try:
                if not (second and way):
                    raw: list = []
                    segs = _transcribe_plus(audio, language, can_fall_back=bool(way), raw_out=raw)
                    if not _heard_nothing(raw, segs, audio):
                        return segs
                    if second:
                        return _no_words_twice(raw, audio)
                _log("[meetings] Waffler Plus answered with no words for speech: asked once more")
                if way == "local":
                    return _no_words_again(audio, lambda r: _transcribe_local(
                        audio, settings, language, backend, raw_out=r, whole=True))
                if way == "key":
                    return _by_key(audio, settings, backend, language, providers, again=False)
                return _no_words_again(audio, lambda r: _transcribe_plus(
                    audio, language, can_fall_back=False, raw_out=r))
            except TranscribeError as e:
                way = fallback_way(settings)
                if e.kind != "plus_down" or not fall_back or not way:
                    raise
                _log(f"[meetings] Waffler Plus failed on its side or is used up: written down with "
                     f"{'the model on this computer' if way == 'local' else 'your key'}")
        if way == "local":
            return _local(audio, settings, language, backend)
    if uses_local(settings):
        return _local(audio, settings, language, backend)
    return _by_key(audio, settings, backend, language, providers)


def _no_words_again(audio: np.ndarray, ask) -> list[dict]:
    """The second try after an answer with no words for speech: `ask(raw)`
    (the raw answer goes in `raw`). Nothing again raises kind "empty"."""
    raw: list = []
    segs = ask(raw)
    return _no_words_twice(raw, audio) if _heard_nothing(raw, segs, audio) else segs


def _local(audio: np.ndarray, settings: dict, language: str, backend) -> list[dict]:
    """The model on this computer, and once more on it (all of the audio
    this time, silence included) when it answers speech with no words.
    Never the cloud."""
    raw: list = []
    segs = _transcribe_local(audio, settings, language, backend, raw_out=raw)
    if not _heard_nothing(raw, segs, audio):
        return segs
    _log("[meetings] the model on this computer answered speech with no words: asked once more")
    return _no_words_again(audio, lambda r: _transcribe_local(audio, settings, language, backend, raw_out=r, whole=True))


def _ask_provider(provider: str, audio: np.ndarray, settings: dict, backend, language: str, whole: bool = False):
    """One provider's raw answer, with its own tries: a rate limit waits and
    asks again (twice), a dropped connection once. Raises what it last met.
    `whole`: a second try, sent with its silences (_voiced_only is not used)."""
    model = (settings.get("transcribe_model") or "whisper-large-v3") if provider == "groq" else "whisper-1"
    for attempt in range(3):
        try:
            if backend is not None:
                return backend(audio, provider, model, language)
            sent, spans = _whole(audio) if whole else _voiced_only(audio)     # only the voiced part goes
            return _times_back(_call_openai_compatible(                       # no Vocabulary hint: NO_HINT
                sent, keys.get_key(provider), GROQ_BASE_URL if provider == "groq" else None, model, language), spans)
        except Exception as e:      # noqa: BLE001 - classified by the caller, never logged with a key
            kind = _classify(e)
            if kind == "rate" and attempt < 2:
                time.sleep(4 * (attempt + 1))
                continue
            if kind == "network" and attempt < 1:
                time.sleep(1.5)
                continue
            raise


def _failure(e: Exception | None) -> TranscribeError:
    kind = _classify(e) if e else "other"
    status = getattr(e, "status_code", None)
    return TranscribeError(_FAILURES.get(kind, f"Transcription failed ({type(e).__name__})."), kind,
                           status if isinstance(status, int) else None)


def _by_key(audio: np.ndarray, settings: dict, backend, language: str,
            providers: list | None = None, again: bool = True) -> list[dict]:
    """The person's key: their provider first, the other one if it fails.
    An answer with no words for speech goes to the other provider; with no
    other, to the model on this computer when it is downloaded, else to the
    same service once more. `again` False: no second try here (this already
    is the second try)."""
    preferred = settings.get("transcribe_provider") or "groq"
    order = list(providers) if providers else [preferred] + [p for p in ("groq", "openai") if p != preferred]
    if backend is None and not providers:
        order = [p for p in order if keys.get_key(p)]
        if not order:
            raise TranscribeError(NO_KEY, "no_key")
    last: Exception | None = None
    empty: list[str] = []                     # providers that answered speech with no words
    for provider in order:
        try:
            raw = _ask_provider(provider, audio, settings, backend, language)
        except Exception as e:  # noqa: BLE001
            last = e
            continue
        segs = clean_segments(raw, audio)
        # Where it went (route.py): this provider heard the audio, whether or
        # not its answer had words (Plus and the model here are named the same
        # way), so a chunk asked again another way names both.
        _route.heard_by(provider)
        if not _heard_nothing(raw, segs, audio):
            return segs
        empty.append(provider)
        nothing = raw
        if len(empty) >= 2 or not again:
            break
    if not empty:
        raise _failure(last)
    if len(empty) >= 2 or not again:
        return _no_words_twice(nothing, audio)
    _log("[meetings] an answer with no words for speech: asked once more")
    if _local_model_ready():
        return _no_words_again(audio, lambda r: _transcribe_local(audio, settings, language, backend, raw_out=r, whole=True))

    def same_again(r):
        try:
            raw = _ask_provider(empty[0], audio, settings, backend, language, whole=True)
        except Exception as e:  # noqa: BLE001
            raise _failure(e) from e
        r.extend(raw or [])
        segs = clean_segments(raw, audio)
        _route.heard_by(empty[0])               # where it went (route.py)
        return segs
    return _no_words_again(audio, same_again)


# What a meeting says when a provider would not write its audio down. The
# audio waits and is tried again (recorder.finish_waiting).
_FAILURES = {
    "auth": "The transcription key was refused. Check it in Settings.",
    "rate": "The transcription service is rate-limiting. This part will be retried.",
    "network": "Couldn't reach the transcription service. This part will be retried.",
    "server": "The transcription service had a problem. This part will be retried.",
}
NO_KEY = "Add a Groq or OpenAI key in Settings to transcribe."
FAILURE_MESSAGES = frozenset(_FAILURES.values()) | {NO_KEY, EMPTY_ANSWER}
