"""Waffler notices meetings: offers to record a call, to finish one that has
ended, and (with the calendar on) names meetings and reminds of them.

Runs on one background thread, a tick a second (``MeetingAssist.tick``):

  * which programs hold the microphone (src/mic_users.py) and whether a
    meeting records go to src/call_watch.py, which says when to offer
    "Record this call?" or "Finish?";
  * a meeting that has just started takes its title and its people from the
    calendar event it belongs to (src/calendar_events.py current_event), and
    is linked to it (src/meetings/people.py);
  * every half minute, with the calendar on, events with two or more people
    that start within a minute bring "Meeting in a minute".

Every offer is the small pill Waffler already uses for a question (src/pill.py,
"Your call"): one button, and left alone it goes by itself and nothing
changes. "Record" starts a meeting through the meetings controller;
"Finish" stops it through the controller's own stop (the same as the Finish
button), and only if that same meeting is still the one recording.

Two settings in settings.json, both read on every tick:
  meeting_detection  "Notice calls": on unless exactly false. Covers the
                     record and finish offers.
  meeting_calendar   "Use my calendar": off unless exactly true. Turned on,
                     macOS asks for calendar access the normal way (once).

Let them know (src/meeting_notice.py): while a meeting records and a call
app has the microphone, "Tell them you're recording?" is offered once, in
the meeting's first ten minutes, unless the meetings engine's setting
"notice_reminder" is off. Its button, and "Tell them" on the meeting bar,
paste a short note where the person's cursor is (only into a text field,
never pressing Return) or copy it. Nothing is ever sent by itself.

Check before a meeting (src/preflight.py): with the calendar on and the
offer switched on ("preflight_offer", off unless exactly true), about five
minutes before a meeting with others, "Check Waffler before your 10:00?"
[Check] opens the check in Waffler's window. Once a meeting, never while
one records, and not when a check passed in the last twenty minutes.

Voice chats with an AI (src/call_watch.py): when an AI app (Claude, ChatGPT,
Cursor, or any app holding the microphone while it plays sound) is talked to,
"Record this chat with Claude?" is offered the same way. Record starts a
meeting of the "AI chat" kind (src/meetings/ai_chat.py): the microphone is
"Me", the computer's sound is the AI by name, and the notes are written for
handing back to an AI. The sound programs play is only looked at while such
an app holds the microphone.

Nothing about a meeting's title or its people is ever logged.
"""

from __future__ import annotations

import threading
import time
from typing import Callable, Optional

try:
    import call_watch as _cw
    import calendar_events as _cal
    import meeting_notice as _notice
    import mic_users as _mic
except ImportError:  # imported as src.meeting_assist
    from src import call_watch as _cw
    from src import calendar_events as _cal
    from src import meeting_notice as _notice
    from src import mic_users as _mic

DETECT_SETTING = "meeting_detection"
CALENDAR_SETTING = "meeting_calendar"
TICK_S = 1.0
CALENDAR_EVERY_S = 30.0
HEARD_LEVEL = 0.35          # a source's meter (0..1, -60..0 dBFS) at about -39 dBFS: someone spoke

RECORD_ACTION = "meeting_record"
RECORD_CHAT_PREFIX = "meeting_record_chat:"   # + the AI's name
FINISH_PREFIX = "meeting_finish:"
NOT_NOW_ACTION = "meeting_not_now"
NOTICE_ACTION = "meeting_notice"          # "Paste notice" on the pill, "Tell them" on the meeting bar
CHECK_ACTION = "meeting_check"            # "Check" on the offer before a calendar meeting

OFFER_KIND = "meeting_call_offer"
CHAT_OFFER_KIND = "meeting_chat_offer"
CHECK_OFFER_KIND = "meeting_check_offer"
CHECK_OFFER_SECONDS = 60
REMINDER_KIND = "meeting_reminder"
FINISH_KIND = "meeting_finish_offer"
NOTICE_OFFER_KIND = "meeting_notice_offer"
NOTICE_DONE_KIND = "meeting_notice_done"

