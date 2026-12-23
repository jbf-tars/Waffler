"""The free speech model's download, on the connection people really have.

It is one to several hundred megabytes, and the first thing a new person
waits for. One Wi-Fi blip used to end it with "Check you're online and try
again"; a disk that filled up half way was blamed on the connection; and
Waffler closed before it finished never went back to it. The writing model,
the graphics card's libraries and the audio converter come down through the
same function (src/local_stt.py _fetch), so they gain the first two as well.
"""
import errno
import json
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

import local_stt  # noqa: E402
from test_local_stt import BIG, FakeResponse, _folder, stt  # noqa: E402,F401
from test_ui_logic import js, needs_node  # noqa: E402


@pytest.fixture(autouse=True)
def quick(monkeypatch, stt):  # noqa: F811
    monkeypatch.setattr(local_stt, "_RETRY_AFTER_S", (0, 0, 0))


def dropping(stt, *after, then=None):  # noqa: F811
    """Each request for the model is cut after that many bytes, in turn; then
    ``then`` ("offline"), or served whole."""
    real, cuts = stt.server.get, list(after)

    def get(url, headers):
        if url.endswith("model.bin"):
            if cuts:
                stt.server.fail_after["model.bin"] = cuts.pop(0)
            elif then == "offline":
                stt.server.down = True
        return real(url, headers)
    stt.mod._http_get = get


def test_a_blip_is_ridden_out_and_nobody_is_asked_to_press_anything(stt, monkeypatch):  # noqa: F811
    monkeypatch.setattr(local_stt, "_http_get", None)
    dropping(stt, 300 * 1024, 200 * 1024, 100 * 1024, 100 * 1024, 100 * 1024)
    seen = []
    r = local_stt.download(lambda percent, done, total: seen.append(percent))
    assert r["ok"] is True and r["error"] == ""
    assert (_folder() / "model.bin").read_bytes() == BIG
    assert seen == sorted(seen), "the bar never goes back"
    ranges = [h.get("Range", "") for n, h in stt.server.requests if n == "model.bin"]
    assert len(ranges) == 6 and ranges[0] == "" and all(ranges[1:]), "each try carries on, more drops than tries in a row"


def test_a_connection_that_does_not_come_back_is_said_in_the_end(stt, monkeypatch):  # noqa: F811
    monkeypatch.setattr(local_stt, "_http_get", None)
    dropping(stt, 300 * 1024, then="offline")
    r = local_stt.download()
    assert r["ok"] is False and r["error"] == local_stt.DOWNLOAD_FAILED and r["waiting"] is False
    assert len(stt.server.requests) == 1 + 3, "the first, then one for each wait"
    assert (_folder() / "model.bin.part").stat().st_size > 0, "what arrived is kept"


def test_offline_from_the_start_is_said_soon(stt):  # noqa: F811
    stt.server.down = True
    assert local_stt.download()["error"] == local_stt.DOWNLOAD_FAILED
    assert len(stt.server.requests) == 2, "one more try, not minutes at 0%"


def test_a_server_that_always_starts_again_is_not_asked_for_ever(stt, monkeypatch):  # noqa: F811
    stt.server.ignore_range = True
    monkeypatch.setattr(local_stt, "_http_get", None)
    dropping(stt, *[200 * 1024] * 50)
    assert local_stt.download()["ok"] is False
    assert len(stt.server.requests) == 1 + 3, "the same bytes again are not progress"


def test_a_file_that_is_not_there_is_not_asked_for_again(stt, monkeypatch):  # noqa: F811
    asked = []
    monkeypatch.setattr(local_stt, "_http_get", lambda u, h: asked.append(u) or FakeResponse(b"", status=404))
    assert local_stt.download()["ok"] is False and len(asked) == 1


def test_a_busy_server_is_asked_again(stt, monkeypatch):  # noqa: F811
    real, first = stt.server.get, [503, 429]
    monkeypatch.setattr(local_stt, "_RETRY_AFTER_S", (0, 0, 0))
    monkeypatch.setattr(local_stt, "_FIRST_TRIES", 3)
    monkeypatch.setattr(local_stt, "_http_get",
                        lambda u, h: FakeResponse(b"", status=first.pop(0)) if first else real(u, h))
    assert local_stt.download()["ok"] is True


def test_while_it_waits_the_status_says_so_and_stop_works_at_once(stt, monkeypatch):  # noqa: F811
    monkeypatch.setattr(local_stt, "_RETRY_AFTER_S", (60, 60))
    monkeypatch.setattr(local_stt, "_http_get", None)
    dropping(stt, 300 * 1024)
    waiting, told, results = threading.Event(), [], []

    def tell(*_a):
        st = local_stt.model_status()
        told.append(st["waiting"])
        if st["waiting"]:
            waiting.set()
    local_stt.start_download(tell, results.append)
    assert waiting.wait(5), "the page is told, not left to notice"
    st = local_stt.model_status()
    assert st["state"] == "downloading" and st["waiting"] is True and st["error"] == ""
    assert local_stt.cancel_download() is True
    local_stt._wait_for_download(3)
    assert local_stt.model_status()["state"] == "not_downloaded" and local_stt.model_status()["waiting"] is False


