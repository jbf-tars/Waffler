"""Trust on the Meetings page (reports/trust-ui.md): where a meeting's words
went (src/meetings/route.py), hearing a moment of it (clips.py), whether a
recording hears both sides (hearing.py), letting the others on a call know
(src/meeting_notice.py, src/meeting_assist.py), the bridge calls the page uses
for them, and the meeting bar's meters. Fakes only: no device, no provider,
no clipboard, no real data folder."""
import base64
import io
import sqlite3
import sys
import threading
import wave
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

import meeting_assist as ma  # noqa: E402
import meeting_notice as mn  # noqa: E402
import notifier  # noqa: E402
import pill  # noqa: E402
from meetings import clips, hearing, links, llm, route  # noqa: E402
from meetings import transcribe as mt  # noqa: E402
from meetings.paths import audio_dir  # noqa: E402
from meetings.store import Store  # noqa: E402
from test_free_meetings import call, ctl, machine  # noqa: E402,F401

RATE = 16000


@pytest.fixture(autouse=True)
def clean_marks():
    """Each test starts with no marks on its thread (route.py keeps them per thread)."""
    route._local.marks = {"note": None, "heard": [], "written": []}
    yield
    route._local.marks = {"note": None, "heard": [], "written": []}


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "m.db")
    yield s
    s.close()


def _note(store, title="A meeting"):
    return store.create_note(title=title)["id"]


def _line(i, start, source="mic", text="Something was said here"):
    return {"id": f"l{i}", "session_n": 1, "source": source, "start_s": start, "end_s": start + 3, "text": text}


# ── where it went: marks become facts only for their own meeting ────────────

def test_the_engine_that_wrote_a_chunk_down_is_kept_for_that_meeting(store):
    a = _note(store)
    store.chunks_written(a, ["s01_000000000_mic"])          # a job for `a` starts
    route.heard_by("local")
    store.add_chunk_lines(a, [_line(1, 0.0)], ["s01_000000000_mic"])
    assert route.facts(store, a)["heard"] == ["local"]


def test_a_job_that_failed_leaves_no_mark_for_the_next_meeting(store):
    a, b = _note(store), _note(store)
    store.chunks_written(a, [])
    route.heard_by("groq")                                   # written down, then the job broke: no lines stored
    store.chunks_written(b, [])                              # the next job, for another meeting
    route.heard_by("local")
    store.add_chunk_lines(b, [_line(1, 0.0)], ["s01_000000000_mic"])
    assert route.facts(store, b)["heard"] == ["local"]
    assert route.facts(store, a)["heard"] == []


def test_lines_stored_for_another_meeting_never_take_this_jobs_marks(store):
    a, b = _note(store), _note(store)
    store.chunks_written(a, [])
    route.heard_by("openai")
    store.add_segments(b, [_line(1, 0.0)])                  # sync, an import: not this job's meeting
    assert route.facts(store, b)["heard"] == []
    store.add_chunk_lines(a, [_line(2, 4.0)], [])
    assert route.facts(store, a)["heard"] == ["openai"]


def test_a_transcript_made_again_says_who_heard_the_new_lines(store):
    a = _note(store)
    route.note(store, a, route.HEARD, "groq")
    route.heard_by("local")                                  # "Transcribe again", on its own thread: no job named
    store.replace_transcript(a)
    store.add_segments(a, [_line(1, 0.0)])
    assert route.facts(store, a)["heard"] == ["local"]


def test_fallback_in_one_meeting_names_both_engines(store):
    a = _note(store)
    store.chunks_written(a, [])
    route.heard_by("plus")
    store.add_chunk_lines(a, [_line(1, 0.0)], ["c1"])
    store.chunks_written(a, [])
    route.heard_by("local")
    store.add_chunk_lines(a, [_line(2, 5.0)], ["c2"])
    assert route.facts(store, a)["heard"] == ["plus", "local"]


