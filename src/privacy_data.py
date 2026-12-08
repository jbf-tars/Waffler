"""Settings, Privacy and data (3.15, plan SR9): what Waffler keeps, and deleting it.

Four jobs, each small and testable without the app:

- History retention. ``history_keep_days`` in settings.json: 0 (the default)
  keeps every dictation, as Waffler always has; 30, 90 or 365 keep that many
  days. Not sent entries are never pruned: they are waiting for Try again or
  Delete, and their recordings are counted in "Not sent yet".
- "Delete all my data": history, usage, recent recordings, recordings not
  sent, the logs, what the Journal's Undo holds in memory, and every meeting
  (its notes, its transcript and its audio: ``_delete_meetings``). Keys, the words
  list (with its "sounds like" spellings and stars), snippets and settings
  stay, and so does a file the user exported (Export history, Export
  Vocabulary and Export snippets write a copy to their Desktop): they
  are what the user wrote, not what they dictated. A correction made with
  "Edit text" (``edited_text``) is part of a Journal entry, so it goes with
  the history and follows its retention. Deleting the keys as well
  is the full reset (factory_reset in app.py), which removes the whole folder,
  snippets.json included, and which the window asks about separately.
- Old transcript lines in app.log. Versions before the transcript redaction
  logged the first 80 characters of each dictation ("Done: <text>") and of
  the setup practice ("Wizard transcription: <text>"). On the owner's PC
  that was 2,011 lines. They are removed once, on the first start of 3.15.
  Today's lines ("Done: 12 words, 64 chars", "Wizard transcription: 31
  chars") are left alone.
- Log rotation. app.log was never rotated (4.5 MB on the owner's PC). At
  start-up a log over ``LOG_MAX_BYTES`` becomes app.log.1, replacing any
  older one.
"""

from __future__ import annotations

import os
import re
import shutil
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

try:
    from atomic_json import replace_with_retry, write_json_atomic
    import history_ops
except ImportError:  # imported as src.privacy_data
    from src.atomic_json import replace_with_retry, write_json_atomic
    from src import history_ops


# ── History retention ────────────────────────────────────────────────────────

HISTORY_SETTING = "history_keep_days"
HISTORY_CHOICES = (0, 365, 90, 30)          # 0 = keep everything


def history_keep_days(settings: dict | None) -> int:
    """The chosen retention in days; 0 (keep everything) unless a known
    choice is set, so a stray value can never delete history."""
    try:
        v = int((settings or {}).get(HISTORY_SETTING, 0) or 0)
    except (TypeError, ValueError):
        return 0
    return v if v in HISTORY_CHOICES else 0


def _stamp(entry) -> datetime | None:
    try:
        return datetime.fromisoformat(str(entry.get("timestamp", "")))
    except (TypeError, ValueError, AttributeError):
        return None


def _prunable(entry, cutoff: datetime) -> bool:
    """An entry older than the cutoff that is not a Not sent recording.
    An entry whose time can't be read is kept."""
    if not isinstance(entry, dict) or entry.get("failed"):
        return False
    t = _stamp(entry)
    if t is None:
        return False
    if t.tzinfo is not None:
        t = t.replace(tzinfo=None)
    return t < cutoff


def prune_history(history: list, keep_days: int, now: datetime | None = None):
    """Returns (kept entries, how many were removed). ``keep_days`` 0 keeps all."""
    if not keep_days or keep_days not in HISTORY_CHOICES:
        return list(history), 0
    cutoff = (now or datetime.now()) - timedelta(days=keep_days)
    kept = [e for e in history if not _prunable(e, cutoff)]
    return kept, len(history) - len(kept)


def count_older(history: list, keep_days: int, now: datetime | None = None) -> int:
    """How many dictations a retention of ``keep_days`` would delete now."""
    return prune_history(history, keep_days, now)[1]


# ── Delete all my data ───────────────────────────────────────────────────────

