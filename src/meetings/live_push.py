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
words", which are never saved anywhere. Nothing is sent when the account has
no Claude connector (the service says `no_connector`, and is asked again
only every few minutes), or when the setting `send_live_words` is off.

Only new or changed lines are sent. The service answers how many lines it
holds: fewer than were sent (it restarted) and every line goes again.

`LivePusher.tick()` does one round and never raises; `run()` calls it every
`every_s` on a thread of its own, so a recording never waits on it.
"""
from __future__ import annotations

import threading
import time

EVERY_S = 30.0                 # how often, while a meeting records
NO_CONNECTOR_WAIT_S = 300.0    # the account has no Claude connector: asked again after this
MOST_LINES = 1000              # lines in one request (the service takes up to 1,500)
END_TRIES = 6                  # tries at saying a recording ended, before giving up
SETTING = "send_live_words"


class LivePusher:
    """`state()` is the recorder's ({"recording", "note_id", "note_elapsed_s"}).
    `send(method, path, body)` makes one request to the account and answers
    (status, json body or None, Retry-After seconds or None), or raises when
    it could not be sent; None when this computer is not signed in."""

    def __init__(self, store, state, send, clock=time.monotonic, log=lambda msg: None):
        self.store, self.state, self.send, self.clock, self.log = store, state, send, clock, log
        self._lock = threading.Lock()
        self._live: dict[str, dict] = {}      # meeting id -> {"sent": {line id: text}, "held": n, ...}
        self._ending: dict[str, list] = {}    # meeting id -> [reason, tries]
        self._wait_until = 0.0                # nothing sent before this (no connector, or told to wait)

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
        for mid in [m for m in self._live if m != now_id]:      # stopped since the last round
            note = self.store.get_note(mid)
            gone = note is None or bool(note.get("deleted"))
            self._ending[mid] = ["cancelled" if gone else "finished", 0]
            self._live.pop(mid)
        for mid, ending in list(self._ending.items()):
            self._end(mid, ending)
        if now_id is None or self.clock() < self._wait_until:
            return
        if self.store.settings().get(SETTING, True) is False:
            return
        self._send_words(now_id, st)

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

    def _send_words(self, mid: str, st: dict) -> None:
        note = self.store.get_note(mid)
        if note is None or note.get("deleted"):
            return
        live = self._live.setdefault(mid, {"sent": {}, "held": 0, "full": False})
        if live["full"]:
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
        base = {"source": "desktop", "title": note.get("title") or "", "started_at": note.get("created_at"),
                "state": "recording", "elapsed_s": min(float(st.get("note_elapsed_s") or 0), 48 * 3600.0),
                "my_notes": (note.get("my_notes") or "")[:20_000]}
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
            code = data.get("code") if isinstance(data, dict) else None
            if status == 409 and code == "no_connector":
                self._wait_until = self.clock() + NO_CONNECTOR_WAIT_S
                self._live.pop(mid, None)                      # nothing of it is held there
            elif status == 413:
                live["full"] = True                            # as many words as a live meeting may hold
            elif status in (429, 503):
                self._wait_until = self.clock() + min(max(wait or 60.0, 10.0), 900.0)
            elif status == 401:
                self._live.pop(mid, None)
            else:
                self.log(f"[live] not taken (answer {status})")
            return

    # ── the loop ────────────────────────────────────────────────────────────
    def run(self, stop: threading.Event, every_s: float = EVERY_S) -> None:
        while not stop.wait(every_s):
            self.tick()