def test_who_wrote_the_notes_replaces_the_writer_before_and_a_hand_edit_is_said(store):
    a = _note(store)
    route.note(store, a, route.EDITED, "you")
    route.begin_notes()
    route.written_by("groq")
    route.keep_written(store, a)
    f = route.facts(store, a)
    assert f["written"] == "groq" and f["edited"] is False
    route.begin_notes()
    route.written_by("plus")
    route.keep_written(store, a)
    assert route.facts(store, a)["written"] == "plus"
    route.begin_notes()
    route.keep_written(store, a)                             # nothing answered (it failed): kept as it was
    assert route.facts(store, a)["written"] == "plus"


def test_unknown_ways_are_never_kept(store):
    a = _note(store)
    store.chunks_written(a, [])
    route.heard_by("somebody")
    route.written_by("someone")
    store.add_chunk_lines(a, [_line(1, 0.0)], [])
    route.keep_written(store, a)
    f = route.facts(store, a)
    assert f["heard"] == [] and f["written"] == ""


def test_a_recording_here_is_noted_with_whether_its_audio_is_kept(store):
    a = _note(store)
    store.set_settings({"keep_audio": False})
    store.start_session(a)
    f = route.facts(store, a)
    assert f["here"] is True and f["keep"] == "off"
    store.set_settings({"keep_audio": True})
    store.start_session(a)                                   # Add more, with the audio kept now
    assert route.facts(store, a)["keep"] == "on"


def test_audio_is_said_from_facts_never_guessed(store):
    a, b, c, d = (_note(store) for _ in range(4))
    route.note(store, b, route.AUDIO, "deleted")
    route.note(store, c, route.HERE, "recorded")
    route.note(store, c, route.KEEP, "off")
    note = lambda nid: store.get_note(nid)                  # noqa: E731
    assert route.for_page(store, note(a), True)["audio"] == "kept"
    assert route.for_page(store, note(b), False)["audio"] == "deleted"
    assert route.for_page(store, note(c), False)["audio"] == "not_kept"
    assert route.for_page(store, note(d), False)["audio"] == "none"    # from another device, or before


def test_an_older_meeting_says_nothing_it_does_not_know(store):
    a = _note(store)
    page = route.for_page(store, store.get_note(a), False)
    assert page["heard"] == [] and page["written"] == "" and page["edited"] is False


def test_synced_means_this_version_went_in_a_push_to_this_account(store):
    import meetings_ctl
    assert route.ACCOUNT_CURSORS == meetings_ctl.ACCOUNT_CURSORS
    a = _note(store)
    note = store.get_note(a)
    assert route.sync_state(store, note, "") == "not_synced"           # never signed in, nothing sent
    assert route.sync_state(store, note, "u1@x") == "waiting"
    store.set_settings({route.ACCOUNT_CURSORS: {"pulled": "", "pushed": "2999-01-01T00:00:00+00:00", "scope": "u1@x"}})
    assert route.sync_state(store, note, "u1@x") == "synced"
    assert route.sync_state(store, note, "u2@x") == "waiting"           # another account: not this one's push
    assert route.sync_state(store, note, "") == ""                      # signed out after syncing: not said
    store.set_settings({route.ACCOUNT_CURSORS: {"pulled": "", "pushed": "2000-01-01T00:00:00+00:00", "scope": "u1@x"}})
    assert route.sync_state(store, note, "u1@x") == "waiting"           # changed since the last push
    store.set_settings({"hub_url": "http://hub.example"})
    assert route.sync_state(store, note, "u1@x") == ""


def test_deleting_a_meeting_or_all_data_takes_its_facts(store):
    a, b = _note(store), _note(store)
    for nid in (a, b):
        route.note(store, nid, route.HEARD, "local")
    store.delete_note(a)
    assert store.db.execute("SELECT count(*) FROM note_route WHERE note_id=?", (a,)).fetchone()[0] == 0
    store.wipe()
    assert store.db.execute("SELECT count(*) FROM note_route").fetchone()[0] == 0


def test_a_database_from_before_gets_the_table_and_no_facts(tmp_path):
    path = tmp_path / "old.db"
    s = Store(path)
    nid = _note(s)
    s.db.execute("DROP TABLE note_route")
    s.close()
    s = Store(path)
    assert s.db.execute("SELECT count(*) FROM note_route").fetchone()[0] == 0
    assert route.facts(s, nid)["heard"] == []
    s.close()


