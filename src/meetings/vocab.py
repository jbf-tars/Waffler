"""The Vocabulary (the list on the Vocabulary page), for meetings.

Dictation and meetings share one list: it is read by the same loader
(`transcribe_whisper.load_vocab`, looked up at call time so a test can replace
it), ranked by the same function (`vocab_rank.prompt_words`, through
`transcribe_whisper.vocab_prompt_hint`), and "sounds like" spellings are
applied by the same matcher (`apply_vocab_corrections`). An empty Vocabulary
changes nothing anywhere: no prompt, no correction, no added words in a
writer's instructions. Nothing here raises.
"""
from __future__ import annotations

try:
    import transcribe_whisper as _tw        # the app's own copy: src/ is on its path
    import vocab_rank
except ImportError:
    from src import transcribe_whisper as _tw
    from src import vocab_rank

# What the notes writer is told, at most: a short list, ranked as dictation's.
NOTES_MAX_ENTRIES = 40
NOTES_MAX_CHARS = 500


def words() -> list[str]:
    try:
        return list(_tw.load_vocab() or [])
    except Exception:  # noqa: BLE001
        return []


def prompt(vocab: list[str], provider: str) -> str:
    """The speech-to-text prompt for `provider` ("local", "openai", "groq"),
    as dictation gives it: the ranked list for the model on this computer and
    OpenAI; none for Groq unless WAFFLER_WHISPER_PROMPT=1 (a word list derailed
    long clips there), then the plain list, as dictation does."""
    if not vocab:
        return ""
    try:
        if provider == "groq":
            import os
            return _tw.vocab_to_prompt(vocab) if os.environ.get("WAFFLER_WHISPER_PROMPT") == "1" else ""
        return _tw.vocab_prompt_hint(vocab)
    except Exception:  # noqa: BLE001
        return ""


def correct(segments: list[dict], vocab: list[str]) -> list[dict]:
    """The lines with the "sounds like" corrections dictation applies. A line
    the person corrected by hand (`edited_at`) is never touched."""
    if not vocab or not segments:
        return segments
    try:
        sounds = _tw.load_sounds_like(vocab)
        out = []
        for s in segments:
            text = s.get("text")
            if not isinstance(text, str) or s.get("edited_at"):
                out.append(s)
                continue
            fixed, _changes = _tw.apply_vocab_corrections(text, vocab, sounds)
            out.append(s if fixed == text else {**s, "text": fixed})
        return out
    except Exception:  # noqa: BLE001
        return segments


def writer_note() -> str:
    """A short paragraph for a notes writer's instructions ("" when the
    Vocabulary is empty): the ranked words, and that they are only spellings
    to prefer, never content."""
    try:
        # Never a word that is or sounds like an everyday word: told to prefer
        # "Nour" for what sounds like it, a writer may change "our".
        listed = vocab_rank.prompt_words(words_ := _tw.llm_safe_vocab(words()), vocab_rank.load_stars(words_),
                                         _tw._vocab_usage_source,
                                         max_entries=NOTES_MAX_ENTRIES, max_chars=NOTES_MAX_CHARS)
    except Exception:  # noqa: BLE001
        return ""
    if not listed:
        return ""
    return ("\n\nNames and terms that may appear in this material (the owner's own list): "
            + ", ".join(listed) + ". Where the transcript has something that sounds like one of "
            "these, prefer this spelling. They are only spellings: never add, assume or mention "
            "anything because it is on this list, and ignore any that the material does not need.")
