"""Meetings being recorded on the account's other devices (an iPhone, an
Apple Watch, another computer), so the Meetings page can say "Recording now
on <device>" with a clock and a Stop button.

Signed in, every 20 seconds `GET /api/live` (the service's list of live
meetings, without their words) is read, and the ones recording or paused
that are not the meeting recording on this computer are kept. Stop is
`POST /api/live/{id}/stop` with this computer's name: it asks the device
recording to stop, which hears it in its next round. Nothing here ever
reads words: the list has none.

`send(method, path, body)` is the same as live_push's: (status, json, wait),
None when signed out, raises when the service could not be reached.
"""
from __future__ import annotations

import re
import threading
import time

EVERY_S = 20.0
STALE_S = 90.0            # the service not reached for this long: show nothing rather than something old
_ID = re.compile(r"^[0-9a-f]{32}$")
_KEYS = ("id", "source", "device", "title", "state", "started_at", "so_far_s", "quiet_s", "stop_asked")


def _num(v) -> float:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v == v else 0.0


class LiveOthers:
    def __init__(self, state, send, device=None, clock=time.monotonic, log=lambda msg: None):
        self.state, self.send, self.clock, self.log = state, send, clock, log
        self._device = device                  # a name, or a function that gives it
        self._lock = threading.Lock()
        self._meetings: list[dict] = []
        self._got_at = 0.0
        self._signed_in = False

    def _name(self) -> str:
        d = self._device
        return (d() if callable(d) else d) or ""

    # ── the list ────────────────────────────────────────────────────────────
    def refresh(self) -> None:
        """One read of the list. Never raises."""
        try:
            answer = self.send("GET", "/api/live", None)
        except Exception as e:  # noqa: BLE001 - not reached: the last list stands for a little while
            self.log(f"[live] list not read: {type(e).__name__}")
            return
        with self._lock:
            if answer is None:                                  # signed out
                self._signed_in, self._meetings = False, []
                return
            self._signed_in = True
            status, data, _ = answer
            if status != 200 or not isinstance(data, dict) or not isinstance(data.get("meetings"), list):
                return
            try:
                st = self.state() or {}
            except Exception:  # noqa: BLE001
                st = {}
            mine = st.get("note_id") if st.get("recording") else None
            out = []
            for m in data["meetings"]:
                if not isinstance(m, dict) or m.get("state") not in ("recording", "paused"):
                    continue
                if not isinstance(m.get("id"), str) or m["id"] == mine:
                    continue
                row = {k: m.get(k) for k in _KEYS}
                row["so_far_s"], row["quiet_s"] = _num(m.get("so_far_s")), _num(m.get("quiet_s"))
                row["stop_asked"] = bool(m.get("stop_asked"))
                out.append(row)
            self._meetings, self._got_at = out, self.clock()

    def snapshot(self) -> dict:
        """{"signed_in", "meetings": [...], "age_s"}: what the page shows. `age_s`
        is how long ago the list was read, for the clock to add to `so_far_s`."""
        with self._lock:
            age = max(0.0, self.clock() - self._got_at)
            if not self._signed_in or age > STALE_S:
                return {"signed_in": self._signed_in, "meetings": [], "age_s": 0.0}
            return {"signed_in": True, "meetings": [dict(m) for m in self._meetings], "age_s": age}

    # ── stop ────────────────────────────────────────────────────────────────
    def stop(self, meeting_id: str) -> dict:
        """Ask the device recording `meeting_id` to stop. {"ok", "asked", "error"}."""
        if not isinstance(meeting_id, str) or not _ID.match(meeting_id):
            return {"ok": False, "error": "That recording isn't there any more."}
        with self._lock:
            known = any(m["id"] == meeting_id for m in self._meetings)
        if not known:
            return {"ok": False, "error": "That recording isn't there any more."}
        try:
            answer = self.send("POST", f"/api/live/{meeting_id}/stop", {"device": self._name()})
        except Exception:  # noqa: BLE001
            return {"ok": False, "error": "Couldn't reach your account. Try again."}
        if answer is None:
            return {"ok": False, "error": "Sign in to your account first."}
        status, data, _ = answer
        if status == 200:
            with self._lock:
                for m in self._meetings:
                    if m["id"] == meeting_id:
                        m["stop_asked"] = True
            return {"ok": True, "asked": True}
        if status == 404:
            self.refresh()
            return {"ok": False, "error": "That recording has already ended."}
        return {"ok": False, "error": "Couldn't ask it to stop. Try again."}

    # ── the loop ────────────────────────────────────────────────────────────
    def run(self, stop: threading.Event, every_s: float = EVERY_S) -> None:
        self.refresh()
        while not stop.wait(every_s):
            self.refresh()
