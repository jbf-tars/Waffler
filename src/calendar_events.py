"""The calendars already on this computer: what is on now, and what is next.

No account is signed in to and nothing is sent anywhere. On a Mac the events
come from EventKit (the Calendar app's own store, which already holds any
iCloud, Google or Exchange calendars added in System Settings), through a
small helper (mac/calendar, built as ``waffler-calendar``) that this module
runs and reads one JSON answer from. macOS asks the person for access the
normal way, the first time ``request_access`` is called; nothing here changes
a privacy setting.

Windows: not available yet. Its calendar store needs a packaged app identity
or a sign-in, neither of which Waffler has, so ``WindowsCalendar`` answers
NOT_AVAILABLE and an empty list. The interface is the same, so a real one can
take its place.

Pure parts, tested without any calendar:
  ``parse_events``   the helper's answer -> ``CalEvent``s (anything odd dropped)
  ``current_event``  the event a meeting starting now belongs to
  ``due_reminders``  events with two or more people starting within a minute

Titles and names are the person's own: they are never logged.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional

READY, NOT_ASKED, DENIED, WRITE_ONLY, NOT_AVAILABLE = (
    "ready", "not_asked", "denied", "write_only", "not_available")
STATUSES = (READY, NOT_ASKED, DENIED, WRITE_ONLY, NOT_AVAILABLE)

HELPER = "waffler-calendar"
CALL_TIMEOUT_S = 10.0
REQUEST_TIMEOUT_S = 310.0          # the person answers the system's prompt
# A meeting started up to this long before an event, or this long after it
# began, belongs to it.
EARLY_S = 5 * 60.0
LATE_S = 15 * 60.0
REMIND_LEAD_S = 60.0
MAX_TITLE = 200
MAX_PEOPLE = 100


@dataclass(frozen=True)
class Person:
    name: str
    email: str = ""
    me: bool = False


@dataclass(frozen=True)
class CalEvent:
    id: str
    title: str
    start: float                    # seconds since 1970
    end: float
    all_day: bool = False
    attendees: tuple = field(default_factory=tuple)

    @property
    def key(self) -> str:
        """One occurrence of an event (a repeating one has one id for all)."""
        return f"{self.id}@{int(self.start)}"


def _text(value, limit: int) -> str:
    return " ".join(str(value).split())[:limit] if isinstance(value, str) else ""


def _number(value) -> Optional[float]:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def parse_events(answer) -> list:
    """The helper's ``events`` list as CalEvents. Anything malformed is left out."""
    out = []
    items = answer.get("events") if isinstance(answer, dict) else None
    for raw in items if isinstance(items, list) else []:
        if not isinstance(raw, dict):
            continue
        start, end = _number(raw.get("start")), _number(raw.get("end"))
        if start is None or end is None or end < start:
            continue
        people = []
        for p in raw.get("attendees") if isinstance(raw.get("attendees"), list) else []:
            if not isinstance(p, dict):
                continue
            name, email = _text(p.get("name"), 120), _text(p.get("email"), 200)
            if name or email:
                people.append(Person(name=name, email=email, me=p.get("me") is True))
        out.append(CalEvent(id=_text(raw.get("id"), 300), title=_text(raw.get("title"), MAX_TITLE),
                            start=start, end=end, all_day=raw.get("all_day") is True,
                            attendees=tuple(people[:MAX_PEOPLE])))
    return out


def current_event(events: Iterable[CalEvent], now: float, early_s: float = EARLY_S,
                  late_s: float = LATE_S) -> Optional[CalEvent]:
    """The event a meeting started at ``now`` is most likely for: not an
    all-day one, starting within ``early_s`` from now or begun no more than
    ``late_s`` ago (and not over). The nearest start wins; on a tie, the one
    with more people."""
    fits = [e for e in events if not e.all_day and e.start - early_s <= now <= min(e.end, e.start + late_s)
            and e.end > now]
    if not fits:
        return None
    return min(fits, key=lambda e: (abs(e.start - now), -len(e.attendees)))


def due_reminders(events: Iterable[CalEvent], now: float, already: set,
                  lead_s: float = REMIND_LEAD_S) -> list:
    """Events with two or more people that start within ``lead_s`` and have
    not been reminded of (``already`` holds ``CalEvent.key``s)."""
    return [e for e in events
            if not e.all_day and len(e.attendees) >= 2 and 0 < e.start - now <= lead_s
            and e.key not in already]


# ── Where the events come from ──────────────────────────────────────────────

class NoCalendar:
    """No calendar on this computer that Waffler can read."""
    available = False

    def status(self) -> str:
        return NOT_AVAILABLE

    def request_access(self) -> str:
        return NOT_AVAILABLE

    def events(self, start: float, end: float) -> list:
        return []


class WindowsCalendar(NoCalendar):
    """Not available yet (see the module's note)."""


def helper_path() -> Path:
    """Inside the .app when packaged, mac/build/ in a checkout."""
    if getattr(sys, "frozen", False):
        beside = Path(sys.executable).with_name(HELPER)
        bundled = Path(getattr(sys, "_MEIPASS", beside.parent)) / HELPER
        return bundled if bundled.is_file() and not beside.is_file() else beside
    return Path(__file__).resolve().parent.parent / "mac" / "build" / HELPER


class MacCalendar:
    available = True

    def __init__(self, path: Optional[Path] = None, run=None):
        self.path = Path(path) if path else helper_path()
        self._run = run or subprocess.run

    def _ask(self, args: list, timeout: float) -> dict:
        if not self.path.is_file():
            return {"status": NOT_AVAILABLE}
        try:
            done = self._run([str(self.path), *args], capture_output=True, text=True,
                             timeout=timeout, env={"PATH": os.environ.get("PATH", "")})
            answer = json.loads((done.stdout or "").strip().splitlines()[-1]) if done.stdout else {}
        except Exception:  # noqa: BLE001 — a missing or broken helper is "not available"
            return {"status": NOT_AVAILABLE}
        if not isinstance(answer, dict) or answer.get("status") not in STATUSES:
            return {"status": NOT_AVAILABLE}
        return answer

    def status(self) -> str:
        return self._ask(["status"], CALL_TIMEOUT_S)["status"]

    def request_access(self) -> str:
        """The system's own prompt, the first time; then the answer."""
        return self._ask(["request"], REQUEST_TIMEOUT_S)["status"]

    def events(self, start: float, end: float) -> list:
        answer = self._ask(["events", str(int(start)), str(int(end) + 1)], CALL_TIMEOUT_S)
        return parse_events(answer) if answer.get("status") == READY else []


def for_this_computer():
    if sys.platform == "darwin":
        return MacCalendar()
    if sys.platform == "win32":
        return WindowsCalendar()
    return NoCalendar()