# Files and folders in the data folder. What stays (KEPT_FILES) is not here.
# snippets.json can hold an address or a signature: it stays with the words
# list, is never in the logs bundle (app.py download_logs names what it
# includes, and this is not one of them), and factory_reset removes it with
# the folder. The email signature (Settings, Style) lives in settings.json,
# which does go in the logs bundle, so its text is blanked there
# (settings_for_logs) and it stays with the settings otherwise.
# vocab_stars.json (src/vocab_rank.py) is which Vocabulary words are starred:
# it stays with the words list it belongs to, and goes in the logs bundle with
# vocab.json (words, no sentences).
# pill_position.json (src/idle_pill.py) is where the pill was dragged on each
# screen: a display number, the screen's size and a point, no words. It is a
# preference, like settings.json, so it stays; Settings, General has "Reset
# pill position", and factory_reset removes it with the folder. Not in the logs
# bundle.
# vocab_sounds_kept.json (src/transcribe_whisper.py) is which everyday words
# the person chose to keep as a "sounds like": words of the list, no
# sentences. It stays with the list, like vocab_sounds.json.
KEPT_FILES = (".env", "settings.json", "config.json", "setup_complete.json",
              "vocab.json", "vocab_sounds.json", "vocab_sounds_kept.json", "vocab_stars.json",
              "snippets.json", "pill_position.json")
# notifications.json is which tips Waffler has shown, hidden or had closed
# (src/notifier.py): counts and times only, no text. Deleting it brings the
# tips back.
# usage.jsonl is the usage record (src/usage_log.py): what each call cost,
# never what was said. usage.json is the same record in its older form, emptied
# rather than removed; it is set aside as usage.backup-*.json once moved.
# inflight.json (src/take_marker.py) names the takes being turned into text
# right now, so a crash can bring one back as a card: file names and times,
# no words, and gone as soon as the dictation ends.
# mic_devices.json (src/mic_hotplug.py) is which new microphones Waffler has
# asked about and what was answered: device names and times, no words.
# Deleting it means Waffler may ask about a microphone again. The ranked list
# itself (mic_ranking) is a setting and stays with settings.json.
# audio_restarts.json (src/wedge_recovery.py) is the times Waffler restarted
# itself because the audio system stopped answering, so it cannot do so in a
# loop: times only, no words, and not in the logs bundle.
# mic_volume.json (src/quiet_mic.py) is the input volume as last read, and
# when: read at most once a day, and only while dictations arrive very quiet,
# for the tip that suggests turning it up. A number and a time, and on Windows
# the microphone's short name, which the tip says.
# meeting_checks.json (src/preflight.py) is when each check before a meeting
# ran and which of its lines passed, for "Checked 9 minutes ago": times and
# plain lines, never the words heard or any audio.
DATA_FILES = ("history.json", "usage.json", "usage.jsonl", "quality.jsonl", "notifications.json",
              "inflight.json", "mic_devices.json", "audio_restarts.json", "mic_volume.json",
              "app.log", "app.log.1", "crash.log", "crash.log.1", "hotkey.log", "hotkey.log.1",
              "loose_ends.json",   # Loose Ends' promises (src/loose_ends_store.py): quotes of what was said
              "meeting_checks.json")
# The *.unreadable-* copies are a history.json or usage.json that could not
# be read, kept aside instead of being written over (src/atomic_json.py).
DATA_GLOBS = ("usage.backup-*.json", "history.unreadable-*.json", "usage.unreadable-*.json")
DATA_FOLDERS = ("debug_audio", "unsent")
# Meetings live in a folder of their own (src/meetings/paths.py): meetings.db
# and audio/, a folder of recordings for each meeting. They are not in
# DATA_FOLDERS because the database also holds the meetings' settings and the
# person's own templates, which stay as settings.json and snippets.json do,
# and because the engine may have it open: it is emptied, not pulled out from
# under it (``_delete_meetings``).
MEETINGS_FOLDER = "meetings"
MEETINGS_DB = "meetings.db"


def _transforms_for_logs(t: dict) -> dict:
    """The Transforms settings without the person's own wording (their rules,
    outline and transforms can name a client or a plan): what is on, the
    shortcut, and how long each piece of text is."""
    def n(v):
        return len(v) if isinstance(v, str) else 0
    out = {k: t[k] for k in ("enabled", "hotkey", "default") if k in t}
    pol = t.get("polish") if isinstance(t.get("polish"), dict) else {}
    if isinstance(pol.get("rules"), dict):
        out["polish_rules"] = {k: v for k, v in pol["rules"].items() if isinstance(v, bool)}
    custom_rules = pol.get("custom_rules")
    out["polish_own_rules"] = len(custom_rules) if isinstance(custom_rules, list) else 0
    pe = t.get("prompt_engineer") if isinstance(t.get("prompt_engineer"), dict) else {}
    out["outline_chars"] = n(pe.get("skeleton"))
    mine = t.get("custom")
    out["custom"] = [{"id": c.get("id"), "prompt_chars": n(c.get("prompt"))}
                     for c in mine if isinstance(c, dict)] if isinstance(mine, list) else []
    return out


