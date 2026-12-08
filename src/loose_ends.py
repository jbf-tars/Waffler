"""Loose Ends: the promises a person makes in their own words, found on this computer.

"I'll send it tomorrow", "let me get back to you by Friday", "leave that with
me". This module reads a piece of the person's own text (a dictation, or the
lines of a meeting marked "Me") and finds those commitments, with the exact
words, when they are due if a time was said, and who they were to if that can
be told. It asks no model and touches no file: src/loose_ends_store.py keeps
what is found, src/loose_ends_app.py decides when to look.

What counts
-----------
A first-person commitment to do something: "I'll", "I will", "I'm going to",
"let me", "remind me to", "leave it with me", "I'm on it", "will send it
tonight" (no subject, as quick replies are written), "we'll get back to you"
(a team's promise, in a dictation only), and "I'm sending it this afternoon"
when a time is said. The verb after it must be one that does something (send,
call, book, check, look into, get back...): "I'll be there", "I'll miss you"
and "I'll have the salmon" are not loose ends.

What never counts, because precision matters more than catching everything
(a list full of things that are not promises would be turned off):

* questions ("Shall I send it?", "Will I need a visa?");
* the past and the done ("I sent it", "I said I'd call", "I'll send it...
  actually I just sent it");
* maybes and conditions ("maybe I'll", "I'll probably", "I'll try to", "if I
  have time I'll", "I would", "I might");
* negations ("I won't", "I'll never", "I'm not going to");
* other people's words: a promise inside quotation marks, or reported ("Sam
  said I'll need a visa"), unless the person is quoting themselves ("I told
  him I'll have it by Friday");
* habits and feelings ("I'll always love you", "I'll usually walk");
* things said in the moment in a meeting ("let me share my screen", "I'll
  stop sharing", "I'll let you go", "I'll go first");
* a story or a song dictated whole (many quoted lines, "once upon a time",
  repeated short lines).

When it is due
--------------
``due_from`` turns the words of time into a date, counted from when the words
were said: today, tonight, end of day, tomorrow, the day after tomorrow, this
or next Monday..Sunday, this week, end of the week, next week, end of next
week, this or next weekend, end of the month, next month, in three days, in a
couple of weeks, a fortnight, "by the 15th", "on 14 January", "ASAP". Weeks
start on Monday. "Next Friday" is the Friday of the next calendar week.

Who it was to
-------------
From a greeting at the start of a dictation ("Hi Sam,"), or from the sentence
("send Sam the deck", "get back to Priya", "call Mum"). A meeting adds the
other person when exactly one other person was there (src/loose_ends_app.py).

Languages
---------
English first. Each language is a ``Rules`` object in ``RULES`` with its own
word lists and patterns, chosen by the dictation's language setting; text in
a language with no rules gives nothing (never a guess). "auto" uses English
only when the text reads as English.

Measured on tests/loose_ends_corpus.py (made-up sentences, promises and
tricky non-promises): the numbers are in the report and the test prints them.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta

try:
    from common_words import COMMON_WORDS
except ImportError:  # imported as src.loose_ends
    from src.common_words import COMMON_WORDS

QUOTE_MAX = 220              # a longer sentence is cut around the promise (still exact words)
ACTION_MAX_WORDS = 10
MAX_TEXT = 60_000            # characters of one text looked at (a dictation is far shorter)
MAX_FOUND = 12               # promises taken from one text, at most
# Openers ("I'll", "let me") tried in one sentence, at most. Each reads the
# rest of its sentence, so a long run-on line of them (an imported or synced
# meeting's) once took 40 s of a processor (security review, 8 Dec 2026).
MAX_OPENERS = 8


@dataclass
class Found:
    """One promise in a text."""
    quote: str               # the exact words, as they are in the text
    start: int               # where the quote starts in the text
    end: int                 # and ends
    action: str              # the promise in a few words: "send Sam the deck"
    due: str | None = None   # an ISO date, when a time was said
    due_hint: str = ""       # the words that said when: "by Friday"
    person: str = ""         # who it was to, when that can be told
    kind: str = "said"       # "said": their own words; "next_step": their next step in a meeting's notes
    cut_left: bool = False   # the quote starts inside a longer sentence
    cut_right: bool = False  # the quote stops before the sentence does
    key: str = ""            # what makes two the same promise (promise_key)
    pattern: str = ""        # what "Not a promise" remembers (pattern_of)
    extra: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return asdict(self)


# ── text helpers ─────────────────────────────────────────────────────────────

_APOS = {"’": "'", "‘": "'", "ʼ": "'", "`": "'"}


def _low(text: str) -> str:
    """Lower case with straight apostrophes, the same length as ``text`` so
    every position found in it is a position in the original words."""
    out = []
    for c in text:
        c = _APOS.get(c, c)
        lc = c.lower()
        out.append(lc if len(lc) == 1 else c)
    return "".join(out)


def _fold(text) -> str:
    """Lower case, accents off, letters and digits only, single spaces."""
    base = unicodedata.normalize("NFKD", _low(str(text or "")))
    base = "".join(c for c in base if not unicodedata.combining(c))
    return " ".join(re.findall(r"[a-z0-9]+", base))


_SENT_BREAK = re.compile(r"[.!?…]+[\"'”’)\]]*(?=\s|$)|\n+|;\s")


def sentences(text: str) -> list[tuple[int, int]]:
    """(start, end) of each sentence: split after . ! ? and at line breaks
    and semicolons, each trimmed of the spaces around it."""
    out, pos = [], 0
    for m in _SENT_BREAK.finditer(text):
        end = m.end() if text[m.start()] not in "\n;" else m.start()
        _add_span(text, pos, end, out)
        pos = m.end()
    _add_span(text, pos, len(text), out)
    return out


def _add_span(text, a, b, out):
    while a < b and text[a].isspace():
        a += 1
    while b > a and text[b - 1].isspace():
        b -= 1
    if b > a:
        out.append((a, b))


_WORD = re.compile(r"[a-z0-9]+(?:'[a-z]+)?")


def _words_at(low: str, start: int, end: int) -> list[tuple[str, int, int]]:
    return [(m.group(0), m.start() + start, m.end() + start) for m in _WORD.finditer(low[start:end])]


# ── dates ────────────────────────────────────────────────────────────────────

_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_WEEKDAY_SHORT = {"mon": 0, "tue": 1, "tues": 1, "wed": 2, "weds": 2, "thu": 3, "thur": 3, "thurs": 3,
                  "fri": 4, "sat": 5, "sun": 6}
_MONTHS = ("january", "february", "march", "april", "may", "june", "july", "august", "september",
           "october", "november", "december")
_MONTH_SHORT = {m[:3]: i for i, m in enumerate(_MONTHS)}
_MONTH_SHORT["sept"] = 8
_NUMBERS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
            "eight": 8, "nine": 9, "ten": 10, "couple": 2, "few": 3, "several": 4}

_DAY = r"(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday|mon|tues?|weds?|thu(?:rs?)?|fri|sat|sun)"
_MONTH = (r"(?:january|february|march|april|may|june|july|august|september|october|november|december|"
          r"jan|feb|mar|apr|jun|jul|aug|sept?|oct|nov|dec)")
_ORD = r"(\d{1,2})(?:st|nd|rd|th)?"


def _friday(d: date, weeks: int = 0) -> date:
    """The Friday of the week ``d`` is in (Monday to Sunday), ``weeks`` on.
    On a Saturday or Sunday "this week" is over, so it is next week's."""
    monday = d - timedelta(days=d.weekday())
    if d.weekday() >= 5 and weeks == 0:
        weeks = 1
    return monday + timedelta(days=4 + 7 * weeks)


def _month_end(d: date) -> date:
    nxt = (d.replace(day=1) + timedelta(days=32)).replace(day=1)
    return nxt - timedelta(days=1)


