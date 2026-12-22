"""Team spaces on the desktop (the account service's docs/TEAMS.md).

Two people, James and Akash, each on a computer of their own, signed in to a
stand-in service (tests/_account_fake.py, `has_teams`). What is checked: the
two spaces sync apart, each with its own cursor; a person no longer in the
team forgets the team's copy and keeps what is theirs; a recording into the
team says so on its sync and its live words; meetings move in and out; the
Claude connector on this computer labels what it reads; and someone in no
team sees nothing new at all. No network.
"""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from src import account, claude_connector, meetings_bridge, meetings_ctl   # noqa: E402
from src.meetings import live_others, live_push, sync, team_space          # noqa: E402
from src.meetings.store import Store                                       # noqa: E402
from _account_fake import FakeAccountServer                                # noqa: E402

SERVER = "https://notes.example.test"
JAMES, AKASH = "james@example.com", "akash@example.com"


@pytest.fixture
def fake(monkeypatch):
    fake = FakeAccountServer()
    fake.has_teams = True
    monkeypatch.setenv(account.SERVER_ENV, SERVER)
    monkeypatch.setattr(account, "_digits", {})
    monkeypatch.setenv("NATTER_NO_KEYRING", "1")
    monkeypatch.delenv("NATTER_HUB_TOKEN", raising=False)
    monkeypatch.setattr(account, "_transport", fake.transport())
    monkeypatch.setattr(account, "_notice", "")
    for name in ("GROQ_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(meetings_ctl, "_share_waffler_keys", lambda: None)
    return fake


class Person:
    """One person on their own computer: a data folder, Waffler's meetings
    controller, signed in to the account."""

    def __init__(self, fake, folder: Path, monkeypatch, email: str):
        self.fake, self.folder, self.mp, self.email = fake, folder, monkeypatch, email
        folder.mkdir()
        self.use()
        self.logged, self.changes = [], []
        self.ctl = meetings_ctl.MeetingsController(log=self.logged.append, on_change=lambda: self.changes.append(1))
        assert account.start(email)["ok"]
        assert account.verify(email, fake.mailbox[email], "Mac of " + email)["ok"]
        self.user = fake.users[email]
        self.store = self.ctl._svc().store
        self.store.set_settings({"auto_enhance": False})

    def use(self):
        self.mp.setenv("WAFFLER_DATA_DIR", str(self.folder))
        self.mp.setenv("WAFFLER_MEETINGS_HOME", str(self.folder / "meetings"))
        return self

    def sync(self) -> dict:
        self.use()
        out = self.ctl.sync_now()
        assert out["ok"], out
        return out

    def note(self, title: str, space: str = "", words: str = "hello there") -> str:
        team = team_space.current(self.store) or {}
        n = self.store.create_note(title=title, space=space,
                                   added_by=team.get("me_name", "") if space else "",
                                   added_by_id=team.get("me_id", "") if space else "")
        self.store.add_segments(n["id"], [{"source": "mic", "start_s": 0.0, "end_s": 2.0, "text": words}])
        self.store.update_note(n["id"], summary="## Notes\n- " + words, status="ready")
        return n["id"]

    def titles(self, space=None) -> list:
        return sorted(n["title"] for n in self.store.list_notes(space=space))

    def close(self):
        if self.ctl._service is not None:
            self.ctl._service.account_sync = None
        self.ctl.shutdown()


@pytest.fixture
def two(fake, tmp_path, monkeypatch):
    james = Person(fake, tmp_path / "james", monkeypatch, JAMES)
    akash = Person(fake, tmp_path / "akash", monkeypatch, AKASH)
    yield james, akash
    james.close()
    akash.close()


def in_team(fake, james, akash) -> str:
    """James starts "Plane Sailing", Akash joins, both computers hear of it."""
    tid = fake.make_team(JAMES, "Plane Sailing", "James")
    fake.add_member(tid, AKASH, "Akash")
    for p in (james, akash):
        p.use()
        p.ctl.team_changed(account.team_get()["team"])
    return tid


def sync_requests(fake, space=None):
    return [r for r in fake.requests if r.path.startswith("/api/sync/")
            and (space is None or r.query.get("space") == space)]


# ── the two spaces sync apart ───────────────────────────────────────────────

def test_a_team_meeting_reaches_the_teammate_and_an_own_meeting_does_not(fake, two):
    james, akash = two
    tid = in_team(fake, james, akash)
    james.use()
    shared = james.note("Plane Sailing standup", space="team", words="the engine is fixed")
    private = james.note("My dentist", words="Tuesday at four")
    james.sync()
    assert set(fake.team_notes(tid)) == {shared}, "only the team meeting is in the team's space"
    assert set(fake.notes_of(JAMES)) == {private}, "and only the own one in James's own"
    akash.sync()
    assert akash.titles() == ["Plane Sailing standup"]
    got = akash.store.get_note(shared, with_segments=True)
    assert got["space"] == "team" and got["added_by"] == "James" and got["added_by_id"] == james.user
    assert [s["text"] for s in got["segments"]] == ["the engine is fixed"]
    # Each space keeps its own cursor.
    s = akash.store.settings()
    assert s[meetings_ctl.ACCOUNT_CURSORS]["pulled"] != s[team_space.CURSORS]["pulled"]
    assert s[team_space.CURSORS]["team_id"] == tid
    assert {r.query.get("space") for r in sync_requests(fake)} == {None, "team"}


def test_an_edit_to_a_team_meeting_goes_back_through_the_team(fake, two):
    james, akash = two
    tid = in_team(fake, james, akash)
    james.use()
    shared = james.note("Supplier call", space="team")
    james.sync()
    akash.sync()
    akash.use()
    akash.store.update_note(shared, title="Supplier call (Akash's notes)", title_locked=1)
    akash.sync()
    assert fake.team_notes(tid)[shared]["title"] == "Supplier call (Akash's notes)"
    assert shared not in fake.notes_of(AKASH), "never into Akash's own space"
    james.sync()
    assert james.titles(space="team") == ["Supplier call (Akash's notes)"]


def test_what_is_pushed_carries_no_word_of_this_computers_own_bookkeeping(fake, two):
    james, akash = two
    in_team(fake, james, akash)
    james.use()
    james.note("Shared", space="team")
    james.note("Mine")
    fake.requests.clear()
    james.sync()
    for r in fake.calls("POST", "/api/sync/push"):
        for n in json.loads(r.body)["notes"]:
            assert not {"space", "added_by", "added_by_id"} & set(n)


def test_a_team_meeting_is_never_taken_from_the_own_space_pull_or_the_other_way(fake, two, tmp_path):
    """A note this computer holds in one space is left alone by the other's pull."""
    store = Store(tmp_path / "x.db")
    n = store.create_note(title="Team one", space="team", added_by="James", added_by_id="u1")
    row = store.export_changes("", space="team")["notes"][0]
    assert store.import_changes({"notes": [{**row, "title": "Hijacked", "updated_at": "2099-01-01T00:00:00+00:00"}]},
                                space="")["applied"] == 0
    assert store.get_note(n["id"])["title"] == "Team one"
    assert store.export_changes("", space="")["notes"] == []


# ── no longer in the team ───────────────────────────────────────────────────

def test_removed_from_the_team_the_teams_copy_goes_and_their_own_stays(fake, two):
    james, akash = two
    tid = in_team(fake, james, akash)
    james.use()
    james.note("Team plans", space="team")
    james.sync()
    akash.use()
    own = akash.note("Akash's own")
    akash.sync()
    assert akash.titles() == ["Akash's own", "Team plans"]
    # Something of Akash's the team has not had yet: recorded into the team just now.
    akash.use()
    unsent = akash.note("Akash, just recorded", space="team")
    james.use()
    assert account.team_remove(akash.user)["ok"]          # the owner takes him out
    akash.use()
    out = akash.ctl.sync_now()
    assert out["ok"], out
    assert akash.titles() == ["Akash's own", "Akash, just recorded"]
    kept = akash.store.get_note(unsent)
    assert kept["space"] == "" and kept["added_by"] == ""
    assert team_space.current(akash.store) is None
    assert akash.store.settings()[team_space.CURSORS] == {}
    assert any("forgotten" in line for line in akash.logged)
    assert own in fake.notes_of(AKASH)
    akash.sync()
    assert unsent in fake.notes_of(AKASH), "what was kept is his own now, and syncs as such"
    assert unsent not in fake.team_notes(tid)


def test_a_404_no_team_on_the_teams_sync_forgets_at_once(fake, two):
    james, akash = two
    tid = in_team(fake, james, akash)
    james.use()
    james.note("Team plans", space="team")
    james.sync()
    akash.sync()
    del fake.members[akash.user]                          # he left on his phone
    akash.use()
    fake.requests.clear()
    assert akash.ctl.sync_now()["ok"]
    assert [r.query.get("space") for r in fake.calls("GET", "/api/sync/changes")][-1] == "team"
    assert akash.titles() == [] and team_space.current(akash.store) is None
    assert fake.team_notes(tid), "the team keeps what it holds"


def test_a_meeting_being_recorded_into_the_team_becomes_their_own_when_they_are_removed(fake, two):
    james, akash = two
    in_team(fake, james, akash)
    akash.use()
    nid = akash.store.create_note(title="Recording now", space="team", added_by="Akash",
                                  added_by_id=akash.user)["id"]
    akash.store.update_note(nid, status="recording")
    del fake.members[akash.user]
    akash.ctl.forget_team()
    note = akash.store.get_note(nid)
    assert note and note["space"] == "" and note["status"] == "recording"


def _recorded_here(person, title, **more) -> str:
    """A finished meeting with its recording on this computer (recordings are never synced)."""
    nid = person.note(title, **more)
    folder = person.store.audio_root / nid
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "mic-00000.flac").write_bytes(b"the only copy of this recording")
    return nid


