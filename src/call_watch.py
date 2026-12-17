"""Is a call on? Should Waffler offer to record it, or to finish?

Pure and clock-driven. Something else (src/mic_users.py) says which programs
hold the microphone right now; ``CallWatch.tick`` is given that list about once
a second, with whether a meeting is recording, and answers what to offer:

  OFFER_RECORD  a call app has held the microphone for ``DETECT_AFTER_S``
                (2 s), or a browser for ``BROWSER_DETECT_AFTER_S`` (10 s
                without a break: any tab can use the microphone for a
                moment). Once per call, never while a meeting records (nor
                for the call that was just recorded), at most one offer every
                ``COOLDOWN_S`` (2 minutes), and not at all with the setting
                off. "Not now" on a browser's offer (``dismissed``) keeps that
                browser quiet for ``BROWSER_SNOOZE_S`` (30 minutes).
  OFFER_FINISH  a meeting records and:
                  CALL_ENDED  every call app seen during it has let go of the
                              microphone for ``RELEASE_AFTER_S``;
                  QUIET       nothing has been heard for ``QUIET_AFTER_S``
                              (15 minutes);
                  SLEPT       the computer was asleep (the ticks stopped for
                              more than ``SLEEP_GAP_S``).
                Each once, until it could be true again. Nothing is ever
                stopped here: the person is asked, and finishing goes through
                the meetings controller's own stop.

Waffler itself (its own process ids, or its name) and dictation tools are never
a call. Only apps known to make calls, and browsers (Meet, Teams on the web,
Zoom in a tab), count: anything else using the microphone is left alone.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Callable, Iterable, NamedTuple, Optional

try:
    from app_categories import is_browser
except ImportError:  # imported as src.call_watch
    from src.app_categories import is_browser

DETECT_AFTER_S = 2.0
BROWSER_DETECT_AFTER_S = 10.0
BROWSER_SNOOZE_S = 30 * 60.0
COOLDOWN_S = 120.0
RELEASE_AFTER_S = 3.0
QUIET_AFTER_S = 15 * 60.0
SLEEP_GAP_S = 60.0

OFFER_RECORD, OFFER_FINISH = "offer_record", "offer_finish"
CALL_ENDED, QUIET, SLEPT = "call_ended", "quiet", "slept"
CALL, DICTATION, OWN, OTHER = "call", "dictation", "own", "other"


class MicUser(NamedTuple):
    """A program holding the microphone. ``bundle_id`` on a Mac (may be a
    helper's, such as Chrome's), ``name`` its process or app name, and
    ``display`` the name the program gives itself ("Microsoft Teams"), when
    it is known."""
    pid: int
    bundle_id: str = ""
    name: str = ""
    display: str = ""


@dataclass(frozen=True)
class Event:
    kind: str
    app: str = ""            # OFFER_RECORD: the app's short name, or "" for a browser
    reason: str = ""         # OFFER_FINISH: CALL_ENDED, QUIET or SLEPT
    note_id: Optional[str] = None


# ── The tables (all lower case) ─────────────────────────────────────────────
# Apps that make calls: bundle identifier (or its start) -> the name said.
CALL_BUNDLES = (
    ("us.zoom.", "Zoom"),
    ("com.microsoft.teams", "Teams"),
    ("com.tinyspeck.slackmacgap", "Slack"),
    ("com.apple.facetime", "FaceTime"),
    ("com.apple.avconferenced", "FaceTime"),
    ("net.whatsapp.whatsapp", "WhatsApp"),
    ("desktop.whatsapp", "WhatsApp"),
    ("cisco-systems.spark", "Webex"),
    ("com.cisco.webexmeetingsapp", "Webex"),
    ("com.webex.meetingmanager", "Webex"),
    ("com.hnc.discord", "Discord"),
    ("com.skype.skype", "Skype"),
    ("com.gather.gather", "Gather"),
    ("io.tuple.", "Tuple"),
    ("com.dialpad.", "Dialpad"),
    ("com.ringcentral.", "RingCentral"),
    ("com.goto.", "GoTo"),
    ("com.logmein.gotomeeting", "GoTo"),
    ("org.whispersystems.signal-desktop", "Signal"),
    ("ru.keepcoder.telegram", "Telegram"),
    ("com.bytedance.lark", "Lark"),
    ("com.amazon.chime", "Chime"),
)
# Windows process names (without .exe) and Mac app names -> the name said.
CALL_NAMES = {
    "zoom": "Zoom", "zoom.us": "Zoom", "zoom workplace": "Zoom", "cpthost": "Zoom",
    "teams": "Teams", "ms-teams": "Teams", "msteams": "Teams", "microsoft teams": "Teams",
    "slack": "Slack", "facetime": "FaceTime", "whatsapp": "WhatsApp", "webex": "Webex",
    "ciscowebexstart": "Webex", "webexmta": "Webex", "discord": "Discord", "skype": "Skype",
    "gather": "Gather", "tuple": "Tuple", "dialpad": "Dialpad", "ringcentral": "RingCentral",
    "signal": "Signal", "telegram": "Telegram", "lark": "Lark", "chime": "Chime",
    "whatsapp.root": "WhatsApp", "whatsapp desktop": "WhatsApp", "zoom meetings": "Zoom",
    "microsoft teams (work or school)": "Teams", "teams (work or school)": "Teams",
}
# Safari's sound and camera run in WebKit's own process.
BROWSER_EXTRA_BUNDLES = ("com.apple.webkit.gpu", "com.apple.webkit.webcontent")
# Tools that type what you say: they hold the microphone and are not a call.
DICTATION_BUNDLES = (
    "com.electron.wispr-flow", "com.wispr.", "com.superduper.superwhisper", "com.aquavoice.",
    "com.goodsnooze.macwhisper", "com.prakashjoshipax.voiceink", "com.willowvoice.",
    "com.talonvoice.", "com.nuance.dragon", "com.apple.speechrecognitioncore",
    "com.apple.dictationim", "com.apple.corespeech", "com.apple.assistantd", "com.apple.siri",
    "com.spokenly.", "com.monologue.",
)
DICTATION_NAMES = (
    "wispr flow", "flow", "superwhisper", "aqua", "aqua voice", "macwhisper", "voiceink",
    "willow", "talon", "dragon", "natspeak", "voice access", "voiceaccess", "spokenly",
    "monologue", "corespeechd", "speechrecognitiond", "siri", "dictation",
)
OWN_BUNDLES = ("com.waffler.", "com.natter.")
OWN_NAMES = ("waffler", "natter")


def _base_bundle(bundle_id: str) -> str:
    """A helper's bundle id as its app's: "com.google.chrome.helper.renderer"
    -> "com.google.chrome"."""
    b = (bundle_id or "").strip().lower()
    cut = b.find(".helper")
    return b[:cut] if cut > 0 else b


def _base_name(name: str) -> str:
    n = (name or "").strip().lower()
    if n.endswith(".exe"):
        n = n[:-4]
    for tail in (" helper (renderer)", " helper (gpu)", " helper (plugin)", " helper"):
        if n.endswith(tail):
            n = n[: -len(tail)]
    return n


def classify(user: MicUser, own_pids: Iterable[int] = ()) -> tuple:
    """(CALL | DICTATION | OWN | OTHER, the app's short name for a call app,
    or "" for a browser and everything else)."""
    if user.pid in set(own_pids or ()):
        return OWN, ""
    bundle, name = _base_bundle(user.bundle_id), _base_name(user.name)
    if bundle.startswith(OWN_BUNDLES) or name in OWN_NAMES:
        return OWN, ""
    if bundle.startswith(DICTATION_BUNDLES) or name in DICTATION_NAMES:
        return DICTATION, ""
    for prefix, label in CALL_BUNDLES:
        if bundle == prefix.rstrip(".") or bundle.startswith(prefix):
            return CALL, label
    if name in CALL_NAMES:
        return CALL, CALL_NAMES[name]
    shown = _base_name(getattr(user, "display", ""))
    if shown in CALL_NAMES:
        return CALL, CALL_NAMES[shown]
    if bundle.startswith(BROWSER_EXTRA_BUNDLES) or (bundle or name) and is_browser(bundle, name):
        return CALL, ""
    return OTHER, ""


@dataclass
class _Recording:
    note_id: str
    heard_at: float
    calls_seen: set = field(default_factory=set)
    released_at: Optional[float] = None
    said_ended: bool = False
    said_quiet: bool = False


class CallWatch:
    def __init__(self, clock: Callable[[], float] = time.time, own_pids: Iterable[int] = (),
                 detect_after_s: float = DETECT_AFTER_S, cooldown_s: float = COOLDOWN_S,
                 release_after_s: float = RELEASE_AFTER_S, quiet_after_s: float = QUIET_AFTER_S,
                 sleep_gap_s: float = SLEEP_GAP_S):
        self._clock = clock
        self.own_pids = set(own_pids or ())
        self.detect_after_s = detect_after_s
        self.cooldown_s = cooldown_s
        self.release_after_s = release_after_s
        self.quiet_after_s = quiet_after_s
        self.sleep_gap_s = sleep_gap_s
        self._first_seen: dict = {}       # call key -> when it took the microphone
        self._offered: set = set()        # call keys already offered (or recorded) in this hold
        self._last_offer: Optional[float] = None
        self._offered_key: Optional[tuple] = None  # (key, is a browser) of the last record offer
        self._snoozed: dict = {}          # browser key -> no offer before this time
        self._last_tick: Optional[float] = None
        self._rec: Optional[_Recording] = None

    def _calls(self, holders) -> dict:
        """{key: label} for the call apps holding the microphone now. The key
        is the app (helpers folded into it), so a browser's several helper
        processes are one call."""
        out = {}
        for user in holders or ():
            kind, label = classify(user, self.own_pids)
            if kind == CALL:
                key = label or _base_bundle(user.bundle_id) or _base_name(user.name)
                out[key] = label
        return out

    def tick(self, holders, *, recording: bool, note_id: Optional[str] = None,
             enabled: bool = True, heard: bool = False) -> list:
        now = self._clock()
        slept = self._last_tick is not None and now - self._last_tick > self.sleep_gap_s
        self._last_tick = now
        calls = self._calls(holders)
        for key in list(self._first_seen):
            if key not in calls:
                del self._first_seen[key]
                self._offered.discard(key)
        for key in calls:
            self._first_seen.setdefault(key, now)
        if recording:
            # The calls going on now are being recorded: none is offered, now
            # or once the meeting is finished.
            self._offered |= set(calls)
            return self._while_recording(calls, now, note_id, heard, slept)
        self._rec = None
        if not enabled:
            return []
        if self._last_offer is not None and now - self._last_offer < self.cooldown_s:
            return []
        for key, label in calls.items():
            browser = not label
            wait = max(self.detect_after_s, BROWSER_DETECT_AFTER_S) if browser else self.detect_after_s
            if key in self._offered or now - self._first_seen[key] < wait:
                continue
            if browser and now < self._snoozed.get(key, 0.0):
                continue
            self._offered.add(key)
            self._last_offer = now
            self._offered_key = (key, browser)
            return [Event(OFFER_RECORD, app=label)]
        return []

    def dismissed(self) -> None:
        """The person said "Not now" to the last offer to record. A browser's
        is not offered again for BROWSER_SNOOZE_S; a call app's is as before."""
        if self._offered_key is not None:
            key, browser = self._offered_key
            if browser:
                self._snoozed[key] = self._clock() + BROWSER_SNOOZE_S
        self._offered_key = None

    def _while_recording(self, calls, now, note_id, heard, slept) -> list:
        rec = self._rec
        if rec is None or rec.note_id != note_id:
            rec = self._rec = _Recording(note_id=note_id, heard_at=now)
            slept = False                 # a sleep before this meeting is not its business
        out = []
        if slept:
            out.append(Event(OFFER_FINISH, reason=SLEPT, note_id=note_id))
            rec.heard_at = now            # the quiet clock starts again after waking
        if heard:
            rec.heard_at, rec.said_quiet = now, False
        if calls:
            rec.calls_seen |= set(calls)
            rec.released_at, rec.said_ended = None, False
        elif rec.calls_seen:
            if rec.released_at is None:
                rec.released_at = now
            elif not rec.said_ended and now - rec.released_at >= self.release_after_s:
                rec.said_ended = True
                out.append(Event(OFFER_FINISH, reason=CALL_ENDED, note_id=note_id))
        if not rec.said_quiet and now - rec.heard_at >= self.quiet_after_s:
            rec.said_quiet = True
            out.append(Event(OFFER_FINISH, reason=QUIET, note_id=note_id))
        return out[:1]                    # one question at a time
