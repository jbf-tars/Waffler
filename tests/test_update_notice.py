"""Updates without being asked, and updates done in the app.

src/update_check.py: which release and which file (the version check, the
right asset for Windows and for a Mac), and the notice that says once,
calmly, that a newer Waffler is ready (never while recording). src/updater.py:
a download whose size or hash is not the release's own is refused, and so is
an installer whose signature is there and broken. app.py: the install waits
while a meeting is recorded or written up, and the notice's Update button runs
the in-app update. Every network call is a fake.
"""
import ast
import hashlib
import os
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

import notifier  # noqa: E402
import pill  # noqa: E402
import update_check as uc  # noqa: E402
import updater  # noqa: E402
import user_messages as um  # noqa: E402

GH = "https://github.com/jbf-tars/Waffler/releases/download/"


def release(version, *, draft=False, prerelease=False, names=None, size=1234, digest="sha256:" + "a" * 64):
    names = names if names is not None else [f"Waffler-Setup-{version}.exe", f"Waffler-{version}-mac.dmg"]
    return {"tag_name": f"v{version}", "draft": draft, "prerelease": prerelease,
            "html_url": f"https://github.com/jbf-tars/Waffler/releases/tag/v{version}",
            "assets": [{"name": n, "browser_download_url": f"{GH}v{version}/{n}", "size": size,
                        "digest": digest} for n in names]}


# ── the version check and the asset ─────────────────────────────────────────

def test_the_newest_published_release_is_offered_with_its_size_and_digest():
    rels = [release("4.0.2"), release("4.0.3"), release("4.1.0", draft=True), release("4.2.0", prerelease=True)]
    version, offer = uc.latest_offer(rels, "4.0.2", "Windows")
    assert version == "4.0.3"
    assert offer == uc.Offer("4.0.3", GH + "v4.0.3/Waffler-Setup-4.0.3.exe", "Waffler-Setup-4.0.3.exe",
                             1234, "sha256:" + "a" * 64, "https://github.com/jbf-tars/Waffler/releases/tag/v4.0.3")


def test_a_mac_gets_the_disk_image():
    _, offer = uc.latest_offer([release("4.0.3")], "4.0.2", "Darwin")
    assert offer.name == "Waffler-4.0.3-mac.dmg"


def test_up_to_date_or_newer_is_no_offer():
    assert uc.latest_offer([release("4.0.2")], "4.0.2", "Windows") == ("4.0.2", None)
    assert uc.latest_offer([release("4.0.2")], "4.0.10", "Windows") == ("4.0.2", None)
    assert uc.latest_offer([release("4.0.10")], "4.0.9", "Windows")[1] is not None   # not text order
    assert uc.latest_offer([], "4.0.2", "Windows") == ("", None)


def test_only_the_installer_of_its_exact_name_is_taken():
    rogue = release("4.0.3", names=["evil.exe", "Waffler-Setup-4.0.3.exe.sig", "Waffler-Setup-4.0.2.exe"])
    assert uc.latest_offer([rogue], "4.0.2", "Windows") == ("4.0.3", None)
    mixed = release("4.0.3", names=["evil.exe", "Waffler-Setup-4.0.3.exe"])
    assert uc.latest_offer([mixed], "4.0.2", "Windows")[1].name == "Waffler-Setup-4.0.3.exe"


def test_the_names_are_the_ones_the_release_workflows_give():
    iss = (ROOT / "installer" / "windows" / "Waffler.iss").read_text(encoding="utf-8")
    assert "OutputBaseFilename=Waffler-Setup-{#MyAppVersion}" in iss
    mac = (ROOT / ".github" / "workflows" / "macos-release.yml").read_text(encoding="utf-8")
    assert "-mac.dmg" in mac


def test_fetch_uses_waffler_s_own_releases(monkeypatch):
    asked = []

    class Resp:
        status_code = 200

        def json(self):
            return [release("4.0.3")]
    monkeypatch.setitem(sys.modules, "requests",
                        types.SimpleNamespace(get=lambda url, **k: asked.append(url) or Resp()))
    assert uc.fetch_releases()[0]["tag_name"] == "v4.0.3"
    assert asked == ["https://api.github.com/repos/jbf-tars/waffler/releases"]

    class Limited(Resp):
        status_code = 403
    monkeypatch.setitem(sys.modules, "requests", types.SimpleNamespace(get=lambda url, **k: Limited()))
    with pytest.raises(RuntimeError, match="403"):
        uc.fetch_releases()


