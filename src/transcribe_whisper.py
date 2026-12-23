"""Whisper transcription: on this computer, or Groq (fastest) → OpenAI (fallback).

``transcription_mode`` in settings.json decides, read for every recording:
  "local"  the model on this computer (src/local_stt.py): no key, no network,
           and never a fall back to a provider
  "cloud"  (or nothing saved) the providers, in the user's order:
             Groq Whisper  (GROQ_API_KEY set) → ~100-300ms
             OpenAI        (OPENAI_API_KEY set) → 2-5s
"""

import functools
import os
import threading
import time
import re

from openai import OpenAI

# ── Try to load Groq SDK ────────────────────────────────────────────────────
_groq_mod = None
try:
    import groq as _groq_mod
except ImportError:
    pass

# Shared file logger so transcription diagnostics reach ~/.waffler-hosted/app.log.
# (Plain print() only goes to stdout, which the windowed bundle doesn't capture —
# that's why the chunking logs were invisible when diagnosing truncation.)
try:
    from log_util import log as _wlog
except ImportError:
    try:
        from src.log_util import log as _wlog
    except ImportError:
        _wlog = print

try:
    import net_health as _nh
except ImportError:  # imported as src.transcribe_whisper
    from src import net_health as _nh
try:
    import provider_link as _link
except ImportError:  # imported as src.transcribe_whisper
    from src import provider_link as _link
try:
    import openai as _openai_mod
except Exception:  # noqa: BLE001 - the OpenAI class above is what matters
    _openai_mod = None

# Speech to text on this computer (the model, its download, the engines). It
# imports no engine until a transcription is asked of it.
try:
    import local_stt as _local_stt
except ImportError:  # imported as src.transcribe_whisper
    from src import local_stt as _local_stt

# What ``WhisperTranscriber._backend`` is while the model on this computer does
# the work ("mlx" and "faster" are what two earlier local paths called it).
BACKEND_LOCAL = "local"
LOCAL_BACKENDS = (BACKEND_LOCAL, "mlx", "faster")
# Waffler Plus: the account service turns a dictation into text (and tidies
# it) in one request, for an account that has Plus and chose it (src/account.py).
BACKEND_PLUS = "plus"
# The service takes at most 300 s of audio in one dictation (its
# limits.max_dictate_seconds). At 16 kHz, 16-bit, mono that is 9.6 MB of WAV;
# a take over 280 s is sent in pieces (_split_audio_on_silence).
_PLUS_SINGLE_SHOT_BYTES = 280 * 32000


def _account():
    """src/account.py, as app.py finds it (one module, so one plan in memory)."""
    try:
        from src import account
    except ImportError:
        import account
    return account


def _cleanup_is_off(settings) -> bool:
    """Is the clean-up switched off in Settings, Style (src/style_layer.py)?"""
    try:
        import style_layer
    except ImportError:
        from src import style_layer
    return style_layer.cleanup_is_off(settings)


class PlusError(Exception):
    """Waffler Plus did not take a dictation. The message is one sentence fit
    to show (src/account.py); the caller keeps the recording."""


class _PlusGone(Exception):
    """The account no longer has Plus ("ended"), this computer is signed out
    ("signed_out"), the service could not be reached ("offline"), or it
    failed on its own side, a 5xx ("unavailable"), or this month's allowance
    is used ("used_up"): the dictation goes the way it would have before.
    Plus stays the chosen way."""

    def __init__(self, why: str, sentence: str):
        super().__init__(sentence)
        self.why, self.sentence = why, sentence


# After a failure on the service's own side (its provider refused it, or it
# broke), or with the month used up, Plus rests this long when there is
# another way: the dictations in between go that way at once instead of each
# waiting on Plus first. Then it is tried again by itself.
PLUS_REST_S = 300.0


try:
    from data_paths import data_dir as _data_dir
except ImportError:  # imported as src.transcribe_whisper
    from src.data_paths import data_dir as _data_dir

VOCAB_FILE    = _data_dir() / "vocab.json"
SETTINGS_FILE = _data_dir() / "settings.json"


# Limits on the Vocabulary list. Each dictation compares every word heard
# with every entry, so the list is capped where that stays well under the
# time a dictation takes. Measured with 500 entries on a 300-word dictation:
# about 0.13 s of everyday words, 0.36 s if every word were unusual.
# An entry is a name, a word or a short phrase, never a paragraph.
VOCAB_MAX_ENTRIES = 500
VOCAB_MAX_ENTRY_LEN = 60


def clean_vocab(words) -> list[str]:
    """The Vocabulary list as the app uses it: strings only, spaces trimmed
    and runs of spaces made one, empty entries dropped, and an entry that
    differs from an earlier one only in case or spacing dropped (the first
    spelling wins). Anything that is not a list gives an empty list."""
    if not isinstance(words, list):
        return []
    out, seen = [], set()
    for w in words:
        if not isinstance(w, str):
            continue
        w = " ".join(w.split())
        if not w or w.casefold() in seen:
            continue
        seen.add(w.casefold())
        out.append(w)
    return out


def load_vocab() -> list[str]:
    """Load the user's custom vocabulary words (see clean_vocab). Read on
    every dictation, so a change in the Vocabulary page applies to the next
    dictation without a restart."""
    try:
        if VOCAB_FILE.exists():
            import json
            return clean_vocab(json.loads(VOCAB_FILE.read_text(encoding="utf-8-sig")))
    except Exception:
        pass
    return []


def save_vocab(words, sounds_like=None) -> dict:
    """Save the Vocabulary list to vocab.json: tidied (clean_vocab), checked
    against the limits, written as UTF-8 through a temporary file so a crash
    mid-write cannot leave half a list.

    A vocab.json that cannot be read (hand-edited, or cut short) loads as an
    empty list, and the next save would have replaced it with just the new
    word. It is now kept beside it as vocab.unreadable-<time>.json first.

    ``sounds_like`` ({entry: [spellings]}) replaces the saved spellings
    (vocab_sounds.json, see clean_sounds_like); None keeps them for the
    entries still listed.

    Returns {"ok": True, "count", "words"} ("sounds_like" too, the saved
    spellings, when they were given) or {"ok": False, "error"} with a
    sentence for the page; "log" carries a line for app.log when there is
    one."""
    import json
    if not isinstance(words, list):
        return {"ok": False, "error": "That list couldn't be read."}
    cleaned = clean_vocab(words)
    if any(len(w) > VOCAB_MAX_ENTRY_LEN for w in cleaned):
        return {"ok": False, "error": f"Keep each entry to {VOCAB_MAX_ENTRY_LEN} characters "
                                      "or fewer: a name, a word or a short phrase."}
    if len(cleaned) > VOCAB_MAX_ENTRIES:
        return {"ok": False, "error": f"Your list is full ({VOCAB_MAX_ENTRIES} words). "
                                      "Remove one you no longer need first."}
    sounds_error = check_sounds_like(sounds_like)
    if sounds_error:
        return {"ok": False, "error": sounds_error}
    log = ""
    try:
        VOCAB_FILE.parent.mkdir(parents=True, exist_ok=True)
        if VOCAB_FILE.exists():
            try:
                readable = isinstance(
                    json.loads(VOCAB_FILE.read_text(encoding="utf-8-sig")), list)
            except Exception:
                readable = False
            if not readable:
                kept = VOCAB_FILE.with_name(
                    f"vocab.unreadable-{time.strftime('%Y%m%d-%H%M%S')}.json")
                os.replace(VOCAB_FILE, kept)
                log = f"vocab.json could not be read; kept as {kept.name}"
        try:
            from atomic_json import write_json_atomic
        except ImportError:  # imported as src.transcribe_whisper
            from src.atomic_json import write_json_atomic
        write_json_atomic(VOCAB_FILE, cleaned)
    except Exception as e:
        return {"ok": False, "error": "Couldn't save your list. Try again.",
                "log": f"save failed: {type(e).__name__}: {e}"}
    out = {"ok": True, "count": len(cleaned), "words": cleaned}
    sounds = _save_sounds_like(sounds_like, cleaned)
    if sounds.get("log"):
        log = (log + "; " if log else "") + sounds["log"]
    if sounds_like is not None:
        out["sounds_like"] = sounds["sounds_like"]
    if log:
        out["log"] = log
    return out


# ── "Sounds like" (3.15) ─────────────────────────────────────────────────────
# What speech to text writes for an entry, when the user knows it: "grok"
# for Groq, "waffle her" for Waffler. Kept beside vocab.json, so vocab.json
# stays the plain list of words older versions read, as
# {"Groq": ["grok", "grock"]}. An entry with spellings is matched by them
# and its own spelling only: the loose matching (fuzzy_match_word) is for
# entries without any, so naming what it hears stops the guessing.
VOCAB_SOUNDS_FILE = _data_dir() / "vocab_sounds.json"
VOCAB_MAX_SOUNDS = 8


def clean_sounds_like(raw, words) -> dict:
    """The spellings as the app uses them, for the entries in ``words``.

    Keys are the entries as written in ``words`` (a key in other capitals
    is the same entry, so a respelt entry keeps its spellings), in list
    order. Each spelling: a string, spaces trimmed and runs made one, at
    most VOCAB_MAX_ENTRY_LEN characters, with a letter or digit in it. A
    spelling is dropped when it is the entry itself or another entry (any
    capitals), or already given for an earlier entry; at most
    VOCAB_MAX_SOUNDS for each entry. Entries without any are left out."""
    if not isinstance(raw, dict):
        return {}
    words = clean_vocab(words)
    entries = {w.casefold() for w in words}
    by_key = {}
    for k, v in raw.items():
        if isinstance(k, str):
            by_key.setdefault(" ".join(k.split()).casefold(), v)
    out, taken = {}, set()
    for w in words:
        spellings = by_key.get(w.casefold())
        if not isinstance(spellings, list):
            continue
        kept = []
        for s in spellings:
            if not isinstance(s, str):
                continue
            s = " ".join(s.split())
            f = s.casefold()
            if (not s or len(s) > VOCAB_MAX_ENTRY_LEN or not re.search(r"[^\W_]", s)
                    or f in entries or f in taken):
                continue
            taken.add(f)
            kept.append(s)
            if len(kept) >= VOCAB_MAX_SOUNDS:
                break
        if kept:
            out[w] = kept
    return out


def load_sounds_like(words=None) -> dict:
    """The saved spellings (vocab_sounds.json), for ``words`` (the saved
    list when None). An unreadable or missing file is no spellings. Read on
    every dictation, like the list itself."""
    try:
        if VOCAB_SOUNDS_FILE.exists():
            import json
            raw = json.loads(VOCAB_SOUNDS_FILE.read_text(encoding="utf-8-sig"))
            return clean_sounds_like(raw, load_vocab() if words is None else words)
    except Exception:
        pass
    return {}


def check_sounds_like(sounds_like) -> str:
    """A sentence for the page when the spellings break a limit, else ""."""
    if sounds_like is None:
        return ""
    if not isinstance(sounds_like, dict):
        return "Those spellings couldn't be read."
    for v in sounds_like.values():
        if not isinstance(v, list):
            return "Those spellings couldn't be read."
        if len(v) > VOCAB_MAX_SOUNDS:
            return f"Up to {VOCAB_MAX_SOUNDS} spellings for each word."
        if any(isinstance(s, str) and len(" ".join(s.split())) > VOCAB_MAX_ENTRY_LEN for s in v):
            return (f"Keep each spelling to {VOCAB_MAX_ENTRY_LEN} characters or fewer.")
    return ""


def _save_sounds_like(sounds_like, words) -> dict:
    """Write the spellings for the saved ``words``. None keeps the saved
    spellings of the entries still listed (an entry respelt in other
    capitals keeps its own); a removed entry's go with it."""
    import json
    if sounds_like is None:
        try:
            raw = (json.loads(VOCAB_SOUNDS_FILE.read_text(encoding="utf-8-sig"))
                   if VOCAB_SOUNDS_FILE.exists() else {})
        except Exception:
            raw = {}
    else:
        raw = sounds_like
    cleaned = clean_sounds_like(raw, words)
    try:
        try:
            from atomic_json import write_json_atomic
        except ImportError:  # imported as src.transcribe_whisper
            from src.atomic_json import write_json_atomic
        if cleaned or VOCAB_SOUNDS_FILE.exists():
            write_json_atomic(VOCAB_SOUNDS_FILE, cleaned)
        _forget_answers_without_a_spelling(cleaned)
        return {"sounds_like": cleaned}
    except Exception as e:
        return {"sounds_like": load_sounds_like(words),
                "log": f"spellings not saved: {type(e).__name__}: {e}"}


# ── A "sounds like" that is an everyday word ─────────────────────────────────
# "your" given as what a name sounds like rewrites every "your" a person
# dictates (in a review of real use, one such pair changed every "your" and
# "our" in 13 of 192 takes, all wrongly). A one-word everyday spelling is
# therefore asked about on the Vocabulary page. Kept: it is taken everywhere,
# because the person said so. Removed: it comes off the entry. Until it is
# answered it stays saved, so the page can ask, and is never used as a match
# (_sounds_rules): whatever vocab_sounds.json says, however it came to say it,
# an everyday word is changed only after the person's own Keep. At first
# an unanswered one was still taken where it was written like a name (a
# capital in the middle of a sentence), which rewrote "Your" in a heading.
# The answers live in their own file, shaped like vocab_sounds.json, so that
# file stays what older versions read.

def _sounds_kept_file():
    return VOCAB_SOUNDS_FILE.with_name("vocab_sounds_kept.json")


def is_everyday_spelling(spelling) -> bool:
    """One everyday English word ("your", "mark", "posters"): a spelling
    that would change ordinary speech. Several words ("waffle her"), a word
    that is not everyday ("grok") or anything with symbols is not."""
    if not isinstance(spelling, str):
        return False
    s = " ".join(spelling.split())
    return bool(s) and bool(_WORD_RE.fullmatch(s)) and _is_everyday(s.lower())


def _kept_pairs(raw, sounds) -> dict:
    """{entry: [spellings]} of ``raw`` that are still saved spellings of
    that entry and still everyday words."""
    if not isinstance(raw, dict):
        return {}
    by_key = {k.casefold(): v for k, v in raw.items() if isinstance(k, str)}
    out = {}
    for entry, spellings in sounds.items():
        answered = by_key.get(entry.casefold())
        if not isinstance(answered, list):
            continue
        folded = {a.casefold() for a in answered if isinstance(a, str)}
        kept = [s for s in spellings if s.casefold() in folded and is_everyday_spelling(s)]
        if kept:
            out[entry] = kept
    return out


def load_sounds_kept(words=None) -> dict:
    """{entry: [spellings]}: the everyday spellings the person chose to keep.
    A missing or unreadable file is no answers."""
    try:
        f = _sounds_kept_file()
        if f.exists():
            import json
            raw = json.loads(f.read_text(encoding="utf-8-sig"))
            return _kept_pairs(raw, load_sounds_like(words))
    except Exception:
        pass
    return {}


def _write_sounds_kept(kept: dict) -> None:
    try:
        from atomic_json import write_json_atomic
    except ImportError:  # imported as src.transcribe_whisper
        from src.atomic_json import write_json_atomic
    f = _sounds_kept_file()
    if kept or f.exists():
        write_json_atomic(f, kept)


def everyday_sounds_pending(words=None) -> list:
    """[{"word", "spelling"}] for the saved everyday spellings nobody has
    answered yet, in list order: what the Vocabulary page asks about."""
    try:
        sounds = load_sounds_like(words)
        kept = load_sounds_kept(words)
        return [{"word": entry, "spelling": s}
                for entry, spellings in sounds.items() for s in spellings
                if is_everyday_spelling(s)
                and s.casefold() not in {k.casefold() for k in kept.get(entry, [])}]
    except Exception:
        return []


def answer_everyday_sound(word, spelling, keep) -> dict:
    """The person's answer about one everyday spelling: keep it (it is then
    taken everywhere) or remove it from the entry. {"ok", "sounds_like",
    "pending"} or {"ok": False, "error"}."""
    try:
        words = load_vocab()
        sounds = load_sounds_like(words)
        w = " ".join(str(word or "").split()).casefold()
        sp = " ".join(str(spelling or "").split()).casefold()
        entry = next((e for e in sounds if e.casefold() == w), None)
        saved = next((s for s in sounds.get(entry, []) if s.casefold() == sp), None) if entry else None
        if saved is None or not is_everyday_spelling(saved):
            return {"ok": False, "error": "That spelling isn't in your list any more."}
        if keep:
            kept = load_sounds_kept(words)
            if saved not in kept.get(entry, []):
                kept.setdefault(entry, []).append(saved)
            _write_sounds_kept(kept)
        else:
            sounds[entry] = [s for s in sounds[entry] if s != saved]
            result = _save_sounds_like(sounds, words)
            if result.get("log"):
                return {"ok": False, "error": "Couldn't save your list. Try again."}
        return {"ok": True, "sounds_like": load_sounds_like(words),
                "pending": everyday_sounds_pending(words)}
    except Exception:
        return {"ok": False, "error": "Couldn't save your list. Try again."}


def _forget_answers_without_a_spelling(sounds: dict) -> None:
    """A kept answer goes when its spelling goes, so typing the spelling
    again later is asked about again. Never fails the save."""
    try:
        f = _sounds_kept_file()
        if not f.exists():
            return
        import json
        raw = json.loads(f.read_text(encoding="utf-8-sig"))
        kept = _kept_pairs(raw, sounds)
        if kept != raw:
            _write_sounds_kept(kept)
    except Exception:
        pass


def load_settings() -> dict:
    """Load persisted settings (language, auto_paste, etc.)."""
    try:
        if SETTINGS_FILE.exists():
            import json
            return json.loads(SETTINGS_FILE.read_text(encoding="utf-8-sig"))
    except Exception:
        pass
    return {}


def vocab_to_prompt(words: list[str]) -> str:
    """Turn vocab list into a Whisper initial_prompt hint.

    Whisper's initial_prompt is conditioning text — it should be a bare
    word list, NOT an instruction sentence.  Sentence-like prompts cause
    Whisper to hallucinate lines containing those words.
    """
    if not words:
        return ""
    return ", ".join(words)


# Where the ranking of a long list finds how many dictations each word
# corrected (set by app.py: the Journal's counts). None, or one that fails,
# ranks nobody, and the list's own order decides.
_vocab_usage_source = None


def set_vocab_usage_source(source) -> None:
    """``source()`` returns {word: dictations corrected} (src/vocab_rank.py)."""
    global _vocab_usage_source
    _vocab_usage_source = source


def vocab_prompt_hint(vocab) -> str:
    """The prompt OpenAI and the local model get: the Vocabulary as a bare
    list (vocab_to_prompt), starred words first and, when the list is too long
    for the model to use, cut to the starred and most used words
    (src/vocab_rank.py). A short list with no stars is exactly what
    vocab_to_prompt gave before. Groq is given no prompt and does not use
    this. Never raises: if the ranking fails the whole list is sent, as it
    always was."""
    if not vocab:
        return ""
    try:
        try:
            import vocab_rank
        except ImportError:  # imported as src.transcribe_whisper
            from src import vocab_rank
        return vocab_to_prompt(vocab_rank.prompt_words(
            vocab, vocab_rank.load_stars(vocab), _vocab_usage_source))
    except Exception as e:
        _wlog(f"[vocab] prompt ranking skipped ({type(e).__name__})")
        return vocab_to_prompt(vocab)


def _levenshtein_distance(a: str, b: str) -> int:
    """Calculate Levenshtein distance between two strings."""
    if len(a) < len(b):
        return _levenshtein_distance(b, a)
    if len(b) == 0:
        return len(a)
    
    previous_row = range(len(b) + 1)
    for i, ca in enumerate(a):
        current_row = [i + 1]
        for j, cb in enumerate(b):
            insertions = previous_row[j + 1] + 1
            deletions = current_row[j] + 1
            substitutions = previous_row[j] + (ca != cb)
            current_row.append(min(insertions, deletions, substitutions))
        previous_row = current_row
    
    return previous_row[-1]


# Ordinary English words a vocabulary entry may never overwrite. A custom
# vocab is a list of names and jargon; when one of them lands within an edit
# or two of a everyday word, the everyday word is what the speaker said.
# Live failure (2026-09-11): vocab entry "Nour" rewrote "your" in
# "really appreciate your time today", because at four characters a
# single-edit neighbour scores exactly the 0.75 threshold. Exact matches are
# unaffected — a speaker who genuinely says "Nour" still gets it.
_VOCAB_PROTECTED_WORDS = frozenset("""
about after again all also and any are because been before being both but
came come could day did does down each even every first for four from get
give going good got had has have her here him his how hour hours into its
just keep know like little long look made make many may might more morning
most much must name need new next now off often once only other our out
over own part people place put right said same see seem she should since
some soon still such sure take team than thank thanks that the their them
then there these they thing think this those though thought three through
time times today too took tour tours two under until use used very want
was way week well went were what when where which while who why will with
within without word work would year years yes yet you your yours
""".split())

# Below this length a vocabulary entry carries too little signal to correct
# on: at four characters, every word one edit away scores 0.75, which is the
# default threshold. Short entries still match EXACTLY.
_MIN_FUZZY_VOCAB_LEN = 5

# ── Joining two words into one vocabulary entry (pass 2) ────────────────────
# Whisper sometimes splits an unfamiliar name into two words ("Ashkan" ->
# "Nash can", "Postgres" -> "post grass", "Clubcard" -> "club card"), so pass
# 2 joins each adjacent pair and compares the join with each entry. It used a
# looser bar than single words (0.70) and no common-word guard, so ordinary
# pairs of words were rewritten as names. Found on real speech (2026-09-25):
# "add an", "and an" and "said and" became Aidan (17 times in one user's
# history), "is hotel" and "is model" became Isobel, "colour card" and "blue
# card" became Clubcard, and "the sign had" became "the Sinéad".
#
# The rule now, for words a and b and entry v:
#   * a join that spells v exactly is always taken ("club card");
#   * otherwise a word under 3 letters rules the pair out: two-letter words
#     are almost all glue ("an", "is", "on", "me") and caused most of the
#     damage ("add an", "is hotel", "month on", "me thank"). Since 3.15 a
#     two-letter word that is not everyday English (an initialism such as
#     "qc") may join a word of 3+ letters, which brings back "kobi qc" ->
#     COBieQC; the rules below still apply to it;
#   * so does a join more than one letter longer or shorter than v: a split
#     name keeps its length ("said Dan" is not "Aidan");
#   * when both words are everyday English (common_words.py), the pair is
#     what the speaker said unless the join differs from v only in its
#     vowels and doubled letters (same consonant skeleton, both words 4+
#     letters, similarity >= the single-word bar): "post grass" -> Postgres
#     passes, "blue card", "colour card", "reach all" do not;
#   * when at least one word is not everyday English ("nash"), the old 0.70
#     bar still applies, but the consonant skeletons may differ by at most
#     one sound: "Nash can" -> Ashkan passes, "chat bot" -> ChatGPT does not.
try:
    from common_words import COMMON_WORDS as _COMMON_WORDS
    from languages import is_unspaced as _is_unspaced
    from languages import resolve as _resolve_language
except ImportError:  # imported as src.transcribe_whisper
    from src.common_words import COMMON_WORDS as _COMMON_WORDS
    from src.languages import is_unspaced as _is_unspaced
    from src.languages import resolve as _resolve_language
