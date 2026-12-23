"""LLM styling module — a fallback chain over the providers the person has a key
for, tried in the order they chose in Settings. The default order:

  1. Groq openai/gpt-oss-120b  (fast, and a free tier; the one provider that
                                also does the speech to text)
  2. OpenAI gpt-6-luna         (slower but always available, the backstop)
  3. Cerebras gpt-oss-120b     (optional and no longer recommended: it has no
                                speech-to-text endpoint, so it can never run a
                                dictation on its own)

Order rationale: Groq is tried FIRST — not because it's the only fast one, but
because its free tier means a typical user pays nothing for clean-up until
that allowance is used up, and one key covers both stages of a dictation.
OpenAI answers when Groq cannot (a limit, an outage), and Cerebras after that
for anyone who set it up. Every provider's model can be replaced without a
release (GROQ_STYLE_MODEL, GROQ_STYLE_FALLBACK_MODEL, OPENAI_STYLE_MODEL,
CEREBRAS_MODEL), and Groq moves to a backup model by itself when it retires
one, as OpenAI moves from a retired model pinned with OPENAI_STYLE_MODEL to
the default. The earlier chain (Groq Llama 3.3 70B first, Cerebras second)
ended when Groq retired that model.

All three speak OpenAI-compatible chat-completions APIs. The same prompt is
sent everywhere so behaviour is consistent.

How a request is made
---------------------
``OpenAIStyler._chat()`` is the one way to ask the user's providers for a
reply, in the order they chose: ``_chat(system, user, max_tokens=...,
temperature=..., json_mode=False, deadline=..., purpose=...)`` returns a
``ChatReply`` (text, provider, model, usage) or raises ``ChatError``. Features
with their own prompt (transforms, spoken commands) use it. The clean-up's
``_style_groq``, ``_style_cerebras`` and ``_style_openai`` share the same
per-provider bodies (``_chat_groq`` and friends: client, model, reasoning flags,
cooldowns, reading a failure) and add the clean-up's own system message,
output budget and post-processing. Everything that belongs to one call (the
transcript, the output budget, the deadline) is passed to it or held in a
``_StyleCall`` for that call alone; only what is really shared between calls
(a provider's cooldown, which Groq model is current) lives on the styler.
"""

from openai import OpenAI
from dataclasses import dataclass
from pathlib import Path
import contextlib
import os
import threading
import time
import re

try:
    from data_paths import data_dir as _data_dir
    import languages as _languages
    import net_health as _nh
    from log_util import log as _log_line
except ImportError:  # imported as src.style_openai
    from src.data_paths import data_dir as _data_dir
    from src import languages as _languages
    from src import net_health as _nh
    from src.log_util import log as _log_line

# ── Try to load Groq SDK ────────────────────────────────────────────────────
_groq_mod = None
try:
    import groq as _groq_mod
except ImportError:
    pass

# Each client keeps an idle connection open long enough to still be there when
# the key comes up, and is connected at key-down (src/provider_link.py).
try:
    import provider_link as _link
except ImportError:  # imported as src.style_openai
    from src import provider_link as _link
try:
    import openai as _openai_mod
except Exception:  # noqa: BLE001
    _openai_mod = None


# Per-provider cap on a single cleanup call.
#
# The OpenAI SDK default is 600 s, which is where the "styling took 602347 ms"
# hangs came from: a wedged provider blocked the whole dictation for ten
# minutes instead of failing over. That became 30 s, which was still enough for
# ONE hung provider to stall a dictation for half a minute - and across a
# 3-provider chain two hops could stack to 60-78 s (observed live). 15 s leaves
# generous headroom over every measured healthy p95 (all < 6 s) while
# abandoning a hung provider fast.
_STYLE_TIMEOUT_S = 15.0

# The first pause after a provider's connection fails. Each failure in a row
# doubles it (30 s, 60 s, 120 s, 240 s, then 5 minutes, net_health.escalated)
# and the first answer starts it again, so behind a VPN that drops a
# provider's packets the clean-up stops waiting on it after a couple of
# dictations and tries it again every few minutes. A connect that hangs is
# also given only net_health.CONNECT_TIMEOUT_FAST_S when another provider is
# next in the order (_request_timeout), so one such wait costs seconds.
_CONNECTION_COOLDOWN_BASE_S = _nh.ERROR_COOLDOWN_BASE_S

# A 404 / model_not_found is a standing condition, not a blip: re-probing it on
# every dictation costs a full round-trip for nothing (app.log carried 458 such
# probes). Long enough to stop the bleeding, short enough that restored access
# recovers without a restart.
_MODEL_UNAVAILABLE_COOLDOWN_S = 3600.0

# How a provider says "this model is gone". The first group are codes and
# phrases that cannot be anything else, so they are checked before the looser
# substring tests for rate limits and auth (a decommission notice that says
# "migrate to ..." contains "rate"). A bare 404, or "does not exist", is
# checked last: "404" can sit inside a rate limit's own numbers.
_MODEL_GONE_CODES = ("model_not_found", "model_decommissioned", "decommissioned",
                     "no longer supported")
_MODEL_GONE_LOOSE = ("does not exist", "404")


def _model_is_gone(error_msg: str, loose: bool = True) -> bool:
    lower = str(error_msg).lower()
    if any(m in lower for m in _MODEL_GONE_CODES):
        return True
    return loose and any(m in lower for m in _MODEL_GONE_LOOSE)


# The OpenAI backup's clean-up model. gpt-4.1-mini, the model before it, shuts
# down on 14 January 2027 and OpenAI names gpt-6-luna as its replacement
# (developers.openai.com/api/docs/deprecations, checked 2026-11-03). It is the
# cheapest current GPT-6 model ($0.10 in / $0.50 out per 1M tokens against
# gpt-4.1-mini's $0.40 / $1.60) and the only cheaper current sibling,
# gpt-5.4-nano, is itself deprecated. It is a reasoning model, so it is asked
# differently: see _openai_request_extras.
OPENAI_STYLE_MODEL = "gpt-6-luna"

# OpenAI models known to answer with no reasoning at all when sent
# reasoning_effort "none", which is also what lets them take a temperature
# (gpt-6-luna, checked live 2026-11-03: 0 reasoning tokens).
_OPENAI_NO_REASONING_MODELS = ("gpt-6-luna",)


def _openai_is_reasoning_model(model: str) -> bool:
    name = str(model or "").lower()
    return name.startswith(("gpt-5", "gpt-6")) or bool(re.match(r"o\d", name))


def _openai_request_extras(model: str) -> tuple:
    """What an OpenAI chat request carries besides the messages, for ``model``.

    The output cap goes as ``max_completion_tokens``: reasoning models refuse
    ``max_tokens`` ("Use 'max_completion_tokens' instead", a 400 from
    gpt-6-luna) and every current chat model takes the newer name. It and the
    reasoning flag ride in ``extra_body`` so an older openai package (the
    requirement is >=1.0.0) sends them unchanged. A model known to answer
    without reasoning is told not to reason: a formatting job gains nothing
    from it and dictation waits on every token. Any other reasoning model a
    power user pins is left at its own default and sent no temperature, which
    such models refuse. Returns ``(extra_body, keeps_temperature)``."""
    name = str(model or "").lower()
    if any(name.startswith(m) for m in _OPENAI_NO_REASONING_MODELS):
        return {"reasoning_effort": "none"}, True
    return {}, not _openai_is_reasoning_model(name)

# Overall wall-clock budget for the WHOLE styling step (all fallback attempts).
#
# The bug this fixes: there was only ever a PER-PROVIDER timeout, never an
# aggregate one, so style() would keep grinding down the fallback chain until
# something answered — 30s, 60s, 78s. The documented promise that Waffler
# "pastes raw if the cleanup doesn't come through" therefore almost never
# fired: it only triggers when EVERY provider fails outright (9 times in 2347
# recordings), whereas 42 recordings sat >10s and 24 sat >30s because a
# provider eventually won. Users waited instead of getting their words.
#
# Scaled to input length on purpose. A flat 10-12s cap would CLIP legitimate
# long dictations: _max_out_tokens scales to 8192 and a 70B model at ~270
# tok/s can genuinely need ~30s to clean a very long transcript. So: an 8s
# base plus ~30ms/word, floored at 12s and capped at 30s.
#   30 words -> 12s | 300 words -> 17s | 1000+ words -> 30s
_STYLE_DEADLINE_FLOOR_S = 12.0
_STYLE_DEADLINE_CAP_S = 30.0
_STYLE_DEADLINE_BASE_S = 8.0
_STYLE_DEADLINE_PER_WORD_S = 0.03

# Don't start a provider call with less than this left on the clock — a
# sub-second attempt just burns the remainder and still fails.
_STYLE_MIN_ATTEMPT_S = 1.5
# How much of a provider's error message goes in app.log (never a traceback).
_LOGGED_ERROR_CHARS = 120


def _dictation_language() -> str:
    """The language chosen in Settings ("en" unless set or unreadable)."""
    try:
        from transcribe_whisper import load_settings
        return _languages.effective(load_settings().get("language"))
    except Exception:
        return "en"


def _dialect_instruction(settings: dict) -> str:
    """The sentence that fills ``{dialect_instruction}`` in the prompt.

    Spelling (Settings, Spelling) when the language is English, which is the
    default and the only case before the language picker: those sentences are
    unchanged to the byte. In any other language the English spelling rule
    does not apply, and the prompt is written in English, so a model can
    answer a Spanish transcript in English; the language rule (src/languages.py)
    takes the slot and says to keep the spoken language. An unknown or
    unreadable language is treated as English.
    """
    dialect = settings.get("dialect", "auto")
    if dialect == "en-GB":
        text = "Use British English spelling (e.g. colour, organise, analyse, centre, behaviour, realise, programme, defence, licence, favour, catalogue)."
    elif dialect == "en-US":
        text = "Use American English spelling (e.g. color, organize, center, behavior, realize, program, defense, license, favor, catalog)."
    else:
        text = "Use the same spelling as the user. Do not change spelling conventions."
    code = _languages.effective(settings.get("language"))
    if _languages.is_valid(code):
        return _languages.language_instruction(code) or text
    return text


# Speech to text sometimes writes a whole take in lower case with no
# punctuation at all (about one take in four in a review of real use, most
# often the long, fast ones). The prompt asks for punctuation "as the speech
# flow dictates" and also for the speaker's register to be kept, and the model
# read such a take as a lower-case register: fillers went, and 200 words were
# pasted as one unbroken line. For those takes only, a note after the spelling
# rule says what the missing punctuation is. A take that arrives punctuated is
# sent exactly what it always was, and the note sits after everything the
# provider caches, so the cached prompt is the same for both.
_UNPUNCTUATED_MIN_WORDS = 12
_UNPUNCTUATED_LONG_WORDS = 30
_UNPUNCTUATED_MARKS_PER_WORD = 0.04
_UNPUNCTUATED_NOTE = (
    "PUNCTUATION NOTE: this transcript came from speech to text with little or no "
    "punctuation and few capitals. That is a transcription artefact, not the speaker's "
    "register. Add the full stops, commas and question marks the speech flow dictates, "
    "and capitalise sentence starts, I, names, days and months. Every other rule above "
    "still applies: keep every word that is not filler, in the order spoken."
)


def _looks_unpunctuated(transcript: str) -> bool:
    """A take speech to text returned without its punctuation: fewer than one
    mark in 25 words, and either long, or starting in lower case, or with no
    full stop at its end. A short, properly written sentence with no comma in
    it ("Can you check whether ... yet.") is not one."""
    text = (transcript or "").strip()
    words = len(text.split())
    if words < _UNPUNCTUATED_MIN_WORDS:
        return False
    if len(re.findall(r"[.!?,;:]", text)) >= words * _UNPUNCTUATED_MARKS_PER_WORD:
        return False
    first = next((c for c in text if c.isalpha()), "")
    return (words >= _UNPUNCTUATED_LONG_WORDS or first.islower()
            or text[-1] not in ".!?…")


# The model on this computer runs at this computer's own speed. On a card or
# an Apple chip a dictation takes a second or two, but on a Windows processor
# it measured 3.9 to 5.7 s for a short one and the answer is as long as the
# take, so a 300-word dictation outran the provider-sized budget above (17 s)
# and was pasted as said, in one block, which looked like "no formatting".
# Base, per word and cap here are for that model alone.
_LOCAL_DEADLINE_BASE_S = 20.0
_LOCAL_DEADLINE_PER_WORD_S = 0.12
_LOCAL_DEADLINE_CAP_S = 120.0


def _local_style_deadline_for(word_count: int) -> float:
    """Overall budget (seconds) for a clean-up by the model on this computer."""
    scaled = _LOCAL_DEADLINE_BASE_S + max(0, word_count) * _LOCAL_DEADLINE_PER_WORD_S
    return max(_STYLE_DEADLINE_FLOOR_S, min(_LOCAL_DEADLINE_CAP_S, scaled))


def _style_deadline_for(word_count: int) -> float:
    """Overall styling budget (seconds), scaled to transcript length."""
    scaled = _STYLE_DEADLINE_BASE_S + max(0, word_count) * _STYLE_DEADLINE_PER_WORD_S
    return max(_STYLE_DEADLINE_FLOOR_S, min(_STYLE_DEADLINE_CAP_S, scaled))

# Canonical provider order used when the user hasn't configured one.
# Groq first: it is the only provider that covers BOTH pipeline stages
# (Whisper for speech, gpt-oss for cleanup) and it is the faster of the two
# at each. OpenAI second as the always-available backstop. Cerebras is still
# supported for anyone who has a key, but it is no longer recommended: it has
# no speech-to-text endpoint at all, so it can never run a dictation on its
# own, and it therefore always needed a second provider alongside it.
_DEFAULT_PROVIDER_ORDER = ["groq", "openai", "cerebras"]


def _normalize_provider_order(order) -> list:
    """Return a clean permutation of groq, openai and cerebras from user input.

    Accepts a list/tuple of provider names in any case, drops unknowns and
    duplicates, and appends any missing providers in canonical order so the
    result is always a full 3-element fallback chain. Bad input -> default.
    """
    valid = ["groq", "cerebras", "openai"]
    out = []
    try:
        for p in (order or []):
            p = str(p).strip().lower()
            if p in valid and p not in out:
                out.append(p)
    except Exception:
        return list(_DEFAULT_PROVIDER_ORDER)
    for p in _DEFAULT_PROVIDER_ORDER:
        if p not in out:
            out.append(p)
    return out


# The state of ONE clean-up call. It used to live on the styler itself
# (``_last_raw``, ``_max_out_tokens``, ``_deadline_at``), and the styler is
# shared: Try again, Redo and the background resend call it while a dictation
# may be in the middle of its own call, and a dictation started after another
# was cancelled leaves the first still running. Whichever call began last
# overwrote the others' transcript, budget and clock. Now ``style()`` makes
# one of these per call and the provider bodies read it for the thread they
# run on (a call's whole chain runs on one thread), falling back to the
# attributes on ``self`` only when a provider method is called directly.
_UNSET = object()
_ACTIVE = threading.local()


class _StyleCall:
    __slots__ = ("owner", "raw", "max_tokens", "deadline_at")

    def __init__(self, owner, raw, max_tokens, deadline_at):
        self.owner = owner
        self.raw = raw
        self.max_tokens = max_tokens
        self.deadline_at = deadline_at


@contextlib.contextmanager
def _active_call(call):
    previous = getattr(_ACTIVE, "call", None)
    _ACTIVE.call = call
    try:
        yield call
    finally:
        _ACTIVE.call = previous


# The two words a provider uses for "slow down", read as words: "rate limit",
# "rate_limit_exceeded", "request rates". Not "generate", "migrate" or
# "separate", which an unrelated 400 can contain (Groq's JSON mode says
# "Failed to generate JSON") and which used to pause the provider for a minute.
_RATE_WORD = re.compile(r"(?<![a-z])rates?(?![a-z])", re.IGNORECASE)


def _mentions_rate(error_msg) -> bool:
    return bool(_RATE_WORD.search(str(error_msg)))


def _is_connection_failure(exc, error_msg: str) -> bool:
    """A failure of the connection itself or of the wait for an answer: the
    words the SDKs use, or (the SDK's "Request timed out." has neither word)
    the kind of error it was."""
    lower = error_msg.lower()
    return ("connection" in lower or "timeout" in lower
            or _nh.classify(exc).kind in (_nh.UNREACHABLE, _nh.SLOW))


def _pauses_provider(exc, error_msg: str, purpose: str) -> bool:
    """Does this connection failure pause the provider? One that failed does,
    whatever the request was for. A slow ANSWER (a timeout after the request
    was taken) to a Transform or a Command, thousands of characters in, says
    nothing about the next dictation, so only the clean-up's timeouts do."""
    if purpose == "styling":
        return True
    slow = "timeout" in error_msg.lower() or _nh.classify(exc).kind == _nh.SLOW
    return not slow