@pytest.mark.parametrize("how", ["left", "another team", "found on a sync"])
def test_a_recording_on_this_computer_outlives_the_team(fake, two, how):
    """What someone recorded into the team stayed in the team when they left, but the
    recording itself, which is only ever on their own computer, was deleted with the copy."""
    james, akash = two
    in_team(fake, james, akash)
    akash.use()
    mine = _recorded_here(akash, "I recorded this", space="team")
    akash.sync()
    akash.sync()                                          # sent, and heard back from the team
    assert akash.store.get_note(mine)["space"] == "team"
    james.use()
    james.note("James recorded this", space="team")
    james.sync()
    akash.sync()
    assert sorted(akash.titles()) == ["I recorded this", "James recorded this"]
    del fake.members[akash.user]
    akash.use()
    if how == "left":
        akash.ctl.forget_team()
    elif how == "another team":
        fake.make_team(AKASH, "Akash & Co", "Akash")
        akash.ctl.team_changed(account.team_get()["team"])
    else:
        akash.sync()
    assert akash.titles() == ["I recorded this"], "a teammate's meeting goes, his own stays"
    note = akash.store.get_note(mine)
    assert note["space"] == "" and not note["added_by_id"]
    assert (akash.store.audio_root / mine / "mic-00000.flac").read_bytes() == b"the only copy of this recording"
    akash.sync()
    assert mine in fake.notes_of(AKASH), "and it is sent to his own space"