_BIGRAM_COMMON = _COMMON_WORDS | _VOCAB_PROTECTED_WORDS
_BIGRAM_MIN_WORD_LEN = 3
_BIGRAM_COMMON_MIN_WORD_LEN = 4


def _consonant_skeleton(text: str) -> str:
    """Consonants only, accents folded, doubles collapsed, and letters that
    sound alike merged (hard c/k/q, soft c/s/z, ph/f): what survives when a
    word is misspelled by ear. "postgrass" and "Postgres" both give
    "pstgrs"; "bluecard" gives "blkrd" against "Clubcard"'s "klbkrd"; and
    "facttime" gives "fktm" against "FaceTime"'s "fstm", because the c in
    "face" is soft."""
    import unicodedata
    s = "".join(ch for ch in unicodedata.normalize("NFKD", text.lower())
                if not unicodedata.combining(ch))
    s = s.replace("ck", "k").replace("ph", "f").replace("q", "k")
    s = re.sub(r"c(?=[eiy])", "s", s).replace("c", "k")
    s = s.replace("z", "s")
    out = []
    for ch in s:
        if not ch.isalpha() or ch in "aeiouy":
            continue
        if not out or out[-1] != ch:
            out.append(ch)
    return "".join(out)


def _bigram_join_matches(a: str, b: str, vword: str, similarity: float,
                         bigram_threshold: float, threshold: float) -> bool:
    """May the adjacent words ``a b`` be replaced by vocab entry ``vword``?
    ``similarity`` is that of the join ``a + b`` to ``vword``. See the rule
    above."""
    glued = a + b
    short_word = min(a, b, key=len)
    if glued == vword:
        # Two everyday words, one of them glue ("rob in", "i one"), are what
        # the speaker said even when they spell a name: "they rob in daylight"
        # was written "they Robin daylight". A split name ("club card") is
        # still joined.
        return not (len(short_word) < _BIGRAM_MIN_WORD_LEN
                    and a in _BIGRAM_COMMON and b in _BIGRAM_COMMON)
    if len(short_word) < _BIGRAM_MIN_WORD_LEN and (
            len(short_word) < 2 or short_word in _BIGRAM_COMMON
            or max(len(a), len(b)) < _BIGRAM_MIN_WORD_LEN):
        return False
    # A split name keeps the name's length, give or take a letter ("nashcan"
    # 7 for "Ashkan" 6). "said dan" (7) for "Aidan" (5) is two words, not one.
    if abs(len(glued) - len(vword)) > 1:
        return False
    skel_glued = _consonant_skeleton(glued)
    skel_vword = _consonant_skeleton(vword)
    if a in _BIGRAM_COMMON and b in _BIGRAM_COMMON:
        return (min(len(a), len(b)) >= _BIGRAM_COMMON_MIN_WORD_LEN
                and similarity >= threshold
                and skel_glued == skel_vword)
    return (similarity >= bigram_threshold
            and _levenshtein_distance(skel_glued, skel_vword) <= 1)


# ── One word for one vocabulary entry (pass 1) ──────────────────────────────
# Pass 1 compared each word heard with each entry and took the first within
# an edit or two of it. On one user's real dictations (225 "Vocabulary
# corrections applied" lines, checked 2026-10-05) that rewrote ordinary words:
# "waffle" (16 times) and "waffled" became Waffler ("I'll waffle on" pasted
# as "I'll Waffler on"), "mortar" (15) became Morta and "BIM" (9) became XBim;
# and in testing "Phillips" became Phillip, "Matthews" Mathew and "linked"
# LinkedIn. None of those is a mishearing: each is a real word, or the entry
# with letters added to or taken off one end. The rule now, for a word w
# heard and an entry v:
#   * an everyday English word (common_words.py), or one made from one with
#     a common ending ("posters", "hailed"), is never changed, not even its
#     capitals: with "Will" in the list, "will" stays "will";
#   * w spelt as v apart from accents is taken, at any length ("Sinead" ->
#     Sinéad, "zoe" -> Zoë), and so is w spelt as v apart from doubled
#     letters ("postgress" -> Postgres, "Matthew" -> Mathew);
#   * w that is v with letters added at or taken off its start or end
#     ("waffle" for Waffler, "mortar" for Morta, "Phillips" for Phillip,
#     "bim" for XBim, "linked" for LinkedIn), or that shares v's first four
#     letters and differs only in an English ending ("waffled" for Waffler:
#     -d against -r), is left alone;
#   * otherwise the similarity bar applies as before, and the entry closest
#     to w wins ("cobiec" -> COBieQC, not COBie, whichever is listed first).
_ENGLISH_ENDINGS = frozenset(["", "s", "es", "d", "ed", "r", "er", "rs", "ers",
                              "ing", "ings", "y", "ly"])
_FAMILY_MIN_STEM = 4

# A word, as the corrector sees one: a run of letters in any alphabet.
# "[a-zA-Z]+" (before 3.15) split "Sinéad" into "sin" and "ad".
_WORD_RE = re.compile(r"[^\W\d_]+")
# An entry the corrector can match: words of letters joined by spaces,
# hyphens or apostrophes ("Sinéad", "James Donnelly", "Jean-Luc",
# "O'Brien"). Entries with digits or symbols ("GPT-4", "C++") are not
# matched here, as their letters alone would turn every "gpt" into "GPT-4";
# _symbol_entries matches them whole instead.
_ENTRY_RE = re.compile(r"[^\W\d_]+(?:[\s'’\-]+[^\W\d_]+)*")
_PHRASE_SEP = r"[\s'’\-]+"


@functools.lru_cache(maxsize=8192)
def _fold_accents(text: str) -> str:
    import unicodedata
    return "".join(ch for ch in unicodedata.normalize("NFKD", text.lower())
                   if not unicodedata.combining(ch))


@functools.lru_cache(maxsize=8192)
def _collapse_doubles(text: str) -> str:
    return re.sub(r"(.)\1+", r"\1", text)


def _is_word_family(word: str, vword: str) -> bool:
    """Is ``word`` the entry ``vword`` with letters added or taken off at one
    end, or the same stem with a different English ending? Such a word is
    a real word in its own right ("waffle", "mortar", "linked"), not a
    mishearing of the entry. See the rule above."""
    a = _collapse_doubles(_fold_accents(word))
    b = _collapse_doubles(_fold_accents(vword))
    if a == b:
        return False
    short, long_ = sorted((a, b), key=len)
    if long_.startswith(short) or long_.endswith(short):
        return True
    p = len(os.path.commonprefix([a, b]))
    return (p >= _FAMILY_MIN_STEM
            and a[p:] in _ENGLISH_ENDINGS and b[p:] in _ENGLISH_ENDINGS)


# Endings that make another everyday word from one: "posters" is "post" +
# "ers", "hailed" is "hail" + "ed". common_words.py lists the frequent forms
# only, and "posters" was rewritten to Postgres.
_EVERYDAY_ENDINGS = ("ings", "ing", "ers", "er", "ies", "es", "ed", "ly", "s", "d")


def _is_everyday(word: str) -> bool:
    """An everyday English word, or one made from one with a common ending
    ("posters", "aiding", "hailed", "parties"). Lower-case input."""
    if word in _BIGRAM_COMMON:
        return True
    for end in _EVERYDAY_ENDINGS:
        if len(word) - len(end) >= 3 and word.endswith(end):
            stem = word[:-len(end)]
            if (stem in _BIGRAM_COMMON or stem + "e" in _BIGRAM_COMMON
                    or (end == "ies" and stem + "y" in _BIGRAM_COMMON)
                    or (len(stem) >= 4 and stem[-1] == stem[-2] and stem[:-1] in _BIGRAM_COMMON)):
                return True
    return False


def is_everyday_entry(entry) -> bool:
    """True for a Vocabulary entry made only of everyday English words
    ("will", "of course"). The matcher never changes an everyday word, so such
    an entry does nothing unless it has a "sounds like" (the same test as
    _sounds_rules). Used to keep an import, or a suggestion made from an edit,
    from adding a word that could never act."""
    if not isinstance(entry, str):
        return False
    entry = " ".join(entry.split())
    if not entry or not _ENTRY_RE.fullmatch(entry):
        return False
    return all(_is_everyday(t.lower()) for t in re.split(r"[\s'’\-]+", entry))


# ── A Vocabulary word that is, or sounds very like, an everyday word ─────────
# "Nour" is "our" with one letter added, and one letter from "your", "hour",
# "four" and "tour"; "Will", "Mark", "Rob" and "May" are everyday words. The
# matcher above never changes an everyday word, but a writing model told the
# list does not have that rule: Waffler Plus's clean-up is told to use the
# Vocabulary's spelling for anything heard "close to" a word on it, and the
# meeting notes writer to prefer it for anything that "sounds like" one. Real
# use (Dec 2026): "our" pasted as "Nour". Such words are therefore never put in
# front of a writing model (llm_safe_vocab). The speech-to-text hint keeps
# them (vocab_prompt_hint): there the word helps the name be heard, and with
# the local model it was never seen to turn "our" into the name.

# Letters at the start of a word that are said as other letters: "Xero" is said
# "zero", "Kool" "cool", "Phat" "fat", "Knight" "night". The accuracy benchmark
# (December 2026) saw "zero" typed as "Xero" in 7 of 8 dictation conditions with
# a Vocabulary: told the name as a hint, the model wrote it for the word. Longer
# starts first.
_SOUND_ALIKE_STARTS = (("ph", "f"), ("kn", "n"), ("wr", "r"), ("gn", "n"), ("ps", "s"),
                       ("x", "z"), ("k", "c"), ("c", "k"))


def sounds_like_everyday(entry) -> str:
    """The everyday word a one-word Vocabulary entry is said like, because its
    first letters are said as other letters ("Xero" -> "zero", "Kool" ->
    "cool", "Knight" -> "night"); "" when there is none, for more than one
    word, and for an entry that is itself an everyday word. Never raises."""
    try:
        if not isinstance(entry, str):
            return ""
        e = " ".join(entry.split())
        if not e or re.search(r"[\s'’\-]", e) or not _ENTRY_RE.fullmatch(e):
            return ""
        w = _fold_accents(e)
        if _is_everyday(w):
            return ""
        for start, said in _SOUND_ALIKE_STARTS:
            if w.startswith(start) and len(w) > len(start):
                cand = said + w[len(start):]
                if len(cand) >= 3 and _is_everyday(cand):
                    return cand
        return ""
    except Exception:
        return ""


def speech_safe_vocab(words) -> list:
    """The Vocabulary as a dictation's speech hint may carry it: the list
    without the entries said exactly like an everyday word
    (sounds_like_everyday), in the list's order. The other look-alikes stay
    ("Nour", "Will": 1004b4a; the benchmark saw "our" stay "our")."""
    if not isinstance(words, list):
        return []
    return [w for w in words if isinstance(w, str) and w.strip() and not sounds_like_everyday(w)]


def everyday_lookalike(entry) -> str:
    """The everyday word a Vocabulary entry is, or sounds very like, in lower
    case; "" when there is none. An entry made only of everyday words is
    itself ("Will" -> "will"). A one-word entry is also caught when, without
    its first or last letter, it is an everyday word of three letters or more
    ("Nour" -> "our"), or when it is one of the most common words with its
    first letter changed ("Hour", "Yhis"). Never raises."""
    try:
        if not isinstance(entry, str):
            return ""
        e = " ".join(entry.split())
        if not e or not _ENTRY_RE.fullmatch(e):
            return ""
        if is_everyday_entry(e):
            return e.lower()
        if re.search(r"[\s'’\-]", e):
            return ""
        said = sounds_like_everyday(e)
        if said:
            return said
        w = _fold_accents(e)
        for cand in (w[1:], w[:-1]):
            if len(cand) >= 3 and _is_everyday(cand):
                return cand
        if len(w) >= 4:
            for common in sorted(_VOCAB_PROTECTED_WORDS):
                if len(common) == len(w) and common[1:] == w[1:]:
                    return common
        return ""
    except Exception:
        return ""


def llm_safe_vocab(words) -> list:
    """The Vocabulary as a writing model may be told it: the list without the
    entries everyday_lookalike knows, in the list's order."""
    if not isinstance(words, list):
        return []
    return [w for w in words if isinstance(w, str) and w.strip() and not everyday_lookalike(w)]


def _levenshtein_within(a: str, b: str, limit: int) -> int:
    """Levenshtein distance of ``a`` and ``b`` if it is at most ``limit``,
    else ``limit + 1``. Stops as soon as every path is over the limit, so a
    long Vocabulary list costs little per word heard."""
    if abs(len(a) - len(b)) > limit:
        return limit + 1
    previous = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        current = [i]
        for j, cb in enumerate(b, 1):
            current.append(min(previous[j] + 1, current[j - 1] + 1,
                               previous[j - 1] + (ca != cb)))
        if min(current) > limit:
            return limit + 1
        previous = current
    return min(previous[-1], limit + 1)


def _single_word_score(word: str, vword: str, threshold: float):
    """How well the lower-case word ``word`` matches the lower-case entry
    ``vword`` if it may be replaced by it, else None. The caller has already
    refused everyday words and handled an exact match."""
    if _fold_accents(word) == _fold_accents(vword):
        return 1.0
    if len(word) < 3 or len(vword) < _MIN_FUZZY_VOCAB_LEN:
        return None
    if _collapse_doubles(_fold_accents(word)) == _collapse_doubles(_fold_accents(vword)):
        return 1.0
    max_len = max(len(word), len(vword))
    # The edit distance is at least the difference in length: skip entries
    # that cannot reach the bar before paying for the full comparison.
    if abs(len(word) - len(vword)) > (1 - threshold) * max_len:
        return None
    if _is_word_family(word, vword):
        return None
    limit = int((1 - threshold) * max_len + 1e-9)
    distance = _levenshtein_within(word, vword, limit)
    if distance > limit:
        return None
    similarity = 1 - distance / max_len
    return similarity if similarity >= threshold else None


def _matchable_entries(vocab):
    """(lower-case words, entry) for each entry the corrector can match."""
    out = []
    for entry in vocab[:VOCAB_MAX_ENTRIES]:
        if not isinstance(entry, str):
            continue
        entry = " ".join(entry.split())
        if not entry or len(entry) > VOCAB_MAX_ENTRY_LEN or not _ENTRY_RE.fullmatch(entry):
            continue
        out.append((tuple(_WORD_RE.findall(entry.lower())), entry))
    return out


def fuzzy_match_word(transcribed: str, vocab: list[str], threshold: float = 0.75) -> list[tuple[str, str]]:
    """
    Find vocabulary words that are similar to transcribed words.
    Returns list of (transcribed_phrase, vocab_word) pairs to substitute,
    the phrase in lower case with its words joined by single spaces.

    Three passes:
      0. Entries of two or more words ("James Donnelly"): the same number
         of words heard in a row, each spelt as the entry's word or passing
         the single-word rule, and at least one spelt exactly. Before 3.15
         these entries were never matched at all.
      1. Single words (rule above ``_ENGLISH_ENDINGS``), after any two
         words in a row that spell a single-word entry exactly.
      2. **Bigram collapse** match: when Whisper splits a compound name into
         two words ("Ashkan" → "Nash can", "Ashcan", "Ash can"), pass 1
         can't find it. We glue every adjacent bigram together
         ("nashcan", "ashcan") and fuzzy-match that against single-word
         vocab entries (rule above ``_bigram_join_matches``).
    An everyday English word is never changed by passes 0 and 1, so an
    entry that is itself an everyday word ("Will", "IT") never rewrites it.
    """
    if not vocab:
        return []

    entries = _matchable_entries(vocab)
    if not entries:
        return []
    words = _WORD_RE.findall(transcribed.lower())

    corrections: list[tuple[str, str]] = []
    seen_phrases: set[str] = set()
    used: set[int] = set()          # positions already corrected or claimed

    def emit(phrase: str, entry: str, positions) -> None:
        used.update(positions)
        if phrase not in seen_phrases:
            seen_phrases.add(phrase)
            corrections.append((phrase, entry))

    # Pass 0: entries of several words, longest first.
    phrases = sorted((e for e in entries if len(e[0]) > 1), key=lambda e: -len(e[0]))
    for etoks, entry in phrases:
        n = len(etoks)
        for i in range(len(words) - n + 1):
            span = range(i, i + n)
            if any(j in used for j in span):
                continue
            window = words[i:i + n]
            if all(_is_everyday(t) for t in window):
                continue        # "the office" stays as said, even for "The Office"
            if not any(t == e for t, e in zip(window, etoks)):
                continue
            if all(t == e or (not _is_everyday(t)
                              and _single_word_score(t, e, threshold) is not None)
                   for t, e in zip(window, etoks)):
                emit(" ".join(window), entry, span)

    singles = [(etoks[0], entry) for etoks, entry in entries if len(etoks) == 1]
    exact = {}
    for vword, entry in singles:
        exact.setdefault(vword, entry)

    # Before the single words: two words in a row that spell a single-word
    # entry letter for letter are that entry ("cobie qc" -> COBieQC). Pass 2
    # has always taken such a join, but only after pass 1, and when the first
    # word was an entry too (COBie) pass 1 had claimed it: "COBie qc". Not
    # for a pair of everyday words ("mark down" with Mark and Markdown
    # listed): pass 1 claims an everyday word that is an entry as the word
    # the speaker said, and that is left as it was.
    for i in range(len(words) - 1):
        if i in used or i + 1 in used:
            continue
        a, b = words[i], words[i + 1]
        entry = exact.get(a + b)
        if entry is None or len(a + b) < 4 or (_is_everyday(a) and _is_everyday(b)):
            continue
        emit(f"{a} {b}", entry, (i, i + 1))

    # Pass 1: single words.
    for i, word in enumerate(words):
        if i in used:
            continue
        if _is_everyday(word):
            # An everyday word is what the speaker said, not a near-miss of
            # a name; and its capitals are left alone too ("will", not
            # "Will"). Claimed, so pass 2 does not join it either.
            if word in exact:
                used.add(i)
            continue
        if word in exact:
            # Exact (case-insensitive) match: the entry's spelling and
            # capitals ("cobie" -> COBie). apply_vocab_corrections only
            # reports it when the text actually changes.
            emit(word, exact[word], (i,))
            continue
        best, best_score = None, None
        for vword, entry in singles:
            score = _single_word_score(word, vword, threshold)
            if score is not None and (best_score is None or score > best_score):
                best, best_score = entry, score
        if best is not None:
            emit(word, best, (i,))

    # Pass 2 — bigram collapse against single-word vocab entries.
    # We only target vocab terms that are themselves single words (no spaces),
    # because the failure mode is "Whisper split a compound into two words".
    # The 0.70 bar catches "Nash can" ↔ "Ashkan" (similarity 0.71), but on its
    # own it also admitted ordinary pairs ("add an" -> Aidan), so every
    # candidate must also pass _bigram_join_matches (rule above it).
    bigram_threshold = max(0.65, threshold - 0.05)
    single_vocab_words = [(v, e) for v, e in singles if len(v) >= 4]
    for i in range(len(words) - 1):
        if i in used or i + 1 in used:
            continue
        a, b = words[i], words[i + 1]
        glued = a + b
        for vword, entry in single_vocab_words:
            max_len = max(len(glued), len(vword))
            if max_len < 4:
                continue
            # _bigram_join_matches takes only an exact join or one within a
            # letter of the entry's length: skip the rest before paying for
            # the edit distance (most of the time on a long list).
            if glued != vword and abs(len(glued) - len(vword)) > 1:
                continue
            distance = _levenshtein_distance(glued, vword)
            similarity = 1 - (distance / max_len)
            if similarity >= bigram_threshold and _bigram_join_matches(
                    a, b, vword, similarity, bigram_threshold, threshold):
                # Substitute the literal "a b" two-word sequence (with the
                # space) so apply_vocab_corrections can replace it as a phrase.
                emit(f"{a} {b}", entry, (i, i + 1))
                break

    return corrections


def restore_lost_corrections(log_paths, min_count: int = 3) -> dict:
    """Once, after 3.15: keep the vocabulary fixes this person really relied on.

    3.15 stopped the matcher turning ordinary words into vocabulary entries,
    which also stopped fixes people depended on: for the maker, Whisper's
    "waffle" for Waffler (16 times), "mortar" for Morta (15) and "bim" for
    XBim (9). Reads the "Vocabulary corrections applied" lines in app.log
    (and the rotated app.log.1), and for every correction made at least
    ``min_count`` times that the current matcher no longer makes, saves the
    heard word as a "sounds like" spelling of that entry, so it is fixed
    again. Returns {entry: [spellings added]}. Never raises.
    """
    import re as _re
    from pathlib import Path
    try:
        vocab = load_vocab()
        if not vocab:
            return {}
        sounds = load_sounds_like(vocab)
        counts = {}
        for p in log_paths:
            try:
                text = Path(p).read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for line in text.splitlines():
                if "Vocabulary corrections applied:" not in line:
                    continue
                for heard, used in _re.findall(r"'([^']+)' → '([^']+)'", line):
                    counts[(heard, used)] = counts.get((heard, used), 0) + 1
        entries = {w: w for w in vocab}
        added = {}
        for (heard, used), n in sorted(counts.items(), key=lambda kv: -kv[1]):
            if n < min_count or used not in entries or heard.casefold() == used.casefold():
                continue
            if len(heard.split()) > 3 or any(heard.casefold() == s.casefold()
                                             for ss in sounds.values() for s in ss):
                continue
            if is_everyday_entry(heard):
                # "your" for Nour, "add an" for Aidan: the old matcher's
                # mistakes, made often, are not fixes anyone relied on. This
                # step saved "your" and "our" as spellings of a name (real
                # use, 2026-10), and 13 dictations had "your" pasted as it.
                continue
            fixed, _ = apply_vocab_changes(f"we talked about {heard} today", vocab, sounds or None)
            if used in fixed:
                continue   # still corrected: nothing lost
            sounds.setdefault(used, []).append(heard)
            added.setdefault(used, []).append(heard)
        if added:
            result = save_vocab(vocab, sounds)
            if not result.get("ok"):
                return {}
        return added
    except Exception as e:
        _wlog(f"[vocab] restoring earlier corrections skipped ({type(e).__name__}: {e})")
        return {}


def apply_vocab_changes(transcribed: str, vocab: list[str],
                        sounds_like=None, kept=None) -> tuple[str, list[tuple[str, str]]]:
    """Apply vocabulary corrections to transcribed text.

    Returns (corrected_text, changes), where each change is (heard, used):
    the words as they stood in the text and the entry that replaced them,
    once per distinct change and only where the text actually changed. A
    transcript that already reads "Morta" is no longer reported as
    "'morta' → 'Morta'": before 3.15 every exact match was logged as a
    correction, so the log could not tell a fix from no change.

    One pass over the text: a replacement is never matched again by a later
    correction. A multi-word mishearing may be written with spaces, hyphens
    or an apostrophe between its words: Whisper wrote "post-grass" for
    spoken "Postgres" when tested on real audio.

    ``sounds_like`` ({entry: [spellings]}, see clean_sounds_like): an entry
    with spellings is matched by them and by its own spelling, and loosely
    like any other entry. The spellings are taken first; the loose matching
    runs on the text between them. A spelling that is one everyday word ("your") is taken
    only once the person has kept it (``kept``, read from
    vocab_sounds_kept.json when None); until then it is not a match at all,
    whatever the spellings file says.
    """
    text, changes, _spans = apply_vocab_marked(transcribed, vocab, sounds_like, kept)
    return text, changes


