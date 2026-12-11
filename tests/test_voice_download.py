"""Waffler fetches its voice model only after the person turns on "Recognise
people by voice" (src/meetings/voice_download.py): the pinned address, then
the pinned size and SHA-256 before the file is used, into the models folder
with its licence beside it; never while the setting is off; turning it off
stops a download in progress. The network is replaced in every test (and
tests/conftest.py refuses the real one); a small model built in the test,
with the pins set to its own, stands in for the real file."""
import hashlib
import threading

import pytest

from src.meetings import voice_download as VD, voices as V
from tests.test_onnx_lite import speaker_model


class Resp:
    """What requests.get(stream=True) answers, enough for the download."""

    def __init__(self, data: bytes, url: str, status: int = 200, gate: threading.Event | None = None):
        self.data, self.url, self.status_code, self.gate = data, url, status, gate
        self.closed = False

    def iter_content(self, size):
        for i in range(0, len(self.data), size):
            if self.gate is not None and i:
                self.gate.wait(5)
            yield self.data[i:i + size]

    def close(self):
        self.closed = True


class Net:
    def __init__(self, data: bytes, final_url: str = "", status: int = 200, gate=None, fail=None):
        self.data, self.final_url, self.status, self.gate, self.fail = data, final_url, status, gate, fail
        self.urls = []

    def __call__(self, url):
        self.urls.append(url)
        if self.fail is not None:
            raise self.fail
        return Resp(self.data, self.final_url or url.replace("huggingface.co", "cdn.example.org"),
                    self.status, self.gate)


@pytest.fixture
def small(monkeypatch):
    """A working model of its own, pinned as if it were the real file."""
    data, _ = speaker_model(seed=31)
    monkeypatch.setattr(V, "MODEL_MIN_BYTES", 100)
    monkeypatch.setattr(V, "MODEL_SHA256", hashlib.sha256(data).hexdigest())
    monkeypatch.setattr(V, "MODEL_BYTES", len(data))
    monkeypatch.setattr(VD, "CHUNK", 4096)
    VD.reset()
    V.forget_model()
    yield data
    VD.cancel()
    VD.wait(5)
    VD.reset()
    V.forget_model()


def _left_in_folder():
    folder = V.model_path().parent
    return sorted(p.name for p in folder.iterdir()) if folder.is_dir() else []


# ── the download itself ─────────────────────────────────────────────────────

def test_it_fetches_the_pinned_file_once_with_its_licence_beside_it(small, monkeypatch):
    net = Net(small)
    monkeypatch.setattr(VD, "_http_get", net)
    assert VD.status()["state"] == "not_downloaded"
    VD.start()
    VD.wait(10)
    assert net.urls == [V.MODEL_URL]
    path = V.model_path()
    assert path.read_bytes() == small
    notice = path.with_name(path.stem + ".NOTICE.txt").read_text(encoding="utf-8")
    assert "CC BY 4.0" in notice and V.MODEL_REVISION in notice
    assert _left_in_folder() == sorted([path.name, path.stem + ".NOTICE.txt"])       # no part-file left
    s = VD.status()
    assert s["state"] == "ready" and s["percent"] == 100 and s["error"] == ""
    assert isinstance(V.model_embedder(), V.OnnxEmbedder)                            # loaded for the next meeting
    VD.start()
    VD.wait(5)
    assert net.urls == [V.MODEL_URL]                                                 # here already: not again


def test_a_file_that_is_not_the_pinned_one_is_thrown_away(small, monkeypatch):
    other = small[:-1] + bytes([small[-1] ^ 1])                                      # same size, other digest
    monkeypatch.setattr(VD, "_http_get", Net(other))
    VD.start()
    VD.wait(10)
    s = VD.status()
    assert s["state"] == "failed" and s["error"] == VD.DAMAGED
    assert not V.model_path().exists() and _left_in_folder() == []
    assert V.model_embedder() is None


def test_more_than_the_pinned_size_is_never_written(small, monkeypatch):
    monkeypatch.setattr(VD, "_http_get", Net(small + b"\0" * 100_000))
    VD.start()
    VD.wait(10)
    assert VD.status()["error"] == VD.DAMAGED and _left_in_folder() == []


def test_offline_it_says_so_plainly_and_installs_nothing(small, monkeypatch):
    monkeypatch.setattr(VD, "_http_get", Net(small, fail=OSError("no route to host")))
    VD.start()
    VD.wait(10)
    s = VD.status()
    assert s["state"] == "failed" and s["error"] == VD.OFFLINE and _left_in_folder() == []
    monkeypatch.setattr(VD, "_http_get", Net(small, status=404))
    VD.start()
    VD.wait(10)
    assert VD.status()["error"] == VD.OFFLINE and _left_in_folder() == []


