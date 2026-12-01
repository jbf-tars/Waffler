"""Ask about one meeting, during it or after (src/meetings/ask_note.py).

The answer can point at transcript lines ("[3]"), which the page turns into a
time that goes to that moment. While the meeting is still being recorded the
answer comes from the transcript so far. No model is asked in these tests."""
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.meetings import ask_note, llm  # noqa: E402
from src.meetings.store import Store  # noqa: E402

SEGS = [
    {"id": "a1", "session_n": 1, "source": "mic", "start_s": 0.0, "end_s": 5.0, "text": "Can we ship on Friday?"},
    {"id": "a2", "session_n": 1, "source": "system", "start_s": 70.0, "end_s": 75.0, "text": "Friday is fine."},
    {"id": "a3", "session_n": 1, "source": "mic", "start_s": 140.0, "end_s": 145.0, "text": "Then I'll tell the team."},
]


class Writer:
    def __init__(self, reply):
        self.reply, self.calls = reply, []

    def __call__(self, system, messages):
        self.calls.append((system, messages))
        return self.reply


def service(tmp_path, reply, recording_note=None, elapsed=150.0):
    store = Store(tmp_path / "m.db")
    note = store.create_note(template_id="general")
    store.add_segments(note["id"], [dict(s) for s in SEGS])
    state = {"recording": bool(recording_note), "note_id": recording_note or "", "note_elapsed_s": elapsed}
    svc = SimpleNamespace(store=store, llm_backend=Writer(reply), state=lambda: state)
    return svc, note["id"]


def test_an_answer_points_at_the_lines_it_used(tmp_path):
    svc, nid = service(tmp_path, "You agreed to ship on Friday [1, 2]. Also [9].")
    out = ask_note.ask(svc, "When do we ship?", nid, [])
    assert out["answer"] == "You agreed to ship on Friday [1, 2]. Also [9]."
    assert set(out["refs"]) == {"1", "2"}                          # 9 is not a line
    assert out["refs"]["2"] == {"id": "a2", "start_s": 70.0, "source": "system"}
    assert out["sources"] == [{"id": nid, "title": ""}]
    system, messages = svc.llm_backend.calls[-1]
    assert system.startswith(llm.ASK_SYSTEM) and ask_note.CITE in system
    assert "[2 1:10] Them: Friday is fine." in messages[0]["content"]
    assert messages[-1] == {"role": "user", "content": "When do we ship?"}


def test_history_is_passed_on(tmp_path):
    svc, nid = service(tmp_path, "Yes.")
    ask_note.ask(svc, "And the team?", nid, [{"role": "user", "content": "When?"},
                                           {"role": "assistant", "content": "Friday [2]."}])
    _, messages = svc.llm_backend.calls[-1]
    assert {"role": "assistant", "content": "Friday [2]."} in messages


def test_while_recording_the_answer_comes_from_the_transcript_so_far(tmp_path):
    svc, nid = service(tmp_path, "They said Friday is fine [2].", recording_note="x")
    svc.state()["note_id"] = nid
    out = ask_note.ask(svc, ask_note.LIVE_STARTERS[0]["prompt"], nid, [])
    system, messages = svc.llm_backend.calls[-1]
    assert ask_note.LIVE in system
    assert "still being recorded" in messages[0]["content"] and "2:30" in messages[0]["content"]
    assert out["refs"]["2"]["id"] == "a2" and out["live"] is True


def test_after_the_meeting_nothing_says_it_is_live(tmp_path):
    svc, nid = service(tmp_path, "Done.")
    out = ask_note.ask(svc, "Sum it up", nid, [])
    system, messages = svc.llm_backend.calls[-1]
    assert ask_note.LIVE not in system and "still being recorded" not in messages[0]["content"]
    assert out["live"] is False


def test_live_starters_are_short_plain_and_waffler_s_own():
    labels = [s["label"] for s in ask_note.LIVE_STARTERS]
    assert len(labels) == 3 and all(len(l) <= 26 and "!" not in l for l in labels)
    assert all(s["prompt"].strip() and "!" not in s["prompt"] for s in ask_note.LIVE_STARTERS)


def test_a_missing_meeting_and_no_writer(tmp_path, monkeypatch):
    svc, nid = service(tmp_path, "x")
    with pytest.raises(KeyError):
        ask_note.ask(svc, "Hi", "missing", [])
    svc.llm_backend = None
    monkeypatch.setattr(llm, "can_write", lambda settings: False)
    with pytest.raises(llm.LLMError):
        ask_note.ask(svc, "Hi", nid, [])


def test_a_meeting_with_no_transcript_yet_is_still_asked_without_numbers(tmp_path):
    store = Store(tmp_path / "m.db")
    note = store.create_note()
    store.update_note(note["id"], my_notes="Agenda: budget")
    svc = SimpleNamespace(store=store, llm_backend=Writer("The agenda is the budget."),
                          state=lambda: {"recording": False})
    out = ask_note.ask(svc, "Agenda?", note["id"], [])
    system, messages = svc.llm_backend.calls[-1]
    assert ask_note.CITE not in system and "Agenda: budget" in messages[0]["content"] and out["refs"] == {}


# ── through the page's bridge ────────────────────────────────────────────────

@pytest.fixture()
def ctl(tmp_path, monkeypatch):
    monkeypatch.setenv("WAFFLER_MEETINGS_HOME", str(tmp_path / "meetings"))
    monkeypatch.setenv("NATTER_NO_KEYRING", "1")
    from src import meetings_ctl
    monkeypatch.setattr(meetings_ctl, "_share_waffler_keys", lambda: None)
    c = meetings_ctl.MeetingsController()
    yield c
    c.shutdown()


def test_the_page_asks_one_meeting_with_links_and_all_meetings_too(ctl):
    from src import meetings_bridge
    svc = ctl._svc()
    note = svc.store.create_note()
    svc.store.add_segments(note["id"], [dict(s) for s in SEGS])
    svc.llm_backend = Writer("Friday [2].")
    r = meetings_bridge.handle(ctl, "POST", "/ask", {"question": "When?", "note_id": note["id"]})
    assert r["status"] == 200 and r["body"]["refs"]["2"]["id"] == "a2"
    r = meetings_bridge.handle(ctl, "POST", "/ask", {"question": "When?"})
    # Across all meetings the answer points at moments too (ask_all.py), with the meeting named.
    assert r["status"] == 200 and r["body"]["refs"]["2"]["note_id"] == note["id"]
    r = meetings_bridge.handle(ctl, "GET", "/ask/starters")
    assert [s["label"] for s in r["body"]["live"]] == [s["label"] for s in ask_note.LIVE_STARTERS]