# ── the notice, without being asked ─────────────────────────────────────────

class Clock:
    def __init__(self):
        self.t = 1_000_000.0

    def __call__(self):
        return self.t


def notice(releases, busy=""):
    clock, shown, log, fetched = Clock(), [], [], []
    state = {"busy": busy, "releases": releases}

    def fetch():
        fetched.append(clock.t)
        if isinstance(state["releases"], Exception):
            raise state["releases"]
        return state["releases"]
    n = uc.UpdateNotice("4.0.2", "Windows", lambda o: shown.append(o.version) or True,
                        busy=lambda: state["busy"], fetch=fetch, log=log.append, clock=clock)
    return n, clock, shown, log, fetched, state


def test_checked_a_little_after_opening_then_every_six_hours():
    n, clock, shown, _, fetched, _ = notice([release("4.0.2")])
    n.tick()
    assert fetched == []
    clock.t += uc.FIRST_CHECK_S
    n.tick()
    assert len(fetched) == 1 and shown == []
    clock.t += 3600
    n.tick()
    assert len(fetched) == 1
    clock.t += 5 * 3600
    n.tick()
    assert len(fetched) == 2


def test_a_new_version_is_said_once():
    n, clock, shown, log, _, state = notice([release("4.0.3")])
    clock.t += uc.FIRST_CHECK_S
    n.tick()
    assert shown == ["4.0.3"] and "[update] told: 4.0.3 is ready" in log
    for _ in range(3):
        clock.t += uc.CHECK_EVERY_S
        n.tick()
    assert shown == ["4.0.3"]
    state["releases"] = [release("4.0.4")]
    clock.t += uc.CHECK_EVERY_S
    n.tick()
    assert shown == ["4.0.3", "4.0.4"]


def test_never_said_while_recording_but_said_once_it_is_over():
    n, clock, shown, _, fetched, state = notice([release("4.0.3")], busy="a meeting is being recorded")
    clock.t += uc.FIRST_CHECK_S
    for _ in range(5):
        n.tick()
        clock.t += 30
    assert shown == [] and len(fetched) == 1
    state["busy"] = ""
    n.tick()
    assert shown == ["4.0.3"]


def test_a_failed_check_is_logged_and_quiet():
    n, clock, shown, log, _, _ = notice(RuntimeError("GitHub returned HTTP 403"))
    clock.t += uc.FIRST_CHECK_S
    n.tick()
    assert shown == [] and any("background check failed: GitHub returned HTTP 403" in m for m in log)


def test_a_release_without_this_computer_s_installer_is_not_announced():
    n, clock, shown, log, _, _ = notice([release("4.0.3", names=["Waffler-4.0.3-mac.dmg"])])
    clock.t += uc.FIRST_CHECK_S
    n.tick()
    assert shown == [] and any("no installer for this computer yet" in m for m in log)


def test_the_notice_is_a_calm_pill_with_update_and_the_notifier_knows_it():
    heading, body, buttons = uc.notice_text("4.0.3")
    p = pill.pill_for("info", heading, body, buttons, 30)
    assert (p.kind, p.text, p.button, p.close) == (pill.ASK, "Waffler 4.0.3 is ready",
                                                   {"label": "Update", "action": uc.UPDATE_ACTION},
                                                   uc.LATER_ACTION)
    assert len(p.text.split()) <= pill.MAX_WORDS
    kind = notifier.KINDS[uc.NOTICE_KIND]
    assert kind.severity == notifier.INFO and kind.min_gap_s >= 12 * 3600
    n = notifier.Notifier(clock=lambda: 100.0)
    assert n.request(uc.NOTICE_KIND).show and not n.request(uc.NOTICE_KIND).show


# ── the download is the release's own ───────────────────────────────────────

def _payload(tmp_path, data=b"installer bytes"):
    f = tmp_path / "Waffler-Setup-4.0.3.exe"
    f.write_bytes(data)
    return f, "sha256:" + hashlib.sha256(data).hexdigest()