def test_another_team_now_starts_again_from_nothing(fake, two):
    james, akash = two
    in_team(fake, james, akash)
    james.use()
    james.note("Old team's meeting", space="team")
    james.sync()
    akash.sync()
    del fake.members[akash.user]
    other = fake.make_team(AKASH, "Akash & Co", "Akash")
    akash.use()
    akash.ctl.team_changed(account.team_get()["team"])
    assert akash.titles() == []
    assert team_space.current(akash.store)["id"] == other
    akash.sync()
    assert akash.store.settings()[team_space.CURSORS]["team_id"] == other


# ── with no team nothing changes ────────────────────────────────────────────

def test_with_no_team_the_round_is_the_one_from_before(fake, tmp_path, monkeypatch):
    fake.has_teams = False                                # a service from before teams
    james = Person(fake, tmp_path / "james", monkeypatch, JAMES)
    try:
        nid = james.note("Mine")
        fake.requests.clear()
        james.sync()
        assert all("space" not in r.query for r in fake.requests)
        assert [r.path for r in fake.requests if not r.path.startswith("/api/sync/")] == ["/api/team"]
        assert team_space.current(james.store) is None
        assert set(fake.notes_of(JAMES)) == {nid}
        page = meetings_bridge.handle(james.ctl, "GET", "/app")["body"]
        assert page["team"] is None
        listed = meetings_bridge.handle(james.ctl, "GET", "/notes")["body"]
        assert "added_by" not in listed[0] and "team" not in listed[0] and "space" not in {
            k for k in listed[0] if k == "space" and listed[0][k]}
        fake.requests.clear()
        james.sync()
        assert [r.path for r in fake.requests if not r.path.startswith("/api/sync/")] == [], \
            "what the team is is asked every few minutes, not every round"
    finally:
        james.close()


# ── recording into the team ─────────────────────────────────────────────────

