"""The Meetings page's calls, answered without a web server.

The Meetings tab shows the meetings interface (ui/meetings-app, built from
Natter's) in a frame. That interface speaks a small REST-like API; in Waffler
each call arrives through the pywebview bridge (Api.meetings_api in app.py)
and is answered here, straight from the engine in src/meetings. The routes and
their answers mirror Natter's natter/api.py, minus what has no place in
Waffler: keys are Waffler's own (read-only here), and there is no hub sync,
phone pairing or connector on this page.

`handle` never raises: it returns {"status": <http-like code>, "body": <json>}.
"""
from __future__ import annotations

import base64
import re
import tempfile
import zlib
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

_NOTE_FIELDS = ("title", "my_notes", "summary", "template_id", "folder_id")
MAX_IMPORT_BYTES = 400 * 1024 * 1024


class _Reply(Exception):
    def __init__(self, status: int, detail: str, extra: dict | None = None):
        super().__init__(detail)
        self.status, self.detail, self.extra = status, detail, extra or {}


def _theme(waffler_theme: str) -> str:
    return {"dark": "dark", "cream": "light"}.get((waffler_theme or "").lower(), "auto")


def _speech_needs_setup() -> str:
    try:
        from src.meetings import transcribe
    except ImportError:
        from meetings import transcribe
    return transcribe.SPEECH_NEEDS_SETUP


def _notes_need_key() -> str:
    try:
        from src.meetings import llm
    except ImportError:
        from meetings import llm
    return llm.NOTES_NEED_KEY


def _engine(name: str):
    """One of the engine's modules (src/meetings/<name>.py), however the
    engine was imported."""
    import importlib
    try:
        return importlib.import_module(f"src.meetings.{name}")
    except ImportError:
        return importlib.import_module(f"meetings.{name}")


def _decode_failure(e: Exception) -> dict | None:
    """audio_decode's answer for an import it refused, or None. By module
    name, not isinstance: the engine may be imported as src.meetings or as
    meetings, which are two copies of the class."""
    if type(e).__module__.rsplit(".", 1)[-1] == "audio_decode" and isinstance(getattr(e, "reason", None), str):
        return {"ok": False, "reason": e.reason, "error": str(e)}
    return None


def _mic_id(name: str) -> int:
    """The number the page knows a microphone by (its select stores a
    Number): the same for one name every time, wherever PortAudio lists it.
    An index changes as devices come and go, so none is kept."""
    return zlib.crc32(name.encode("utf-8"))


def _microphones(chosen) -> tuple[list, dict, object]:
    """The page's microphones, each with its number; the names behind those
    numbers; and the number the page's choice shows ("" for the system's
    default). A chosen microphone that is not connected is listed too, as
    "(not connected)", so the page still shows what was chosen."""
    try:
        from src.meetings.recorder import list_microphones
        from src.mic_devices import Device, find
    except ImportError:
        from meetings.recorder import list_microphones
        from mic_devices import Device, find
    mics, names = [], {}
    for m in list_microphones():
        mics.append(dict(m, id=_mic_id(m["name"])))
        names[_mic_id(m["name"])] = m["name"]
    shown = ""
    if isinstance(chosen, str) and chosen:
        found = find({"name": chosen}, [Device(name=m["name"]) for m in mics])
        shown = _mic_id(found.name if found is not None else chosen)
        if found is None:
            mics.append({"id": shown, "name": f"{chosen} (not connected)", "default": False, "api": ""})
            names[shown] = chosen
    return mics, names, shown


def _mic_shown(chosen):
    """The page's number for the chosen microphone; "" for the default."""
    return _microphones(chosen)[2] if isinstance(chosen, str) and chosen else ""


def _notice():
    """src/meeting_notice.py, however the app was imported."""
    try:
        import meeting_notice
    except ImportError:
        from src import meeting_notice
    return meeting_notice


def _account_scope() -> str:
    """Which account this computer is signed in to, for "synced" (route.py):
    the scope only, never the token. "" when signed out. Never raises."""
    try:
        try:
            from src import account
        except ImportError:
            import account
        cred = account.sync_credentials()
        return str(cred.get("scope") or "") if cred else ""
    except Exception:  # noqa: BLE001
        return ""


def _system_supported() -> bool:
    try:
        try:
            from src.meetings.recorder import SystemSource
        except ImportError:
            from meetings.recorder import SystemSource
        return bool(SystemSource.supported())
    except Exception:  # noqa: BLE001
        return False