def _weekday_date(today: date, wd: int, mode: str) -> date:
    """``mode``: "" (the next one, today counts), "this" (this week's, or the
    next one when it has passed), "next" (the one in next calendar week)."""
    if mode == "next":
        monday = today - timedelta(days=today.weekday()) + timedelta(days=7)
        return monday + timedelta(days=wd)
    ahead = (wd - today.weekday()) % 7
    if ahead == 0 and mode != "this":
        ahead = 7                      # "by Monday", said on a Monday, is next Monday
    return today + timedelta(days=ahead)


def _explicit(day: int, month: int, today: date) -> date | None:
    for year in (today.year, today.year + 1):
        try:
            d = date(year, month, day)
        except ValueError:
            return None
        if d >= today - timedelta(days=1):
            return d
    return None


# (pattern, function(match, today) -> date or None). Most precise first: the
# first that matches in the sentence is the one used.
def _date_rules():
    rules = []

    def add(pattern, fn):
        rules.append((re.compile(pattern), fn))

    add(rf"\b(?:on |by |before |until |till )?(?:the )?{_ORD}(?: of)? ({_MONTH})\b",
        lambda m, t: _explicit(int(m.group(1)), _month_index(m.group(2)), t))
    add(rf"\b(?:on |by |before |until |till )?({_MONTH}) (?:the )?{_ORD}\b(?! (?:am|pm|o'clock))",
        lambda m, t: _explicit(int(m.group(2)), _month_index(m.group(1)), t))
    add(r"\b(?:on |by |before |until |till )the (\d{1,2})(?:st|nd|rd|th)\b",
        lambda m, t: _day_of_month(int(m.group(1)), t))
    add(r"\bthe day after tomorrow\b", lambda m, t: t + timedelta(days=2))
    add(r"\b(?:first thing )?(?:tomorrow|tmrw|tmr)\b", lambda m, t: t + timedelta(days=1))
    add(rf"\b(?:(?:the )?end of (?:the )?(?:day|play|business)|eod|cob|close of (?:business|play)) (?:on )?({_DAY})\b",
        lambda m, t: _weekday_date(t, _day_index(m.group(1)), ""))
    add(r"\b(?:(?:by |before |at )?(?:the )?end of (?:the )?(?:day|play|business)|end of today|eod|cob|"
        r"close of (?:business|play)|tonight|this (?:morning|afternoon|evening)|later today|today|"
        r"by lunch(?:time)?|before lunch|after lunch|in an hour|in (?:a|\d+) (?:few )?(?:minutes?|mins?|hours?)|"
        r"asap|as soon as (?:possible|i can)|right away|straight away|right now|shortly|in a bit)\b",
        lambda m, t: t)
    add(rf"\b(?:on |by |before )?({_DAY}) (?:of )?next week\b",
        lambda m, t: _weekday_date(t, _day_index(m.group(1)), "next"))
    add(r"\b(?:by |before |at )?(?:the )?end of next week\b", lambda m, t: _friday(t, 1))
    add(r"\b(?:by |before |at )?(?:the )?end of (?:the |this )?week\b|\beow\b", lambda m, t: _friday(t, 0))
    add(r"\b(?:early |the start of |the beginning of )?next week\b",
        lambda m, t: t - timedelta(days=t.weekday()) + timedelta(days=7))
    add(r"\b(?:later )?this week\b|\bin the next (?:few|couple of) days\b",
        lambda m, t: _friday(t, 0) if not m.group(0).startswith("in the next") else t + timedelta(days=3))
    add(r"\bnext weekend\b",
        lambda m, t: t - timedelta(days=t.weekday()) + timedelta(days=12))
    add(r"\b(?:this|over the|at the) weekend\b",
        lambda m, t: t if t.weekday() >= 5 else t + timedelta(days=5 - t.weekday()))
    add(rf"\b(?:(this|next|on|by|before|until|till) )?({_DAY})\b(?:'s)?",
        lambda m, t: _weekday_date(t, _day_index(m.group(2)), (m.group(1) or "") if m.group(1) in ("this", "next") else ""))
    add(r"\b(?:by |before |at )?(?:the )?end of next month\b",
        lambda m, t: _month_end((t.replace(day=1) + timedelta(days=32)).replace(day=1)))
    add(r"\b(?:by |before |at )?(?:the )?end of (?:the |this )?month\b|\bmonth[- ]end\b|\beom\b",
        lambda m, t: _month_end(t))
    add(r"\b(?:early |the start of |the beginning of )?next month\b",
        lambda m, t: (t.replace(day=1) + timedelta(days=32)).replace(day=1))
    add(r"\b(?:in|within) (?:the next )?(a|an|one|two|three|four|five|six|seven|eight|nine|ten|a couple of|"
        r"a few|couple of|few|\d+) (?:working |business )?(day|week|month)s?\b",
        lambda m, t: t + timedelta(days=_count(m.group(1)) * {"day": 1, "week": 7, "month": 30}[m.group(2)]))
    add(r"\b(?:in|within) a fortnight\b", lambda m, t: t + timedelta(days=14))
    add(rf"\b(?:in|by|before|until|till) ({_MONTH})\b(?! \d)",
        lambda m, t: _month_start(_month_index(m.group(1)), t))
    return rules


def _month_index(word: str) -> int:
    word = word.lower()
    if word in _MONTHS:
        return _MONTHS.index(word) + 1
    return _MONTH_SHORT.get(word[:4] if word.startswith("sept") else word[:3], 0) + 1


def _day_index(word: str) -> int:
    word = word.lower()
    if word in _WEEKDAYS:
        return _WEEKDAYS.index(word)
    return _WEEKDAY_SHORT.get(word, 0)


def _day_of_month(day: int, today: date) -> date | None:
    if not 1 <= day <= 31:
        return None
    month, year = today.month, today.year
    for _ in range(3):
        try:
            d = date(year, month, day)
            if d >= today:
                return d
        except ValueError:
            pass
        month += 1
        if month > 12:
            month, year = 1, year + 1
    return None


def _month_start(month: int, today: date) -> date:
    year = today.year if month >= today.month else today.year + 1
    return date(year, month, 1)


def _count(word: str) -> int:
    w = word.lower().replace("a couple of", "couple").replace("couple of", "couple").replace("a few", "few")
    return int(w) if w.isdigit() else _NUMBERS.get(w.split()[-1], 1)


_DATE_RULES = _date_rules()
# Words of time that are not a date: kept as the hint, with no date.
_VAGUE = re.compile(r"\b(?:soon|later on|later|at some point|sometime|when i can|when i get a (?:chance|minute))\b")
# A word that looks like a weekday but is a name or a thing ("Sun" the newspaper is rare; "May" is a month
# only after in/by, handled by the month rule).
_NOT_A_DAY_AFTER = re.compile(r"^\s*(?:night|nights|mornings?|afternoons?)\b")


def due_from(text: str, said_at: datetime | date | None, low: str | None = None) -> tuple[str | None, str]:
    """(ISO date or None, the words that said when) from a sentence, counted
    from when it was said. ("", "") when no time is said."""
    if said_at is None:
        return None, ""
    today = said_at.date() if isinstance(said_at, datetime) else said_at
    low = low if low is not None else _low(text)
    best = None
    for pattern, fn in _DATE_RULES:
        m = pattern.search(low)
        if not m:
            continue
        try:
            d = fn(m, today)
        except (ValueError, KeyError, IndexError):
            d = None
        if d is None:
            continue
        best = (d, m)
        break
    if best:
        d, m = best
        hint = text[m.start():m.end()].strip()
        return d.isoformat(), hint
    v = _VAGUE.search(low)
    if v:
        return None, text[v.start():v.end()].strip()
    return None, ""


# ── the English rules ────────────────────────────────────────────────────────