def apply_vocab_marked(transcribed: str, vocab: list[str], sounds_like=None, kept=None):
    """apply_vocab_changes, plus where each replacement is in the result:
    (text, changes, spans), spans being (start, end) in the returned text.
    Vocabulary's "Try a sentence" marks the words it changed with them."""
    if not vocab or not transcribed:
        return transcribed, [], []
    rules = _sounds_rules(vocab, sounds_like, kept)
    if not rules:
        return _apply_loose(transcribed, vocab)
    # Every entry is matched loosely too, with or without spellings: a
    # spelling adds a match and takes none away. (At first an entry with
    # spellings left the loose matching, and "Wuffler" stayed "Wuffler"
    # because Waffler had "waffle" and "woffler".)
    loose = [e for e in vocab if isinstance(e, str)]
    pattern = re.compile("|".join(
        rf"(?<![^\W_])(?P<r{n}>{p})(?![^\W_])" for n, (p, _e, _own) in enumerate(rules)),
        re.IGNORECASE)
    out, changes, spans = [], [], []
    length = 0

    def add_loose(segment):
        nonlocal length
        fixed, ch, sp = _apply_loose(segment, loose)
        spans.extend((a + length, b + length) for a, b in sp)
        for c in ch:
            if c not in changes:
                changes.append(c)
        out.append(fixed)
        length += len(fixed)

    pos = 0
    for m in pattern.finditer(transcribed):
        add_loose(transcribed[pos:m.start()])
        heard = m.group(0)
        _p, entry, own = rules[int(m.lastgroup[1:])]
        if (own and heard.casefold() != entry.casefold()
                and not any(c == entry for _h, c in fuzzy_match_word(heard, [entry]))):
            # The entry's own spelling without its accents or with a letter
            # doubled ("Siobhan", "cobbie") is fixed only where the loose
            # matching would fix it, so "anna" never becomes Ana.
            add_loose(heard)
        elif heard != entry:
            if (heard, entry) not in changes:
                changes.append((heard, entry))
            spans.append((length, length + len(entry)))
            out.append(entry)
            length += len(entry)
        else:
            out.append(heard)
            length += len(heard)
        pos = m.end()
    add_loose(transcribed[pos:])
    return "".join(out), changes, spans


# Between the words of a spelling, what may be heard: a space, hyphen or
# apostrophe, or nothing ("post hog" also takes "posthog" and "post-hog").
_SOUNDS_SEP = r"[\s'’\-]*"


def _own_letters(token: str) -> str:
    """A letters-only word of an entry as a pattern that also takes it
    without its accents and with any letter doubled or single ("Siobhán"
    takes "Siobhan", "COBie" takes "cobbie"), as the loose matching does
    with _fold_accents and _collapse_doubles. apply_vocab_marked then
    keeps a match only where fuzzy_match_word agrees."""
    out = []
    for ch in token:
        base = _fold_accents(ch)
        if base and base != ch.lower():
            out.append(f"(?:{re.escape(ch)}|{re.escape(base)})+")
        else:
            out.append(re.escape(ch) + "+")
    return "".join(out)


# A spelling with anything but letters, digits, spaces, hyphens and
# apostrophes (".net", "C#") is matched with its symbols as written, never
# as its letters alone: ".net" used to rewrite every "net".
_SOUNDS_SYMBOL_RE = re.compile(r"[^\w\s'’\-]|_")


def _sounds_rules(vocab, sounds_like, kept=None):
    """(pattern, entry, own) for every spelling of the entries that have
    some, and for each such entry's own spelling (so "posthog" still
    becomes PostHog, and "Siobhan" Siobhán), longest first. ``own`` marks
    a letters-only entry's own spelling, which is checked against the loose
    matching (an entry with digits or symbols is matched whole, as
    _symbol_entries does). An own spelling made only of everyday words
    is left out, as everywhere else ("will" stays "will" with Will
    listed). A spelling that is one everyday word ("your") and has not
    been kept by the person (``kept``, {entry: [spellings]}; the saved
    answers when None) is left out: it is never a match, whoever or
    whatever wrote it into the spellings file."""
    if not sounds_like or not isinstance(vocab, list):
        return []
    words = clean_vocab(vocab[:VOCAB_MAX_ENTRIES])
    sounds = clean_sounds_like(sounds_like, words)
    if kept is None:
        kept = load_sounds_kept(words) if any(
            is_everyday_spelling(s) for v in sounds.values() for s in v) else {}
    kept = _kept_pairs(kept, sounds)
    rules = []
    for entry, spellings in sounds.items():
        if len(entry) > VOCAB_MAX_ENTRY_LEN:
            continue
        for s in spellings:
            if _SOUNDS_SYMBOL_RE.search(s):
                pat = _symbol_pattern(s)
                if not pat:
                    continue
            else:
                tokens = re.findall(r"[^\W_]+", s)
                pat = _SOUNDS_SEP.join(re.escape(t) for t in tokens)
            if is_everyday_spelling(s) and s not in kept.get(entry, []):
                continue
            rules.append((pat, entry, False, len(s)))
        letters = bool(_ENTRY_RE.fullmatch(entry))
        if letters:
            tokens = re.split(r"[\s'’\-]+", entry)
            if all(_is_everyday(t.lower()) for t in tokens):
                continue
            own = _PHRASE_SEP.join(_own_letters(t) for t in tokens)
        else:
            own = _symbol_pattern(entry)
            if not own:
                continue
        rules.append((own, entry, letters, len(entry)))
    rules.sort(key=lambda r: -r[3])
    return [(p, e, own) for p, e, own, _n in rules]


def _apply_loose(transcribed: str, vocab: list[str]):
    """The matching for entries without spellings: fuzzy_match_word and
    the entries with digits or symbols. (text, changes, spans)."""
    if not vocab or not transcribed:
        return transcribed, [], []

    corrections = fuzzy_match_word(transcribed, vocab)
    symbols = _symbol_entries(vocab)
    if not corrections and not symbols:
        return transcribed, [], []

    target = {}
    for misheard, correct in corrections:
        target.setdefault(tuple(misheard.split()), correct)
    keys = sorted(target, key=lambda k: (-len(k), -sum(map(len, k))))
    parts = []
    # Entries with digits or symbols first, so "gpt-4o" is taken whole
    # before any letters-only correction could claim its "gpt".
    for n, (sym_pattern, _entry) in enumerate(symbols):
        parts.append(rf"(?<![^\W_])(?P<s{n}>{sym_pattern})(?![^\W_])")
    if keys:
        alternation = "|".join(_PHRASE_SEP.join(re.escape(w) for w in k) for k in keys)
        parts.append(r"(?<![^\W\d_])(?P<w>" + alternation + r")(?![^\W\d_])")
    pattern = re.compile("|".join(parts), re.IGNORECASE)

    changes: list[tuple[str, str]] = []
    spans: list[tuple[int, int]] = []
    out = []
    length = pos = 0
    for m in pattern.finditer(transcribed):
        piece = transcribed[pos:m.start()]
        out.append(piece)
        length += len(piece)
        pos = m.end()
        heard = m.group(0)
        group = m.lastgroup or ""
        if group.startswith("s"):
            correct = symbols[int(group[1:])][1]
        else:
            correct = target.get(tuple(_WORD_RE.findall(heard.lower())))
        if correct is None or heard == correct:
            out.append(heard)
            length += len(heard)
            continue
        if (heard, correct) not in changes:
            changes.append((heard, correct))
        spans.append((length, length + len(correct)))
        out.append(correct)
        length += len(correct)
    out.append(transcribed[pos:])
    return "".join(out), changes, spans


# Separators heard in place of one written in an entry with digits or symbols
# ("GPT-4o" heard as "gpt 4o", "COVID-19" as "covid19", "Node.js" as "node js").
_SYMBOL_GAP_CHARS = frozenset(" -.")
_SYMBOL_RUN_RE = re.compile(r"([^\W\d_]+)|(\d+)|(\s+)|(.)", re.S)


def _symbol_pattern(entry: str):
    """A regular expression for an entry with digits or symbols, or None.

    Its letters and digits must be heard in order, in any capitals. Where
    the entry has a space, hyphen or full stop between them, any one of
    those, or nothing, may be heard instead; where letters and digits touch
    ("M365", "GPT4"), only nothing or a hyphen, so "a 1" never becomes A1.
    Any other symbol (C++, C#, AT&T) must be heard as written.
    """
    runs = []                     # ("alnum", text) | ("gap", text) | ("sym", char)
    for letters, digits, space, other in _SYMBOL_RUN_RE.findall(entry):
        if letters or digits:
            runs.append(("alnum", letters or digits))
        elif space or other in _SYMBOL_GAP_CHARS:
            if runs and runs[-1][0] == "gap":
                runs[-1] = ("gap", runs[-1][1] + (space or other))
            else:
                runs.append(("gap", space or other))
        else:
            runs.append(("sym", other))
    if not any(kind == "alnum" and re.search(r"[^\W\d_]", text) for kind, text in runs):
        return None               # nothing to correct in "365" or "++"
    out = []
    for i, (kind, text) in enumerate(runs):
        prev_alnum = i > 0 and runs[i - 1][0] == "alnum"
        next_alnum = i + 1 < len(runs) and runs[i + 1][0] == "alnum"
        if kind == "alnum":
            if prev_alnum:
                out.append("-?")  # letters and digits touching in the entry
            out.append(re.escape(text))
        elif kind == "gap":
            if prev_alnum and next_alnum:
                out.append(r"[\s\-.]?")
            elif text.strip():
                out.append(re.escape(text.strip()))   # a leading or trailing ".": ".NET"
        else:
            out.append(re.escape(text))
    return "".join(out)


def _symbol_entries(vocab):
    """(pattern, entry) for each entry with digits or symbols, longest first.

    These are not letters-only words, so _ENTRY_RE leaves them out of the
    fuzzy passes; they are matched whole instead ("gpt-4o" -> GPT-4o)."""
    out = []
    for entry in vocab[:VOCAB_MAX_ENTRIES] if isinstance(vocab, list) else []:
        if not isinstance(entry, str):
            continue
        entry = " ".join(entry.split())
        if not entry or len(entry) > VOCAB_MAX_ENTRY_LEN or _ENTRY_RE.fullmatch(entry):
            continue
        pattern = _symbol_pattern(entry)
        if pattern:
            out.append((pattern, entry))
    out.sort(key=lambda pe: -len(pe[1]))
    return out


def apply_vocab_corrections(transcribed: str, vocab: list[str],
                            sounds_like=None) -> tuple[str, list[str]]:
    """
    Apply vocabulary corrections to transcribed text.
    Returns tuple of (corrected_text, list_of_corrections), each correction
    written "'heard' → 'used'" for the log. See apply_vocab_changes.
    """
    corrected, changes = apply_vocab_changes(transcribed, vocab, sounds_like)
    return corrected, [f"'{heard}' → '{used}'" for heard, used in changes]


# Whisper's most common silence-hallucinations. When the audio is empty or
# near-empty, the model's training corpus (heavy on YouTube transcripts) leaks
# through as canned closing-line phrases. We strip these when they're the
# entire output — never substring-match, since a real recording can mention
# them in passing ("did you see that 'thanks for watching' ad?").
_WHISPER_HALLUCINATIONS = frozenset(s.strip().lower() for s in [
    "thanks for watching",
    "thanks for watching!",
    "thanks for watching.",
    "thank you for watching",
    "thank you for watching!",
    "thank you for watching.",
    "thanks for watching, and i'll see you in the next video.",
    "see you in the next video",
    "see you next time",
    "please subscribe",
    "please like and subscribe",
    "don't forget to like and subscribe",
    "like and subscribe",
    "subscribe to my channel",
    "[music]",
    "[applause]",
    # ── v3.14.97 — decoder derailments seen on real clips (see
    # _DERAIL_TAIL_RE): list completions and the Amara credit line.
    "and the rest of the team",
    "the rest of the team",
    "and the likes",
    "and so on",
    "subtitles by the amara.org community",
    "you",  # Whisper's most common 1-token hallucination on noise
    ".",
    # ── v3.14.39 — short-clip Whisper hallucinations ──────────────────
    # Complementary to v3.14.38's styling-prompt fix. v3.14.38 stops the
    # LLM styler from generating filler-tails like "and many more"; this
    # catches the upstream case where Whisper ITSELF hallucinates these
    # phrases on <1 s near-silent audio (so the styling LLM never even
    # runs — local pass-through emits the Whisper output verbatim).
    # User log on 14 May: 28 instances of literal "Done: and more." with
    # `styling (local): 0ms` — every one was a Whisper-layer hallucination.
    "and more",
    "and more.",
    "and more!",
    "and more...",
    # Sign-offs that show up on very short clips of room noise.
    "bye",
    "bye.",
    "bye!",
    "bye-bye",
    "bye bye",
    "goodbye",
    "goodbye.",
    "thank you",
    "thank you.",
    "thank you!",
    "thanks",
    "thanks.",
    "okay",
    "okay.",
    "ok",
    "ok.",
    "yeah",
    "yeah.",
    "uh",
    "um",
    "hmm",
    "mhm",
])


def _is_whisper_hallucination(text: str) -> bool:
    """True if the entire transcript is a known Whisper boilerplate hallucination.

    Whisper produces YouTube outro lines ("Thanks for watching!", "Please
    subscribe", etc.) when fed silence or very low-energy audio. The vocab
    echo filter doesn't catch these because they don't overlap with vocab.
    Only triggers when the cleaned text is *exactly* one of the canned
    phrases — a real utterance that mentions one of them in context is left
    alone.
    """
    if not text:
        return False
    cleaned = text.strip().lower().rstrip(".,!?")
    if not cleaned:
        return True
    # Compare against both raw and trailing-punct-stripped forms.
    return text.strip().lower() in _WHISPER_HALLUCINATIONS or cleaned in _WHISPER_HALLUCINATIONS


# The stock phrases above that people really say as a whole dictation, a quick
# reply to a message. With a voice beyond doubt under them (_MIN_VOICED_S on the
# strict measure) they are kept however short the take (transcribe_sync). Not
# a bare "you", a filler, a full stop or a channel outro: those are what
# Whisper writes for a short sound, and nobody needs them pasted.
_SHORT_REPLIES = frozenset([
    "thank you", "thanks", "ok", "okay", "yeah", "bye", "bye bye", "bye-bye", "goodbye",
])


def _is_short_reply(text: str) -> bool:
    """Is this whole transcript one of _SHORT_REPLIES (any case, any final
    punctuation)?"""
    if not isinstance(text, str):
        return False
    return text.strip().lower().rstrip(".,!?") in _SHORT_REPLIES


def _is_vocab_echo(text: str, vocab: list) -> bool:
    """Detect when Whisper echoed the vocab prompt instead of transcribing.

    Whisper sometimes regurgitates the `prompt` argument verbatim when given
    silence or low-quality audio. Catches that specific failure so the vocab
    list doesn't get pasted as output when the user records nothing.
    """
    if not vocab or not text:
        return False

    text_tokens = set(re.findall(r"\w+", text.lower()))
    if not text_tokens:
        return False

    vocab_tokens = set()
    for word in vocab:
        for tok in re.findall(r"\w+", str(word).lower()):
            vocab_tokens.add(tok)
    if not vocab_tokens:
        return False

    # Exact match of the comma-joined prompt form (with/without trailing punct)
    prompt_form = ", ".join(str(w) for w in vocab).lower().strip().rstrip(".,!?")
    if text.lower().strip().rstrip(".,!?") == prompt_form:
        return True

    overlap = text_tokens & vocab_tokens
    ratio = len(overlap) / len(text_tokens)

    # Every distinct token in the output is a vocab token — no real words at
    # all, so whatever the length this is just regurgitation of the prompt.
    if ratio >= 1.0:
        return True

    # Short transcript (<= 10 distinct words) dominated by vocab tokens.
    # Real speech of that length almost never hits 50%+ vocab density unless
    # the user was literally reading their vocab list aloud.
    if len(text_tokens) <= 10 and ratio >= 0.5:
        return True

    # Original heuristic: output length is close to vocab length AND vocab
    # dominates. Catches the classic case where Whisper spits out the whole
    # vocab list with one or two extra filler tokens.
    if ratio >= 0.7 and len(text_tokens) <= len(vocab_tokens) + 2:
        return True

    return False


SPEECH_TARGET_DBFS = -20.0   # typical level of clear, close-mic speech
SPEECH_MAX_GAIN_DB = 30.0    # never lift a recording by more than this
SPEECH_PEAK_CEILING = 0.89   # about -1 dBFS: the boost never clips


def boost_quiet_speech(audio_bytes: bytes):
    """Lift a quiet recording to a normal speech level before Whisper.

    Some microphones (and Windows "voice clarity" processing) hand Waffler
    speech around -40 to -47 dBFS, where clear dictation sits near -20. On
    those levels Whisper drops quiet stretches of speech. This measures the
    level of the voiced 30 ms frames only (so pauses do not drag it down),
    raises the whole recording towards SPEECH_TARGET_DBFS by at most
    SPEECH_MAX_GAIN_DB, sized so the loudest speech reaches about
    SPEECH_PEAK_CEILING; the rare samples above it (clicks, knocks) are
    rounded off by a soft limiter, so it never hard-clips. Loud recordings are never turned down, silence is left alone, and
    anything that is not 16-bit PCM WAV is passed through unchanged.
    """
    import io
    import wave
    try:
        import numpy as np
        with wave.open(io.BytesIO(audio_bytes), "rb") as r:
            params = r.getparams()
            if params.sampwidth != 2:
                return audio_bytes
            a = np.frombuffer(r.readframes(params.nframes), dtype=np.int16).astype(np.float32)
        a /= 32768.0            # in place: an exact halving 15 times, and no second copy of the take
        if a.size == 0:
            return audio_bytes
        peak = float(np.abs(a).max())
        if peak <= 0.0:
            return audio_bytes
        frame = max(1, int(params.framerate * params.nchannels * 0.03))
        n = a.size // frame
        if n == 0:
            return audio_bytes
        rms = np.sqrt((a[: n * frame].reshape(n, frame) ** 2).mean(axis=1))
        floor = float(np.percentile(rms, 10))
        voiced = rms[rms > max(floor * 4.0, 10 ** (-70 / 20))]
        if voiced.size == 0:
            return audio_bytes
        level = float(np.median(voiced))
        gain = 10 ** ((SPEECH_TARGET_DBFS - 20 * np.log10(level)) / 20)
        # Size the boost by the loudest speech, not by a stray click or knock:
        # the top 0.1% of samples may exceed the ceiling, and those are
        # rounded off by a soft limiter rather than allowed to clip.
        # overwrite_input: the same answer without a second copy of the whole
        # take (|a| is a temporary), which at 20 minutes is 77 MB.
        loud = max(float(np.percentile(np.abs(a), 99.9, overwrite_input=True)), 1e-6)
        gain = min(gain, 10 ** (SPEECH_MAX_GAIN_DB / 20), SPEECH_PEAK_CEILING / loud)
        if gain <= 1.05:
            return audio_bytes
        # The same arithmetic on every sample, a block at a time: whole-take
        # copies of the scaled audio (float64, 154 MB for 20 minutes) and its
        # absolute value are never made.
        head = 1.0 - SPEECH_PEAK_CEILING
        pcm = np.empty(a.size, dtype=np.int16)
        step = 1 << 20
        for i in range(0, a.size, step):
            out = a[i:i + step] * gain
            over = np.abs(out) > SPEECH_PEAK_CEILING
            if over.any():
                x = np.abs(out[over]) - SPEECH_PEAK_CEILING
                out[over] = np.sign(out[over]) * (SPEECH_PEAK_CEILING + head * np.tanh(x / head))
            pcm[i:i + step] = (out * 32767.0).astype(np.int16)
        del a
        b = io.BytesIO()
        with wave.open(b, "wb") as w:
            w.setparams(params)
            w.writeframes(pcm.tobytes())
        _wlog(f"[whisper] quiet recording: speech at {20 * np.log10(level):.0f} dBFS, "
              f"boosted by {20 * np.log10(gain):.1f} dB")
        return b.getvalue()
    except Exception as e:
        _wlog(f"[whisper] volume boost skipped ({type(e).__name__}: {e})")
        return audio_bytes


def _pad_audio_with_silence(audio_bytes: bytes, padding_ms: int = 300) -> bytes:
    """Add silence padding to the start and end of a WAV clip.

    Whisper mis-transcribes short clips when the first or last syllable is
    partially clipped (common with hotkey-triggered recording, where PyAudio
    takes ~50-200ms to spin up the input stream). Padding gives Whisper's
    attention mechanism clean silence boundaries and prevents the language
    model from "guessing" at half-heard words.
    """
    import io
    import wave
    try:
        with wave.open(io.BytesIO(audio_bytes), "rb") as w:
            params = w.getparams()
            frames = w.readframes(w.getnframes())
        silence_frames = int(params.framerate * padding_ms / 1000)
        silence_bytes = b"\x00" * (silence_frames * params.sampwidth * params.nchannels)
        out = io.BytesIO()
        with wave.open(out, "wb") as w:
            w.setparams(params)
            w.writeframes(silence_bytes + frames + silence_bytes)
        return out.getvalue()
    except Exception:
        return audio_bytes


# Windows worked on at a time by _window_rms: 4,000 of 30 ms is 2 minutes, a
# 8 MB float copy, instead of one copy of the whole take.
_RMS_BLOCK_WINDOWS = 4000


def _window_rms(samples, win: int):
    """RMS of each consecutive ``win``-sample window of 16-bit ``samples`` (a
    trailing part-window is left out), as float32. The same numbers as
    squaring one float32 copy of the whole take, worked a block at a time, so
    a 20-minute take does not make two 77 MB copies to measure it."""
    import numpy as np
    n_win = len(samples) // win
    out = np.empty(n_win, dtype=np.float32)
    for a in range(0, n_win, _RMS_BLOCK_WINDOWS):
        b = min(n_win, a + _RMS_BLOCK_WINDOWS)
        block = samples[a * win:b * win].astype(np.float32).reshape(b - a, win)
        out[a:b] = np.sqrt(np.mean(block * block, axis=1))
    return out