OFFER_SECONDS = 20
FINISH_SECONDS = 60
REMINDER_SECONDS = 60
NOTICE_SECONDS = 20
NOTICE_DONE_SECONDS = 10
NOTICE_WITHIN_S = 600                     # "Tell them?" is offered only this early in a meeting
NOTICE_SETTING = "notice_reminder"        # the meetings engine's setting (src/meetings/store.py)
NOTICE_HEADING = "Tell them you're recording?"

CHAT_ENDED_HEADING = "Chat ended. Finish?"
FINISH_HEADINGS = {
    _cw.CALL_ENDED: "Call ended. Finish the meeting?",
    _cw.QUIET: "Quiet for 15 minutes. Finish?",
    _cw.SLEPT: "You were away. Finish the meeting?",
}


def detection_on(settings) -> bool:
    return not isinstance(settings, dict) or settings.get(DETECT_SETTING) is not False


def calendar_on(settings) -> bool:
    return isinstance(settings, dict) and settings.get(CALENDAR_SETTING) is True


# ── settings (app.py get_settings / save_settings) ──────────────────────────

SETTING_UNKNOWN = "That setting can only be on or off."


def settings_view(stored) -> dict:
    """What the Settings page shows."""
    return {DETECT_SETTING: detection_on(stored), CALENDAR_SETTING: calendar_on(stored),
            "meeting_calendar_available": _cal.for_this_computer().available}


def settings_problem(settings) -> Optional[str]:
    for key in (DETECT_SETTING, CALENDAR_SETTING):
        if isinstance(settings, dict) and key in settings and not isinstance(settings[key], bool):
            return SETTING_UNKNOWN
    return None


def apply_settings(stored: dict, settings: dict) -> list:
    """Copy the two switches into the stored settings; the log lines to add."""
    notes = []
    if DETECT_SETTING in settings:
        stored[DETECT_SETTING] = bool(settings[DETECT_SETTING])
        notes.append(f"Notice calls: {'on' if stored[DETECT_SETTING] else 'off'}")
    if CALENDAR_SETTING in settings:
        stored[CALENDAR_SETTING] = bool(settings[CALENDAR_SETTING])
        notes.append(f"Use my calendar: {'on' if stored[CALENDAR_SETTING] else 'off'}")
    return notes


# ── the messages ────────────────────────────────────────────────────────────

def record_offer(app: str) -> tuple:
    heading = f"Record this {app} call?" if app else "Record this call?"
    return heading, "Waffler can take notes of it.", [
        {"label": "Record", "action": RECORD_ACTION, "kind": "primary"},
        {"label": "Not now", "action": NOT_NOW_ACTION, "kind": "secondary"}]


def record_chat_offer(app: str) -> tuple:
    """A voice chat with an AI app: "Record this chat with Claude?"."""
    return f"Record this chat with {app}?", "Waffler can write it up for your AI.", [
        {"label": "Record", "action": RECORD_CHAT_PREFIX + app, "kind": "primary"},
        {"label": "Not now", "action": NOT_NOW_ACTION, "kind": "secondary"}]


def finish_offer(reason: str, note_id: str, chat: bool = False) -> tuple:
    heading = CHAT_ENDED_HEADING if chat and reason == _cw.CALL_ENDED else FINISH_HEADINGS[reason]
    return heading, "Waffler will write the notes.", [
        {"label": "Finish", "action": FINISH_PREFIX + str(note_id), "kind": "primary"},
        {"label": "Not now", "action": NOT_NOW_ACTION, "kind": "secondary"}]


def reminder(event, brief: str = "") -> tuple:
    """`brief`: one line from past meetings with the same people (briefs.py)."""
    body = event.title or "A meeting with others starts soon."
    if brief:
        body = body.rstrip(".") + ". " + brief
    return "Meeting in a minute", body, [
        {"label": "Record", "action": RECORD_ACTION, "kind": "primary"},
        {"label": "Not now", "action": NOT_NOW_ACTION, "kind": "secondary"}]


def notice_offer() -> tuple:
    """Let them know: the offer when a meeting of a call starts."""
    return NOTICE_HEADING, ("Click in the call's chat, then press Paste notice. Waffler pastes a short note "
                            "saying you're recording, and never sends it."), [
        {"label": "Paste notice", "action": NOTICE_ACTION, "kind": "primary"},
        {"label": "Not now", "action": NOT_NOW_ACTION, "kind": "secondary"}]