def _live_info(settings: dict) -> dict:
    """{"local": the speech model is here (live words by it, free), "provider":
    the person's provider with a key ("" none), "cost": what live words with
    that key cost, in one line, "plus": Waffler Plus writes them}. Never raises."""
    try:
        lw, tr = _engine("live"), _engine("transcribe")
        provider = lw._cloud_provider(settings)
        return {"local": bool(tr._local_model_ready()), "provider": provider,
                "cost": lw.cloud_cost_line(provider) if provider else "", "plus": lw.plus_covers_live()}
    except Exception:  # noqa: BLE001
        return {"local": False, "provider": "", "cost": "", "plus": False}


def _team_info(store) -> dict | None:
    """The team for the page: {"name", "me", "new_recordings"}, or None."""
    try:
        team = _engine("team_space").current(store)
    except Exception:  # noqa: BLE001
        return None
    if not team:
        return None
    return {"name": team["name"], "me": team["me_name"], "new_recordings": team["new_recordings"]}


def _seconds(query: dict, name: str):
    """A time in the query, as seconds, or None."""
    try:
        v = float(query.get(name, ""))
    except (TypeError, ValueError):
        return None
    return v if 0 <= v < 86_400 * 2 else None


def handle(ctl, method: str, path: str, body=None, waffler_theme: str = "") -> dict:
    """One call from the page. `ctl` is the MeetingsController."""
    try:
        return {"status": 200, "body": _route(ctl, (method or "GET").upper(), path or "", body, waffler_theme)}
    except _Reply as r:
        return {"status": r.status, "body": {"detail": r.detail, **r.extra}}
    except KeyError:
        return {"status": 404, "body": {"detail": "That note no longer exists."}}
    except Exception as e:  # noqa: BLE001 — the page shows the sentence; the type goes to the log
        ctl._log(f"[meetings] {method} {str(path).split('?')[0]} failed: {type(e).__name__}: {e}")
        from_llm = type(e).__name__ in ("LLMError", "TranscribeError")
        return {"status": 400 if from_llm else 500,
                "body": {"detail": str(e) if from_llm and str(e) else "Something went wrong."}}


