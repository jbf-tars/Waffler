"""Talking to scripts/e2e/server.py: the page's own calls (POST /bridge) and
the check's controls. Standard library only."""
from __future__ import annotations

import json
import time
import urllib.request


class Client:
    def __init__(self, port: int):
        self.base = f"http://127.0.0.1:{port}"

    def _post(self, path: str, obj) -> dict:
        req = urllib.request.Request(self.base + path, data=json.dumps(obj).encode(), method="POST")
        with urllib.request.urlopen(req, timeout=120) as r:
            return json.loads(r.read())

    def call(self, method: str, path: str, body=None):
        """One call as the page makes it: {"status", "body"}."""
        return self._post("/bridge", {"method": method, "path": path, "body": body})

    def data(self, method: str, path: str, body=None):
        r = self.call(method, path, body)
        if r.get("status") != 200:
            raise RuntimeError(f"{method} {path}: {r}")
        return r["body"]

    def control(self, what: str, **q) -> dict:
        qs = "&".join(f"{k}={v}" for k, v in q.items())
        with urllib.request.urlopen(f"{self.base}/control/{what}" + (f"?{qs}" if qs else ""), timeout=60) as r:
            return json.loads(r.read())

    def alive(self) -> bool:
        try:
            self.control("info")
            return True
        except Exception:  # noqa: BLE001
            return False

    def wait_note(self, note_id: str, until, timeout: float = 300.0, every: float = 1.0) -> dict:
        end = time.time() + timeout
        note = {}
        while time.time() < end:
            note = self.data("GET", f"/notes/{note_id}")
            if until(note):
                return note
            time.sleep(every)
        raise TimeoutError(f"note {note_id}: status={note.get('status')} error={note.get('error')!r}")