def check_offer(heading: str) -> tuple:
    """Check before a meeting: the offer a few minutes before one."""
    return heading, ("About twenty seconds, to see that Waffler hears you and the call. "
                     "Turn this off in Settings, Meetings."), [
        {"label": "Check", "action": CHECK_ACTION, "kind": "primary"},
        {"label": "Not now", "action": NOT_NOW_ACTION, "kind": "secondary"}]


def _preflight_copies():
    """src/preflight.py, as each way the app imports it has loaded it (the
    window opener and the running check live in the copy app.py loaded).
    Imported here only if no copy is loaded yet."""
    import sys as _sys
    loaded = [m for m in (_sys.modules.get("preflight"), _sys.modules.get("src.preflight")) if m is not None]
    if loaded:
        return loaded
    try:
        import preflight as _pf
    except ImportError:
        from src import preflight as _pf
    return [_pf]


class MeetingAssist:
    def __init__(self, controller, read_settings: Callable[[], dict],
                 show: Callable[..., None], hide: Callable[[], None] = lambda: None,
                 log: Callable[[str], None] = lambda msg: None, holders=None, own_pids=None,
                 players=None,
                 calendar=None, clock: Callable[[], float] = time.time,
                 run_later: Optional[Callable[[Callable], None]] = None):
        self._ctl = controller
        self._settings = read_settings
        self._show = show
        self._hide = hide
        self._log = log
        self._holders = holders or _mic.holders
        self._players = players or _mic.players
        self._chat_offered: Optional[str] = None     # the AI named in the last chat offer
        self._chat_note: Optional[str] = None        # the meeting being recorded as an AI chat
        self._clock = clock
        self._calendar = calendar
        self._run_later = run_later or (lambda fn: threading.Thread(target=fn, daemon=True,
                                                                    name="MeetingAssist").start())
        self.watch = _cw.CallWatch(clock=clock, own_pids=own_pids if own_pids is not None else _mic.own_pids())
        self._own_pids = set(own_pids if own_pids is not None else _mic.own_pids())
        self._note_id: Optional[str] = None
        self._note_since = 0.0                   # when this meeting was first seen recording
        self._notice_offered: Optional[str] = None   # the meeting "Tell them?" was offered for
        self._shown_kind: Optional[str] = None   # the last pill shown: what "Not now" answers
        self._next_calendar = 0.0
        self._reminded: set = set()
        self._check_offered: set = set()          # calendar meetings a check was offered for
        self._asked_access = False
        self._last_holders: Optional[str] = None   # the last "microphone now held by" line
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    # ── the calendar ────────────────────────────────────────────────────────
    def calendar(self):
        if self._calendar is None:
            self._calendar = _cal.for_this_computer()
        return self._calendar

    def _calendar_tick(self, now: float, recording: bool) -> None:
        if now < self._next_calendar:
            return
        self._next_calendar = now + CALENDAR_EVERY_S
        cal = self.calendar()
        status = cal.status()
        if status == _cal.NOT_ASKED and not self._asked_access:
            # The switch was just turned on: the system's own prompt, once a run.
            self._asked_access = True
            self._run_later(lambda: self._log(f"[calendar] access: {cal.request_access()}"))
            return
        if status != _cal.READY or recording:
            return
        for event in _cal.due_reminders(cal.events(now, now + 2 * _cal.REMIND_LEAD_S), now, self._reminded):
            self._reminded.add(event.key)
            heading, body, buttons = reminder(event, self._brief_line(event))
            self._show(REMINDER_KIND, heading, body, buttons, REMINDER_SECONDS)
            self._shown_kind = REMINDER_KIND
            self._log("[calendar] reminder shown")
            return
        self._offer_check(cal, now)

    def _offer_check(self, cal, now: float) -> None:
        """Check before a meeting: offered once for a calendar meeting with
        others, about five minutes before it, when the person switched the
        offer on. Not when a check passed a little while ago. Never raises."""
        try:
            pf = _preflight_copies()[0]
            if not pf.offer_on(self._settings() or {}):
                return
            event = pf.offer_due(cal.events(now, now + pf.OFFER_EARLIEST_S + 60), now, self._check_offered)
            if event is None:
                return
            self._check_offered.add(event.key)
            if pf.checked_recently(pf.Deps()):
                self._log("[check] not offered: a check passed a little while ago")
                return
            heading, body, buttons = check_offer(pf.offer_heading(event))
            self._show(CHECK_OFFER_KIND, heading, body, buttons, CHECK_OFFER_SECONDS)
            self._shown_kind = CHECK_OFFER_KIND
            self._log("[check] offered before a calendar meeting")
        except Exception as e:  # noqa: BLE001
            self._log(f"[check] offer not made: {type(e).__name__}")

    def _brief_line(self, event) -> str:
        """Never raises: the reminder goes without a brief."""
        try:
            try:
                from src.meetings import briefs as _briefs
            except ImportError:
                from meetings import briefs as _briefs
            return _briefs.line(_briefs.brief(self._ctl._svc().store, event.attendees))
        except Exception:  # noqa: BLE001
            return ""

    def _started(self, note_id: str, settings: dict) -> None:
        """A meeting began: its title and people from the calendar event, if any."""
        if not calendar_on(settings):
            return
        cal = self.calendar()
        if cal.status() != _cal.READY:
            return
        now = self._clock()
        event = _cal.current_event(cal.events(now - 3600, now + 3600), now)
        if event is None:
            return
        try:
            store = self._ctl._svc().store
            try:
                from src.meetings import people as _people
            except ImportError:
                from meetings import people as _people
            note = store.get_note(note_id)
            if note and not note["title"] and not note["title_locked"] and event.title:
                store.update_note(note_id, title=event.title, title_locked=1)
            _people.set_people(store, note_id, event.attendees, "calendar")
            _people.link_event(store, note_id, event.id, event.start)
            self._log(f"[calendar] meeting linked to an event ({len(event.attendees)} people)")
        except Exception as e:  # noqa: BLE001
            self._log(f"[calendar] meeting not linked: {type(e).__name__}")

    # ── one tick ────────────────────────────────────────────────────────────
    def _heard(self) -> bool:
        try:
            levels = (self._ctl._service.state() or {}).get("levels") or {}
            return max([float(v) for v in levels.values()] or [0.0]) >= HEARD_LEVEL
        except Exception:  # noqa: BLE001
            return False

    def _engine_settings(self) -> dict:
        try:
            return dict(self._ctl._service.store.settings())
        except Exception:  # noqa: BLE001
            return {}

    def _call_going_on(self, holders) -> bool:
        """Is a call app (or a browser) holding the microphone, as
        src/call_watch.py tells them apart? Not Waffler, not a dictation app."""
        try:
            return any(_cw.classify(h, self._own_pids)[0] == _cw.CALL for h in holders or [])
        except Exception:  # noqa: BLE001
            return False

    def _offer_notice(self, note_id: str, holders) -> None:
        """Let them know: offered once a meeting, early on, during a call,
        unless the person turned the reminder off."""
        if self._notice_offered == note_id or self._clock() - self._note_since > NOTICE_WITHIN_S:
            return
        if not self._call_going_on(holders):
            return
        if self._engine_settings().get(NOTICE_SETTING, True) is False:
            self._notice_offered = note_id
            return
        self._notice_offered = note_id
        heading, body, buttons = notice_offer()
        self._show(NOTICE_OFFER_KIND, heading, body, buttons, NOTICE_SECONDS)
        self._shown_kind = NOTICE_OFFER_KIND
        self._log("[meetings] offered to tell the others on the call")

    def _say_who_holds(self, holders, detect: bool) -> None:
        """A hidden log line each time the programs holding the microphone
        change: what the watcher saw and what it made of each (a call app, a
        browser, a dictation tool, Waffler, something else). Program names
        only, never a path, a title or anything heard. Never raises."""
        try:
            seen = []
            for h in holders or []:
                kind, label = _cw.classify(h, self._own_pids)
                name = (h.display or h.name or h.bundle_id or "?").replace("\\", "/").split("/")[-1][:40]
                if kind == _cw.CALL:
                    kind = "call app " + label if label else "browser"
                elif kind == _cw.AI:
                    kind = "AI app " + label
                seen.append(f"{name} ({kind}{', pid' if h.pid else ', privacy record'})")
            line = ", ".join(sorted(set(seen))) or "nobody"
            if line != self._last_holders:
                self._last_holders = line
                self._log(f"[meetings] microphone now held by: {line}"
                          f"{'' if detect else ' (Notice calls is off)'}")
        except Exception as e:  # noqa: BLE001
            self._log(f"[meetings] could not describe the microphone's users: {type(e).__name__}")

    def _playing(self, holders):
        """The programs playing sound, read only when an app that is neither
        a known call app, an AI app, nor anything to leave alone holds the
        microphone (it might be a voice chat). None when not read."""
        try:
            if not any(_cw.classify(h, self._own_pids)[0] == _cw.OTHER for h in holders or []):
                return None
            return list(self._players() or [])
        except Exception:  # noqa: BLE001
            return None

    def tick(self) -> None:
        settings = self._settings() or {}
        detect = detection_on(settings)
        state = self._ctl.state()
        recording, note_id = bool(state.get("recording")), state.get("note_id")
        if recording and note_id and note_id != self._note_id:
            self._started(note_id, settings)
            self._note_since = self._clock()
        self._note_id = note_id if recording else None
        holders = self._holders() if (detect or recording) else []
        self._say_who_holds(holders, detect)
        if recording and note_id:
            self._offer_notice(note_id, holders)
        playing = self._playing(holders) if detect else None
        events = self.watch.tick(holders, recording=recording, note_id=note_id, enabled=detect,
                                 heard=recording and self._heard(), playing=playing)
        for event in events:
            if event.kind == _cw.OFFER_RECORD and event.chat:
                heading, body, buttons = record_chat_offer(event.app)
                self._chat_offered = event.app
                self._show(CHAT_OFFER_KIND, heading, body, buttons, OFFER_SECONDS)
                self._shown_kind = OFFER_KIND
                self._log("[meetings] a voice chat with an AI app: offered to record it")
            elif event.kind == _cw.OFFER_RECORD:
                heading, body, buttons = record_offer(event.app)
                self._show(OFFER_KIND, heading, body, buttons, OFFER_SECONDS)
                self._shown_kind = OFFER_KIND
                self._log("[meetings] a call started: offered to record it")
            elif event.kind == _cw.OFFER_FINISH and detect:
                heading, body, buttons = finish_offer(event.reason, event.note_id,
                                                      chat=event.note_id == self._chat_note)
                self._show(FINISH_KIND, heading, body, buttons, FINISH_SECONDS)
                self._shown_kind = FINISH_KIND
                self._log(f"[meetings] offered to finish ({event.reason})")
        if calendar_on(settings):
            self._calendar_tick(self._clock(), recording)

    # ── the pill's buttons (app.py _on_toast_action) ────────────────────────
    @staticmethod
    def owns(action) -> bool:
        a = str(action or "")
        return a in (RECORD_ACTION, NOT_NOW_ACTION, NOTICE_ACTION, CHECK_ACTION) or a.startswith(FINISH_PREFIX) \
            or a.startswith(RECORD_CHAT_PREFIX)

    def on_action(self, action: str) -> None:
        self._hide()
        if action == NOT_NOW_ACTION and self._shown_kind == OFFER_KIND:
            self.watch.dismissed()                 # a browser's offer: not again for a while
        self._shown_kind = None
        if action == RECORD_ACTION:
            self._run_later(self._record)
        elif action.startswith(RECORD_CHAT_PREFIX):
            # Only the AI this offer named (the action comes back from the pill).
            app = action[len(RECORD_CHAT_PREFIX):]
            if app and app == self._chat_offered:
                self._run_later(lambda: self._record(chat=app))
        elif action.startswith(FINISH_PREFIX):
            note_id = action[len(FINISH_PREFIX):]
            self._run_later(lambda: self._finish(note_id))
        elif action == NOTICE_ACTION:
            self._run_later(self.let_them_know)
        elif action == CHECK_ACTION:
            self._run_later(self._open_check)

    def _open_check(self) -> None:
        """ "Check" on the offer: Waffler's window comes up on the check."""
        for pf in _preflight_copies():
            try:
                if pf.request_open("offer"):
                    return
            except Exception:  # noqa: BLE001
                continue
        self._log("[check] the window could not be brought up for the check")

    def let_them_know(self) -> dict:
        """The person clicked "Paste notice" (the pill) or "Tell them" (the
        meeting bar): the note goes where their cursor is, when that is safe,
        or onto the clipboard (src/meeting_notice.py); the pill says which.
        The words are never logged."""
        try:
            words = _notice.text(self._engine_settings())
            result = _notice.let_them_know(words)
        except Exception as e:  # noqa: BLE001
            self._log(f"[meetings] notice not given: {type(e).__name__}")
            result = {"done": _notice.FAILED, "why": "error"}
        heading, body = _notice.said(result)
        self._show(NOTICE_DONE_KIND, heading, body, [], NOTICE_DONE_SECONDS)
        self._log(f"[meetings] notice {result.get('done')}{' (' + result['why'] + ')' if result.get('why') else ''}")
        return result

    def _record(self, chat: Optional[str] = None) -> None:
        if self._ctl.state().get("recording"):
            return
        result = self._ctl.start(ai_app=chat) if chat else self._ctl.start()
        if chat and result.get("ok"):
            self._chat_note = result.get("note_id") or self._ctl.state().get("note_id")
        self._log(f"[meetings] recording {'a voice chat ' if chat else ''}from the offer: "
                  f"{'started' if result.get('ok') else 'not started'}")

    def _finish(self, note_id: str) -> None:
        state = self._ctl.state()
        if not state.get("recording") or state.get("note_id") != note_id:
            self._log("[meetings] finish offer was for a meeting no longer recording: ignored")
            return
        self._ctl.stop()

    # ── the thread ──────────────────────────────────────────────────────────
    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        import sys as _sys
        self._log(f"[meetings] notice calls: watching the microphone ({_sys.platform})")
        self._thread = threading.Thread(target=self._loop, daemon=True, name="MeetingAssist")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        failures = 0
        while not self._stop.wait(TICK_S):
            try:
                self.tick()
                failures = 0
            except Exception as e:  # noqa: BLE001 — never takes the app down
                failures += 1
                if failures in (1, 10, 100):
                    self._log(f"[meetings] notice-calls tick failed: {type(e).__name__}")