def test_route_never_runs_a_script_inside_the_stores_transaction(store):
    # executescript would commit add_chunk_lines' own transaction half way.
    a = _note(store)
    store.chunks_written(a, [])
    route.heard_by("local")
    store.db.execute("BEGIN")
    store.add_chunk_lines(a, [_line(1, 0.0)], ["c1"])          # inside an outer transaction
    assert store.db.in_transaction
    store.db.execute("ROLLBACK")
    assert store.segments(a) == []


def test_speech_and_writers_mark_who_answered(monkeypatch, store):
    from _meeting_fakes import speech
    monkeypatch.setattr(mt, "uses_plus", lambda: False)
    monkeypatch.setattr(mt, "uses_local", lambda settings=None: False)
    asked = []
    mt.transcribe(speech(6.0), {"transcribe_provider": "openai"},
                  backend=lambda a, provider, model, lang: asked.append(provider) or
                  [{"start": 0.5, "end": 2.0, "text": "hello there"}])
    assert asked == ["openai"] and route._local.marks["heard"] == ["openai"]
    monkeypatch.setattr(llm, "resolve_provider", lambda settings: "groq")
    monkeypatch.setattr(llm, "resolve_model", lambda provider, settings: "m")
    monkeypatch.setattr(llm, "_openai_complete", lambda *a, **k: "TITLE: A title\n\n- A point")
    a = _note(store)
    store.add_segments(a, [_line(1, 0.0)])
    links.write_linked_notes(store, a, "", "Write notes.", {})
    assert route.facts(store, a)["written"] == "groq"


# ── hear the moment ─────────────────────────────────────────────────────────

def _chunk(note_id, start_s, source, audio):
    sf.write(str(audio_dir(note_id) / f"s01_{int(round(start_s * 1000)):09d}_{source}.flac"), audio, RATE,
             format="FLAC", subtype="PCM_16")


