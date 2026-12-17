"""Is there a newer Waffler, and which file is it for this computer?

Two parts:

* ``latest_offer(releases, current, system)``: from GitHub's list of
  Waffler's releases, the newest published one (no drafts, no pre-releases),
  if it is newer than ``current``, with the one installer for this computer:
  ``Waffler-Setup-<version>.exe`` on Windows, ``Waffler-<version>-mac.dmg``
  on a Mac. Only a file of that name counts (any other ``.exe`` in a release
  is never taken), and its size and GitHub's SHA-256 digest come with it, so
  the download can be checked against the release's own data
  (src/updater.py).

* ``UpdateNotice``: the check made without being asked, a little after
  Waffler opens and then every few hours. When a newer version is out it
  says so once, calmly ("Waffler 4.0.3 is ready", with Update), never while
  a dictation or a meeting is being recorded or written up: it waits for a
  quiet moment. Clicking Update runs the same in-app update as Settings,
  About (download, check, install quietly, open again).

Nothing is sent to GitHub but the request for the list of releases.
"""

from __future__ import annotations

import re
import threading
import time
from typing import Callable, Iterable, NamedTuple, Optional

RELEASES_URL = "https://api.github.com/repos/jbf-tars/waffler/releases"
FIRST_CHECK_S = 90.0                # after Waffler opens
CHECK_EVERY_S = 6 * 3600.0          # then every six hours
TRY_AGAIN_S = 60.0                  # a notice waiting for a quiet moment
NOTICE_KIND = "update_ready"        # src/notifier.py
UPDATE_ACTION = "update_now"        # the pill's button (app.py _on_toast_action)
LATER_ACTION = "update_later"       # its cross


class Offer(NamedTuple):
    version: str                    # "4.0.3"
    url: str                        # the installer's browser_download_url
    name: str                       # "Waffler-Setup-4.0.3.exe"
    size: int                       # bytes, as GitHub lists the asset (0: unknown)
    digest: str                     # "sha256:..." as GitHub lists it ("" unknown)
    release_url: str


def parse_ver(v) -> tuple:
    """The leading dotted number of a tag: "v4.0.3" and "4.0.3-hotfix" are
    (4, 0, 3); anything else is (0,)."""
    m = re.match(r"v?(\d+(?:\.\d+)*)", str(v or ""))
    if not m:
        return (0,)
    try:
        return tuple(int(x) for x in m.group(1).split("."))
    except ValueError:
        return (0,)


def asset_name(version: str, system: str) -> str:
    """The installer's name in a release, as the release workflows name it."""
    if system == "Darwin":
        return f"Waffler-{version}-mac.dmg"
    return f"Waffler-Setup-{version}.exe"


def pick_asset(assets: Iterable, version: str, system: str) -> Optional[dict]:
    """The one installer for this computer in a release's assets, or None."""
    want = asset_name(version, system)
    for asset in assets or []:
        if isinstance(asset, dict) and asset.get("name") == want and asset.get("browser_download_url"):
            return asset
    return None


def latest_offer(releases, current: str, system: str) -> tuple:
    """(the newest published version or "", an Offer when it is newer than
    ``current`` and has an installer for this computer, else None)."""
    candidates = [r for r in (releases or []) if isinstance(r, dict) and not r.get("draft")
                  and not r.get("prerelease") and r.get("tag_name")]
    if not candidates:
        return "", None
    newest = max(candidates, key=lambda r: parse_ver(r["tag_name"]))
    version = str(newest["tag_name"]).lstrip("v")
    if parse_ver(version) <= parse_ver(current):
        return version, None
    asset = pick_asset(newest.get("assets"), version, system)
    if asset is None:
        return version, None
    size = asset.get("size")
    return version, Offer(version, str(asset["browser_download_url"]), str(asset["name"]),
                          size if isinstance(size, int) and size > 0 else 0,
                          str(asset.get("digest") or ""), str(newest.get("html_url") or ""))


def fetch_releases(timeout: float = 10.0):
    """GitHub's list of Waffler's releases (newest 20). Raises on failure,
    with the HTTP status in the message."""
    import requests
    r = requests.get(RELEASES_URL, timeout=timeout,
                     headers={"Accept": "application/vnd.github.v3+json"}, params={"per_page": 20})
    if r.status_code != 200:
        raise RuntimeError(f"GitHub returned HTTP {r.status_code}")
    data = r.json()
    if not isinstance(data, list):
        raise RuntimeError("no releases in the GitHub response")
    return data


def notice_text(version: str) -> tuple:
    """(heading, body, buttons) of the notice, as the pill table reads it
    (src/pill.py: "Waffler 4.0.3 is ready", one Update button)."""
    return (f"Waffler {version} is ready",
            "Update now: Waffler downloads it, installs it and opens again.",
            [{"label": "Update", "action": UPDATE_ACTION, "kind": "primary"},
             {"label": "Later", "action": LATER_ACTION, "kind": "secondary"}])


class UpdateNotice:
    """The check made without being asked. Everything it uses is passed in,
    so tests run it without a network, a window or a clock."""

    def __init__(self, current: str, system: str, show: Callable[[Offer], bool],
                 busy: Callable[[], str] = lambda: "", fetch: Callable[[], list] = fetch_releases,
                 log: Callable[[str], None] = lambda m: None, clock: Callable[[], float] = time.time,
                 first_check_s: float = FIRST_CHECK_S, every_s: float = CHECK_EVERY_S):
        self.current, self.system = current, system
        self._show, self._busy, self._fetch, self._log, self._clock = show, busy, fetch, log, clock
        self._next_check = clock() + first_check_s
        self.every_s = every_s
        self.waiting: Optional[Offer] = None    # found, not yet said
        self.told: set = set()                  # versions already said this run
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def check(self) -> Optional[Offer]:
        """Ask GitHub now. The offer found (also kept to be said), or None."""
        try:
            version, offer = latest_offer(self._fetch(), self.current, self.system)
        except Exception as e:  # noqa: BLE001
            self._log(f"[update] background check failed: {str(e)[:120]}")
            return None
        if offer is None:
            if version and parse_ver(version) > parse_ver(self.current):
                self._log(f"[update] {version} is out but has no installer for this computer yet")
            return None
        if offer.version not in self.told:
            self.waiting = offer
        return offer

    def tick(self) -> None:
        """Check when due; say what was found at a quiet moment. Never raises."""
        now = self._clock()
        if now >= self._next_check:
            self._next_check = now + self.every_s
            self.check()
        offer = self.waiting
        if offer is None:
            return
        try:
            why = self._busy() or ""
        except Exception:  # noqa: BLE001
            why = ""
        if why:
            return                               # said once it is over
        try:
            shown = bool(self._show(offer))
        except Exception as e:  # noqa: BLE001
            self._log(f"[update] notice not shown: {type(e).__name__}")
            shown = False
        if shown:
            self.told.add(offer.version)
            self.waiting = None
            self._log(f"[update] told: {offer.version} is ready")

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._loop, daemon=True, name="UpdateNotice")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.wait(30.0):
            self.tick()