@pytest.fixture
def fresh_updater(monkeypatch):
    updater._reset_state()
    yield
    updater._reset_state()


def test_install_refuses_a_bad_hash_and_a_bad_size(tmp_path, monkeypatch, fresh_updater):
    f, digest = _payload(tmp_path)
    ran = []
    monkeypatch.setattr(updater, "_install_windows", ran.append)
    monkeypatch.setattr(updater, "_install_macos", ran.append)
    monkeypatch.setattr(updater, "record_pending_update", lambda v: None)
    monkeypatch.setattr(updater, "_expected_digest_for_url", lambda url: None)
    with updater._state_lock:
        updater._state.update(expected_digest="sha256:" + "0" * 64, expected_size=f.stat().st_size)
    with pytest.raises(RuntimeError, match="digest mismatch"):
        updater.install_and_restart(str(f))
    with updater._state_lock:
        updater._state.update(expected_digest=digest, expected_size=f.stat().st_size + 1)
    with pytest.raises(RuntimeError, match="size mismatch"):
        updater.install_and_restart(str(f))
    assert ran == []
    with updater._state_lock:
        updater._state.update(expected_digest=digest, expected_size=f.stat().st_size)
    updater.install_and_restart(str(f))
    assert ran == [f]


def test_a_download_of_the_wrong_size_is_thrown_away(tmp_path, monkeypatch, fresh_updater):
    monkeypatch.setattr(updater.tempfile, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(updater, "_expected_asset_for_url", lambda url: ("sha256:" + "a" * 64, 999))

    def fake_download(url, partial, dest):
        dest.write_bytes(b"short")
        with updater._state_lock:
            updater._state.update(done=True, active=False, path=str(dest))
    monkeypatch.setattr(updater, "_download_with_requests", fake_download)
    monkeypatch.setattr(updater, "_download_with_curl", fake_download)
    url = GH + "v4.0.3/Waffler-Setup-4.0.3.exe"
    updater._download_worker(url)
    p = updater.get_progress()
    assert p["error"] == um.UPDATE_DOWNLOAD_FAILED and not p["done"] and p["path"] is None
    assert "size mismatch" in p["error_detail"]
    assert list(tmp_path.iterdir()) == []


def test_one_dropped_connection_is_tried_again(tmp_path, monkeypatch, fresh_updater):
    monkeypatch.setattr(updater.tempfile, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(updater, "_expected_asset_for_url", lambda url: ("sha256:" + "a" * 64, 4))
    tries = []

    def flaky(url, partial, dest):
        tries.append(1)
        if len(tries) == 1:
            raise TimeoutError("download stalled")
        dest.write_bytes(b"full")
        with updater._state_lock:
            updater._state.update(done=True, active=False, path=str(dest))
    monkeypatch.setattr(updater, "_download_with_requests", flaky)
    monkeypatch.setattr(updater, "_download_with_curl", flaky)
    updater._download_worker(GH + "v4.0.3/Waffler-Setup-4.0.3.exe")
    p = updater.get_progress()
    assert len(tries) == 2 and p["done"] and p["error"] is None


def test_the_asset_s_digest_and_size_come_from_github_for_that_tag(monkeypatch):
    asked = []

    class Resp:
        status_code = 200

        def json(self):
            return release("4.0.3", size=65646100, digest="sha256:" + "b" * 64)
    monkeypatch.setattr(updater.requests, "get", lambda url, **k: asked.append(url) or Resp())
    url = GH + "v4.0.3/Waffler-Setup-4.0.3.exe"
    assert updater._expected_asset_for_url(url) == ("sha256:" + "b" * 64, 65646100)
    assert updater._expected_digest_for_url(url) == "sha256:" + "b" * 64
    assert asked[0] == "https://api.github.com/repos/jbf-tars/Waffler/releases/tags/v4.0.3"
    assert updater._expected_asset_for_url("https://example.com/x.exe") == (None, None)


@pytest.mark.parametrize("status,refused", [("Valid", False), ("NotSigned", False), (None, False),
                                            ("UnknownError", False), ("HashMismatch", True),
                                            ("NotTrusted", True)])
def test_a_signature_that_is_there_and_broken_is_refused(status, refused, monkeypatch):
    monkeypatch.setattr(updater, "_log_windows_signature_status", lambda p: status)
    if refused:
        with pytest.raises(RuntimeError, match=str(status)):
            updater._check_windows_signature(Path("Waffler-Setup-4.0.3.exe"))
    else:
        updater._check_windows_signature(Path("Waffler-Setup-4.0.3.exe"))


def test_windows_installs_quietly_with_inno_setup_s_flags():
    bat = updater.update_batch_text()
    assert "/VERYSILENT /SUPPRESSMSGBOXES /NORESTART" in bat
    assert 'start "" "%WAFFLER_EXE%"' in bat                        # and opens Waffler again
    iss = (ROOT / "installer" / "windows" / "Waffler.iss").read_text(encoding="utf-8")
    assert "PrivilegesRequired=lowest" in iss                       # no admin prompt in the way


# ── app.py: never while recording; the notice's button ──────────────────────

_TREE = ast.parse((ROOT / "app.py").read_text(encoding="utf-8"))


def _install(monkeypatch, meeting_busy="", recording=False):
    api = next(n for n in _TREE.body if isinstance(n, ast.ClassDef) and n.name == "Api")
    method = next(n for n in api.body if isinstance(n, ast.FunctionDef)
                  and n.name == "install_update_and_restart")
    helper = next(n for n in _TREE.body if isinstance(n, ast.FunctionDef)
                  and n.name == "_update_would_interrupt")
    installed = []
    ns = {"os": os, "_pipeline": types.SimpleNamespace(is_recording=recording), "_log_to_file": lambda m: None,
          "UPDATE_INSTALL_FAILED": um.UPDATE_INSTALL_FAILED, "UPDATE_WAITING": um.UPDATE_WAITING,
          "DOWNLOAD_PAGE": um.DOWNLOAD_PAGE, "UPDATE_WAITING_MEETING": um.UPDATE_WAITING_MEETING,
          "_safe_stop": types.SimpleNamespace(busy=lambda: meeting_busy, run=lambda: None)}
    exec(compile(ast.Module([helper, method], []), "<app.py>", "exec"), ns)
    fake = types.SimpleNamespace(get_progress=lambda: {"path": "C:/t/Waffler-Setup-4.0.3.exe"},
                                 set_before_exit=lambda fn: None, install_and_restart=installed.append)
    import src
    monkeypatch.setattr(src, "updater", fake, raising=False)
    monkeypatch.setitem(sys.modules, "src.updater", fake)
    return ns["install_update_and_restart"](None, "C:/t/Waffler-Setup-4.0.3.exe"), installed


@pytest.mark.parametrize("busy", ["a meeting is being recorded", "a meeting is being written up"])
def test_the_install_waits_while_a_meeting_is_recorded_or_its_notes_written(monkeypatch, busy):
    r, installed = _install(monkeypatch, meeting_busy=busy)
    assert r == {"ok": False, "busy": True, "error": um.UPDATE_WAITING_MEETING} and installed == []


def test_the_install_waits_while_a_dictation_is_recorded(monkeypatch):
    r, installed = _install(monkeypatch, recording=True)
    assert r["busy"] is True and installed == []
    r, installed = _install(monkeypatch)
    assert r == {"ok": True} and installed == ["C:/t/Waffler-Setup-4.0.3.exe"]


def test_the_notice_s_update_button_runs_the_in_app_update():
    src = (ROOT / "app.py").read_text(encoding="utf-8")
    assert 'elif action == "update_now":' in src
    branch = src.split('elif action == "update_now":', 1)[1].split("elif ", 1)[0]
    assert "_tray_check_for_updates" in branch          # window up, checkForUpdatesManual(): in-app
    assert "_start_update_notice()" in src
    js = (ROOT / "ui" / "app.js").read_text(encoding="utf-8")
    assert "window.waffler_update_ready = function" in js
    flow = js.split("async function startDownloadFlow", 1)[1].split("\n}\n", 1)[0]
    assert "browserUrl" not in flow                     # no download page while it updates