_PROVIDER_LABELS = {"groq": "Groq", "cerebras": "Cerebras", "openai": "OpenAI"}


def _account():
    """src/account.py, the copy the app uses (one module, so one plan in memory)."""
    try:
        from src import account
    except ImportError:
        import account
    return account


def _local_format():
    """src/local_format.py: paragraphs for a long answer from the model here."""
    try:
        import local_format
    except ImportError:  # imported as src.style_openai
        from src import local_format
    return local_format


def _local_llm():
    """src/local_llm.py: the optional language model on this computer."""
    try:
        import local_llm
    except ImportError:  # imported as src.style_openai
        from src import local_llm
    return local_llm


# The clean-up's name for the model on this computer in a failure, and in the
# provider order when it is the one to ask.
_LOCAL = "local"
_LOCAL_LABEL = "This computer"


@dataclass(frozen=True)
class ChatReply:
    """What a provider answered: the text exactly as it came (stripped), who
    said it and with which model, the token counts and why it stopped
    (``finish_reason == "length"`` means it was cut off)."""

    text: str
    provider: str
    model: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    finish_reason: object = None

    @property
    def usage(self) -> dict:
        """The counts in the shape the pipeline records (the clean-up's)."""
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "api_used": True,
            "provider": self.provider,
            "finish_reason": self.finish_reason,
        }

    @classmethod
    def from_response(cls, response, *, provider: str, model: str) -> "ChatReply":
        choice = response.choices[0]
        text = choice.message.content.strip()
        usage = response.usage
        return cls(text=text, provider=provider, model=model,
                   input_tokens=usage.prompt_tokens if usage else 0,
                   output_tokens=usage.completion_tokens if usage else 0,
                   finish_reason=choice.finish_reason)


class ChatError(RuntimeError):
    """No provider answered. ``reason`` is the most useful failure in the
    clean-up's own words (``RATE_LIMIT|...``, ``AUTH: ...``, ``CONNECTION: ...``,
    ``MODEL_UNAVAILABLE: ...``, ``TIMEOUT|...``), the string
    src/user_messages.py turns into a sentence; ``failures`` is every
    ``(provider, error)`` that was recorded on the way."""

    def __init__(self, reason: str, failures=()):
        super().__init__(reason)
        self.reason = reason
        self.failures = list(failures)


# The clean-up's system messages: Groq and Cerebras share one, OpenAI has its
# own wording. Byte-for-byte what each provider has always been sent
# (tests/test_shared_llm_path.py pins them).
_CLEANUP_SYSTEM = (
    "Clean up voice transcripts. Remove filler words (um, uh, like, yeah, you know). "
    "Preserve the speaker's exact wording. Never paraphrase or add words they didn't say. "
    "**NEVER censor profanity — keep swear words like 'fucking', 'shit', 'bloody' "
    "exactly as the speaker said them.** "
    "**NEVER abbreviate content with filler-tail phrases like 'and many more', "
    "'and so on', 'etc.', 'amongst others', 'to name a few'.** If the speaker listed "
    "items, list those items verbatim. If they trailed off, output their actual "
    "trailing fragment, not a manufactured summary. Only keep these phrases if the "
    "speaker literally said them out loud. Return only the cleaned text, no commentary."
)
_CLEANUP_SYSTEM_OPENAI = (
    "You are a voice-to-text formatter. Clean up voice transcripts "
    "by removing filler words (um, uh, like, yeah, you know) and "
    "fixing obvious stammers. Preserve the speaker's exact wording. "
    "Never paraphrase or add words they didn't say. **NEVER censor "
    "profanity — keep swear words like 'fucking', 'shit', 'bloody' "
    "exactly as the speaker said them.** "
    "**NEVER abbreviate content with filler-tail phrases like "
    "'and many more', 'and so on', 'etc.', 'amongst others', 'to "
    "name a few'.** If the speaker listed items, list those items "
    "verbatim. If they trailed off, output their actual trailing "
    "fragment, not a manufactured summary. Only keep these phrases "
    "if the speaker literally said them out loud. "
    "Output ONLY the final cleaned text. No meta-commentary."
)
_CLEANUP_TEMPERATURE = 0.1
# The model on this computer (src/local_llm.py) takes its likeliest word every
# time. At 0.1 the same dictation came back differently depending on what had
# been tidied before it (a list on one line, then on three); at 0 it was the
# same text in every order tried, and no worse.
_LOCAL_CLEANUP_TEMPERATURE = 0.0
# The model on this computer reads the same prompt as the providers, but it is
# small (src/local_llm.py: Gemma 4 E4B, 4-bit), and among ~5,600 tokens of
# rules it often missed three: a self-correction kept whole ("Tuesday, no,
# sorry, Wednesday"), pause fillers left in, and a long sentence with no full
# stop. Measured on Windows on 25 Nov with made-up dictations, this reminder,
# placed just before the transcript (_for_local), made it drop the wrong half
# of a correction and the marker, keep "actually" meaning really and a
# clarifying "I mean", and leave lists and emails as they were; the corpus
# (scripts/auto_test_corpus.py, 107 cases) passed as often as without it.
# Before the transcript it is part of what the model reads ahead of the first
# dictation (_local_primer), so it costs nothing per dictation. Providers
# follow the prompt as it is and are not given it.
_LOCAL_REMINDER = (
    "\n\nBefore you answer, check the three rules most often missed:\n"
    "1. SELF-CORRECTION: only the final version survives. When the speaker replaces something "
    "they just said (marked by no / sorry / wait / no wait / actually no / I meant / scratch that), "
    "drop the wrong version and the marker and continue naturally. \"Can we meet on Tuesday, no, "
    "sorry, Wednesday at three?\" -> \"Can we meet on Wednesday at three?\" \"Send it on Friday. "
    "Actually, no, make it Monday.\" -> \"Send it on Monday.\" Not a correction, keep every word: "
    "a clarifying \"I mean\" that adds detail, \"actually\" meaning really (\"I actually liked it\" "
    "stays), and an apology (\"Sorry for the late reply\").\n"
    "2. FILLER: remove um, uh, erm, you know, basically, literally and filler like; drop a leading "
    "\"Yeah,\" / \"Right,\" / \"OK,\" / \"So yeah,\". \"So\" that starts a real sentence stays "
    "(\"So development can start on Monday\" stays as it is).\n"
    "3. Every sentence ends with a full stop, question mark or exclamation mark.")


# ── The clean-up said something else (the dictation audit, December 2026) ──
# The only check on a model's clean-up counted words (_guard_truncation), so an
# answer of the right length got through whatever it said: a dictated question
# pasted as the model's answer to it, a request ("write me a haiku") as what
# was requested, a refusal as the text, a sentence added to the end, and a
# whole dropped sentence whenever more than half the words survived (AUDIT A3).
# cleanup_rewrite_reason compares the answer with the words heard, in order;
# a reason means the words as said are pasted instead, as for truncation.

_GUARD_WORD_RE = re.compile(r"[^\W\d_]+")
# Spellings a tidy-up may change without changing a word.
_GUARD_SAME = {"okay": "ok", "control": "ctrl", "command": "cmd", "alright": "allright"}
# Words too common to say anything on their own (and tokens of one or two
# letters, which are never counted as new: "21st", "3pm", "Ctrl+S").
_GUARD_STOP = frozenset("""
a an the and or but so to of in on at for with from by as into about than then
is are was were be been being am do does did done have has had will would can
could should shall may might must not no yes i you he she it we they me him her
us them my your his its our their this that these those there here what which
who when where why how if just also very really too all any some each every
""".split())
# Hesitations a tidy-up takes out.
_GUARD_FILLERS = frozenset("um uh erm er ah eh hmm mm mhm like yeah basically literally "
                           "anyway right okay ok so well".split())
# Words of a change of mind: a stretch with one of these in it may go.
_GUARD_CHANGE_OF_MIND = frozenset("no nope sorry actually wait scratch mean meant instead rather "
                                  "correction oops start over redo nevermind never forget ignore "
                                  "delete cancel".split())
# A question opens with one of these, when Whisper left out its "?".
_GUARD_QUESTION_OPENERS = frozenset("is are was were am do does did can could would should will "
                                    "shall may might have has had what when where why who whose "
                                    "which how isnt arent wasnt dont doesnt didnt cant couldnt "
                                    "wouldnt shouldnt wont".split())
# Most of the answer new: this share of its words, and at least this many.
_GUARD_NEW_SHARE = 0.4
_GUARD_NEW_MIN = 5
# New words in one place: a sentence the model added.
_GUARD_ADDED_RUN = 6
# A stretch of what was said missing from the answer: this many words, this
# many of them not common words, and no change of mind among them.
_GUARD_DROPPED_RUN = 10
_GUARD_DROPPED_CONTENT = 6
# Longer than this (on either side) and only the share of new words is
# checked: the alignment is quick, but a pathological take must not hold up a
# paste. About 40 minutes of speech.
_GUARD_ALIGN_MAX = 6000


def _guard_tokens(text) -> list:
    """Lower-case words of letters (digits and symbols left out: a tidy-up
    writes numbers as figures), apostrophes dropped ("don't" -> "dont")."""
    if not isinstance(text, str):
        return []
    cleaned = text.lower().replace("'", "").replace("’", "")
    return [_GUARD_SAME.get(t, t) for t in _GUARD_WORD_RE.findall(cleaned)]


def _guard_is_question(raw: str, raw_tokens: list) -> bool:
    if "?" in raw:
        return True
    if re.search(r"[.!]", raw):
        return False            # punctuated, and no question mark
    for t in raw_tokens:
        if t in _GUARD_FILLERS:
            continue
        return t in _GUARD_QUESTION_OPENERS
    return False


def cleanup_rewrite_reason(styled, raw) -> str:
    """Why the clean-up ``styled`` is not a clean-up of ``raw`` (the words as
    heard), or "" when it is. In counts only, never words: it goes in app.log.

    * most of the answer is words that were never said;
    * a run of them in one place (a sentence the model added);
    * a question came back as no question, with a word in it not said;
    * a stretch of what was said, with no change of mind in it, is missing.

    A word counts as said when it is in ``raw``, or two or three neighbours
    in ``raw`` written as one ("power toys" -> PowerToys), or has one or two
    letters. Never raises: anything unexpected says "" (the answer stands)."""
    try:
        if not isinstance(styled, str) or not isinstance(raw, str):
            return ""
        out = _guard_tokens(styled)
        said = _guard_tokens(raw)
        if not out or not said:
            return ""
        said_set = set(said)
        joined = {said[i] + said[i + 1] for i in range(len(said) - 1)}
        joined |= {said[i] + said[i + 1] + said[i + 2] for i in range(len(said) - 2)}

        def is_new(t):
            return len(t) > 2 and t not in said_set and t not in joined

        new = [t for t in out if is_new(t)]
        if len(out) >= 6 and len(new) >= _GUARD_NEW_MIN and len(new) >= _GUARD_NEW_SHARE * len(out):
            return f"{len(new)} of its {len(out)} words were not said"
        if (_guard_is_question(raw, said) and "?" not in styled and len(out) >= 3 and new):
            return f"a question came back answered ({len(new)} new words, no question mark)"
        if len(said) > _GUARD_ALIGN_MAX or len(out) > _GUARD_ALIGN_MAX:
            return ""
        import difflib
        blocks = difflib.SequenceMatcher(None, said, out, autojunk=False).get_matching_blocks()
        i = j = 0
        for block in blocks:
            added = [t for t in out[j:block.b] if is_new(t)]
            if len(added) >= _GUARD_ADDED_RUN:
                return f"{len(added)} words were added that were not said"
            gone = said[i:block.a]
            content = [t for t in gone if t not in _GUARD_STOP and t not in _GUARD_FILLERS]
            if (len(gone) >= _GUARD_DROPPED_RUN and len(content) >= _GUARD_DROPPED_CONTENT
                    and not any(t in _GUARD_CHANGE_OF_MIND for t in gone)):
                return f"{len(gone)} words in a row were dropped"
            i, j = block.a + block.size, block.b + block.size
        return ""
    except Exception:
        return ""


# The words a stutter catches on, which _basic_clean says once ("I I think",
# "the the report"). Not "had" or "that", which English doubles on purpose
# ("I had had enough", "I think that that is right"), and no word with a
# meaning of its own: a word like that said twice was meant ("bye bye",
# "very very", "dash dash save dev", "testing testing").
_STUTTER_WORDS = frozenset("""
i me we you he she it they them us my our your his her its their
the a an this these those
to of in on at for with from by as into
and but or if
is are was were be am do does did can could will would should have has
""".split())


