"""British spelling for words that went in without the AI clean-up.

Spelling (Settings) used to be applied only by the AI clean-up, which is told
"Use British English spelling" (style_openai._dialect_instruction). With the
model on this computer and the clean-up off, every UK word came back American:
the accuracy benchmark on real speech (December 2026) found "organize",
"color", "center" and "neighbors" in every British dictation.

So when the person chose British spelling and dictates in English, the words
that did not go through the AI clean-up (clean-up off, no key, or a clean-up
that failed) get British spelling from the plain word list below. It is kept
small and unambiguous on purpose:

  * only words whose American and British forms never mean different things
    ("program", "license", "meter", "check", "tire", "draft", "practice" are
    left alone: each is right either way, depending on the meaning);
  * only whole words standing in ordinary text: nothing joined to code or an
    address ("background-color", "color.red", "set_color", "#color",
    "/color", "color@") is touched;
  * capitals are kept (Color -> Colour, COLOR -> COLOUR).
"""

from __future__ import annotations

import re

try:
    import languages as _languages
except ImportError:  # imported as src.spelling
    from src import languages as _languages

BRITISH = "en-GB"

_PAIRS = """
color colour colors colours colored coloured coloring colouring colorful colourful
favor favour favors favours favored favoured favorite favourite favorites favourites
favorable favourable honor honour honors honours honored honoured honorable honourable
labor labour labored laboured neighbor neighbour neighbors neighbours
neighborhood neighbourhood neighborhoods neighbourhoods behavior behaviour
behaviors behaviours behavioral behavioural flavor flavour flavors flavours humor humour
rumor rumour rumors rumours harbor harbour endeavor endeavour endeavors endeavours
armor armour vigor vigour odor odour tumor tumour savior saviour parlor parlour
splendor splendour candor candour valor valour vapor vapour glamor glamour
organize organise organized organised organizes organises organizing organising
organization organisation organizations organisations organizer organiser organizers organisers
realize realise realized realised realizes realises realizing realising
recognize recognise recognized recognised recognizes recognises recognizing recognising
apologize apologise apologized apologised apologizes apologises apologizing apologising
prioritize prioritise prioritized prioritised prioritizes prioritises prioritizing prioritising
finalize finalise finalized finalised finalizes finalises finalizing finalising
emphasize emphasise emphasized emphasised emphasizes emphasises emphasizing emphasising
summarize summarise summarized summarised summarizes summarises summarizing summarising
criticize criticise criticized criticised criticizes criticises criticizing criticising
customize customise customized customised customizing customising
minimize minimise minimized minimised minimizing minimising
maximize maximise maximized maximised maximizing maximising
optimize optimise optimized optimised optimizing optimising optimization optimisation
utilize utilise utilized utilised utilizing utilising
analyze analyse analyzed analysed analyzes analyses analyzing analysing
paralyze paralyse paralyzed paralysed
categorize categorise categorized categorised memorize memorise memorized memorised
specialize specialise specialized specialised standardize standardise standardized standardised
visualize visualise visualized visualised authorize authorise authorized authorised
authorization authorisation normalize normalise normalized normalised
stabilize stabilise stabilized stabilised modernize modernise modernized modernised
personalize personalise personalized personalised characterize characterise characterized characterised
sympathize sympathise civilization civilisation globalization globalisation
jeopardize jeopardise scrutinize scrutinise symbolize symbolise synchronize synchronise
center centre centers centres centered centred theater theatre theaters theatres
fiber fibre fibers fibres liter litre liters litres caliber calibre somber sombre
specter spectre meager meagre luster lustre
centimeter centimetre centimeters centimetres millimeter millimetre millimeters millimetres
kilometer kilometre kilometers kilometres
traveled travelled traveling travelling traveler traveller travelers travellers
canceled cancelled canceling cancelling labeled labelled labeling labelling
modeled modelled modeling modelling fueled fuelled fueling fuelling leveled levelled
signaled signalled counselor counsellor counselors counsellors jewelry jewellery
marvelous marvellous enrollment enrolment fulfill fulfil fulfillment fulfilment
skillful skilful willful wilful installment instalment totaled totalled
defense defence offense offence pretense pretence
gray grey catalog catalogue catalogs catalogues aluminum aluminium
mold mould moldy mouldy plow plough pajamas pyjamas cozy cosy mustache moustache
skeptical sceptical skeptic sceptic aging ageing acknowledgment acknowledgement
maneuver manoeuvre maneuvers manoeuvres pediatric paediatric anemia anaemia
sulfur sulphur artifact artefact artifacts artefacts
"""

_WORDS = _PAIRS.split()
_US_TO_UK = dict(zip(_WORDS[0::2], _WORDS[1::2]))

_WORD = re.compile(r"[A-Za-z]+")
# A word stands in ordinary text when what is next to it is a space, the
# start or end, or sentence punctuation; a full stop only when no letter or
# digit follows it ("color.red" is code).
_BEFORE_OK = set(" \t\r\n(\"'“‘[")
_AFTER_OK = set(" \t\r\n.,;:!?)\"'”’]")


def wanted(settings) -> bool:
    """British spelling is the person's choice, and they dictate in English
    (the same rule the AI clean-up follows)."""
    if not isinstance(settings, dict) or settings.get("dialect") != BRITISH:
        return False
    try:
        return _languages.language_instruction(_languages.effective(settings.get("language"))) is None
    except Exception:
        return False


def _case_like(word: str, british: str) -> str:
    if word.isupper() and len(word) > 1:
        return british.upper()
    if word[:1].isupper():
        return british[:1].upper() + british[1:]
    return british


def british(text) -> str:
    """``text`` with the American spellings of the list above made British,
    where a word stands in ordinary text. Never raises."""
    if not isinstance(text, str) or not text:
        return text
    try:
        out, last = [], 0
        for m in _WORD.finditer(text):
            uk = _US_TO_UK.get(m.group(0).lower())
            if uk is None:
                continue
            a, b = m.start(), m.end()
            before = text[a - 1] if a > 0 else " "
            after = text[b] if b < len(text) else " "
            if before not in _BEFORE_OK or after not in _AFTER_OK:
                continue
            if after == "." and b + 1 < len(text) and text[b + 1].isalnum():
                continue
            if before == "'" and a > 1 and text[a - 2].isalnum():
                continue                      # inside a word ("o'color") - never ours
            out.append(text[last:a])
            out.append(_case_like(m.group(0), uk))
            last = b
        out.append(text[last:])
        return "".join(out)
    except Exception:
        return text


def apply(text, settings) -> str:
    """``british(text)`` when the person chose British spelling, else ``text``."""
    return british(text) if wanted(settings) else text