def test_an_answer_from_anywhere_but_https_is_refused(small, monkeypatch):
    monkeypatch.setattr(VD, "_http_get", Net(small, final_url="http://cdn.example.org/x.onnx"))
    VD.start()
    VD.wait(10)
    assert VD.status()["state"] == "failed" and _left_in_folder() == []


def test_turning_it_off_stops_the_download_and_leaves_nothing(small, monkeypatch):
    gate = threading.Event()
    monkeypatch.setattr(VD, "_http_get", Net(small, gate=gate))
    VD.start()
    for _ in range(200):
        if VD.status()["bytes_done"]:
            break
        threading.Event().wait(0.01)
    assert VD.status()["state"] == "downloading"
    assert VD.cancel() is True
    gate.set()
    VD.wait(10)
    s = VD.status()
    assert s["state"] == "not_downloaded" and s["error"] == "" and _left_in_folder() == []


def test_with_too_little_disk_space_nothing_is_fetched(small, monkeypatch):
    net = Net(small)
    monkeypatch.setattr(VD, "_http_get", net)
    monkeypatch.setattr(VD, "_free_bytes", lambda folder: 1000)
    VD.start()
    VD.wait(10)
    assert VD.status()["error"] == VD.NO_SPACE and net.urls == [] and _left_in_folder() == []


def test_the_page_is_told_the_size_in_plain_megabytes():
    assert VD.SIZE_MB == 27                                                  # 26,530,309 bytes
    s = VD.status()
    assert s["size_mb"] == 27 and s["bytes_total"] == V.MODEL_BYTES
    assert "27 MB" in VD.NO_SPACE


def test_the_sentences_are_plain_and_short():
    for sentence in (VD.OFFLINE, VD.DAMAGED, VD.NO_SPACE):
        assert sentence.endswith(".") and len(sentence) < 120 and "SHA" not in sentence and "ONNX" not in sentence


# ── through the Meetings page's calls ───────────────────────────────────────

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


def test_off_by_default_and_nothing_is_fetched_while_it_is_off(ctl, small, monkeypatch):
    net = Net(small)
    monkeypatch.setattr(VD, "_http_get", net)
    app = call(ctl, "GET", "/app")["body"]
    assert app["settings"]["recognise_voices"] is False
    d = app["voices"]["download"]
    assert d["state"] == "not_downloaded" and d["size_mb"] == VD.SIZE_MB
    call(ctl, "PUT", "/settings", {"keep_audio": False})
    VD.wait(2)
    assert net.urls == [] and _left_in_folder() == []


def test_turning_it_on_fetches_the_model_and_turning_it_off_stops_the_fetch(ctl, small, monkeypatch):
    net = Net(small)
    monkeypatch.setattr(VD, "_http_get", net)
    r = call(ctl, "PUT", "/settings", {"recognise_voices": True})
    assert r["status"] == 200 and r["body"]["recognise_voices"] is True
    VD.wait(10)
    assert net.urls == [V.MODEL_URL] and V.model_path().is_file()
    assert call(ctl, "GET", "/app")["body"]["voices"]["download"]["state"] == "ready"
    V.model_path().unlink()
    gate = threading.Event()
    monkeypatch.setattr(VD, "_http_get", Net(small, gate=gate))
    call(ctl, "PUT", "/settings", {"recognise_voices": True})
    call(ctl, "PUT", "/settings", {"recognise_voices": False})
    gate.set()
    VD.wait(10)
    assert not V.model_path().exists() and VD.status()["state"] == "not_downloaded"


def test_the_setting_is_only_ever_on_or_off(ctl):
    assert call(ctl, "PUT", "/settings", {"recognise_voices": "yes"})["status"] == 400


def test_a_start_with_it_on_and_no_model_here_fetches_it(tmp_path, small, monkeypatch):
    monkeypatch.setenv("WAFFLER_MEETINGS_HOME", str(tmp_path / "meetings"))
    monkeypatch.setenv("NATTER_NO_KEYRING", "1")
    from src import meetings_ctl
    from src.meetings.service import Service
    monkeypatch.setattr(meetings_ctl, "_share_waffler_keys", lambda: None)
    first = Service()
    first.store.set_settings({"recognise_voices": True})       # on, but the last fetch did not finish
    first.close()
    net = Net(small)
    monkeypatch.setattr(VD, "_http_get", net)
    c = meetings_ctl.MeetingsController()
    try:
        c._svc()
        VD.wait(10)
        assert net.urls == [V.MODEL_URL] and V.model_path().is_file()
    finally:
        c.shutdown()


def test_no_test_can_reach_the_network_for_the_model():
    # tests/conftest.py swaps the one network call for a refusal (as if
    # offline) and fails any test during which it is asked.
    assert hasattr(VD._http_get, "real") and VD._http_get.__name__ == "refuse"