# ── the app's one (app.py) ──────────────────────────────────────────────────

_assist: Optional[MeetingAssist] = None


def attach(controller, pipeline, read_settings, log=lambda msg: None, start: bool = True) -> MeetingAssist:
    """Made once, when the dictation pipeline is: the offers are its pills,
    asked of its notifier first (src/notifier.py) like every other message."""
    global _assist
    if _assist is not None:
        return _assist

    def show(kind, heading, body, buttons, seconds):
        if not pipeline._toast_allowed(kind):
            return
        # Nothing was recorded: the pill goes on the screen the cursor is on.
        pipeline._show_toast_safe("info", heading, body, buttons=buttons, timeout=seconds, reposition=True)

    def hide():
        try:
            pipeline.overlay.hide_toast()
        except Exception:  # noqa: BLE001
            pass

    controller.on_deaf_mic = lambda: show(
        "meeting_deaf_mic", "Waffler can't hear your microphone",
        "This meeting is recording without your voice. Check you're not muted and the right microphone is chosen.",
        None, 20)
    controller.on_no_voice = lambda note: show(
        "meeting_no_voice", "Only the others were heard",
        "Your voice isn't in that meeting. If you spoke, check your microphone before the next one.", None, 20)
    controller.on_no_words = lambda note: show(
        "meeting_no_words", "No words in that recording",
        "Check your microphone. Any audio is kept in Meetings.", None, 20)
    _assist = MeetingAssist(controller, read_settings, show, hide, log)
    if start:
        _assist.start()
    return _assist


def handles(action) -> bool:
    """Is this pill button one of ours? (app.py _on_toast_action)"""
    return _assist is not None and MeetingAssist.owns(action)


def answer(action: str) -> None:
    if _assist is not None:
        _assist.on_action(str(action))