def test_new_recordings_go_to_the_team_when_chosen_and_say_so(fake, two):
    james, akash = two
    tid = in_team(fake, james, akash)
    james.use()
    answer = account.team_set(new_recordings="team")
    assert answer["ok"] and answer["team"]["you"]["new_recordings"] == "team"
    james.ctl.team_changed(answer["team"])
    svc = james.ctl._svc()
    svc.recorder.start = lambda note_id: None             # no microphone in a test
    out = james.ctl.start()
    assert out["ok"], out
    nid = james.store.list_notes(limit=1)[0]["id"]
    note = james.store.get_note(nid)
    assert note["space"] == "team" and note["added_by"] == "James" and note["added_by_id"] == james.user
    # Its live words say the team's space.
    sent = []
    pusher = live_push.LivePusher(james.store, lambda: {"recording": True, "note_id": nid, "note_elapsed_s": 5},
                                  lambda m, p, b: (sent.append((m, p, b)), (200, {"ok": True, "words": True}, None))[1],
                                  device="James's Mac", confirm_team=james.ctl.confirm_team)
    pusher.tick()
    assert sent and sent[0][2]["space"] == "team"
    # Its sync goes to the team's space.
    fake.requests.clear()
    james.sync()
    assert nid in fake.team_notes(tid) and nid not in fake.notes_of(JAMES)
    pushed = [r for r in fake.calls("POST", "/api/sync/push") if nid in r.body.decode()]
    assert pushed and all(r.query.get("space") == "team" for r in pushed)


def _recording_on_an_old_choice(fake, james, akash):
    """James's computer has "new recordings go to the team"; on his phone he then chose "Me",
    and this computer, asked a moment before, has not heard. He records."""
    tid = in_team(fake, james, akash)
    james.use()
    james.ctl.team_changed(account.team_set(new_recordings="team")["team"])
    fake.members[james.user]["new_recordings"] = "me"            # on another device
    james.ctl._svc().recorder.start = lambda note_id: None
    assert james.ctl.start()["ok"]
    nid = james.store.list_notes(limit=1)[0]["id"]
    assert james.store.get_note(nid)["space"] == "team"
    james.store.add_segments(nid, [{"source": "mic", "start_s": 0.0, "end_s": 2.0, "text": "a private word"}])
    sent = []
    pusher = live_push.LivePusher(james.store, lambda: {"recording": True, "note_id": nid, "note_elapsed_s": 5},
                                  lambda m, p, b: (sent.append(b), (200, {"ok": True, "words": True}, None))[1],
                                  device="James's Mac", confirm_team=james.ctl.confirm_team)
    return tid, nid, sent, pusher


def test_a_recording_never_reaches_the_team_on_a_choice_changed_elsewhere(fake, two):
    james, akash = two
    tid, nid, _sent, _pusher = _recording_on_an_old_choice(fake, james, akash)
    james.store.update_note(nid, summary="## Notes", status="ready")
    james.sync()
    note = james.store.get_note(nid)
    assert note["space"] == "" and note["added_by"] == "" and note["added_by_id"] == ""
    assert nid not in fake.team_notes(tid)
    james.sync()
    assert nid in fake.notes_of(JAMES) and nid not in fake.team_notes(tid)
    akash.sync()
    assert akash.titles("team") == []


def test_live_words_never_reach_the_team_on_a_choice_changed_elsewhere(fake, two):
    _tid, nid, sent, pusher = _recording_on_an_old_choice(fake, *two)
    pusher.tick()
    assert sent and all("space" not in b for b in sent)          # as the person's own, at once
    assert two[0].store.get_note(nid)["space"] == ""


def test_with_no_answer_about_the_team_nothing_is_sent_to_it_yet(fake, two):
    james, akash = two
    tid, nid, sent, pusher = _recording_on_an_old_choice(fake, james, akash)
    fake.members[james.user]["new_recordings"] = "team"          # the choice stands after all
    fake.offline = True
    pusher.tick()
    assert sent == [] and james.store.get_note(nid)["space"] == "team"
    fake.offline = False
    pusher.tick()
    assert sent and sent[-1]["space"] == "team"
    asked = len(fake.calls("GET", "/api/team"))
    pusher.tick()
    assert len(fake.calls("GET", "/api/team")) == asked, "asked once for a recording, not every round"
    james.store.update_note(nid, summary="## Notes", status="ready")
    james.sync()
    assert nid in fake.team_notes(tid)


