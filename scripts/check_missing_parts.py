"""Why did a part of a meeting come back "couldn't be transcribed"?

Reads the parts a meeting set aside (recorder._set_aside) on this computer
and says, for each: how much of it sounds like a voice, and, with --ask,
what each way of asking gets back. Counts only: never a word that was said.

  python scripts/check_missing_parts.py                 every meeting with parts set aside
  python scripts/check_missing_parts.py --note 5a400541 one meeting (the start of its id)
  python scripts/check_missing_parts.py --ask           also ask the transcriber this computer
                                                        already uses, three ways (a few pence of
                                                        a key at most; on this computer only when
                                                        that is the setting)
  python scripts/check_missing_parts.py --any 8         no part set aside: the first 8 chunks
                                                        instead (to try the script)

Nothing is changed: the database is opened read-only and no file is written.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "src"), str(ROOT)]        # src/ first, as the app has it

from src.meetings import audioproc  # noqa: E402
from src.meetings import transcribe as T  # noqa: E402
from src.meetings import vocab as V  # noqa: E402
import transcribe_whisper as tw  # noqa: E402
from src.meetings.paths import data_dir, safe_note_id  # noqa: E402


def _settings(db) -> dict:
    out = {}
    for k, v in db.execute("SELECT key, value FROM settings"):
        try:
            out[k] = json.loads(v)
        except (TypeError, ValueError):
            out[k] = v
    return out


def _letters(segs) -> int:
    return sum(len(str(T._get(s, "text", "") or "").strip()) for s in segs or [])


def _way(settings: dict) -> str:
    if T.uses_local(settings):
        return "local"
    first = settings.get("transcribe_provider") or "groq"
    return next((p for p in (first, "groq", "openai") if p != "local" and T.keys.get_key(p)), "none")


def _ask(way: str, audio, language: str, settings: dict, hint: str, whole: bool):
    """The raw answer, before anything is thrown away."""
    sent, spans = (audio, None) if whole else T._voiced_only(audio)
    if way == "local":
        raw = T.local_stt.transcribe_segments(sent, language or None, background=True,
                                            **({"prompt": hint} if hint else {}))
    else:
        model = (settings.get("transcribe_model") or "whisper-large-v3") if way == "groq" else "whisper-1"
        raw = T._call_openai_compatible(sent, T.keys.get_key(way), T.GROQ_BASE_URL if way == "groq" else None,
                                        model, language, *((hint,) if hint else ()))
    return raw if whole else T._times_back(raw, spans)


def look(f: Path, settings: dict, ask: bool, way: str) -> dict:
    audio = np.asarray(audioproc.read_audio(f), dtype=np.float32)
    row = {"chunk": f.name, "s": round(len(audio) / T.RATE, 1),
           "voiced_s": round(float(T.voiced_mask(audio).sum()) * 0.03, 1),
           "speech_s": round(T.speech_seconds(audio), 1),
           "level_db": round(float(20 * np.log10(np.sqrt(np.mean(audio ** 2)) + 1e-9)), 1),
           "sent_s": round(len(T._voiced_only(audio)[0]) / T.RATE, 1)}
    if not ask or way == "none":
        return row
    language = T.languages.resolve(settings.get("language")) or ""
    hint = tw.vocab_prompt_hint(V.words())
    row["hint_letters"] = len(hint or "")
    for name, h, whole in (("as_now", "", False), ("second_try", "", True),
                           ("old_hint", hint, False)):
        try:
            raw = _ask(way, audio, language, settings, h, whole)
            kept = T.clean_segments(raw, audio)
            row[name] = {"raw_letters": _letters(raw), "kept_letters": _letters(kept),
                         "only_sounds": T._only_sounds(raw),
                         "logprob": [round(float(T._get(s, "avg_logprob", 0) or 0), 2) for s in raw or []][:6],
                         "no_speech": [round(float(T._get(s, "no_speech_prob", 0) or 0), 2) for s in raw or []][:6]}
        except Exception as e:  # noqa: BLE001 - the kind only: a message could hold a key
            row[name] = {"failed": type(e).__name__, "status": getattr(e, "status_code", None)}
    return row


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--note", default="")
    ap.add_argument("--ask", action="store_true")
    ap.add_argument("--way", default="", choices=["", "local", "groq", "openai"],
                    help="ask this one, not the one the settings say (a refused key, say)")
    ap.add_argument("--any", type=int, default=0)
    ap.add_argument("--limit", type=int, default=20, help="parts looked at in each meeting")
    a = ap.parse_args()
    try:                                            # the keys the app reads (never printed)
        from dotenv import load_dotenv
        load_dotenv(data_dir().parent / ".env")
    except ImportError:
        pass
    db = sqlite3.connect(f"file:{(data_dir() / 'meetings.db').as_posix()}?mode=ro", uri=True)
    settings = _settings(db)
    way = a.way or _way(settings)
    print(json.dumps({"way": way, "plus": T.uses_plus(), "keep_audio": settings.get("keep_audio", True),
                      "language": settings.get("language"), "vocabulary": len(V.words())}))
    aside: dict[str, list[str]] = {}
    for note, name in db.execute("SELECT note_id, name FROM aside_chunks ORDER BY note_id, name"):
        if note.startswith(a.note):
            aside.setdefault(note, []).append(name)
    if a.any:
        for (note,) in db.execute("SELECT id FROM notes ORDER BY created_at DESC"):
            files = sorted((data_dir() / "audio" / safe_note_id(note)).glob("s*_*.flac"))
            if note.startswith(a.note) and files:
                aside = {note: [f.name[:-len(".flac")] for f in files[:a.any]]}
                break
    for note, names in aside.items():
        folder = data_dir() / "audio" / safe_note_id(note)
        have = [folder / (n + ".flac") for n in names if (folder / (n + ".flac")).exists()]
        print(json.dumps({"meeting": note[:8], "set_aside": len(names), "audio_kept": len(have)}))
        for f in have[:a.limit]:
            print("  " + json.dumps(look(f, settings, a.ask, way)), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