# Verbs that do something. A promise needs one of these (or a phrase below)
# straight after its opener and any adverbs.
_EN_VERBS = frozenset("""
send resend email e-mail mail text message whatsapp dm call ring phone ping slack share forward fwd book
rebook schedule reschedule arrange organise organize order buy pay repay transfer invoice bill refund write
rewrite draft redraft prepare prep review read proofread check double-check recheck confirm verify update fix
finish finalise finalize complete deliver submit file sign countersign print scan post upload publish chase
contact introduce invite reply respond answer test add create cook bake clean tidy wash return renew cancel
discuss raise mention research investigate install deploy merge push ship release collect fetch remind help
cover lend nudge email send sort handle bring grab cc pop buzz whip knock plan host attend walk feed water
mow empty iron hoover vacuum assemble paint repair replace register apply record own pack unpack mend wrap
hang charge sweep weed defrost hoover reboot restart upgrade refill refuel tax insure post clear
""".split())
# Verbs that need a particular word after them to be a promise (checked by _phrase_ok).
_EN_SPECIAL = frozenset("""
get take make look have put deal drop pick give shoot tell ask let keep talk speak chat come follow reach
circle loop copy be go start work run find figure move set dig hand do fill top back
""".split())

_EN_ADVERBS = frozenset("""
definitely also just quickly then now first actually absolutely certainly totally still personally happily
gladly def defo literally really sure surely straight right immediately promptly properly double then
""".split())
_EN_HEDGES = frozenset("""
probably maybe perhaps possibly hopefully likely try attempt might may could would should guess think
""".split())
_EN_HABIT = frozenset("always usually often sometimes normally typically generally ever never".split())

_EN_PRONOUN_OBJECTS = frozenset("you him her them it that this these those me us everyone everybody".split())
_EN_DETERMINERS = frozenset("the a an some your our my his her their those these this that any all".split())

# Openers. Group "who": i (the person), we (their team), none (no subject: "will send tonight").
_EN_OPENERS = re.compile(
    r"\b(?P<i>i'll|i will|i shall|i'm going to|i am going to|i'm gonna|i am gonna|im going to|i'm gonna)\b"
    r"|\b(?P<letme>let me)\b"
    r"|\b(?P<remind>remind me to)\b"
    r"|\b(?P<we>we'll|we will|we're going to|we are going to)\b"
    r"|\b(?P<leave>leave (?:it|that|this|them) with me)\b"
    r"|\b(?P<onit>i'm on it|i am on it|i'm on the case)\b"
    r"|\b(?P<promise>i promise(?: to| i'll| i will| that i'll| that i will)?)\b"
    r"|\b(?P<prog>i'm|i am) (?P<ing>[a-z]+ing)\b"
)
# The sentence's own start, for a promise with no subject ("Will send it tonight").
_EN_BARE = re.compile(r"^(?:(?:ok(?:ay)?|sure|yes|yep|yeah|thanks|thank you|cheers|great|perfect|no problem|"
                      r"no worries|of course|absolutely|cool|sounds good|got it|understood)[,.!]?\s+)?"
                      r"(?P<bare>will|gonna|going to)\s")

# What a "let me" says in the moment rather than for later: never a loose end
# on its own, only with a time ("let me check and come back to you tomorrow").
_EN_LETME_NOW = frozenset("""
know think see be explain tell say show share introduce start begin go guess clarify rephrase repeat
summarise summarize recap jump stop pull put pause screen just quickly check ask look try remember
understand finish interrupt add answer correct read find grab open bring scroll
""".split())
# A "let me" that is a promise whatever follows.
_EN_LETME_LATER = re.compile(r"^(?:get back|come back|follow up|circle back|look into|dig into|find out|"
                             r"chase|send|email|forward|book|schedule|arrange|set up|put together|draft|"
                             r"write up|loop|ping|confirm|double-check|check with|check on|check and|"
                             r"look and|have a look and|take a look and|sort|organise|organize|get you|"
                             r"get that|get this|get it to)\b")

# Things said in a meeting about the meeting itself.
_EN_IN_THE_MOMENT = re.compile(
    r"^(?:share (?:my|the|a) screen|stop sharing|go first|go next|start(?: with| by| sharing| us off| things off)?$|"
    r"start (?:with|by|sharing|us off|things off)|kick (?:us )?off|kick things off|"
    r"hand (?:it )?over|pass (?:it )?(?:over|on|back)|let you go|let you get back|leave it there|"
    r"leave you to it|wrap (?:it |this |things )?up|recap|mute|unmute|drop off now|drop off$|hop off|"
    r"jump off|jump in|admit|keep (?:it|this) (?:short|brief|quick)|be (?:quick|brief|honest|frank)|"
    r"take notes|take you through|walk you through|show you|bring (?:it|that|this) up on|"
    r"put (?:it|that|this) in the chat|post (?:it|that|this|a link) in the chat|start recording|"
    r"stop recording|record this|see you|talk to you|speak to you|chat to you|catch you|tell you what|"
    r"tell you a|tell you the truth|tell you something|tell you this|give you an example|"
    r"give it a go|give it a try|give it a shot|call it (?:a day|a night|quits|even|done)|"
    r"(?:put|post|drop|paste|share|stick|chuck|pop|type|add) (?:[a-z']+ ){0,3}(?:in|into|on) the chat)\b")

# Words after a promise that make it a maybe: "I'll send it if I have time".
_EN_HEDGE_TAIL = re.compile(
    r"\b(?:if i (?:can|could|have (?:the )?time|get (?:a|the) (?:chance|minute|moment)|remember|get round to it|"
    r"get around to it|manage)|if (?:possible|needed|necessary|required|you (?:want|like|need|prefer|'d like|"
    r"would like))|if it helps|if that helps|if there's time|if there is time|or maybe|or not|maybe|"
    r"perhaps|probably|possibly|hopefully|at some point|one day|someday|some day|eventually)\b")
# Words before the opener that make it a question, a maybe, a condition or someone else's report.
_EN_COND_HEAD = re.compile(r"\b(?:if|unless|in case|whether|what if|imagine|suppose|supposing)\b")
_EN_HEDGE_HEAD = re.compile(
    r"\b(?:if|unless|in case|whether|maybe|perhaps|probably|possibly|hopefully|i think|i'm thinking|"
    r"i am thinking|thinking|i guess|i suppose|"
    r"i doubt|i don't think|i dont think|i'm not sure|not sure|i wonder|wondering|i hope|i wish|i'd|i would|"
    r"i might|i may|i could|i should|might|what if|i wasn't|i didn't|i said i'd|i was going to|was gonna|"
    r"i'm not|i am not|i never|i won't|i wont|maybe i'll|imagine)\b")
_EN_QUESTION_START = re.compile(
    r"^(?:(?:so|and|but|ok(?:ay)?|hey|well|sorry),?\s+)?(?:(?:shall|should|can|could|would|will|do|did|am|may|"
    r"might|must|have) (?:i|we)\b|(?:what|when|where|why|how|who|which) (?:shall|should|can|could|would|will|"
    r"do|did|am|is|are|have) (?:i|we)\b|(?:want|need) me to\b|do you want me to\b)")
# A polite tag after the promise ("I'll send it tomorrow, is that OK?") does not make it a question.
_EN_POLITE_TAG = re.compile(
    r",\s*(?:is that (?:ok(?:ay)?|alright|all right|good|fine)|does that (?:work|suit)|sound good|"
    r"ok(?:ay)?|alright|right|yeah|works for you|good with you|if that's ok(?:ay)?|hope that's ok(?:ay)?|"
    r"how does that sound|is that cool)\s*\?\s*$")
# Someone else is saying it: "Sam said I'll need", "he told me I'll be".
_EN_REPORTED = re.compile(
    r"(?<!as )(?<!As )\b(?:he|she|they|you|someone|everyone|people|[A-Z][a-z]+)(?:'s)? (?:said|says|told me|tells me|thinks|"
    r"thought|reckons|reckoned|mentioned|asked|asks|wants to know|wanted to know|hopes|hoped|wonders|"
    r"wondered|expects|expected|assumes|assumed)\b")
_EN_SAID_AFTER = re.compile(
    r"[\"\u201d'\u2019],?\s+(?:said|says|asked|replied|added|wrote|whispered|shouted|promised|insisted)\s+(?!i\b)"
    r"|,\s*(?:he|she|they|you|[a-z]+) (?:said|says|replied|added|promised|insisted|told me)\b(?<!i said)(?<!i says)")