def _split_audio_on_silence(
    audio_bytes: bytes,
    target_chunk_s: float = 120.0,
    hard_max_s: float = 150.0,
    window_ms: int = 30,
    min_silence_run_ms: int = 300,
    max_single_shot_bytes: int = 18 * 1024 * 1024,
) -> list:
    """Split a VERY long WAV clip into <= ~hard_max_s chunks at quiet points.

    v3.14.79 — threshold raised from 30 s to 150 s after the 30 s version made
    things WORSE, not better. The original premise (Whisper truncates clips
    over ~30 s) turned out to be false for Groq Whisper: live tests transcribed
    51 s, 64 s and 111 s real recordings FULLY and correctly in a single call.
    Meanwhile the 30 s chunking actively caused truncation — it split one
    reliable Groq call into 3+ separate calls, and on a rate-limited free tier
    (or when a silence boundary left a chunk mostly quiet) the later chunks came
    back nearly empty (observed live: a 55.5 s clip -> chunks of 70 / 9 / 0
    words). The inconsistency the user saw (lost content at the start, middle,
    or end) was exactly this: whichever chunk degraded.

    v3.14.80 made the trigger FILE SIZE, not duration (24 MB). v3.14.85
    lowered it to 18 MB after live evidence that near-max single uploads are
    UNRELIABLE on real networks: the same 23.2 MB WAV failed with a bare
    "Connection error." on Groq, succeeded on OpenAI, then failed on OpenAI
    twenty minutes later — a ~23 MB POST against a busy uplink is a coin
    flip, and the user experiences it as "half my recording is missing".
    Clips over 18 MB (~9.4 min; rarer than 1 in 200 recordings) now split at
    silence into ~120 s chunks whose ~4 MB uploads are reliably small (a
    4-min chunk was proven live to transcribe 100% complete). Everything
    under 18 MB — every normal dictation — still goes single-shot, which
    remains the path that reliably transcribes the whole thing.

    Returns a list of WAV-byte chunks. For clips short enough (the overwhelming
    common case), unusual formats, or any error, returns ``[audio_bytes]``
    unchanged — the single-shot path.
    """
    import io
    import wave
    try:
        import numpy as np
        with wave.open(io.BytesIO(audio_bytes), "rb") as w:
            params = w.getparams()
            frames = w.readframes(w.getnframes())
        framerate = params.framerate
        sampwidth = params.sampwidth
        nchannels = params.nchannels
        nframes = params.nframes

        # Single-shot unless the FILE itself is large enough to risk the
        # provider upload limit. Whisper transcribes multi-minute clips fully in
        # one call, so chunking now exists ONLY as a last-resort guard against
        # the ~25 MB file-size cap — not as a duration limit. At 16 kHz mono
        # 16-bit (32 KB/s) the 18 MB threshold is ~9.4 min, and Waffler
        # stops a recording at 20 min (src/take_limit.py, 38 MB), so a take of
        # up to ten pieces is the longest this ever makes. Every ordinary
        # dictation goes single-shot. (Splitting by *duration* used to cause
        # the very truncation it was meant to prevent — see the module history
        # above. This is the "chunking removed" change.)
        if (
            len(audio_bytes) <= max_single_shot_bytes
            or sampwidth != 2
            or nchannels != 1
            or nframes == 0
        ):
            return [audio_bytes]

        samples = np.frombuffer(frames, dtype=np.int16)
        win = max(1, int(framerate * window_ms / 1000))
        n_win = len(samples) // win
        if n_win < 2:
            return [audio_bytes]

        # Per-window RMS energy.
        rms = _window_rms(samples, win)

        # Silence threshold: a small fraction of the median energy, floored at
        # an absolute value so a near-silent recording doesn't flag everything.
        # 0.15 * median sits well below speech but above room tone / breaths.
        sil_thresh = max(150.0, float(np.median(rms)) * 0.15)
        is_sil = rms < sil_thresh

        target_win = max(1, int(target_chunk_s * 1000 / window_ms))
        hard_win = max(target_win + 1, int(hard_max_s * 1000 / window_ms))
        min_run = max(1, int(min_silence_run_ms / window_ms))

        # Greedy cut points (window indices): once a chunk passes the target
        # length, cut at the next silence run; if none appears by the hard max,
        # force-cut so a continuous loud monologue is still bounded.
        cuts = []
        start = 0
        i = 0
        while i < n_win:
            length = i - start
            if length >= hard_win:
                cuts.append(i)
                start = i
                i += 1
                continue
            if length >= target_win and is_sil[i]:
                run_end = min(i + min_run, n_win)
                if bool(np.all(is_sil[i:run_end])):
                    cuts.append(i)
                    start = i
                    while i < n_win and is_sil[i]:
                        i += 1
                    continue
            i += 1

        if not cuts:
            return [audio_bytes]

        boundaries = [0] + [c * win for c in cuts] + [len(samples)]
        chunks = []
        for a, b in zip(boundaries[:-1], boundaries[1:]):
            if b - a < win:  # skip empty / sub-window slivers
                continue
            seg = samples[a:b].tobytes()
            buf = io.BytesIO()
            with wave.open(buf, "wb") as ww:
                ww.setnchannels(nchannels)
                ww.setsampwidth(sampwidth)
                ww.setframerate(framerate)
                ww.writeframes(seg)
            chunks.append(buf.getvalue())

        return chunks if len(chunks) >= 2 else [audio_bytes]
    except Exception as e:
        _wlog(f"[whisper] chunk-split failed, using single-shot: {e}")
        return [audio_bytes]


# Below this many measured seconds of speech a clip is treated as effectively
# silent, which is the only situation where discarding transcript text is
# justified. Measured from the audio, never inferred from the text.
_NEAR_SILENCE_S = 1.5


# The join artefact (3.16.3): an invented thanks segment after a sentence the
# speaker left unfinished. Whisper joins segments with a plain space, so it
# reads "...or maybe we could just Thank you.": a capital after a lower-case word (a comma
# at most between them), then at most a known tail and the end of the text.
_JOIN_THANKS_RE = re.compile(
    r"(?P<prev>[^\W\d_]+),?\s+(?P<thanks>(?:Thank you|Thanks)"
    r"(?i:\s+(?:very much|so much|so very much|a lot|from the heart"
    r"|from the bottom of my heart|for watching|for listening|for your (?:time|attention)))"
    r"{0,2})[.!]*\s*$")


def _strip_hallucinations(text: str, speech_seconds: float = None, *,
                          voiced_seconds: float = None,
                          trailing_silence_s: float = None,
                          end_said: bool = False) -> str:
    """Remove stock Whisper outros without eating the speaker's own words.

    Whisper's training data skews to YouTube, so on silence or poor audio it
    invents channel-end outros. Those are APPENDED AFTER a finished clause.
    Legitimate speech that happens to end with the same words is
    GRAMMATICALLY INTEGRATED into the sentence:

        hallucination : "That is the plan. Thanks for watching!"
        real speech   : "The tutorial ends by saying thanks for watching."

    Before v3.14.86 the patterns were anchored only to end-of-string, so both
    were truncated. Reproduced offline: "Please send the deck to Priya and
    thank you." -> "...to Priya and"; "Over to you." -> "Over to";
    "...benefits and more." -> "...benefits"; "Thank you." -> "". That is
    silent, unrecoverable loss of the user's words, and the dangling function
    word ("Over to") is the signature of a phrase that was never an outro.

    Three guards, in order of strength:

    1. BOUNDARY. A phrase is only a candidate when it starts its own sentence.
       Unambiguous YouTube outros also accept a comma boundary ("...Monday,
       please subscribe!"); short high-risk phrases ("thank you", bare "you",
       "and more") require a full stop, because they are everywhere in
       ordinary speech.
    2. NO DANGLING WORD. If removing the phrase would leave a trailing
       conjunction/preposition, it was integrated speech — the strip is
       rejected.
    3. AUDIO EVIDENCE. ``speech_seconds`` (measured, not guessed) decides the
       genuinely ambiguous cases. A transcript is never blanked when the
       recording actually contained speech; "Thank you." with four seconds of
       speech is the user talking, the same text on a silent clip is not.

    ``speech_seconds=None`` means "unknown" and keeps the conservative
    behaviour: guards 1 and 2 still apply, so integrated speech is safe.

    Two more pieces of audio evidence (3.16.3), each None when unknown, which
    keeps the behaviour above:

    ``voiced_seconds`` is the strict measure (_voiced_seconds). A transcript
    that is nothing but a stock phrase is kept on measured speech only when
    some of the take was voiced beyond doubt, _MIN_VOICED_S. The loose
    measure counts a lifted noise floor as speech: 2.1 s of the owner's room
    noise read 2.0 s, and its "Thank you." was pasted. It decides nothing
    else.

    ``trailing_silence_s`` is the silent end the cut measured
    (_trim_silent_tail). When it is at least _TAIL_MIN_S, a final "Thank
    you." or "Thanks." (with at most a known tail such as "very much" or "for
    watching") written with a capital straight after a lower-case word, with
    no full stop between, is a segment join, not speech: "...expand on the
    summary Thank you." loses its last two words. Guard 2 still applies
    ("...to Priya and Thank you." stays). The caller leaves it None when
    Groq's segments showed a voice under that thanks.

    Two more since the dictation audit (December 2026):

    ``end_said`` True is evidence the end of the take was spoken: Groq's
    segments showed a voice under a final thanks, or the take ended on the
    voice (its silent end under _TAIL_MIN_S). A final own-sentence "Thank
    you.", "Thanks." or "you" is then the speaker's, and stays: before, every
    closing "Thank you." after a full stop was taken off, whatever the audio
    said. The channel outros and the list completions are not vouched for by
    it (a derailed decoder writes those over the voice it replaced).

    A ``voiced_seconds`` of _MIN_VOICED_S or more vouches for a take on its
    own: such a take is never near silence, however short. A quick "OK." or
    "Yes, thank you." in a one-second take used to measure under
    _NEAR_SILENCE_S on the loose measure (a take that short cannot reach it)
    and was blanked although the strict measure showed a clear voice.
    """
    # Unambiguous channel outros: accept a sentence end OR a comma before them.
    _STRONG_TAIL_PATTERNS = [
        r"thanks for watching[.!?]*",
        r"thanks for listening[.!?]*",
        r"(?:please|remember to|don'?t forget to|and|like and|so please)\s+subscribe[.!?]*",
        r"subscribe to (?:my|the|our) channel[.!?]*",
        r"subscribe[.!?]*",
        r"see you (?:in the next one|next time|later|in the next video)[.!?]*",
        r"hit the like button[.!?]*",
        r"smash that like button[.!?]*",
        r"subtitles by .*",
        r"translated by .*",
        r"captioned by .*",
        r"closed\s+caption(?:s|ing)?\s+(?:by|provided\s+by)\s+.*",
        r"caption(?:s|ing)?\s+provided\s+by\s+.*",
    ]
    # Short phrases that are common in real speech: own-sentence only. A
    # thanks (or a bare "you") that the audio says was spoken (``end_said``)
    # is never a candidate: _THANKS_TAIL_PATTERNS are left out then.
    _THANKS_TAIL_PATTERNS = [
        r"thank you[.!?]*",
        r"thanks[.!?]*",
        r"you[.!?]*",
    ]
    _WEAK_TAIL_PATTERNS = [
        r"(?:and|with|plus)\s+(?:many\s+|much\s+|lots\s+)?more[.!?]*",
        # List completions the decoder falls into after a weak window (see
        # _DERAIL_TAIL_RE). Own-sentence only: "...to Karin and the rest of
        # the team." inside a sentence is real speech and is left alone.
        r"(?:and\s+)?the rest of the team[.!?]*",
        r"and the likes[.!?]*",
        r"thank you for watching[.!?]*",
    ]
    # A trailing one of these proves the removed phrase was part of the clause.
    _DANGLING = {
        "and", "to", "for", "of", "with", "or", "plus", "by", "saying", "the",
        "a", "an", "but", "so", "that", "is", "are", "was", "were", "than",
        "from", "into", "about", "at", "on", "in",
    }

    if not text or not text.strip():
        return ""

    stripped = text.strip()
    original = stripped
    had_speech = speech_seconds is not None and speech_seconds >= _NEAR_SILENCE_S
    if had_speech and voiced_seconds is not None and voiced_seconds < _MIN_VOICED_S:
        # Measured "speech" with nothing voiced beyond doubt is a lifted
        # noise floor: it cannot vouch for a take that is only a stock phrase.
        had_speech = False
    # Voice beyond doubt vouches for a take however short it is: a quick
    # "OK." cannot add up to _NEAR_SILENCE_S on the loose measure.
    voiced = voiced_seconds is not None and voiced_seconds >= _MIN_VOICED_S
    if voiced:
        had_speech = True
    # Evidence of silence licenses aggressive filtering; absence of evidence
    # does not. On a clip measured as effectively silent the ENTIRE transcript
    # is model invention, so the boundary and dangling-word guards (which exist
    # to protect real speech) are stood down and the original end-anchored
    # patterns apply. This is the case v3.14.39 was written for: Whisper
    # emitting "and more." on a sub-second clip. A take with a voice beyond
    # doubt in it is not near silence.
    near_silent = (speech_seconds is not None and speech_seconds < _NEAR_SILENCE_S
                   and not voiced)

    def _tidy(s: str) -> str:
        # Drop a comma/semicolon left dangling by a strip, but keep terminators.
        return re.sub(r"[,;\s]+$", "", s).strip()

    def _try(patterns, boundary):
        nonlocal stripped
        for pat in patterns:
            # Near-silence: match the bare pattern anywhere at the end.
            expr = (r"\s*(?:" + pat + r")\s*$") if near_silent else (
                boundary + r"\s*(?:" + pat + r")\s*$")
            m = re.search(expr, stripped, flags=re.IGNORECASE)
            if not m:
                continue
            candidate = _tidy(stripped[: m.start()])
            if not near_silent:
                # Guard 2: never leave a dangling function word.
                words = candidate.rstrip(".!?,").split()
                if words and words[-1].lower() in _DANGLING:
                    continue
                # Guard 3: never blank real speech.
                if not candidate and had_speech:
                    continue
            stripped = candidate

    _try(_STRONG_TAIL_PATTERNS, r"(?:^|(?<=[.!?])|(?<=,))")
    _try(_WEAK_TAIL_PATTERNS if end_said else _THANKS_TAIL_PATTERNS + _WEAK_TAIL_PATTERNS,
         r"(?:^|(?<=[.!?]))")

    # The join artefact, on evidence that the take ended in silence (see the
    # docstring). On a near-silent take the patterns above already matched
    # without a boundary.
    if (not near_silent and trailing_silence_s is not None
            and trailing_silence_s >= _TAIL_MIN_S):
        m = _JOIN_THANKS_RE.search(stripped)
        if m and m.group("prev")[-1].islower():
            candidate = _tidy(stripped[: m.start("thanks")])
            words = candidate.rstrip(".!?,").split()
            if words and words[-1].lower() not in _DANGLING:
                stripped = candidate

    if not stripped or stripped in (".", ",", "!"):
        # Everything was boilerplate. Only honour that when the audio agrees
        # (or is unknown); with measured speech, keep the words.
        return original if had_speech else ""

    # A near-empty remainder after a strip used to be discarded unconditionally,
    # which deleted real short dictations. It is now an audio-evidenced call:
    # only discard when the clip was effectively silent.
    if (len(stripped) < len(original)
            and len(stripped.split()) <= 2
            and near_silent):
        return ""

    return stripped

# Per-request timeout (seconds) for a single transcription call. A chunked
# clip is <= ~30 s of audio, which Groq/OpenAI Whisper turn around in 1-5 s;
# 60 s is generous headroom but still abandons a wedged provider fast so we
# fail over to the next instead of hanging the dictation.
_TRANSCRIBE_TIMEOUT_S = 60.0

# The OpenAI backup's speech-to-text model. gpt-4o-mini-transcribe, the model
# before it, shuts down on 26 February 2027 and OpenAI names gpt-transcribe (or
# the streaming gpt-live-transcribe) as its replacement
# (developers.openai.com/api/docs/deprecations, checked 2026-11-03).
# gpt-transcribe takes the same multipart request (model, file, language,
# prompt, response_format "text": checked live 2026-11-03) at an estimated
# $0.0045 a minute; gpt-live-transcribe is $0.017 and built for live sessions,
# which a finished clip does not need.
OPENAI_TRANSCRIBE_MODEL = "gpt-transcribe"


def _openai_model_gone(exc: BaseException) -> bool:
    """OpenAI no longer serves the requested model (or this key can't reach
    it): ``model_not_found`` / "does not exist", the way the styler reads it."""
    lower = str(exc).lower()
    return any(m in lower for m in ("model_not_found", "model_decommissioned",
                                    "decommissioned", "does not exist"))

# Groq's upload path stalls and dies with a connection error on near-max
# files: proven live 2026-07-29 — a 23.2MB WAV failed ("Connection error.")
# while a 7.7MB clip from the same audio transcribed fine. Above this gate we
# skip Groq entirely and go straight to OpenAI, saving a doomed multi-second
# upload on exactly the recordings that are already the slowest. (With the
# 18MB chunk gate in _split_audio_on_silence no chunk should ever exceed
# this; it remains as an independent safety net.)
_GROQ_MAX_UPLOAD_BYTES = 18 * 1024 * 1024

# ── Transient-error retries and the Groq circuit-breaker ────────────────────
# Both SDK clients run with max_retries=0, so one dropped connection used to
# fail the call outright. With another provider configured that is fine: the
# next one takes the clip at once. But the recommended free setup is a Groq
# key alone, and there one blip also put Groq on a 30 s cooldown (1 h for an
# auth-looking error), during which every dictation failed with "no
# transcription backend available" and was saved as an unsent WAV. Real use
# logged 7 Groq connection errors and 5 lost dictations.
#
# Now: the LAST provider left to try gets up to _TRANSIENT_RETRIES more
# attempts on a timeout, a 5xx or a connection error, with jittered
# exponential backoff, and only while the time already spent on that provider
# plus the next wait stays inside _TRANSIENT_RETRY_BUDGET_S. A request that
# has already run into its 60 s timeout is therefore not repeated, so a
# retry can never double a long wait. Earlier providers are not retried:
# falling over to the next one is faster than waiting.
_TRANSIENT_RETRIES = 2
_TRANSIENT_BACKOFF_S = 0.6
_TRANSIENT_RETRY_BUDGET_S = 20.0
# Cooldowns only apply when another speech provider can take the clip. When
# Groq is the only one, it is never skipped: a skipped sole provider is a
# guaranteed failure, while a retried one usually works.
#
# These are the FIRST pause for a provider (any speech provider, not only
# Groq). Each failure in a row doubles it, up to net_health.COOLDOWN_CAP_S
# (5 minutes), and the first success starts it again: behind a VPN that blocks
# Groq the app stops touching it after a couple of dictations and goes straight
# to OpenAI, asking Groq again every few minutes in case the VPN server
# changed. The pause for a request that was itself at fault (a 400) does not
# grow: it says nothing about the provider.
_GROQ_AUTH_COOLDOWN_S = _nh.AUTH_COOLDOWN_BASE_S    # was 3600: a VPN switch should not cost an hour
_GROQ_ERROR_COOLDOWN_S = _nh.ERROR_COOLDOWN_BASE_S

# Which timeouts the request being made now gets (net_health.request_timeout):
# set by _try_cloud around each provider, read by the two request functions.
# Thread-local because one transcriber serves several threads (a dictation, a
# redo, a resend), and it must not be an argument of the provider functions,
# which are replaced by fakes with the old signature.
_ATTEMPT = threading.local()

# The parts of a long take already heard while it was being recorded
# (src/transcribe_parts.py), handed to the transcribe_sync that runs on this
# thread for that take (parts_heard). Thread-local, and consumed at once, so a
# take processed at the same time on another thread can never be given them.
_PARTS = threading.local()


class parts_heard:
    """``with parts_heard(result): transcriber.transcribe_sync(take)``: the
    parts of ``take`` heard while it recorded (a transcribe_parts.PartsResult,
    or None), so only what was said after the last part is sent now. They are
    used only if they are the same take's (PartsResult.matches)."""

    def __init__(self, result):
        self._result = result
        self._before = None

    def __enter__(self):
        self._before = getattr(_PARTS, "value", None)
        _PARTS.value = self._result
        return self

    def __exit__(self, *exc):
        _PARTS.value = self._before
        return False


def _claim_parts():
    """The parts handed to this thread's transcribe_sync, once."""
    value = getattr(_PARTS, "value", None)
    _PARTS.value = None
    return value

# Patched by tests so retries do not really wait.
_retry_sleep = time.sleep


def _classify_asr_error(exc: BaseException) -> str:
    """Sort a transcription failure into 'auth', 'transient' or 'other'.

    Uses the HTTP status and exception type the OpenAI and Groq SDKs attach
    (both name their classes the same way), then falls back to the message
    text the old code matched on, so behaviour is unchanged for anything the
    SDKs do not type.
    """
    status = getattr(exc, "status_code", None)
    if not isinstance(status, int):
        status = getattr(getattr(exc, "response", None), "status_code", None)
    name = type(exc).__name__
    text = str(exc)
    lower = text.lower()

    if status in (401, 403) or name in ("AuthenticationError", "PermissionDeniedError"):
        return "auth"
    if isinstance(status, int):
        if status >= 500 or status == 408:
            return "transient"
        return "other"
    if name in ("APIConnectionError", "APITimeoutError", "InternalServerError",
                "ConnectError", "ConnectTimeout", "ReadTimeout", "WriteTimeout",
                "PoolTimeout", "ReadError", "WriteError", "RemoteProtocolError"):
        return "transient"
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return "transient"
    if any(s in text for s in ("403", "401")) or any(
        s in lower for s in ("access denied", "unauthorized", "permission")
    ):
        return "auth"
    if any(s in lower for s in ("connection error", "timed out", "timeout",
                                "connection reset", "connection aborted")):
        return "transient"
    return "other"


def _upload_timeout_s(nbytes: int) -> float:
    """Per-request timeout scaled to upload size.

    The flat 60s client timeout strangled big uploads: 23MB needs a sustained
    ~3.1 Mbps uplink to fit inside 60s, so on a busy connection the POST dies
    as a bare "Connection error" and the dictation loses its transcript.
    Base 60s + ~6s per MB above 4MB, capped at 240s: 4MB -> 60s, 18MB -> 144s.
    """
    mb = nbytes / (1024.0 * 1024.0)
    return min(240.0, max(_TRANSCRIBE_TIMEOUT_S, 60.0 + (mb - 4.0) * 6.0))


def _request_timeout(nbytes: int):
    """The timeout of one speech-to-text request: ``_upload_timeout_s`` for how
    long the answer may take, with a short connect allowance and a stall limit
    on the upload when another provider is waiting to take the clip
    (net_health.request_timeout). A call made outside ``_dispatch_one`` has no
    provider waiting, so it gets the generous values."""
    return _nh.request_timeout(_upload_timeout_s(nbytes),
                               fallback=bool(getattr(_ATTEMPT, "fallback", False)),
                               size_mb=nbytes / (1024.0 * 1024.0))


# ── Upload encoding ─────────────────────────────────────────────────────────
# Clips of _FLAC_MIN_S or longer go up as FLAC rather than WAV. FLAC is
# lossless (the provider decodes the very same samples) and about half the
# size for speech, and measured against Groq's whisper-large-v3 the whole
# request came back ~40% sooner on clips that long. Shorter clips stay WAV:
# their upload is already quick, so there was nothing to gain. When soundfile
# (libsndfile) cannot be loaded, or one clip will not encode, the clip goes up
# as WAV exactly as before.
_FLAC_MIN_S = 7.0
_soundfile = None   # the module once loaded; False once it failed to load


def _load_soundfile():
    """The soundfile module, or None when it cannot be loaded (logged once)."""
    global _soundfile
    if _soundfile is None:
        try:
            import soundfile
            _soundfile = soundfile
        except Exception as e:   # ImportError, or OSError with no libsndfile
            _soundfile = False
            _wlog(f"[whisper] FLAC encoder unavailable ({type(e).__name__}); "
                  f"uploading WAV")
    return _soundfile or None