def test_the_meetings_page_record_button_follows_the_setting_too(fake, two):
    james, akash = two
    in_team(fake, james, akash)
    james.use()
    james.ctl.team_changed(account.team_set(new_recordings="team")["team"])
    james.ctl._svc().recorder.start = lambda note_id: None
    got = meetings_bridge.handle(james.ctl, "POST", "/record/start", {})
    assert got["status"] == 200, got
    assert got["body"]["note"]["space"] == "team" and got["body"]["note"]["team"] == "Plane Sailing"
    james.ctl.team_changed(account.team_set(new_recordings="me")["team"])
    assert team_space.recording_space(james.store) == ("", "", "")


def test_an_own_meeting_being_recorded_carries_no_space(tmp_path):
    store = Store(tmp_path / "m.db")
    nid = store.create_note(title="Mine")["id"]
    sent = []
    pusher = live_push.LivePusher(store, lambda: {"recording": True, "note_id": nid, "note_elapsed_s": 5},
                                  lambda m, p, b: (sent.append(b), (200, {"ok": True, "words": False}, None))[1],
                                  device="Mac")
    pusher.tick()
    assert sent and "space" not in sent[0]


def test_live_words_refused_with_no_team_make_the_meeting_their_own(tmp_path):
    store = Store(tmp_path / "m.db")
    nid = store.create_note(title="Team", space="team", added_by="Akash", added_by_id="u2")["id"]
    told = []
    pusher = live_push.LivePusher(store, lambda: {"recording": True, "note_id": nid, "note_elapsed_s": 5},
                                  lambda m, p, b: (404, {"code": "no_team", "detail": "You are not in a team."}, None),
                                  device="Mac", on_no_team=lambda: told.append(1))
    pusher.tick()
    assert told == [1]


# ── live: a teammate recording ──────────────────────────────────────────────

def test_a_teammate_recording_shows_with_their_name_and_no_stop():
    mid, mine_elsewhere = "a" * 32, "b" * 32

    def send(method, path, body):
        if path == "/api/live?space=team":
            return 200, {"meetings": [
                {"id": mid, "source": "phone", "device": "iPhone", "title": "Site visit", "state": "recording",
                 "started_at": "2026-12-21T10:00:00+00:00", "so_far_s": 60.0, "quiet_s": 0,
                 "by": {"id": "u2", "name": "Akash"}, "mine": False},
                {"id": mine_elsewhere, "source": "phone", "device": "iPhone", "title": "", "state": "recording",
                 "started_at": "2026-12-21T10:00:00+00:00", "so_far_s": 30.0, "quiet_s": 0,
                 "by": {"id": "u1", "name": "James"}, "mine": True}]}, None
        if path == "/api/live":
            return 200, {"meetings": []}, None
        return 200, {"ok": True}, None
    others = live_others.LiveOthers(lambda: {"recording": False}, send, device="Mac",
                                    team=lambda: {"id": "t" * 32, "name": "Plane Sailing"})
    others.refresh()
    rows = {m["id"]: m for m in others.snapshot()["meetings"]}
    assert rows[mid]["by"] == "Akash" and rows[mid]["can_stop"] is False
    assert rows[mine_elsewhere]["by"] == "" and rows[mine_elsewhere]["can_stop"] is True
    assert others.stop(mid) == {"ok": False, "error": "Only the person recording it can stop it."}


def test_with_no_team_the_team_list_is_never_asked_for():
    asked = []
    others = live_others.LiveOthers(lambda: {}, lambda m, p, b: (asked.append(p), (200, {"meetings": []}, None))[1],
                                    team=lambda: None)
    others.refresh()
    assert asked == ["/api/live"]


# ── moving a meeting in and out ─────────────────────────────────────────────

def test_a_meeting_moves_into_the_team_with_its_audio_and_is_taken_back(fake, two):
    james, akash = two
    tid = in_team(fake, james, akash)
    james.use()
    nid = james.note("Quote for the hull", words="eleven thousand")
    audio = james.store.audio_root / nid
    audio.mkdir(parents=True)
    (audio / "mic-0001.flac").write_bytes(b"x")
    moved = meetings_bridge.handle(james.ctl, "POST", f"/notes/{nid}/move-to-team")
    assert moved["status"] == 200, moved
    new = moved["body"]["id"]
    assert new != nid and moved["body"]["space"] == "team" and moved["body"]["added_by_me"] is True
    assert james.store.get_note(nid) is None or james.store.get_note(nid)["deleted"]
    assert (james.store.audio_root / new / "mic-0001.flac").exists() and not audio.exists()
    assert new in fake.team_notes(tid) and fake.notes_of(JAMES)[nid]["deleted"]
    # Akash sees it, and cannot take it back out: only James can.
    akash.sync()
    assert akash.titles(space="team") == ["Quote for the hull"]
    refused = meetings_bridge.handle(akash.ctl, "POST", f"/notes/{new}/take-back")
    assert refused["status"] == 409 and "Only the person who added" in refused["body"]["detail"]
    james.use()
    back = meetings_bridge.handle(james.ctl, "POST", f"/notes/{new}/take-back")
    assert back["status"] == 200, back
    assert back["body"]["space"] == "mine" and back["body"]["title"] == "Quote for the hull"
    assert james.titles(space="team") == [] and james.titles(space="") == ["Quote for the hull"]
    akash.sync()
    assert akash.titles() == []