def test_a_moment_is_cut_from_the_chunks_on_the_meetings_clock(machine, ctl):
    nid = ctl._svc().store.create_note()["id"]
    first = np.full(RATE * 10, 0.25, dtype=np.float32)
    second = np.full(RATE * 10, -0.5, dtype=np.float32)
    _chunk(nid, 0.0, "system", first)
    _chunk(nid, 20.0, "system", second)                       # 10 to 20 s: silence, never kept
    got = clips.clip(nid, "system", 8.0, 22.0)
    assert len(got) == 14 * RATE
    assert np.all(got[RATE // 2:RATE] > 0)                   # 8.5 to 9 s: the first chunk
    assert np.all(got[3 * RATE:11 * RATE] == 0)              # 11 to 19 s: silence
    assert np.all(got[12 * RATE + 400:13 * RATE] < 0)        # 20 to 21 s: the second chunk
    assert clips.clip(nid, "mic", 8.0, 22.0) is None         # nothing kept on that side
    assert clips.heard(nid, 8.0, 22.0) == {"mic": False, "system": True}
    long = clips.clip(nid, "system", 0.0, 500.0)
    assert len(long) == int(clips.MAX_CLIP_S * RATE)
    with wave.open(io.BytesIO(clips.wav(got))) as w:
        assert (w.getnchannels(), w.getsampwidth(), w.getframerate()) == (1, 2, RATE)


def test_a_quiet_moment_is_made_louder_but_never_changed_otherwise(machine, ctl):
    nid = ctl._svc().store.create_note()["id"]
    tone = (0.05 * np.sin(2 * np.pi * 300 * np.arange(RATE * 4) / RATE)).astype(np.float32)
    _chunk(nid, 0.0, "mic", tone)
    got = clips.clip(nid, "mic", 0.0, 4.0)
    assert 0.18 < float(np.max(np.abs(got))) <= 0.71                   # up to four times, never past 0.7
    assert np.corrcoef(got[1000:-1000], tone[1000:-1000])[0, 1] > 0.99  # the same sound


def test_the_page_gets_a_moment_to_play_and_never_while_recording(machine, ctl, monkeypatch):
    svc = ctl._svc()
    nid = svc.store.create_note()["id"]
    r = call(ctl, "GET", f"/notes/{nid}/clip?start=1&end=5&source=mic")
    assert r["status"] == 404 and "isn't on this computer" in r["body"]["detail"]
    _chunk(nid, 0.0, "mic", np.full(RATE * 6, 0.3, dtype=np.float32))
    r = call(ctl, "GET", f"/notes/{nid}/clip?start=1&end=5&source=mic")
    assert r["status"] == 200
    body = r["body"]
    assert body["mime"] == "audio/wav" and body["heard"] == {"mic": True, "system": False}
    with wave.open(io.BytesIO(base64.b64decode(body["audio"]))) as w:
        assert abs(w.getnframes() - 4 * RATE) < 10
    r = call(ctl, "GET", f"/notes/{nid}/clip?start=1&end=5&source=system")
    assert r["status"] == 200 and r["body"]["audio"] == ""                 # silent on that side there
    for bad in ("start=5&end=1&source=mic", "start=1&end=5&source=elsewhere", "start=x&end=5&source=mic"):
        assert call(ctl, "GET", f"/notes/{nid}/clip?{bad}")["status"] == 400
    real = svc.recorder.state
    monkeypatch.setattr(svc.recorder, "state", lambda: {**real(), "recording": True, "note_id": "other"})
    r = call(ctl, "GET", f"/notes/{nid}/clip?start=1&end=5&source=mic")
    assert r["status"] == 409 and "once the recording ends" in r["body"]["detail"]


def test_the_meeting_says_where_it_went_and_deleting_its_audio_is_kept(machine, ctl):
    svc = ctl._svc()
    nid = svc.store.create_note()["id"]
    _chunk(nid, 0.0, "mic", np.full(RATE * 2, 0.3, dtype=np.float32))
    page = call(ctl, "GET", f"/notes/{nid}")["body"]
    assert page["route"]["audio"] == "kept" and page["route"]["sync"] == "not_synced"
    page = call(ctl, "DELETE", f"/notes/{nid}/audio")["body"]
    assert page["has_audio"] is False and page["route"]["audio"] == "deleted"
    svc.store.update_note(nid, summary="- Written by the writer")
    page = call(ctl, "PATCH", f"/notes/{nid}", {"summary": "- Written by the writer"})["body"]
    assert page["route"]["edited"] is False                 # saved unchanged: not an edit
    page = call(ctl, "PATCH", f"/notes/{nid}", {"summary": "- My own words"})["body"]
    assert page["route"]["edited"] is True
    other = svc.store.create_note()["id"]                    # no audio ever: it is not called deleted
    assert call(ctl, "DELETE", f"/notes/{other}/audio")["body"]["route"]["audio"] == "none"


# ── hearing both sides ──────────────────────────────────────────────────────

class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def _state(mic=0.5, system=0.5, sources=("mic", "system"), down=(), note="n1"):
    return {"recording": True, "note_id": note, "session_n": 1, "levels": {"mic": mic, "system": system},
            "sources": list(sources), "sources_down": list(down)}


def test_silence_is_said_only_after_a_long_while_and_only_when_seen():
    clock = Clock()
    h = hearing.Hearing(clock)
    assert h.read(_state())["mic"]["state"] == "ok"
    for _ in range(int(hearing.QUIET_WARN_S["mic"] / 0.5) + 2):
        clock.t += 0.5
        out = h.read(_state(mic=0.0, system=0.4))
    assert out["mic"]["state"] == "quiet" and out["system"]["state"] == "ok"
    clock.t += 0.5
    assert h.read(_state(mic=0.3))["mic"]["state"] == "ok"       # a sound: fine again at once
    for _ in range(10):
        clock.t += 0.5
        h.read(_state(mic=0.0))
    clock.t += 200                                               # nobody looked for a while
    assert h.read(_state(mic=0.0))["mic"]["state"] == "ok"       # silence is not assumed


def test_the_other_side_may_be_quiet_longer_and_a_room_is_not_silence():
    clock = Clock()
    h = hearing.Hearing(clock)
    for _ in range(int(hearing.QUIET_WARN_S["mic"] / 0.5) + 4):
        clock.t += 0.5
        out = h.read(_state(mic=0.05, system=0.0))               # a quiet room, the others listening
    assert out["mic"]["state"] == "ok" and out["system"]["state"] == "ok"
    for _ in range(int((hearing.QUIET_WARN_S["system"] - hearing.QUIET_WARN_S["mic"]) / 0.5) + 4):
        clock.t += 0.5
        out = h.read(_state(mic=0.05, system=0.0))
    assert out["system"]["state"] == "quiet"


def test_a_stopped_missing_or_switched_off_side_is_named():
    h = hearing.Hearing(Clock())
    assert h.read(_state(down=("mic",)))["mic"]["state"] == "down"
    assert h.read(_state(sources=("mic",)), {"capture_system_audio": True})["system"]["state"] == "missing"
    assert h.read(_state(sources=("mic",)), {"capture_system_audio": False})["system"]["state"] == "off"
    assert h.read(_state(sources=("mic",)), {}, system_supported=False)["system"]["state"] == "off"
    assert h.read(_state(sources=("system",)))["mic"]["state"] == "missing"
    assert h.read({"recording": False}) == {}


def test_the_bar_gets_its_meters_and_states():
    bar = hearing.bar({"mic": {"state": "ok", "level": 0.6}, "system": {"state": "quiet", "level": 0.0}})
    assert bar == {"mic": 0.6, "system": 0.0, "states": {"mic": "ok", "system": "quiet"}}
    assert hearing.bar({}) == {}


def test_the_page_state_carries_the_hearing_while_recording(machine, ctl, monkeypatch):
    svc = ctl._svc()
    monkeypatch.setattr(svc.recorder, "state", lambda: {**_state(), "elapsed_s": 3.0, "note_elapsed_s": 3.0,
                                                        "pending_chunks": 0, "error": "", "warnings": []})
    body = call(ctl, "GET", "/state")["body"]
    assert body["hearing"]["mic"]["state"] == "ok" and body["hearing"]["system"]["state"] == "ok"
    assert ctl.bar_hearing()["states"] == {"mic": "ok", "system": "ok"}
    monkeypatch.setattr(svc.recorder, "state", lambda: {"recording": False})
    assert "hearing" not in call(ctl, "GET", "/state")["body"] and ctl.bar_hearing() == {}


def test_the_meeting_bar_takes_only_what_it_can_draw():
    src = (ROOT / "src" / "overlay_process.py").read_text(encoding="utf-8")
    start = src.index("def _apply_hear(hear):")
    ns = {"_meet_hear": {}}
    exec(src[start:src.index("\ndef _meet_tell_x", start)], ns)       # the function alone, no AppKit
    ns["_apply_hear"]({"mic": 2, "system": "x", "states": {"mic": "quiet", "system": "nonsense"}})
    assert ns["_meet_hear"] == {"mic": 1.0, "system": 0.0, "states": {"mic": "quiet", "system": "ok"}}
    ns["_apply_hear"]("not a dict")
    assert ns["_meet_hear"]["mic"] == 1.0
    assert 'MEET_TELL_LABEL = "Tell them"' in src and 'emit("meeting_notice")' in src


def test_the_overlay_sends_the_meters_with_the_bar():
    import overlay
    sent = []
    o = overlay.RecordingOverlay.__new__(overlay.RecordingOverlay)
    o._is_alive = lambda: True
    o._send = sent.append
    o._log = lambda m: None
    o.set_meeting(True, 12, hear={"mic": 0.5, "system": 0.2, "states": {"mic": "ok", "system": "ok"}})
    o.set_meeting(True, 13)
    assert sent[0]["hear"]["mic"] == 0.5 and "hear" not in sent[1]


def test_the_app_sends_the_meters_and_tell_them_reaches_the_assistant():
    app = (ROOT / "app.py").read_text(encoding="utf-8")
    clock = app[app.index("def _meeting_clock():"):app.index("def _dictations_for_ask(")]
    assert 'getattr(_meetings, "bar_hearing"' in clock and "time.sleep(MEETING_BAR_TICK_S)" in clock
    assert 'if name == "meeting_notice":' in app and "_ma.answer(_ma.NOTICE_ACTION)" in app


# ── let them know ───────────────────────────────────────────────────────────

def test_the_note_is_the_persons_words_or_wafflers():
    assert mn.text({}) == mn.DEFAULT_NOTICE and mn.DEFAULT_NOTICE.startswith("I'm taking notes with Waffler")
    assert mn.text({"recording_notice": "  Hi all,\n recording   this. "}) == "Hi all, recording this."
    assert len(mn.clean("x" * 900)) == mn.MAX_CHARS and mn.clean(42) == ""
    assert "Waffler" in mn.DEFAULT_NOTICE and "Natter" not in mn.DEFAULT_NOTICE


def _tell(**hooks):
    calls = {"paste": [], "copy": []}
    defaults = dict(platform="darwin", front_pid=lambda: 222, focus_kind=lambda: "text", own_pid=111,
                    paste=lambda w: calls["paste"].append(w) or True, copy=lambda w: calls["copy"].append(w) or True)
    defaults.update(hooks)
    return mn.let_them_know("Hello", **defaults), calls


def test_it_pastes_only_into_a_text_field_of_another_app_and_never_presses_return():
    r, calls = _tell()
    assert r == {"done": "pasted", "why": ""} and calls["paste"] == ["Hello"] and not calls["copy"]
    r, calls = _tell(front_pid=lambda: 111)                       # Waffler itself in front
    assert r["done"] == "copied" and r["why"] == "waffler_in_front" and not calls["paste"]
    for kind in ("opaque", "not_editable", "none", "blocked"):     # a password field, a button, nothing
        r, calls = _tell(focus_kind=lambda k=kind: k)
        assert r["done"] == "copied" and not calls["paste"], kind
    r, calls = _tell(paste=lambda w: False)
    assert r == {"done": "copied", "why": "paste_failed"}
    r, calls = _tell(platform="win32")
    assert r == {"done": "copied", "why": "windows"} and not calls["paste"]
    r, calls = _tell(copy=lambda w: False, focus_kind=lambda: "none")
    assert r["done"] == "failed"
    src = (ROOT / "src" / "meeting_notice.py").read_text(encoding="utf-8")
    assert "Return" in src and "send_command_key" not in src and "keystroke" not in src.lower().replace("keystrokes", "")


def test_the_pills_say_what_happened():
    for done, heading, text in (("pasted", "Notice pasted", "Pasted. Press Return to send"),
                                ("copied", "Notice copied", "Copied. Paste it in the chat")):
        h, body = mn.said({"done": done})
        assert h == heading
        p = pill.pill_for("info", h, body, [], 10)
        assert p.text == text and len(p.text.split()) <= pill.MAX_WORDS and p.button is None
    h, body = ma.notice_offer()[:2]
    buttons = ma.notice_offer()[2]
    p = pill.pill_for("info", h, body, buttons, ma.NOTICE_SECONDS)
    assert (p.kind, p.button["label"], p.button["action"]) == (pill.ASK, "Paste notice", ma.NOTICE_ACTION)
    assert p.close == ma.NOT_NOW_ACTION
    assert {"meeting_notice_offer", "meeting_notice_done"} <= set(notifier.KINDS)


class _Holder:
    def __init__(self, pid, bundle, name):
        self.pid, self.bundle_id, self.name = pid, bundle, name


@pytest.fixture
def assist(tmp_path, monkeypatch):
    store = Store(tmp_path / "a.db")

    class Svc:
        def __init__(self):
            self.store = store

        def state(self):
            return {"levels": {}}

    class Ctl:
        def __init__(self):
            self._service = Svc()
            self.recording, self.note_id = False, None

        def state(self):
            return {"recording": self.recording, "note_id": self.note_id}

    ctl_ = Ctl()
    clock = [1_800_000_000.0]
    shown, mic = [], []
    a = ma.MeetingAssist(ctl_, lambda: {}, lambda *x: shown.append(x), lambda: None,
                         holders=lambda: list(mic), own_pids={1}, calendar=None, clock=lambda: clock[0],
                         run_later=lambda fn: fn())

    def ticks(n, step=1.0):
        for _ in range(n):
            clock[0] += step
            a.tick()
    yield type("E", (), dict(store=store, ctl=ctl_, shown=shown, mic=mic, a=a, ticks=staticmethod(ticks)))
    store.close()


ZOOM = _Holder(200, "us.zoom.xos", "zoom.us")


def test_tell_them_is_offered_once_early_in_a_meeting_of_a_call(assist):
    assist.ctl.recording, assist.ctl.note_id = True, "n1"
    assist.ticks(3)
    assert assist.shown == []                                   # no call: a voice note, nothing to tell
    assist.mic.append(ZOOM)
    assist.ticks(5)
    assert [s[0] for s in assist.shown] == [ma.NOTICE_OFFER_KIND]
    assist.ticks(30)
    assert len(assist.shown) == 1                               # once a meeting


def test_tell_them_is_not_offered_late_or_when_switched_off(assist):
    offers = lambda: [s for s in assist.shown if s[0] == ma.NOTICE_OFFER_KIND]   # noqa: E731
    assist.store.set_settings({ma.NOTICE_SETTING: False})
    assist.mic.append(ZOOM)
    assist.ctl.recording, assist.ctl.note_id = True, "n1"
    assist.ticks(5)
    assert offers() == []                                        # switched off
    assist.store.set_settings({ma.NOTICE_SETTING: True})
    assist.mic.clear()
    assist.ctl.note_id = "n2"
    assist.ticks(1)
    for _ in range(int(ma.NOTICE_WITHIN_S / 30) + 2):              # ten minutes go by with no call
        assist.ticks(1, step=30.0)
    assist.mic.append(ZOOM)
    assist.ticks(3)
    assert offers() == []                                        # the call came too late in the meeting


def test_paste_notice_gives_the_note_and_says_what_became_of_it(assist, monkeypatch):
    given = []
    monkeypatch.setattr(mn, "let_them_know", lambda words, **k: given.append(words) or {"done": "pasted", "why": ""})
    assist.store.set_settings({"recording_notice": "Recording with Waffler, shout if not."})
    assert ma.MeetingAssist.owns(ma.NOTICE_ACTION)
    assist.a.on_action(ma.NOTICE_ACTION)
    assert given == ["Recording with Waffler, shout if not."]
    kind, heading = assist.shown[-1][:2]
    assert (kind, heading) == (ma.NOTICE_DONE_KIND, "Notice pasted")


def test_the_settings_keep_the_note_tidy_and_the_switches_true_or_false(machine, ctl):
    info = call(ctl, "GET", "/app")["body"]
    assert info["notice"]["text"] == mn.DEFAULT_NOTICE and info["notice"]["max"] == mn.MAX_CHARS
    assert info["settings"]["notice_reminder"] is True and info["settings"]["notice_explained"] is False
    out = call(ctl, "PUT", "/settings", {"recording_notice": "  Recording   this\ncall.  "})["body"]
    assert out["recording_notice"] == "Recording this call."
    assert call(ctl, "GET", "/app")["body"]["notice"]["text"] == "Recording this call."
    assert call(ctl, "PUT", "/settings", {"notice_reminder": "yes"})["status"] == 400
    assert call(ctl, "PUT", "/settings", {"notice_explained": True})["body"]["notice_explained"] is True


def test_only_the_files_near_the_moment_are_opened(machine, ctl, monkeypatch):
    nid = ctl._svc().store.create_note()["id"]
    for k in range(30):                                      # ten minutes of chunks
        _chunk(nid, k * 20.0, "mic", np.full(RATE * 20, 0.2, dtype=np.float32))
    opened = []
    real = sf.info
    monkeypatch.setattr(sf, "info", lambda path, *a, **k: opened.append(path) or real(path, *a, **k))
    assert clips.any_kept(nid) and not opened
    near = clips.chunks(nid, 300.0, 310.0)
    assert {round(c[1]) for c in near} >= {300} and len(opened) <= 8
    assert clips.clip(nid, "mic", 300.0, 310.0) is not None


def test_a_thread_that_only_answers_questions_holds_a_few_marks():
    for _ in range(500):
        route.written_by("groq")
        route.heard_by("local")
    assert len(route._local.marks["written"]) <= 8 and len(route._local.marks["heard"]) <= 8