_EN_SELF_QUOTE = re.compile(r"\bi (?:said|told (?:him|her|them|you|[a-z]+)|promised|wrote|replied|answered)"
                            r"(?: to (?:him|her|them|[a-z]+))?[,:]?\s*$")
# Already done, later in the same text: "Actually, I've just sent it."
_EN_DONE = re.compile(
    r"\b(?:(?:i've|i have|i'd|i had) (?:just |now |already )?(?:sent|emailed|forwarded|shared|booked|paid|"
    r"ordered|done|finished|fixed|updated|submitted|posted|called|rung|phoned|texted|messaged|spoken|talked|"
    r"replied|signed|uploaded|scheduled|arranged|added|written|drafted|reviewed|read|checked|confirmed|"
    r"sorted|cancelled|canceled|returned|renewed|bought|picked|dropped|delivered|got|handled|dealt|"
    r"organised|organized|chased|introduced|invited|answered|tested|merged|deployed|pushed|shipped|"
    r"released|printed|scanned|filed|cooked|cleaned|made|put|looked|followed|reached|let|told|asked)"
    r"|i (?:just |already )?(?:sent|emailed|forwarded|shared|booked|paid|ordered|did|finished|fixed|updated|"
    r"submitted|posted|called|rang|phoned|texted|messaged|spoke|talked|replied|signed|uploaded|scheduled|"
    r"arranged|added|wrote|drafted|reviewed|read|checked|confirmed|sorted|cancelled|canceled|returned|"
    r"renewed|bought|picked|dropped|delivered|got back|handled|dealt|organised|organized|chased|introduced|"
    r"invited|answered|tested|merged|deployed|pushed|shipped|released|printed|scanned|filed|cooked|cleaned|"
    r"made|put|looked into|followed up|reached out|let|told|asked)|here'?s|here is|here are|attached(?: is| are)?"
    r"|please find attached|as promised|just sent|already sent|all done|done and dusted|that's done|it's done|"
    r"now sent|sorted now)\b")
_EN_STORY = re.compile(r"\b(?:once upon a time|chapter (?:one|two|three|\d+)|the end\.?$|happily ever after|"
                       r"verse (?:one|two|\d)|chorus|bridge:|lyrics|stanza)\b")
_EN_THIRD_SAID = re.compile(r"[\"”’],? (?:said|says|asked|replied|whispered|shouted|cried|"
                            r"answered) (?:he|she|they|the [a-z]+|[A-Z][a-z]+)\b", re.IGNORECASE)

# Words that open a dictation by greeting someone: "Hi Sam,".
_EN_GREETING = re.compile(r"^\s*(?i:hi|hiya|hey|hello|dear|morning|good morning|afternoon|good afternoon|"
                          r"evening|good evening|thanks|thank you|cheers|yo|howdy)[,!]?\s+"
                          r"(?P<name>[A-Z][a-zA-Z'\-]+(?:\s[A-Z][a-zA-Z'\-]+)?)\s*[,!.\n:-]", re.UNICODE)
_EN_GREETING_HEAD = re.compile(r"^\s*(?i:hi|hiya|hey|hello|dear|morning|good morning|afternoon|good afternoon|"
                               r"evening|good evening|thanks|thank you|cheers|yo|howdy)[,!]?(?:\s+[A-Z][\w'\-]+){0,2}"
                               r"\s*[,!.:\-]\s*")
_EN_NAME_COMMA = re.compile(r"^\s*(?P<name>[A-Z][a-zA-Z'\-]+),\s")
# Verbs and words after which a name is who the promise is to: "send Sam", "get back to Priya".
_EN_TO_PERSON = re.compile(
    r"\b(?i:send|email|e-mail|mail|text|message|whatsapp|call|ring|phone|ping|slack|tell|ask|remind|introduce|"
    r"invite|pay|repay|thank|update|cc|nudge|chase|buzz|contact|forward(?: it| this| that)? to|write to|"
    r"reply to|respond to|get back to|come back to|circle back with|follow up with|reach out to|speak to|"
    r"speak with|talk to|talk with|chat with|chat to|check with|check in with|meet|meet with|help|"
    r"give|shoot|drop|let|keep|loop in|copy in|to|with|for)\s+(?P<name>[A-Z][a-zA-Z'\-]+(?:\s[A-Z][a-zA-Z'\-]+)?)")
_FAMILY = {"mum": "Mum", "mom": "Mom", "dad": "Dad", "mam": "Mam", "nan": "Nan", "nana": "Nana",
           "gran": "Gran", "granny": "Granny", "grandma": "Grandma", "grandad": "Grandad",
           "grandpa": "Grandpa"}
_EN_FAMILY_TO = re.compile(r"\b(?:send|text|message|call|ring|phone|tell|ask|remind|pay|help|visit|give|"
                           r"get back to|to|with|for)\s+(?:my\s+)?(?P<fam>mum|mom|dad|mam|nan|nana|gran|"
                           r"granny|grandma|grandad|grandpa)\b")
# Capitalised words that are not people.
_NOT_NAMES = frozenset("""
i i'm i'll i've i'd monday tuesday wednesday thursday friday saturday sunday mon tue tues wed thu thur thurs
fri sat sun january february march april may june july august september october november december jan feb
mar apr jun jul aug sep sept oct nov dec today tomorrow tonight english french spanish german ok okay
zoom slack teams google gmail outlook excel word powerpoint keynote notion jira github figma docs drive
dropbox whatsapp linkedin twitter facebook instagram youtube apple microsoft amazon uber airbnb monzo paypal
christmas easter friday's monday's eod eow asap pdf pr qa hr ceo cto cfo ai api it the a an and but so
yes yeah no hi hey hello dear thanks thank cheers sure great perfect sorry absolutely cool right well also
waffler mac windows iphone ipad london paris new york
""".split())

# Content words left out of a promise's key: they say nothing about what was promised.
_KEY_STOP = frozenset("""
i i'll will shall going to gonna let me we we'll you your yours him her them their they it its it's that
this these those the a an some any all of on in at by for with from up out over back about into onto off
and or but so then just also now later today tonight tomorrow week weeks month months day days next this
end monday tuesday wednesday thursday friday saturday sunday morning afternoon evening asap soon before
after until till first thing make sure get got do done definitely quickly really sure please ok okay
again around round there here my our one two three
""".split())

# What a later text says when a promise was kept ("Here's the deck", "I've sent it").
_KEPT_WORDS = _EN_DONE


@dataclass(frozen=True)
class Rules:
    """One language's way of finding promises. ``find`` is the only entry."""
    lang: str

    def find(self, text: str, said_at=None, source: str = "dictation") -> list[Found]:
        raise NotImplementedError


