"""The Meetings page's calls for people known by voice (src/meetings_bridge.py
over people_memory.py and speakers.py): the people list, renaming, merging
and forgetting, a recognised name ticked, a line moved to another speaker,
earlier meetings offered and named only when the person picks them, and
which voiceprint is in use. docs/dev-notes/people.md describes the shapes."""
import pytest

from tests.test_people_memory import meeting, speaker_of


@pytest.fixture()
def ctl(tmp_path, monkeypatch):
    monkeypatch.setenv("WAFFLER_MEETINGS_HOME", str(tmp_path / "meetings"))
    monkeypatch.setenv("NATTER_NO_KEYRING", "1")
    for name in ("GROQ_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    from src import meetings_ctl
    monkeypatch.setattr(meetings_ctl, "_share_waffler_keys", lambda: None)
    c = meetings_ctl.MeetingsController()
    # The person turned "Recognise people by voice" on (off by default). Set
    # in the store, not through PUT /settings, which would fetch the voice
    # model (tests/test_voice_download.py covers that).
    c._svc().store.set_settings({"recognise_voices": True})
    yield c
    c.shutdown()


def call(ctl, method, path, body=None):
    from src import meetings_bridge
    return meetings_bridge.handle(ctl, method, path, body, waffler_theme="dark")


def _week(ctl):
    store = ctl._svc().store
    mon = meeting(store, "Monday", [(1, 6), (2, 6), (1, 5), (2, 5)])
    for i, name in ((0, "Sarah"), (1, "Tom")):
        r = call(ctl, "POST", f"/notes/{mon}/speakers", {"speaker_id": speaker_of(store, mon, i), "name": name})
        assert r["status"] == 200
    return store, mon


def test_the_people_list_and_a_recognised_speaker_on_the_page(ctl):
    store, _ = _week(ctl)
    people = call(ctl, "GET", "/known-people")["body"]
    assert [p["name"] for p in people] == ["Sarah", "Tom"] and all(p["voice"] for p in people)
    assert all("vec" not in p for p in people)
    tue = meeting(store, "Tuesday", [(2, 6), (1, 6), (2, 5), (1, 5)], seed=2)
    note = call(ctl, "GET", f"/notes/{tue}")["body"]
    sp = {s["label"]: s for s in note["speakers"]}
    assert set(sp) == {"Sarah", "Tom"} and sp["Sarah"]["recognised"] and not sp["Sarah"]["confirmed"]
    assert sp["Sarah"]["person_id"] == next(p["id"] for p in people if p["name"] == "Sarah")
    r = call(ctl, "POST", f"/notes/{tue}/speakers", {"speaker_id": sp["Sarah"]["id"], "confirm": True})
    after = {s["label"]: s for s in r["body"]["speakers"]}
    assert after["Sarah"]["confirmed"] and not after["Sarah"]["recognised"]
    assert call(ctl, "POST", f"/notes/{tue}/speakers", {"speaker_id": "s99", "confirm": True})["status"] == 404


def test_a_person_renamed_merged_and_forgotten(ctl):
    _week(ctl)
    people = {p["name"]: p["id"] for p in call(ctl, "GET", "/known-people")["body"]}
    r = call(ctl, "PATCH", f"/known-people/{people['Tom']}", {"name": "Tom Baker", "emails": ["tom@x.com"]})
    assert r["status"] == 200 and {p["name"] for p in r["body"]} == {"Sarah", "Tom Baker"}
    assert call(ctl, "PATCH", f"/known-people/{people['Tom']}", {"name": " "})["status"] == 400
    r = call(ctl, "POST", f"/known-people/{people['Sarah']}/merge", {"into": people["Tom"]})
    assert [p["name"] for p in r["body"]] == ["Tom Baker"]
    r = call(ctl, "DELETE", f"/known-people/{people['Tom']}")
    assert r["status"] == 200 and r["body"] == []
    assert call(ctl, "GET", f"/known-people/{people['Tom']}/past-meetings")["status"] == 404


def test_earlier_meetings_are_offered_and_named_only_when_picked(ctl):
    store = ctl._svc().store
    old = meeting(store, "Last week", [(1, 6), (3, 6), (1, 5), (3, 5)])
    old2 = meeting(store, "The week before", [(1, 6), (2, 6), (1, 5), (2, 5)], seed=5)
    _week(ctl)
    sarah = next(p["id"] for p in call(ctl, "GET", "/known-people")["body"] if p["name"] == "Sarah")
    found = call(ctl, "GET", f"/known-people/{sarah}/past-meetings")["body"]["matches"]
    assert {m["note_id"] for m in found} == {old, old2}
    assert call(ctl, "GET", f"/notes/{old}")["body"]["speakers"][0]["label"] == "Speaker 1"     # nothing changed
    pick = [m for m in found if m["note_id"] == old]
    r = call(ctl, "POST", f"/known-people/{sarah}/past-meetings", {"items": pick})
    assert r["body"]["named"] == 1 and [m["note_id"] for m in r["body"]["matches"]] == [old2]
    labels = [s["who"] for s in call(ctl, "GET", f"/notes/{old}")["body"]["segments"]]
    assert labels[0] == "Sarah"
    assert call(ctl, "POST", f"/known-people/{sarah}/past-meetings", {"items": []})["status"] == 400


def test_a_line_moved_to_another_speaker(ctl):
    store = ctl._svc().store
    note = meeting(store, "Call", [(1, 6), (2, 6), (1, 5), (2, 5)])
    segs = store.segments(note)
    b = speaker_of(store, note, 1)
    r = call(ctl, "POST", f"/notes/{note}/segments/{segs[0]['id']}/speaker", {"speaker_id": b})
    assert r["status"] == 200 and segs[0]["id"] in r["body"]["moved"]
    assert r["body"]["segments"][0]["speaker"] == b
    r = call(ctl, "POST", f"/notes/{note}/segments/{segs[2]['id']}/speaker", {"speaker_id": "new"})
    assert r["status"] == 200 and r["body"]["segments"][2]["speaker"] not in ("", b)
    assert call(ctl, "POST", f"/notes/{note}/segments/nope/speaker", {"speaker_id": b})["status"] == 404
    assert call(ctl, "POST", f"/notes/{note}/segments/{segs[1]['id']}/speaker", {"speaker_id": "s77"})["status"] == 404


def test_the_page_is_told_which_voiceprint_is_in_use_and_can_turn_learning_off(ctl):
    app = call(ctl, "GET", "/app")["body"]
    assert app["voices"]["backend"] in ("spectral", "model") and "model_present" in app["voices"]
    assert app["settings"]["recognise_voices"] is True
    r = call(ctl, "PUT", "/settings", {"recognise_voices": False})
    assert r["status"] == 200 and r["body"]["recognise_voices"] is False