def test_a_meeting_still_being_written_is_not_moved(fake, two):
    james, akash = two
    in_team(fake, james, akash)
    james.use()
    nid = james.note("Busy")
    james.store.update_note(nid, status="processing")
    fake.requests.clear()
    out = james.ctl.move_meeting(nid, True)
    assert out == {"ok": False, "error": meetings_ctl.MOVE_BUSY}
    assert not [r for r in fake.requests if "/api/team/meetings" in r.path]


def test_no_team_no_move(fake, tmp_path, monkeypatch):
    james = Person(fake, tmp_path / "james", monkeypatch, JAMES)
    try:
        nid = james.note("Mine")
        assert james.ctl.move_meeting(nid, True) == {"ok": False, "error": meetings_ctl.NOT_IN_TEAM}
    finally:
        james.close()


# ── the Meetings page: All / Mine / Team ─────────────────────────────────────

def test_the_page_lists_both_spaces_labelled_and_filters_them(fake, two):
    james, akash = two
    in_team(fake, james, akash)
    akash.use()
    akash.note("Akash's site visit", space="team")
    akash.sync()
    james.use()
    james.note("My own notes")
    james.sync()
    every = meetings_bridge.handle(james.ctl, "GET", "/notes")["body"]
    by_title = {n["title"]: n for n in every}
    assert by_title["Akash's site visit"]["team"] == "Plane Sailing"
    assert by_title["Akash's site visit"]["added_by"] == "Akash" and by_title["Akash's site visit"]["added_by_me"] is False
    assert by_title["My own notes"]["space"] == "mine"
    assert [n["title"] for n in meetings_bridge.handle(james.ctl, "GET", "/notes?space=team")["body"]] == ["Akash's site visit"]
    assert [n["title"] for n in meetings_bridge.handle(james.ctl, "GET", "/notes?space=mine")["body"]] == ["My own notes"]
    assert meetings_bridge.handle(james.ctl, "GET", "/notes?space=everyone")["status"] == 400
    app = meetings_bridge.handle(james.ctl, "GET", "/app")["body"]
    assert app["team"] == {"name": "Plane Sailing", "me": "James", "new_recordings": "me"}


def test_an_invitation_says_whether_the_service_emailed_it(fake, two):
    james, _akash = two
    fake.make_team(JAMES, "Plane Sailing", "James")
    james.use()
    for service, said in ((None, False), (False, False), (True, True)):
        fake.emails_invites = service
        r = account.team_invite("sam@example.com")
        assert r["ok"] and r["emailed"] is said and r["team"]["invited"] == [{"email": "sam@example.com"}]


def test_a_team_meeting_is_deleted_by_who_added_it_or_the_owner(fake, two):
    """The account puts back a meeting deleted by anybody else, so Waffler does not delete it."""
    james, akash = two
    in_team(fake, james, akash)                          # James is the owner
    james.use()
    by_james = james.note("Budget", space="team")
    james.sync()
    akash.use()
    by_akash = akash.note("Site visit", space="team")
    akash.sync()

    page = {n["title"]: n for n in meetings_bridge.handle(akash.ctl, "GET", "/notes")["body"]}
    assert page["Budget"]["can_delete"] is False and page["Site visit"]["can_delete"] is True
    said = meetings_bridge.handle(akash.ctl, "DELETE", f"/notes/{by_james}")
    assert said["status"] == 409 and "owner" in said["body"]["detail"]
    assert akash.titles("team") == ["Budget", "Site visit"]

    james.sync()
    page = {n["title"]: n for n in meetings_bridge.handle(james.ctl, "GET", "/notes")["body"]}
    assert page["Budget"]["can_delete"] and page["Site visit"]["can_delete"]
    assert meetings_bridge.handle(james.ctl, "DELETE", f"/notes/{by_akash}")["status"] == 200
    assert james.titles("team") == ["Budget"]


