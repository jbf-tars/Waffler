"""Windows: from a call app taking the microphone to "Record this call?" on
screen and a meeting started, through the real code (src/mic_users.py,
src/win_audio_sessions.py, src/call_watch.py, src/meeting_assist.py,
src/pill.py, src/notifier.py), with a fake registry and fake audio sessions.
No device, no registry, no window."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import notifier  # noqa: E402
import pill  # noqa: E402
from src import meeting_assist as ma  # noqa: E402
from src import mic_users as mu  # noqa: E402
from src import win_audio_sessions as was  # noqa: E402
from src.call_watch import CALL, MicUser, classify  # noqa: E402
from src.meetings.store import Store  # noqa: E402

K = mu.CONSENT_KEY
TEAMS_PKG = "MSTeams_8wekyb3d8bbwe"


class FakeReg:
    def __init__(self, tree=None):
        self.tree = tree or {}

    def subkeys(self, path):
        return self.tree.get(path, {}).get("keys", [])

    def value(self, path, name):
        return self.tree.get(path, {}).get(name)


def teams_registry(in_use=True):
    return FakeReg({
        K: {"keys": [TEAMS_PKG, "NonPackaged"]},
        K + "\\" + TEAMS_PKG: {"LastUsedTimeStart": 133_000_000_000_000_000,
                               "LastUsedTimeStop": 0 if in_use else 133_000_000_000_000_999},
        K + "\\NonPackaged": {"keys": []},
    })


class FakeAudio(was.Reader):
    """Audio sessions and a process list, as Windows would give them."""

    def __init__(self, capture=(), render=(), procs=None, descriptions=None):
        self.capture, self.render = list(capture), list(render)
        self.procs = procs or {}
        self.descriptions = descriptions or {}

    def sessions(self, flow):
        return list(self.capture if flow == was.CAPTURE else self.render)

    def processes(self):
        return dict(self.procs)

    def image_path(self, pid):
        exe = self.procs[pid].exe
        return "C:\\Apps\\" + exe

    def description(self, path):
        return self.descriptions.get(path.split("\\")[-1], "")


@pytest.fixture(autouse=True)
def _fresh_description_cache():
    was._DESCRIPTIONS.clear()
    yield
    was._DESCRIPTIONS.clear()


class Clock:
    def __init__(self):
        self.t = 1_800_000_000.0

    def __call__(self):
        return self.t


class FakeController:
    def __init__(self, store):
        self.store = store
        self.recording, self.note_id, self.started = False, None, 0

    def state(self):
        return {"recording": self.recording, "note_id": self.note_id}

    def start(self):
        self.started += 1
        note = self.store.create_note()
        self.recording, self.note_id = True, note["id"]
        return {"ok": True}

    def stop(self):
        self.recording = False
        return {"ok": True}


class Pipeline:
    """What attach() uses of the dictation pipeline: the real notifier, and an
    overlay that turns the toast into its pill as the Windows overlay does."""

    def __init__(self, clock):
        self._notifier = notifier.Notifier(clock=clock)
        self.pills, self.log = [], []

        class Overlay:
            def hide_toast(_self):
                self.pills.append("hidden")
        self.overlay = Overlay()

    def _toast_allowed(self, kind):
        d = self._notifier.request(kind)
        if not d.show:
            self.log.append((kind, d.reason))
        return d.show

    def _show_toast_safe(self, style, heading, body, buttons=None, timeout=None, reposition=False):
        self.pills.append(pill.pill_for(style, heading, body, buttons, timeout))


def run_path(tmp_path, monkeypatch, holders, seconds=5):
    monkeypatch.setattr(ma, "_assist", None)
    clock = Clock()
    ctl = FakeController(Store(tmp_path / "m.db"))
    pipe = Pipeline(clock)
    log = []
    assist = ma.attach(ctl, pipe, lambda: {}, log.append, start=False)
    assist._holders = holders
    assist.watch._clock = assist._clock = clock
    assist._run_later = lambda fn: fn()
    for _ in range(seconds):
        clock.t += 1
        assist.tick()
    return assist, ctl, pipe, log, clock


def test_new_teams_seen_only_by_the_registry_brings_the_offer_and_record_starts(tmp_path, monkeypatch):
    reg = teams_registry()
    assist, ctl, pipe, log, _ = run_path(
        tmp_path, monkeypatch, lambda: mu.windows_holders(reg, audio=FakeAudio()))
    shown = [p for p in pipe.pills if p != "hidden"]
    assert len(shown) == 1 and shown[0].text == "Record this Teams call?"
    assert shown[0].kind == pill.ASK and shown[0].button["action"] == ma.RECORD_ACTION
    ma.answer(shown[0].button["action"])           # the pill's Record, as app.py passes it on
    assert ctl.started == 1 and pipe.pills[-1] == "hidden"
    assert any("microphone now held by: Teams (call app Teams, privacy record)" in m for m in log)


def test_new_teams_seen_by_the_audio_sessions_when_the_registry_says_nothing(tmp_path, monkeypatch):
    """The registry's record never shows Teams in use (as on the PC that never
    got an offer); its microphone stream is in the audio system all the
    same. The stream belongs to the web view inside Teams: named by Teams."""
    audio = FakeAudio(capture=[was.Session(900, True), was.Session(10, True)],
                      procs={900: was.Proc("msedgewebview2.exe", 800), 800: was.Proc("ms-teams.exe", 4),
                             4: was.Proc("explorer.exe", 1), 10: was.Proc("Waffler.exe", 4)},
                      descriptions={"ms-teams.exe": "Microsoft Teams"})
    assist, ctl, pipe, log, _ = run_path(
        tmp_path, monkeypatch, lambda: mu.windows_holders(FakeReg(), audio=audio))
    shown = [p for p in pipe.pills if p != "hidden"]
    assert [p.text for p in shown] == ["Record this Teams call?"]
    line = next(m for m in log if "microphone now held by" in m)
    assert "Microsoft Teams (call app Teams, pid)" in line and "(own" in line


def test_a_call_in_edge_or_chrome_waits_ten_seconds(tmp_path, monkeypatch):
    audio = FakeAudio(capture=[was.Session(500, True)], procs={500: was.Proc("msedge.exe", 4)})
    _, _, pipe, _, _ = run_path(tmp_path, monkeypatch, lambda: mu.windows_holders(FakeReg(), audio=audio),
                                seconds=8)
    assert pipe.pills == []
    _, _, pipe, _, _ = run_path(tmp_path, monkeypatch, lambda: mu.windows_holders(FakeReg(), audio=audio),
                                seconds=12)
    assert [p.text for p in pipe.pills] == ["Record this call?"]


@pytest.mark.parametrize("exe,label", [("Zoom.exe", "Zoom"), ("WhatsApp.exe", "WhatsApp"),
                                       ("WhatsApp.Root.exe", "WhatsApp"), ("ms-teams.exe", "Teams"),
                                       ("Teams.exe", "Teams")])
def test_call_apps_by_their_program_name(exe, label):
    audio = FakeAudio(capture=[was.Session(70, True)], procs={70: was.Proc(exe, 4)})
    [user] = mu.windows_holders(FakeReg(), audio=audio)
    assert classify(user) == (CALL, label)


def test_registry_entries_teams_in_a_browser_zoom_and_whatsapp():
    reg = FakeReg({
        K: {"keys": ["5319275A.WhatsAppDesktop_cv1g1gvanyjgm", "NonPackaged"]},
        K + "\\5319275A.WhatsAppDesktop_cv1g1gvanyjgm": {"LastUsedTimeStart": 5, "LastUsedTimeStop": 0},
        K + "\\NonPackaged": {"keys": ["C:#Users#me#AppData#Roaming#Zoom#bin#Zoom.exe",
                                       "C:#Program Files (x86)#Microsoft#Edge#Application#msedge.exe"]},
        K + "\\NonPackaged\\C:#Users#me#AppData#Roaming#Zoom#bin#Zoom.exe": {"LastUsedTimeStart": 5},
        K + "\\NonPackaged\\C:#Program Files (x86)#Microsoft#Edge#Application#msedge.exe":
            {"LastUsedTimeStart": 5, "LastUsedTimeStop": 0},
    })
    users = mu.windows_holders(reg, audio=FakeAudio())
    # A start with no stop written yet counts as in use (Zoom here).
    assert [classify(u) for u in users] == [(CALL, "WhatsApp"), (CALL, "Zoom"), (CALL, "")]


def test_the_machine_wide_record_is_read_too_and_not_twice():
    machine = teams_registry()
    users = mu.windows_holders(teams_registry(), audio=FakeAudio(), machine_reg=machine)
    assert users == [MicUser(0, "", "Teams")]
    users = mu.windows_holders(FakeReg(), audio=FakeAudio(), machine_reg=machine)
    assert users == [MicUser(0, "", "Teams")]


def test_a_stopped_teams_and_a_quiet_stream_offer_nothing(tmp_path, monkeypatch):
    audio = FakeAudio(capture=[was.Session(900, False)], procs={900: was.Proc("ms-teams.exe", 4)})
    reg = teams_registry(in_use=False)
    _, _, pipe, log, _ = run_path(tmp_path, monkeypatch, lambda: mu.windows_holders(reg, audio=audio))
    assert pipe.pills == []
    assert any("microphone now held by: nobody" in m for m in log)


def test_broken_audio_and_registry_answer_nothing():
    class Broken(was.Reader):
        def sessions(self, flow):
            raise OSError("no audio")
    assert mu.windows_holders(FakeReg(), audio=Broken()) == []
    assert was.capturing(Broken()) == [] and was.playing(Broken()) == []


def test_the_log_line_comes_only_when_what_it_saw_changes(tmp_path, monkeypatch):
    seen = [[]]
    _, _, _, log, _ = run_path(tmp_path, monkeypatch, lambda: seen[0], seconds=3)
    assert [m for m in log if "held by" in m] == ["[meetings] microphone now held by: nobody"]


def test_webview_hops_stop_at_a_loop_and_at_unknown_parents():
    procs = {5: was.Proc("msedgewebview2.exe", 5)}
    assert was.resolve(5, procs) == (5, "msedgewebview2")
    procs = {5: was.Proc("msedgewebview2.exe", 99)}
    assert was.resolve(5, procs) == (5, "msedgewebview2")
    procs = {5: was.Proc("msedgewebview2.exe", 6), 6: was.Proc("Claude.exe", 1)}
    assert was.resolve(5, procs) == (6, "Claude")