def _wav_to_flac(audio_bytes: bytes):
    """FLAC bytes for a 16-bit PCM WAV clip of at least _FLAC_MIN_S, or None
    when the clip should go up as WAV (short, not 16-bit PCM WAV, no encoder,
    or the encode failed)."""
    import io
    import wave
    try:
        with wave.open(io.BytesIO(audio_bytes), "rb") as w:
            rate, channels = w.getframerate(), w.getnchannels()
            width, nframes = w.getsampwidth(), w.getnframes()
            if width != 2 or rate <= 0 or nframes / float(rate) < _FLAC_MIN_S:
                return None
            frames = w.readframes(nframes)
    except Exception:
        return None
    sf = _load_soundfile()
    if sf is None:
        return None
    try:
        out = io.BytesIO()
        with sf.SoundFile(out, "w", samplerate=rate, channels=channels,
                          format="FLAC", subtype="PCM_16") as f:
            f.buffer_write(frames, dtype="int16")
        flac = out.getvalue()
    except Exception as e:
        _wlog(f"[whisper] FLAC encode failed ({type(e).__name__}); uploading WAV")
        return None
    if not flac or len(flac) >= len(audio_bytes):
        return None
    return flac


def _wav_like(template: bytes, samples) -> bytes:
    """A WAV with ``template``'s format and these 16-bit samples."""
    import io
    import wave
    with wave.open(io.BytesIO(template), "rb") as r:
        params = r.getparams()
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(params.nchannels)
        w.setsampwidth(params.sampwidth)
        w.setframerate(params.framerate)
        w.writeframes(samples.tobytes())
    return out.getvalue()


def _upload_file(audio_bytes: bytes):
    """The multipart ``file`` for one speech-to-text request, as a
    ``(filename, content, mime type)`` tuple both SDKs accept: FLAC for a clip
    of _FLAC_MIN_S or longer, otherwise the WAV as it is. The filename's
    extension and the type always agree, since the providers go by them."""
    flac = _wav_to_flac(audio_bytes)
    if flac is not None:
        return ("audio.flac", flac, "audio/flac")
    return ("audio.wav", audio_bytes, "audio/wav")

# Incomplete-transcript detector. Real dictation is never sustained below
# ~1.5 words per second OF SPEECH. Recalibrated for the noise-floor-relative
# ``_speech_seconds`` (v3.14.97): across 160 real recordings measured that way
# the healthy distribution was p5 = 1.74, p10 = 2.0, median 3.0 w/s, and the
# confirmed-broken ones sat at 0.47, 0.73 and 1.31 (the 08:47 clip that lost
# half its words to a "Thank you for watching!" derailment). The old 1.0
# floor was tuned against a speech measure that undercounted ~2.5x, which is
# why it never fired on a real loss. Below this, with enough speech to trust
# the measurement, the transcript is near-certainly missing content and is
# worth a retry on the other provider.
_MIN_WORDS_PER_SPEECH_SEC = 1.5
_MIN_SPEECH_S_FOR_RETRY = 10.0
# The alternate provider's transcript replaces the original only when it is
# meaningfully fuller — not for noise-level differences.
_RETRY_IMPROVEMENT_FACTOR = 1.25
# When the transcript ENDS on a known decoder-derailment phrase the loss is
# already evidenced, so a smaller gain is enough to accept the retry. A
# 6-window clip that loses its last window recovers only ~1.2x, which the
# rate-triggered factor above would refuse.
_TAIL_RETRY_IMPROVEMENT_FACTOR = 1.10

# Whisper decoder derailments. When a window of a long clip is uncertain the
# decoder falls into a stock continuation instead of the audio: the YouTube
# outro family, and list completions. "and the rest of the team" was
# produced 27 times between June and September 2026 for one user because the
# custom-vocabulary prompt (a comma list of colleagues' names) read to the
# model like a roll-call, so any weak window became "...and the rest of the
# team." Proven on retained audio: 80 s clip -> 159 words ending in that
# phrase with the prompt, 214 correct words without it. A transcript that
# ends on one of these, after real speech, is treated as suspect and retried.
_DERAIL_TAIL_RE = re.compile(
    r"(?:^|(?<=[.!?,]))\s*(?:"
    r"(?:and\s+)?the\s+rest\s+of\s+the\s+team"
    r"|and\s+the\s+likes"
    r"|thanks?\s+(?:you\s+)?for\s+(?:watching|listening)"
    r"|see\s+you\s+in\s+the\s+next\s+(?:one|video)"
    r"|subtitles\s+by\s+.*"
    r")[.!?]*\s*$",
    re.IGNORECASE,
)


def _ends_on_derailment(text: str) -> bool:
    """True when the transcript's final clause is a known derailment phrase
    standing as its own sentence (or the whole output). A phrase used inside a
    real sentence ("send it to Karin and the rest of the team") is not
    preceded by punctuation and does not match."""
    return bool(text) and _DERAIL_TAIL_RE.search(text.strip()) is not None


# Words whose loss inverts an instruction. A retry that drops one of these has
# not recovered the sentence, it has replaced it with the opposite sentence.
_NEGATIONS = {
    "not", "no", "never", "none", "nothing", "nobody", "nowhere", "cannot",
    "nor", "neither", "without", "dont", "doesnt", "didnt", "wont", "cant",
    "couldnt", "shouldnt", "wouldnt", "isnt", "arent", "wasnt", "werent",
    "hasnt", "havent", "hadnt",
}

# How much of the original must survive in the alternate for the two to be
# plausibly the same utterance rather than a different one.
_MIN_TOKEN_OVERLAP = 0.5


def _normalise_tokens(text: str):
    """Lowercase word tokens with punctuation stripped, so "don't", "dont" and
    "Don't." all compare equal.

    Apostrophes are removed BEFORE splitting: otherwise "can't" tokenises as
    "can" plus "t" and the negation disappears, which is exactly the case the
    negation guard exists to catch.
    """
    cleaned = (text or "").lower().replace("'", "").replace("’", "")
    return [t for t in re.findall(r"[a-z0-9]+", cleaned) if t]


def _alternate_is_safe_replacement(original: str, alternate: str):
    """Decide whether a retry's transcript may REPLACE the first one.

    Returns ``(safe, reason)``.

    The retry fires when a transcript is impossibly short for the measured
    speech, so a real recovery is *the same speech, more completely
    transcribed*. Word count alone cannot tell that apart from a different or
    invented utterance, and acting on count alone allowed a longer transcript
    to silently reverse an instruction:

        "Do not transfer the money to that account."
        -> "Please transfer the money to that account right now..."

    Three checks, each of which can only ever REFUSE a replacement, so the
    worst outcome is keeping the transcript we already had:

    1. Overlap. Most of the original's words should still be present, since
       the alternate is meant to contain the same speech and more.
    2. Negation. A negation in the original that is absent from the alternate
       means the sentence now says the opposite. Disqualifying.
    3. Numbers. A figure in the original that is absent from the alternate has
       been changed or dropped, which is precisely the detail a user cannot
       afford to have quietly rewritten.
    """
    alt_tokens = _normalise_tokens(alternate)
    if not alt_tokens:
        return False, "alternate is empty"

    orig_tokens = _normalise_tokens(original)
    if not orig_tokens:
        return True, "original was empty"

    orig_set, alt_set = set(orig_tokens), set(alt_tokens)

    missing_negations = {t for t in orig_set if t in _NEGATIONS} - alt_set
    if missing_negations:
        # How many, never which: this reason goes in app.log.
        return False, f"alternate drops {len(missing_negations)} negation(s)"

    orig_numbers = {t for t in orig_set if any(c.isdigit() for c in t)}
    missing_numbers = orig_numbers - alt_set
    if missing_numbers:
        return False, f"alternate changes or drops {len(missing_numbers)} number(s)"

    overlap = len(orig_set & alt_set) / len(orig_set)
    if overlap < _MIN_TOKEN_OVERLAP:
        return False, (f"only {overlap:.0%} token overlap - the two look like "
                       f"different utterances")

    return True, f"{overlap:.0%} token overlap, no contradictions"


# Speech-window threshold for ``_speech_seconds``: see its docstring.
_SPEECH_RMS_FLOOR = 12.0
_SPEECH_NOISE_MULTIPLIER = 3.0


def _speech_seconds(audio_bytes: bytes) -> float:
    """Estimate seconds of actual speech in a WAV via per-window RMS.

    30 ms windows; a window counts as speech when its RMS clears
    ``max(_SPEECH_RMS_FLOOR, 3 x noise floor)`` where the noise floor is the
    10th-percentile window RMS of the clip itself.

    Until v3.14.97 the threshold was ``max(150, 15% of median RMS)``, i.e. a
    fixed 150 floor. That is a fine cut point for *splitting* audio at
    silence, but as a speech measure it undercounted a normally gained
    laptop mic (median window RMS ~50) by ~2.5x: a 79 s clip with 64 s of
    audible speech measured 23 s. Every consumer of this number (the
    incomplete-transcript retry, the quality signals, the near-silence
    licence in the hallucination filter, the short-tap guard) was therefore
    reasoning from a third of the real speech. The floor of 12 is the same
    one the capture diagnostics have used since v3.14.5 (room tone on a
    well-gained mic is ~3-8 RMS); the 3x-noise-floor term keeps a noisy mic
    from counting hiss as speech. Returns 0.0 for malformed input — callers
    treat that as "cannot judge, don't retry".
    """
    import io
    import wave
    try:
        import numpy as np
        with wave.open(io.BytesIO(audio_bytes), "rb") as w:
            if w.getsampwidth() != 2 or w.getnchannels() != 1:
                return 0.0
            framerate = w.getframerate()
            frames = w.readframes(w.getnframes())
        samples = np.frombuffer(frames, dtype=np.int16)
        win = max(1, int(framerate * 30 / 1000))
        n_win = len(samples) // win
        if n_win < 1:
            return 0.0
        rms = _window_rms(samples, win)
        noise_floor = float(np.percentile(rms, 10))
        # The old split-oriented threshold is kept as a CEILING: a clip that
        # is speech from end to end (a 0.3 s "Yes") has no quiet windows, so
        # its 10th percentile is speech and 3x that would exclude everything.
        # Capping at the old value means this measure can only ever count
        # more speech than before, never less.
        legacy = max(150.0, float(np.median(rms)) * 0.15)
        thresh = max(_SPEECH_RMS_FLOOR,
                     min(noise_floor * _SPEECH_NOISE_MULTIPLIER, legacy))
        return float((rms >= thresh).sum()) * (win / float(framerate))
    except Exception:
        return 0.0


# ── The end of a take, and how much of it was voiced (3.16.3) ───────────────
# Whisper's best-known invention, "Thank you.", grows out of noisy
# near-silence at the end of a clip. On the owner's Mac (input volume 40%)
# speech arrives near -42 dBFS, the quiet-audio lift raises each take by about
# 21 dB, and the room noise in its silent end goes up with it. Of the owner's 61
# pasted dictations that end in a thanks, every one already had it in the
# speech-to-text output; the recent ones were never said: a whole take of
# only "Thank you." (2.1 s long, measured as 2.0 s of "speech"), and
# "Thank you." tacked onto an unfinished sentence.
#
# _speech_seconds cannot see this: the 300 ms of padding is exact zeros, so
# its noise floor is zero and its threshold drops to 12, under the lifted
# hiss; and its cap at 15% of the median sits under the hiss of a noisy take.
# The measures below take the floor from the windows that are not digital
# silence, and have no cap. Measured on the owner's ten latest takes and on
# 2 s of their room noise alone: windows at 3x the floor (+9.5 dB) gave 0.00 s
# for the noise and 1.5 s to 47 s for the takes; their speech stands 21 to 44 dB
# over the floor at its loud end (95th percentile), the noise alone 5 to 6 dB,
# and one take recorded in a loud room only 11 dB.
#
# The cut counts a window as voice from 1.5x the floor (+3.5 dB). Each of
# the ten takes was given its own last word again, after a 0.4 s pause and
# 6, 10, 15 or 20 dB under its speech level, then its own room noise: the cut
# kept every one at 6 and 10 dB under, and cut 1 of the 10 at 15 dB and 3 at
# 20 dB (a 2x bar had cut two at 10 dB). The price is a cut that fires less:
# 2 to 4 s of a take's own room noise added to its end was cut in 21 of 30
# trials, against 25 at 2x, because some rooms' noise flickers over 1.5x.
# Groq's segments and the join artefact (below) cover those takes.
#
# The margin kept after the last voice is 0.6 s, not the 0.35 s first tried:
# on the owner's 88 s take with 4 s of its room noise added, cutting to
# 0.35 s made Groq end its last window three words early, the same every
# time, while 0.6 s and 1 s kept them. Any change to the audio can move Whisper's last window, so a
# silent end is only cut when it is over a second long; the owner's own ten
# takes end within 0.2 s of the last word and are never cut.
_TAIL_MIN_S = 1.0            # a silent end shorter than this is left alone
_TAIL_MARGIN_S = 0.6         # kept after the last voiced window
_TAIL_VOICE_RATIO = 1.5      # voice, for the cut: 1.5x the floor, so a soft last word counts
_TAIL_MIN_SPREAD_DB = 15.0   # the take's loud end must clear its floor by this, or no cut
_SEGMENT_VOICE_RATIO = 2.0   # voice under a final segment: 2x the floor (+6 dB)
_STRICT_VOICE_RATIO = 3.0    # voiced beyond doubt: 3x the floor (+9.5 dB); room noise never is
_MIN_VOICED_S = 0.25         # less audio voiced beyond doubt than this: nothing was said
_DIGITAL_SILENCE_RMS = 1.0   # a window quieter than this is exact zeros (padding, a gate)


class _VoiceProfile:
    """The 30 ms window levels of a take (``rms``, 16-bit units) and what they
    say. ``floor``: the room's noise, the 10th percentile of the windows that
    are not digital silence (None when every window is). ``spread_db``: how
    far the take's loud end (95th percentile) stands over that floor.
    ``level_db``: the speech level in dBFS exactly as boost_quiet_speech
    measures and logs it, before any lift (None when nothing is voiced)."""

    __slots__ = ("framerate", "nframes", "win", "rms", "floor", "spread_db", "level_db")


def _voice_profile(audio_bytes: bytes):
    """The take's _VoiceProfile, or None for anything but 16-bit mono WAV of at
    least one window. One pass, a block at a time (_window_rms), so a
    20-minute take is not copied. Never raises."""
    import io
    import math
    import wave
    try:
        import numpy as np
        with wave.open(io.BytesIO(audio_bytes), "rb") as w:
            if w.getsampwidth() != 2 or w.getnchannels() != 1:
                return None
            framerate = w.getframerate()
            frames = w.readframes(w.getnframes())
        samples = np.frombuffer(frames, dtype=np.int16)
        win = max(1, int(framerate * 30 / 1000))
        if len(samples) < win:
            return None
        rms = _window_rms(samples, win)
        p = _VoiceProfile()
        p.framerate, p.nframes, p.win, p.rms = framerate, len(samples), win, rms
        sounding = rms[rms >= _DIGITAL_SILENCE_RMS]
        if sounding.size:
            p.floor = max(float(np.percentile(sounding, 10)), _DIGITAL_SILENCE_RMS)
            p.spread_db = 20 * math.log10(max(float(np.percentile(sounding, 95)), p.floor) / p.floor)
        else:
            p.floor = p.spread_db = None
        # boost_quiet_speech's own measure: frames over four times the 10th
        # percentile of every frame (digital silence included) and over
        # -70 dBFS, their median.
        floor_all = float(np.percentile(rms, 10))
        voiced = rms[rms > max(floor_all * 4.0, 32768.0 * 10 ** (-70 / 20))]
        p.level_db = (20 * math.log10(float(np.median(voiced)) / 32768.0)
                      if voiced.size else None)
        return p
    except Exception:
        return None


def _tail_cut(profile):
    """``(trailing_s, cut_frame)`` for a take: the seconds after its last
    voiced window (_TAIL_VOICE_RATIO times the floor), and the frame to cut
    at (that window's end plus _TAIL_MARGIN_S), or None when the end is not
    long enough to cut. ``(None, None)`` when the take has no clear speech:
    nothing voiced, or a loud end under _TAIL_MIN_SPREAD_DB over the floor,
    where speech cannot be told from noise."""
    if profile is None or profile.floor is None or profile.spread_db is None \
            or profile.spread_db < _TAIL_MIN_SPREAD_DB:
        return None, None
    import numpy as np
    thr = max(_SPEECH_RMS_FLOOR, profile.floor * _TAIL_VOICE_RATIO)
    voiced = np.nonzero(profile.rms >= thr)[0]
    if voiced.size == 0:
        return None, None
    end = (int(voiced[-1]) + 1) * profile.win
    trailing = (profile.nframes - end) / float(profile.framerate)
    if trailing < _TAIL_MIN_S:
        return trailing, None
    return trailing, end + int(round(_TAIL_MARGIN_S * profile.framerate))


def _trim_silent_tail(audio_bytes: bytes, profile=None):
    """Cut the silent end off a take: ``(audio, trailing_s)``.

    Everything after the last voiced window plus _TAIL_MARGIN_S goes, when
    that end is longer than _TAIL_MIN_S. The start is never touched (the
    pre-roll is there to catch first words), nothing voiced is ever cut, and a
    take with no clear speech is returned as it is: the near-silence rules
    decide that one. ``trailing_s`` is the measured silent end in seconds
    (whether cut or not), None when it could not be measured.

    ``profile`` is the take's _voice_profile when the caller has one: in
    transcribe_sync it is measured on the take as recorded and the cut is
    made in the lifted audio, which has the same frames, so the lift is
    sized on the whole take exactly as before. Never raises."""
    try:
        p = profile if profile is not None else _voice_profile(audio_bytes)
        trailing, cut = _tail_cut(p)
        if cut is None:
            return audio_bytes, trailing
        import io
        import wave
        with wave.open(io.BytesIO(audio_bytes), "rb") as r:
            params = r.getparams()
            if params.nframes != p.nframes or params.sampwidth != 2 or params.nchannels != 1:
                return audio_bytes, None
            frames = r.readframes(cut)
        out = io.BytesIO()
        with wave.open(out, "wb") as w:
            w.setparams(params)
            w.writeframes(frames)
        _wlog(f"[whisper] silent end cut: {(p.nframes - cut) / float(p.framerate):.1f}s "
              f"of {trailing:.1f}s")
        return out.getvalue(), trailing
    except Exception as e:
        _wlog(f"[whisper] silent end not cut ({type(e).__name__})")
        return audio_bytes, None


# A dictation is many windows of text, and long real speech squeezes further
# than one window's does, so the "one phrase over and over" rule (a loop) is
# only used on a take short enough to be one or two windows.
_LOOP_RULE_MAX_CHARS = 800


def _meetings_transcribe():
    """The Meetings engine's speech rules (src/meetings/transcribe.py), the one
    copy of "was this line written with nobody speaking" and of the made-up
    sign-off rule: dictation uses them as they are."""
    try:
        from meetings import transcribe as m
    except ImportError:
        from src.meetings import transcribe as m
    return m


# A take whose typical 30 ms window is this loud (about -34 dBFS) has no quiet
# stretches to tell a voice from: steady loud sound, or speech squeezed flat by
# the microphone. The voice meter measures voice as a rise above the quiet
# around it, so it reads such a take as having none, and the words stay.
_FLAT_LOUD_RMS = 0.02