def test_a_team_meeting_with_nobody_named_on_it_is_the_accounts_to_judge():
    member = {"role": "member", "me_id": "u2"}
    assert team_space.may_delete({"space": "team", "added_by_id": ""}, member)
    assert team_space.may_delete({"space": "team", "added_by_id": "u2"}, member)
    assert not team_space.may_delete({"space": "team", "added_by_id": "u1"}, member)
    assert team_space.may_delete({"space": "", "added_by_id": ""}, None)


# ── Settings, Account: the team ─────────────────────────────────────────────

def test_start_invite_join_and_leave(fake, two):
    james, akash = two
    james.use()
    assert account.team_get() == {"ok": True, "team": None, "invites": []}
    made = account.team_create("Plane Sailing", "James")
    assert made["ok"] and made["team"]["name"] == "Plane Sailing" and made["team"]["role"] == "owner"
    assert account.team_invite("Not an address")["reason"] == "bad_email"
    invited = account.team_invite("Akash@Example.com")
    assert [i["email"] for i in invited["team"]["invited"]] == [AKASH]
    akash.use()
    waiting = account.team_get()
    assert waiting["team"] is None and waiting["invites"][0]["team_name"] == "Plane Sailing"
    assert waiting["invites"][0]["invited_by"] == "James"
    joined = account.team_join(waiting["invites"][0]["team_id"], "Akash")
    assert joined["ok"] and {m["name"] for m in joined["team"]["members"]} == {"James", "Akash"}
    assert account.team_rename("Not allowed")["reason"] == "owner_only"
    left = account.team_leave()
    assert left == {"ok": True, "team": None, "invites": [], "left": True}
    james.use()
    assert account.team_leave()["reason"] == "last_member"
    assert account.team_delete("")["reason"] == "unconfirmed"
    assert account.team_delete("DELETE")["deleted"] is True


def test_decline_and_a_service_from_before_teams(fake, two):
    james, akash = two
    james.use()
    account.team_create("Plane Sailing", "James")
    account.team_invite(AKASH)
    akash.use()
    tid = account.team_get()["invites"][0]["team_id"]
    assert account.team_decline(tid) == {"ok": True, "team": None, "invites": []}
    fake.has_teams = False
    out = account.team_get()
    assert out["ok"] is False and out["reason"] == "no_teams"


# ── the Claude connector on this computer ───────────────────────────────────

