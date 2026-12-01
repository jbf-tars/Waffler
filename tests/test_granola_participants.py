"""Import from Granola keeps who was in each meeting (src/meetings/granola_import.py
parse_participants, src/meetings/people.py)."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _granola_fake import FakeGranola, meeting       # noqa: E402
from src.meetings import granola_import as gi        # noqa: E402
from src.meetings import people as P                 # noqa: E402
from src.meetings.store import Store, import_id      # noqa: E402

FAST = (0.01, 0.01, 0.01)


@pytest.mark.parametrize("text,want", [
    ("Priya <priya@example.com> from Example & Co",
     [{"name": "Priya", "email": "priya@example.com", "me": False}]),
    ("Ada from Example", [{"name": "Ada", "email": "", "me": False}]),
    ("James (note creator) from Waffler <james@example.com>, Priya Shah from Acme &lt;Labs&gt; <priya@acme.com>\n"
     "- Bo <bo@example.com>",
     [{"name": "James", "email": "james@example.com", "me": True},
      {"name": "Priya Shah", "email": "priya@acme.com", "me": False},
      {"name": "Bo", "email": "bo@example.com", "me": False}]),
    ('<participant name="Ada &amp; Co" email="ada@example.com" /><participant name="Bo" />',
     [{"name": "Ada & Co", "email": "ada@example.com", "me": False}, {"name": "Bo", "email": "", "me": False}]),
    ("", []),
    ("solo@example.com", [{"name": "", "email": "solo@example.com", "me": False}]),
])
def test_parse_participants(text, want):
    chunk = f'<meeting id="x">\n<known_participants total="3">{text}</known_participants>\n<folders />'
    assert gi.parse_participants(chunk) == want


def test_no_block_no_people():
    assert gi.parse_participants('<meeting id="x"><known_participants /><folders />') == []
    assert gi.parse_participants('<meeting id="x"><folders />') == []


def test_an_import_keeps_the_people(tmp_path, _isolated_data_dir):
    store = Store(tmp_path / "m.db")
    fake = FakeGranola([meeting(1)])
    gi.connect(resource=fake.resource, open_browser=fake.browser, timeout_s=10)
    try:
        out = gi.run(store, resource=fake.resource, waits=FAST)
    finally:
        fake.close()
    assert out["imported"] == 1
    note_id = import_id("Granola", meeting(1)["id"])
    assert P.people(store, note_id) == [{"name": "Ada", "email": "", "me": False, "source": "Granola"}]
    reads = [a for t, a in fake.calls if t == "get_meetings"]
    assert reads and all(a["max_participants"] == gi.MAX_PARTICIPANTS for a in reads)