def settings_for_logs(raw: str) -> str:
    """settings.json as it goes into the logs bundle: the same, with the text
    of the email signature (a name, a phone number, an address) and the wording
    of the Transforms (the person's own rules, outline and transforms) taken
    out and only the lengths left, and the identifiers of the ranked
    microphones dropped. A file that cannot be read is not included at all,
    because nothing can be taken out of it safely."""
    import json
    try:
        data = json.loads(raw)
    except ValueError:
        return "settings.json could not be read, so it is not included.\n"
    if not isinstance(data, dict):
        return "settings.json could not be read, so it is not included.\n"
    if isinstance(data.get("transforms"), dict):
        data["transforms"] = _transforms_for_logs(data["transforms"])
    ranking = data.get("mic_ranking")
    if isinstance(ranking, list):
        # A microphone's identifier can be a Bluetooth address or a serial
        # number: its name is enough to see what was chosen. (mic_devices.json,
        # which holds the same kind of thing, is left out of the bundle.)
        data["mic_ranking"] = [{k: v for k, v in e.items() if k != "id"} if isinstance(e, dict) else e
                               for e in ranking]
    sig = data.get("email_signature")
    if isinstance(sig, dict):
        text = sig.get("text")
        data["email_signature"] = dict(sig, text="", text_chars=len(text) if isinstance(text, str) else 0)
    elif sig is not None:
        data["email_signature"] = {"text": "", "text_chars": 0}
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def _remove_file(p: Path) -> bool:
    """Delete a file; if another handle holds it open (Windows: crash.log is
    held by the crash handler), empty it instead. True when nothing is left
    in it."""
    try:
        p.unlink()
        return True
    except FileNotFoundError:
        return True
    except OSError:
        try:
            with open(p, "w", encoding="utf-8"):
                pass
            return True
        except OSError:
            return False


def _meetings_store(path: Path):
    """The engine's own store on that file (the copy src/meetings_ctl.py uses)."""
    try:
        from src.meetings.store import Store
    except ImportError:
        from meetings.store import Store
    return Store(path)


def _forget_note_links(store) -> None:
    """Store.wipe empties every table that holds a meeting but one: where each
    line of a meeting's notes came from (src/meetings/links.py, note_links),
    kept under the line's own words. It goes too (the store's secure_delete
    overwrites the rows), not only when one meeting is next deleted by hand."""
    try:
        from src.meetings import links
    except ImportError:
        from meetings import links
    if links.forget_orphans(store):
        store._settle()                    # through to the file now, as Store.wipe's own deletes are


def _delete_meetings(d: Path) -> bool:
    """Delete every meeting kept in the data folder ``d``: notes, transcripts
    and audio. The database is emptied and packed in place (Store.wipe), so a
    running Waffler carries on with an empty Meetings page; its settings and
    templates stay. A database that cannot be opened goes whole, with the
    folder. True when nothing of a meeting is left."""
    folder = d / MEETINGS_FOLDER
    if not folder.is_dir():
        return True
    emptied = False
    if (folder / MEETINGS_DB).is_file():
        try:
            store = _meetings_store(folder / MEETINGS_DB)
            try:
                store.wipe()
                _forget_note_links(store)
                emptied = not store.db.execute(
                    "SELECT (SELECT count(*) FROM notes) + (SELECT count(*) FROM segments)"
                    " + (SELECT count(*) FROM note_links)").fetchone()[0]
            finally:
                store.close()
        except Exception:  # noqa: BLE001 - not a database any more, or not one this version reads
            emptied = False
    if emptied:
        return not (folder / "audio").exists()         # Store.wipe removes it
    shutil.rmtree(folder, ignore_errors=True)
    return not folder.exists()