def _route(ctl, method: str, raw: str, body, waffler_theme: str):
    svc = ctl._svc()
    store = svc.store
    parts = urlsplit(raw)
    query = {k: v[0] for k, v in parse_qs(parts.query, keep_blank_values=True).items()}
    seg = [unquote(s) for s in parts.path.strip("/").split("/") if s]
    body = body if isinstance(body, dict) else {}

    def note_or_404(note_id: str, segments: bool = False) -> dict:
        note = store.get_note(note_id, with_segments=segments)
        if not note or note["deleted"]:
            raise _Reply(404, "That note no longer exists.")
        return note

    def full(note_id: str) -> dict:
        note = note_or_404(note_id, segments=True)
        note["has_audio"] = svc.has_audio(note_id)
        # A meeting that has its transcript and nothing to write the notes
        # with is not a problem to report. The page says so itself in one
        # quiet line, from `local` and the keys (GET /app), and stops saying
        # it when a key or the writing model arrives. The engine's sentence
        # stays in the store for everything else that reads it.
        if note.get("error") in (_notes_need_key(), _speech_needs_setup()):
            note["error"] = ""
        # A meeting being written down in parts (Waffler Plus): the same
        # "Part 2 of 5" Home shows, from the same place (recorder.progress).
        part = svc.recorder.progress.get(note_id, "")
        if part and note.get("status") == "processing":
            note["progress"] = part
        # Where each line of the notes came from: {line's plain words: the
        # transcript lines}. Empty for a meeting written before links existed.
        note["links"] = _engine("links").for_note(store, note_id)
        note["people"] = _engine("people").people(store, note_id)    # who was there
        # A new meeting from a calendar event: what is open with these people.
        note["brief"] = None
        if not note["summary"] and _engine("people").event_of(store, note_id):
            note["brief"] = _engine("briefs").brief(store, note["people"], leave_out=note_id)
        # Who spoke: "Speaker 1", names, suggestions, and the people invited.
        note.update(_engine("speakers").for_page(store, note_id))
        # Where it went: who heard it, who wrote the notes, whether the audio
        # is here, whether it went to the account (route.py). Only facts kept.
        note["route"] = _engine("route").for_page(store, note, note["has_audio"], _account_scope())
        # Team spaces: whose space it is in, and who added a team meeting (team_space.py).
        _engine("team_space").for_page(note, _engine("team_space").current(store))
        return note

    def state() -> dict:
        # Is it hearing both sides? Read from the recorder's state, which is
        # not changed (hearing.py); the meeting bar reads the same memory.
        s = dict(svc.state())
        if s.get("recording"):
            supported = True if "system" in (s.get("sources") or []) else _system_supported()
            s["hearing"] = _engine("hearing").read(s, store.settings(), supported)
            # Live words (live.py): the draft of what is being said, never stored.
            live = getattr(svc, "live", None)
            s["live"] = live.state() if live is not None else {}
        return s

    # ── app ─────────────────────────────────────────────────────────────────
    if seg == ["app"] and method == "GET":
        try:
            from src.meetings import keys, llm, transcribe, __version__
            from src.meetings.recorder import SystemSource
        except ImportError:
            from meetings import keys, llm, transcribe, __version__
            from meetings.recorder import SystemSource
        settings = dict(store.settings())
        # What this computer does by itself, with no key: the page records
        # when there is a speech key or `speech`, and offers to write notes
        # when there is a writing key or `writing`. Two booleans, nothing else.
        local = {"speech": transcribe.local_ready(settings), "writing": llm.local_ready()}
        # Waffler Plus does both jobs, with no key and no model here: the
        # page then offers to record and never says notes need a key.
        if transcribe.uses_plus():
            local = {"speech": True, "writing": True, "plus": True}
        settings["theme"] = _theme(waffler_theme)            # the page follows Waffler's theme
        settings["mic_device"] = _mic_shown(settings.get("mic_device"))
        return {"name": "Waffler", "version": __version__, "settings": settings, "keys": keys.status(),
                "local": local,
                "local_whisper_available": False, "key_store": "waffler",
                "system_audio_supported": SystemSource.supported(), "waffler_keys_available": False,
                "data_dir": "", "templates": _engine("note_templates").listing(store)["templates"],
                "default_template": _engine("note_templates").default_id(store),
                "folders": store.folders(""), "state": state(),
                # Which voiceprint tells speakers apart and recognises people
                # (voices.py), and the voice model's download (fetched only
                # once "Recognise people by voice" is on: voice_download.py).
                "voices": {**_engine("voices").backend_status(),
                           "download": _engine("voice_download").status()},
                # Let them know: the note for the others on a call, the person's
                # words or Waffler's (src/meeting_notice.py).
                "notice": {"text": _notice().text(settings), "default": _notice().DEFAULT_NOTICE,
                           "max": _notice().MAX_CHARS},
                # Live words (live.py): what can write them here, for the
                # page's line and Settings: the model on this computer, or the
                # person's provider with the cost of using it.
                "live": _live_info(settings),
                # Team spaces (team_space.py): the person's team, for the list's
                # All / Mine / Team and a meeting's "Move to <team>". None: no team.
                "team": _team_info(store)}
    if seg == ["state"] and method == "GET":
        return state()
    if seg == ["settings"] and method == "PUT":
        try:
            from src.meetings.store import DEFAULT_SETTINGS
        except ImportError:
            from meetings.store import DEFAULT_SETTINGS
        allowed = {k: v for k, v in body.items() if k in DEFAULT_SETTINGS and k != "theme"}
        if "recording_notice" in allowed:              # one paragraph, tidied, at most 400 characters
            allowed["recording_notice"] = _notice().clean(allowed["recording_notice"])
        for switch in ("notice_reminder", "notice_explained", "live_words", "live_words_cloud",
                       "recognise_voices"):
            if switch in allowed and not isinstance(allowed[switch], bool):
                raise _Reply(400, "That setting can only be on or off.")
        if "mic_device" in allowed:
            # The page sends a microphone's number (_mic_id); its name is kept.
            # A number from a list the page had before is left as it was.
            chosen = allowed.pop("mic_device")
            if chosen in ("", None) or isinstance(chosen, str):
                allowed["mic_device"] = chosen or ""
            elif isinstance(chosen, (int, float)) and not isinstance(chosen, bool):
                names = _microphones(store.settings().get("mic_device"))[1]
                if int(chosen) in names:
                    allowed["mic_device"] = names[int(chosen)]
        out = dict(store.set_settings(allowed))
        if "recognise_voices" in allowed:
            # Turned on: the voice model is fetched now if it is not here (and
            # the next meeting uses it). Turned off: a fetch in progress stops.
            fetch = _engine("voice_download")
            if allowed["recognise_voices"]:
                fetch.start()
                _engine("voices").model_embedder(refresh=fetch.present())
            else:
                fetch.cancel()
        out["theme"] = _theme(waffler_theme)
        out["mic_device"] = _mic_shown(out.get("mic_device"))
        return out
    if seg == ["devices"] and method == "GET":
        try:
            from src.meetings.recorder import SystemSource
        except ImportError:
            from meetings.recorder import SystemSource
        return {"microphones": _microphones(store.settings().get("mic_device"))[0],
                "system_audio_supported": SystemSource.supported()}
    if seg == ["local-status"] and method == "GET":
        return {"installed": False}
    if seg and seg[0] == "keys":
        if method == "GET" and len(seg) == 1:
            try:
                from src.meetings import keys
            except ImportError:
                from meetings import keys
            return keys.status()
        raise _Reply(403, "Keys are set in Waffler's Settings.")
    if len(seg) == 2 and seg[0] == "models" and method == "GET":
        return {"models": [], "default": ""}

    # ── notes ───────────────────────────────────────────────────────────────
    if seg == ["notes"]:
        if method == "GET":
            try:                                       # All (nothing), Mine or Team
                space = _engine("store").space_of(query.get("space") or None)
            except ValueError:
                raise _Reply(400, "That isn't a space.") from None
            notes = store.list_notes(query=query.get("q", ""), folder_id=query.get("folder") or None, space=space)
            notes = _with_people(store, notes, query.get("person") or "")
            ts = _engine("team_space")
            team = ts.current(store)
            for note in notes:
                ts.for_page(note, team)
            parts = svc.recorder.progress              # the same "Part 2 of 5" Home shows
            for note in notes:
                if note["id"] in parts and note.get("status") == "processing":
                    note["progress"] = parts[note["id"]]
            return notes
        if method == "POST":
            note = store.create_note(template_id=body.get("template_id") or "general")
            ctl._on_change()
            return note
    if len(seg) == 2 and seg[0] == "notes":
        note_id = seg[1]
        if method == "GET":
            return full(note_id)
        if method == "PATCH":
            before = note_or_404(note_id)
            fields = {k: body[k] for k in _NOTE_FIELDS if body.get(k) is not None}
            if fields.get("folder_id") is not None and not any(
                    f["id"] == fields["folder_id"] for f in store.folders(before.get("space") or "")):
                raise _Reply(400, "A folder holds meetings of its own space: this one can't go in it.")
            if body.get("clear_folder"):
                fields["folder_id"] = None
            if "title" in fields:
                fields["title_locked"] = 1 if str(fields["title"]).strip() else 0
            store.update_note(note_id, **fields)
            if body.get("clear_folder"):
                with store._write:
                    store.db.execute("UPDATE notes SET folder_id=NULL WHERE id=?", (note_id,))
            if "summary" in fields and str(fields["summary"]) != str(before.get("summary") or ""):
                # The notes were changed by hand: where it went says so (route.py).
                rt = _engine("route")
                rt.note(store, note_id, rt.EDITED, "you")
            ctl._on_change()
            return full(note_id)
        if method == "DELETE":
            note_or_404(note_id)
            try:
                ctl.delete(note_id)
            except ValueError as e:                  # a team's meeting someone else added (meetings_ctl.NotTheirs)
                raise _Reply(409, str(e)) from None
            _engine("links").forget_orphans(store)
            return {"ok": True}
    if len(seg) == 3 and seg[0] == "notes" and seg[2] in ("move-to-team", "take-back") and method == "POST":
        # Team spaces: the service moves it under a new id (meetings_ctl.move_meeting).
        note_or_404(seg[1])
        moved = ctl.move_meeting(seg[1], seg[2] == "move-to-team")
        if not moved.get("ok"):
            raise _Reply(409, moved.get("error") or "That didn't work. Try again.")
        try:
            return full(moved["id"])
        except _Reply:
            return {"id": moved["id"], "moved": True}      # not here yet: the next sync brings it
    if seg == ["people"] and method == "GET":
        return _engine("people").everyone(store)
    if seg and seg[0] == "known-people":
        return _known_people(ctl, store, seg, method, body)
    if len(seg) in (3, 4) and seg[0] == "notes" and seg[2] == "people":
        return _people(store, seg, method, body, note_or_404, full)
    if len(seg) == 5 and seg[0] == "notes" and seg[2] == "segments" and seg[4] == "speaker" and method == "POST":
        # A line moved to another speaker by hand ({speaker_id}, or "new"): speakers.move_line.
        note_or_404(seg[1])
        try:
            moved = _engine("speakers").move_line(store, seg[1], seg[3], str(body.get("speaker_id") or ""))
        except KeyError:
            raise _Reply(404, "That line or speaker is no longer there.") from None
        except ValueError as e:
            raise _Reply(400, str(e)) from None
        ctl._on_change()
        return {**full(seg[1]), "moved": moved.get("moved", [])}
    if len(seg) in (3, 4) and seg[0] == "notes" and seg[2] == "segments":
        return _lines(svc, seg, method, body, note_or_404, full)
    if len(seg) == 3 and seg[0] == "notes" and seg[2] in ("export", "transcript-text"):
        ex = _engine("export_md")
        note_or_404(seg[1])
        if seg[2] == "transcript-text" and method == "GET":
            return {"text": ex.transcript_text(store, seg[1])}
        if seg[2] == "export" and method == "POST":         # to the Desktop, shown in its folder
            path = ex.save(store, seg[1], ex.folder())
            ex.reveal(path)
            return {"name": path.name}                       # never the path: no folders reach the page
        raise _Reply(404, "Not found.")
    if len(seg) == 3 and seg[0] == "notes":
        note_id, what = seg[1], seg[2]
        if what == "audio" and method == "DELETE":
            note_or_404(note_id)
            had = svc.has_audio(note_id)
            svc.delete_audio(note_id)
            if had:                                  # where it went: deleted by the person (route.py)
                rt = _engine("route")
                rt.note(store, note_id, rt.AUDIO, "deleted")
            return full(note_id)
        if what == "clip" and method == "GET":
            return _clip(svc, note_or_404, note_id, query)
        if what == "enhance" and method == "POST":
            note_or_404(note_id)
            try:
                from src.meetings import llm
            except ImportError:
                from meetings import llm
            llm.resolve_provider(store.settings())           # fail now if there is no key
            svc.enhance(note_id, body.get("template_id"))
            ctl._watch(note_id)
            return full(note_id)
        if what == "retranscribe" and method == "POST":
            note_or_404(note_id)
            if not svc.has_audio(note_id):
                raise _Reply(400, "This note's audio has been deleted.")
            svc.retranscribe(note_id)
            ctl._watch(note_id)
            return full(note_id)
        if what == "find-speakers" and method == "POST":
            # Who said what found again from the kept audio (speakers.find_again):
            # the notes stay; the page offers to rewrite them. {people: at the microphone}.
            note_or_404(note_id)
            try:
                people = svc.find_speakers(note_id)
            except FileNotFoundError:
                raise _Reply(400, "This meeting's audio has been deleted.") from None
            except ValueError as e:
                raise _Reply(409, str(e)) from None
            ctl._on_change()
            return {**full(note_id), "room_people": people}

    # ── speakers: a name for "Speaker 2", for the whole meeting ─────────────
    if len(seg) == 3 and seg[0] == "notes" and seg[2] == "speakers" and method == "POST":
        note_or_404(seg[1])
        sp = _engine("speakers")
        try:
            if body.get("dismiss"):
                sp.dismiss(store, seg[1], str(body.get("speaker_id") or ""), str(body.get("name") or ""))
            elif body.get("confirm"):
                # A name Waffler gave from the voice ("recognised") is right: it teaches the voice.
                sp.confirm(store, seg[1], str(body.get("speaker_id") or ""))
            else:
                sp.rename(store, seg[1], str(body.get("speaker_id") or ""), str(body.get("name") or ""))
                _review_names(store, seg[1], [str(body.get("name") or "")])
        except KeyError:
            raise _Reply(404, "That speaker is not in this meeting.") from None
        except ValueError as e:
            raise _Reply(400, str(e)) from None
        ctl._on_change()
        return full(seg[1])

    # ── recording (the same recording the hotkey and the bar control) ───────
    if seg == ["record", "start"] and method == "POST":
        if svc.state().get("recording"):
            raise _Reply(409, "Already recording.")
        note_id = body.get("note_id")
        # A new meeting gets the template picked for it, or the one for new meetings.
        template_id = body.get("template_id") or (None if note_id else _engine("note_templates").default_id(store))
        getattr(ctl, "before_recording", lambda: None)()    # a running check before a meeting gives way
        space, by, by_id = ("", "", "") if note_id else _engine("team_space").recording_space(store)
        try:
            note = svc.start_recording(note_id, template_id,
                                       **({"space": space, "added_by": by, "added_by_id": by_id} if space else {}))
        except KeyError:
            raise _Reply(404, "That note no longer exists.") from None
        except RuntimeError as e:
            raise _Reply(409, str(e) or "The recording couldn't start.") from None
        finally:
            getattr(ctl, "after_recording_start", lambda: None)()   # started or not: whether it records decides
        ctl._log(f"[meetings] recording started ({note['id']})")
        ctl._on_change()
        return {"note": full(note["id"]), "state": state()}
    if seg == ["record", "stop"] and method == "POST":
        result = ctl.stop()
        note_id = result.get("note_id")
        return {"note": full(note_id) if note_id else None, "state": state()}

    # ── a file dropped in ───────────────────────────────────────────────────
    if seg == ["import"] and method == "POST":
        data = body.get("file_base64") or ""
        if not data:
            raise _Reply(400, "Choose an audio file.")
        if len(data) * 3 // 4 > MAX_IMPORT_BYTES:
            raise _Reply(400, "That file is too large to import here.")
        suffix = Path(str(body.get("file_name") or "audio")).suffix
        suffix = suffix if re.fullmatch(r"\.[A-Za-z0-9]{1,5}", suffix or "") else ".bin"
        path = None
        try:
            with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
                path = Path(tmp.name)
                tmp.write(base64.b64decode(data, validate=False))
            # The file's name, without its extension, is the title until notes
            # write a better one (the title is not locked).
            note = svc.ingest_file(path, title=Path(re.split(r"[\\/]", str(body.get("file_name") or ""))[-1]).stem.strip()[:120])
        except _Reply:
            raise
        except Exception as e:  # noqa: BLE001
            refused = _decode_failure(e)
            if refused:
                # A plain sentence the frame shows as it is ("detail"), and the
                # reason for the parent window: "needs_download" on Windows is
                # where the download prompt attaches (audio_decode's docstring).
                ctl._log(f"[meetings] import: {refused['reason']}: {getattr(e, 'detail', '')}")
                raise _Reply(400, refused["error"], refused) from None
            raise _Reply(400, f"Couldn't read that audio file ({type(e).__name__}).") from None
        finally:
            if path is not None:
                path.unlink(missing_ok=True)
        ctl._on_change()
        ctl._watch(note["id"])
        return full(note["id"])

    if seg == ["ask"] and method == "POST":
        if not str(body.get("question") or "").strip():
            raise _Reply(400, "Ask a question.")
        if body.get("note_id"):
            # One meeting, during it or after: the answer can point at transcript lines.
            return _engine("ask_note").ask(svc, body["question"], body["note_id"], body.get("history") or [])
        return svc.ask(body["question"], None, body.get("history") or [], cite=True)
    if seg == ["ask", "starters"] and method == "GET":
        return {"live": _engine("ask_note").LIVE_STARTERS}

    # ── saved prompts (typed with "/" in Ask) ───────────────────────────────
    if seg and seg[0] == "prompts":
        sp = _engine("saved_prompts")
        if method in ("POST", "PUT") and len(seg) == (1 if method == "POST" else 2):
            try:
                sp.save(store, body.get("name"), body.get("prompt"), seg[1] if method == "PUT" else None)
            except ValueError as e:
                raise _Reply(400, str(e)) from None
        elif method == "DELETE" and len(seg) == 2:
            sp.delete(store, seg[1])
        elif not (method == "GET" and len(seg) == 1):
            raise _Reply(404, "Not found.")
        return sp.listing(store)

    # ── folders and templates ───────────────────────────────────────────────
    if seg and seg[0] == "folders":                      # the person's own folders (a team's stay the team's)
        if method == "POST" and len(seg) == 1:
            store.save_folder(str(body.get("name") or ""))
        elif method == "PUT" and len(seg) == 2:
            store.save_folder(str(body.get("name") or ""), seg[1])
        elif method == "DELETE" and len(seg) == 2:
            store.delete_folder(seg[1])
        elif not (method == "GET" and len(seg) == 1):
            raise _Reply(404, "Not found.")
        return store.folders("")
    if seg and seg[0] == "templates":
        nt = _engine("note_templates")
        if seg == ["templates", "default"] and method == "PUT":
            try:
                nt.set_default(store, str(body.get("id") or ""))
            except KeyError:
                raise _Reply(404, "That template no longer exists.") from None
            return nt.listing(store)
        if method in ("POST", "PUT") and len(seg) == (1 if method == "POST" else 2):
            # A template of sections (the page's editor), or a plain instruction
            # (stand-alone Natter's Settings).
            sections = body.get("sections")
            if not isinstance(sections, list):
                sections = [{"heading": "", "instruction": str(body.get("prompt") or "")}]
            try:
                nt.save(store, body.get("name"), sections, seg[1] if method == "PUT" else None)
            except ValueError as e:
                raise _Reply(400, str(e)) from None
        elif method == "DELETE" and len(seg) == 2:
            store.delete_template(seg[1])
        elif not (method == "GET" and len(seg) == 1):
            raise _Reply(404, "Not found.")
        return nt.listing(store)["templates"]

    raise _Reply(404, "Not found.")