class English(Rules):
    def __init__(self):
        object.__setattr__(self, "lang", "en")

    # ── the verb after the opener ────────────────────────────────────────────
    def _verb_phrase(self, words: list, i: int, who: str) -> tuple[int, str] | None:
        """Where the verb is in ``words`` (from index i, after the opener) and
        the phrase it starts, or None when what follows is not a promise."""
        n = len(words)
        # Fillers between the opener and the verb.
        while i < n and words[i][0] in _EN_ADVERBS:
            i += 1
        if i >= n:
            return None
        w = words[i][0]
        if w in _EN_HEDGES or w in _EN_HABIT or w in ("not", "no"):
            return None
        if w in ("go", "come") and i + 2 < n and words[i + 1][0] in ("ahead", "and"):
            j = i + (3 if words[i + 1][0] == "ahead" and words[i + 2][0] == "and" else 2)
            if j < n:
                i, w = j, words[j][0]
        nxt = [x[0] for x in words[i + 1:i + 7]]
        rest = " ".join([w] + nxt)
        if _EN_IN_THE_MOMENT.match(rest):
            return None
        # "I'll be sending", "I'll be dropping the samples off": the -ing is read
        # as the plain verb ("send", "drop the samples off") and judged the same way.
        if w == "be" and nxt and nxt[0].endswith("ing") and len(nxt[0]) > 4:
            base = _base_of(nxt[0])
            if base:
                w, nxt = base, nxt[1:]
                rest = " ".join([w] + nxt)
                if _EN_IN_THE_MOMENT.match(rest):
                    return None
        if w in _EN_VERBS:
            if w == "plan" and nxt[:1] in (["to"], ["on"]):
                return None                        # "I'll plan to" is a maybe
            if w == "attend" and not nxt:
                return None
            return i, rest
        if w in _EN_SPECIAL and w != "be" and self._phrase_ok(w, nxt, words, i):
            return i, rest
        if w == "be" and self._phrase_ok(w, nxt, words, i):
            return i, rest
        return None

    def _phrase_ok(self, w: str, nxt: list, words: list, i: int) -> bool:
        a = nxt[0] if nxt else ""
        b = nxt[1] if len(nxt) > 1 else ""
        c = nxt[2] if len(nxt) > 2 else ""
        if w == "be":
            return a == "in" and b == "touch"
        if w == "get":
            if a in ("back", "round", "around", "onto", "on") and (a != "on" or b in ("it", "with", "to")):
                return True
            if a == "in" and b == "touch":
                return True
            if a in ("going", "there", "home", "in", "out", "over", "ready", "used", "lost", "better", "up",
                     "off", "married", "dressed", "started", "away", "by", "through", "it", "what", "why",
                     "the", "a", "an", "to"):
                if a == "it" and b in ("to", "over", "done", "sorted", "fixed", "sent", "back", "across",
                                       "signed", "finished", "booked", "ready"):
                    return True
                if a in ("the", "a", "an") and b and b not in ("chance", "feeling", "sense", "impression",
                                                                "idea", "point", "message", "hang", "train",
                                                                "bus", "tube", "flight", "plane", "taxi",
                                                                "cab", "uber", "lift"):
                    return True
                if a == "to" and b in ("it", "that", "this", "work"):
                    return b != "work"
                return False
            return a in _EN_PRONOUN_OBJECTS or a in _EN_DETERMINERS or a.isdigit() or bool(a)
        if w == "take":
            phrase = " ".join(nxt[:3])
            if a in ("the", "it", "them", "those", "these", "your", "my", "our", "his", "her", "that", "this") \
                    and "as" not in nxt[:4] and any(x in ("out", "back", "down", "round", "over", "in", "up", "to",
                                                          "into") for x in nxt[1:5]):
                return True
            return bool(re.match(r"^(?:a look|care of|charge of|it from here|that from here|this from here|"
                                 r"ownership|that on|this on|it on|the lead|a stab|a first pass|a pass)\b", phrase))
        if w == "make":
            if a in ("it", "do", "sense", "peace", "up", "out", "friends", "fun", "way"):
                return a == "it" and b == "happen"
            if a == "a" and b in ("note", "decision", "point", "difference", "mess", "joke", "start"):
                return b == "start" and c in ("on", "with")
            return a in ("sure", "time", "dinner", "lunch", "breakfast", "tea", "coffee", "changes", "edits",
                         "copies", "the", "a", "an", "some", "those", "these", "arrangements", "calls",
                         "contact", "space", "room", "it", "your", "our", "his", "her", "them")
        if w == "look":
            return a in ("into", "at", "over", "through", "for", "up", "after", "in")
        if w == "have":
            if a in ("a", "another") and b in ("look", "chat", "word", "think", "dig", "go", "quick", "proper",
                                              "closer", "good", "better", "second", "first"):
                return b in ("look", "chat", "word", "dig") or (c in ("look", "chat", "word", "dig"))
            window = nxt[:6]
            return any(x in ("done", "ready", "finished", "sorted", "over", "sent", "back", "drafted", "booked",
                             "fixed", "signed", "printed", "written", "completed") for x in window) or \
                ("to" in window and window[window.index("to") + 1:window.index("to") + 2] in (["you"], ["them"], ["him"], ["her"]))
        if w == "put":
            if a in ("together", "in", "up") and b not in ("with",):
                return True
            if a in ("it", "that", "this", "them", "the", "a", "an", "some", "those", "these", "your"):
                return any(x in ("in", "on", "into", "up", "through", "together", "forward", "out", "down")
                           for x in nxt[1:6]) and "bluntly" not in nxt and "simply" not in nxt
            return False
        if w == "deal":
            return a == "with"
        if w == "drop":
            if a in ("off",):
                return bool(b) and b not in ("now", "the", "here", "soon", "early", "in")
            if a in ("out", "it", "dead", "everything"):
                return False
            return a in ("you", "him", "her", "them", "a", "the", "it", "round", "by", "over", "in", "some") \
                or a.istitle()
        if w == "pick":
            return a == "up" or (a in ("you", "him", "her", "them", "it", "the", "those", "these") and
                                 "up" in nxt[1:4])
        if w == "give":
            return bool(re.match(r"^(?:you|him|her|them|[a-z]+) (?:a|an) (?:call|ring|bell|shout|buzz|update|"
                                 r"heads up|hand|lift|nudge|reply|answer|tour|demo|copy|bell)\b",
                                 " ".join(nxt[:4]))) or a in ("it", "them", "back") and b in ("to", "back")
        if w == "shoot":
            return " ".join(nxt[1:3]) in ("an email", "a message", "a text", "a note", "a line", "an invite") or \
                " ".join(nxt[:2]) in ("an email", "a message", "a text", "a note", "a line", "an invite", "it over")
        if w == "tell":
            if a == "you":
                return b in ("later", "when", "tomorrow", "tonight", "after", "once", "all", "more", "how")
            return a in ("him", "her", "them", "everyone", "the") or (bool(a) and a not in ("a", "an"))
        if w == "ask":
            if a == "you":
                return False
            return a in ("him", "her", "them", "around", "the", "about", "if", "whether", "for", "my", "our") or bool(a)
        if w == "let":
            return a in ("you", "him", "her", "them", "everyone", "everybody", "the", "people") and \
                ("know" in nxt[1:4])
        if w == "keep":
            return (a in ("you", "him", "her", "them", "everyone", "everybody", "the", "people") and
                    any(x in ("posted", "updated", "informed", "loop", "picture") for x in nxt[1:5])) or \
                (a == "an" and b == "eye")
        if w in ("talk", "speak", "chat"):
            return a in ("to", "with") and b not in ("you", "") and not (b == "you" or c in ("later", "soon"))
        if w == "come":
            return a == "back" and b in ("to", "on", "with")
        if w == "follow":
            return a == "up" or (a == "through" and b in ("on", "with"))
        if w == "reach":
            return a == "out"
        if w == "circle":
            return a == "back"
        if w == "loop":
            return a in ("in", "you", "him", "her", "them") or bool(a)
        if w == "copy":
            return a in ("you", "him", "her", "them") and b == "in"
        if w == "go":
            return a in ("through", "over") and b in ("it", "the", "them", "that", "this", "your", "everything")
        if w == "start":
            return a in ("on", "working", "drafting", "writing", "preparing", "looking")
        if w == "work":
            return a == "on" and b in ("it", "that", "this", "the", "them", "your", "a", "an", "those")
        if w == "run":
            return (a in ("it", "this", "that", "them") and b in ("by", "past")) or (a == "the" and b == "numbers")
        if w == "find":
            return a in ("out", "a", "an", "someone", "somebody", "time", "the") and not (a == "the" and b in ("time",))
        if w == "figure":
            return a == "out"
        if w == "move":
            return a in ("it", "the", "that", "this", "them") and any(x in ("to", "forward") for x in nxt[1:4])
        if w == "set":
            return a == "up" or (a in ("it", "that", "this", "them", "a", "the") and "up" in nxt[1:4]) or \
                (a in ("a", "an", "the") and b in ("alarm", "reminder", "date", "time", "agenda", "deadline",
                                                     "budget", "price", "table", "timer"))
        if w == "dig":
            return a in ("into", "out", "up", "in")
        if w == "hand":
            return a == "in" or (a in ("it", "them", "that") and b == "in")
        if w == "do":
            if a in ("my", "our") and b == "best" or a in ("what", "whatever", "anything", "so", "well", "nothing",
                                                          "that's", "fine", "without", "it's"):
                return False
            return a in ("it", "that", "this", "the", "a", "an", "some", "those", "these", "your", "his", "her",
                         "them", "both", "all", "everything") or a in ("my", "our") and b != "best"
        if w == "fill":
            return a in ("in", "out", "up") or (a in ("it", "that", "this", "the", "them") and
                                                any(x in ("in", "out", "up") for x in nxt[1:4]))
        if w == "top":
            return a == "up" or (a in ("it", "the", "them") and "up" in nxt[1:4])
        if w == "back":
            return a == "up" or (a in ("it", "the", "them", "everything") and "up" in nxt[1:4])
        return False

    # ── one sentence ─────────────────────────────────────────────────────────
    def _in_quotes(self, text: str, start: int, pos: int) -> bool:
        """Is ``pos`` inside quotation marks that open in this sentence?"""
        before = text[start:pos]
        curly = before.count("“") - before.count("”")
        straight = before.count('"')
        return curly > 0 or straight % 2 == 1

    def _one(self, text: str, low: str, a: int, b: int, said_at, source: str) -> Found | None:
        """The promise in one sentence (text[a:b]), or None."""
        sent_low = low[a:b]
        if not sent_low.strip():
            return None
        if sent_low.rstrip().endswith("?") and not _EN_POLITE_TAG.search(sent_low):
            return None                                    # a question
        if _EN_QUESTION_START.match(sent_low):
            return None
        bare = _EN_BARE.match(sent_low)
        if bare is not None:
            got = self._at(text, low, a, b, said_at, source, "none", a + bare.start("bare"), a + bare.end("bare"), None)
            if got is not None:
                return got
        for tried, m in enumerate(_EN_OPENERS.finditer(sent_low)):
            if tried >= MAX_OPENERS:
                break                                      # each one reads the rest of the sentence
            who = next(k for k in ("i", "letme", "remind", "we", "leave", "onit", "promise", "prog") if m.group(k))
            got = self._at(text, low, a, b, said_at, source, who, a + m.start(), a + m.end(), m)
            if got is not None:
                return got
        return None

    def _at(self, text, low, a, b, said_at, source, who, op_start, op_end, hit) -> Found | None:
        """The promise that starts with the opener at op_start..op_end, or None."""
        sent_low = low[a:b]
        head = low[a:op_start]
        # Someone else's words: in quotation marks, unless the person is quoting themselves.
        if self._in_quotes(text, a, op_start):
            q = max(text.rfind('"', a, op_start), text.rfind("\u201c", a, op_start))
            if not _EN_SELF_QUOTE.search(low[a:q] if q > a else ""):
                return None
        if _EN_REPORTED.search(text[a:op_start]) and not _EN_SELF_QUOTE.search(head.rstrip(" \"\u201c")):
            return None
        if _EN_COND_HEAD.search(head) or _EN_HEDGE_HEAD.search(" ".join(head.split()[-6:])):
            return None                                # a condition anywhere before it; a maybe just before it
        # ... or theirs, said after it: "'I'll send it,' said Sam." / "I'll send it, he says."
        if _EN_SAID_AFTER.search(low[op_end:b]):
            return None
        words = _words_at(low, op_end, b)
        if who in ("leave", "onit"):
            verb_at = op_start
        elif who == "prog":
            ing = hit.group("ing")
            base = ing[:-3]
            known = base in _EN_VERBS or base + "e" in _EN_VERBS or base[:-1] in _EN_VERBS
            due, _hint = due_from(text[a:b], said_at, sent_low)
            if not known or not due:
                return None
            verb_at = a + hit.start("ing")
        else:
            got = self._verb_phrase(words, 0, who)
            if got is None:
                return None
            idx, _phrase = got
            verb = words[idx][0]
            verb_at = words[idx][1]
            tail_words = [w for w, _s, _e in words[idx:]]
            if who == "letme":
                later_words = ("get back" in sent_low or "let you know" in sent_low
                               or "come back to you" in sent_low or "circle back" in sent_low)
                in_moment = verb in _EN_LETME_NOW or (source != "dictation" and verb in ("have", "take", "get"))
                if in_moment and not _EN_LETME_LATER.match(" ".join(tail_words)) and not later_words:
                    if not due_from(text[a:b], said_at, sent_low)[0]:
                        return None
            if who == "we":
                if source != "dictation":
                    return None                            # in a meeting "we'll" is everyone's, not the person's
                strong = verb in ("send", "get", "follow", "share", "deliver", "confirm", "email", "call", "book",
                                  "come", "be", "let", "have", "update", "circle", "reach", "invoice", "pay",
                                  "keep", "sort", "fix", "review")
                due = due_from(text[a:b], said_at, sent_low)[0]
                if not strong or not (due or re.search(r"\b(?:get back|follow up|be in touch|let you know|"
                                                       r"keep you posted|come back to you)\b", sent_low)):
                    return None
        tail = low[verb_at:b]
        if _EN_HEDGE_TAIL.search(tail):
            return None
        if re.search(r"\b(?:never|not|no longer)\b", low[op_end:verb_at + 1]):
            return None
        return self._make(text, low, a, b, op_start, verb_at, said_at, who)

    def _make(self, text, low, a, b, op_start, verb_at, said_at, who) -> Found:
        quote_a, quote_b, cut_l, cut_r = a, b, False, False
        g = _EN_GREETING_HEAD.match(text[a:op_start])
        if g:
            quote_a = a + g.end()                          # "Hi Sam, " is not part of the promise
        if b - quote_a > QUOTE_MAX:
            left = max(quote_a, op_start - 40)
            if left > quote_a:
                sp = text.find(" ", left)
                quote_a = sp + 1 if 0 <= sp < op_start else left
                cut_l = True
            quote_b = min(b, op_start + QUOTE_MAX - 40)
            if quote_b < b:
                sp = text.rfind(" ", op_start, quote_b)
                quote_b = sp if sp > op_start else quote_b
                cut_r = True
        while quote_a < quote_b and text[quote_a].isspace():
            quote_a += 1
        while quote_b > quote_a and text[quote_b - 1].isspace():
            quote_b -= 1
        due, hint = due_from(text[a:b], said_at, low[a:b])
        action = _action_text(text, low, verb_at, b, hint)
        return Found(quote=text[quote_a:quote_b], start=quote_a, end=quote_b,
                     action=action, due=due, due_hint=hint, cut_left=cut_l, cut_right=cut_r,
                     extra={"who": who})

    # ── a whole text ─────────────────────────────────────────────────────────
    def looks_like_story(self, text: str, low: str) -> bool:
        """A story or a song dictated whole: never a list of promises."""
        if _EN_STORY.search(low):
            return True
        if len(_EN_THIRD_SAID.findall(text)) >= 2:
            return True
        lines = [ln.strip().lower() for ln in text.splitlines() if ln.strip()]
        if len(lines) >= 6:
            short = [ln for ln in lines if len(ln.split()) <= 9]
            repeated = len(lines) - len(set(lines))
            if len(short) >= 0.8 * len(lines) and repeated >= 2:
                return True
        return False

    def find(self, text: str, said_at=None, source: str = "dictation") -> list[Found]:
        if not isinstance(text, str) or not text.strip():
            return []
        text = text[:MAX_TEXT]
        low = _low(text)
        if self.looks_like_story(text, low):
            return []
        spans = sentences(text)
        greeting = person_in_greeting(text) if source == "dictation" else ""
        out: list[Found] = []
        for n, (a, b) in enumerate(spans):
            f = self._one(text, low, a, b, said_at, source)
            if f is None:
                continue
            # Done later in the same text: "Actually, I've just sent it."
            later = " ".join(low[x:y] for x, y in spans[n + 1:])
            if later and _done_matches(f.action, later):
                continue
            f.person = person_in(text[a:b]) or greeting
            f.key = promise_key(f.action, f.person)
            f.pattern = pattern_of(f.action)
            out.append(f)
            if len(out) >= MAX_FOUND:
                break
        return out


