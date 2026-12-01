"""A meeting as a Markdown file and its transcript as text (src/meetings/export_md.py)."""
import pytest

from src.meetings import export_md, people as P
from src.meetings.store import Store


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "m.db")


def _meeting(store):
    n = store.create_note(title="Launch / pricing: Q1?")
    store.update_note(n["id"], summary="### Launch\n- Moves to 28 March", my_notes="ask about **dates**",
                      duration_s=125.0, status="ready")
    store.add_segments(n["id"], [
        {"start_s": 4, "end_s": 8, "text": "Hello there.", "source": "mic"},
        {"start_s": 9, "end_s": 12, "text": "Shall we start?", "source": "mic"},
        {"start_s": 70, "end_s": 75, "text": "Yes, the 28th works.", "source": "system"}])
    P.set_people(store, n["id"], [{"name": "Priya Shah", "email": "p@x.com"}], "calendar")
    return n


def test_markdown_has_everything_in_order(store):
    n = _meeting(store)
    md = export_md.markdown(store, n["id"])
    assert md.startswith("# Launch / pricing: Q1?\n")
    assert "With: Priya Shah" in md and "2 min" in md
    i = [md.index(h) for h in ("## Notes", "### Launch", "## My notes", "## Transcript")]
    assert i == sorted(i)
    assert "**Me** 0:04  \nHello there. Shall we start?" in md
    assert "**Them** 1:10  \nYes, the 28th works." in md


def test_transcript_as_text(store):
    n = _meeting(store)
    assert export_md.transcript_text(store, n["id"]) == (
        "Me (0:04): Hello there. Shall we start?\n\nThem (1:10): Yes, the 28th works.")


def test_the_file_is_named_from_the_title_and_never_overwrites(store, tmp_path):
    n = _meeting(store)
    a = export_md.save(store, n["id"], tmp_path)
    b = export_md.save(store, n["id"], tmp_path)
    assert a.parent == tmp_path and a.suffix == ".md" and "/" not in a.stem and ":" not in a.stem
    assert a.name.startswith("Launch pricing Q1") and a != b
    assert a.read_text(encoding="utf-8") == export_md.markdown(store, n["id"])


def test_a_missing_or_deleted_meeting_raises(store, tmp_path):
    n = _meeting(store)
    store.delete_note(n["id"])
    with pytest.raises(KeyError):
        export_md.markdown(store, n["id"])


@pytest.fixture()
def ctl(tmp_path, monkeypatch):
    monkeypatch.setenv("WAFFLER_MEETINGS_HOME", str(tmp_path / "meetings"))
    monkeypatch.setenv("NATTER_NO_KEYRING", "1")
    from src import meetings_ctl
    monkeypatch.setattr(meetings_ctl, "_share_waffler_keys", lambda: None)
    c = meetings_ctl.MeetingsController()
    yield c
    c.shutdown()


def test_the_page_saves_to_the_desktop_and_copies_text(ctl, tmp_path, monkeypatch):
    from src import meetings_bridge
    shown = []
    monkeypatch.setattr(export_md, "folder", lambda: tmp_path)
    monkeypatch.setattr(export_md, "reveal", lambda path: shown.append(path))
    n = _meeting(ctl._svc().store)
    r = meetings_bridge.handle(ctl, "POST", f"/notes/{n['id']}/export", {})
    assert r["status"] == 200 and r["body"]["name"].endswith(".md") and "path" not in r["body"]
    assert (tmp_path / r["body"]["name"]).exists() and shown
    r = meetings_bridge.handle(ctl, "GET", f"/notes/{n['id']}/transcript-text")
    assert r["body"]["text"].startswith("Me (0:04): Hello there.")
    assert meetings_bridge.handle(ctl, "POST", "/notes/missing/export", {})["status"] == 404