def _wav_samples(wav_bytes: bytes):
    """(float32 mono samples, rate) of 16-bit WAV bytes."""
    import io
    import wave
    import numpy as np
    with wave.open(io.BytesIO(wav_bytes), "rb") as w:
        if w.getsampwidth() != 2:
            raise ValueError("not 16-bit")
        rate, channels = w.getframerate(), w.getnchannels()
        frames = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
    if channels > 1:
        frames = frames[:len(frames) // channels * channels].reshape(-1, channels).mean(axis=1)
    return frames.astype(np.float32) / 32768.0, rate


def _take_is_invented(text: str, wav_bytes: bytes, raw_wav_bytes: bytes = None) -> bool:
    """Did the model write this dictation with nobody speaking (the same audio
    rule as a meeting's lines: `invented`)? Judged on the voice in the whole
    take as it goes to the model (`wav_bytes`). `raw_wav_bytes`, the take as
    recorded, tells a flat loud take (_FLAT_LOUD_RMS) from a quiet one. False
    for anything unreadable or unjudgeable: when unsure, the words stay."""
    try:
        import numpy as np
        m = _meetings_transcribe()
        audio, rate = _wav_samples(wav_bytes)
        if raw_wav_bytes:
            raw, raw_rate = _wav_samples(raw_wav_bytes)
            rms = m.window_rms(raw, raw_rate)
            if len(rms) and float(np.median(rms)) > _FLAT_LOUD_RMS:
                return False
        voiced = float(m.voiced_mask(audio, rate).sum()) * 0.03
        return bool(m.invented(text, voiced, check_loop=len(text) <= _LOOP_RULE_MAX_CHARS))
    except Exception as e:      # noqa: BLE001
        _wlog(f"[whisper] could not judge the take against its audio ({type(e).__name__})")
        return False


def _voiced_seconds(audio) -> float:
    """Seconds of a take voiced beyond doubt: 30 ms windows at
    _STRICT_VOICE_RATIO times the room's floor or more, the floor taken from
    windows that are not digital silence. Stricter than _speech_seconds,
    which a lifted noise floor fools (2 s of the owner's room noise measured
    2.0 s of speech there, and 0.0 s here). ``audio`` is WAV bytes or a
    _VoiceProfile; 0.0 for anything unreadable or silent."""
    p = audio if isinstance(audio, _VoiceProfile) else _voice_profile(audio)
    if p is None or p.floor is None:
        return 0.0
    thr = max(_SPEECH_RMS_FLOOR, p.floor * _STRICT_VOICE_RATIO)
    return float((p.rms >= thr).sum()) * p.win / float(p.framerate)


def _voiced_between(profile, start, end, ratio=None):
    """Seconds of voice between ``start`` and ``end`` seconds of the audio
    ``profile`` measured; a window part inside counts whole. 0.0 for a span
    past the end of the audio or of no length; None when the times or the
    audio cannot say. Voice is ``ratio`` times the floor, by default
    _SEGMENT_VOICE_RATIO: between the cut's bar and the strict one, as room
    noise flickers over 1.5x the floor often enough to fake a short word, and
    a quietly said thanks can miss 3x."""
    if profile is None or start is None or end is None:
        return None
    if profile.floor is None:
        return 0.0
    dur = profile.nframes / float(profile.framerate)
    s = min(max(start, 0.0), dur)
    e = min(max(end, s), dur)
    a = int(s * profile.framerate) // profile.win
    b = min(len(profile.rms), -(-int(e * profile.framerate) // profile.win))
    if b <= a:
        return 0.0
    k = _SEGMENT_VOICE_RATIO if ratio is None else ratio
    thr = max(_SPEECH_RMS_FLOOR, profile.floor * k)
    return float((profile.rms[a:b] >= thr).sum()) * profile.win / float(profile.framerate)


# ── Coverage: clear voice that no segment covers (3.16.3) ───────────────────
# The incomplete-transcript retry fires on too few words for the measured
# speech (_retry_if_incomplete), and that measure counts a lifted room's hiss:
# in two weeks of the owner's logs it fired 13 times, every one "retry no
# better", each costing 2 to 8 s. When Groq's segments came with the words,
# the retry is now only sent if some clear voice in the upload lies outside
# every segment: a transcript that dropped speech leaves voice with nothing
# over it, a slow speaker or a lifted room does not. Measured on the owner's
# ten takes: complete transcripts left at most 0.54 s uncovered (with half a
# second allowed either side of each segment; 1.32 s with none), and the
# three retries the old rule sent (one slow take, as recorded and with 2 or 4
# s of room noise added) left 0.00 s. With the last half of each answer's
# segments taken away the old rule fired on 8 and so did this one, with the
# middle third taken away 2 and 2; what those left uncovered was 1.5 s or
# more (the least in a take recorded in a loud room).
_COVER_MARGIN_S = 0.5          # a segment covers this far beyond its own times
_MIN_UNCOVERED_VOICE_S = 1.0   # less clear voice than this outside them: nothing was dropped


def _uncovered_voice(audio, spans, margin=_COVER_MARGIN_S):
    """Seconds of clear voice (_STRICT_VOICE_RATIO times the floor) in
    ``audio`` (WAV bytes or a _VoiceProfile) outside every ``(start, end)`` of
    ``spans`` widened by ``margin``; a window touching a span is covered.
    Spans past the end of the audio are clamped. None when the audio cannot be
    read, so the caller falls back to what it did without this."""
    import math
    p = audio if isinstance(audio, _VoiceProfile) else _voice_profile(audio)
    if p is None:
        return None
    if p.floor is None:
        return 0.0
    import numpy as np
    w = p.win / float(p.framerate)
    voiced = p.rms >= max(_SPEECH_RMS_FLOOR, p.floor * _STRICT_VOICE_RATIO)
    covered = np.zeros(len(p.rms), dtype=bool)
    for start, end in spans:
        a = max(0, int(math.floor((start - margin) / w)))
        b = min(len(p.rms), int(math.ceil((end + margin) / w)))
        if b > a:
            covered[a:b] = True
    return float((voiced & ~covered).sum()) * w


# ── Groq's segments (3.16.3) ────────────────────────────────────────────────
# Groq is asked for verbose_json: the same words in segments, each with its
# start and end in the uploaded audio and Whisper's own no_speech_prob (one
# value for each 30 s window, so every segment of a short take shares it).
# On the owner's recordings the segments joined spelled the text Groq sent
# before (the same last words on all ten). 2 s of the owner's room noise alone came
# back as one segment, "Thank you.", no_speech_prob 0.70; every segment of their
# ten takes, with and without room noise added to their end, had 0.002 to
# 0.31.
_SEGMENT_NO_SPEECH_PROB = 0.5    # Whisper's own "nothing was said here"
_SEGMENT_MIN_VOICED_S = 0.15     # less voice than this under a segment: none

# A final segment that is only one of these is a candidate: a thanks with at
# most four more words ("Thank you from the heart.", "Thanks for watching!",
# "Thank you, James."), a sign-off, a channel outro, a caption credit, a bare
# "you" or a sound tag. Only a candidate with evidence of no speech goes.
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
    | \[?(?:music|applause|laughter|silence)\]?
)$""", re.IGNORECASE | re.VERBOSE)


def _is_outro_segment(text) -> bool:
    """Is this segment only a thanks, a sign-off or a known outro (one or two
    of them: "Thank you. Bye.")? A thanks inside a sentence, or one followed
    by more than four words, is not."""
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


# A subtitle credit in the other languages Whisper writes one in ("Teksting av
# Nicolai Winther", "Sous-titres réalisés par la communauté d'Amara.org").
_FOREIGN_CREDIT_RE = re.compile(
    r"amara\.org|^(?:teksting|undertekst\w*|untertitel\w*|sous-titr\w*|subt[ií]tul\w*"
    r"|sottotitol\w*|legendas?|ondertitel\w*|textning|napisy)\b.*\b"
    r"(?:av|af|von|der|des|durch|par|por|pela|da|dalla|door|by|przez)\b", re.IGNORECASE)
# This much voice beyond doubt under a take that is only such a line: more was
# said than the line. The Meetings engine's bar (meetings/transcribe.py,
# SIGNOFF_SPEECH_S).
_INVENTED_ANSWER_VOICE_S = 5.0


def _only_a_stock_line(text) -> bool:
    """Is the whole answer a sign-off, a channel outro or a subtitle credit?"""
    if not isinstance(text, str) or not text.strip():
        return False
    return _is_outro_segment(text) or (
        len(text.split()) <= 12 and _FOREIGN_CREDIT_RE.search(text.strip()) is not None)


def _is_invented_answer(text, speech_s, voiced_s) -> bool:
    """Was this whole answer written in place of the words that were said? It
    is only a stock line (_only_a_stock_line), and the take holds far more
    speech than the line takes to say, _INVENTED_ANSWER_VOICE_S of it a voice
    beyond doubt. On 21 November 2026 15.6 s of speech was pasted as
    "Subtitles by the Amara.org community". A "Thank you." said in a second or
    two, or with the key held in a noisy room, is not one."""
    return (_only_a_stock_line(text)
            and speech_s is not None and speech_s >= _MIN_SPEECH_S_FOR_RETRY
            and len(text.split()) / speech_s < _MIN_WORDS_PER_SPEECH_SEC
            and voiced_s is not None and voiced_s >= _INVENTED_ANSWER_VOICE_S)


class _Heard(str):
    """A provider's words, carrying what the audio said about them.
    ``end_verified``: they end on a thanks or sign-off with a voice under it
    and a low no_speech_prob, so it was said. ``spans``: the ``(start, end)``
    of the segments the words came from, in the upload's own time (None
    without usable segments: plain text, OpenAI, an answer that could not be
    read). ``uncovered_s``: a take sent in pieces, the clear voice no segment
    covers, added up over the pieces (None when a piece had no spans)."""

    end_verified = False
    spans = None
    uncovered_s = None


def _field(obj, name):
    return obj.get(name) if isinstance(obj, dict) else getattr(obj, name, None)


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if value == value and value not in (float("inf"), float("-inf")) else None


def _read_segments(response):
    """The segments of a verbose_json answer as dicts of ``text`` (a string)
    and ``start``, ``end`` and ``no_speech_prob`` (numbers, None when
    missing); None when there are none or one has no text. The Groq SDK keeps
    them as an extra field of plain dicts, the OpenAI SDK as objects."""
    raw = _field(response, "segments")
    if raw is None and not isinstance(response, dict):
        extra = getattr(response, "model_extra", None)
        if isinstance(extra, dict):
            raw = extra.get("segments")
    if not isinstance(raw, list) or not raw:
        return None
    out = []
    for s in raw:
        text = _field(s, "text")
        if not isinstance(text, str):
            return None
        out.append({"text": text, "start": _number(_field(s, "start")),
                    "end": _number(_field(s, "end")),
                    "no_speech_prob": _number(_field(s, "no_speech_prob"))})
    return out


def _settle_ending(segments, audio_bytes):
    """``(segments to keep, end_verified)``. While the final segment is an
    outro (_is_outro_segment), it goes when the audio under it holds under
    _SEGMENT_MIN_VOICED_S of voice, or when Whisper says nothing was said
    (no_speech_prob >= _SEGMENT_NO_SPEECH_PROB) and the audio under it holds
    no clear voice either (_SEGMENT_MIN_VOICED_S at the strict bar,
    _STRICT_VOICE_RATIO). no_speech_prob is one value for a whole 30 s window,
    shared by every segment in it, and a quiet, lifted microphone can raise
    it; the audio under the segment is the segment's own, so a clear voice
    there keeps a "Thanks for letting me know." whatever the window scored.
    The audio is the very upload the segments' times refer to (the padding
    and the cut are in it), and only the part after the previous segment's
    end counts: Whisper's times overlap, and the last real word is not the
    invented one's. A segment with no times is judged on no_speech_prob
    alone, one without that on the audio alone, and one with neither is
    kept."""
    kept = list(segments)
    profile, measured = None, False
    while kept and _is_outro_segment(kept[-1]["text"]):
        seg = kept[-1]
        if not measured:
            profile, measured = _voice_profile(audio_bytes), True
        start = seg["start"]
        if start is not None and len(kept) > 1 and kept[-2]["end"] is not None:
            start = max(start, kept[-2]["end"])
        voiced = _voiced_between(profile, start, seg["end"])
        clear = _voiced_between(profile, start, seg["end"], _STRICT_VOICE_RATIO)
        nsp = seg["no_speech_prob"]
        clear_voice = clear is not None and clear >= _SEGMENT_MIN_VOICED_S
        no_speech = (nsp is not None and nsp >= _SEGMENT_NO_SPEECH_PROB
                     and not clear_voice)
        no_voice = voiced is not None and voiced < _SEGMENT_MIN_VOICED_S
        if not (no_speech or no_voice):
            return kept, voiced is not None
        _wlog("[whisper] dropped an invented ending: "
              f"no_speech_prob {'?' if nsp is None else f'{nsp:.2f}'}, "
              f"voice under it {'?' if voiced is None else f'{voiced:.2f}s'}")
        kept.pop()
    return kept, False


def _groq_words(response, audio_bytes):
    """The words of a Groq answer as a _Heard, or None when it holds neither
    usable segments nor text (the caller then asks for plain text). A string
    answer is used as it is. Segments that cannot be read, or that do not
    spell the answer's text, leave the text as it came, unchecked."""
    if isinstance(response, str):
        return _Heard(response.strip())
    full = _field(response, "text")
    full = full if isinstance(full, str) else None
    segments = _read_segments(response)
    if segments is None:
        if full is None:
            return None
        if full.strip():
            _wlog("[whisper] Groq sent no segments to check; using its text")
        return _Heard(full.strip())
    joined = "".join(s["text"] for s in segments)
    if full is not None and joined.strip() != full.strip():
        _wlog("[whisper] Groq's segments do not spell its text; using the text unchecked")
        return _Heard(full.strip())
    kept, verified = _settle_ending(segments, audio_bytes)
    out = _Heard("".join(s["text"] for s in kept).strip())
    out.end_verified = verified
    if all(s["start"] is not None and s["end"] is not None for s in kept):
        out.spans = [(s["start"], s["end"]) for s in kept]
    return out


def _plus_heard(answer, audio_bytes):
    """A Waffler Plus dictation answer through the same ending filter as
    Groq's answer with a key (_groq_words): ``(words as heard, text to
    paste, trimmed)``. The service sends the segments its "raw" was made of
    (since 26 Nov 2026), with their times in the very upload sent and
    Whisper's no_speech_prob, so an invented "Thank you." over the silent end
    is told from a said one exactly as it is with a key. Without segments (an
    older service) the words come back as they always did.

    The service tidied the words before this computer judged their ending,
    so an ending taken off the words as heard is taken off the tidied text
    too, sentence by sentence. Where it cannot be found there, ``trimmed`` is
    True and the words as heard go in (app.py _plus_words), as for any
    dictation this computer took words out of."""
    raw = answer["raw"]
    text = answer["text"].strip()
    segments = answer.get("segments")
    if not segments:
        return raw, text, False
    response = {"text": " " + raw.strip(),
                "segments": [{"text": " " + g["text"].strip(), "start": g["start_s"],
                              "end": g["end_s"], "no_speech_prob": g.get("no_speech_prob")}
                             for g in segments]}
    heard = _groq_words(response, audio_bytes)
    said, whole = str(heard), raw.strip()
    if said == whole:
        return heard, text, False
    if not answer.get("cleaned"):
        return heard, said, False
    if not whole.startswith(said):
        return heard, text, True
    kept = _without_ending(text, whole[len(said):])
    return (heard, text, True) if kept is None else (heard, kept, False)


def _without_ending(text: str, ending: str):
    """``text`` without its last sentences when they spell ``ending`` (the
    invented sign-offs taken off the words as heard) and are only sign-offs;
    None when they don't, or when nothing would be left."""
    target = re.sub(r"[\W_]+", "", ending).lower()
    if not target:
        return text
    cuts = [m.end() for m in re.finditer(r"[.!?…]+\s+", text)]
    for cut in reversed([0] + cuts):
        tail = text[cut:]
        letters = re.sub(r"[\W_]+", "", tail).lower()
        if len(letters) > len(target):
            break
        if letters == target and _is_outro_segment(tail):
            kept = text[:cut].strip()
            return kept or None
    return None


def _detail_refused(exc) -> bool:
    """A 400 or 422 that names the response format: Groq will not send
    segments for this request, so the plain text is asked for instead."""
    status = getattr(exc, "status_code", None)
    if not isinstance(status, int):
        status = getattr(getattr(exc, "response", None), "status_code", None)
    text = str(exc).lower()
    return status in (400, 422) and ("response_format" in text or "verbose" in text)


def _normalize_transcriber_order(order) -> list:
    """Return a clean provider permutation from user input for transcription.

    Mirrors the styler's normalizer: dedupes, lowercases, drops unknowns, and
    appends any missing canonical providers. Cerebras is kept here (so the
    relative order is preserved) but the caller filters it out because it has
    no speech-to-text endpoint. Bad input -> canonical default.
    """
    valid = ["groq", "cerebras", "openai"]
    default = ["groq", "cerebras", "openai"]
    out = []
    try:
        for p in (order or []):
            p = str(p).strip().lower()
            if p in valid and p not in out:
                out.append(p)
    except Exception:
        return list(default)
    for p in default:
        if p not in out:
            out.append(p)
    return out