CLIP_BUSY = "You can play a moment once the recording ends."
CLIP_GONE = "This meeting's audio isn't on this computer."


def _clip(svc, note_or_404, note_id: str, query: dict) -> dict:
    """GET /notes/<id>/clip?start=<s>&end=<s>&source=mic|system: that stretch
    of one side's kept audio, as a WAV for the page to play (clips.py).
    {"audio": base64 or "" when that side was silent there, "mime",
    "start_s", "end_s", "source", "heard": {"mic", "system"}}.

    Never while a meeting records: the computer's own sound is being
    recorded, so a moment played aloud would end up in the meeting."""
    note_or_404(note_id)
    if (svc.state() or {}).get("recording"):
        raise _Reply(409, CLIP_BUSY)
    source = str(query.get("source") or "")
    start, end = _seconds(query, "start"), _seconds(query, "end")
    if source not in ("mic", "system") or start is None or end is None or end <= start:
        raise _Reply(400, "Choose a moment to play.")
    clips = _engine("clips")
    end = min(end, start + clips.MAX_CLIP_S)
    if not clips.any_kept(note_id):
        raise _Reply(404, CLIP_GONE)
    found = clips.chunks(note_id, start, end)
    audio = clips.clip(note_id, source, start, end, found=found)
    return {"audio": base64.b64encode(clips.wav(audio)).decode("ascii") if audio is not None else "",
            "mime": "audio/wav", "start_s": round(start, 3), "end_s": round(end, 3), "source": source,
            "heard": clips.heard(note_id, start, end, found=found)}