def _base_of(ing: str) -> str:
    """The plain verb of an -ing word ("sending" send, "dropping" drop,
    "making" make), when it is one of the verbs above; "" when not."""
    stem = ing[:-3]
    for cand in (stem, stem + "e", stem[:-1] if len(stem) > 2 and stem[-1] == stem[-2] else ""):
        if cand and (cand in _EN_VERBS or cand in _EN_SPECIAL):
            return cand
    return ""


def _action_text(text: str, low: str, verb_at: int, end: int, hint: str) -> str:
    """The promise in a few words, from its verb: "send Sam the deck"."""
    seg = text[verb_at:end]
    if hint:
        i = seg.lower().find(hint.lower())
        if i > 0:
            seg = seg[:i]
    seg = re.split(r"\s+(?:but|because|since|so that|although|though|while|as|and then|then)\s+|[,;:(—–]|\s-\s",
                   seg)[0]
    words = seg.split()
    words = words[:ACTION_MAX_WORDS]
    out = " ".join(words).strip(" .!?\"'”“")
    return out


def _about(action: str) -> tuple[set, set]:
    """(all the content words of a promise, those other than its own verb):
    "send the invoice" is ({send, invoic}, {invoic}), "send it" ({send}, set())."""
    want = _content(action)
    first = re.findall(r"[a-z0-9]+", _fold(action))[:1]
    verb = {_stem(first[0])} if first else set()
    return want, want - verb


