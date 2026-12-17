"""A meeting being recorded sends its words so far to the account, for Claude
(src/meetings/live_push.py): only new or changed lines, all of them again
when the service has forgotten them, "finished" or "cancelled" when the
recording stops, nothing without a connector or with the setting off, and
never anything but text."""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.meetings import live_push                 # noqa: E402
from src.meetings.store import Store               # noqa: E402


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class Account:
    """The service's side, as far as the pusher can tell: what it holds, and what it answers."""

    def __init__(self):
        self.requests = []
        self.held: dict[str, dict] = {}
        self.answer = None              # (status, body, wait) to give instead, once
        self.signed_in = True
        self.offline = False

    def __call__(self, method, path, body):
        if not self.signed_in:
            return None
        if self.offline:
            raise OSError("no network")
        self.requests.append((method, path, json.loads(json.dumps(body))))
        if self.answer is not None:
            answer, self.answer = self.answer, None
            return answer
        mid = path.split("/")[3].split("?")[0]
        if method == "DELETE":
            return 200, {"ok": True, "held": self.held.pop(mid, None) is not None}, None
        lines = {} if body.get("replace") else self.held.get(mid, {})
        for line in body["lines"]:
            if line["text"]:
                lines[line["id"]] = line["text"]
            else:
                lines.pop(line["id"], None)
        self.held[mid] = lines
        return 200, {"ok": True, "lines": len(lines)}, None