def _delete_held_audio(d: Path) -> bool:
    """Audio a recording held in the system's temporary folder because the
    disk was full (src/meetings/recorder.held_dir: one folder for each
    meetings folder), to be saved with its meeting later: it goes too. True
    when none is left."""
    try:
        try:
            from src.meetings.recorder import held_dir
        except ImportError:
            from meetings.recorder import held_dir
        held = held_dir(d / MEETINGS_FOLDER)
    except Exception:  # noqa: BLE001 - the engine cannot be loaded: it never held any
        return True
    if not held.exists():
        return True
    shutil.rmtree(held, ignore_errors=True)
    return not any(p.is_file() for p in held.rglob("*")) if held.exists() else True


def delete_my_data(data_dir) -> dict:
    """Delete history, usage, recordings (recent and not sent), logs and
    every meeting.

    history.json and usage.json are emptied (written as ``[]``) rather than
    removed, so a reader never meets a missing file halfway. Returns
    {"ok": bool, "failed": [names that could not be deleted]}.
    """
    d = Path(data_dir)
    failed = []
    # What the Journal's Undo is holding in memory (deleted entries and the
    # recordings that went with them) goes too.
    history_ops.SHELF.clear()
    try:                     # Loose Ends: its file, what it holds in memory, and work begun before this
        try:
            import loose_ends_store as _les
        except ImportError:
            from src import loose_ends_store as _les
        _les.wipe()
    except Exception:  # noqa: BLE001 - loose_ends.json is in DATA_FILES below either way
        pass
    if not d.is_dir():
        return {"ok": True, "failed": []}
    for name in ("history.json", "usage.json"):
        p = d / name
        if p.exists():
            try:
                write_json_atomic(p, [])
            except OSError:
                failed.append(name)
    for name in DATA_FILES:
        if name in ("history.json", "usage.json"):
            continue
        p = d / name
        if p.exists() and not _remove_file(p):
            failed.append(name)
    for pattern in DATA_GLOBS:
        for p in d.glob(pattern):
            if not _remove_file(p):
                failed.append(p.name)
    for name in DATA_FOLDERS:
        p = d / name
        if p.is_dir():
            shutil.rmtree(p, ignore_errors=True)
            if p.exists() and any(p.iterdir()):
                failed.append(name)
    if not _delete_meetings(d):
        failed.append(MEETINGS_FOLDER)
    if not _delete_held_audio(d):
        failed.append("held audio")
    return {"ok": not failed, "failed": failed}


# ── Old transcript lines in app.log ──────────────────────────────────────────

LOG_SCRUB_SETTING = "log_transcripts_scrubbed"

_TS = re.compile(r"^\d\d:\d\d:\d\d  ")
# Old lines, never today's: "Done: 12 words, 64 chars" and
# "Wizard transcription: 31 chars" are what 3.14 and later write.
_OLD = re.compile(r"^(\d\d:\d\d:\d\d  )(Done|Wizard transcription): (.*)$")
_NEW_TAIL = {"Done": re.compile(r"^\d+ words, \d+ chars$"),
             "Wizard transcription": re.compile(r"^\d+ chars$")}
_OLD_SLICE = 80      # the old code logged text[:80]


def scrub_transcript_lines(lines: list):
    """Remove the old transcript lines. Returns (lines kept, lines removed).

    The old code logged ``text[:80]``, so a transcript with a line break in
    its first 80 characters carried on over the next lines, which have no
    time stamp. Those go too, up to the 80 characters the slice allowed;
    anything after that is some other output and stays.
    """
    out, removed, i, n = [], 0, 0, len(lines)
    while i < n:
        m = _OLD.match(lines[i])
        # On Windows app.log is written in text mode, so each line ends in
        # "\r\n": the "\r" is not part of what was logged.
        if not m or _NEW_TAIL[m.group(2)].match(m.group(3).rstrip("\r")):
            out.append(lines[i])
            i += 1
            continue
        removed += 1
        used = len(m.group(3).rstrip("\r"))
        i += 1
        while i < n and not _TS.match(lines[i]) and lines[i].strip():
            used += 1 + len(lines[i].rstrip("\r"))    # the line break counts too
            if used > _OLD_SLICE:
                break
            removed += 1
            i += 1
    return out, removed


# ── Words in old vocabulary lines ────────────────────────────────────────────
# Up to 3.16.7 app.log said which words a vocabulary entry replaced
# ("Vocabulary corrections applied: 'waffle' → 'Waffler'"), whatever the
# settings: 19 such lines in one Mac's logs. New lines give the count. The
# old ones are rewritten to a count, once, in app.log and app.log.1, after the
# one-time restore of earlier fixes (3.15.1) has read them.

