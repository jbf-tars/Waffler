"""Who holds the microphone (src/mic_users.py), with fake backends only."""
from src import mic_users as mu
from src.call_watch import MicUser


class FakeAudio:
    def __init__(self, procs):
        self.procs = procs          # obj -> (pid, bundle, input?, name)

    def processes(self):
        return list(self.procs)

    def taking_input(self, obj):
        return self.procs[obj][2]

    def pid(self, obj):
        return self.procs[obj][0]

    def bundle_id(self, obj):
        return self.procs[obj][1]

    def name(self, pid):
        return next(p[3] for p in self.procs.values() if p[0] == pid)


def test_mac_lists_only_processes_taking_input():
    audio = FakeAudio({10: (200, "us.zoom.xos", True, "zoom.us"),
                       11: (300, "com.apple.Music", False, "Music")})
    assert mu.mac_holders(audio) == [MicUser(200, "us.zoom.xos", "zoom.us")]


def test_mac_failure_is_an_empty_list():
    class Broken:
        def processes(self):
            raise OSError("no")
    assert mu.mac_holders(Broken()) == []


class FakeReg:
    def __init__(self, tree):
        self.tree = tree            # path -> {"keys": [...], values...}

    def subkeys(self, path):
        return self.tree.get(path, {}).get("keys", [])

    def value(self, path, name):
        return self.tree.get(path, {}).get(name)


def test_windows_reads_open_starts_from_the_consent_store():
    k = mu.CONSENT_KEY
    reg = FakeReg({
        k: {"keys": ["MSTeams_8wekyb3d8bbwe", "Microsoft.WindowsSoundRecorder_8wekyb3d8bbwe", "NonPackaged"]},
        k + "\\MSTeams_8wekyb3d8bbwe": {"LastUsedTimeStart": 5, "LastUsedTimeStop": 0},
        k + "\\Microsoft.WindowsSoundRecorder_8wekyb3d8bbwe": {"LastUsedTimeStart": 5, "LastUsedTimeStop": 9},
        k + "\\NonPackaged": {"keys": ["C:#Program Files#Zoom#bin#Zoom.exe", "C:#Apps#Waffler#Waffler.exe",
                                       "C:#Old#never.exe"]},
        k + "\\NonPackaged\\C:#Program Files#Zoom#bin#Zoom.exe": {"LastUsedTimeStart": 7, "LastUsedTimeStop": 0},
        k + "\\NonPackaged\\C:#Apps#Waffler#Waffler.exe": {"LastUsedTimeStart": 7, "LastUsedTimeStop": 0},
        k + "\\NonPackaged\\C:#Old#never.exe": {},
    })
    assert mu.windows_holders(reg, audio=False) == [MicUser(0, "", "Teams"), MicUser(0, "", "Zoom"),
                                       MicUser(0, "", "Waffler")]


def test_windows_failure_is_an_empty_list():
    class Broken:
        def subkeys(self, path):
            raise OSError("no")
    assert mu.windows_holders(Broken(), audio=False) == []


def test_fourcc():
    assert mu.PROCESS_LIST == 0x70727323