@pytest.fixture
def setup(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setenv("WAFFLER_DATA_DIR", str(data))
    monkeypatch.delenv("WAFFLER_MEETINGS_HOME", raising=False)
    store = Store()
    state = {"recording": False, "note_id": None, "note_elapsed_s": 0.0}
    account, clock = Account(), Clock()
    pusher = live_push.LivePusher(store, lambda: dict(state), account, clock=clock)
    return store, state, account, clock, pusher


def record(store, state, title="Planning"):
    nid = store.create_note(title=title)["id"]
    store.update_note(nid, status="recording", my_notes="ask about the date")
    state.update(recording=True, note_id=nid, note_elapsed_s=12.0)
    return nid


def write_down(store, nid, *texts, start=0.0, source="mic"):
    store.add_segments(nid, [{"source": source, "start_s": start + i * 30, "end_s": start + i * 30 + 5, "text": t}
                             for i, t in enumerate(texts)])


def test_the_words_so_far_go_every_round_and_only_what_is_new(setup):
    store, state, account, clock, pusher = setup
    pusher.tick()
    assert account.requests == []                                  # nothing recording, nothing sent
    nid = record(store, state)
    pusher.tick()                                                  # no words yet: it is still said to be recording
    (method, path, body), = account.requests
    assert (method, path) == ("POST", f"/api/live/{nid}")
    assert body["source"] == "desktop" and body["title"] == "Planning" and body["state"] == "recording"
    assert body["lines"] == [] and body["replace"] is False and body["my_notes"] == "ask about the date"
    assert body["elapsed_s"] == 12.0 and body["started_at"]
    assert set(body) == {"source", "title", "started_at", "state", "elapsed_s", "my_notes", "lines", "replace"}

    write_down(store, nid, "Good morning.", "The launch moves to March.")
    write_down(store, nid, "Them speaking.", start=10.0, source="system")
    pusher.tick()
    sent = account.requests[-1][2]["lines"]
    assert sorted(line["text"] for line in sent) == ["Good morning.", "The launch moves to March.", "Them speaking."]
    assert {line["source"] for line in sent} == {"mic", "system"}
    assert all(set(line) == {"id", "source", "start_s", "end_s", "text"} for line in sent)
    pusher.tick()
    assert account.requests[-1][2]["lines"] == []                  # nothing new: a heartbeat only
    write_down(store, nid, "One more thing.", start=100.0)
    pusher.tick()
    assert [line["text"] for line in account.requests[-1][2]["lines"]] == ["One more thing."]
    assert len(account.held[nid]) == 4


def test_finished_and_thrown_away_recordings_say_so(setup):
    store, state, account, clock, pusher = setup
    nid = record(store, state)
    write_down(store, nid, "hello")
    pusher.tick()
    state.update(recording=False, note_id=None)
    store.update_note(nid, status="processing")
    pusher.tick()
    assert account.requests[-1][:2] == ("DELETE", f"/api/live/{nid}?reason=finished")

    other = record(store, state, "Oops")
    write_down(store, other, "never mind")
    pusher.tick()
    state.update(recording=False, note_id=None)
    store.delete_note(other)
    account.offline = True
    pusher.tick()                                                  # offline: said at the next round
    account.offline = False
    pusher.tick()
    assert account.requests[-1][:2] == ("DELETE", f"/api/live/{other}?reason=cancelled")
    assert account.held == {}
    n = len(account.requests)
    pusher.tick()
    assert len(account.requests) == n                              # said once


def test_a_service_that_forgot_the_words_gets_them_all_again(setup):
    store, state, account, clock, pusher = setup
    nid = record(store, state)
    write_down(store, nid, "one", "two", "three")
    pusher.tick()
    account.held.clear()                                           # the service restarted
    write_down(store, nid, "four", start=200.0)
    pusher.tick()                                                  # it answers 1 line held: fewer than sent
    pusher.tick()
    body = account.requests[-1][2]
    assert body["replace"] is True and sorted(x["text"] for x in body["lines"]) == ["four", "one", "three", "two"]
    assert len(account.held[nid]) == 4
    pusher.tick()
    assert account.requests[-1][2]["replace"] is False and account.requests[-1][2]["lines"] == []


def test_a_corrected_or_deleted_line_is_sent_as_such(setup):
    store, state, account, clock, pusher = setup
    nid = record(store, state)
    write_down(store, nid, "teh launch", "remove me")
    pusher.tick()
    rows = {s["text"]: s["id"] for s in store.segments(nid)}
    store.db.execute("UPDATE segments SET text='the launch' WHERE id=?", (rows["teh launch"],))
    store.db.execute("DELETE FROM segments WHERE id=?", (rows["remove me"],))
    pusher.tick()
    sent = {x["id"]: x["text"] for x in account.requests[-1][2]["lines"]}
    assert sent == {rows["teh launch"]: "the launch", rows["remove me"]: ""}
    assert list(account.held[nid].values()) == ["the launch"]


def test_no_connector_the_setting_off_or_signed_out_sends_nothing(setup):
    store, state, account, clock, pusher = setup
    nid = record(store, state)
    write_down(store, nid, "private words")
    account.answer = (409, {"code": "no_connector"}, None)
    pusher.tick()
    n = len(account.requests)
    for _ in range(5):
        clock.t += 30
        pusher.tick()
    assert len(account.requests) == n                              # not asked again for five minutes
    clock.t += live_push.NO_CONNECTOR_WAIT_S
    pusher.tick()
    assert len(account.requests) == n + 1

    store.set_settings({live_push.SETTING: False})
    n = len(account.requests)
    pusher.tick()
    assert len(account.requests) == n
    store.set_settings({live_push.SETTING: True})
    account.signed_in = False
    pusher.tick()
    assert len(account.requests) == n


def test_a_full_meeting_or_a_busy_service_stops_or_waits(setup):
    store, state, account, clock, pusher = setup
    nid = record(store, state)
    write_down(store, nid, "words")
    account.answer = (503, {"code": "live_busy"}, 120.0)
    pusher.tick()
    n = len(account.requests)
    clock.t += 60
    pusher.tick()
    assert len(account.requests) == n
    clock.t += 61
    account.answer = (413, {"code": "live_full"}, None)
    pusher.tick()
    n = len(account.requests)
    clock.t += 30
    pusher.tick()
    assert len(account.requests) == n                              # no more for this meeting
    state.update(recording=False, note_id=None)
    pusher.tick()
    assert account.requests[-1][:2] == ("DELETE", f"/api/live/{nid}?reason=finished")


def test_a_long_meeting_goes_in_requests_the_service_takes(setup):
    store, state, account, clock, pusher = setup
    nid = record(store, state)
    store.add_segments(nid, [{"source": "mic", "start_s": i, "end_s": i + 0.5, "text": f"w{i}"} for i in range(2500)])
    pusher.tick()
    sizes = [len(b["lines"]) for _, _, b in account.requests]
    assert sizes == [1000, 1000, 500] and len(account.held[nid]) == 2500


def test_a_round_that_goes_wrong_never_raises(setup):
    store, state, account, clock, pusher = setup
    record(store, state)
    pusher.state = lambda: 1 / 0
    pusher.tick()


def test_the_controller_sends_with_this_computers_session_and_only_when_signed_in(monkeypatch):
    from src import meetings_ctl

    class Response:
        status_code = 503
        headers = {"Retry-After": "120"}

        def json(self):
            return {"code": "live_busy"}

    class Client:
        def __init__(self, server):
            self.server, self.closed, self.sent = server, False, []

        def request(self, method, path, json=None, headers=None):
            self.sent.append((method, path, json, headers))
            return Response()

        def close(self):
            self.closed = True

    made = []

    class Acct:
        cred = {"server": "https://account.example", "token": "natter_secret", "scope": "u@x"}

        def sync_credentials(self):
            return self.cred

        def http_client(self, server, timeout):
            made.append(Client(server))
            return made[-1]

    acct = Acct()
    monkeypatch.setattr(meetings_ctl, "_account", lambda: acct)
    mid = "a" * 32
    assert meetings_ctl.MeetingsController._live_send("POST", f"/api/live/{mid}", {"lines": []}) == \
        (503, {"code": "live_busy"}, 120.0)
    (client,) = made
    assert client.server == "https://account.example" and client.closed
    assert client.sent == [("POST", f"/api/live/{mid}", {"lines": []}, {"Authorization": "Bearer natter_secret"})]
    acct.cred = None
    assert meetings_ctl.MeetingsController._live_send("DELETE", f"/api/live/{mid}", None) is None
    assert len(made) == 1