class OpenAIStyler:
    """Styles transcripts via a configurable provider fallback chain.

    Default order _DEFAULT_PROVIDER_ORDER (Groq, OpenAI, Cerebras, the same
    list the Settings screen starts from); the user can reorder it (see
    ``provider_order``). Each provider call has a 30 s timeout so a wedged
    provider fails over instead of hanging the dictation.
    """

    def __init__(self, api_key: str = "", model: str = OPENAI_STYLE_MODEL,
                 max_tokens: int = 1024, prompt_style: str = "normal",
                 groq_api_key: str = "", cerebras_api_key: str = "",
                 provider_order=None):
        self.api_key = api_key
        # Default styling model: gpt-6-luna (OPENAI_STYLE_MODEL above), since
        # gpt-4.1-mini is retired on 14 January 2027. The choice of
        # gpt-4.1-mini came from this benchmark against a real failing case
        # (May 2026):
        #   gpt-4o-mini     2507ms, occasionally censored "fucking"  # doc-drift-ok (benchmark comparison)
        #   gpt-4.1-mini    1608ms, reliably preserved "fucking"   <-- winner
        #   gpt-4.1-nano     628ms, censored profanity (skipped)
        #   gpt-4.1         1021ms, ~4× the cost of mini for marginal gain
        #   gpt-5 family    4-16s, returned empty outputs (reasoning-tuned,
        #                   not suited for low-latency formatting)
        # gpt-4.1-mini is ~35% faster and ~2.5× the input cost of 4o-mini,  # doc-drift-ok (benchmark comparison)
        # which works out to fractions of a cent per dictation.
        # Power users can flip the choice without a release via
        # OPENAI_STYLE_MODEL env var (gpt-4o, etc). A pinned model OpenAI no
        # longer serves moves to the default by itself (_openai_model_gone),
        # so a pin set years ago cannot leave the backup dead.
        import os as _os
        env_override = _os.getenv("OPENAI_STYLE_MODEL", "").strip()
        if env_override:
            self.model = env_override
        else:
            self.model = model
        self._openai_models = tuple(dict.fromkeys(m for m in (self.model, model) if m))
        self._openai_skip_until = 0.0
        self.max_tokens = max_tokens
        self.prompt_style = prompt_style
        self.groq_api_key = groq_api_key
        self.cerebras_api_key = cerebras_api_key
        # User-configurable fallback order (Settings → Provider order).
        self._provider_order = _normalize_provider_order(provider_order)
        # 30 s timeout + no SDK-level retries so a hung provider fails over
        # to the next in the order fast (see _STYLE_TIMEOUT_S).
        self.client = (
            OpenAI(api_key=api_key, timeout=_STYLE_TIMEOUT_S, max_retries=0,
                   **_link.client_kwargs(_openai_mod))
            if api_key else None
        )
        self._groq_client = None
        self._use_groq = False
        self._cerebras_client = None
        self._use_cerebras = False
        # Monotonic-clock deadlines: until these timestamps, skip the
        # respective provider entirely and try the next one. Set when a
        # provider returns a 429 so we honour its retry-after hint instead
        # of wasting a round-trip on every recording.
        self._groq_skip_until = 0.0
        self._cerebras_skip_until = 0.0

        # Priority 1: Cerebras (fastest in the world for these models;
        # ~hundreds-of-ms first-token). OpenAI-compatible API.
        #
        # Model: gpt-oss-120b. We previously defaulted to
        # qwen-3-235b-a22b-instruct-2507, but Cerebras RETIRED that model
        # (it 404'd live mid-day on 2026-05-27 — "Model ... does not exist
        # or you do not have access to it" — after having worked an hour
        # earlier). When that happened, Groq-rate-limited dictations had no
        # working styler and silently fell through to raw basic_clean. The
        # key now exposes gpt-oss-120b (verified: strong instruction-follower,
        # cleans transcripts correctly) and zai-glm-4.7 (non-standard response
        # shape — skipped). Cerebras rotates models, so power users / a quick
        # hotfix can override via the CEREBRAS_MODEL env var without a release.
        if cerebras_api_key:
            try:
                self._cerebras_client = OpenAI(
                    api_key=cerebras_api_key,
                    base_url="https://api.cerebras.ai/v1",
                    timeout=_STYLE_TIMEOUT_S,
                    max_retries=0,
                    **_link.client_kwargs(_openai_mod),
                )
                self._use_cerebras = True
                import os as _os
                self._cerebras_model = _os.getenv("CEREBRAS_MODEL", "").strip() or "gpt-oss-120b"
                print(f"Styling primary: Cerebras {self._cerebras_model}")
            except Exception as e:
                print(f"Cerebras init failed ({e}), skipping")

        # Priority 2: Groq for styling if available
        if groq_api_key and _groq_mod:
            self._groq_client = _groq_mod.Groq(
                api_key=groq_api_key, timeout=_STYLE_TIMEOUT_S, max_retries=0,
                **_link.client_kwargs(_groq_mod)
            )
            self._use_groq = True
            # llama-3.3-70b-versatile was retired from this account's Groq
            # catalogue: app.log carried 433 `model_not_found` 404s for it, and
            # a live models.list() on 2026-09-09 returned no Llama chat model at
            # all. Groq now serves the gpt-oss family, which is the same model
            # Cerebras uses here - so both fast providers speak the same
            # dialect and the prompt behaves consistently across them.
            # Overridable without a release, mirroring OPENAI_STYLE_MODEL.
            self._groq_models = self._groq_model_chain()
            self._groq_model = self._groq_models[0]
            print(f"Styling fallback: Groq {self._groq_model}")
        elif not self._use_cerebras:
            print(f"Styling: OpenAI {model}")

        # Load prompt template
        self.prompt_template = self._load_prompt_template()
        # The model on this computer, when there is one, reads the long
        # prompt ahead of the first dictation (src/local_llm.py warm).
        try:
            _local_llm().set_primer(self._local_primer)
        except Exception:
            pass

    def _load_prompt_template(self) -> str:
        """Load the prompt template based on style setting"""
        prompt_path = Path(__file__).parent.parent / "prompts" / f"{self.prompt_style}.txt"

        if not prompt_path.exists():
            print(f"Prompt file not found: {prompt_path}, using default")
            return self._get_default_prompt()

        # UTF-8 explicitly: the prompts are UTF-8 (em-dashes, arrows, "≥",
        # "…", "€"). Without it Windows decodes them as cp1252, so the model
        # was sent "â€”" for every em-dash while a Mac sent the real text.
        with open(prompt_path, 'r', encoding='utf-8') as f:
            return f.read()

    def _get_default_prompt(self) -> str:
        """Default prompt if file not found"""
        return """You are a voice-to-text assistant. Clean up this speech transcript and rewrite it as clear, structured text. Remove filler words (um, uh, like, you know), fix backtracking, preserve all ideas and technical details. Output ONLY the cleaned text, nothing else.

Transcript: {transcript}"""

    # Phrases that signal the speaker corrected themselves mid-utterance.
    # If any of these appear in the transcript we MUST run the LLM — the
    # regex-only _basic_clean has no way to drop the abandoned phrase, so
    # bypassing the LLM here would leave both versions in the output
    # ("Tuesday, sorry I mean Monday" -> "Tuesday, sorry I mean Monday").
    # Matched case-insensitively against the whole transcript.
    # Better to over-trigger (extra LLM call) than under-trigger (silently
    # wrong output) — that's the trade-off these patterns make.
    _CORRECTION_MARKERS = (
        r"\bsorry,?\s+i\s+mean\b",          # "sorry I mean"
        r"\bi\s+meant\b",                   # "I meant X"
        r"\bno\s+wait\b",                   # "no wait"
        r"\bno,\s+wait\b",                  # "no, wait"
        r"\bhmm\s+no\b",                    # "hmm no"
        r"\bno\s+actually\b",               # "no actually"
        r",\s*sorry,\s+",                   # ", sorry, Y"  (sorry mid-sentence as correction)
        r",\s*no\s+\w+",                    # ", no <word>" — "Tuesday, no Monday" / "three, no four"
        r",\s*actually\b",                  # ", actually Y" — soft correction marker
        r"\blet\s+me\s+start\s+over\b",
        r"\bwhat\s+i\s+(?:'m\s+)?(?:meant\s+to\s+say|trying\s+to\s+say|wanted\s+to\s+say)\b",
        r"\bscratch\s+that\b",
        # Em-dash followed by a short replacement — pattern of "X — Y instead"
        r"—\s+\w+\s+(?:at|on|by|in)\s+\w+\s+(?:would|works|sounds)\s+(?:be\s+)?better\b",
    )

    def _is_simple(self, transcript: str) -> bool:
        """Short / already-clean transcript — skip API, just regex-clean.

        Returns False (i.e. forces the LLM path) when:
          - the transcript is longer than 10 words, OR
          - it contains self-correction markers the regex cleaner can't handle.
        """
        # Self-correction overrides length: even a 4-word transcript like
        # "Tuesday no Monday" needs the LLM to drop "Tuesday".
        lower = transcript.lower()
        for pat in self._CORRECTION_MARKERS:
            if re.search(pat, lower):
                return False

        words = transcript.split()
        if len(words) <= 5:
            return True
        # Hard fillers only — meaning-bearing words like "like" / "basically"
        # are too context-sensitive for regex and must go to the LLM.
        hard_fillers = {'um', 'uh', 'erm', 'ah', 'er'}
        filler_count = sum(1 for w in words if w.lower().strip('.,!?') in hard_fillers)
        return len(words) <= 10 and filler_count / len(words) < 0.15

    # ── Short takes that skip the model ────────────────────────────────────
    # A take of ten words or fewer is not sent to the model, so nothing gives
    # it punctuation: when speech to text wrote it in lower case with none,
    # that is how it was pasted. _sentence_case_short_take gives such a take
    # its capitals and, where the first words say what it is, a final mark.
    # It acts only on plain lower-case English words with no punctuation at
    # all, and never on what may be a command or code.
    _SHORT_MIN_WORDS = 3
    _SHORT_MAX_WORDS = 10
    _SHORT_WORD_RE = re.compile(r"[a-z]+(?:-[a-z]+)*(?:['’](?:s|t|m|re|ve|ll|d))?")
    # First words of a command line or of code: such a take is pasted as heard.
    # (with _SMALL_OPENERS, further down).
    _SHORT_NEVER = frozenset(
        "pip3 python python3 node docker make cargo go java gcc clang cmake terraform ansible "
        "helm systemctl chmod chown echo export source nano code tmux conda poetry uv bun deno "
        "gh aws gcloud az psql mysql redis rm cp mv mkdir cat scp open run select insert update "
        "delete drop import from def class return const let var function print for while".split())
    _SHORT_PROPER = {w: w.capitalize() for w in (
        "monday tuesday wednesday thursday friday saturday sunday january february april "
        "june july september october november december").split()}
    _SHORT_WH = frozenset("what when where why who whose which how".split())
    _SHORT_WH_VERBS = frozenset(
        "is are was were am do does did can could would should will shall has have had "
        "about".split())
    _SHORT_WH_PAIRS = frozenset({("what", "time"), ("how", "many"), ("how", "much"),
                                 ("how", "long"), ("how", "often"), ("how", "far"), ("how", "old")})
    _SHORT_PRONOUNS = frozenset("i you we they he she it".split())
    # A verb before its subject is a question; which subjects each verb takes
    # that way ("do the dishes" and "have the report ready" are orders).
    _SHORT_SUBJECTS_3 = frozenset("he she it this that there the my your our their anyone "
                                  "everyone someone".split())
    _SHORT_SUBJECTS_ANY = _SHORT_SUBJECTS_3 | frozenset("i you we they these those".split())
    _SHORT_INVERSIONS = {
        **dict.fromkeys(("is", "was", "does", "has", "isn't", "wasn't", "doesn't"),
                        _SHORT_SUBJECTS_3),
        **dict.fromkeys(("are", "were", "aren't"),
                        frozenset("you we they there the these those".split())),
        **dict.fromkeys(("do", "have", "don't"), frozenset("you we they i".split())),
        **dict.fromkeys(("did", "can", "could", "would", "should", "will", "shall", "must",
                         "didn't", "can't", "couldn't", "wouldn't", "shouldn't", "won't"),
                        _SHORT_SUBJECTS_ANY),
        "am": frozenset({"i"}), "may": frozenset({"i", "we"}),
    }
    # Words a sentence does not end on (the take was cut), and endings that
    # may make it a question ("you got the tickets right").
    _SHORT_OPEN_ENDS = frozenset(
        "and but or so because the a an to of with for in on at by from that if my your our "
        "their is are was were right yeah yes no eh huh okay ok".split())

    def _sentence_case_short_take(self, text: str) -> str:
        """``text`` with a first capital, "I", days and months, and a final
        "?" or "." when it is plainly a question or a statement. Only a take
        of 3 to 10 plain lower-case English words with no punctuation at
        all; otherwise ``text`` exactly as it came."""
        try:
            return self._sentence_cased(text)
        except Exception:
            return text

    def _sentence_cased(self, text: str) -> str:
        words = (text or "").split()
        if not (self._SHORT_MIN_WORDS <= len(words) <= self._SHORT_MAX_WORDS):
            return text
        if text != " ".join(words) or _dictation_language() != "en":
            return text
        if not all(self._SHORT_WORD_RE.fullmatch(w) for w in words):
            return text
        plain = [w.replace("’", "'") for w in words]
        if (plain[0] in self._SHORT_NEVER or plain[0] in self._SMALL_OPENERS
                or self._small_vocabulary() & set(words)):
            return text
        first, second, last = plain[0], plain[1], plain[-1]
        wh = first.split("'")[0] in self._SHORT_WH
        if wh:
            question = (first.endswith("'s") or second in self._SHORT_WH_VERBS
                        or (first, second) in self._SHORT_WH_PAIRS
                        or (first == "who" and second not in self._SHORT_PRONOUNS))
        else:
            question = second in self._SHORT_INVERSIONS.get(first, ())
        opens_like_one = wh or first in self._SHORT_INVERSIONS
        out = []
        for w, p in zip(words, plain):
            if p == "i" or p.startswith("i'"):
                w = "I" + w[1:]
            out.append(self._SHORT_PROPER.get(p, w))
        out[0] = out[0][0].upper() + out[0][1:]
        mark = ""
        if last not in self._SHORT_OPEN_ENDS:
            mark = "?" if question else ("" if opens_like_one else ".")
        return " ".join(out) + mark

    def style(self, transcript: str, app_context=None):
        """Convert raw transcript to styled text. Returns (styled_text, usage_dict).

        ``app_context`` is the app this dictation is for (a
        src/text_context.AppContext, or None), captured when the hotkey went
        down. Nothing in the clean-up reads it: the Style section
        (src/style_layer.py) uses the same app after the clean-up, as code, so
        no word about styles is ever added to what the model is asked.

        Everything that belongs to THIS call (the transcript, the output
        budget, the deadline) lives in a ``_StyleCall`` for the duration of the
        call, not on ``self``: the styler is shared, and a second call (Try
        again, Redo, or a dictation started after the first was cancelled)
        used to overwrite the first one's while it was still running.
        """
        if self._is_simple(transcript):
            cleaned = self._sentence_case_short_take(self._basic_clean(transcript))
            return cleaned, {"input_tokens": 0, "output_tokens": 0, "api_used": False}

        start_time = time.time()

        # NOTE: Custom vocabulary is deliberately NOT passed to the styler.
        # Whisper consumes the vocab list via its `prompt=` parameter to bias
        # transcription spelling, and `apply_vocab_corrections` does a fuzzy
        # post-pass on the transcript. Adding the vocab to the LLM's system
        # prompt on top of that caused the styler to inject vocab words into
        # clean transcripts ("cost of the project" -> "COBie of the project"),
        # especially when combined with Whisper prompt echoes on silence.
        # The styler should only see the transcript text, not the vocab list.

        # The spelling setting, or the language rule when the user dictates in
        # another language (see _dialect_instruction).
        dialect_instruction = _dialect_instruction({})
        try:
            from transcribe_whisper import load_settings
            dialect_instruction = _dialect_instruction(load_settings())
        except Exception:
            pass

        if _dictation_language() == "en" and _looks_unpunctuated(transcript):
            dialect_instruction = f"{dialect_instruction}\n\n{_UNPUNCTUATED_NOTE}"

        # Build prompt from the template — transcript goes into the user message.
        prompt = self.prompt_template.format(
            transcript=transcript,
            dialect_instruction=dialect_instruction,
        )

        # Size the output token budget against the input length so long
        # dictations don't get truncated mid-sentence. Cleaning typically
        # shrinks input by 10-30% but list/bullet conversions can add a few
        # characters per item, so allow ~3 output tokens per input word.
        # Floor 2048 (was 1024): reasoning-capable models (e.g. Cerebras
        # gpt-oss-120b) spend some output tokens on a reasoning pass BEFORE
        # the cleaned text. Even with reasoning_effort=low that's ~70-150
        # tokens of overhead; the higher floor guarantees the actual text
        # always has room. Ceiling 8192 (~6000 words / ~30 min of speech).
        word_count = max(1, len(transcript.split()))

        # Arm the overall styling budget. Every provider attempt below is
        # bounded by whatever is LEFT on this clock, so the whole step can't
        # outrun it no matter how the fallback chain goes. When it runs out we
        # stop trying and paste the raw transcript — which is the behaviour
        # that was promised but never actually fired (see _STYLE_DEADLINE_*).
        call = _StyleCall(
            owner=self,
            raw=transcript,
            max_tokens=max(2048, min(8192, word_count * 3)),
            deadline_at=time.monotonic() + (
                _local_style_deadline_for(word_count) if self._local_cleanup()
                else _style_deadline_for(word_count)),
        )

        # Three-tier fallback chain. Each provider has its own skip-until
        # deadline that pauses further attempts on that provider after a 429.
        #
        # Order rationale: Groq (free 100K TPD) is tried first so the
        # daily free quota gets used up before any paid Cerebras tokens
        # are spent. Once Groq's TPD is exhausted (or it errors), Cerebras
        # gpt-oss-120b takes over — fast and smart on the paid tier.
        # OpenAI gpt-6-luna sits as a last-resort fallback for the rare
        # case both fast providers are unavailable.
        #
        # v3.14.19: track failures across providers so that when EVERYTHING
        # falls through to basic_clean, we surface the most actionable
        # reason (rate-limit > auth > connection > other). Previously when
        # Groq was rate-limited and the user had no Cerebras or OpenAI key,
        # ``_style_openai`` would crash on ``self.client.chat`` (NoneType)
        # and that meaningless ``AttributeError`` became the fallback reason
        # — so the toast just said "Pasted raw. See the log for details."
        # The fix is to (a) skip OpenAI when ``self.client is None``,
        # (b) synthesise a RATE_LIMIT-style reason for providers in
        # active cooldown so the toast can still explain WHY, and
        # (c) pick the most informative failure to propagate.

        failures: list[tuple[str, str]] = []  # (provider, error_str)
        # (provider, kind) of the failures that were this network's doing
        # (a block, or no connection) or a refused key. If another provider then answers, the
        # fact goes in the usage for the pipeline to say after the paste.
        net_failed: list[tuple[str, str]] = []

        def _failed(name, label, e, started):
            self._log_provider_failure(label, e)
            failures.append((label, str(e)))
            kind = self._note_net_failure(name, e, started).kind
            if kind in _nh.TAKEN_OVER_KINDS:
                net_failed.append((name, kind))

        # Try each configured provider in the user's chosen order. Each entry
        # knows how to (a) check it's usable, (b) report a cooldown reason, and
        # (c) run the actual cleanup. First success returns; otherwise we fall
        # through to basic_clean with the most informative failure reason.
        def _try_groq():
            if not self._use_groq:
                return None
            cooling = self._cooldown_failure("groq")
            if cooling is not None:
                failures.append(("Groq", cooling))
                return None
            started = time.monotonic()
            try:
                _styled, _usage = self._style_groq(prompt, start_time)
                return self._guard_truncation(_styled, _usage, transcript)
            except Exception as e:
                _failed("groq", "Groq", e, started)
                return None

        def _try_cerebras():
            if not self._use_cerebras:
                return None
            cooling = self._cooldown_failure("cerebras")
            if cooling is not None:
                failures.append(("Cerebras", cooling))
                return None
            started = time.monotonic()
            try:
                _styled, _usage = self._style_cerebras(prompt, start_time)
                return self._guard_truncation(_styled, _usage, transcript)
            except Exception as e:
                _failed("cerebras", "Cerebras", e, started)
                return None

        def _try_openai():
            # Skip entirely if no client is configured so we don't crash on a
            # NoneType call and lose the real failure reason.
            if self.client is None:
                return None
            cooling = self._cooldown_failure("openai")
            if cooling is not None:
                failures.append(("OpenAI", cooling))
                return None
            started = time.monotonic()
            try:
                _styled, _usage = self._style_openai(prompt, transcript, start_time)
                return self._guard_truncation(_styled, _usage, transcript)
            except Exception as e:
                _failed("openai", "OpenAI", e, started)
                return None

        def _try_local():
            # The model on this computer (src/local_llm.py). It stops itself
            # at the deadline; a failure is recorded like a provider's, and
            # no provider is then asked in its place.
            try:
                _styled, _usage = self._style_local(prompt, start_time)
                return self._guard_truncation(_styled, _usage, transcript)
            except Exception as e:
                self._log_provider_failure(_LOCAL_LABEL, e)
                failures.append((_LOCAL_LABEL, self._local_failure_reason(e)))
                return None

        _dispatch = {"groq": _try_groq, "cerebras": _try_cerebras, "openai": _try_openai,
                     _LOCAL: _try_local}
        # On this computer when the model is here and there is no key, or the
        # person chose it over their key: then it alone is asked.
        _order = [_LOCAL] if self._local_cleanup() else self._provider_order
        with _active_call(call):
            for _name in _order:
                _fn = _dispatch.get(_name)
                if _fn is None:
                    continue
                # Aggregate budget guard: never START another provider once the
                # clock is spent. Without this the chain grinds on provider after
                # provider (30s each) and the user waits instead of getting text.
                if self._budget_left(call.deadline_at) < _STYLE_MIN_ATTEMPT_S:
                    failures.append((
                        "deadline",
                        f"TIMEOUT|styling budget exhausted after "
                        f"{(_local_style_deadline_for(word_count) if self._local_cleanup() else _style_deadline_for(word_count)):.0f}s - pasted raw",
                    ))
                    break
                _result = _fn()
                if _result is not None:
                    _styled, _usage = _result
                    if net_failed:
                        _usage = dict(_usage or {})
                        _usage["failovers"] = [
                            _nh.failover_dict(p, _name, k, _nh.STAGE_CLEANUP)
                            for p, k in net_failed]
                    # Restore a dictated sign-off the model deleted BEFORE the
                    # layout pass, so the restored block gets laid out like any
                    # other. Losing the user's words beats misplacing them.
                    _styled = self._restore_dropped_signoff(_styled, transcript)
                    # Deterministic email layout so the greeting/sign-off sit on
                    # their own lines regardless of which provider produced the
                    # text (previously left to the LLM -> inconsistent Mac vs PC).
                    return self._format_email_layout(_styled, transcript), _usage

        # ── All providers exhausted ─────────────────────────────────
        # Pick the most informative reason and fall back to basic_clean.
        best = self._pick_best_failure_reason(failures)
        return self._format_email_layout(self._basic_clean(transcript), transcript), {
            "input_tokens": 0, "output_tokens": 0,
            "api_used": False, "provider": "basic_clean",
            "fallback_reason": best,
        }

    def _current_call(self) -> "_StyleCall":
        """The state of the clean-up call running on this thread, or, when
        none is (a provider method called directly, as the tests do), what
        was set on ``self`` by hand."""
        call = getattr(_ACTIVE, "call", None)
        if call is not None and call.owner is self:
            return call
        return _StyleCall(
            owner=self,
            raw=getattr(self, "_last_raw", ""),
            max_tokens=getattr(self, "_max_out_tokens", 4096),
            deadline_at=getattr(self, "_deadline_at", None),
        )

    def _budget_left(self, deadline_at=_UNSET) -> float:
        """Seconds left on the overall styling budget.

        ``deadline_at`` is the call's own deadline (a ``time.monotonic()``
        instant, or None for "none armed"); left out, it is the one set on
        ``self``. Returns the per-provider cap when no budget is armed (e.g. a
        provider method called directly in a test), so the absence of a
        deadline never accidentally starves a call.
        """
        if deadline_at is _UNSET:
            deadline_at = getattr(self, "_deadline_at", None)
        if deadline_at is None:
            return float(_STYLE_TIMEOUT_S)
        return max(0.0, deadline_at - time.monotonic())

    def _attempt_timeout(self, deadline_at=_UNSET) -> float:
        """Timeout for the next provider call: the per-provider cap, clamped to
        whatever remains of the overall budget so one call can't overrun it."""
        return max(0.1, min(_STYLE_TIMEOUT_S, self._budget_left(deadline_at)))

    def _request_timeout(self, name: str, deadline_at=_UNSET):
        """``_attempt_timeout`` for a request to provider ``name``, with a short
        connect allowance when another provider is next in the order
        (net_health.request_timeout). With none next, the connect may take as
        long as the answer: a plain number, exactly as before."""
        return _nh.request_timeout(self._attempt_timeout(deadline_at),
                                   fallback=self._has_later_provider(name))

    def _has_later_provider(self, name: str) -> bool:
        """Is there a provider after ``name`` in the user's order that is set
        up and not paused, to take the request if this one fails?"""
        order = list(getattr(self, "_provider_order", None) or [])
        if name not in order:
            return False
        return any(self._can_take_over(later) for later in order[order.index(name) + 1:])

    def _can_take_over(self, name: str) -> bool:
        if not self._provider_ready(name):
            return False
        if name == "openai":
            return True
        try:
            return self._cooldown_failure(name) is None
        except Exception:       # a styler built without its cooldown fields
            return True

    def _next_provider(self, name: str):
        """The provider that will be asked after ``name`` fails, by name, or None."""
        order = list(getattr(self, "_provider_order", None) or [])
        if name not in order:
            return None
        for later in order[order.index(name) + 1:]:
            if self._can_take_over(later):
                return later
        return None

    # ── Pauses that grow, and what a failure says in app.log ─────────────────

    def _streak(self, name: str):
        """The count of ``name``'s failures in a row (net_health.FailureStreak),
        made on first use so a styler built without ``__init__`` has one."""
        streaks = self.__dict__.setdefault("_streaks", {})
        return streaks.setdefault(name, _nh.FailureStreak())

    def _pause_after_connection_failure(self, name: str) -> float:
        """Pause provider ``name`` (groq or cerebras) for longer each time its
        connection fails in a row; returns the seconds."""
        now = time.monotonic()
        failures = self._streak(name).failed(now)
        pause = _nh.escalated(_CONNECTION_COOLDOWN_BASE_S, failures)
        setattr(self, f"_{name}_skip_until", now + pause)
        return pause

    def _note_answered(self, name: str) -> None:
        """Provider ``name`` answered: its failures in a row are over."""
        try:
            was = self._streak(name).succeeded()
            if was:
                _log_line(f"[net] cleanup {name} answered again after {was} failed "
                          f"{'try' if was == 1 else 'tries'} in a row")
        except Exception:       # noqa: BLE001 - bookkeeping must not fail a request
            pass

    def _note_net_failure(self, name: str, exc: Exception, started: float,
                          purpose: str = "styling"):
        """Write the ``[net]`` line for a failed attempt on provider ``name``
        (class names and numbers only: no key, no text) and return the
        failure's net_health.Failure. Never raises."""
        failure = _nh.classify(exc)
        try:
            now = time.monotonic()
            until = getattr(self, f"_{name}_skip_until", 0.0) if name != "openai" else 0.0
            pause = until - now if until > now else None
            stage = _nh.STAGE_CLEANUP if purpose == "styling" else purpose
            _log_line(_nh.failover_line(
                stage, name, failure, now - started, pause,
                self._streak(name).count, self._next_provider(name), _nh.vpn_text()))
        except Exception:       # noqa: BLE001
            pass
        return failure

    def _guard_truncation(self, styled, usage, transcript):
        """Backstop against the model silently deleting most of the content.

        The prompt forbids truncation, but LLMs still occasionally decide a
        chunk is "meaningless" — e.g. a mic check like "testing testing one
        two three four five six seven" — and drop it, turning a 14-word
        dictation into 3 words. That's silent content loss: the user only ever
        sees the styled text. If the styled output kept less than half the
        words on a non-trivial input (>= 8 words), distrust the model and fall
        back to the lightly-cleaned raw transcript, which preserves every word.

        basic_clean is a worse *polish* but never drops content, so a rare
        false trip just yields slightly-less-tidy text — never a lost
        sentence. We deliberately set `provider` (not `fallback_reason`) so
        this does NOT raise the "styling failed" toast: nothing failed, we
        just chose to keep the user's words.
        """
        try:
            raw_words = len(transcript.split())
            out_words = len((styled or "").split())

            # Signal 1 (PRECISE): the model hit its max_tokens cap. The API
            # tells us this exactly via finish_reason == "length" — the output
            # is DEFINITELY incomplete (cut mid-sentence), regardless of how
            # many words survived. This is what the 17:42 COBie/postcode bug
            # was: Cerebras gpt-oss-120b kept 85/130 words (65%, above the
            # ratio guard below) but finish_reason was "length". Catch it.
            finish_reason = (usage or {}).get("finish_reason")
            length_truncated = finish_reason == "length"

            # Signal 2 (HEURISTIC): the model silently dropped most content
            # (e.g. judged a mic-check "meaningless"). Only for >= 8 words.
            ratio_truncated = raw_words >= 8 and out_words < raw_words * 0.5

            if length_truncated or ratio_truncated:
                why = "finish_reason=length" if length_truncated else f"kept {out_words}/{raw_words} words"
                print(
                    f"[styler] truncation-guard ({why}) — using basic_clean "
                    f"to preserve all content",
                    flush=True,
                )
                guarded = self._basic_clean(transcript)
                usage = dict(usage or {})
                usage["api_used"] = False
                usage["provider"] = "basic_clean"
                usage["truncation_guard"] = why
                return guarded, usage

            # Signal 3 (December 2026): the answer is not a clean-up of what
            # was said at all: an answer to it, something new, a sentence
            # added or one dropped (cleanup_rewrite_reason). The same way out:
            # the words as said, no message.
            rewrite = cleanup_rewrite_reason(styled, transcript)
            if rewrite:
                _log_line(f"[styler] rewrite-guard ({rewrite}) - using basic_clean "
                          f"to keep the words as said")
                guarded = self._basic_clean(transcript)
                usage = dict(usage or {})
                usage["api_used"] = False
                usage["provider"] = "basic_clean"
                usage["rewrite_guard"] = rewrite
                return guarded, usage
        except Exception as e:
            print(f"[styler] truncation-guard error (ignored): {e}", flush=True)
        return styled, usage

    @staticmethod
    def _pick_best_failure_reason(failures: list[tuple[str, str]]) -> str:
        """Pick the most actionable failure to surface to the user.

        Priority:
          1. ``RATE_LIMIT|...`` — tells the user to wait / add a fallback key
          2. ``AUTH:...`` — tells the user to check key / VPN
          3. ``CONNECTION...`` / ``timeout`` — tells the user to check network
          4. Anything else (last resort)

        When multiple providers are rate-limited, prefer the one with the
        shorter wait. The selected reason is prefixed with the provider
        name so the toast can say "Groq …" rather than just "rate limit".
        """
        if not failures:
            return "No styling providers configured. Add a key in Settings → API Keys."

        def category(err: str) -> int:
            if "RATE_LIMIT" in err:
                return 0
            if err.startswith("AUTH:"):
                return 1
            if "CONNECTION" in err or "timeout" in err.lower() or "timed out" in err.lower():
                return 2
            return 3

        # Sort failures by category, then prefer Groq over Cerebras over OpenAI
        # (the order the user is most likely to recognise as their primary).
        order = {"Groq": 0, "Cerebras": 1, "OpenAI": 2}
        failures_sorted = sorted(
            failures,
            key=lambda f: (category(f[1]), order.get(f[0], 99)),
        )
        provider, err = failures_sorted[0]

        # If it's a RATE_LIMIT, prepend the provider name to the message
        # so the toast handler can extract it. Format stays parseable:
        # "RATE_LIMIT|<limit>|<wait>|<snippet>"  — but we splice the
        # provider name into the snippet field so the toast can show it.
        if "RATE_LIMIT" in err and err.startswith("RATE_LIMIT|"):
            parts = err.split("|", 3)
            # parts[3] is the raw snippet; prefix with provider for clarity
            snippet = parts[3] if len(parts) > 3 else ""
            parts = parts[:3] + [f"{provider}: {snippet}"]
            return "|".join(parts)[:200]
        return f"{provider}: {err}"[:200]

    def _log_provider_failure(self, provider_name: str, exc: Exception, purpose: str = "styling"):
        """Common provider-failure log emitter — keeps each call site small.
        ``purpose`` names the feature the call was for ("styling" is the
        clean-up)."""
        import traceback
        from datetime import datetime
        # The class of the error, a short cut of its message and where it was
        # raised: not the whole traceback. A provider's error body can echo
        # part of the request, which is the person's words (the dictation, a
        # selection they sent to a Transform, a spoken command).
        summary = f"{type(exc).__name__}: {' '.join(str(exc).split())[:_LOGGED_ERROR_CHARS]}"
        where = ""
        try:
            frames = traceback.extract_tb(exc.__traceback__) if getattr(exc, "__traceback__", None) else []
            if frames:
                last = frames[-1]
                where = f" (at {os.path.basename(last.filename)}:{last.lineno} in {last.name})"
        except Exception:
            pass
        print(f"{provider_name} {purpose} failed ({summary}), trying next provider")
        try:
            log_file = _data_dir() / "app.log"
            with open(log_file, "a", encoding="utf-8") as f:
                ts = datetime.now().strftime("%H:%M:%S")
                f.write(f"{ts}  [{purpose}] {provider_name} FAILED: {summary}{where}\n")
        except Exception:
            pass

    @staticmethod
    def _groq_request_extras(model: str) -> dict:
        """What a Groq model is sent besides the messages. gpt-oss and Qwen
        reason before they answer, which on a formatting job costs latency
        and output tokens (a gpt-oss answer was empty without it); each is
        told how little to think. Any other model gets nothing."""
        name = str(model or "").lower()
        if "gpt-oss" in name:
            return {"reasoning_effort": "low"}
        if "qwen" in name:
            return {"reasoning_effort": "none"}
        return {}

    def _cooldown_failure(self, name: str):
        """None when provider ``name`` ("groq", "cerebras" or "openai") may be
        tried now; otherwise the failure reason to record for it. A provider that returned
        a limit, a block or "model gone" is skipped until its deadline, and
        the reason says which of those it is (a retired model is not a limit:
        "paused for an hour" and a banner about a limit nobody reached were
        wrong for it)."""
        if name == "groq":
            until, gone = self._groq_skip_until, getattr(self, "_groq_gone_until", 0.0)
            label, still = "Groq", "Groq still in cooldown from previous limit"
        elif name == "openai":
            # Only a gone model pauses OpenAI (it has no limit cooldown).
            until = getattr(self, "_openai_skip_until", 0.0)
            gone = getattr(self, "_openai_gone_until", 0.0)
            label, still = "OpenAI", "OpenAI still in cooldown"
        else:
            until, gone = self._cerebras_skip_until, getattr(self, "_cerebras_gone_until", 0.0)
            label, still = "Cerebras", "Cerebras still in cooldown"
        if time.monotonic() >= until:
            return None
        wait_s = max(0, int(until - time.monotonic()))
        if time.monotonic() < gone:
            return f"MODEL_UNAVAILABLE|cooldown|{wait_s}s|{label} clean-up model is not available"
        return f"RATE_LIMIT|cooldown|{wait_s}s|{still}"

    def _groq_model_gone(self, model: str, error_msg: str, retry, deadline):
        """Groq says ``model`` no longer exists (or this key can't reach it).

        With a next model in ``_groq_models``, move to it, remember it for the
        rest of the session and call ``retry()`` (the same request again) now.
        With none left this is the standing condition it always was: a
        cooldown, so the dead model isn't probed on every dictation (app.log
        carried 458 such probes), and a MODEL_UNAVAILABLE reason that says
        so. The message can't tell "retired" from "this key lacks access",
        which is why no replacement is built in: a backup has to be asked for
        (GROQ_STYLE_FALLBACK_MODEL).
        """
        models = list(getattr(self, "_groq_models", None) or [self._groq_model])
        at = models.index(model) if model in models else len(models)
        if at + 1 < len(models):
            nxt = models[at + 1]
            self._groq_model = nxt
            self._log_provider_failure(
                "Groq", f"model {model!r} is gone, switching to {nxt!r} ({error_msg[:100]})")
            if self._budget_left(deadline) < _STYLE_MIN_ATTEMPT_S:
                raise RuntimeError(
                    "TIMEOUT|styling budget exhausted while changing the clean-up model "
                    "- pasted raw")
            return retry()
        self._groq_skip_until = time.monotonic() + _MODEL_UNAVAILABLE_COOLDOWN_S
        self._groq_gone_until = self._groq_skip_until
        # Start from the top once the cooldown ends: access to an earlier
        # model may have come back, and the last one tried is no better.
        if model in models:
            self._groq_model = models[0]
        self._log_provider_failure(
            "Groq", f"model {model!r} unavailable - skipping for "
                    f"{int(_MODEL_UNAVAILABLE_COOLDOWN_S // 60)}m")
        raise RuntimeError(
            f"MODEL_UNAVAILABLE: Groq model {model!r} is not available to this account - {error_msg[:100]}")

    # ── One provider, one request ────────────────────────────────────────────
    # These three send ONE chat request to ONE provider and own everything
    # that is the provider's: its client, its model, how it is told to reason,
    # how a failure is read (limits, connection, auth, a retired model), and
    # the cooldown that failure starts. They know nothing about clean-up. The
    # request's own state (output budget, deadline) is passed in, never read
    # from ``self``. They return the model's text exactly as it came, stripped.

    def _chat_groq(self, system: str, user: str, *, max_tokens: int, temperature: float,
                   json_mode: bool, deadline, purpose: str = "styling") -> "ChatReply":
        _model = self._groq_model
        # gpt-oss is a REASONING model: without reasoning_effort it spends its
        # whole output budget thinking before emitting any cleaned text and
        # returns empty or truncated output (verified live - a probe against
        # openai/gpt-oss-120b with no reasoning_effort came back as ''). The
        # Cerebras path has needed the same flag since v3.14.74. What each
        # model gets is in _groq_request_extras.
        _extras = self._groq_request_extras(_model)
        request = dict(
            model=_model,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            max_tokens=max_tokens,
            temperature=temperature,
        )
        if _extras:
            request["extra_body"] = _extras
        if json_mode:
            request["response_format"] = {"type": "json_object"}
        # Bounded by whatever is LEFT of the overall budget, so this call can
        # never overrun the deadline (see _attempt_timeout), and short to
        # connect when another provider is next (see _request_timeout).
        request["timeout"] = self._request_timeout("groq", deadline)
        try:
            response = self._groq_client.chat.completions.create(**request)
        except Exception as e:
            error_msg = str(e)
            if _model_is_gone(error_msg, loose=False):
                # A retirement code can't be a rate limit or an auth block, so
                # it is read first: the looser tests below match "rate" inside
                # "migrate" and "404" inside a limit's own numbers.
                return self._groq_model_gone(
                    _model, error_msg,
                    lambda: self._chat_groq(system, user, max_tokens=max_tokens,
                                            temperature=temperature, json_mode=json_mode,
                                            deadline=deadline, purpose=purpose),
                    deadline)
            if "429" in error_msg or _mentions_rate(error_msg):
                # Pull out the info the UI needs: which limit hit ("tokens per day",
                # "requests per minute", etc.) and Groq's suggested wait time.
                # Keeping the structured prefix so the pipeline can route without
                # re-parsing the whole message. The error text also contains the
                # org ID and service tier ("... on_demand on tokens per day (TPD):"),
                # so we anchor the regex on the known Groq limit vocabulary to
                # avoid leaking those fragments into the user-facing toast.
                import re as _re
                _limit_m = _re.search(
                    r"on\s+((?:tokens|requests|audio\s+seconds)\s+per\s+(?:minute|hour|day)\s*\([A-Z]+\))\s*:",
                    error_msg,
                    _re.IGNORECASE,
                )
                _wait_m = _re.search(r"try again in ([0-9hmsd\. ]+)", error_msg, _re.IGNORECASE)
                _limit = _limit_m.group(1).strip() if _limit_m else "rate limit"
                _wait = _wait_m.group(1).strip().rstrip(".") if _wait_m else ""

                # Cache the retry deadline so subsequent recordings skip Groq
                # and go straight to OpenAI until the window expires. If Groq
                # didn't give us a parseable duration, fall back to a short
                # default so we still stop hammering it.
                _cool = 0.0
                if _wait:
                    _parts = _re.match(r"^\s*(?:(\d+)h)?(?:(\d+)m)?(?:([\d.]+)s)?\s*$", _wait)
                    if _parts and _parts.group(0).strip():
                        _cool = (int(_parts.group(1) or 0) * 3600
                                 + int(_parts.group(2) or 0) * 60
                                 + float(_parts.group(3) or 0))
                if _cool <= 0:
                    _cool = 60.0
                self._groq_skip_until = time.monotonic() + _cool

                raise RuntimeError(f"RATE_LIMIT|{_limit}|{_wait}|{error_msg[:60]}")
            elif _is_connection_failure(e, error_msg):
                # Network connectivity hiccup — set a SHORT skip so we
                # don't keep wasting round-trips while the network is
                # flaky, but recover quickly when it comes back. It doubles
                # while the connection keeps failing (a VPN that drops this
                # provider's packets), up to 5 minutes. Which failures pause:
                # see _pauses_provider.
                if _pauses_provider(e, error_msg, purpose):
                    self._pause_after_connection_failure("groq")
                raise RuntimeError(f"CONNECTION: Groq connection failed — {error_msg[:100]}")
            elif "403" in error_msg or "401" in error_msg or "access denied" in error_msg.lower() or "permission" in error_msg.lower() or "unauthorized" in error_msg.lower():
                # Auth / network-policy block (most often a VPN exit-IP that
                # Groq blocks, sometimes a corporate firewall, occasionally a
                # revoked key). None of these clear up in a few seconds, so
                # skip Groq for the whole session — every retry was costing
                # ~1-2 s round-trip per recording and forcing a 6 s OpenAI
                # fallback. 1-hour cooldown means the user gets fast styling
                # via OpenAI immediately; on next launch (or after the hour),
                # we try Groq again in case the network state changed.
                self._groq_skip_until = time.monotonic() + 3600.0
                print("[styling] Groq returned auth/network error — skipping Groq for 1 hour")
                raise RuntimeError(f"AUTH: Groq auth/network blocked — {error_msg[:120]}")
            elif _model_is_gone(error_msg):
                return self._groq_model_gone(
                    _model, error_msg,
                    lambda: self._chat_groq(system, user, max_tokens=max_tokens,
                                            temperature=temperature, json_mode=json_mode,
                                            deadline=deadline, purpose=purpose),
                    deadline)
            raise
        self._note_answered("groq")
        return ChatReply.from_response(response, provider="groq", model=_model)

    def _chat_cerebras(self, system: str, user: str, *, max_tokens: int, temperature: float,
                       json_mode: bool, deadline, purpose: str = "styling") -> "ChatReply":
        # reasoning_effort=low is CRITICAL for gpt-oss-120b. It's a reasoning
        # model: without this it spends 1000+ output tokens "thinking" before
        # emitting any cleaned text, blows the max_tokens budget, and returns
        # truncated (or empty) output — confirmed live, finish_reason=length,
        # 1024 completion tokens, 0 words of actual output. With it, reasoning
        # drops to ~70 tokens and the full faithful text comes back. Sent via
        # extra_body so non-reasoning models that ignore it don't 400.
        request = dict(
            model=self._cerebras_model,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            max_tokens=max_tokens,
            temperature=temperature,
            extra_body={"reasoning_effort": "low"},
        )
        if json_mode:
            request["response_format"] = {"type": "json_object"}
        # Bounded by whatever is LEFT of the overall budget, so this call can
        # never overrun the deadline (see _attempt_timeout), and short to
        # connect when another provider is next (see _request_timeout).
        request["timeout"] = self._request_timeout("cerebras", deadline)
        try:
            response = self._cerebras_client.chat.completions.create(**request)
        except Exception as e:
            error_msg = str(e)
            lower = error_msg.lower()
            if "429" in error_msg or _mentions_rate(error_msg) or "quota" in lower:
                # Cerebras returns 429 in two shapes:
                #   1. Generic "high traffic" — global load-shedding on the
                #      free tier. Transient, recovers in seconds.
                #   2. Per-account / per-minute token quota — real cap that
                #      persists for tens of seconds to minutes.
                # We treat the "high traffic" pattern with a short 20-second
                # skip so the next dictation gets a fresh shot at Cerebras.
                # Other 429s get a longer 2-minute skip. Without distinguishing
                # the two, a single 429 disables Cerebras for 5 minutes and
                # the user ends up on OpenAI for every dictation after.
                import re as _re
                if "high traffic" in lower or "experiencing high" in lower:
                    cool = 20.0
                else:
                    wait_m = _re.search(r"(?:retry|try again).{0,40}?(\d+)\s*(?:s|sec|second)", lower)
                    cool = float(wait_m.group(1)) if wait_m else 120.0
                self._cerebras_skip_until = time.monotonic() + cool
                raise RuntimeError(f"RATE_LIMIT|Cerebras|{int(cool)}s|{error_msg[:80]}")
            elif _is_connection_failure(e, error_msg):
                # Short skip for transient network issues, doubling while they
                # last (a slow answer to another feature's request does not
                # count: see Groq's).
                if _pauses_provider(e, error_msg, purpose):
                    self._pause_after_connection_failure("cerebras")
                raise RuntimeError(f"CONNECTION: Cerebras connection failed — {error_msg[:100]}")
            elif ("401" in error_msg or "403" in error_msg or "unauthor" in lower
                  or "invalid api key" in lower or "invalid_api_key" in lower):
                # Not a bare "invalid": a 400 invalid_request_error (a prompt
                # past the context length, a max_tokens over the limit) is about
                # that one request, and used to switch Cerebras off for the
                # dictations for an hour.
                # Auth failure — usually a bad / expired API key. Don't
                # hammer the endpoint; fall through to Groq / OpenAI for
                # the session.
                self._cerebras_skip_until = time.monotonic() + 3600.0
                print("[styling] Cerebras returned auth error — skipping for 1 hour")
                raise RuntimeError(f"AUTH: Cerebras auth failed — {error_msg[:120]}")
            elif _model_is_gone(error_msg):
                # An unavailable model (a 404, "model_not_found", "does not
                # exist", "decommissioned") is not transient. Without a
                # cooldown it is re-probed on EVERY dictation: app.log
                # carried 458 of these for llama-3.3-70b-versatile, so
                # every recording paid a wasted round-trip before
                # falling through to the next provider. The message is
                # ambiguous between "retired" and "this key lacks
                # access", so we do NOT silently swap in another model
                # (that needs a benchmark and a docs check) - we just
                # stop paying the latency and say why.
                self._cerebras_skip_until = time.monotonic() + _MODEL_UNAVAILABLE_COOLDOWN_S
                self._cerebras_gone_until = self._cerebras_skip_until
                _model = getattr(self, "_cerebras_model", "?")
                self._log_provider_failure("Cerebras",
                    f"model {_model!r} unavailable - skipping for "
                    f"{int(_MODEL_UNAVAILABLE_COOLDOWN_S // 60)}m")
                raise RuntimeError(
                    f"MODEL_UNAVAILABLE: Cerebras model {_model!r} is not available to this account - {error_msg[:100]}")
            raise
        self._note_answered("cerebras")
        return ChatReply.from_response(response, provider="cerebras", model=self._cerebras_model)

    def _chat_openai(self, system: str, user: str, *, max_tokens: int, temperature: float,
                     json_mode: bool, deadline, model: str = "") -> "ChatReply":
        chosen_model = model or self.model
        # No try/except here, on purpose: this used to catch its own failure and
        # return basic_clean, which style() took for an answer, so with OpenAI
        # first in the user's order Groq and Cerebras were never tried. The error
        # now reaches the chain, which records it and lets it carry on, as it
        # does for the other two providers.
        # The one failure read here is a model OpenAI no longer serves, the
        # way Groq's and Cerebras's are (_openai_model_gone).
        extras, keeps_temperature = _openai_request_extras(chosen_model)
        request = dict(
            model=chosen_model,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            extra_body={"max_completion_tokens": max_tokens, **extras},
        )
        if keeps_temperature:
            request["temperature"] = temperature
        if json_mode:
            request["response_format"] = {"type": "json_object"}
        # Bounded by whatever is LEFT of the overall budget, so this call can
        # never overrun the deadline (see _attempt_timeout), and short to
        # connect when another provider is next (see _request_timeout).
        request["timeout"] = self._request_timeout("openai", deadline)
        try:
            response = self.client.chat.completions.create(**request)
        except Exception as e:
            error_msg = str(e)
            # Strict codes, or OpenAI's own wording ("The model `x` does not
            # exist or you do not have access to it."); a bare "404" is not
            # enough, it can sit inside a limit's numbers.
            if _model_is_gone(error_msg, loose=False) or "does not exist" in error_msg.lower():
                return self._openai_model_gone(
                    chosen_model, error_msg,
                    lambda: self._chat_openai(system, user, max_tokens=max_tokens,
                                              temperature=temperature, json_mode=json_mode,
                                              deadline=deadline),
                    deadline)
            raise
        return ChatReply.from_response(response, provider="openai", model=chosen_model)

    def _openai_model_gone(self, model: str, error_msg: str, retry, deadline):
        """OpenAI says ``model`` no longer exists (or this key can't reach it).

        A model pinned with OPENAI_STYLE_MODEL moves to the built-in default
        for the rest of the session and ``retry()`` sends the same request
        again now. With nothing left it is Groq's standing condition: an hour's
        pause, so the dead model isn't asked on every dictation, and a
        MODEL_UNAVAILABLE reason that src/user_messages.py turns into a plain
        sentence instead of a raw 404."""
        models = list(getattr(self, "_openai_models", None) or [self.model])
        at = models.index(model) if model in models else len(models)
        if at + 1 < len(models):
            nxt = models[at + 1]
            self.model = nxt
            self._log_provider_failure(
                "OpenAI", f"model {model!r} is gone, switching to {nxt!r} ({error_msg[:100]})")
            if self._budget_left(deadline) < _STYLE_MIN_ATTEMPT_S:
                raise RuntimeError(
                    "TIMEOUT|styling budget exhausted while changing the clean-up model "
                    "- pasted raw")
            return retry()
        self._openai_skip_until = time.monotonic() + _MODEL_UNAVAILABLE_COOLDOWN_S
        self._openai_gone_until = self._openai_skip_until
        self._log_provider_failure(
            "OpenAI", f"model {model!r} unavailable - skipping for "
                      f"{int(_MODEL_UNAVAILABLE_COOLDOWN_S // 60)}m")
        raise RuntimeError(
            f"MODEL_UNAVAILABLE: OpenAI model {model!r} is not available to this account - {error_msg[:100]}")

    # ── The shared call path ─────────────────────────────────────────────────

    def _chat(self, system, user: str, *, max_tokens: int, temperature: float,
              json_mode: bool = False, deadline, purpose: str) -> "ChatReply":
        """Ask the user's providers, in the order they chose, for one reply.

        This is the call path for everything that needs the language model
        besides the clean-up's own chain: a feature with its own prompt (a
        transform, a spoken command). It uses the same per-provider bodies as
        the clean-up (``_chat_groq`` and friends), so it applies the provider
        order from Settings, each provider's client and model, the cooldowns a
        limit, a block or a retired model start, the move to a backup Groq
        model when one is retired, the reasoning flags each model needs, and
        the same reading of a failure. It does no clean-up: the text comes
        back as the model wrote it, stripped.

        ``system`` is the system message, or a mapping ``{"groq": ...,
        "cerebras": ..., "openai": ...}`` (with an optional ``"default"``)
        when a provider needs its own wording. ``user`` is the user message.
        ``max_tokens`` is the output cap: gpt-oss spends 70 to 150 tokens
        reasoning first, so leave room (the clean-up never asks for less than
        2048). ``deadline`` is a ``time.monotonic()`` instant by which the
        whole call, every provider tried, must be over (None: only the 15 s
        per-provider cap applies); a provider is not started with less than
        1.5 s left. ``json_mode`` asks for a JSON object (OpenAI's
        ``response_format``; the prompt must itself say "JSON"; whether
        Groq's gpt-oss honours it is unverified, so prefer a tagged first
        line). ``purpose`` is a short word for the log ("transform").

        All of that is this call's own: nothing is read from or left on
        ``self`` except what really is shared between calls (a provider's
        cooldown and its current model), so two calls at once cannot touch
        each other's.

        Returns a ``ChatReply`` (text, provider, model, token counts,
        ``usage`` in the clean-up's shape). Raises ``ChatError`` when no
        provider answered; its ``reason`` is the same string the clean-up
        reports as ``fallback_reason`` (``RATE_LIMIT|...``, ``AUTH: ...``,
        ``MODEL_UNAVAILABLE: ...``), which src/user_messages.py turns into
        a plain sentence. Blocking: run it under the watchdog.
        """
        # Waffler Plus, when it is the chosen way: the account service's model
        # is asked where the person's own providers would have been.
        through_plus = self._chat_plus(system, user, max_tokens=max_tokens, deadline=deadline,
                                       purpose=purpose)
        if through_plus is not None:
            return through_plus
        failures: list = []   # (provider label, error string)
        for name in self._provider_order:
            label = _PROVIDER_LABELS.get(name)
            if label is None or not self._provider_ready(name):
                continue
            if self._budget_left(deadline) < _STYLE_MIN_ATTEMPT_S:
                failures.append(("deadline", f"TIMEOUT|{purpose} budget exhausted - no answer in time"))
                break
            cooling = self._cooldown_failure(name)
            if cooling is not None:
                failures.append((label, cooling))
                continue
            wording = system.get(name, system.get("default", "")) if isinstance(system, dict) else system
            started = time.monotonic()
            try:
                reply = self._chat_one(name, wording, user, max_tokens=max_tokens,
                                       temperature=temperature, json_mode=json_mode,
                                       deadline=deadline, purpose=purpose)
                if not reply.text:
                    raise RuntimeError(f"EMPTY: {label} returned no text")
            except Exception as e:      # noqa: BLE001 - recorded, then the next provider
                self._log_provider_failure(label, e, purpose)
                failures.append((label, str(e)))
                self._note_net_failure(name, e, started, purpose)
                continue
            return reply
        raise ChatError(self._pick_best_failure_reason(failures), failures)

    def _chat_plus(self, system, user: str, *, max_tokens: int, deadline, purpose: str):
        """The same request, answered by Waffler Plus (POST /api/plus/write,
        src/account.py) when Plus is the chosen way and the account has it:
        the feature's own prompt as it is, no key read, no provider asked.

        Returns the ``ChatReply``, or None when Plus is not the way for this
        request, so the person's own providers are asked as before: Plus is
        not chosen; it has gone (the plan ended, or this computer was signed
        out; it stays the chosen way and is used again when it is back); or
        the service could not be reached, failed on its own side (a 5xx), or
        this month's allowance is used, and there is a key to use for this one
        request. Any other refusal (a day's limit, say) is not retried with a key: it raises
        ``ChatError`` with ``PLUS|<the one sentence>``. Where a provider has
        its own wording of the system message, the general one goes."""
        try:
            acct = _account()
            if not acct.plus_ready():
                return None
        except Exception:      # noqa: BLE001 - no account module to ask: the providers, as before
            return None
        if isinstance(system, dict):
            system = system.get("openai", system.get("default", ""))
        timeout = max(_STYLE_MIN_ATTEMPT_S, min(self._budget_left(deadline), acct.PLUS_WRITE_TIMEOUT_S))
        answer = acct.write(system, [{"role": "user", "content": user}], max_tokens=max_tokens,
                            effort="low", timeout=timeout)
        if answer.get("ok"):
            text = answer["text"].strip()
            if not text:
                raise ChatError(f"PLUS|{acct.WRITE_FAILED}", [("Waffler Plus", "EMPTY")])
            return ChatReply(text=text, provider="plus", model="waffler-plus")
        reason = str(answer.get("reason") or "")
        if reason in ("plus_required", "signed_out"):
            print(f"[{purpose}] Waffler Plus is not there ({reason}): your own providers")
            return None
        if (reason in ("offline", "write_failed") or reason in acct.PLUS_USED_UP) and any(self._provider_ready(name) for name in self._provider_order):
            # Unreachable, or a 5xx: the service's own fault (on 26 Nov its
            # provider key was refused). Or the month is used up: Waffler goes
            # on with the person's key, as the price card says.
            print(f"[{purpose}] Waffler Plus "
                  f"{'could not be reached' if reason == 'offline' else 'is used up this month' if reason in acct.PLUS_USED_UP else 'failed on its side'}: "
                  f"your own providers, this once")
            return None
        raise ChatError(f"PLUS|{answer.get('error') or acct.FAILED}", [("Waffler Plus", reason)])

    def _chat_one(self, name: str, system: str, user: str, *, max_tokens: int,
                  temperature: float, json_mode: bool = False, deadline=None,
                  purpose: str = "styling") -> "ChatReply":
        """One request to the provider called ``name`` (``groq``,
        ``cerebras`` or ``openai``); raises what that provider's body raises."""
        send = {"groq": self._chat_groq, "cerebras": self._chat_cerebras,
                "openai": self._chat_openai}[name]
        extra = {"purpose": purpose} if name in ("groq", "cerebras") else {}
        return send(system, user, max_tokens=max_tokens, temperature=temperature,
                    json_mode=json_mode, deadline=deadline, **extra)

    @staticmethod
    def _groq_model_chain() -> tuple:
        """The Groq models tried in order. Overridable without a release,
        mirroring OPENAI_STYLE_MODEL: today's, then an optional backup for
        when Groq retires it. No backup is set by default (a replacement
        needs the corpus first, see tests/test_groq_model_chain.py), so the
        tuple only grows for someone who sets the variable. When Groq says a
        model is gone the styler moves down the tuple and keeps the one that
        answers (_groq_model_gone)."""
        import os as _os
        primary = _os.getenv("GROQ_STYLE_MODEL", "").strip() or "openai/gpt-oss-120b"
        backup = _os.getenv("GROQ_STYLE_FALLBACK_MODEL", "").strip()
        return (primary,) + ((backup,) if backup and backup != primary else ())

    def set_groq_key(self, key: str) -> None:
        """A Groq key saved in Settings, used from the next clean-up, with no
        restart (app.py _use_new_key_now). A new key also clears the pause an
        old one earned; an empty one leaves Groq out."""
        key = (key or "").strip()
        self.groq_api_key = key
        self._groq_client = (_groq_mod.Groq(api_key=key, timeout=_STYLE_TIMEOUT_S, max_retries=0,
                                            **_link.client_kwargs(_groq_mod))
                             if key and _groq_mod else None)
        self._use_groq = self._groq_client is not None
        self._groq_skip_until = 0.0
        if self._use_groq and not getattr(self, "_groq_models", None):
            self._groq_models = self._groq_model_chain()
            self._groq_model = self._groq_models[0]

    def set_cerebras_key(self, key: str) -> None:
        """A Cerebras key saved in Settings, used from the next clean-up, with
        no restart: the same client __init__ makes, with the new key."""
        import os as _os
        key = (key or "").strip()
        self.cerebras_api_key = key
        self._cerebras_client = (OpenAI(api_key=key, base_url="https://api.cerebras.ai/v1",
                                        timeout=_STYLE_TIMEOUT_S, max_retries=0,
                                        **_link.client_kwargs(_openai_mod)) if key else None)
        self._use_cerebras = self._cerebras_client is not None
        self._cerebras_skip_until = 0.0
        if self._use_cerebras and not getattr(self, "_cerebras_model", None):
            self._cerebras_model = _os.getenv("CEREBRAS_MODEL", "").strip() or "gpt-oss-120b"

    def warm_connection(self) -> str:
        """Connect to the provider the clean-up would ask first, while the
        take is still being recorded, so its request leaves without a new
        connection (src/provider_link.py): the first in the person's order
        that has a key and is not paused. Nothing when the model on this
        computer does the clean-up, or within provider_link.WARM_MIN_GAP_S of
        the last attempt. Returns the provider connected ("" for none). Never
        raises; the caller runs it on a thread of its own."""
        try:
            if self._local_cleanup():
                return ""
            for name in getattr(self, "_provider_order", None) or ():
                if not self._provider_ready(name) or self._cooldown_failure(name) is not None:
                    continue
                if name == "groq":
                    client, model = self._groq_client, getattr(self, "_groq_model", "")
                elif name == "cerebras":
                    client, model = self._cerebras_client, getattr(self, "_cerebras_model", "")
                else:
                    client, model = self.client, self.model
                if client is None or not model:
                    return ""
                gate = self.__dict__.setdefault("_warm_gate", _link.WarmGate())
                if not gate.due(name):
                    return ""
                answered = _link.warm(client, model)
                _log_line(f"[net] clean-up: connected to {name} ahead of the take"
                          + ("" if answered else " (no answer)"))
                return name
            return ""
        except Exception:  # noqa: BLE001 - a warm-up must never cost anything
            return ""

    def _provider_ready(self, name: str) -> bool:
        """Is there a key (and, for Groq and Cerebras, a client) for ``name``?"""
        if name == "groq":
            return bool(getattr(self, "_use_groq", False))
        if name == "cerebras":
            return bool(getattr(self, "_use_cerebras", False))
        return getattr(self, "client", None) is not None

    # ── The clean-up, on top of it ───────────────────────────────────────────

    def _finish_cleanup(self, text: str, raw: str) -> str:
        """What every provider's answer goes through before it is a clean-up:
        the dash rule, mid-sentence capitals, hallucinated preambles and
        greetings, restored profanity. ``raw`` is what the speaker said."""
        text = self._strip_em_dashes(text)
        text = self._fix_mid_sentence_caps(text)
        text = self._strip_hallucinations(text, raw)
        text = self._capitalise_opening(text, raw)
        return self._restore_censored_profanity(text, raw)

    # A later sentence that starts with a capital: the answer is in sentence
    # case. (A lone "I" is not a sign of it: "yeah i think. I will check".)
    _LATER_SENTENCE_RE = re.compile(r"[.!?…][\"'”’)\]]*\s+[\"'“‘(\[]*(\w)(\w?)")
    _OPENING_SKIP_RE = re.compile(r"[\s\"'“‘(\[¿¡]*")
    _PLAIN_WORD_RE = re.compile(r"[^\W\d_]+(?:['’][^\W\d_]+)*")
    # Commands that are written small wherever they stand.
    _SMALL_OPENERS = frozenset(
        "npm npx pnpm yarn git pip sudo curl wget ssh grep cd ls kubectl brew apt vim bash zsh "
        "sed awk cron nginx".split())

    @staticmethod
    def _small_vocabulary() -> frozenset:
        """The Vocabulary entries written in lower case ("pywebview"): the
        spelling the person chose, at the start of a sentence too."""
        try:
            from transcribe_whisper import load_vocab
            return frozenset(w for w in load_vocab() if isinstance(w, str) and w == w.lower())
        except Exception:
            return frozenset()

    def _capitalise_opening(self, text: str, raw: str) -> str:
        """Give the answer's first word its capital when the model left it small.

        The model takes an opening filler off ("And yeah the dog got out." ->
        "the dog got out.") and leaves the next word as it was. The capital is
        restored when the take itself began with one and its first word is no
        longer the first, or when a later sentence of the answer starts with a
        capital (the answer is in sentence case, so a small first letter is a
        slip). A take the speaker kept in lower case throughout stays that
        way, and so does a first word that is not a plain lower-case word
        (iPhone, example.com, src/app.py, x-ray), or is a command (npm, git)
        or a Vocabulary entry written small.
        """
        if not text:
            return text
        i = self._OPENING_SKIP_RE.match(text).end()
        first = text[i:i + 1]
        if not first.islower() or len(first.upper()) != 1:
            return text
        word = re.match(r"\S+", text[i:]).group(0).rstrip(".,;:!?…\"'”’)]")
        if (not self._PLAIN_WORD_RE.fullmatch(word) or word != word.lower()
                or word in self._SMALL_OPENERS or word in self._small_vocabulary()):
            return text
        sentence_case = any(
            m.group(1).isupper() and not (m.group(1) == "I" and not m.group(2).isalpha())
            for m in self._LATER_SENTENCE_RE.finditer(text))
        if not sentence_case:
            raw_word = re.search(r"[^\W\d_]+", raw or "")
            if not (raw_word and raw_word.group(0)[0].isupper()
                    and raw_word.group(0).lower() != word):
                return text
        return text[:i] + first.upper() + text[i + 1:]

    def _style_groq(self, prompt: str, start_time: float):
        """Style using Groq — ~200-400ms."""
        call = self._current_call()
        reply = self._chat_groq(_CLEANUP_SYSTEM, prompt, max_tokens=call.max_tokens,
                                temperature=_CLEANUP_TEMPERATURE, json_mode=False,
                                deadline=call.deadline_at)
        return self._finish_cleanup(reply.text, call.raw), reply.usage

    def _style_cerebras(self, prompt: str, start_time: float):
        """Style using Cerebras gpt-oss-120b — fastest in the world for this
        model (~2200+ tok/s output). OpenAI-compatible API."""
        call = self._current_call()
        reply = self._chat_cerebras(_CLEANUP_SYSTEM, prompt, max_tokens=call.max_tokens,
                                    temperature=_CLEANUP_TEMPERATURE, json_mode=False,
                                    deadline=call.deadline_at)
        return self._finish_cleanup(reply.text, call.raw), reply.usage

    def _pick_openai_model(self, transcript: str) -> str:
        """OpenAI is now a last-resort fallback only — used when both Groq
        and Cerebras are unavailable. We always use one model here
        (gpt-6-luna unless OPENAI_STYLE_MODEL pins another):
        the previous Cerebras model (qwen-3-235b-a22b-instruct-2507) was
        benchmarked at ~equal quality to full gpt-4.1 on long inputs
        (and 6x faster), so the old
        ≥200-word → gpt-4.1-full routing has been removed. One small model
        is plenty for the rare emergency-fallback case. Power users can still pin
        a model via the OPENAI_STYLE_MODEL env var."""
        import os as _os
        if _os.getenv("OPENAI_STYLE_MODEL", "").strip():
            return self.model
        return self.model  # gpt-6-luna default

    def _style_openai(self, prompt: str, transcript: str, start_time: float):
        """Style using OpenAI (one model; the ≥200-word routing to a bigger
        model was removed)."""
        call = self._current_call()
        chosen_model = self._pick_openai_model(transcript)
        reply = self._chat_openai(_CLEANUP_SYSTEM_OPENAI, prompt, max_tokens=call.max_tokens,
                                  temperature=_CLEANUP_TEMPERATURE, json_mode=False,
                                  deadline=call.deadline_at, model=chosen_model)
        # The model that answered: a pinned model that has gone moves to the
        # default inside _chat_openai.
        chosen_model = reply.model or chosen_model
        styled = self._finish_cleanup(reply.text, call.raw)
        # Log which model was actually used so the auto-routing decision
        # is visible in the app log.
        try:
            from datetime import datetime as _dt
            log_path = _data_dir() / "app.log"
            with open(log_path, "a", encoding="utf-8") as _fp:
                _fp.write(f"{_dt.now().strftime('%H:%M:%S')}  [styling] OpenAI model used: {chosen_model} ({len(transcript.split())} input words)\n")
        except Exception:
            pass
        return styled, reply.usage

    # ── The clean-up on this computer (src/local_llm.py) ────────────────────

    def _has_cloud_provider(self) -> bool:
        return bool(getattr(self, "_use_groq", False) or getattr(self, "_use_cerebras", False)
                    or getattr(self, "client", None))

    def _local_cleanup(self) -> bool:
        """Is the model on this computer the one to tidy this dictation? Yes
        when it is downloaded and there is no key at all, or the person chose
        it in Settings. With a key and no such choice, nothing changes."""
        try:
            return bool(_local_llm().should_use(has_key=self._has_cloud_provider()))
        except Exception:
            return False

    def _local_primer(self):
        """(system, user) of a clean-up of one word: everything the model can
        read before a dictation exists. The rules come first in the prompt
        and the transcript last, so this is the start of every clean-up."""
        return _CLEANUP_SYSTEM, self._for_local(self.prompt_template.format(
            transcript="Hello.", dialect_instruction=_dialect_instruction({})))

    @staticmethod
    def _for_local(prompt: str) -> str:
        """The clean-up prompt as the model on this computer reads it: the
        reminder (_LOCAL_REMINDER) just before the transcript, which stays
        last; at the end when a prompt has no "Transcript:" line."""
        head, marker, said = prompt.rpartition("\n\nTranscript: ")
        if not marker:
            return prompt + _LOCAL_REMINDER
        return head + _LOCAL_REMINDER + marker + said

    def _style_local(self, prompt: str, start_time: float):
        """The same prompt and system message the providers get, answered by
        the model on this computer, then the same guards."""
        call = self._current_call()
        reply = _local_llm().chat(_CLEANUP_SYSTEM, [{"role": "user", "content": self._for_local(prompt)}],
                                  max_tokens=call.max_tokens,
                                  temperature=_LOCAL_CLEANUP_TEMPERATURE,
                                  deadline=call.deadline_at, kind="cleanup")
        text = (reply.get("text") or "").strip()
        if not text:
            raise RuntimeError("EMPTY: the model on this computer returned no text")
        usage = {"input_tokens": reply.get("input_tokens", 0),
                 "output_tokens": reply.get("output_tokens", 0),
                 # No provider was paid, so nothing is counted as one's tokens.
                 "api_used": False, "provider": _local_llm().PROVIDER,
                 "finish_reason": reply.get("finish_reason")}
        styled = self._tidy_numbered_list(self._finish_cleanup(text, call.raw))
        styled = self._restore_list_lead_in(styled, call.raw)
        # The prompt says "default to one paragraph" and the small model here
        # obeys it: a long thought comes back as one block. Breaks go in by
        # code, between sentences only (src/local_format.py).
        return _local_format().paragraphise(styled), usage

    # A list item at the start of a line, and one written inline after the
    # end of a sentence ("... for today. 1. Chase the invoice. 2. Sort ...").
    _LIST_LINE_RE = re.compile(r"^(\d{1,2})\. (?=\S)")
    _LIST_INLINE_RE = re.compile(r"(?:^|(?<=[.!?:] ))(\d{1,2})\. (?=[^\W\d_])")

    @classmethod
    def _tidy_numbered_list(cls, text: str) -> str:
        """Put right the two ways the model on this computer was measured to
        get a dictated list wrong, and nothing else: items written along one
        line (each goes on its own line, when they count 1, 2, 3 ...), and a
        run of numbered lines that does not count up by one ("3. 2. 3.":
        renumbered from 1). A run that does count up (2, 3) is the speaker's
        own numbering and is left alone. Only numbers move; no word does."""
        if not text or not re.search(r"\d\. ", text):
            return text
        lines = []
        for line in text.split("\n"):
            marks = list(cls._LIST_INLINE_RE.finditer(line))
            if len(marks) >= 2 and [int(m.group(1)) for m in marks] == list(range(1, len(marks) + 1)):
                cuts = [m.start() for m in marks] + [len(line)]
                if line[:cuts[0]].strip():
                    lines.append(line[:cuts[0]].rstrip())
                lines.extend(line[a:b].rstrip() for a, b in zip(cuts, cuts[1:]))
            else:
                lines.append(line)
        out, i = [], 0
        while i < len(lines):
            j = i
            while j < len(lines) and cls._LIST_LINE_RE.match(lines[j]):
                j += 1
            run = lines[i:j]
            numbers = [int(cls._LIST_LINE_RE.match(x).group(1)) for x in run]
            if len(run) >= 2 and numbers != list(range(numbers[0], numbers[0] + len(run))):
                run = [cls._LIST_LINE_RE.sub(f"{n}. ", x, count=1) for n, x in enumerate(run, 1)]
            out.extend(run or [lines[i]])
            i = max(j, i + 1)
        return "\n".join(out)

    # The first counted item of a dictated list, at the start of a sentence
    # or after a comma: "First,", "Firstly", "First of all", "Number one",
    # "One,". ("a quick one." is not it: it does not start a clause.)
    _FIRST_ITEM_RE = re.compile(
        r"(?:^|(?<=[.!?:,] ))(?:(?i:and |so )?(?i:first of all|firstly|first|number one)\b|One,)")
    _LEAD_IN_MAX_WORDS = 25

    def _restore_list_lead_in(self, styled: str, raw: str) -> str:
        """Put back the sentence that led into a dictated list ("Right, three
        things for today.") when the answer starts straight at "1." without
        it. The model on this computer was measured to leave it out in three
        list dictations of ten; the prompt says lead-ins are kept. The words
        are the speaker's own, tidied by the plain tidy-up; a lead-in that
        ended on a comma gets a colon. Nothing else is touched."""
        try:
            if not styled or not self._LIST_LINE_RE.match(styled) or not styled.startswith("1. "):
                return styled
            first = self._FIRST_ITEM_RE.search(raw or "")
            lead = (raw[:first.start()] if first else "").strip()
            words = lead.split()
            if not (2 <= len(words) <= self._LEAD_IN_MAX_WORDS):
                return styled

            def plain(text):
                return " ".join(re.findall(r"[^\W_]+", text.lower()))
            kept = plain(self._basic_clean(lead))
            if not kept or kept in plain(styled):
                return styled
            line = self._basic_clean(lead).strip()
            if line.endswith(","):
                line = line[:-1].rstrip() + ":"
            return f"{line}\n{styled}"
        except Exception:
            return styled

    @staticmethod
    def _local_failure_reason(exc) -> str:
        """The reason the pipeline is handed when the model here could not do
        it: out of time (said like any clean-up that ran out of time), or
        ``LOCAL|<kind>`` (src/user_messages.py has the sentence). The model's
        own message stays in the log."""
        kind = getattr(exc, "kind", "") or "failed"
        if kind == "deadline":
            return "TIMEOUT|the model on this computer ran out of time - pasted raw"
        return f"LOCAL|{kind}"

    def _strip_em_dashes(self, text: str) -> str:
        """Em-dashes (—) and en-dashes (–) are the loudest 'AI wrote this'
        marker — bigger LLMs love them. The prompt forbids them, but as a
        safety net we strip any that slip through and replace with comma
        + space. Hyphens (-) inside compound words and identifiers
        ('voice-to-text', 'gpt-6-luna', 'Ctrl+Alt+S') are untouched —
        only the em/en-dash codepoints (U+2014, U+2013) are targeted.

        Handles the common typographic patterns:
            "X — Y"   → "X, Y"     (space-padded em-dash, most common)
            "X—Y"     → "X, Y"     (bare em-dash, no spaces)
            "X – Y"   → "X, Y"     (space-padded en-dash)
            "X–Y"     → "X, Y"     (bare en-dash, e.g. between words)

        Also collapses any accidental double punctuation that results
        (e.g. ", ." → "." or ", ," → ",") so we don't trade an em-dash
        for a punctuation glitch.
        """
        if not text:
            return text
        import re as _re
        # First, normalise exotic hyphen codepoints the model sometimes swaps
        # in for a plain ASCII hyphen: U+2010 (hyphen), U+2011 (non-breaking
        # hyphen), U+2212 (minus sign). Observed live: Cerebras emitted
        # "rate‑limit" (U+2011) for spoken "rate-limit" — invisible on screen
        # but breaks search, diffs and downstream tooling in the pasted text.
        # These are word-joining hyphens, NOT asides, so they map to "-"
        # (the em/en-dash → comma rule below must not touch them).
        text = _re.sub(r"[‐‑−]", "-", text)
        # Replace em/en-dashes with comma+space, with or without surrounding
        # whitespace, so we don't leave "X ,Y" or "X , Y" behind. Two passes
        # rather than one "\s*[—–]\s*": that one re-reads a long run of white
        # space from every position in it, and a model reply made of spaces
        # held the whole app for seconds.
        text = _re.sub(r"(?<!\s)\s+(?=[—–])", "", text)
        text = _re.sub(r"[—–]\s*", ", ", text)
        # Clean up: if the replacement now sits right before another
        # punctuation mark (rare, but happens at sentence end), collapse it.
        text = _re.sub(r",\s*([,.;:!?])", r"\1", text)
        # Trim accidental leading ", " at the start of a paragraph (would
        # only happen if the input started with an em-dash, but defend
        # against it anyway).
        text = _re.sub(r"(^|\n)\s*,\s*", r"\1", text)
        return text

    def _fix_mid_sentence_caps(self, text: str, language=None) -> str:
        """Fix incorrectly capitalized words mid-sentence.

        The LLM sometimes capitalizes words as if starting new sentences
        but doesn't add the period. E.g., "consumed What I mean" → "consumed what I mean"

        Conservative approach: Only lowercase common words that are obviously wrong.
        Preserve proper nouns, company names, and acronyms.

        English only. The list is English words, and in other languages the
        same spellings are names or nouns (German capitalises every noun;
        "Can" is a common Turkish name), so any other language, and
        Auto-detect, leaves the text as the model wrote it.
        """
        if (language or _dictation_language()) != "en":
            return text
        # Common words that should NEVER be capitalized mid-sentence
        # (unless after punctuation or at sentence start)
        common_words_to_fix = {
            'What', 'When', 'Where', 'Why', 'Who', 'How', 'Which', 'Whose',
            'These', 'Those', 'This', 'That', 'Then', 'There', 'Their',
            'Otherwise', 'However', 'Therefore', 'Moreover', 'Furthermore',
            'Because', 'Although', 'Though', 'While', 'Since', 'Unless',
            'The', 'And', 'But', 'Or', 'So', 'Yet', 'For', 'Nor',
            'Are', 'Was', 'Were', 'Been', 'Being', 'Have', 'Has', 'Had',
            'Do', 'Does', 'Did', 'Will', 'Would', 'Should', 'Could', 'Can',
            'May', 'Might', 'Must', 'Shall',
        }

        def should_lowercase(match):
            space = match.group(1)
            capital_word = match.group(2)

            # Only lowercase if it's in our list of common words
            if capital_word in common_words_to_fix:
                return space + capital_word.lower()

            # Otherwise, preserve the original (could be a company/proper noun)
            return match.group(0)

        # Use lookbehind to check for letter/digit before space, without consuming it
        # This prevents overlapping matches
        # (?<=[a-zA-Z0-9]) = preceded by letter/digit (not consumed)
        # (\s+) = whitespace (consumed)
        # ([A-Z][a-z]+) = Capitalized word (consumed)
        pattern = r'(?<=[a-zA-Z0-9])(\s+)([A-Z][a-z]+)'
        fixed = re.sub(pattern, should_lowercase, text)
        return fixed

    # Leading meta-commentary the LLM sometimes prepends despite being told not to.
    _PREAMBLE_RE = re.compile(
        r"^(?:\s*(?:"
        r"Here(?:'s| is| are)\s+(?:the\s+)?cleaned\s+(?:text|transcript|version|up\s+text)"
        r"|Here(?:'s| is)\s+(?:the\s+)?cleaned"
        r"|Cleaned(?:\s+(?:text|transcript|version))?"
        r"|Output"
        r"|The\s+cleaned\s+(?:text|transcript|version)(?:\s+is)?"
        r")\s*:\s*\n*)+",
        re.IGNORECASE,
    )

    # Greeting injected at start of the LLM output (only stripped when the raw
    # transcript didn't start with a greeting itself).
    _GREETING_RE = re.compile(
        r"^(?:Dear\s+[^,\n]{1,40},?|Hi(?:\s+[A-Z][a-z]+)?,?|Hello(?:\s+[A-Z][a-z]+)?,?|Hey(?:\s+[A-Z][a-z]+)?,?)\s*\n+",
    )

    # Sign-off followed by a [placeholder] — a strong signal of hallucination.
    _SIGNOFF_RE = re.compile(
        r"\n+\s*(?:Best(?:\s+regards)?|Kind\s+regards|Warm\s+regards|Sincerely|Regards|Cheers|Thanks|Yours(?:\s+truly|\s+sincerely)?)\s*,?\s*\n+\s*\[[^\]]+\]\s*\Z",
        re.IGNORECASE,
    )

    # 3+ newlines (possibly with whitespace between) collapse to exactly 2.
    _TRIPLE_NL_RE = re.compile(r"\n[ \t]*\n[ \t]*(?:\n[ \t]*)+")

    _GREETING_WORDS = ("hi", "hello", "hey", "dear", "howdy", "good morning",
                       "good afternoon", "good evening", "yo")

    # ── Deterministic email layout (v3.14.80) ──────────────────────────────
    # Line-break placement in styled emails used to be left entirely to the
    # LLM, so the SAME dictation came out formatted on one provider and run-on
    # on another — e.g. Cerebras put the sign-off on its own line while another
    # model glued "Thank you, James." onto the previous sentence. That made the
    # output differ between a user's Mac and PC (which land on different
    # providers). These regexes let _format_email_layout enforce the layout in
    # code, so it's identical on every machine and provider.
    #
    # A sign-off GLUED to the final sentence by a space (NOT a newline): a
    # sentence end [.!?] OR a comma, one-or-more spaces/tabs, a closing phrase,
    # an OPTIONAL name (1-3 capitalised words), an optional trailing . or !,
    # then the very end of the text. The space-not-newline boundary means an
    # already correctly-formatted sign-off (preceded by \n) never matches, so
    # the pass is idempotent and won't touch good output.
    _EMAIL_GLUED_SIGNOFF_RE = re.compile(
        r"(?i)"
        r"(?P<body_end>[.!?,])"
        r"[ \t]+"
        r"(?P<signoff>"
        r"(?:thank you so much|thanks so much|thank you|thanks again|thanks a lot|"
        r"many thanks|thanks|kindest regards|kind regards|warmest regards|"
        r"warm regards|best regards|best wishes|all the best|regards|cheers|"
        r"speak to you soon|speak soon|talk soon|yours sincerely|yours faithfully|"
        r"yours truly|sincerely|best)"
        r"(?:[ \t]*,?[ \t]+[A-Z][\w.'’-]*(?:[ \t]+[A-Z][\w.'’-]*){0,2})?"
        r"[ \t]*[.!]?"
        r"[ \t]*$"
        r")"
    )

    # A greeting at the very start, captured up to its first comma (e.g.
    # "Hi Jamie,", "Hello team,", "Dear Sir/Madam,"). Used to push a greeting
    # glued to the first sentence onto its own line.
    _EMAIL_GREETING_LEAD_RE = re.compile(
        r"(?i)^[ \t]*(?P<greeting>"
        r"(?:hi|hii|hiya|hey|heya|hello|dear|good\s+morning|good\s+afternoon|"
        r"good\s+evening)\b[^,\n]{0,40}?,)"
    )

    # A trailing sign-off that is its OWN paragraph but still one line (or two),
    # e.g. "Regards, James" / "Thank you, James." / "Cheers,\nJames". Used to
    # normalise the sign-off to the canonical TWO-line form (closing on its own
    # line ending with a comma, name on the next line, no trailing punctuation).
    # Doing this in code makes the layout 100% consistent regardless of which
    # LLM ran — the model was applying it only ~83% of the time (real flaky-rate
    # measurement), which read as "email formatting isn't consistent".
    _EMAIL_SIGNOFF_NAME_RE = re.compile(
        r"(?is)^\s*"
        r"(?P<closing>thank you so much|thanks so much|thank you|thanks again|"
        r"thanks a lot|many thanks|thanks|kindest regards|kind regards|"
        r"warmest regards|warm regards|best regards|best wishes|all the best|"
        r"regards|cheers|speak to you soon|speak soon|talk soon|talk later|"
        r"yours sincerely|yours faithfully|yours truly|sincerely|best)"
        r"[ \t]*,?[ \t\r\n]+"
        r"(?P<name>[A-Z][\w.'’-]*(?:[ \t]+[A-Z][\w.'’-]*){0,2})"
        r"[ \t]*[.!]?[ \t]*$"
    )

    def _raw_starts_with_greeting(self, raw: str) -> bool:
        head = raw.lstrip().lower()
        return any(head.startswith(w) for w in self._GREETING_WORDS)

    # Profanity that gpt-4o-mini's safety training sometimes strips even when  # doc-drift-ok (historical context)
    # the prompt and system message explicitly forbid censoring. Belt-and-braces:
    # if the speaker said it and the LLM dropped it, splice it back in.
    _PROFANITY_WORDS = (
        # Common UK/US swears the LLM has been observed to censor.
        "fucking", "fuck", "fucked", "fucker", "fucks",
        "shit", "shitty", "shite",
        "bloody",
        "bastard", "bollocks", "bullshit",
        "wanker", "twat",
        "ass", "arse", "asshole", "arsehole",
        "damn", "damned",
        "crap", "crappy",
        "piss", "pissed",
        "bitch", "bitching",
        "cunt",
    )

    def _restore_censored_profanity(self, styled: str, raw: str) -> str:
        """Restore swear words the LLM stripped despite the no-censor rule.

        For each swear present in raw but missing from styled we anchor on the
        word IMMEDIATELY BEFORE it (preferred) or AFTER it (fallback) and splice
        the swear back into the matching clause of the styled text.

        Two things make this robust when MULTIPLE swears were censored:

        * We process swears RIGHT-TO-LEFT (by raw position) and recompute the
          anchor match against the *current* result on every iteration. Working
          right-to-left means each insertion lands to the right of all
          not-yet-restored anchors, so the left-to-right occurrence indices we
          rely on never go stale, and a freshly-spliced swear can't be mistaken
          for a later swear's anchor word.
        * Anchoring is FAIL-SAFE. The anchor occurrence index is counted over
          *non-swear* words only, and if styled genuinely doesn't contain that
          Nth occurrence (or the anchor is too short/ambiguous) we leave the
          swear censored rather than guess and splice it into the wrong place.

        Last resort, for the simple unanchorable case, we append the swear at
        the end with clean spacing/punctuation (no stray ".fucking" artifacts).
        """
        if not styled or not raw:
            return styled
        import re as _re

        raw_lower = raw.lower()
        swear_set = {w.lower() for w in self._PROFANITY_WORDS}
        # A "word" for anchoring purposes: alphabetic run that is NOT itself a
        # swear (swears are anchors for nothing — they're what we're inserting).
        word_re = _re.compile(r"[a-z']+")

        def non_swear_words(text: str) -> list[str]:
            return [w for w in word_re.findall(text) if w not in swear_set]

        # Find swears actually present in raw, in order.
        swears_in_raw = []
        for w in self._PROFANITY_WORDS:
            for m in _re.finditer(rf"\b{_re.escape(w)}\b", raw_lower):
                swears_in_raw.append((m.start(), m.end(), w))
        swears_in_raw.sort()
        if not swears_in_raw:
            return styled

        result = styled
        # Right-to-left so earlier (leftward) anchors keep their positions and
        # occurrence counts as we mutate `result`.
        for raw_start, raw_end, swear in sorted(swears_in_raw, reverse=True):
            # Already present in current result? — nothing to do.
            if _re.search(rf"\b{_re.escape(swear)}\b", result, _re.IGNORECASE):
                continue

            anchored = False

            # 1) Preferred: anchor on the non-swear word IMMEDIATELY before the
            #    swear in raw, matching the same (Nth) occurrence in result.
            prev_words = non_swear_words(raw_lower[:raw_start])
            prev = prev_words[-1] if prev_words else None
            prev_occurrence = sum(1 for w in prev_words if w == prev) if prev else 0
            if prev and len(prev) >= 2 and prev_occurrence > 0:
                matches = list(_re.finditer(rf"\b{_re.escape(prev)}\b", result, _re.IGNORECASE))
                # Only splice if styled actually has that occurrence; otherwise
                # the clause is ambiguous and we must not guess.
                if len(matches) >= prev_occurrence:
                    insert_at = matches[prev_occurrence - 1].end()
                    result = result[:insert_at] + " " + swear + result[insert_at:]
                    anchored = True

            # 2) Fallback: anchor on the first usable non-swear word AFTER the
            #    swear in raw, again on the matching occurrence in result. Skip
            #    insertion points at a sentence start (string start or just past
            #    .!? + space): splicing a lowercase swear there yields awkward
            #    ".  fucking Second" artifacts, so we'd rather try the next word.
            if not anchored:
                after_words = non_swear_words(raw_lower[raw_end:])
                seen: dict[str, int] = {}
                for word in after_words:
                    seen[word] = seen.get(word, 0) + 1
                    if len(word) < 3:
                        continue
                    matches = list(_re.finditer(rf"\b{_re.escape(word)}\b", result, _re.IGNORECASE))
                    occ = seen[word]
                    if len(matches) >= occ:
                        insert_at = matches[occ - 1].start()
                        preceding = result[:insert_at]
                        if not preceding.strip() or preceding.rstrip()[-1:] in ".!?":
                            continue  # sentence boundary — bad splice point
                        result = result[:insert_at] + swear + " " + result[insert_at:]
                        anchored = True
                        break

            # 3) Last resort: only when there were no usable anchors at all
            #    (heavy rewrite / one-word transcript). Append cleanly. If we
            #    couldn't anchor but DID have a candidate anchor that simply
            #    didn't line up, leaving it censored is the safe choice.
            if not anchored and not prev_words and not non_swear_words(raw_lower[raw_end:]):
                trimmed = result.rstrip(".!?\n ")
                tail_punct = result[len(trimmed):]
                sep = "" if (not trimmed or trimmed[-1].isspace()) else " "
                result = trimmed + sep + swear + tail_punct
        return result

    def _strip_hallucinations(self, output: str, raw_transcript: str) -> str:
        """Deterministic guardrail for known LLM failure modes.

        Strips leading meta-preamble, injected greetings/sign-offs, and
        collapses pathological whitespace. Never touches content the speaker
        actually dictated — the raw transcript is used as ground truth.
        """
        if not output:
            return output

        text = output

        # a) Leading meta-preamble ("Here is the cleaned text:\n\n")
        text = self._PREAMBLE_RE.sub("", text, count=1).lstrip()

        # b) Injected greeting at start — only if raw didn't start with one
        if not self._raw_starts_with_greeting(raw_transcript):
            text = self._GREETING_RE.sub("", text, count=1).lstrip()

        # c) Trailing sign-off with [placeholder]
        text = self._SIGNOFF_RE.sub("", text).rstrip()

        # d) Collapse 3+ newlines (and whitespace-only lines between) to \n\n
        text = self._TRIPLE_NL_RE.sub("\n\n", text)

        return text.strip()

    _FILLER_PAUSE = r"(?:\.\.\.|[,;:…]|[-–—](?=\s))"
    _NEVER_BEFORE_A_COMMA = frozenset(
        "a an the my your our his her its their this that these those to of in on at for with "
        "from by into and or but if is are was were be been am do does did can could will "
        "would should may might must have has had i we you they he she it i'm we're you're "
        "they're it's i'll we'll".split())

    @classmethod
    def _drop_fillers(cls, text: str, fillers) -> str:
        """``text`` without the hesitations in ``fillers``, and without the
        punctuation that set each one off: "Uh, yes." is "Yes." (it was
        pasted as ", yes."), "I think so, um, yes." is "I think so, yes." and
        "Yes, um." is "Yes.". A capital the filler carried moves to the word
        after it. A filler joined to a word ("uh-huh") is part of that word.
        Text with no filler in it comes back as it was."""
        alt = "|".join(re.escape(f) for f in fillers)
        word = rf"(?<![\w'’\-])(?P<f>{alt})(?![\w'’]|-\w)"
        # At the start of the text or of a sentence.
        lead = re.compile(rf"(?P<before>^\s*|[.!?…]\s+){word}(?:\s*{cls._FILLER_PAUSE})*\s*",
                          re.IGNORECASE)
        while True:
            m = lead.search(text)
            if not m:
                break
            rest = text[m.end():]
            if m.group("f")[0].isupper() and rest[:1].islower() and len(rest[:1].upper()) == 1:
                rest = rest[0].upper() + rest[1:]
            before = m.group("before")
            if not rest:
                before = before.rstrip()
            text = text[:m.start()] + before + rest
        # Inside a sentence, or at its end.
        inner = re.compile(rf"(?P<pre>[,;:]?)\s*{word}\s*(?P<post>\.\.\.|[,;:.!?…])?",
                           re.IGNORECASE)

        def _inner(m):
            pre, post = m.group("pre"), m.group("post") or ""
            at_end = not m.string[m.end():].strip()
            if post in ("...", "…"):
                post = post if at_end else ""
            if post in (".", "!", "?", "...", "…") and post:
                return post
            # The commas around a hesitation are the hesitation's: after a
            # word no clause can end on they go with it ("the, uh, updated
            # numbers" is "the updated numbers", not "the, updated numbers").
            before = re.search(r"([^\W\d_]+(?:['’][^\W\d_]+)?)\s*$", m.string[:m.start()])
            if before and before.group(1).lower() in cls._NEVER_BEFORE_A_COMMA:
                return " "
            mark = post or pre
            return mark if post else mark + " "

        return inner.sub(_inner, text)

    def _basic_clean(self, text: str, language=None) -> str:
        """Fallback basic cleaning if API fails (or _is_simple bypassed the LLM).
        Only strips unambiguous fillers and collapses literal token-level
        stutters — meaning-bearing words (like, basically, actually, you know)
        are left alone because regex can't tell filler-use from meaning-use.

        ``language`` is the dictation language (Settings, Language); left out,
        it is read from there.
        """
        hard_fillers = ['um', 'uh', 'erm', 'ah', 'er']
        if (language or _dictation_language()) != "en":
            # "um" and "er" are English hesitations and ordinary words in
            # others: "um" is "one" in Portuguese and "at" in German, "er" is
            # "he" in German and "there" in Dutch. Taking them out of a short
            # Portuguese or German sentence deletes words the speaker said,
            # and a silent deletion is worse than an uncorrected filler. Under
            # Auto-detect the language isn't known, so the same holds.
            hard_fillers = ['uh', 'erm', 'ah']
        cleaned = OpenAIStyler._drop_fillers(text, hard_fillers)

        # Collapse word-level stutters: "I I think" -> "I think", "the the
        # report" -> "the report", "we we need" -> "we need". Same word
        # repeated immediately (any number of times, with whitespace between)
        # collapses to a single occurrence. Case-insensitive so "I i" or
        # "The the" also collapse. Punctuation between repeats blocks the
        # collapse on purpose ("I, I think" might be a deliberate restart).
        # Only the short function words a stutter catches on: any word used to
        # collapse, and "dash dash save dev", "bye bye", "I had had enough"
        # and "very very good" each lost a word (the dictation audit,
        # December 2026).
        def _stutter(m):
            return m.group(1) if m.group(1).lower() in _STUTTER_WORDS else m.group(0)

        cleaned = re.sub(r"\b([A-Za-z]+)(?:\s+\1\b)+", _stutter, cleaned, flags=re.IGNORECASE)

        return re.sub(r'\s+', ' ', cleaned).strip()

    # ── Deterministic email layout ─────────────────────────────────────────
    def _format_email_layout(self, text: str, raw=None) -> str:
        """Put an email greeting and sign-off each on their own line, in code.

        Runs on the FINAL styled output regardless of which LLM produced it, so
        every provider and machine yields the same layout (this is the fix for
        "works on my PC but the sign-off is glued onto one line on my Mac").

        Conservative by design: only reflows text that is already email- or
        multi-paragraph-shaped, and the sign-off matcher requires the closing to
        be glued to a real sentence end and sit at the very end of the text. A
        one-line note that merely ends with "thanks Bob" is left untouched.
        """
        if not text or not text.strip():
            return text
        # Gate: only touch email/multi-paragraph-shaped text. A single-line
        # note with no greeting is never reflowed.
        looks_emailish = ("\n" in text) or bool(
            self._EMAIL_GREETING_LEAD_RE.match(text.lstrip())
        )
        if not looks_emailish:
            return text
        out = self._split_trailing_signoff(text)
        if raw is None:
            raw = self._current_call().raw
        out = self._strip_invented_signoff_name(out, raw or "")
        out = self._split_signoff_name(out)
        out = self._split_leading_greeting(out)
        out = self._TRIPLE_NL_RE.sub("\n\n", out)
        return out.strip()

    def _split_trailing_signoff(self, text: str) -> str:
        """Promote a sign-off glued to the last sentence onto its own paragraph."""
        m = self._EMAIL_GLUED_SIGNOFF_RE.search(text)
        if not m:
            return text
        body = text[: m.start()].rstrip()
        _end = m.group("body_end")
        # The comma was joining a clause. With the sign-off moved to its own
        # paragraph the body would otherwise be left dangling on a comma.
        if _end == ",":
            _end = "."
        return body + _end + "\n\n" + m.group("signoff").strip()

    # Closings recognised when checking whether a sign-off name was invented.
    _SIGNOFF_WORDS = (r"thank you|thanks again|many thanks|thanks|kind regards|"
                      r"warm regards|best regards|best wishes|all the best|"
                      r"regards|cheers|speak soon|talk soon|sincerely|best")

    def _strip_invented_signoff_name(self, styled: str, raw: str) -> str:
        """Remove a sign-off name the speaker never actually said.

        Observed live on roughly one run in three: the transcript ended with a
        bare "Cheers." and the model returned "Cheers," + "James", taking the
        name from the GREETING. That signs the message as its own recipient,
        and it is words the speaker did not say, which the prompt forbids.

        The rule is deliberately narrow. Only when the RAW transcript's closing
        has no name after it, and the styled output has grown one, is the name
        dropped. A genuinely dictated "Cheers, James." is left alone.
        """
        if not styled or not raw:
            return styled
        # Did the SPEAKER put a name after their closing?
        if re.search(r"(?i)\b(?:" + self._SIGNOFF_WORDS + r")\s*,?\s+[A-Z][\w'\u2019-]*\s*[.!]?\s*$",
                     raw.strip()):
            return styled
        # Did the OUTPUT grow one?
        m = re.search(r"(?i)(\n\n)(" + self._SIGNOFF_WORDS + r")\s*,\s*\n([A-Z][\w'\u2019-]*)\s*$",
                      styled)
        if not m:
            return styled
        closing = m.group(2)
        return styled[: m.start()] + m.group(1) + closing[0].upper() + closing[1:] + "."

    # A closing at the very END of the raw transcript, with an optional name
    # after it. Anchored to the end so a closing used mid-body ("thanks for
    # meeting today, James, it was really useful") never matches — the
    # tell-tale of body use is content after the name.
    _RAW_TRAILING_SIGNOFF_RE = re.compile(
        r"(?i)(?:^|[.!?,])\s*"
        r"(?P<closing>thank you so much|thanks so much|thank you|thanks again|"
        r"thanks a lot|many thanks|thanks|kindest regards|kind regards|"
        r"warmest regards|warm regards|best regards|best wishes|all the best|"
        r"regards|cheers|speak to you soon|speak soon|talk soon|"
        r"yours sincerely|yours faithfully|yours truly|sincerely|best)"
        r"(?:\s*,?\s+(?P<name>[A-Z][\w.'’-]*(?:\s+[A-Z][\w.'’-]*){0,2}))?"
        r"\s*[.!]?\s*$"
    )

    def _restore_dropped_signoff(self, styled: str, raw: str) -> str:
        """Put back a sign-off the speaker dictated and the model deleted.

        The mirror image of ``_strip_invented_signoff_name``: that one removes
        a closing the speaker never said, this one restores one they did.

        Live failure (2026-09-11, v3.14.97): raw ended "...that you're on?
        Thank you, James." and the styled output ended "...that you're on?".
        Reproduced 4/4 on Groq openai/gpt-oss-120b, with a narrow trigger —
        a greeting present AND the closing being "Thank you" WITH a comma
        before the name. "Thanks, James." and "Thank you James." both
        survived. "Thank you" was missing from the prompt's recognised
        sign-off list, so with the comma the model read it as thanking James
        mid-sentence and dropped it as a pleasantry.

        The prompt now lists it, but a prompt is a request. This guard is
        deterministic and provider-independent, which is the same reasoning
        that put the email LAYOUT in code in v3.14.80 — deleting the user's
        words is a worse failure than misplacing them.
        """
        if not styled or not styled.strip() or not raw or not raw.strip():
            return styled
        m = self._RAW_TRAILING_SIGNOFF_RE.search(raw.strip())
        if not m:
            return styled
        closing = m.group("closing").strip()
        name = (m.group("name") or "").strip().rstrip(".! ")
        # Already there in any shape (own line, or glued to the last
        # sentence)? Then nothing was dropped — leave it for the layout pass.
        tail = styled.strip()[-120:].lower()
        if closing.lower() in tail:
            return styled
        closing = closing[0].upper() + closing[1:]
        block = f"{closing},\n{name}" if name else f"{closing},"
        return styled.rstrip() + "\n\n" + block

    def _split_signoff_name(self, text: str) -> str:
        """Normalise a trailing sign-off to the canonical two-line form.

        "Thank you, James." / "Regards, James" / "Cheers,\\nJames" all become:
            Closing,
            Name
        Operates only on the LAST paragraph and only when it is entirely a
        recognised closing + name, so a normal final sentence that merely ends
        in a name ("I'll see you on Monday, James.") is left untouched.
        Idempotent — an already two-line sign-off normalises to itself.
        """
        paras = text.split("\n\n")
        m = self._EMAIL_SIGNOFF_NAME_RE.match(paras[-1].strip())
        if not m:
            return text
        closing = m.group("closing").strip()
        closing = closing[0].upper() + closing[1:]  # capitalise as a sign-off
        # The name char class can absorb a trailing "." (for "Dr."/initials), so
        # strip a trailing sentence terminator — the name line takes no punctuation.
        name = m.group("name").strip().rstrip(".! ")
        paras[-1] = f"{closing},\n{name}"
        return "\n\n".join(paras)

    def _split_leading_greeting(self, text: str) -> str:
        """Push a greeting glued to the first sentence onto its own line."""
        head, sep, tail = text.partition("\n")
        m = self._EMAIL_GREETING_LEAD_RE.match(head)
        if not m:
            return text
        greeting = m.group("greeting").strip()
        after = head[m.end():].strip()
        if not after:
            # Greeting already on its own line, but the body under it can still
            # be lowercase: the model splits "Hi James, the docs are live." and
            # leaves "the docs" mid-sentence. Capitalise the body's first word
            # there too, otherwise the glued-case fix below never sees it.
            _t = tail.lstrip(chr(10))
            _w = _t.split(' ', 1)[0]
            if _t[:1].islower() and not any(c.isupper() for c in _w[1:]):
                _lead = tail[: len(tail) - len(_t)]
                return greeting + sep + _lead + _t[0].upper() + _t[1:]
            return text  # greeting already alone on its line
        # Splitting "Hi James, the docs are live." in two makes the second
        # half a new sentence, so it has to start like one. Observed on 3 of
        # 3 runs leaving "the docs are live" lowercase under the greeting.
        # Words with an internal capital (iPhone, eBay) are left alone.
        _first = after.split(" ", 1)[0]
        if after[:1].islower() and not any(c.isupper() for c in _first[1:]):
            after = after[0].upper() + after[1:]
        rebuilt = after + (("\n" + tail) if sep else "")
        return greeting + "\n\n" + rebuilt