def _lines(svc, seg, method, body, note_or_404, full):
    """Correct one transcript line (PATCH /notes/<id>/segments/<line id>
    {text}) or delete some (POST /notes/<id>/segments/delete {ids}).
    line_edits.py keeps either from coming back through sync."""
    edits = _engine("line_edits")
    note_id = seg[1]
    note_or_404(note_id)
    if len(seg) == 4 and seg[3] != "delete" and method == "PATCH":
        if not " ".join(str(body.get("text") or "").split()):
            raise _Reply(400, "A line can't be empty. Delete it instead.")
        old = _line_text(svc.store, note_id, seg[3])
        if not edits.edit_line(svc.store, note_id, seg[3], body.get("text")):
            raise _Reply(404, "That line is no longer there.")
        if old is not None:
            # A word the Vocabulary might want: asked on Settings, Words
            # (src/vocab_review.py), in the background.
            _review().soon(_review().after_line_edit, old, " ".join(str(body.get("text")).split()))
        return full(note_id)
    if seg[3:] == ["delete"] and method == "POST":
        ids = body.get("ids")
        if not isinstance(ids, list) or not ids or not all(isinstance(i, str) for i in ids):
            raise _Reply(400, "Choose the lines to delete.")
        state = svc.state() or {}
        if state.get("recording") and state.get("note_id") == note_id:
            raise _Reply(409, "Lines can be deleted once the recording ends.")
        edits.delete_lines(svc.store, note_id, ids)
        return full(note_id)
    raise _Reply(404, "Not found.")


