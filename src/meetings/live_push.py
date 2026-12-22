"""The words of a meeting being recorded, sent to the account as it records,
so Claude's connector to the account (claude.ai, on the phone or the web)
can answer "what's been said so far?" during the meeting.

Signed in to an account, every half minute while a meeting records, the
lines this computer has written down for it so far (the half-minute pieces
the recorder writes down as it goes) go to the account's
`POST /api/live/{id}`; when the recording stops, `DELETE /api/live/{id}`
says whether it finished (the finished meeting follows by sync and takes the
words' place) or was thrown away (the words go at once). The service keeps
them in memory only and only for this account; the contract is the
service's natter/hosted_live.py.

What is sent is text: the lines already written down, the title and what
the person typed. Never audio, and never the Meetings page's quicker "live
words", which are never saved anywhere.

Presence is not words. A round is sent every half minute for as long as the
meeting records, so the account's other devices can show "Recording now on
<this computer>" and the service never marks it quiet. When the account has
no Claude connector (the answer says `"words": false`, or an older service
says 409 `no_connector`), or when the setting `send_live_words` is off, the
round carries presence only: `source`, `device`, `state`, `elapsed_s` and
`started_at`, and no lines, typed notes or title. With no connector, words
are tried again every few minutes (NO_CONNECTOR_WAIT_S); with the setting off,
never. `device` is a short name for this computer (device_name()), and
nothing else that identifies it.

Stop from elsewhere: an answer that says `"stop": true` means another of the
account's devices asked this one to stop. The recording is stopped exactly as
the app's own Stop does it (`stop`, the controller's), once, and only if that
same meeting is still the one recording; the DELETE `finished` follows.

Only new or changed lines are sent. The service answers how many lines it
holds: fewer than were sent (it restarted) and every line goes again.

A meeting being recorded into the person's team (team_space.py) says so:
every round carries `"space": "team"`, so the whole team sees "Recording now:
<name>". The service answering 404 `no_team` means the person is no longer in
the team: `on_no_team` is called (the controller forgets the team's copy, and
the meeting being recorded becomes the person's own), and the next round goes
without the space.

`LivePusher.tick()` does one round and never raises; `run()` calls it every
`every_s` on a thread of its own, so a recording never waits on it.
"""
from __future__ import annotations

import re
import subprocess
import sys
import threading
import time
import socket

from . import team_space

EVERY_S = 30.0                 # how often, while a meeting records
NO_CONNECTOR_WAIT_S = 300.0    # the account has no Claude connector: asked again after this
MOST_LINES = 1000              # lines in one request (the service takes up to 1,500)
END_TRIES = 6                  # tries at saying a recording ended, before giving up
SETTING = "send_live_words"
DEVICE_MAX = 60


def _clean_name(raw: str) -> str:
    name = re.sub(r"[\x00-\x1f\x7f]", " ", raw or "").strip()
    name = re.sub(r"\.(local|lan|home|localdomain)$", "", name, flags=re.I)
    return re.sub(r"\s+", " ", name).strip()[:DEVICE_MAX].strip()


def _read_device_name() -> str:
    name = ""
    if sys.platform == "darwin":
        try:
            name = _clean_name(subprocess.run(["scutil", "--get", "ComputerName"], capture_output=True,
                                              text=True, timeout=3).stdout)
        except Exception:  # noqa: BLE001
            name = ""
    if not name:
        try:
            name = _clean_name(socket.gethostname())
        except Exception:  # noqa: BLE001
            name = ""
    return name or ("Mac" if sys.platform == "darwin" else "PC")


_device: list[str] = []


def device_name() -> str:
    """A short, friendly name for this computer, for other devices to show
    ("MacBook Pro"). Worked out once; at most 60 characters."""
    if not _device:
        _device.append(_read_device_name())
    return _device[0]


