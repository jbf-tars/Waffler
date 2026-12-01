"""A meeting's people on the Meetings page: shown with the meeting, added
and removed by hand, and the list filtered by person (people.py, bridge)."""
import pytest

from src.meetings import people as P
from src.meetings.store import Store


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "m.db")


def test_add_and_remove_one(store):
    n = store.create_note("x")
    P.set_people(store, n["id"], [{"name": "Ada", "email": "ada@x.com"}], "calendar")
    assert P.add_person(store, n["id"], "  Bo  Diddley ", "") is True
    assert P.add_person(store, n["id"], "ada", "ADA@x.com") is False          # already there
    assert P.add_person(store, n["id"], "  ", "") is False
    assert [p["name"] for p in P.people(store, n["id"])] == ["Ada", "Bo Diddley"]
    assert P.people(store, n["id"])[1]["source"] == "added"
    assert P.remove_person(store, n["id"], "ada@x.com") is True
    assert P.remove_person(store, n["id"], "Bo Diddley") is True
    assert P.remove_person(store, n["id"], "nobody") is False
    assert P.people(store, n["id"]) == []


def test_a_deleted_note_takes_no_one(store):
    n = store.create_note("x")
    store.delete_note(n["id"])
    assert P.add_person(store, n["id"], "Ada", "") is False


def test_everyone_and_their_meetings(store):
    a, b, c = store.create_note("a"), store.create_note("b"), store.create_note("c")
    P.set_people(store, a["id"], [{"name": "Ada Lovelace", "email": "ada@x.com"}, {"name": "Me", "me": True}], "calendar")
    P.set_people(store, b["id"], [{"name": "Ada L.", "email": "ADA@x.com"}, {"name": "Bo"}], "calendar")
    P.add_person(store, c["id"], "Bo", "")
    store.delete_note(c["id"])
    got = P.everyone(store)
    assert [(p["name"], p["count"]) for p in got] == [("Ada Lovelace", 2), ("Bo", 1)], "me is left out; one address is one person"
    assert set(P.note_ids_with(store, got[0]["key"])) == {a["id"], b["id"]}
    assert P.note_ids_with(store, "bo") == [b["id"]]


@pytest.fixture()
def ctl(tmp_path, monkeypatch):
    monkeypatch.setenv("WAFFLER_MEETINGS_HOME", str(tmp_path / "meetings"))
    monkeypatch.setenv("NATTER_NO_KEYRING", "1")
    for name in ("GROQ_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    from src import meetings_ctl
    monkeypatch.setattr(meetings_ctl, "_share_waffler_keys", lambda: None)
    c = meetings_ctl.MeetingsController()
    yield c
    c.shutdown()


def call(ctl, method, path, body=None):
    from src import meetings_bridge
    return meetings_bridge.handle(ctl, method, path, body, waffler_theme="dark")


def test_the_page_shows_adds_removes_and_filters(ctl):
    a = call(ctl, "POST", "/notes", {})["body"]
    b = call(ctl, "POST", "/notes", {})["body"]
    r = call(ctl, "POST", f"/notes/{a['id']}/people", {"name": "Priya Shah", "email": "priya@x.com"})
    assert r["status"] == 200 and r["body"]["people"][0]["name"] == "Priya Shah"
    assert call(ctl, "POST", f"/notes/{a['id']}/people", {"name": " "})["status"] == 400
    assert call(ctl, "GET", f"/notes/{a['id']}")["body"]["people"][0]["email"] == "priya@x.com"
    ppl = call(ctl, "GET", "/people")["body"]
    assert ppl == [{"key": "priya@x.com", "name": "Priya Shah", "count": 1}]
    listed = call(ctl, "GET", "/notes?q=&folder=&person=priya%40x.com")["body"]
    assert [n["id"] for n in listed] == [a["id"]] and listed[0]["people"] == ["Priya Shah"]
    assert len(call(ctl, "GET", "/notes?q=&folder=")["body"]) == 2
    r = call(ctl, "POST", f"/notes/{a['id']}/people/remove", {"key": "priya@x.com"})
    assert r["status"] == 200 and r["body"]["people"] == []
    assert call(ctl, "POST", "/notes/missing/people", {"name": "x"})["status"] == 404
    assert b["id"]