def _review():
    """src/vocab_review.py, however the app was imported."""
    try:
        import vocab_review
    except ImportError:
        from src import vocab_review
    return vocab_review


def _line_text(store, note_id: str, segment_id: str):
    """A transcript line's words before a correction, or None."""
    try:
        row = store.db.execute("SELECT text FROM segments WHERE id=? AND note_id=?",
                               (segment_id, note_id)).fetchone()
        return str(row[0]) if row and row[0] is not None else None
    except Exception:  # noqa: BLE001
        return None


REVIEW_MAX_LINES = 3000


def _review_names(store, note_id: str, names: list) -> None:
    """Names given to a meeting's speakers or people: the review list asks
    about one the transcript spells another way. The lines are read here
    (one query), the comparing is done in the background. Never raises."""
    try:
        names = [n for n in names if isinstance(n, str) and n.strip()]
        if not names:
            return
        texts = [str(r[0]) for r in store.db.execute(
            "SELECT text FROM segments WHERE note_id=? ORDER BY start_s LIMIT ?",
            (note_id, REVIEW_MAX_LINES)) if r[0]]
        if texts:
            _review().soon(_review().after_names, names, texts)
    except Exception:  # noqa: BLE001
        pass


def review_recent_names(store, meetings: int = 20) -> None:
    """For the review list: the people and named speakers of the latest
    meetings (attendees from the calendar included) against their
    transcripts. Run on the review thread. Never raises."""
    try:
        ppl, sp = _engine("people"), _engine("speakers")
        for note in store.list_notes(limit=meetings):
            names = [p["name"] for p in ppl.people(store, note["id"]) if p.get("name") and not p.get("me")]
            names += [r["name"] for r in sp.rows(store, note["id"]).values() if r.get("name") and not r.get("me")]
            if not names:
                continue
            texts = [str(r[0]) for r in store.db.execute(
                "SELECT text FROM segments WHERE note_id=? ORDER BY start_s LIMIT ?",
                (note["id"], REVIEW_MAX_LINES)) if r[0]]
            if texts:
                _review().after_names(names, texts)
    except Exception:  # noqa: BLE001
        pass