class WhisperTranscriber:
    """Transcribes audio on this computer, or via a configurable cloud provider order.

    Cloud transcribers (Groq Whisper, OpenAI Whisper) are tried in the user's
    configured ``provider_order`` (Cerebras is skipped — it has no speech-to-text
    API). When Settings says "on this computer" (``transcription_mode``, read
    for every recording by _refresh_backend), the local model does the work
    instead and no provider is asked. A cloud call may take 60 s or more to
    answer (_upload_timeout_s) but only a few seconds to connect while another
    provider is waiting (net_health.request_timeout).

    A third way, for a dictation only (``plus_allowed``, set by app.py for
    each one): Waffler Plus, when the account has it and it is the chosen way.
    """

    # May this recording go through Waffler Plus? app.py says so for a
    # dictation and not for Command mode or setup's practice.
    plus_allowed = False
    # Should Plus tidy the text as well (a dictation), or only hear it (the
    # spoken instruction of a command: no model is asked for that)?
    plus_tidy = True
    # What Plus answered for the recording in hand ({"text", "cleaned",
    # "code"}; None when it did not go through Plus), and why Plus, though
    # chosen, was not used ("ended" | "signed_out" | "").
    last_plus = None
    last_plus_gone = ""

    def __init__(self, api_key: str = "", model: str = "",
                 groq_api_key: str = "", provider_order=None):
        self.api_key = api_key
        # Default to gpt-transcribe (OPENAI_TRANSCRIBE_MODEL above). Users can
        # override via the OPENAI_WHISPER_MODEL env var; a pinned model OpenAI
        # no longer serves moves to the default by itself (_transcribe_api).
        if not model:
            model = os.getenv("OPENAI_WHISPER_MODEL", "") or OPENAI_TRANSCRIBE_MODEL
        self.model   = model
        self.groq_api_key = groq_api_key
        # Cloud transcriber order, filtered to providers that can do
        # speech-to-text (groq, openai). Cerebras has no Whisper endpoint so
        # it's dropped here; the relative order of groq vs openai is honoured.
        self._cloud_order = [
            p for p in _normalize_transcriber_order(provider_order)
            if p in ("groq", "openai")
        ]
        # Each client keeps an idle connection for _link.KEEPALIVE_S, and is
        # connected at key-down (warm_connection), so a dictation's request
        # leaves the moment the key comes up (src/provider_link.py).
        self.client  = (
            OpenAI(api_key=api_key, timeout=_TRANSCRIBE_TIMEOUT_S, max_retries=0,
                   **_link.client_kwargs(_openai_mod))
            if api_key else None
        )
        self._groq_client = None
        # Monotonic-clock deadline: until this timestamp, skip Groq entirely
        # and call OpenAI directly. Set when Groq returns a 403/401/auth error
        # (typically a VPN exit-IP block — Groq hard-rejects many VPN nodes
        # before authentication). Mirror of the same flag on OpenAIStyler.
        # Without this every recording wastes ~150-300 ms on a dead Groq
        # round-trip before fallback. Reset on process restart. Only set, and
        # only honoured, when OpenAI is configured too: with Groq as the sole
        # speech provider a cooldown would fail every dictation inside it.
        self._groq_skip_until = 0.0

        # Try Groq first (fastest cloud option)
        if groq_api_key and _groq_mod:
            self._groq_client = _groq_mod.Groq(
                api_key=groq_api_key, timeout=_TRANSCRIBE_TIMEOUT_S, max_retries=0,
                **_link.client_kwargs(_groq_mod)
            )
            self._backend = "groq"
            print("⚡ Transcription: Groq Whisper (fastest)")
        elif api_key:
            self._backend = "api"
        else:
            self._backend = "api"
            if not _local_stt.mode_is_local():
                print("⚠️  No transcription backend available")
        # The provider backend, kept while the local model has the work, and
        # the mode as Settings has it now.
        self._cloud_backend = self._backend
        self._refresh_backend()

    def _refresh_backend(self) -> str:
        """Set ``_backend`` to "local" when Settings says speech is turned into
        text on this computer, and back to the provider backend when it no
        longer does. Called for every recording, so the switch in Settings
        applies to the next dictation without a restart. (A dictation then
        goes through Waffler Plus, "plus", when that is the chosen way:
        _choose_plus, from transcribe_sync.)"""
        try:
            local = _local_stt.mode_is_local()
        except Exception:
            local = False
        current = getattr(self, "_backend", "api")
        if current == BACKEND_PLUS:                   # the dictation before went through Plus
            current = self._backend = getattr(self, "_cloud_backend", "api")
        if local and current != BACKEND_LOCAL:
            self._cloud_backend = current
            self._backend = BACKEND_LOCAL
        elif not local and current == BACKEND_LOCAL:
            self._backend = getattr(self, "_cloud_backend", "api")
        return self._backend

    # ── Waffler Plus ─────────────────────────────────────────────────────────

    def _choose_plus(self) -> None:
        """A dictation: through Plus when it is the chosen way and there to
        use. Chosen but gone (signed out, or the account is free again): the
        way it was before, and ``last_plus_gone`` says why, for the app to say
        so once. Plus stays the chosen way: this is asked for every recording,
        so it is used again by itself when it is back. Never raises."""
        try:
            acct = _account()
            if not acct.plus_chosen():
                return
            state = acct.plus_state()
        except Exception:
            return
        if state in ("signed_out", "ended"):
            self._leave_plus(state)
            return
        if time.monotonic() < getattr(self, "_plus_rest_until", 0.0):
            # Failed on its side, or the month was used up, a moment ago: resting.
            self._leave_plus(getattr(self, "_plus_rest_why", "") or "unavailable")
            return
        if self._backend != BACKEND_LOCAL:
            self._cloud_backend = self._backend
        self._backend = BACKEND_PLUS

    def _leave_plus(self, why: str) -> None:
        """Plus is the chosen way and is not there: what would have been used
        before it. The setting's way when that can work (a key, or the model
        on this computer); else the other one, if that can."""
        self.last_plus_gone = why
        self.last_plus = None
        if self._backend == BACKEND_PLUS:
            self._backend = getattr(self, "_cloud_backend", "api")
            self._refresh_backend()
        if self._backend in LOCAL_BACKENDS or self._has_client("groq") or self._has_client("openai"):
            return
        try:
            if _local_stt.model_status().get("state") == "ready":
                self._backend = BACKEND_LOCAL
        except Exception:
            pass

    def _transcribe_plus(self, audio_bytes: bytes) -> str:
        """One piece of a dictation, done by the account service (POST
        /api/dictate): the same upload a provider gets, the clean-up as
        Settings has it, the language, and the Vocabulary. Returns the words
        as heard; the tidied text is kept in ``last_plus`` for the clean-up
        step, which then asks no model. Raises PlusError with a sentence fit
        to show, or _PlusGone when Plus is not there any more."""
        t0 = time.time()
        acct = _account()
        settings = load_settings()
        name, data, mime = _upload_file(audio_bytes)
        answer = acct.dictate(data, filename=name, content_type=mime,
                              clean=bool(getattr(self, "plus_tidy", True)) and not _cleanup_is_off(settings),
                              language=_resolve_language(settings.get("language")),
                              # The service's clean-up model is told to use these spellings
                              # for anything close to them: never "Nour" for "our".
                              words=llm_safe_vocab(load_vocab()),
                              timeout=_upload_timeout_s(len(data)))
        if not answer.get("ok"):
            sentence = str(answer.get("error") or acct.FAILED)
            why = {"plus_required": "ended", "signed_out": "signed_out",
                   "offline": "offline", "busy": "unavailable",
                   **dict.fromkeys(acct.PLUS_USED_UP, "used_up")}.get(answer.get("reason"))
            if why:
                raise _PlusGone(why, sentence)
            raise PlusError(sentence)
        heard, text, trimmed = _plus_heard(answer, audio_bytes)
        so_far = self.last_plus or {"text": "", "cleaned": True, "code": ""}
        self.last_plus = {
            "text": " ".join(part for part in (so_far["text"], text) if part),
            "cleaned": bool(so_far["cleaned"] and answer["cleaned"]),
            "code": so_far["code"] or answer["code"],
        }
        if trimmed or so_far.get("trimmed"):
            self.last_plus["trimmed"] = True
        self._last_cloud_provider = BACKEND_PLUS
        _wlog(f"[whisper] Waffler Plus ({(time.time()-t0)*1000:.0f}ms, {len(answer['raw'])} chars)")
        return heard

    def _call_with_transient_retries(self, prov: str, fn, audio_bytes: bytes,
                                     retry: bool) -> str:
        """Call ``fn(audio_bytes)``, retrying timeouts, 5xx and connection
        errors when ``retry`` is set. See _TRANSIENT_RETRIES for the rules."""
        import random as _random
        import time as _time
        started = _time.monotonic()
        attempt = 0
        while True:
            try:
                return fn(audio_bytes)
            except Exception as e:
                if not retry or attempt >= _TRANSIENT_RETRIES:
                    raise
                kind = _classify_asr_error(e)
                if kind != "transient":
                    raise
                delay = _TRANSIENT_BACKOFF_S * (2 ** attempt) * _random.uniform(0.5, 1.5)
                spent = _time.monotonic() - started
                if spent + delay > _TRANSIENT_RETRY_BUDGET_S:
                    _wlog(f"[whisper] {prov} {type(e).__name__} after {spent:.1f}s: "
                          f"no retry, the {_TRANSIENT_RETRY_BUDGET_S:.0f}s budget is spent")
                    raise
                attempt += 1
                _wlog(f"[whisper] {prov} {type(e).__name__} ({str(e)[:60]}); "
                      f"retry {attempt}/{_TRANSIENT_RETRIES} in {delay:.1f}s")
                _retry_sleep(delay)

    def _dispatch_one(self, audio_bytes: bytes, exclude: str = None) -> str:
        """Transcribe ONE already-padded/chunked WAV blob.

        On this computer when Settings says so (see _refresh_backend).
        Otherwise cloud transcribers (Groq Whisper, OpenAI Whisper) are tried in
        the user's configured order, each with its pause (a circuit-breaker that
        grows while it keeps failing: see _GROQ_AUTH_COOLDOWN_S) and, while
        another provider is waiting, a short connect and stall allowance
        (net_health.request_timeout), so a provider that a VPN blocks or
        silently drops costs seconds, not the whole request timeout.

        ``exclude`` skips one named cloud provider — used by the
        incomplete-transcript retry to force the ALTERNATE provider.
        Sets ``self._last_cloud_provider`` to whichever provider produced the
        returned text (None for local backends), and adds to
        ``self.last_failovers`` where another provider answered because the
        first could not be reached or refused this network.

        Extracted from ``transcribe_sync`` so the long-recording chunk loop can
        call it per chunk without duplicating the fallback logic.
        """
        # Waffler Plus is an explicit choice too: a refusal is not retried with
        # the person's key. Only when Plus itself is not there (the plan
        # ended, this month's allowance is used, this computer was signed out,
        # or the service could not be reached or broke) does this dictation go
        # on below, the way it would have before Plus; with nothing to use, it
        # is kept.
        if getattr(self, "_backend", "") == BACKEND_PLUS:
            try:
                return self._transcribe_plus(audio_bytes)
            except _PlusGone as gone:
                self._leave_plus(gone.why)
                if self._backend not in LOCAL_BACKENDS and not (
                        self._has_client("groq") or self._has_client("openai")):
                    self._backend = BACKEND_PLUS     # nothing else was asked: the kept recording says Plus
                    raise PlusError(gone.sentence) from None
                if gone.why in ("unavailable", "used_up"):
                    # A 5xx (on 26 Nov the service's provider key was refused),
                    # or the month is used: the next ones go the other way at
                    # once for a few minutes, not after waiting on Plus first.
                    # Only with another way: else each try asks Plus, and says why.
                    self._plus_rest_until = time.monotonic() + PLUS_REST_S
                    self._plus_rest_why = gone.why

        # On this computer is an explicit choice: the order doesn't apply, and
        # a failure is never retried with a provider (the audio stays here).
        if getattr(self, "_backend", "") in LOCAL_BACKENDS:
            return self._transcribe_local(audio_bytes)

        # Cloud path: walk the configured cloud order (groq / openai), honouring
        # each provider's pause, and fall through to the next available.
        import time as _time
        order = getattr(self, "_cloud_order", None) or ["groq", "openai"]
        if exclude:
            order = [p for p in order if p != exclude]
        # With one speech provider only, there is nothing to fall back to: it
        # is never skipped (for a pause or the upload-size gate), never paused,
        # and waited on generously. Skipping the sole provider is a certain
        # failure, while retrying it usually works.
        sole = not (self._has_client("groq") and self._has_client("openai"))
        candidates, paused = [], []
        for prov in order:
            if not self._has_client(prov):
                continue
            if not sole:
                too_big = prov == "groq" and len(audio_bytes) > _GROQ_MAX_UPLOAD_BYTES
                # Circuit-breaker: skip a provider during its pause.
                if _time.monotonic() < self._skip_until(prov):
                    if not too_big:
                        paused.append(prov)
                    continue
                # Near-max uploads make Groq stall and die with a connection
                # error (proven live at 23.2MB; fine at 7.7MB). Don't waste a
                # doomed upload — let OpenAI take it directly.
                if too_big:
                    _wlog(f"[whisper] clip {len(audio_bytes)/1e6:.1f}MB > Groq "
                          f"upload gate — going straight to OpenAI")
                    continue
            candidates.append(prov)

        # The providers that were skipped for a pause are asked LAST, once the
        # rest have failed (never in the alternate-provider retry, which is a
        # bonus): a pause that has grown long must not turn a dictation that
        # one of them could do into a failure. A probe that works clears its
        # pause (_note_success).
        probes = [] if exclude else paused
        plan = candidates + probes
        last_err = None
        no_answer = []      # could not be reached, or took it and never answered
        refused = []        # no longer accept the key
        taken_over = []     # (provider, kind) another one can stand in for
        for i, prov in enumerate(plan):
            probe = i >= len(candidates)
            nxt = plan[i + 1] if i + 1 < len(plan) else None
            # Only the last provider left is retried; before that, moving on
            # to the next provider is the faster recovery. The same providers
            # get the short connect allowance (net_health.request_timeout): the
            # last one left is waited on, the others are not.
            retry = (not probe) and i == len(candidates) - 1
            fallback = i < len(candidates) - 1 or (probe and nxt is not None)
            if probe:
                _wlog(f"[net] speech: every provider that was not paused failed, "
                      f"so asking {prov} again anyway")
            ok, value, failure = self._try_cloud(
                prov, audio_bytes, retry=retry, fallback=fallback, sole=sole, next_prov=nxt)
            if ok:
                self._record_failovers(taken_over, prov)
                return value
            # A refused key is not why the words did not come when another
            # provider could not do it: the other one's error is the one to keep.
            if last_err is None or failure.kind != _nh.KEY:
                last_err = value
            if failure.kind == _nh.KEY:
                refused.append(prov)
            elif failure.kind in _nh.NETWORK_KINDS or failure.kind == _nh.SLOW:
                no_answer.append(prov)
            if failure.kind in _nh.TAKEN_OVER_KINDS:
                taken_over.append((prov, failure.kind))

        # Nothing in the order worked. Re-raise the last real error, or fall
        # back to whatever single backend was configured at init.
        if last_err is not None:
            # Every provider failed because it could not be reached (no
            # connection, or a network that refuses it) or never answered, and
            # the model on this computer is downloaded: it hears the dictation,
            # so the words do not wait for the network (the dictation audit,
            # December 2026). A provider whose key is refused could not have
            # done it either way, so it does not stand in the way. Not in the
            # alternate-provider retry, not when every key is refused, and
            # never when a provider answered with an error of its own (a
            # limit, a fault).
            if (not exclude and no_answer
                    and len(no_answer) + len(refused) == len(plan)):
                heard = self._offline_local(audio_bytes)
                if heard is not None:
                    return heard
            raise last_err
        if self.client is not None:
            _result = self._transcribe_api(audio_bytes)
            self._last_cloud_provider = "openai"
            return _result
        raise RuntimeError("no transcription backend available")

    def _offline_local(self, audio_bytes: bytes):
        """No provider could be reached: the words from the model on this
        computer when it is downloaded, else None (the caller keeps the
        recording, with the network as the reason). The rest of this
        dictation counts as done here (``_backend`` "local": no alternate
        provider is tried, and nothing is charged for it); the next one goes
        to the providers again (_refresh_backend). Never raises."""
        try:
            if _local_stt.model_status().get("state") != "ready":
                return None
        except Exception:
            return None
        try:
            text = self._transcribe_local(audio_bytes)
        except Exception as e:      # noqa: BLE001 - the network error is the one to keep
            _wlog(f"[net] speech: no provider could be reached, and the model on this "
                  f"computer could not hear it either ({type(e).__name__})")
            return None
        _wlog("[net] speech: no provider could be reached; the model on this computer heard it")
        if self._backend not in LOCAL_BACKENDS:
            self._cloud_backend = self._backend
        self._backend = BACKEND_LOCAL
        return text

    # ── Which cloud provider failed, and for how long to leave it alone ──────

    def takes_vocab_prompt(self) -> bool:
        """Whether a dictation made now would carry the Vocabulary as its
        prompt: the model on this computer and OpenAI are given it
        (vocab_prompt_hint), Groq is not (see _transcribe_groq) unless the
        owner's switch is set. It is the first provider in the order that
        has a key that counts, as that one hears a dictation. The Vocabulary
        page asks, to hide the stars while they would change nothing."""
        try:
            if self._refresh_backend() in LOCAL_BACKENDS:
                return True
            order = getattr(self, "_cloud_order", None) or ["groq", "openai"]
            first = next((p for p in order if self._has_client(p)), None)
            if first == "groq":
                return os.environ.get("WAFFLER_WHISPER_PROMPT") == "1"
            return first == "openai"
        except Exception:
            return False

    def warm_connection(self) -> str:
        """Connect to the provider a dictation made now would go to first,
        while the take is still being recorded, so its request leaves the
        moment the key comes up (src/provider_link.py). Nothing for the model
        on this computer, for Waffler Plus (it is reached on a connection of
        its own for each request), for a provider in its pause, or within
        provider_link.WARM_MIN_GAP_S of the last attempt. Returns the provider
        connected ("" for none). Never raises; the caller runs it on a thread
        of its own, so it is never on the dictation's way."""
        try:
            if self._refresh_backend() in LOCAL_BACKENDS:
                return ""
            if self._plus_would_take_it():
                return ""
            order = getattr(self, "_cloud_order", None) or ["groq", "openai"]
            sole = not (self._has_client("groq") and self._has_client("openai"))
            now = time.monotonic()
            prov = next((p for p in order if self._has_client(p)
                         and (sole or now >= self._skip_until(p))), None)
            if prov is None:
                return ""
            gate = self.__dict__.setdefault("_warm_gate", _link.WarmGate())
            if not gate.due(prov):
                return ""
            client = self._groq_client if prov == "groq" else self.client
            model = "whisper-large-v3" if prov == "groq" else self.model
            answered = _link.warm(client, model)
            _wlog(f"[net] speech: connected to {prov} ahead of the take"
                  + ("" if answered else " (no answer)"))
            return prov
        except Exception:  # noqa: BLE001 - a warm-up must never cost anything
            return ""

    def _plus_would_take_it(self) -> bool:
        """Would a dictation made now go through Waffler Plus? Never raises."""
        try:
            acct = _account()
            return bool(acct.plus_chosen()) and acct.plus_state() not in ("signed_out", "ended")
        except Exception:
            return False

    def _has_client(self, prov: str) -> bool:
        if prov == "groq":
            return getattr(self, "_groq_client", None) is not None
        return prov == "openai" and getattr(self, "client", None) is not None

    def set_groq_key(self, key: str) -> None:
        """A Groq key saved in Settings, used from the next recording, with no
        restart (app.py _use_new_key_now). A new key also clears the pause an
        old one earned; an empty one leaves Groq out."""
        key = (key or "").strip()
        self.groq_api_key = key
        self._groq_client = (_groq_mod.Groq(api_key=key, timeout=_TRANSCRIBE_TIMEOUT_S, max_retries=0,
                                            **_link.client_kwargs(_groq_mod))
                             if key and _groq_mod else None)
        self._groq_skip_until = 0.0
        provider = "groq" if self._groq_client is not None else "api"
        if getattr(self, "_cloud_backend", "api") in ("groq", "api"):
            self._cloud_backend = provider
        if getattr(self, "_backend", "api") in ("groq", "api"):
            self._backend = provider
        self._refresh_backend()

    def _skip_until(self, prov: str) -> float:
        return getattr(self, f"_{prov}_skip_until", 0.0)

    def _streak(self, prov: str):
        """The count of ``prov``'s failures in a row (net_health.FailureStreak),
        made on first use so a transcriber built without ``__init__`` has one."""
        streaks = self.__dict__.setdefault("_streaks", {})
        return streaks.setdefault(prov, _nh.FailureStreak())

    def _try_cloud(self, prov: str, audio_bytes: bytes, *, retry: bool, fallback: bool,
                   sole: bool, next_prov):
        """Ask one cloud provider, with its transient retries when ``retry``.
        Returns ``(True, text, None)`` or ``(False, error, failure)``;
        ``failure`` is the error's net_health.Failure. ``fallback``: another
        provider is waiting, so connecting is given only a few seconds."""
        import time as _time
        fn = self._transcribe_groq if prov == "groq" else self._transcribe_api
        started = _time.monotonic()
        before = getattr(_ATTEMPT, "fallback", False)
        _ATTEMPT.fallback = fallback
        try:
            text = self._call_with_transient_retries(prov, fn, audio_bytes, retry)
        except Exception as e:
            failure = self._note_failure(prov, e, _time.monotonic() - started, sole, next_prov)
            return False, e, failure
        finally:
            _ATTEMPT.fallback = before
        self._note_success(prov)
        self._last_cloud_provider = prov
        return True, text, None

    def _note_failure(self, prov: str, exc: Exception, spent_s: float, sole: bool, next_prov):
        """A provider failed. Pause it, unless it is the only one, for longer
        each time it fails in a row; say what happened in app.log (class names
        and numbers only: no key, no text). Never raises."""
        failure = _nh.classify(exc)
        label = {"groq": "Groq", "openai": "OpenAI"}.get(prov, prov)
        cooldown, streak = None, 0
        try:
            import time as _time
            kind = _classify_asr_error(exc)
            err = str(exc)
            if sole:
                print(f"⚠️  {label} transcription failed ({err[:80]}); {label} is the "
                      f"only speech provider, so it is not paused")
            else:
                now = _time.monotonic()
                # A request that was itself at fault (a 400) says nothing about
                # the provider, so its pause stays at the first step.
                streak = 1 if failure.kind == _nh.OTHER else self._streak(prov).failed(now)
                base = _GROQ_AUTH_COOLDOWN_S if kind == "auth" else _GROQ_ERROR_COOLDOWN_S
                cooldown = _nh.escalated(base, streak)
                setattr(self, f"_{prov}_skip_until", now + cooldown)
                if kind == "auth":
                    print(f"⚠️  {label} auth/network blocked: skipping {label} transcription "
                          f"for {cooldown:.0f}s ({err[:80]})")
                else:
                    print(f"⚠️  {label} transcription failed ({err[:80]}), trying next provider")
        except Exception as e:      # noqa: BLE001 - bookkeeping must not replace the real error
            _wlog(f"[net] could not pause {prov} ({type(e).__name__})")
        try:
            _wlog(_nh.failover_line(
                _nh.STAGE_SPEECH, prov, failure, spent_s, cooldown, streak, next_prov,
                _nh.vpn_text(), note="not paused (the only speech provider)" if sole else ""))
        except Exception as e:      # noqa: BLE001
            _wlog(f"[net] could not log a failure ({type(e).__name__})")
        return failure

    def _note_success(self, prov: str) -> None:
        """A provider answered: its failures in a row, and any pause it was
        under (a probe that works), are over. Never raises."""
        try:
            was = self._streak(prov).succeeded()
            if self._skip_until(prov) > 0.0:
                setattr(self, f"_{prov}_skip_until", 0.0)
            if was:
                _wlog(f"[net] speech {prov} answered again after {was} failed "
                      f"{'try' if was == 1 else 'tries'} in a row")
        except Exception as e:      # noqa: BLE001
            _wlog(f"[net] could not clear {prov}'s failures ({type(e).__name__})")

    def _record_failovers(self, failed: list, used: str) -> None:
        """``used`` answered after the providers in ``failed`` ((name, kind):
        the network was the reason, or the key was refused) could not. Kept on the transcriber for
        the pipeline to say so once the words are pasted (``last_failovers``,
        like ``_last_cloud_provider``): never a toast on the hot path."""
        if not failed:
            return
        events = getattr(self, "last_failovers", None)
        if events is None:
            events = self.last_failovers = []
        for prov, kind in failed:
            event = _nh.failover_dict(prov, used, kind, _nh.STAGE_SPEECH)
            if event not in events:
                events.append(event)

    def _dispatch_pieces(self, chunks: list, exclude: str = None) -> str:
        """The pieces of a recording too big for one upload (see
        _split_audio_on_silence), one after another, joined. ``exclude`` skips
        one provider, as for _dispatch_one."""
        parts = []
        verified = False
        uncovered = 0.0        # None once a piece has no spans to judge by
        for idx, ch in enumerate(chunks):
            heard = self._dispatch_one(ch, exclude=exclude)
            # Each piece's segment times are its own, so its coverage is
            # measured on it, and the pieces' add up (3.16.3).
            spans = getattr(heard, "spans", None)
            piece = _uncovered_voice(ch, spans) if spans is not None else None
            uncovered = None if uncovered is None or piece is None else uncovered + piece
            # Strip a hallucinated outro PER CHUNK so a fake ending Whisper
            # tacks onto one chunk doesn't land in the middle of the joined
            # transcript. (The trailing strip below still covers chunk N.)
            # A thanks Groq's segments heard said (a voice under it) is the
            # speaker's in any piece, and stays.
            part = _strip_hallucinations(
                heard, speech_seconds=_speech_seconds(ch),
                end_said=bool(getattr(heard, "end_verified", False)),
            ).strip()
            _wlog(f"[whisper] chunk {idx+1}/{len(chunks)} -> {len(part.split())} words")
            if part:
                parts.append(part)
                # What Groq's segments said about the end of the take is the
                # last piece's, while the filter left that piece as it came.
                verified = bool(getattr(heard, "end_verified", False)) and part == str(heard).strip()
        out = _Heard(" ".join(parts))
        out.end_verified = verified
        out.uncovered_s = uncovered
        return out

    # ── A long take in parts while it records (src/transcribe_parts.py) ──────

    def parts_allowed(self) -> bool:
        """May a long take go for text in parts while it is still recorded?
        Only through a provider with a key: the model on this computer works
        at its own pace whatever the length, and Waffler Plus takes five
        minutes in one request (and tidies as it goes). Never raises."""
        try:
            if self._refresh_backend() in LOCAL_BACKENDS or self._plus_would_take_it():
                return False
            return self._has_client("groq") or self._has_client("openai")
        except Exception:
            return False

    def piece_hearer(self):
        """A function that hears one part of a take still being recorded:
        ``hear(wav) -> (text, info)``. It works on a copy of this transcriber
        (the same clients and the same providers, with a record of its own of
        what it did), so a part never mixes what it did with a take being
        turned into text at the same time on another thread."""
        import copy
        twin = copy.copy(self)

        def hear(wav_bytes):
            twin.last_failovers = []
            twin._prompt_sent = False
            twin._last_cloud_provider = ""
            return twin._hear_piece(wav_bytes)
        return hear

    def _hear_piece(self, wav_bytes: bytes):
        """One part of a long take: lifted, trimmed and padded as a whole take
        is, sent through the same providers, and filtered as a whole take's
        end is (a closing thanks said right before the pause stays). ``info``
        says who heard it, what it found, and ``suspect`` when it came back
        impossibly short for its speech (the parts are then given up on)."""
        profile = _voice_profile(wav_bytes)
        lifted = boost_quiet_speech(wav_bytes)
        trimmed, trailing = _trim_silent_tail(lifted, profile)
        padded = _pad_audio_with_silence(trimmed)
        heard = self._dispatch_one(padded)
        speech = _speech_seconds(padded)
        spans = getattr(heard, "spans", None)
        uncovered = _uncovered_voice(padded, spans) if spans is not None else None
        verified = bool(getattr(heard, "end_verified", False))
        voiced = _voiced_seconds(profile) if profile is not None else None
        text = _strip_hallucinations(
            heard, speech_seconds=speech, voiced_seconds=voiced,
            trailing_silence_s=None if verified else trailing,
            end_said=verified or (trailing is not None and trailing < _TAIL_MIN_S)).strip()
        words = len(text.split())
        short = (not _is_unspaced(text) and speech >= _MIN_SPEECH_S_FOR_RETRY
                 and words / max(speech, 0.1) < _MIN_WORDS_PER_SPEECH_SEC)
        suspect = short or _ends_on_derailment(text) or (not text and speech >= 5.0)
        _wlog(f"[whisper] part heard while recording: {speech:.1f}s of speech -> {words} words"
              + (" (too few: the take will go whole)" if suspect else ""))
        return text, {
            "provider": self._last_cloud_provider or "",
            "failovers": list(getattr(self, "last_failovers", None) or ()),
            "prompt_sent": bool(getattr(self, "_prompt_sent", False)),
            "uncovered_s": uncovered,
            "end_verified": verified and text == str(heard).strip(),
            "speech_s": speech, "words": words, "suspect": suspect,
        }

    def _parts_for_take(self, parts, raw_take: bytes):
        """``parts`` when they can stand for the start of this take: they are
        this take's (their last samples match), and this take goes to a
        provider with a key, as they did. Otherwise None: the whole take is
        sent, as before. Never raises."""
        try:
            if self._backend in LOCAL_BACKENDS or self._backend == BACKEND_PLUS:
                _wlog("[whisper] parts heard while recording not used: this take goes elsewhere")
                return None
            import io
            import wave
            import numpy as np
            with wave.open(io.BytesIO(raw_take), "rb") as w:
                if w.getsampwidth() != 2 or w.getnchannels() != 1 or w.getframerate() != parts.rate:
                    return None
                samples = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
            if not parts.matches(samples):
                _wlog("[whisper] parts heard while recording not used: they are not this take's")
                return None
            return parts
        except Exception as e:  # noqa: BLE001 - the whole take is sent instead
            _wlog(f"[whisper] parts heard while recording not used ({type(e).__name__})")
            return None

    def _join_parts(self, parts, processed: bytes, trailing_s=None):
        """The words of a take whose start was heard in parts while it
        recorded: those parts, then what was said after the last one, sent
        now. ``processed`` is the take lifted, trimmed and padded as
        transcribe_sync made it; ``trailing_s`` its silent end. What the
        parts did (a prompt sent, a provider replaced) counts as this take's."""
        import io
        import wave
        import numpy as np
        with wave.open(io.BytesIO(processed), "rb") as w:
            rate = w.getframerate()
            samples = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
        pad = int(rate * 0.3)        # _pad_audio_with_silence's 300 ms at each end
        tail = samples[pad + parts.offset:]
        texts = [t for t in parts.texts if t]
        infos = parts.infos
        uncovered = 0.0
        for info in infos:
            u = info.get("uncovered_s")
            uncovered = None if uncovered is None or u is None else uncovered + float(u)
        end_verified = bool(infos[-1].get("end_verified")) if infos else False
        tail_text = ""
        if len(tail) > pad + int(rate * 0.25):
            tail_wav = _wav_like(processed, np.concatenate([np.zeros(pad, dtype=np.int16), tail]))
            heard = self._dispatch_one(tail_wav)
            spans = getattr(heard, "spans", None)
            piece = _uncovered_voice(tail_wav, spans) if spans is not None else None
            uncovered = None if uncovered is None or piece is None else uncovered + piece
            verified = bool(getattr(heard, "end_verified", False))
            tail_text = _strip_hallucinations(
                heard, speech_seconds=_speech_seconds(tail_wav),
                end_said=verified or (trailing_s is not None and trailing_s < _TAIL_MIN_S)).strip()
            end_verified = verified and tail_text == str(heard).strip()
        else:
            # The take ended at the last cut: the last part's provider heard its end.
            self._last_cloud_provider = (infos[-1].get("provider") if infos else "") \
                or getattr(self, "_last_cloud_provider", "")
        if tail_text:
            texts.append(tail_text)
        events = getattr(self, "last_failovers", None)
        if events is None:
            events = self.last_failovers = []
        for info in infos:
            if info.get("prompt_sent"):
                self._prompt_sent = True
            for event in info.get("failovers") or ():
                if event not in events:
                    events.append(event)
        out = _Heard(" ".join(texts))
        out.end_verified = end_verified
        out.uncovered_s = uncovered
        _wlog(f"[whisper] {len(parts.texts)} part(s) heard while recording, then the last "
              f"{max(0, len(tail) - pad) / float(rate):.1f}s -> {len(out.split())} words")
        return out

    def _retry_if_incomplete(self, audio_bytes: bytes, transcript: str) -> str:
        """Detect a transcript that is impossibly short for the measured speech
        and retry on the alternate cloud provider.

        The live failure this exists for: 57 seconds of MEASURED speech came
        back as 18 words (0.32 words/speech-second) — the Whisper layer
        silently dropped ~85% of a dictation. Real speech never sustains below
        ~1 word/sec, so that ratio is a reliable broken-transcript signal
        (across 205 real recordings every healthy one measured >= 1.17).

        The alternate provider's transcript replaces the original only when
        meaningfully fuller (>= 1.25x the words). Any error in the retry path
        keeps the original — this can only ever improve the result.
        """
        try:
            if self._backend in LOCAL_BACKENDS or self._backend == BACKEND_PLUS \
                    or getattr(self, "last_plus", None):
                return transcript  # no alternate provider to retry on
            if _is_unspaced(transcript):
                # Chinese, Japanese and Thai are written without spaces, so
                # words per second of speech measures nothing: a long take
                # would always look "impossibly short" and be sent twice.
                return transcript
            words = len((transcript or "").split())
            # transcribe_sync has measured this very recording already (a
            # second pass over a 20-minute take is wasted work): it leaves the
            # answer here, with the recording it belongs to.
            speech_s = None
            measured = getattr(self, "_measured_speech", None)
            if measured is not None and measured[0] is audio_bytes:
                speech_s = measured[1]
            if speech_s is None:
                speech_s = _speech_seconds(audio_bytes)
            if speech_s < _MIN_SPEECH_S_FOR_RETRY:
                return transcript
            wps = words / speech_s
            # Two independent triggers. A low word rate catches a transcript
            # that lost most of the clip; a derailment tail catches the case
            # where only the final window was replaced (the rate then looks
            # healthy: 159 words for 57 s is 2.8 w/s, but the last 20 s of
            # speech had become "and the rest of the team.").
            tail_derailed = _ends_on_derailment(transcript)
            if wps >= _MIN_WORDS_PER_SPEECH_SEC and not tail_derailed:
                return transcript
            # Too few words for the measured speech, which counts a lifted
            # room's hiss. Where Groq's segments say where the words were,
            # retry only if clear voice lies outside all of them (3.16.3: see
            # _MIN_UNCOVERED_VOICE_S). This can only hold back a retry the
            # rule above would send. A derailed ending is not judged so: its
            # invented segment sits over the voice it replaced.
            # What that look found goes in the log line of a retry that is
            # sent: on 3.16.3 a 56 s take was sent again and the log could not
            # say whether voice lay outside the segments or there was nothing
            # to check it against.
            # An answer that is only a stock line was written over the speech
            # and carries its times, so they vouch for nothing either.
            invented = _only_a_stock_line(transcript) and _is_invented_answer(
                transcript, speech_s, _voiced_seconds(_voice_profile(audio_bytes)))
            cover_note = ""
            if not tail_derailed and not invented:
                uncovered = getattr(transcript, "uncovered_s", None)
                had_spans = uncovered is not None or getattr(transcript, "spans", None) is not None
                if uncovered is None and had_spans:
                    uncovered = _uncovered_voice(audio_bytes, transcript.spans)
                if uncovered is not None and uncovered < _MIN_UNCOVERED_VOICE_S:
                    _wlog(f"[whisper] {words} words for {speech_s:.1f}s of speech, but "
                          f"Groq's segments cover all but {uncovered:.1f}s of the clear "
                          f"voice: no retry")
                    return transcript
                if uncovered is not None:
                    cover_note = f"; {uncovered:.1f}s of clear voice is outside Groq's segments"
                elif had_spans:
                    cover_note = "; the audio could not be measured against Groq's segments"
                else:
                    cover_note = "; no segments to check it against"
            factor = _RETRY_IMPROVEMENT_FACTOR
            if tail_derailed:
                factor = _TAIL_RETRY_IMPROVEMENT_FACTOR
                why_suspect = "ends on a known decoder-derailment phrase"
            elif invented:
                why_suspect = f"{wps:.2f} w/s and only a stock line"
            else:
                why_suspect = f"{wps:.2f} w/s is below {_MIN_WORDS_PER_SPEECH_SEC}{cover_note}"
            first_provider = getattr(self, "_last_cloud_provider", None)
            _wlog(f"[whisper] SUSPICIOUS transcript: {words} words for "
                  f"{speech_s:.1f}s of speech ({why_suspect}) via "
                  f"{first_provider or '?'} — retrying on alternate provider")
            self.last_retry_fired = True
            # A recording over the single-upload size (18 MB, a bit over 9
            # minutes) goes to the other provider in the same pieces as it did
            # the first time: all of a 20-minute take at once is 38 MB, past
            # what either will take, and the retry could only fail.
            pieces = _split_audio_on_silence(audio_bytes)
            if len(pieces) > 1:
                alt = self._dispatch_pieces(pieces, exclude=first_provider)
            else:
                alt = self._dispatch_one(audio_bytes, exclude=first_provider)
            alt_words = len((alt or "").split())
            if invented and alt_words >= 3 and not _only_a_stock_line(alt):
                # Nothing of an invented line has to survive in what replaces
                # it: the overlap rule below refused the real words for it.
                _wlog(f"[whisper] retry heard {alt_words} words where the first answer "
                      f"was only a stock line: using them")
                return alt
            if alt_words < max(1, words) * factor:
                _wlog(f"[whisper] retry no better ({alt_words} words) — keeping original")
                return transcript
            # Being longer is necessary but nowhere near sufficient. Replacing
            # the user's transcript is destructive, so the alternate has to look
            # like MORE OF THE SAME SPEECH rather than a different utterance.
            safe, why = _alternate_is_safe_replacement(transcript, alt)
            if not safe:
                self.last_retry_rejected = True
                _wlog(f"[whisper] retry produced {alt_words} words (was {words}) "
                      f"but REJECTED: {why}. Keeping the original transcript; "
                      f"this recording is flagged as possibly incomplete.")
                return transcript
            _wlog(f"[whisper] retry recovered {alt_words} words "
                  f"(was {words}) — using alternate transcript ({why})")
            return alt
        except Exception as e:
            _wlog(f"[whisper] incomplete-transcript retry failed: {type(e).__name__}")
            return transcript

    def transcribe_sync(self, audio_bytes: bytes):
        # The parts of a long take heard while it recorded, if any (handed
        # over by parts_heard on this thread; src/transcribe_parts.py).
        _parts = _claim_parts()
        # On this computer or a provider, as Settings has it for this
        # recording; or, for a dictation, Waffler Plus when it is chosen.
        self.last_plus = None
        self.last_plus_gone = ""
        self._refresh_backend()
        if getattr(self, "plus_allowed", False):
            self._choose_plus()
        # Provenance, reset per recording so a stale response from an earlier
        # dictation can never be attributed to this one. These are the
        # UNTOUCHED provider words: everything below (hallucination filter,
        # vocab-echo discard, boilerplate discard) edits a copy, and the
        # caller stores both so a filtering mistake stays recoverable.
        self.last_asr_response = ""
        self.last_asr_filtered = False
        # Whether any request for this recording carried the Vocabulary as
        # its prompt (set where one is sent: OpenAI, the local model, Groq
        # only with the owner's switch). Only then can a transcript be an
        # echo of the prompt: see the vocab-echo discard below.
        self._prompt_sent = False
        # Measured speech and whether a cross-provider retry fired. Surfaced so
        # the quality signals are computed from evidence, not guesses.
        # ``last_voiced_seconds`` is the strict measure (_voiced_seconds; None
        # when it could not be taken): with a second or more of it and no
        # words, the dictation is kept as a card (app.py _process).
        self.last_speech_seconds = 0.0
        self.last_voiced_seconds = None
        self.last_retry_fired = False
        # Set when a retry produced a longer transcript that was refused as
        # unsafe. The recording is then known to be suspect AND unrecovered,
        # which is worth telling the user about.
        self.last_retry_rejected = False
        # Which provider could not be reached from this network and had to be
        # replaced by another for this recording (net_health.failover_dict).
        self.last_failovers = []
        # The level the speech arrived at, in dBFS, before any lift (None when
        # nothing in it is voiced). Kept with the Journal entry, where the
        # quiet-microphone tip reads the last ten (src/quiet_mic.py).
        self.last_speech_dbfs = None
        # Measured once, on the take as recorded: its level, its silent end
        # and how much of it is voiced beyond doubt (see _voice_profile).
        _raw_take = audio_bytes
        _profile = _voice_profile(audio_bytes)
        if _profile is not None and _profile.level_db is not None:
            self.last_speech_dbfs = round(_profile.level_db, 1)
        # A take with no speech in it is not sent to the model on this
        # computer: with a Vocabulary it read the list back in a loop for 5 to 8
        # seconds before the filters below threw that away (the accuracy
        # benchmark, December 2026). "No speech" is what the filters call near
        # silence: nothing voiced beyond doubt (_MIN_VOICED_S) and under
        # _NEAR_SILENCE_S on the loose measure. The words are nothing, as they
        # were after the filters; the providers answer in well under a second
        # and are asked as before.
        if self._backend in LOCAL_BACKENDS and _profile is not None:
            _voiced_now = _voiced_seconds(_profile)
            if _voiced_now is not None and _voiced_now < _MIN_VOICED_S \
                    and _speech_seconds(audio_bytes) < _NEAR_SILENCE_S:
                self.last_voiced_seconds = _voiced_now
                self.last_asr_filtered = True
                _wlog(f"[whisper] no speech in the take ({_voiced_now:.2f}s voiced): "
                      f"not sent to the model on this computer")
                return ""
        audio_bytes = boost_quiet_speech(audio_bytes)
        # The silent end goes after the lift (sized on the whole take, as
        # before) and before the padding (3.16.3): see _trim_silent_tail. The
        # 300 ms of exact zeros stays at both ends, as before: the owner's
        # takes end within 0.2 s of the last word and come back whole with it,
        # and at the start it still guards a clipped first word.
        audio_bytes, _trailing_s = _trim_silent_tail(audio_bytes, _profile)
        audio_bytes = _pad_audio_with_silence(audio_bytes)
        # Most of a long take may have been heard already, in parts, while it
        # was being recorded: then only what came after the last part is sent.
        _from_parts = self._parts_for_take(_parts, _raw_take) if _parts is not None else None

        # Long-recording fix: split clips over ~30 s into <= 25-30 s chunks on
        # silence so Whisper's decoder doesn't terminate early and drop the
        # tail (the "speaks for a minute, only the first 20 s survives + a
        # 'Thank you for watching!' hallucination" bug). Short clips -- the
        # common case -- come back as a single chunk and take the unchanged
        # single-shot path.
        chunks = [audio_bytes] if _from_parts is not None else _split_audio_on_silence(audio_bytes)
        if _from_parts is None and self._backend == BACKEND_PLUS and len(chunks) == 1:
            # Waffler Plus takes five minutes of audio in one request: a
            # longer take goes up in the same pieces a very long one does.
            chunks = _split_audio_on_silence(audio_bytes, max_single_shot_bytes=_PLUS_SINGLE_SHOT_BYTES)
        # Measure speech ONCE here: the hallucination filter and the
        # incomplete-transcript check both need audio evidence rather than
        # guesses about the text, and measuring twice on a 20 MB clip is
        # wasted work.
        _clip_speech_s = _speech_seconds(audio_bytes)
        self.last_speech_seconds = _clip_speech_s
        # Diagnostic: how long was the clip and did we split it? Via _wlog so it
        # actually lands in app.log (unlike the old print()s).
        try:
            import io as _io, wave as _wave
            with _wave.open(_io.BytesIO(audio_bytes), "rb") as _w:
                _clip_s = _w.getnframes() / float(_w.getframerate() or 1)
            _wlog(f"[whisper] clip={_clip_s:.1f}s -> {len(chunks)} chunk(s)")
        except Exception:
            pass
        if _from_parts is not None:
            raw = self._join_parts(_from_parts, audio_bytes, _trailing_s)
        elif len(chunks) > 1:
            raw = self._dispatch_pieces(chunks)
        else:
            raw = self._dispatch_one(chunks[0])
            _wlog(f"[whisper] single-shot -> {len(raw.split())} words")

        # Incomplete-transcript safety net: if the word count is impossibly low
        # for the measured seconds of speech, retry on the alternate provider
        # and keep whichever transcript is fuller. (The live failure: 57s of
        # speech -> 18 words, ~85% of a dictation silently gone.)
        self._measured_speech = (audio_bytes, _clip_speech_s)
        try:
            raw = self._retry_if_incomplete(audio_bytes, raw)
        finally:
            self._measured_speech = None

        # Snapshot the provider's words BEFORE any filtering runs (as plain
        # text: Groq's words come as a _Heard).
        self.last_asr_response = str(raw)

        # Pass MEASURED speech duration so the filter decides ambiguous
        # cases on audio evidence instead of guessing from the text, and
        # (3.16.3) the strict measure and the silent end the cut found. When
        # Groq's segments showed a voice under a final thanks, that thanks
        # was said, and the silent end after it is no evidence against it.
        _voiced_s = _voiced_seconds(_profile) if _profile is not None else None
        self.last_voiced_seconds = _voiced_s
        _heard_said = bool(getattr(raw, "end_verified", False))
        # The end of the take was spoken when Groq heard a voice under its
        # final thanks, or when the take ended on the voice (a silent end
        # shorter than _TAIL_MIN_S): a closing "Thank you." is then the
        # speaker's (December 2026: it was taken off every dictation).
        _ended_on_voice = _trailing_s is not None and _trailing_s < _TAIL_MIN_S
        cleaned = _strip_hallucinations(
            raw, speech_seconds=_clip_speech_s, voiced_seconds=_voiced_s,
            trailing_silence_s=None if _heard_said else _trailing_s,
            end_said=_heard_said or _ended_on_voice)
        if cleaned != raw:
            # Metadata only — don't print the transcript text (PII; app.log
            # ships in the Download Logs bundle).
            print(f"[whisper] Stripped hallucination ({len(raw)}→{len(cleaned)} chars)")

        # A made-up sign-off in front of, or behind, real words ("Thank you for
        # watching So that the ...") goes, by the Meetings engine's rule: only
        # the phrases nobody says aloud, and never a line that is only one.
        if cleaned:
            try:
                signed_off = _meetings_transcribe().strip_signoffs(cleaned)
            except Exception:   # noqa: BLE001
                signed_off = cleaned
            if signed_off != cleaned:
                _wlog(f"[whisper] Stripped a made-up sign-off ({len(cleaned)}→{len(signed_off)} chars)")
                cleaned = signed_off

        # A stock line in place of a long stretch of speech, from every provider
        # asked: not what was said, so it is not pasted. With a clear voice and
        # no words the take is kept as a Not sent card (app.py _process).
        if _is_invented_answer(cleaned, _clip_speech_s, _voiced_s):
            _wlog(f"[whisper] Discarded a stock line written over {_voiced_s:.1f}s of clear voice "
                  f"({len(cleaned)} chars)")
            self.last_asr_filtered = True
            return ""

        # Words written with nobody speaking (a foreign phrase or "The" over a
        # quiet take or a cough) are not a dictation: the Meetings engine's
        # audio rule, `invented`, decides, on the voice in the whole take.
        if cleaned and _take_is_invented(cleaned, audio_bytes, _raw_take):
            _wlog(f"[whisper] Discarded words written over no speech ({len(cleaned)} chars)")
            self.last_asr_filtered = True
            return ""

        # Whisper sometimes echoes the vocab prompt verbatim on silence —
        # discard rather than pasting the user's vocabulary list as output.
        # Only when a prompt was sent for this recording: _is_vocab_echo goes
        # by the words alone (a short transcript made mostly of Vocabulary
        # words), which is also what "Open Waffler." or "Use Claude" is. Groq
        # is sent no prompt, so nothing it returns is an echo, and before
        # this check those dictations came back as nothing.
        if getattr(self, "_prompt_sent", False):
            try:
                vocab = load_vocab()
            except Exception:
                vocab = []
            if _is_vocab_echo(cleaned, vocab):
                # In app.log, not only on the console: a dictation thrown
                # away must be findable afterwards. A length, never the words.
                _wlog(f"[whisper] Discarded vocab-echo hallucination ({len(cleaned)} chars)")
                self.last_asr_filtered = True
                return ""

        # Discard known boilerplate Whisper produces on silence / near-silence
        # ("Thanks for watching!", "Please subscribe", etc.) — but ONLY when the
        # audio agrees it was silence. A user who genuinely says just "Thank
        # you." or "Thanks." produces text identical to the classic
        # hallucination, and blanking that is silent loss of their words.
        # Since 3.16.3 the measured speech must include some audio voiced
        # beyond doubt: a lifted noise floor alone used to vouch for it.
        if _is_whisper_hallucination(cleaned):
            if _clip_speech_s >= _NEAR_SILENCE_S and (
                    _voiced_s is None or _voiced_s >= _MIN_VOICED_S):
                _wlog(f"[whisper] boilerplate-shaped text kept: "
                      f"{_clip_speech_s:.1f}s of measured speech says it is real")
            elif _is_short_reply(cleaned) and _voiced_s is not None and _voiced_s >= _MIN_VOICED_S:
                # "OK.", "Thank you.", "Bye." said in a take too short for
                # the loose measure to reach _NEAR_SILENCE_S: the strict
                # measure heard a voice for it, and it is pasted.
                _wlog(f"[whisper] a short reply kept: {_voiced_s:.2f}s of clear voice under it")
            else:
                print(f"[whisper] Discarded boilerplate hallucination ({len(cleaned)} chars)")
                self.last_asr_filtered = True
                return ""

        self.last_asr_filtered = cleaned != raw
        return cleaned

    def get_duration_seconds(self) -> float:
        """Return the duration of the last transcription in seconds (API only)."""
        return getattr(self, '_last_duration', 0.0)

    # ── On this computer ─────────────────────────────────────────────────────

    def _transcribe_local(self, audio_bytes: bytes) -> str:
        """The model on this computer (src/local_stt.py): no key, no network.
        The Vocabulary goes in as the words to listen for, as it does for the
        providers. Raises local_stt.LocalSTTError (the model is not downloaded,
        or could not run); the caller keeps the recording."""
        t0 = time.time()
        vocab    = load_vocab()
        # Not the entries said exactly like an everyday word ("Xero" for
        # "zero"): the model writes the name for the word.
        hint     = vocab_prompt_hint(speech_safe_vocab(vocab))
        settings = load_settings()
        # The person's pick, "auto" if they chose Auto-detect, else this
        # computer's own language (src/languages.py): never left to a guess.
        language = _resolve_language(settings.get("language"))
        if hint:
            self._prompt_sent = True
        text = _local_stt.transcribe(audio_bytes, language=language, prompt=hint or None)
        self._last_cloud_provider = BACKEND_LOCAL
        _wlog(f"[whisper] on this computer ({(time.time()-t0)*1000:.0f}ms, {len(text)} chars)")
        return text

    # ── Groq (fastest cloud) ─────────────────────────────────────────────────

    def _transcribe_groq(self, audio_bytes: bytes) -> str:
        """Groq Whisper — same model, ~10-50x faster than OpenAI."""
        t0 = time.time()
        print("⚡ Groq Whisper API...")
        upload = _upload_file(audio_bytes)
        try:
            settings = load_settings()
            lang     = _resolve_language(settings.get("language"))
            # The custom vocabulary is deliberately NOT sent as a prompt to
            # whisper-large-v3. Proven on retained audio (v3.14.97): with the
            # name list as the prompt, an 80 s clip came back as 159 words
            # ending "...and the rest of the team." (the whole final window
            # replaced by a list completion); every list-shaped variant
            # derailed the same way ("Thank you for watching!", "Subtitles by
            # the Amara.org community", "and so on."); with no prompt the same
            # model returned all 214 words, twice. On the same day's clips the
            # prompt gave no spelling benefit either ("craic" -> "Craig" both
            # ways); ``apply_vocab_corrections`` downstream fixes those.
            # ``WAFFLER_WHISPER_PROMPT=1`` restores the old behaviour.
            hint = ""
            if os.environ.get("WAFFLER_WHISPER_PROMPT") == "1":
                hint = vocab_to_prompt(speech_safe_vocab(load_vocab()))

            def ask(response_format):
                kwargs = dict(
                    model="whisper-large-v3",
                    file=upload,
                    response_format=response_format,
                )
                if hint:
                    kwargs["prompt"] = hint
                    self._prompt_sent = True
                if lang:
                    kwargs["language"] = lang
                # Per-request timeout scaled to the clip's size — the flat 60s
                # client default kills large uploads on slow uplinks — and
                # short to connect when OpenAI can take the clip instead. The
                # WAV size is kept even when FLAC goes, so a FLAC upload only
                # ever has more time than before, never less.
                kwargs["timeout"] = _request_timeout(len(audio_bytes))
                return self._groq_client.audio.transcriptions.create(**kwargs)

            # The words with their segments (3.16.3), so an ending Whisper
            # invented over no speech can be told and dropped (_groq_words).
            # If Groq will not send them, or sends something unreadable, the
            # plain text is asked for, as before.
            try:
                response = ask("verbose_json")
            except Exception as e:
                if not _detail_refused(e):
                    raise
                _wlog("[whisper] Groq would not send segments; asked for its plain text")
                response = ask("text")
            text = _groq_words(response, audio_bytes)
            if text is None:
                _wlog("[whisper] Groq's answer could not be read; asked for its plain text")
                text = _groq_words(ask("text"), audio_bytes) or _Heard("")
            duration = time.time() - t0
            self._last_duration = duration
            print(f"⚡ Groq Whisper ({duration*1000:.0f}ms, {len(text)} chars)")
            return text
        except Exception as e:
            print(f"❌ Groq Whisper error: {e}")
            raise

    # ── API fallback ─────────────────────────────────────────────────────────

    def _transcribe_api(self, audio_bytes: bytes) -> str:
        """OpenAI Whisper API — always works, needs internet."""
        t0 = time.time()
        print("📡 OpenAI Whisper API...")
        upload = _upload_file(audio_bytes)
        try:
            # gpt-transcribe is a GPT language model that reads the prompt as
            # text: a writing model, so it is not told the words that are or
            # sound like everyday words ("Nour" for "our"), as Waffler Plus is
            # not (llm_safe_vocab; the dictation audit, December 2026).
            vocab    = llm_safe_vocab(load_vocab())
            hint     = vocab_prompt_hint(vocab)
            settings = load_settings()
            lang     = _resolve_language(settings.get("language"))
            kwargs = dict(model=self.model, file=upload, response_format="text")
            if hint:
                kwargs["prompt"] = hint
                self._prompt_sent = True
            if lang:
                kwargs["language"] = lang
            # Per-request timeout scaled to the clip's size — the flat 60s
            # client default kills large uploads on slow uplinks — and short
            # to connect when Groq can take the clip instead.
            kwargs["timeout"] = _request_timeout(len(audio_bytes))
            response = self.client.audio.transcriptions.create(**kwargs)
            text = response.strip()
            duration = time.time() - t0
            self._last_duration = duration  # Store for usage tracking
            print(f"✅ API Whisper ({duration*1000:.0f}ms, {len(text)} chars)")
            return text
        except Exception as e:
            print(f"❌ Whisper API error: {e}")
            # A model pinned with OPENAI_WHISPER_MODEL that OpenAI has retired
            # moves to the default for the session and the clip is sent again,
            # as the clean-up moves on from a retired model. The default
            # itself gone is raised like any other failure.
            if not (_openai_model_gone(e) and self.model != OPENAI_TRANSCRIBE_MODEL):
                raise
            _wlog(f"[whisper] OpenAI model {self.model!r} is gone, "
                  f"switching to {OPENAI_TRANSCRIBE_MODEL!r}")
            self.model = OPENAI_TRANSCRIBE_MODEL
        return self._transcribe_api(audio_bytes)