def test_a_disk_that_fills_up_half_way_is_not_blamed_on_the_connection(stt, monkeypatch):  # noqa: F811
    real_open = open

    class Full:
        def __init__(self, f):
            self.f, self.n = f, 0

        def __enter__(self):
            return self

        def __exit__(self, *a):
            self.f.close()

        def write(self, b):
            self.n += 1
            if self.n > 2:
                raise OSError(errno.ENOSPC, "No space left on device")
            return self.f.write(b)
    monkeypatch.setattr(local_stt, "open", lambda p, m="r", **k: Full(real_open(p, m, **k)) if m in ("ab", "wb")
                        else real_open(p, m, **k), raising=False)
    r = local_stt.download()
    assert r["error"] == local_stt.DOWNLOAD_NO_SPACE
    assert len(stt.server.requests) == 1, "trying again would not make room"


# ── Waffler closed before it finished ───────────────────────────────────────

def cut_short(stt, monkeypatch):  # noqa: F811
    monkeypatch.setattr(local_stt, "_RETRY_AFTER_S", ())
    stt.server.fail_after["model.bin"] = 300 * 1024
    assert local_stt.download()["ok"] is False
    monkeypatch.setitem(local_stt._dl, "error", "")        # a new start of Waffler remembers nothing


LOCAL = {"transcription_mode": "local"}


def test_an_unfinished_download_is_finished_at_the_next_start(stt, monkeypatch):  # noqa: F811
    cut_short(stt, monkeypatch)
    assert local_stt.unfinished(LOCAL) is True
    assert local_stt.unfinished({"transcription_mode": "cloud"}) is False, "a key does the work: nobody waits for it"
    assert local_stt.download()["ok"] is True
    assert local_stt.unfinished(LOCAL) is False


def test_one_the_person_stopped_or_never_started_is_left_alone(stt):  # noqa: F811
    assert local_stt.unfinished(LOCAL) is False, "nothing was ever started"

    def stop(percent, done, total):
        if percent >= 30:
            local_stt.cancel_download()
    local_stt.download(stop)
    local_stt._dl.update(cancelled=False)                   # the next start
    assert local_stt.unfinished(LOCAL) is False, "stopped on purpose stays stopped"
    assert local_stt.download()["ok"] is True, "until they carry on themselves"
    assert not list(_folder().glob(".stopped"))


def test_waffler_looks_for_one_when_it_starts():
    app = (ROOT / "app.py").read_text(encoding="utf-8")
    body = app[app.index("def _finish_model_download("):]
    body = body[:body.index("\n\n\n")]
    assert "_local_stt.unfinished(" in body and "local_stt_download()" in body
    assert app.count("_finish_model_download(") == 2, "defined, and called once at the start"


def test_talking_before_it_has_arrived_says_it_is_on_its_way(stt, monkeypatch):  # noqa: F811
    from test_local_stt import _wav
    with pytest.raises(local_stt.LocalSTTError) as e:
        local_stt.transcribe(_wav())
    assert str(e.value) == local_stt.NOT_DOWNLOADED
    monkeypatch.setitem(local_stt._dl, "active", True)
    monkeypatch.setitem(local_stt._dl, "model", "test")
    for hear in (local_stt.transcribe, local_stt.transcribe_live):
        with pytest.raises(local_stt.LocalSTTError) as e:
            hear(_wav())
        assert e.value.kind == "not_downloaded"
        assert str(e.value) == local_stt.STILL_DOWNLOADING, "not told to download what is downloading"
    assert local_stt.plain_reason(local_stt.STILL_DOWNLOADING), "the kept dictation says it too"


# ── what the page says ──────────────────────────────────────────────────────

@needs_node
def test_the_page_says_it_is_waiting_and_will_carry_on():
    s = json.dumps({"ok": True, "available": True, "state": "downloading", "percent": 34, "bytes_done": 34,
                    "bytes_total": 574041195, "suits_machine": True, "waiting": True, "error": ""})
    v = js(f"L.setupLocalView({s}, 'local')")
    assert v["line"] == "Waiting for the internet at 34%. It carries on by itself."
    assert v["state"] == "downloading" and v["canStop"] is True and v["done"] is True
    w = js(f"L.setupModelWait({s}, 'local')")
    assert w["line"] == "Waiting for the internet at 34%. You can talk as soon as the speech model is here."
    assert js(f"L.speechRowView({s})")["state"] == "Waiting for the internet at 34%. It carries on by itself."
    calm = s.replace('"waiting": true', '"waiting": false')
    assert js(f"L.setupLocalView({calm}, 'local')")["line"].startswith("Downloading: 34% of 574 MB.")
    assert js(f"L.speechRowView({calm})")["state"] == "Downloading, 34% of 574 MB"