@pytest.fixture
def local(tmp_path, monkeypatch):
    monkeypatch.setenv("WAFFLER_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("WAFFLER_MEETINGS_HOME", str(tmp_path / "data" / "meetings"))
    store = claude_connector._store()
    mine = store.create_note(title="Dentist")["id"]
    store.update_note(mine, summary="## Tuesday\n- at four", status="ready")
    store.add_segments(mine, [{"source": "mic", "start_s": 0, "end_s": 2, "text": "the hull quote"}])
    theirs = store.create_note(title="Hull survey", space="team", added_by="Akash", added_by_id="u2")["id"]
    store.update_note(theirs, summary="## Survey\n- hull is sound", status="ready")
    store.add_segments(theirs, [{"source": "mic", "start_s": 0, "end_s": 2, "text": "the hull is sound"}])
    return store, mine, theirs


def in_local_team(store):
    team_space.remember(store, {"id": "c" * 32, "name": "Plane Sailing", "role": "owner", "me_id": "u1",
                                "me_name": "James", "new_recordings": "me"})


def test_the_connector_labels_each_meeting_with_its_space_and_who_added_it(local):
    store, mine, theirs = local
    in_local_team(store)
    found = {m["id"]: m for m in claude_connector.search_meetings()["meetings"]}
    assert found[mine]["space"] == "mine" and found[mine]["added_by"] == "you" and "team" not in found[mine]
    assert found[theirs] == {**found[theirs], "space": "team", "team": "Plane Sailing", "added_by": "Akash"}
    assert [m["id"] for m in claude_connector.search_meetings(space="team")["meetings"]] == [theirs]
    assert [m["id"] for m in claude_connector.search_meetings(space="mine")["meetings"]] == [mine]
    assert claude_connector.search_meetings(space="theirs")["error"] == claude_connector.SPACE_WORDS
    got = claude_connector.get_meetings([mine, theirs])["meetings"]
    assert [(m["space"], m["added_by"]) for m in got] == [("mine", "you"), ("team", "Akash")]
    passages = claude_connector.search_transcripts(["hull"])["passages"]
    assert {(p["meeting_id"], p["space"]) for p in passages} == {(mine, "mine"), (theirs, "team")}
    assert claude_connector.search_transcripts(["hull"], space="team")["count"] == 1
    assert claude_connector.get_meeting_transcript(theirs)["added_by"] == "Akash"
    assert claude_connector.get_meeting_transcript(theirs, space="mine")["error"] == "Meeting not found."
    assert claude_connector.get_latest_meeting(space="mine")["meeting"]["id"] == mine


def test_the_connector_offers_space_only_to_someone_in_a_team(local):
    store, mine, theirs = local
    plain = claude_connector.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
    assert all("space" not in t["inputSchema"]["properties"] for t in plain)
    init = claude_connector.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert init["result"]["instructions"] == claude_connector.INSTRUCTIONS
    in_local_team(store)
    spaced = {t["name"]: t for t in claude_connector.handle(
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["result"]["tools"]}
    assert "space" in spaced["search_meetings"]["inputSchema"]["properties"]
    assert "space" not in spaced["get_recent_dictations"]["inputSchema"]["properties"]
    init = claude_connector.handle({"jsonrpc": "2.0", "id": 3, "method": "initialize", "params": {}})
    assert "in a team" in init["result"]["instructions"]
    called = claude_connector.call_tool("search_meetings", {"space": "team"})
    assert [m["id"] for m in json.loads(called["content"][0]["text"])["meetings"]] == [theirs]


def test_with_no_team_the_connector_answers_as_before(local):
    store, mine, theirs = local
    store.forget_space("team")
    found = claude_connector.search_meetings()["meetings"]
    assert [m["id"] for m in found] == [mine]
    assert not {"space", "added_by", "team"} & set(found[0])
    assert claude_connector.search_meetings(space="team")["error"] == claude_connector.NO_TEAM
    assert claude_connector.list_meeting_folders() == {"folders": []}


def test_the_connector_files_and_imports_into_the_team_only_when_asked(local):
    store, mine, theirs = local
    in_local_team(store)
    folder = claude_connector.create_meeting_folder("Boats", space="team")["folder"]
    assert folder["space"] == "team"
    own = claude_connector.create_meeting_folder("Boats")["folder"]
    assert own["id"] != folder["id"] and own["space"] == "mine"
    assert claude_connector.move_meetings_to_folder([theirs, mine], folder["id"], space="team") == {
        "content_advisory": claude_connector.ADVISORY, "moved": [theirs], "not_found": [mine],
        "folder_id": folder["id"]}
    assert claude_connector.move_meetings_to_folder([theirs], own["id"])["not_found"] == [theirs]
    listed = {f["id"]: f for f in claude_connector.list_meeting_folders()["folders"]}
    assert listed[folder["id"]]["team"] == "Plane Sailing" and listed[own["id"]]["space"] == "mine"
    done = claude_connector.import_meeting("Granola", "g-1", "Boat show", "2026-12-20T10:00:00+00:00",
                                           ai_notes="## Stand\n- B12", space="team")
    assert done["created"] and done["meeting"]["space"] == "team" and done["meeting"]["added_by"] == "James"
    note = claude_connector._store().get_note(done["meeting_id"])
    assert note["space"] == "team" and note["added_by_id"] == "u1"


# ── Loose Ends: only the person's own words ─────────────────────────────────

def test_loose_ends_leaves_out_a_team_meeting_someone_else_added(local, monkeypatch):
    from types import SimpleNamespace
    from src import loose_ends_app as A
    store, mine, theirs = local
    in_local_team(store)
    by_me = store.create_note(title="Mine, in the team", space="team", added_by="James", added_by_id="u1")["id"]
    store.add_segments(by_me, [{"source": "mic", "start_s": 0, "end_s": 2, "text": "I'll send it"}])
    store.update_note(by_me, status="ready")
    A._ctx.__init__()
    A._last_sweep[0] = 0.0
    scanned = []
    try:
        monkeypatch.setattr(A._ctx, "read_settings", lambda: {"loose_ends": {"on": True}})
        monkeypatch.setattr(A._ctx, "meetings", lambda: SimpleNamespace(store=store))
        monkeypatch.setattr(A, "_scan_meeting", lambda st, nid: scanned.append(nid) or 0)
        A._sweep(force=True, since_iso="2000-01-01T00:00:00")
    finally:
        A._ctx.__init__()
    assert mine in scanned and by_me in scanned and theirs not in scanned
