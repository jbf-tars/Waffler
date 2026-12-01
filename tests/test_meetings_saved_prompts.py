"""Saved prompts: questions the person asks of any meeting, typed with "/"
(src/meetings/saved_prompts.py). A few come with Waffler, a follow-up email
among them; the person's own are kept in the meetings settings."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.meetings import saved_prompts as sp  # noqa: E402
from src.meetings.store import Store  # noqa: E402


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "m.db")


def test_waffler_comes_with_a_follow_up_email_and_a_few_others(store):
    listed = sp.listing(store)
    names = [p["name"] for p in listed]
    assert "Follow-up email" in names and len(names) >= 3
    assert all(p["builtin"] for p in listed)
    email = next(p for p in listed if p["name"] == "Follow-up email")
    assert "email" in email["prompt"].lower() and email["shortcut"] == "follow-up-email"
    for p in listed:
        assert "!" not in p["name"] + p["prompt"] and "Natter" not in p["prompt"]


def test_the_persons_own_are_made_changed_and_deleted(store):
    made = sp.save(store, " Risks ", "  List the risks anyone raised.  ")
    assert made["name"] == "Risks" and made["prompt"] == "List the risks anyone raised." and not made["builtin"]
    assert made["shortcut"] == "risks"
    changed = sp.save(store, "Risks and worries", "List risks and worries.", made["id"])
    assert changed["id"] == made["id"] and changed["shortcut"] == "risks-and-worries"
    assert [p["name"] for p in sp.listing(store) if not p["builtin"]] == ["Risks and worries"]
    sp.delete(store, made["id"])
    assert all(p["builtin"] for p in sp.listing(store))


def test_built_in_prompts_cannot_be_changed_or_deleted(store):
    email = next(p for p in sp.listing(store) if p["builtin"])
    with pytest.raises(ValueError):
        sp.save(store, "Mine", "x", email["id"])
    sp.delete(store, email["id"])
    assert any(p["id"] == email["id"] for p in sp.listing(store))


def test_a_prompt_needs_a_name_and_words_and_there_is_a_limit(store):
    with pytest.raises(ValueError):
        sp.save(store, "", "Words")
    with pytest.raises(ValueError):
        sp.save(store, "Name", "   ")
    long = sp.save(store, "n" * 300, "p" * 9000)
    assert len(long["name"]) == sp.MAX_NAME and len(long["prompt"]) == sp.MAX_PROMPT
    for i in range(sp.MAX_PROMPTS):
        try:
            sp.save(store, f"P{i}", "x")
        except ValueError:
            break
    assert len([p for p in sp.listing(store) if not p["builtin"]]) == sp.MAX_PROMPTS
    with pytest.raises(ValueError):
        sp.save(store, "One more", "x")


def test_a_damaged_setting_is_simply_no_prompts_of_ones_own(store):
    store.set_settings({sp.SETTING: "not a list"})
    assert all(p["builtin"] for p in sp.listing(store))
    store.set_settings({sp.SETTING: [{"id": 3}, "x", {"id": "ok", "name": "Fine", "prompt": "Yes."}]})
    assert [p["name"] for p in sp.listing(store) if not p["builtin"]] == ["Fine"]


@pytest.fixture()
def ctl(tmp_path, monkeypatch):
    monkeypatch.setenv("WAFFLER_MEETINGS_HOME", str(tmp_path / "meetings"))
    monkeypatch.setenv("NATTER_NO_KEYRING", "1")
    from src import meetings_ctl
    monkeypatch.setattr(meetings_ctl, "_share_waffler_keys", lambda: None)
    c = meetings_ctl.MeetingsController()
    yield c
    c.shutdown()


def test_the_page_lists_makes_changes_and_deletes_saved_prompts(ctl):
    from src import meetings_bridge

    def call(method, path, body=None):
        return meetings_bridge.handle(ctl, method, path, body)
    before = call("GET", "/prompts")["body"]
    made = call("POST", "/prompts", {"name": "Risks", "prompt": "List the risks."})["body"]
    mine = next(p for p in made if p["name"] == "Risks")
    assert len(made) == len(before) + 1
    assert next(p for p in call("PUT", f"/prompts/{mine['id']}", {"name": "Risks", "prompt": "Only big risks."})["body"]
                if p["id"] == mine["id"])["prompt"] == "Only big risks."
    assert call("POST", "/prompts", {"name": "", "prompt": "x"})["status"] == 400
    assert len(call("DELETE", f"/prompts/{mine['id']}")["body"]) == len(before)