def _with_people(store, notes: list, person: str) -> list:
    """The list with each meeting's people's names; only one person's
    meetings when `person` (people.key_of) is given."""
    ppl = _engine("people")
    if person:
        keep = set(ppl.note_ids_with(store, person))
        notes = [n for n in notes if n["id"] in keep]
    names = ppl.names_by_note(store, [n["id"] for n in notes])
    for n in notes:
        n["people"] = names.get(n["id"], [])
    return notes


def _known_people(ctl, store, seg, method, body):
    """The people Waffler knows by voice (src/meetings/people_memory.py),
    kept on this computer. docs/dev-notes/people.md has the shapes.

      GET    /known-people                       the list (no voiceprints)
      PATCH  /known-people/<id>                  {name, emails}: rename, addresses
      POST   /known-people/<id>/merge            {into}: two entries are one person
      DELETE /known-people/<id>                  forget them: their voice everywhere
      GET    /known-people/<id>/past-meetings    earlier meetings' speakers that sound like them
      POST   /known-people/<id>/past-meetings    {items: [{note_id, speaker_id}]}: name those (chosen by the person)
    """
    pm, sp = _engine("people_memory"), _engine("speakers")
    if seg == ["known-people"] and method == "GET":
        return pm.everyone(store)
    if len(seg) < 2:
        raise _Reply(404, "Not found.")
    pid = seg[1]
    if pm.get(store, pid) is None:
        raise _Reply(404, "That person is no longer known.")
    if len(seg) == 2 and method == "PATCH":
        try:
            pm.update(store, pid, name=body.get("name"), emails=body.get("emails"))
        except ValueError as e:
            raise _Reply(400, str(e)) from None
        return pm.everyone(store)
    if len(seg) == 2 and method == "DELETE":
        pm.forget(store, pid)
        ctl._on_change()
        return pm.everyone(store)
    if seg[2:] == ["merge"] and method == "POST":
        try:
            pm.merge(store, pid, str(body.get("into") or ""))
        except KeyError:
            raise _Reply(404, "That person is no longer known.") from None
        return pm.everyone(store)
    if seg[2:] == ["past-meetings"] and method == "GET":
        return {"matches": pm.past_matches(store, pid)}
    if seg[2:] == ["past-meetings"] and method == "POST":
        items = body.get("items")
        if not isinstance(items, list) or not items:
            raise _Reply(400, "Choose the meetings.")
        name, done = pm.get(store, pid)["name"], 0
        for it in items[:pm.MAX_PAST]:
            if not isinstance(it, dict):
                continue
            note = store.get_note(str(it.get("note_id") or ""))
            if not note or note["deleted"]:
                continue
            try:
                sp.rename(store, note["id"], str(it.get("speaker_id") or ""), name)
                done += 1
            except KeyError:
                continue
        ctl._on_change()
        return {"named": done, "matches": pm.past_matches(store, pid)}
    raise _Reply(404, "Not found.")


def _people(store, seg, method, body, note_or_404, full):
    """Add one person to a meeting (POST /notes/<id>/people {name, email})
    or remove one (POST /notes/<id>/people/remove {key}). Kept on this
    computer (people.py)."""
    ppl = _engine("people")
    note_id = seg[1]
    note_or_404(note_id)
    if len(seg) == 3 and method == "POST":
        if not " ".join(str(body.get("name") or "").split()):
            raise _Reply(400, "Type a name.")
        ppl.add_person(store, note_id, body.get("name"), body.get("email") or "")
        _review_names(store, note_id, [str(body.get("name") or "")])
        return full(note_id)
    if seg[3:] == ["remove"] and method == "POST":
        ppl.remove_person(store, note_id, body.get("key"))
        return full(note_id)
    raise _Reply(404, "Not found.")