VOCAB_REDACT_SETTING = "log_vocab_words_redacted"

_VOCAB_LINE = re.compile(r"^(\d\d:\d\d:\d\d  Vocabulary corrections applied: )(.*?)(\r?)$")
_VOCAB_KEPT = re.compile(
    r"^(\d\d:\d\d:\d\d  \[vocab\] kept earlier fixes as 'sounds like' spellings: )(.*?)(\r?)$")
_COUNT_ONLY = re.compile(r"^\d+$")


def redact_vocab_lines(lines: list):
    """The old vocabulary lines with a count where the words were. Returns
    (lines, how many were changed); a line that is already a count is left."""
    out, changed = [], 0
    for line in lines:
        m = _VOCAB_LINE.match(line)
        if m and not _COUNT_ONLY.match(m.group(2)):
            out.append(f"{m.group(1)}{max(1, m.group(2).count(' → '))}{m.group(3)}")
            changed += 1
            continue
        m = _VOCAB_KEPT.match(line)
        if m and not _COUNT_ONLY.match(m.group(2)):
            out.append(f"{m.group(1)}{max(1, m.group(2).count('), ') + 1)}{m.group(3)}")
            changed += 1
            continue
        out.append(line)
    return out, changed


def scrub_log_file(path, rewrite=scrub_transcript_lines) -> int:
    """Rewrite app.log without the old transcript lines (or as ``rewrite``
    gives its lines back). Returns how many lines went or changed (0 when
    there were none, and then the file is untouched). The rewrite is atomic;
    on a locked file it raises and the log is left as it was, to be tried
    again next start."""
    p = Path(path)
    if not p.exists():
        return 0
    raw = p.read_bytes()
    text = raw.decode("utf-8", errors="surrogateescape")
    keep_end = text.endswith("\n")
    lines = text.split("\n")
    if keep_end:
        lines = lines[:-1]
    kept, removed = rewrite(lines)
    if not removed:
        return 0
    body = "\n".join(kept) + ("\n" if keep_end and kept else "")
    fd, tmp = tempfile.mkstemp(dir=p.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(body.encode("utf-8", errors="surrogateescape"))
        replace_with_retry(tmp, p)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return removed


# ── Log rotation ─────────────────────────────────────────────────────────────

LOG_MAX_BYTES = 5 * 1024 * 1024


def rotate_log(path, max_bytes: int = LOG_MAX_BYTES) -> bool:
    """Move a log over ``max_bytes`` to ``<name>.1`` (replacing an older
    one), so a fresh one starts. True when it rotated."""
    p = Path(path)
    try:
        if not p.exists() or p.stat().st_size <= max_bytes:
            return False
        replace_with_retry(p, p.with_name(p.name + ".1"))
        return True
    except OSError:
        return False


def tidy_logs_at_start(data_dir, settings_path, redact_vocab: bool = False) -> dict:
    """Start-up: the one-time scrub (marked done in settings.json), then
    rotation. Never raises. Returns what happened, for one log line.
    ``redact_vocab``: the earlier vocabulary fixes have been read from the
    logs (or never will be), so the words in the old vocabulary lines can go,
    once, from app.log and app.log.1 (``vocab_redacted`` in the result)."""
    d = Path(data_dir)
    result = {"scrubbed": None, "rotated": False}
    sp = Path(settings_path)
    try:
        import json
        settings = json.loads(sp.read_text(encoding="utf-8-sig")) if sp.exists() else {}
        if not isinstance(settings, dict):
            settings = {}
    except Exception:
        settings = None                 # unreadable: don't overwrite it
    if settings is not None and not settings.get(LOG_SCRUB_SETTING):
        try:
            result["scrubbed"] = scrub_log_file(d / "app.log")
            settings[LOG_SCRUB_SETTING] = True
            write_json_atomic(sp, settings)
        except Exception:
            result["scrubbed"] = None   # try again next start
    if redact_vocab and settings is not None and not settings.get(VOCAB_REDACT_SETTING):
        try:
            result["vocab_redacted"] = sum(
                scrub_log_file(d / name, redact_vocab_lines) for name in ("app.log", "app.log.1"))
            settings[VOCAB_REDACT_SETTING] = True
            write_json_atomic(sp, settings)
        except Exception:
            result.pop("vocab_redacted", None)      # try again next start
    result["rotated"] = rotate_log(d / "app.log")
    # hotkey.log (Windows' keyboard listener) is capped the same way. crash.log
    # is open by now (faulthandler): app.py rotates it before opening it.
    result["rotated_hotkey"] = rotate_log(d / "hotkey.log")
    return result


# ── The logs bundle ("Download Logs") ─────────────────────────────────────────
#
# What goes in the zip is what support needs to see what went wrong: the logs,
# the settings (signature and Transform wording taken out), a one-page
# snapshot. Nothing in it should say who the person is or what they said:
# vocabulary files are not included (their words are the person's own names
# and terms), and in every text file the home folder becomes "~" and the
# user name and the computer's name become placeholders.

def personal_strings(home=None, user=None, host_names=()):
    """(text, replacement) pairs to take out of the bundle, longest first so a
    home path is replaced before the user name inside it."""
    import getpass
    import json
    import platform
    import socket
    pairs = []
    home = str(home if home is not None else Path.home())
    if home and home not in ("/", "\\"):
        forms = {home, home.replace("\\", "/"), home.replace("/", "\\")}
        # As a JSON file writes it (settings.json, config.json): a Windows
        # path with each backslash doubled, and with ensure_ascii a name's
        # accents escaped too.
        for f in list(forms):
            forms.add(json.dumps(f)[1:-1])
            forms.add(json.dumps(f, ensure_ascii=False)[1:-1])
        pairs += [(f, "~") for f in forms]
    names = set(host_names)
    if not host_names:
        for get in (platform.node, socket.gethostname):
            try:
                names.add(get())
            except Exception:
                pass
    expanded = set()
    for n in names:
        n = (n or "").strip()
        if len(n) < 3:
            continue
        expanded.add(n)
        short = n.split(".")[0]            # Sams-MacBook-Pro.local -> Sams-MacBook-Pro
        if len(short) >= 3:
            expanded.add(short)
            expanded.add(short.replace("-", " "))  # the Mac's own name, as the Sharing pane writes it
    for n in expanded:
        pairs.append((n, "<computer>"))
    if user is None:
        try:
            user = getpass.getuser()
        except Exception:
            user = ""
    if user and len(user) >= 3:
        pairs.append((user, "<user>"))
    # Longest first; drop duplicates.
    seen, out = set(), []
    for a, b in sorted(pairs, key=lambda ab: -len(ab[0])):
        if a and a not in seen:
            seen.add(a)
            out.append((a, b))
    return out


def scrub_text(text: str, pairs) -> str:
    """Replace each personal string with its placeholder: a home path
    wherever it is, a name only as a whole word, in any case ("sam" leaves
    "sample rate" alone)."""
    import re
    for a, b in pairs:
        if b == "~":
            text = text.replace(a, b)
        else:
            text = re.sub(r"(?<![A-Za-z0-9])" + re.escape(a) + r"(?![A-Za-z0-9])", b, text,
                          flags=re.IGNORECASE)
    return text


# "Sam's AirPods", "Sam’s iPhone Microphone": a device named after its owner.
_OWNED_DEVICE = None


def scrub_device_owner(text: str) -> str:
    """A device named after its owner keeps its kind and loses the name."""
    import re
    global _OWNED_DEVICE
    if _OWNED_DEVICE is None:
        kinds = ("AirPods|iPhone|iPad|MacBook|iMac|Mac|Beats|Headphones|Headset|Microphone|Mic|"
                 "Speakers?|Buds|Galaxy|Pixel|Phone|Watch|Studio|Earbuds|Mac mini|Mac Studio")
        _OWNED_DEVICE = re.compile(r"(?<![A-Za-z0-9])[A-Z][\w.-]*(?: [A-Z][\w.-]*)?['’]s (?=(?:%s)\b)" % kinds)
    return _OWNED_DEVICE.sub("<name>'s ", text)


def scrub_for_bundle(text: str, pairs) -> str:
    return scrub_text(scrub_device_owner(text), pairs)


def scrub_bytes(data: bytes, pairs) -> bytes:
    """The same for a file read as bytes (a log tail may start mid-character)."""
    return scrub_for_bundle(data.decode("utf-8", errors="replace"), pairs).encode("utf-8")
