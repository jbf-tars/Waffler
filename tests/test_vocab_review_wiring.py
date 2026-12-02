"""Where the review list is fed and answered: the meetings page's line
corrections and names (src/meetings_bridge.py), the Journal's "Edit text"
and the bridge calls the Words page uses (app.py). Nothing is changed before
the person's tap, and a change goes through the page's own save."""
import ast
import json
import sys
import threading
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import atomic_json  # noqa: E402
import data_paths  # noqa: E402
import dictionary  # noqa: E402
import history_edit  # noqa: E402
import history_meta  # noqa: E402
import history_ops  # noqa: E402
import transcribe_whisper as tw  # noqa: E402
import user_messages as um  # noqa: E402
import vocab_rank  # noqa: E402
import vocab_review as vr  # noqa: E402
from _settings_fake import settings_api  # noqa: E402


# ── the meetings page ────────────────────────────────────────────────────────

@pytest.fixture()
def ctl(tmp_path, monkeypatch):
    monkeypatch.setenv("WAFFLER_MEETINGS_HOME", str(tmp_path / "meetings"))
    monkeypatch.setenv("NATTER_NO_KEYRING", "1")
    for name in ("GROQ_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(tw, "load_vocab", lambda: [])
    from src import meetings_ctl
    monkeypatch.setattr(meetings_ctl, "_share_waffler_keys", lambda: None)
    c = meetings_ctl.MeetingsController()
    yield c
    c.shutdown()


def _call(ctl, method, path, body=None):
    from src import meetings_bridge
    return meetings_bridge.handle(ctl, method, path, body, waffler_theme="dark")


def _meeting(store, lines):
    note = store.create_note(template_id="general")
    store.add_segments(note["id"], [{"start_s": i * 5.0, "end_s": i * 5.0 + 4, "text": t, "source": "system",
                                     "session_n": 1} for i, t in enumerate(lines)])
    return note


def test_correcting_a_meeting_line_asks_about_the_word(ctl):
    store = ctl._svc().store
    note = _meeting(store, ["We use grock every day.", "Fine."])
    seg = store.segments(note["id"])[0]
    r = _call(ctl, "PATCH", f"/notes/{note['id']}/segments/{seg['id']}", {"text": "We use Groq every day."})
    assert r["status"] == 200
    assert vr.wait_idle(5)
    item = vr.view([], {})["items"][0]
    assert (item["word"], item["sounds_like"], item["source"]) == ("Groq", ["grock"], "meeting")


def test_a_person_added_to_a_meeting_is_checked_against_its_transcript(ctl):
    store = ctl._svc().store
    note = _meeting(store, ["Thanks shivon, that helps.", "Yes."])
    assert _call(ctl, "POST", f"/notes/{note['id']}/people", {"name": "Siobhan Kelly"})["status"] == 200
    assert vr.wait_idle(5)
    assert [i["word"] for i in vr.view([], {})["items"]] == ["Siobhan"]


def test_the_latest_meetings_names_are_looked_at_now_and_then(ctl):
    from src import meetings_bridge
    from src.meetings import people
    store = ctl._svc().store
    note = _meeting(store, ["Over to you shivon."])
    people.set_people(store, note["id"], [{"name": "Siobhan", "email": "s@example.com"}], "calendar")
    meetings_bridge.review_recent_names(store)
    assert [i["word"] for i in vr.view([], {})["items"]] == ["Siobhan"]


# ── app.py ───────────────────────────────────────────────────────────────────

_TREE = ast.parse((ROOT / "app.py").read_text(encoding="utf-8"))
_API = next(n for n in _TREE.body if isinstance(n, ast.ClassDef) and n.name == "Api")
NAMES = ("_vocab_state", "_vocab_review_view", "get_vocab_review", "answer_vocab_review",
         "dismiss_vocab_suggestion", "edit_history_text", "set_vocab")


@pytest.fixture
def api(monkeypatch):
    data = data_paths.data_dir()
    monkeypatch.setattr(tw, "VOCAB_FILE", data / "vocab.json")
    monkeypatch.setattr(tw, "VOCAB_SOUNDS_FILE", data / "vocab_sounds.json")
    logged, changed = [], []
    import vocab_sync
    monkeypatch.setattr(vocab_sync, "changed_soon", lambda: changed.append(1))
    monkeypatch.setattr(vocab_sync, "status", lambda: {"shared": True, "state": "shared"})
    settings = settings_api(data, {})                  # "Suggest words from my edits" is off
    ns = {
        "json": json, "_log_to_file": logged.append, "_dictionary": dictionary, "_vocab_rank": vocab_rank,
        "_vocab_review_sweep": lambda: None,
        "_history_edit": history_edit, "_history_meta": history_meta, "_history_ops": history_ops,
        "_history_lock": threading.Lock(),
        "_history_cache": types.SimpleNamespace(invalidate=lambda: None),
        "_pipeline": types.SimpleNamespace(swap_last_text=lambda old, new="": None),
        "EDIT_EMPTY": um.EDIT_EMPTY, "EDIT_TOO_LONG": um.EDIT_TOO_LONG,
        "EDIT_NOT_FOUND": um.EDIT_NOT_FOUND, "EDIT_NOT_EDITABLE": um.EDIT_NOT_EDITABLE,
        "EDIT_FAILED": um.EDIT_FAILED,
    }
    ns["_load_history_for_update"] = lambda: json.loads((data / "history.json").read_text(encoding="utf-8"))
    ns["save_history"] = lambda h: atomic_json.write_json_atomic(data / "history.json", h, sleep=lambda s: None)
    nodes = [n for n in _API.body if isinstance(n, ast.FunctionDef) and n.name in NAMES]
    assert {n.name for n in nodes} == set(NAMES), "app.py Api methods moved"
    exec(compile(ast.Module(nodes, []), "<app.py Api>", "exec"), ns)

    class Api:
        _load_settings_file = lambda self: settings._load_settings_file()      # noqa: E731

    for n in NAMES:
        setattr(Api, n, ns[n])
    a = Api()
    a.data, a.logged, a.changed = data, logged, changed
    return a


def test_a_journal_edit_feeds_the_list_even_with_suggestions_off(api):
    (api.data / "history.json").write_text(json.dumps([{
        "timestamp": "2026-12-01T10:00:00", "text": "ask shivon about it",
        "styled": "Ask shivon about it."}]), encoding="utf-8")
    r = api.edit_history_text(None, "2026-12-01T10:00:00", "ask shivon about it", "Ask Siobhan about it.")
    assert r["ok"] and r["suggestions"] == []            # the Journal shows none: the switch is off
    assert vr.wait_idle(5)
    view = api.get_vocab_review()
    assert view["ok"] and view["count"] == 1 and view["shared"] is True
    assert tw.load_vocab() == []                           # nothing added without a tap


def test_the_tick_adds_through_the_ordinary_save_and_the_question_goes(api):
    vr.add_suggestions([{"word": "Siobhan", "sounds_like": ["shivon"]}], "journal")
    item = api.get_vocab_review()["items"][0]
    r = api.answer_vocab_review(item["id"], "accept")
    assert r["ok"] and r["changed"] and r["words"] == ["Siobhan"] and r["sounds_like"] == {"Siobhan": ["shivon"]}
    assert tw.load_vocab() == ["Siobhan"] and api.changed == [1]
    assert r["review"]["count"] == 0
    assert not any("shivon" in line or "Siobhan" in line for line in api.logged)


def test_edit_then_accept(api):
    vr.add_suggestions([{"word": "Siobhan", "sounds_like": ["shivon"]}], "journal")
    item = api.get_vocab_review()["items"][0]
    r = api.answer_vocab_review(item["id"], "edit", "Siobhán", "shivon, shevaun")
    assert r["ok"] and tw.load_vocab() == ["Siobhán"]
    assert tw.load_sounds_like() == {"Siobhán": ["shivon", "shevaun"]}


def test_dismiss_changes_nothing_and_never_asks_again(api):
    api.set_vocab(["Nour", "PostHog"])
    item = api.get_vocab_review()["items"][0]
    assert item["word"] == "Nour"
    r = api.answer_vocab_review(item["id"], "dismiss")
    assert r["ok"] and not r["changed"] and tw.load_vocab() == ["Nour", "PostHog"]
    assert api.get_vocab_review()["count"] == 0


def test_remove_on_a_doubt_takes_the_word_out(api):
    api.set_vocab(["Nour", "PostHog"], None, ["Nour"])
    api.changed.clear()
    item = api.get_vocab_review()["items"][0]
    r = api.answer_vocab_review(item["id"], "remove")
    assert r["ok"] and r["changed"] and tw.load_vocab() == ["PostHog"] and r["starred"] == []
    assert api.changed == [1]


def test_a_stale_question_changes_nothing(api):
    r = api.answer_vocab_review("add|nobody", "accept")
    assert not r["ok"] and r["error"]


def test_the_journal_dismiss_reaches_the_list(api):
    vr.add_suggestions([{"word": "Siobhan", "sounds_like": ["shivon"]}], "journal")
    assert api.dismiss_vocab_suggestion("Siobhan", ["shivon"])["ok"]
    assert api.get_vocab_review()["count"] == 0


def test_a_save_on_the_page_is_shared(api):
    api.set_vocab(["PostHog"])
    assert api.changed == [1]