class LivePusher:
    """`state()` is the recorder's ({"recording", "note_id", "note_elapsed_s"}).
    `send(method, path, body)` makes one request to the account and answers
    (status, json body or None, Retry-After seconds or None), or raises when
    it could not be sent; None when this computer is not signed in."""

    def __init__(self, store, state, send, clock=time.monotonic, log=lambda msg: None,
                 stop=None, device=None, on_no_team=None, confirm_team=lambda: None):
        self.store, self.state, self.send, self.clock, self.log = store, state, send, clock, log
        self.stop = stop                      # the controller's Stop, for "stop" from another device
        self.on_no_team = on_no_team          # the service says the person is in no team now
        self.confirm_team = confirm_team      # asks the service where new recordings go
        self.device = _clean_name(device) if device else None   # None: device_name(), when first needed
        self._stop_for: str | None = None     # a meeting the account asked to stop
        self._present: set[str] = set()       # meetings the account was told are recording (with words or without)
        self._stopped: set[str] = set()       # meetings already stopped for that reason
        self._words_after = 0.0               # no words before this (no connector); presence goes on
        self._lock = threading.Lock()
        self._live: dict[str, dict] = {}      # meeting id -> {"sent": {line id: text}, "held": n, ...}
        self._ending: dict[str, list] = {}    # meeting id -> [reason, tries]
        self._wait_until = 0.0                # nothing at all sent before this (the service said to wait)

    # ── one round ───────────────────────────────────────────────────────────
    def tick(self) -> None:
        with self._lock:
            try:
                self._tick()
            except Exception as e:  # noqa: BLE001 - a round that fails is tried again at the next
                self.log(f"[live] round failed: {type(e).__name__}")

    def _tick(self) -> None:
        st = self.state() or {}
        now_id = st.get("note_id") if st.get("recording") else None
        self._settle(now_id)
        if now_id is None or self.clock() < self._wait_until:
            return
        words = self.store.settings().get(SETTING, True) is not False and self.clock() >= self._words_after
        self._stop_for = None
        self._send_round(now_id, st, words)
        if self._stop_for == now_id and now_id not in self._stopped and self.stop is not None:
            self._stopped.add(now_id)
            self._stop_for = None
            cur = self.state() or {}
            if cur.get("recording") and cur.get("note_id") == now_id:      # still that meeting
                self.log("[live] stopping: asked from another device")
                self.stop()
                after = self.state() or {}
                self._settle(after.get("note_id") if after.get("recording") else None)

    def _settle(self, now_id) -> None:
        """Say that recordings which are no longer the one recording have ended."""
        for mid in [m for m in self._present if m != now_id]:   # stopped since the last round
            note = self.store.get_note(mid)
            gone = note is None or bool(note.get("deleted"))
            self._ending[mid] = ["cancelled" if gone else "finished", 0]
            self._present.discard(mid)
            self._live.pop(mid, None)
        for mid, ending in list(self._ending.items()):
            self._end(mid, ending)

    def _end(self, mid: str, ending: list) -> None:
        reason, tries = ending
        try:
            answer = self.send("DELETE", f"/api/live/{mid}?reason={reason}", None)
        except Exception:  # noqa: BLE001 - offline: next round
            answer = (0, None, None)
        if answer is None or answer[0] in range(200, 300) or answer[0] in (400, 401, 403, 404) \
                or tries + 1 >= END_TRIES:
            self._ending.pop(mid, None)       # said, or never will be (the service forgets it in time)
        else:
            ending[1] = tries + 1

    def _presence(self, note: dict, st: dict) -> dict:
        if self.device is None:
            self.device = device_name()
        out = {"source": "desktop", "device": self.device, "started_at": note.get("created_at"),
               "state": "recording", "elapsed_s": min(float(st.get("note_elapsed_s") or 0), 48 * 3600.0)}
        if note.get("space") == "team":
            out["space"] = "team"             # live for the whole team
        return out

    def _answered(self, mid: str, data) -> None:
        if isinstance(data, dict) and data.get("stop") is True:
            self._stop_for = mid

    def _send_round(self, mid: str, st: dict, words: bool) -> None:
        note = self.store.get_note(mid)
        if note is None or note.get("deleted"):
            return
        if note.get("space") == "team" and mid in team_space.unconfirmed(self.store):
            self.confirm_team()               # is it still the team's? Nothing is shown to it before that is known
            note = self.store.get_note(mid)
            if note is None or mid in team_space.unconfirmed(self.store):
                return
        base = self._presence(note, st)
        self._present.add(mid)
        if not words:
            self._send_presence(mid, base)
            return
        live = self._live.setdefault(mid, {"sent": {}, "held": 0, "full": False})
        if live["full"]:
            self._send_presence(mid, base)
            return
        lines = {s["id"]: s for s in self.store.segments(mid)}
        resend = live["held"] < len(live["sent"])             # the service forgot them (a restart)
        sent = {} if resend else live["sent"]
        new = [s for sid, s in lines.items() if sent.get(sid) != s["text"]]
        gone = [sid for sid in sent if sid not in lines]      # deleted by hand since
        rows = [{"id": s["id"], "source": "system" if s.get("source") == "system" else "mic",
                 "start_s": max(0.0, float(s["start_s"])), "end_s": max(float(s["start_s"]), float(s["end_s"])),
                 "text": s["text"]} for s in new]
        rows += [{"id": sid, "source": "mic", "start_s": 0.0, "end_s": 0.0, "text": ""} for sid in gone]
        base = {**base, "title": note.get("title") or "", "my_notes": (note.get("my_notes") or "")[:20_000]}
        batches = [rows[i:i + MOST_LINES] for i in range(0, len(rows), MOST_LINES)] or [[]]
        for i, batch in enumerate(batches):
            body = {**base, "lines": batch, "replace": resend and i == 0}
            try:
                answer = self.send("POST", f"/api/live/{mid}", body)
            except Exception:  # noqa: BLE001 - offline: what was not taken goes next round
                return
            if answer is None:                                 # signed out
                return
            status, data, wait = answer
            if status == 200 and isinstance(data, dict):
                self._answered(mid, data)
                if data.get("words") is False:                 # no connector: presence only, words again later
                    self._words_after = self.clock() + NO_CONNECTOR_WAIT_S
                    self._live.pop(mid, None)                  # nothing of it is held there
                    return
                if resend and i == 0:
                    live["sent"] = {}
                for r in batch:
                    if r["text"]:
                        live["sent"][r["id"]] = r["text"]
                    else:
                        live["sent"].pop(r["id"], None)
                held = data.get("lines")
                live["held"] = held if isinstance(held, int) and not isinstance(held, bool) else 0
                continue
            self._refused(mid, live, status, data, wait)
            return

    def _send_presence(self, mid: str, body: dict) -> None:
        """A round without words: only that the meeting is being recorded."""
        try:
            answer = self.send("POST", f"/api/live/{mid}", body)
        except Exception:  # noqa: BLE001 - offline: next round
            return
        if answer is None:
            return
        status, data, wait = answer
        if status == 200:
            self._answered(mid, data)
            return
        self._refused(mid, self._live.get(mid), status, data, wait)

    def _refused(self, mid: str, live, status: int, data, wait) -> None:
        code = data.get("code") if isinstance(data, dict) else None
        if status == 404 and code == "no_team":
            self._live.pop(mid, None)
            self.log("[live] the service says you are no longer in the team")
            if self.on_no_team is not None:
                try:
                    self.on_no_team()                  # the meeting becomes the person's own; next round says so
                except Exception:  # noqa: BLE001
                    pass
        elif status == 409 and code == "no_connector":
            self._words_after = self.clock() + NO_CONNECTOR_WAIT_S   # an older service: presence only is refused too, quietly
            self._live.pop(mid, None)
        elif status == 413 and live is not None:
            live["full"] = True                            # as many words as a live meeting may hold
        elif status in (429, 503):
            self._wait_until = self.clock() + min(max(wait or 60.0, 10.0), 900.0)
        elif status == 401:
            self._live.pop(mid, None)
        else:
            self.log(f"[live] not taken (answer {status})")

    # ── the loop ────────────────────────────────────────────────────────────
    def run(self, stop: threading.Event, every_s: float = EVERY_S) -> None:
        while not stop.wait(every_s):
            self.tick()
