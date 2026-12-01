"""Who was in a meeting (src/meetings/people.py), in a store of its own."""
import pytest

from src.meetings import people as P
from src.meetings.store import Store
from src.calendar_events import Person


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "m.db")


def test_people_are_kept_in_order_without_repeats_or_blanks(store):
    note = store.create_note("Kickoff")
    n = P.set_people(store, note["id"], [
        Person("Ada Lovelace", "ada@example.com"), {"name": "ADA", "email": "ADA@example.com"},
        {"name": "  Bo\n", "email": ""}, {"name": "", "email": ""}, Person("Me", "me@example.com", True),
    ], "calendar")
    assert n == 3
    assert P.people(store, note["id"]) == [
        {"name": "Ada Lovelace", "email": "ada@example.com", "me": False, "source": "calendar"},
        {"name": "Bo", "email": "", "me": False, "source": "calendar"},
        {"name": "Me", "email": "me@example.com", "me": True, "source": "calendar"}]


def test_setting_again_replaces(store):
    note = store.create_note("x")
    P.set_people(store, note["id"], [Person("Ada")], "calendar")
    P.set_people(store, note["id"], [Person("Bo")], "Granola")
    assert [p["name"] for p in P.people(store, note["id"])] == ["Bo"]


def test_deleting_a_note_takes_its_people_and_event(store):
    note = store.create_note("x")
    P.set_people(store, note["id"], [Person("Ada", "ada@example.com")], "calendar")
    P.link_event(store, note["id"], "evt-1", 123.0)
    assert P.event_of(store, note["id"]) == {"event_id": "evt-1", "starts_at": 123.0}
    store.delete_note(note["id"])
    rows = store.db.execute("SELECT COUNT(*) FROM note_people").fetchone()[0]
    assert rows == 0 and P.event_of(store, note["id"]) is None
    assert P.set_people(store, note["id"], [Person("Ada")], "calendar") == 0     # a tombstone takes none


def test_delete_all_my_data_takes_everyone(store):
    a, b = store.create_note("a"), store.create_note("b")
    P.set_people(store, a["id"], [Person("Ada")], "calendar")
    P.set_people(store, b["id"], [Person("Bo")], "calendar")
    store.wipe()
    assert store.db.execute("SELECT COUNT(*) FROM note_people").fetchone()[0] == 0


def test_unknown_note_takes_none(store):
    assert P.set_people(store, "nope", [Person("Ada")], "calendar") == 0
    assert P.people(store, "nope") == []