def _done_matches(action: str, later_low: str) -> bool:
    """Does later text in the same dictation say this was done? When the
    promise names a thing ("send the deck") the later words must name it
    too; when it only says "send it", the same verb is enough."""
    want, nouns = _about(action)
    for m in _EN_DONE.finditer(later_low):
        got = _content(later_low[m.start():m.start() + 120])
        if (nouns and nouns & got) or (not nouns and want & got):
            return True
    return False


def _content(text: str) -> set:
    words = set()
    for w in re.findall(r"[a-z0-9]+", _fold(text)):
        if len(w) < 3 or w in _KEY_STOP or w in COMMON_PRONOUNS:
            continue
        words.add(_stem(w))
    return words


COMMON_PRONOUNS = frozenset("you him her them it its that this these those me us they we".split())


def _stem(w: str) -> str:
    """A rough stem, enough for "invoices" and "invoice", "sending", "sent" and "send"."""
    if w in _IRREGULAR:
        return _IRREGULAR[w]
    if len(w) > 5 and w.endswith("ing"):
        w = w[:-3]
    elif len(w) > 4 and w.endswith("ed"):
        w = w[:-2]
    elif len(w) > 4 and (w.endswith(("ches", "shes", "sses", "xes", "zes"))):
        w = w[:-2]
    elif len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
        w = w[:-1]
    if len(w) > 3 and w.endswith("e"):
        w = w[:-1]
    if len(w) > 3 and w[-1] == w[-2]:
        w = w[:-1]
    return w


# The past of the verbs promises use most, so "I sent it" is seen as "send".
_IRREGULAR = {"sent": "send", "paid": "pay", "made": "mak", "bought": "buy", "brought": "bring", "wrote": "writ",
              "written": "writ", "rang": "ring", "rung": "ring", "spoke": "speak", "spoken": "speak",
              "told": "tell", "got": "get", "gotten": "get", "took": "tak", "taken": "tak", "did": "do",
              "done": "do", "left": "leav", "found": "find", "gave": "giv", "given": "giv", "sold": "sell",
              "built": "build", "drove": "driv", "came": "com", "went": "go", "ran": "run", "kept": "kep",
              "met": "meet", "fed": "feed", "hung": "hang", "chose": "chos", "forgot": "forget", "lent": "lend",
              "read": "read", "put": "put", "set": "set", "let": "let", "cut": "cut", "shut": "shut"}


def _overlap(action: str, other: str) -> int:
    a = _content(action)
    if not a:
        return 0
    return len(a & _content(other))


def promise_key(action: str, person: str = "") -> str:
    """What makes two promises the same one, whatever their exact words:
    the content words of what was promised (sorted stems) and who to."""
    words = sorted(_content(action))
    return "|".join(words) + ("@" + _fold(person) if person else "")


def same_promise(key_a: str, key_b: str) -> bool:
    """True when two keys name the same promise: who it was to agrees (or is
    not known for one of them) and most of the content words are shared."""
    wa, _, pa = key_a.partition("@")
    wb, _, pb = key_b.partition("@")
    if pa and pb and pa != pb:
        return False
    sa, sb = set(filter(None, wa.split("|"))), set(filter(None, wb.split("|")))
    if not sa or not sb:
        return False
    shared = len(sa & sb)
    return shared >= 1 and shared / len(sa | sb) >= 0.5


def pattern_of(action: str) -> str:
    """What "Not a promise" remembers about a line: its first three words
    from the verb, plain, with names and numbers left out. A later line whose
    words start the same way is not offered again."""
    words = []
    for w in re.findall(r"[A-Za-z']+", action or ""):
        if w[:1].isupper() and words:
            words.append("<name>")
        else:
            words.append(_fold(w) or w.lower())
        if len(words) == 3:
            break
    return " ".join(words)


def person_in_greeting(text: str) -> str:
    """The name a dictation greets at its start ("Hi Sam,", "Dear Priya Shah,"), or ""."""
    m = _EN_GREETING.match(text or "") or _EN_NAME_COMMA.match(text or "")
    if not m:
        return ""
    name = m.group("name").strip()
    first = name.split()[0]
    if first.lower() in _NOT_NAMES or (first.lower() in COMMON_WORDS and first.lower() not in _COMMON_NAMES):
        return ""
    return name


# Names that are also everyday words: kept as names when they greet someone.
_COMMON_NAMES = frozenset("""
will mark bill grace rose jack jo amber april may june summer hope joy faith rob sue pat art ben dan tom
sam al ed max ray kim lee bob tim nick sky
""".split())


def person_in(sentence: str) -> str:
    """Who a promise is to, from its own words: "send Sam", "get back to
    Priya", "call Mum". "" when no one is named."""
    for m in _EN_TO_PERSON.finditer(sentence or ""):
        name = m.group("name")
        first = name.split()[0]
        if first.lower() in _NOT_NAMES:
            continue
        # A sentence's first word is capitalised anyway.
        if m.start("name") == 0:
            continue
        parts = [re.sub(r"['\u2019]s$", "", p) for p in name.split() if p.lower() not in _NOT_NAMES]
        if not parts:
            continue
        return " ".join(parts)
    fam = _EN_FAMILY_TO.search(_low(sentence or ""))
    if fam:
        return _FAMILY[fam.group("fam")]
    return ""


# ── which rules ──────────────────────────────────────────────────────────────

RULES: dict[str, Rules] = {"en": English()}

_EN_FUNCTION = frozenset("the and to of a i you it is that in we for on with this be have will at but not"
                         " are just so my your can me do it's i'll".split())


def looks_english(text: str) -> bool:
    words = re.findall(r"[a-z']+", _low(text or ""))
    if len(words) < 3:
        return bool(words) and all(w.isascii() for w in words)
    hits = sum(1 for w in words if w in _EN_FUNCTION)
    return hits / len(words) >= 0.12


def rules_for(lang: str | None, text: str = "") -> Rules | None:
    """The rules for a dictation's language ("en", "en-GB", "auto"), or None
    when Waffler has none for it yet (then nothing is found: never a guess)."""
    base = str(lang or "en").lower().split("-")[0].split("_")[0]
    if base in ("auto", "", "multi"):
        return RULES["en"] if looks_english(text) else None
    return RULES.get(base)


def find(text: str, said_at=None, lang: str | None = "en", source: str = "dictation") -> list[Found]:
    """The promises in ``text``, said at ``said_at``, in the person's own
    words. ``source``: "dictation" or "meeting" (a meeting's "Me" lines: in
    the moment talk about the meeting is left out, and "we'll" is not taken).
    Never raises."""
    try:
        rules = rules_for(lang, text)
        if rules is None:
            return []
        return rules.find(text, said_at, source)
    except Exception:  # noqa: BLE001 - a text it cannot read gives nothing, never an error
        return []


# ── a meeting's own next steps ───────────────────────────────────────────────

_HEAD = re.compile(r"^\s*#{1,6}\s+(.*)$")
_BULLET = re.compile(r"^\s*(?:[-*•+]|\d+[.)])\s+(.*)$")
_STEPS_HEAD = re.compile(r"next step|action|follow.?up|to.?do", re.I)
_OWNER_FIRST = re.compile(r"^\s*(?:\*\*)?(?P<who>[A-Z][\w'\- ]{0,40}?)(?:\*\*)?\s*(?::|—|–|-)\s+(?P<what>.+)$")
_OWNER_TO = re.compile(r"^\s*(?P<who>[A-Z][\w'\-]{0,30}(?: [A-Z][\w'\-]{0,30})?) (?:to|will) (?P<what>.+)$")
_OWNER_LAST = re.compile(r"^(?P<what>.+?)\s*[(\[](?:owner:\s*)?(?P<who>[A-Z][\w'\- ]{0,40})[)\]]\s*\.?$")


def next_steps(summary: str) -> list[str]:
    """The open next steps in a meeting's notes (the bullets under a heading
    such as "Next steps", "Actions" or "Follow-ups"), as written."""
    steps, inside = [], False
    for line in (summary or "").splitlines():
        h = _HEAD.match(line)
        if h:
            inside = bool(_STEPS_HEAD.search(h.group(1)))
            continue
        b = _BULLET.match(line)
        if not b or not inside:
            continue
        text = b.group(1).strip()
        if re.match(r"^\[[xX]\]", text) or (text.startswith("~~") and text.endswith("~~")):
            continue
        text = re.sub(r"^\[ \]\s*", "", text).strip()
        if text and not re.match(r"^(?:none|no (?:clear |specific )?(?:actions?|next steps?|follow[- ]?ups?))\b",
                                 text, re.I):
            steps.append(text)
    return steps


def owner_of(step: str) -> tuple[str, str]:
    """(who, what) for one next step: "Me: send the deck" is ("Me", "send the
    deck"); a step with no owner is ("", the step)."""
    s = step.strip()
    for rx in (_OWNER_FIRST, _OWNER_LAST, _OWNER_TO):
        m = rx.match(s)
        if m:
            who = m.group("who").strip().strip("*")
            what = m.group("what").strip().strip("*").strip()
            if who and what and len(who.split()) <= 3:
                return who, what
    return "", s


def my_next_steps(summary: str, my_names=(), said_at=None) -> list[Found]:
    """Next steps the notes give to the person: owned by "Me" (or "I", "You"
    as some writers put it for the owner) or by one of ``my_names`` (the name
    the person gave their own voice, or their own entry among the people).
    Each is a Found with ``kind`` "next_step" and the step as its quote."""
    mine = {"me", "i", "myself", "owner"} | {_fold(n) for n in my_names if n} | \
        {_fold(n).split()[0] for n in my_names if n and _fold(n)}
    out = []
    for step in next_steps(summary):
        who, what = owner_of(step)
        names = {_fold(x).strip() for x in re.split(r",|&|\band\b|/", who)} if who else set()
        if not names or not (names & mine):
            continue
        clean = re.sub(r"\*\*|__", "", what).strip()
        due, hint = due_from(clean, said_at)
        action = re.split(r"[,;:(]", re.sub(r"^(?:to|will)\s+", "", clean, flags=re.I))[0].strip(" .")
        if hint:
            i = action.lower().find(hint.lower())
            if i > 0:
                action = action[:i].strip(" ,.")
        person = person_in(" " + clean) or ""
        f = Found(quote=clean.rstrip(), start=0, end=0,
                  action=" ".join(action.split()[:ACTION_MAX_WORDS]), due=due, due_hint=hint,
                  person=person, kind="next_step")
        f.key = promise_key(f.action, f.person)
        f.pattern = pattern_of(f.action)
        out.append(f)
    return out


# ── kept later? ──────────────────────────────────────────────────────────────

def looks_done(action: str, person: str, later_text: str) -> str:
    """The sentence of a later text that says this promise was kept ("Here's
    the deck", "I've sent Sam the invoice"), or "" when none clearly does.
    Only a suggestion: the person answers "Looks done?" themselves."""
    if not later_text or not action:
        return ""
    text = later_text[:MAX_TEXT]
    low = _low(text)
    greeted = person_in_greeting(text)
    if person and greeted and _fold(greeted).split()[:1] != _fold(person).split()[:1]:
        return ""
    want, nouns = _about(action)
    for a, b in sentences(text):
        s = low[a:b]
        if s.rstrip().endswith("?") or not _KEPT_WORDS.search(s):
            continue
        if re.search(r"\b(?:i'll|i will|let me|going to|gonna|haven't|have not|didn't|did not|not yet)\b", s):
            continue
        got = _content(s)
        shared = want & got
        if nouns and not (nouns & got):
            continue
        if len(shared) >= 1 and (len(shared) >= 2 or (nouns and nouns & got)):
            return text[a:b].strip()
    return ""


_VERB_STEMS = frozenset(_stem(v) for v in _EN_VERBS | _EN_SPECIAL | {"sending", "calling", "booking"})


# ── the optional check by the person's own writing model ─────────────────────

CHECK_SYSTEM = (
    "You check lines a person said or wrote, one per number. For each line, decide whether the person is "
    "committing to do something themselves later (a promise or a commitment). It is not one if it is a "
    "question, a wish, a maybe, something already done, something said in the moment, or something "
    "someone else will do. Copy the line exactly as it is given. Answer with JSON only, a list:\n"
    '[{"n": 1, "promise": true, "line": "<the line, copied exactly>"}]')


def _plain(text: str) -> str:
    return " ".join(re.findall(r"[^\W_]+", _low(str(text or ""))))


def model_check(found: list[Found], ask) -> list[Found]:
    """Ask the person's writing model (``ask(system, user) -> text``) to
    confirm or reject each promise the rules found. It may only say yes or
    no, and must copy the line: an answer whose line is not the promise's own
    words, word for word, is thrown away and the rules' verdict stands. It can
    never add a promise. Never raises: if anything goes wrong, nothing changes."""
    if not found or ask is None:
        return found
    try:
        user = "\n".join(f"{i + 1}. {f.quote}" for i, f in enumerate(found))
        reply = ask(CHECK_SYSTEM, user) or ""
        m = re.search(r"\[.*\]", reply, re.S)
        answers = json.loads(m.group(0)) if m else []
    except Exception:  # noqa: BLE001
        return found
    drop = set()
    for ans in answers if isinstance(answers, list) else []:
        if not isinstance(ans, dict):
            continue
        n = ans.get("n")
        if not isinstance(n, int) or isinstance(n, bool) or not 1 <= n <= len(found):
            continue
        line = _plain(ans.get("line"))
        own = _plain(found[n - 1].quote)
        if len(line) < 3 or line not in own and own not in line:
            continue                                   # not the person's own words: the answer is not used
        if line != own and len(line) < 0.6 * len(own):
            continue                                   # a fragment is not the line
        if ans.get("promise") is False:
            drop.add(n - 1)
        elif ans.get("promise") is True:
            found[n - 1].extra["checked"] = "model"
    return [f for i, f in enumerate(found) if i not in drop]


def text_hash(text: str) -> str:
    """A short fingerprint of a text, to tell whether it changed (never the words)."""
    return hashlib.sha256(("waffler-loose-ends\x00" + str(text or "")).encode("utf-8")).hexdigest()[:16]
