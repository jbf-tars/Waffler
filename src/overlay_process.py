#!/usr/bin/env python3
"""
Waffler Overlay Process — macOS (PyObjC)

Runs as a subprocess — owns its own PyObjC mainloop.
Receives JSON commands from stdin; emits JSON events on stdout.

Commands:  {"type": "show"}
           {"type": "hide"}
           {"type": "level", "value": 0.0-1.0}
           {"type": "working", "elapsed_seconds": 3.0}
                 after release: the pill stays, cells ripple, the elapsed
                 time shows and one X cancels
           {"type": "working_end", "result": "done"|"quiet"}
                 "done" shows a short tick, then hides; "quiet" just hides.
                 A Working pill that is up becomes "Done" in place, or goes;
                 any other message is left alone.
           {"type": "show_toast", "style": "cancel"|"error"|"warn"|"info",
            "pill": {"kind", "text", "button", "close", "click", "seconds",
                     "description"},
            "reposition": true}                              (optional)
                 every message is one small pill (src/pill.py): the waffle
                 mark, a tick, three dots or a red dot, one line, at most one
                 button and a cross. The app sends the pill ready made; the
                 style still travels so hide_toast can withdraw by it.
                 reposition puts the pill on the cursor's screen, for a
                 message with no recording (and so no dictation pill) behind
                 it. A command with the old card's fields instead
                 ("heading", "body",
                 "buttons": [{"label", "action", "kind"}, ...], "timeout")
                 becomes its pill here, by the same table.
           {"type": "hide_toast", "style": "info"}   (style optional: only
                 a pill raised with that style is taken down)
           {"type": "pill_config", "idle": bool, "positions": {key: {cx, y}}}
                 the idle pill on or off, and where the pill was dropped on
                 each screen (src/idle_pill.py). Never sent while both are at
                 their default, so without it this process is as it was.
           {"type": "pill_menu", "items": [{action, label, enabled}, ...]}
                 the idle pill's menu, in answer to "pill_hover"
           {"type": "meeting", "on": bool, "elapsed": seconds, "done": bool,
            "hear": {"mic", "system", "states"}}                  (hear optional)
                 the meeting bar: a dark capsule at the top of the screen
                 with the red waffle record mark, the time, a meter for each
                 side (hear), Tell them and Finish, shown for as long as a
                 meeting records. The app sends it a few times a second; "on": false
                 hides it. A click on Finish sends the event meeting_finish,
                 one on Tell them meeting_notice.
           {"type": "quit"}

Events:    {"event": "meeting_notice"}             Tell them, on the meeting bar
           {"event": "cancel_request"}
           {"event": "stop"}
           {"event": "ready"}
           {"event": "toast_action", "action": "confirm"|"dismiss"|"select_mic"|...}
           {"event": "pill_hover"}                     the idle pill wants its menu
           {"event": "pill_action", "action": "paste_last"|"copy_last"|...}
           {"event": "pill_moved", "screen": key, "cx": x, "y": y}

Kept in step with overlay_process_windows.py: same commands, same looks.
The idle pill and its menu are Mac only for now; the Windows overlay ignores
pill_config and pill_menu, and the app never sends them there.
"""

import sys
import json
import threading
import math
import time
import random
import queue

# ── PyObjC ────────────────────────────────────────────────────────────
import objc
import AppKit
from AppKit import (
    NSApplication,
    NSWindow,
    NSPanel,
    NSView,
    NSColor,
    NSBezierPath,
    NSEvent,
    NSScreen,
    NSWorkspace,
    NSFloatingWindowLevel,
    NSStatusWindowLevel,
    NSBackingStoreBuffered,
    NSWindowCollectionBehaviorCanJoinAllSpaces,
    NSWindowCollectionBehaviorStationary,
    NSWindowCollectionBehaviorFullScreenAuxiliary,
    NSWindowCollectionBehaviorIgnoresCycle,
    NSRoundLineCapStyle,
    NSFont,
    NSAttributedString,
    NSForegroundColorAttributeName,
    NSFontAttributeName,
    NSMutableParagraphStyle,
    NSCenterTextAlignment,
    NSParagraphStyleAttributeName,
)
from Foundation import (
    NSObject, NSTimer, NSRunLoop, NSDefaultRunLoopMode, NSRunLoopCommonModes,
    NSMakePoint, NSMakeRect, NSDate,
)

try:
    from quit_flow import overlay_terminate_decision, OVERLAY_FORWARD_PATIENCE_S
    import idle_pill as _ip
    import pill as _pl
except ImportError:  # imported as src.overlay_process
    from src.quit_flow import overlay_terminate_decision, OVERLAY_FORWARD_PATIENCE_S
    from src import idle_pill as _ip
    from src import pill as _pl


# Bundle of collection-behavior flags that make a window appear on every
# Space (including other apps' full-screen Spaces).
#
# v3.14.68 — dropped NSWindowCollectionBehaviorStationary. Stationary means
# "stays put when the user switches Spaces" — semantically aimed at desktop-
# pinned widgets (Dashboard-style), not cross-Space follow-the-user pills.
# Setting it alongside CanJoinAllSpaces can confuse the WindowServer's
# per-Space book-keeping and gains nothing — CanJoinAllSpaces already gives
# us the "show on every Space" behaviour. Multiple shipping overlay apps
# (Hammerspoon canvas, Maccy, Raycast-likes) use CanJoinAllSpaces +
# FullScreenAuxiliary WITHOUT Stationary.
_OVERLAY_COLLECTION_BEHAVIOR = (
    NSWindowCollectionBehaviorCanJoinAllSpaces
    | NSWindowCollectionBehaviorFullScreenAuxiliary
    | NSWindowCollectionBehaviorIgnoresCycle
)

# ── v3.14.68 diagnostic instrumentation ─────────────────────────────────────
# This file emits structured single-line "[overlay-dbg] event=… key=val …"
# records to stderr so the parent process (src/overlay.py) captures them into
# ~/.waffler-hosted/app.log. Lets us trace the full show pipeline end-to-end
# when the overlay fails to appear on a full-screen Space — grep app.log for
# `[overlay-dbg]` to see the timeline. The `gen` field is a per-show counter
# threaded from the parent (`show()` in overlay.py increments and sends it in
# the JSON command) so a specific show's end-to-end trail can be isolated.
_show_gen = 0  # last gen seen from a "show" command

# Commands the stdin reader passes on without a debug line. "level" drives the
# bars about 30 times a second while recording: logging each one made these
# lines over 80% of app.log, which is cut at 5 MB, so it kept about a week.
# Everything that shows, hides or moves the pill, and every toast, is still
# logged; so is "working", once a second while a dictation is processed.
_UNLOGGED_COMMANDS = frozenset({"level"})


def _dbg(event: str, **fields) -> None:
    """Emit a one-line structured debug record to stderr."""
    try:
        import time as _t
        parts = [f"event={event}", f"t={_t.time():.3f}"]
        for k, v in fields.items():
            parts.append(f"{k}={v}")
        print(f"[overlay-dbg] {' '.join(parts)}", file=sys.stderr, flush=True)
    except Exception:
        pass


def _window_state_fields():
    """Snapshot the WindowServer's view of the overlay window.

    Used by _dbg(...) calls so we can correlate what we *think* we did
    (orderFrontRegardless etc.) with what macOS actually believes.
    """
    if _g_window is None:
        return {"window": "None"}
    try:
        return {
            "visible": _g_window.isVisible(),
            "onActiveSpace": _g_window.isOnActiveSpace(),
            "occlusion": int(_g_window.occlusionState()),
            "level": int(_g_window.level()),
            "cb": hex(int(_g_window.collectionBehavior())),
        }
    except Exception as e:
        return {"state_err": str(e)[:60]}


def _refresh_overlay_space_membership():
    """Re-assert Space-membership flags WITHOUT bringing the window to front.

    Used by the low-frequency heartbeat. Re-setting the collection behavior
    is cheap and invisible — it just tells WindowServer "this window still
    belongs on every Space". Crucially it does NOT call orderFrontRegardless,
    because forcing the window to the front repeatedly (the old 250ms
    heartbeat did) makes the pill visibly flicker / pop during a Space swipe.
    With CanJoinAllSpaces set, the window reappears on the new Space on its
    own — no orderFront needed for the steady-state case.
    """
    if _g_window is None or not _visible:
        return
    try:
        _g_window.setCollectionBehavior_(_OVERLAY_COLLECTION_BEHAVIOR)
        _g_window.setLevel_(NSStatusWindowLevel)
    except Exception as e:
        _dbg("refresh.error", err=str(e)[:80])


def _reassert_overlay_window():
    """Full re-assert: Space-membership flags AND bring-to-front.

    Used only for DISCRETE events where a one-shot bring-to-front is wanted
    and won't be seen as flicker:
      1. show() handler (hotkey press — pill is appearing anyway)
      2. NSWorkspace activeSpaceDidChangeNotification (a single swipe event)

    NOT used by the heartbeat — see _refresh_overlay_space_membership.
    """
    if _g_window is None or not _visible:
        _dbg("reassert.skip", reason="no_window" if _g_window is None else "not_visible",
             gen=_show_gen)
        return
    try:
        _g_window.setCollectionBehavior_(_OVERLAY_COLLECTION_BEHAVIOR)
        _g_window.setLevel_(NSStatusWindowLevel)
        _g_window.orderFrontRegardless()
        _dbg("reassert.done", gen=_show_gen, **_window_state_fields())
    except Exception as e:
        _dbg("reassert.error", gen=_show_gen, err=str(e)[:80])


def _schedule_show_retry(attempt: int) -> None:
    """Schedule a deferred verification + retry for a recent show.

    Bug being fixed (v3.14.68): if a show command lands while macOS is mid
    Space-transition, the orderFrontRegardless can place the window into the
    OLD Space and `isOnActiveSpace()` returns False afterwards — but the old
    heartbeat assumed steady-state ("if visible, just refresh flags, never
    re-orderFront"), so the window stayed orphaned until the *next* Space
    change. We now defer a check 150ms / 300ms / 600ms after a show and, if
    the window is not on the active Space, re-assert. Up to 3 attempts; gives
    up after that (~1s total) to avoid a busy-loop on a stuck WindowServer.

    Runs the timer off-thread (threading.Timer) but the actual re-assert is
    enqueued via _cmd_queue so it executes on the main thread via animTick.
    """
    if attempt > 3:
        _dbg("retry.give_up", gen=_show_gen)
        return
    delay_s = 0.15 * (2 ** (attempt - 1))  # 0.15, 0.30, 0.60
    def _enqueue():
        try:
            _cmd_queue.put({"type": "_retry_show", "attempt": attempt, "gen": _show_gen})
        except Exception:
            pass
    t = threading.Timer(delay_s, _enqueue)
    t.daemon = True
    t.start()


def _compute_overlay_position(verbose: bool = False):
    """Pick the right screen + centred-above-dock position for the overlay.

    v3.14.53 fix — the previous implementation snapshotted NSScreen.mainScreen()
    once at startup and used `(sw - WIN_W) / 2.0` as x, which implicitly
    assumes the primary screen's frame.origin is (0, 0). On multi-monitor
    rigs where the primary is rearranged off-origin, where the dock lives
    on the left/right, or where an external display gets plugged in after
    launch, that calculation puts the waffle off-centre or off-screen
    entirely (matches the "appearing underneath the screen to the right"
    bug report).

    Strategy — pick the screen with the cursor (so the overlay follows the
    user across displays), then centre on the *visibleFrame* of that
    screen so dock-on-side and the M1+ notch are both handled correctly.

    Returns (x, y) in global Cocoa coords, suitable for setFrameOrigin_.
    Fallbacks: cursor's screen → mainScreen → first screen → (0, 0).
    """
    target = None
    chosen_via = "fallback-origin"

    # Cursor screen first — best UX, follows the user across displays.
    try:
        mouse_loc = NSEvent.mouseLocation()  # global coords
        for s in NSScreen.screens() or []:
            f = s.frame()
            if (f.origin.x <= mouse_loc.x < f.origin.x + f.size.width and
                    f.origin.y <= mouse_loc.y < f.origin.y + f.size.height):
                target = s
                chosen_via = "cursor"
                break
    except Exception:
        target = None

    # mainScreen — the screen with the menu bar / key window.
    if target is None:
        try:
            target = NSScreen.mainScreen()
            if target is not None:
                chosen_via = "mainScreen"
        except Exception:
            target = None

    # First screen — last resort before (0, 0).
    if target is None:
        try:
            screens = NSScreen.screens()
            if screens:
                target = screens[0]
                chosen_via = "screens[0]"
        except Exception:
            pass

    if target is None:
        if verbose:
            print("[overlay_mac] _compute_overlay_position: NO SCREEN FOUND, falling back to (0,0)",
                  file=sys.stderr, flush=True)
        return 0.0, 0.0

    vf = target.visibleFrame()
    gap = 16  # px above dock
    # X: centre on the *visible* frame so a dock-on-left/right doesn't
    # shove the waffle off-centre on the active screen.
    x = vf.origin.x + (vf.size.width - WIN_W) / 2.0
    # Y: just above the bottom of the visible frame. vf.origin.y is the
    # bottom of the visible area in *global* coords; the dock occupies
    # the strip between target.frame().origin.y and vf.origin.y.
    y = vf.origin.y + gap

    # S12: a spot the person dragged the pill to on this screen. Only when one
    # is saved; with none, the position above is used exactly as before.
    if _saved_positions:
        saved = _saved_origin_on(target, WIN_W, WIN_H)
        if saved is not None:
            x, y = saved
            chosen_via += "+saved"

    if verbose:
        sf = target.frame()
        print(
            f"[overlay_mac] _compute_overlay_position: via={chosen_via} "
            f"screen.frame=({sf.origin.x:.0f},{sf.origin.y:.0f},"
            f"{sf.size.width:.0f}x{sf.size.height:.0f}) "
            f"visibleFrame=({vf.origin.x:.0f},{vf.origin.y:.0f},"
            f"{vf.size.width:.0f}x{vf.size.height:.0f}) "
            f"→ waffle=({x:.0f},{y:.0f})",
            file=sys.stderr, flush=True,
        )
    return x, y


# The app asked this process to quit (its "quit" command, or its stdin
# closed). Until it has, a terminate request came from outside.
_parent_asked_quit = False
# When a quit from outside was last passed to the app (time.monotonic()).
_last_quit_forward = None
_app_delegate = None

# NSApplicationTerminateReply
_NS_TERMINATE_CANCEL = 0
_NS_TERMINATE_NOW = 1
_NS_TERMINATE_LATER = 2
# A quit from outside is waiting for this process's answer (NSTerminateLater).
_terminate_pending = False


class OverlayAppDelegate(NSObject):
    """Passes a quit from outside to the app instead of obeying it.

    This process is the app's own executable run with --overlay, so the system
    lists it as a second "Waffler" with the same bundle id, and
    ``tell application "Waffler" to quit`` (or the Dock's Quit) can reach it
    rather than the app. It used to exit, leaving the app running with no pill.
    Now it tells the app, which quits and takes the overlay with it. If the
    app does nothing about it for a while, a second request lets it go
    (src/quit_flow.py).

    The answer is "later" (NSTerminateLater), not "no": the Apple Event waits,
    and this process says yes once the app has told it to quit (its quit
    command, or its stdin closing as the app exits), so the script that asked
    hears that the quit worked. It said "no" at once before, which AppleScript
    reports as "User canceled (-128)" although both processes then quit. If
    the app has not told it within OVERLAY_FORWARD_PATIENCE_S, the answer is
    "no" after all and it stays up, as it always did.
    """

    def applicationShouldTerminate_(self, _app):  # noqa: N802 - Cocoa selector form
        global _last_quit_forward, _terminate_pending
        now = time.monotonic()
        decision = overlay_terminate_decision(parent_asked=_parent_asked_quit,
                                              now=now, last_forward=_last_quit_forward)
        if decision == "terminate":
            return _NS_TERMINATE_NOW
        try:
            emit("quit_request")
        except Exception:
            return _NS_TERMINATE_NOW  # the app is gone: nothing to pass it to
        if _last_quit_forward is None:
            _last_quit_forward = now
        _dbg("quit.forwarded")
        _terminate_pending = True

        def _patience_over():
            try:
                _cmd_queue.put({"type": "_quit_patience"})
            except Exception:
                pass
        t = threading.Timer(OVERLAY_FORWARD_PATIENCE_S, _patience_over)
        t.daemon = True
        t.start()
        return _NS_TERMINATE_LATER


class SpaceChangeObserver(NSObject):
    """NSObject subclass that receives NSWorkspaceActiveSpaceDidChangeNotification.

    macOS posts this every time the user swipes between Spaces (whether
    a full-screen Space or a Mission Control desktop). Reacting to it
    immediately — instead of waiting up to 250 ms for the heartbeat
    re-assert to catch the next tick — eliminates the "swiped to the
    3rd Space and the pill isn't there" race.
    """

    def spaceDidChange_(self, notification):  # noqa: N802 — Cocoa selector form
        # v3.14.68 — route through _cmd_queue so the re-assert runs on the
        # MAIN thread via animTick. NSWorkspace observers registered with
        # addObserver_selector_name_object_:(no operation queue) execute on
        # whichever thread the WindowServer client happens to be running —
        # historically often the main thread, but not guaranteed during the
        # Space animation. PyObjC + AppKit calls (setCollectionBehavior_,
        # orderFrontRegardless) from a non-main thread can silently no-op.
        # Pushing onto the queue is thread-safe; the dispatcher in animTick
        # is on main; latency is ≤50ms which is fine for a Space-change
        # response.
        _dbg("space.changed",
             thread=threading.current_thread().name,
             is_main=(threading.current_thread() is threading.main_thread()))
        try:
            _cmd_queue.put({"type": "_space_changed"})
        except Exception:
            pass

NSWindowStyleMaskBorderless = 0


# ── Custom Window Class ───────────────────────────────────────────────

class ClickableWindow(NSWindow):
    """Window that accepts mouse clicks even when not key. Only used if the
    panel below cannot be made (see _new_overlay_window)."""
    def canBecomeKeyWindow(self):
        return True
    def canBecomeMainWindow(self):
        return False


class OverlayPanel(NSPanel):
    """The pill's and the toasts' window: it takes clicks without taking the
    focus.

    A click on an ordinary NSWindow makes its app the active one. So clicking
    the pill's ■, or a toast's "Keep waiting" / "Paste as is", made this
    overlay process the frontmost app, and the Cmd+V the pipeline posts next
    went to the overlay instead of the app the user was typing in (the words
    stayed on the clipboard and in the Journal while the pill showed its
    tick). A non-activating panel that never becomes key is what floating
    palettes use: the click reaches the view (acceptsFirstMouse_) and the
    user's app keeps the keyboard."""
    def canBecomeKeyWindow(self):
        return False
    def canBecomeMainWindow(self):
        return False


# NSWindowStyleMaskNonactivatingPanel (1 << 7). It only takes effect when
# the panel is created with it, not when set later.
_NONACTIVATING_PANEL = getattr(AppKit, "NSWindowStyleMaskNonactivatingPanel", 1 << 7)


def _new_overlay_window(rect):
    """A borderless window for the pill or a toast that never takes the
    focus. Falls back to the old ClickableWindow if the panel cannot be
    made, so the overlay still shows."""
    try:
        win = OverlayPanel.alloc().initWithContentRect_styleMask_backing_defer_(
            rect, NSWindowStyleMaskBorderless | _NONACTIVATING_PANEL,
            NSBackingStoreBuffered, False)
        # A panel hides whenever its app deactivates, by default. This app
        # never activates now, but the pill must never vanish if it does.
        win.setHidesOnDeactivate_(False)
        win.setBecomesKeyOnlyIfNeeded_(True)
        return win
    except Exception as e:
        print(f"[overlay_mac] non-activating panel failed ({e}); using a window",
              file=sys.stderr, flush=True)
        return ClickableWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            rect, NSWindowStyleMaskBorderless, NSBackingStoreBuffered, False)


# ── Constants ──────────────────────────────────────────────────────────

# Waffle palette — warm, realistic waffle tones (EXACT Windows colors)
WAFFLE_BODY  = '#D4A843'   # Golden body / ridges (catches light)
WAFFLE_RIM   = '#B08530'   # Outer crust border
CELL_BG      = '#C49838'   # Cell pocket base (slightly darker than ridges)
CELL_HILITE  = '#E8C86C'   # Top/left edge highlight inside pocket (light catching rim)
CELL_SHADOW  = '#9A7825'   # Bottom/right edge shadow (depth)
SYRUP_COLOR  = '#5C2E0E'   # Dark amber maple syrup
SYRUP_LIGHT  = '#7A3F14'   # Lighter syrup for partial fill
SYRUP_SHEEN  = '#8B4518'   # Subtle syrup highlight

# Button colours
BTN_RING     = '#9A7825'   # Button outline ring (darker for contrast)
BTN_FILL     = '#2A1F0E'   # Dark filled background so icons pop
CANCEL_X_CLR = '#D94040'   # Cancel X colour
STOP_ICON    = '#ffffff'   # Stop square colour

# Waffle grid
GRID_ROWS   = 4
GRID_COLS   = 4
NUM_CELLS   = GRID_ROWS * GRID_COLS   # 16
CELL_SIZE   = 11           # Each pocket is 11x11 px
GRID_GAP    = 3            # Ridge width between cells
OUTER_RIM   = 5            # Outer crust rim
INNER_PAD   = 3            # Padding between rim and first cell
CORNER_R    = 10           # More rounded = more waffle-like

# Waffle dimensions (square grid area)
WAFFLE_W    = OUTER_RIM * 2 + INNER_PAD * 2 + GRID_COLS * CELL_SIZE + (GRID_COLS - 1) * GRID_GAP  # 69
WAFFLE_H    = WAFFLE_W

# Window dimensions (waffle + bigger buttons below)
BTN_R       = 10           # Bigger button radius
BTN_GAP     = 6            # Gap between waffle and buttons
WIN_W       = WAFFLE_W
WIN_H       = WAFFLE_H + BTN_GAP + BTN_R * 2 + 2  # 69 + 6 + 20 + 2 = 97

# Grid origin (top-left of first cell)
GRID_OX     = OUTER_RIM + INNER_PAD
GRID_OY     = OUTER_RIM + INNER_PAD

# Click zones — centred below waffle, spaced apart
BTN_ROW_Y     = WAFFLE_H + BTN_GAP + BTN_R    # Centre of button row
BTN_CANCEL_CX = WIN_W // 2 - 16               # Left button
BTN_CANCEL_CY = BTN_ROW_Y
BTN_STOP_CX   = WIN_W // 2 + 16               # Right button
BTN_STOP_CY   = BTN_ROW_Y
BTN_HIT_R2    = (BTN_R + 4) ** 2              # Squared hit radius

# While working (after release) the stop button has nothing to stop, so the
# X sits alone in the middle of the button row.
BTN_WORK_CX   = WIN_W // 2

# Badges drawn on the waffle: the elapsed time while working, a tick when done
BADGE_FILL    = '#1A1208'
BADGE_RING    = '#C8A256'
BADGE_TEXT    = '#F0E0C0'
DONE_TICK_S   = 0.9        # how long the tick shows before the pill goes

# The small pill every message is now (src/pill.py has its sizes, colours and
# rules; this file only draws it). It sits a small gap above the dictation
# pill's window and is as wide as its words.
TOAST_H     = _pl.HEIGHT   # 40
TOAST_PAD   = _pl.GAP      # between it and the dictation pill

# ── The tick, while nothing shows ──────────────────────────────────────
# One timer drives this process: every 50 ms animTick_ reads the commands
# the app sent and moves the level bars on. It ran at that rate all day, pill
# or no pill: on one Mac this process used 57 minutes of processor time in
# 5.9 days, and Waffler itself 16. While the recording pill is hidden, its
# bars are at rest, no command waits and the idle pill is off, each tick now
# puts the next one IDLE_TICK_S away (_slow_when_idle, a decorator: not a
# line of animTick_ changed). A command that arrives wakes the timer at once
# on the main thread (_WakingQueue), so it is read no later than before; the
# second is only how late a command could be if a wake were ever lost.
IDLE_TICK_S = 1.0
_tick_slowed = False     # the next tick is IDLE_TICK_S away: a command must wake it
_tick_timer = None       # the timer, as animTick_ was last handed it


def _nothing_to_animate(view) -> bool:
    """The recording pill is hidden with its bars at rest, and there is no
    idle pill (which is looked after on every tick)."""
    return (not _visible) and _idle_win is None and list(view._bars) == list(view._targets)


def _resume_tick():
    """Main thread: fire the timer now; it then runs every 50 ms again."""
    global _tick_slowed
    _tick_slowed = False
    timer = _tick_timer
    if timer is not None:
        timer.setFireDate_(NSDate.date())


def _wake_tick():
    """Any thread: ask the main thread to fire the timer now. Never raises."""
    try:
        view = _g_view
        if view is not None:
            view.performSelectorOnMainThread_withObject_waitUntilDone_(b"resumeTick:", None, False)
    except Exception:
        pass


class _WakingQueue(queue.Queue):
    """The command queue. A command put while the tick is slowed wakes it.
    The command is queued first and the flag read after: see _slow_when_idle
    for why none can be left waiting."""

    def put(self, item, block=True, timeout=None):
        queue.Queue.put(self, item, block, timeout)
        if _tick_slowed:
            _wake_tick()


def _slow_when_idle(tick):
    """Wrap animTick_: run it, then, with nothing to animate and no command
    waiting, put the next tick IDLE_TICK_S away. The flag goes up before the
    queue is looked at again, so a command put in between either sees the flag
    (and wakes the timer) or is seen by that look (and nothing is slowed). Any
    fault leaves the timer at its usual rate."""
    def animTick_(self, timer):
        global _tick_slowed, _tick_timer
        tick(self, timer)
        try:
            _tick_timer = timer
            if _nothing_to_animate(self):
                _tick_slowed = True
                if _cmd_queue.empty():
                    timer.setFireDate_(NSDate.dateWithTimeIntervalSinceNow_(IDLE_TICK_S))
                    return
            _tick_slowed = False
        except Exception:
            _tick_slowed = False
    return animTick_


# ── Global state ───────────────────────────────────────────────────────
_cmd_queue: queue.Queue = _WakingQueue()
_bars:    list = [0.0] * NUM_CELLS
_targets: list = [0.0] * NUM_CELLS
_visible: bool = False
_g_window       = None
_g_view         = None
_toast_win      = None
_toast_view     = None
_toast_style    = None
_toast_pill     = None     # the src/pill.py Pill that is up
_toast_gen      = 0        # goes up with every pill shown or hidden
_toast_auto_hide_timer = None
_toast_dots_timer = None   # moves a Working pill's three dots
_space_observer = None  # NSObject — strong ref so it isn't GC'd; see main()

# Progress text shown over the pill during the slow post-recording stages
# (transcribing, styling). Mirrors overlay_process_windows.py — kept in
# lockstep so both platforms show the same "Transcribing…/Styling…" status
# and the pill doesn't look frozen. Cleared when recording resumes (level)
# or the pill shows/hides. macOS draws immediate-mode in WaffleView.drawRect_,
# so this is just the string to render (or "" for none).
_progress_text: str = ""

# What the pill is showing: "recording" (VU cells, X and stop), "working"
# (after release: ripple, elapsed time, X) or "done" (the short tick).
_mode: str = "recording"
_work_elapsed: int = 0
_done_gen: int = 0           # bumps on every tick, so a stale timer is ignored

# Screen position (set during init, reused for toast positioning)
_waffle_x = 0.0
_waffle_y = 0.0

# ── The idle pill (S12, src/idle_pill.py) ──────────────────────────────
# Off and empty until a pill_config command says otherwise, which the app
# sends only when the setting is on or a position is saved. While they are,
# nothing below runs and the recording pill is placed as it always was.
_idle_enabled = False
_saved_positions: dict = {}  # {screen key: {"cx", "y"}}: where it was dropped
_idle_win = None             # its own non-activating panel, made when first on
_idle_view = None
_idle_shown = False
_idle_drag = None            # a drag in progress: where it started
_idle_ticks = 0
_menu_win = None             # the hover menu's panel while it is open
_menu_view = None
_hover = _ip.HoverMenu()


def elapsed_text(seconds) -> str:
    """The pill's elapsed time: 7s under a minute, then 1:05. Same as
    pipeline_watchdog.elapsed_label, which this process does not import."""
    s = max(0, int(seconds))
    return f"{s}s" if s < 60 else f"{s // 60}:{s % 60:02d}"


def working_targets(t: float) -> list:
    """Cell fill levels for the working look at time ``t``: a slow ripple
    running diagonally across the waffle, so the pill reads as busy, not
    listening. Same as overlay_process_windows.working_targets."""
    out = []
    for row in range(GRID_ROWS):
        for col in range(GRID_COLS):
            wave = 0.5 + 0.5 * math.sin(t * 3.2 - (row + col) * 0.9)
            out.append(0.18 + 0.62 * wave)
    return out


# ── IPC helpers ────────────────────────────────────────────────────────

def emit(event: str, **kwargs):
    """Send a JSON event to the parent process via stdout."""
    data = {"event": event, **kwargs}
    sys.stdout.write(json.dumps(data) + "\n")
    sys.stdout.flush()


# ── Color helpers ──────────────────────────────────────────────────────

def hex_to_ns_color(hex_str):
    """Convert hex color like '#D4A843' to NSColor."""
    hex_str = hex_str.lstrip('#')
    r = int(hex_str[0:2], 16) / 255.0
    g = int(hex_str[2:4], 16) / 255.0
    b = int(hex_str[4:6], 16) / 255.0
    return NSColor.colorWithCalibratedRed_green_blue_alpha_(r, g, b, 1.0)


# ── Custom NSView ──────────────────────────────────────────────────────

def _fill_rounded_rect(x, y, w, h, r, fill=None, outline=None, width=1):
    path = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(NSMakeRect(x, y, w, h), r, r)
    if fill:
        hex_to_ns_color(fill).set()
        path.fill()
    if outline:
        hex_to_ns_color(outline).set()
        path.setLineWidth_(width)
        path.stroke()


def _draw_waffle_body(bars):
    """The waffle: body, rim and its sixteen pockets, each filled with syrup
    to its level in ``bars``. Drawn at (0, 0), WAFFLE_W x WAFFLE_H, in a
    flipped view. The dictation pill draws it full size; the small pill
    draws the same thing at 22 points (_draw_waffle_mark)."""
    # 2. Waffle body — rounded rectangle (the raised ridges / crust)
    _fill_rounded_rect(0, 0, WAFFLE_W, WAFFLE_H, CORNER_R,
                            fill=WAFFLE_BODY, outline=WAFFLE_RIM, width=2)

    # 3. Outer rim highlight — subtle light line along top edge for 3D
    # Top-left arc (with flipped coords: top is Y=0)
    arc_path = NSBezierPath.bezierPath()
    arc_path.appendBezierPathWithArcWithCenter_radius_startAngle_endAngle_(
        NSMakePoint(CORNER_R, CORNER_R), CORNER_R - 1, 90, 180
    )
    hex_to_ns_color(CELL_HILITE).set()
    arc_path.setLineWidth_(1)
    arc_path.stroke()

    # Top edge line
    top_line = NSBezierPath.bezierPath()
    top_line.moveToPoint_(NSMakePoint(CORNER_R, 2))
    top_line.lineToPoint_(NSMakePoint(WAFFLE_W - CORNER_R, 2))
    hex_to_ns_color(CELL_HILITE).set()
    top_line.setLineWidth_(1)
    top_line.stroke()

    # 4. Draw cells (pockets) with 3D depth effect
    for row in range(GRID_ROWS):
        for col in range(GRID_COLS):
            i = row * GRID_COLS + col
            cx = GRID_OX + col * (CELL_SIZE + GRID_GAP)
            # With isFlipped=True, Y=0 is at top, so no coordinate flip needed
            cy = GRID_OY + row * (CELL_SIZE + GRID_GAP)

            # Cell pocket background
            cell_rect = NSMakeRect(cx, cy, CELL_SIZE, CELL_SIZE)
            hex_to_ns_color(CELL_BG).set()
            NSBezierPath.fillRect_(cell_rect)

            # 3D depth: highlight on top & left edges (pocket rim catching light)
            # Top edge (with flipped coords: cy is top)
            top = NSBezierPath.bezierPath()
            top.moveToPoint_(NSMakePoint(cx, cy))
            top.lineToPoint_(NSMakePoint(cx + CELL_SIZE, cy))
            hex_to_ns_color(CELL_HILITE).set()
            top.setLineWidth_(1)
            top.stroke()

            # Left edge
            left = NSBezierPath.bezierPath()
            left.moveToPoint_(NSMakePoint(cx, cy))
            left.lineToPoint_(NSMakePoint(cx, cy + CELL_SIZE))
            hex_to_ns_color(CELL_HILITE).set()
            left.setLineWidth_(1)
            left.stroke()

            # 3D depth: shadow on bottom & right edges (pocket depth)
            # Bottom edge (with flipped coords: cy + CELL_SIZE is bottom)
            bottom = NSBezierPath.bezierPath()
            bottom.moveToPoint_(NSMakePoint(cx, cy + CELL_SIZE))
            bottom.lineToPoint_(NSMakePoint(cx + CELL_SIZE, cy + CELL_SIZE))
            hex_to_ns_color(CELL_SHADOW).set()
            bottom.setLineWidth_(1)
            bottom.stroke()

            # Right edge
            right = NSBezierPath.bezierPath()
            right.moveToPoint_(NSMakePoint(cx + CELL_SIZE, cy))
            right.lineToPoint_(NSMakePoint(cx + CELL_SIZE, cy + CELL_SIZE))
            hex_to_ns_color(CELL_SHADOW).set()
            right.setLineWidth_(1)
            right.stroke()

            # Syrup fill from bottom up (with flipped coords: bottom = cy + CELL_SIZE)
            lvl = max(0.0, min(1.0, bars[i]))
            fill_h = int(lvl * CELL_SIZE)
            if fill_h > 0:
                # Syrup color darkens as it fills more
                color = SYRUP_COLOR if lvl > 0.6 else SYRUP_LIGHT
                sy_bottom = cy + CELL_SIZE  # Bottom edge of cell (higher Y with flipped coords)
                sy_top = sy_bottom - fill_h  # Top of syrup layer
                syrup_rect = NSMakeRect(cx + 1, sy_top, CELL_SIZE - 2, fill_h)
                hex_to_ns_color(color).set()
                NSBezierPath.fillRect_(syrup_rect)

                # Tiny sheen highlight on syrup surface (1px line at top of syrup)
                if fill_h > 3:
                    sheen = NSBezierPath.bezierPath()
                    sheen.moveToPoint_(NSMakePoint(cx + 2, sy_top + 1))
                    sheen.lineToPoint_(NSMakePoint(cx + CELL_SIZE - 2, sy_top + 1))
                    hex_to_ns_color(SYRUP_SHEEN).set()
                    sheen.setLineWidth_(1)
                    sheen.stroke()


_MARK_BARS = [0.0] * NUM_CELLS


def _draw_waffle_mark(x, y, size):
    """The app's own waffle, small and at rest: the same drawing as the
    dictation pill's, scaled to ``size`` points."""
    ctx = AppKit.NSGraphicsContext.currentContext()
    ctx.saveGraphicsState()
    try:
        t = AppKit.NSAffineTransform.transform()
        t.translateXBy_yBy_(x, y)
        t.scaleBy_(float(size) / float(WAFFLE_W))
        t.concat()
        _draw_waffle_body(_MARK_BARS)
    finally:
        ctx.restoreGraphicsState()


def _draw_record_mark(x, y, size, recording=False, alpha=1.0):
    """The waffle record mark (src/pill.py record_mark) with its top-left at
    (x, y) in a flipped view: a round-cornered waffle of sixteen pockets,
    gold at rest, red while recording. ``alpha`` is the red one's slow
    breath (pill.record_pulse)."""
    mark = _pl.record_mark(size, recording)
    body = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
        NSMakeRect(x, y, mark.size, mark.size), mark.radius, mark.radius)
    hex_to_ns_color(mark.body).colorWithAlphaComponent_(alpha).set()
    body.fill()
    cell = hex_to_ns_color(mark.cell).colorWithAlphaComponent_(alpha)
    cell.set()
    for px, py, side in mark.pockets:
        NSBezierPath.fillRect_(NSMakeRect(x + px, y + py, side, side))
    # A rim in the pockets' colour, as the page's has.
    rim = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
        NSMakeRect(x + 0.5, y + 0.5, mark.size - 1, mark.size - 1), mark.radius - 0.5, mark.radius - 0.5)
    rim.setLineWidth_(1)
    cell.set()
    rim.stroke()


class WaffleView(NSView):
    """Draws the square waffle overlay with 4x4 grid and syrup filling effect."""

    def initWithFrame_(self, frame):
        self = objc.super(WaffleView, self).initWithFrame_(frame)
        if self:
            self._bars   = [0.0] * NUM_CELLS
            self._targets = [0.0] * NUM_CELLS
        return self

    def isOpaque(self):
        return False

    def isFlipped(self):
        return True  # Use top-left origin like Windows

    def acceptsFirstResponder(self):
        return True

    def acceptsFirstMouse_(self, event):
        """Accept clicks even when window is not key."""
        return True

    # ── Drawing ───────────────────────────────────────────────────────

    def drawRect_(self, rect):
        """Redraw the entire overlay as a realistic waffle with syrup."""
        b = self.bounds()

        # 1. Clear background
        NSColor.clearColor().set()
        NSBezierPath.fillRect_(b)

        # 2-4. The waffle itself: body, rim and the sixteen pockets.
        _draw_waffle_body(self._bars)

        if _mode == "done":
            # The tick replaces the buttons: there is nothing left to stop.
            self._draw_tick_badge()
            return

        # 5. Cancel button (X): dark filled circle with red X. While working
        # it sits alone in the middle: cancel is the only thing left to do.
        x_cx = BTN_WORK_CX if _mode == "working" else BTN_CANCEL_CX
        self._draw_button(x_cx, BTN_CANCEL_CY, BTN_R)
        self._draw_x(x_cx, BTN_CANCEL_CY, 4)

        if _mode == "working":
            self._draw_elapsed_badge()
            return

        # 6. Stop button (■) — dark filled circle with white square
        self._draw_button(BTN_STOP_CX, BTN_STOP_CY, BTN_R)
        self._draw_stop_square(BTN_STOP_CX, BTN_STOP_CY, 4)

        # 7. Progress label (Transcribing…/Styling…) drawn over the pill during
        # slow post-recording stages so the user knows work is happening. Empty
        # string = nothing to draw. Mirrors the Windows _show_progress overlay.
        if _progress_text:
            self._draw_progress_label(_progress_text)

    def _draw_progress_label(self, text):
        """Draw a status label on a dark pill behind it, centred on the waffle.

        Mirrors overlay_process_windows._show_progress: warm-cream text on a
        dark-warm rounded background with a gold outline, centred on the pill.
        """
        para_style = NSMutableParagraphStyle.alloc().init()
        para_style.setAlignment_(NSCenterTextAlignment)
        font = NSFont.boldSystemFontOfSize_(10)
        text_color = hex_to_ns_color('#F0E0C0')  # warm cream
        attrs = {
            NSFontAttributeName: font,
            NSForegroundColorAttributeName: text_color,
            NSParagraphStyleAttributeName: para_style,
        }
        attr_str = NSAttributedString.alloc().initWithString_attributes_(text, attrs)
        text_size = attr_str.size()

        # Centre on the pill, slightly above middle to avoid the bottom rows.
        cx = WIN_W / 2.0
        cy = WIN_H / 2.0
        pad_x, pad_y = 8, 4
        bg_w = text_size.width + pad_x * 2
        bg_h = text_size.height + pad_y * 2
        bg_rect = NSMakeRect(cx - bg_w / 2.0, cy - bg_h / 2.0, bg_w, bg_h)

        # Background pill behind the text for legibility against the waffle.
        bg_path = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
            bg_rect, bg_h / 2.0, bg_h / 2.0
        )
        hex_to_ns_color('#1A1208').set()  # dark warm
        bg_path.fill()
        hex_to_ns_color('#C8A256').set()  # gold outline
        bg_path.setLineWidth_(1)
        bg_path.stroke()

        # Draw the text centred within the background pill.
        text_rect = NSMakeRect(cx - bg_w / 2.0, cy - text_size.height / 2.0,
                               bg_w, text_size.height)
        attr_str.drawInRect_(text_rect)

    def _draw_elapsed_badge(self):
        """The elapsed time on a small dark badge in the middle of the
        waffle (overlay_process_windows._draw_elapsed_badge)."""
        if _work_elapsed < 1:
            return
        para_style = NSMutableParagraphStyle.alloc().init()
        para_style.setAlignment_(NSCenterTextAlignment)
        attrs = {
            NSFontAttributeName: NSFont.boldSystemFontOfSize_(10),
            NSForegroundColorAttributeName: hex_to_ns_color(BADGE_TEXT),
            NSParagraphStyleAttributeName: para_style,
        }
        attr_str = NSAttributedString.alloc().initWithString_attributes_(
            elapsed_text(_work_elapsed), attrs)
        size = attr_str.size()
        cx, cy = WAFFLE_W / 2.0, WAFFLE_H / 2.0
        bg_w, bg_h = size.width + 12, size.height + 2
        self._draw_rounded_rect(cx - bg_w / 2.0, cy - bg_h / 2.0, bg_w, bg_h, 7,
                                fill=BADGE_FILL, outline=BADGE_RING, width=1)
        attr_str.drawInRect_(NSMakeRect(cx - bg_w / 2.0, cy - size.height / 2.0,
                                        bg_w, size.height))

    def _draw_tick_badge(self):
        """A tick on a round dark badge: the dictation went through."""
        cx, cy, r = WAFFLE_W / 2.0, WAFFLE_H / 2.0, 15
        circle = NSBezierPath.bezierPathWithOvalInRect_(
            NSMakeRect(cx - r, cy - r, r * 2, r * 2))
        hex_to_ns_color(BADGE_FILL).set()
        circle.fill()
        hex_to_ns_color(BADGE_RING).set()
        circle.setLineWidth_(2)
        circle.stroke()
        tick = NSBezierPath.bezierPath()
        tick.setLineWidth_(3)
        tick.setLineCapStyle_(NSRoundLineCapStyle)
        tick.setLineJoinStyle_(1)  # NSLineJoinStyleRound
        # Flipped view: y grows downwards, as in the Windows canvas.
        tick.moveToPoint_(NSMakePoint(cx - 7, cy + 1))
        tick.lineToPoint_(NSMakePoint(cx - 2, cy + 6))
        tick.lineToPoint_(NSMakePoint(cx + 8, cy - 6))
        hex_to_ns_color(BADGE_TEXT).set()
        tick.stroke()

    def _draw_rounded_rect(self, x, y, w, h, r, fill=None, outline=None, width=1):
        """Draw a rounded rectangle."""
        # Create path
        path = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
            NSMakeRect(x, y, w, h), r, r
        )

        # Fill
        if fill:
            hex_to_ns_color(fill).set()
            path.fill()

        # Stroke
        if outline:
            hex_to_ns_color(outline).set()
            path.setLineWidth_(width)
            path.stroke()

    def _draw_button(self, cx, cy, r):
        """Draw a circular button."""
        circle_rect = NSMakeRect(cx - r, cy - r, r * 2, r * 2)
        circle = NSBezierPath.bezierPathWithOvalInRect_(circle_rect)

        # Fill
        hex_to_ns_color(BTN_FILL).set()
        circle.fill()

        # Outline
        hex_to_ns_color(BTN_RING).set()
        circle.setLineWidth_(2)
        circle.stroke()

    def _draw_x(self, cx, cy, off):
        """Draw X symbol for cancel button."""
        path = NSBezierPath.bezierPath()
        path.setLineWidth_(2)
        path.setLineCapStyle_(NSRoundLineCapStyle)

        # First diagonal
        path.moveToPoint_(NSMakePoint(cx - off, cy - off))
        path.lineToPoint_(NSMakePoint(cx + off, cy + off))

        # Second diagonal
        path.moveToPoint_(NSMakePoint(cx + off, cy - off))
        path.lineToPoint_(NSMakePoint(cx - off, cy + off))

        hex_to_ns_color(CANCEL_X_CLR).set()
        path.stroke()

    def _draw_stop_square(self, cx, cy, sq):
        """Draw square symbol for stop button."""
        square_rect = NSMakeRect(cx - sq, cy - sq, sq * 2, sq * 2)
        hex_to_ns_color(STOP_ICON).set()
        NSBezierPath.fillRect_(square_rect)

    # ── Mouse clicks ──────────────────────────────────────────────────

    def mouseDown_(self, event):
        # Get click location in window coordinates (bottom-left origin)
        loc = event.locationInWindow()
        x = loc.x
        y_window = loc.y

        # Convert to view coordinates (with isFlipped=True, Y=0 is at top)
        # Window: Y=0 at bottom, Y=WIN_H at top
        # View:   Y=0 at top, Y=WIN_H at bottom
        y = WIN_H - y_window  # Flip Y coordinate

        if _mode == "done":
            return
        if _mode == "working":
            # The one button while working: cancel the dictation.
            if (x - BTN_WORK_CX) ** 2 + (y - BTN_CANCEL_CY) ** 2 <= BTN_HIT_R2:
                emit("cancel_request")
            return

        # Cancel button — bottom-left circle (shows confirmation dialog like Windows)
        cancel_dist2 = (x - BTN_CANCEL_CX) ** 2 + (y - BTN_CANCEL_CY) ** 2
        stop_dist2 = (x - BTN_STOP_CX) ** 2 + (y - BTN_STOP_CY) ** 2

        if cancel_dist2 <= BTN_HIT_R2:
            emit("cancel_request")  # Show dialog like Windows
        # Stop button — bottom-right circle (process recording)
        elif stop_dist2 <= BTN_HIT_R2:
            emit("stop")

    # ── Animation timer ───────────────────────────────────────────────

    def resumeTick_(self, _sender):
        """Main thread, asked for by _wake_tick: a command arrived while the
        tick was slowed."""
        _resume_tick()

    @_slow_when_idle
    def animTick_(self, timer):
        global _visible

        # Drain command queue
        try:
            while True:
                cmd = _cmd_queue.get_nowait()
                _dispatch_cmd(cmd)
        except queue.Empty:
            pass

        if _mode == "working" and _visible:
            self._targets = working_targets(time.time())

        # Smooth bar interpolation
        changed = False
        for i in range(NUM_CELLS):
            diff = self._targets[i] - self._bars[i]
            if abs(diff) > 0.005:
                self._bars[i] += diff * 0.35
                changed = True
            else:
                self._bars[i] = self._targets[i]

        if changed and _visible:
            self.setNeedsDisplay_(True)

        # macOS Space-tracking reliability heartbeat.
        # `NSWindowCollectionBehaviorCanJoinAllSpaces` *should* make the
        # overlay appear on whichever Space the user is currently on, but
        # there's a long-standing macOS quirk where the flag is sometimes
        # silently "forgotten" — especially after swiping through 3+
        # full-screen Spaces in quick succession. The symptom is "appears
        # on the 2nd Space but inconsistently on the 3rd / 4th / etc".
        #
        # v3.14.51 — the heartbeat now re-sets the *collection behavior*
        # itself (not just orderFront), because the actual lost state
        # during a Space transition is the CanJoinAllSpaces flag clearing,
        # not the window simply being behind. Previous version only
        # re-ordered front, which doesn't help when the flag is cleared.
        # The heartbeat is a low-frequency SAFETY NET only — the
        # SpaceChangeObserver (registered in main()) is the primary
        # mechanism and reacts to each swipe immediately. So the heartbeat
        # now (a) fires every ~1.5s instead of 250ms, and (b) only refreshes
        # the Space-membership flags — it does NOT orderFrontRegardless.
        # The old 250ms + orderFront heartbeat was forcing the pill to the
        # front 4×/second, which is what made swiping between Spaces look
        # glitchy / janky. Bring-to-front now only happens on discrete
        # events (show, actual space change) where it reads as intentional.
        # Throttle: 30 ticks @ 50ms ≈ 1.5s.
        if _visible and _g_window is not None:
            self._reassert_counter = getattr(self, "_reassert_counter", 0) + 1
            if self._reassert_counter >= 30:
                self._reassert_counter = 0
                _refresh_overlay_space_membership()

        # The idle pill (S12), in a window of its own. Nothing happens here
        # unless it was turned on: no window exists until then. Guarded, so a
        # fault in it can never stop this tick, which drains every command.
        if _idle_win is not None:
            _idle_guarded(_idle_tick)

    def setTargets_(self, targets):
        self._targets = list(targets)

    @objc.python_method
    def reset_cells(self, level):
        """Set every cell (shown and target) to ``level`` at once. A plain
        Python method, not an Objective-C selector."""
        self._bars = [float(level)] * NUM_CELLS
        self._targets = [float(level)] * NUM_CELLS


# ── The small pill (every message) ────────────────────────────────────
# One dark capsule, the meeting bar's family: the waffle mark, a sign of its
# kind (a gold tick, three dots, a red dot, or nothing), one line, at most one
# cream button and a cross. What it says, how long it stays and what a click
# sends all come from src/pill.py; this only draws it and reports clicks.

_PILL_FONT_WEIGHTS = {"medium": 0.23, "semibold": 0.3}      # NSFontWeightMedium, Semibold


def _pill_font(points, weight):
    try:
        return NSFont.systemFontOfSize_weight_(points, _PILL_FONT_WEIGHTS.get(weight, 0.0))
    except Exception:
        return NSFont.boldSystemFontOfSize_(points) if weight == "semibold" else NSFont.systemFontOfSize_(points)


def _pill_text(text, points, weight, colour):
    return NSAttributedString.alloc().initWithString_attributes_(
        text or "", {NSFontAttributeName: _pill_font(points, weight),
                     NSForegroundColorAttributeName: hex_to_ns_color(colour)})


def _pill_measure(text, points, weight):
    return math.ceil(_pill_text(text, points, weight, _pl.INK).size().width)


def _pill_text_top(height, points, weight):
    """Where a line's box starts so that its letters sit in the optical middle
    of ``height``: the middle between the top of a capital and the baseline,
    not the middle of the font's line box, which leaves the words high or low
    depending on the font's own leading. To the nearest half point."""
    font = _pill_font(points, weight)
    try:
        ascender, cap = float(font.ascender()), float(font.capHeight())
        line = float(_pill_text("Ag", points, weight, _pl.INK).size().height)
        descender = abs(float(font.descender()))
        # In a flipped view the baseline is (line - descender) below the top.
        baseline = line - descender
        top = (height + cap) / 2.0 - baseline
        return round(top * 2) / 2.0
    except Exception:
        return (height - _pill_text("Ag", points, weight, _pl.INK).size().height) / 2.0


def _pill_layout(pill):
    return _pl.layout(pill, _pill_measure)


def _draw_pill(pill, lay, phase=0):
    """Draw ``pill`` at (0, 0) in a flipped view, ``lay.width`` x 40."""
    w, h = lay.width, lay.height
    NSColor.clearColor().set()
    NSBezierPath.fillRect_(NSMakeRect(0, 0, w, h))
    r = h / 2.0
    body = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
        NSMakeRect(0.5, 0.5, w - 1, h - 1), r, r)
    hex_to_ns_color(_pl.FILL).set()
    body.fill()
    NSColor.colorWithCalibratedWhite_alpha_(1.0, _pl.HAIRLINE_ALPHA).set()
    body.setLineWidth_(1)
    body.stroke()

    _draw_waffle_mark(lay.mark_x, lay.mark_y, _pl.MARK)

    # One thing on the left: the tick and the red dot are badges on the
    # mark's bottom-right corner, ringed in the pill's own colour so they
    # look cut out of it.
    if lay.badge is not None:
        bx, by, bd = lay.badge
        ring = _pl.BADGE_RING
        hex_to_ns_color(_pl.FILL).set()
        NSBezierPath.bezierPathWithOvalInRect_(
            NSMakeRect(bx - ring, by - ring, bd + 2 * ring, bd + 2 * ring)).fill()
        hex_to_ns_color(_pl.BADGE_FILL if pill.kind == _pl.DONE else _pl.RED).set()
        NSBezierPath.bezierPathWithOvalInRect_(NSMakeRect(bx, by, bd, bd)).fill()
        if pill.kind == _pl.DONE:
            ox = bx + (bd - _pl.TICK_BOX) / 2.0
            oy = by + (bd - _pl.TICK_BOX) / 2.0
            tick = NSBezierPath.bezierPath()
            (x0, y0), (x1, y1), (x2, y2) = _pl.TICK_POINTS
            tick.moveToPoint_((ox + x0, oy + y0))
            tick.lineToPoint_((ox + x1, oy + y1))
            tick.lineToPoint_((ox + x2, oy + y2))
            tick.setLineWidth_(_pl.BADGE_TICK_PT)
            tick.setLineCapStyle_(1)
            tick.setLineJoinStyle_(1)
            hex_to_ns_color(_pl.BADGE_INK).set()
            tick.stroke()

    ink = _pl.INK_QUIET if pill.kind == _pl.TIP else _pl.INK
    said = _pill_text(pill.text, _pl.TEXT_PT, "medium", ink)
    said.drawAtPoint_((lay.text_x, _pill_text_top(h, _pl.TEXT_PT, "medium") + _pl.TEXT_NUDGE))

    # A Working pill's three dots trail its words.
    if lay.dots_x is not None:
        top = (h - _pl.DOT) / 2.0 + _pl.TEXT_NUDGE
        for i in range(3):
            hex_to_ns_color(_pl.DOTS[(i - phase) % 3]).set()
            NSBezierPath.bezierPathWithOvalInRect_(
                NSMakeRect(lay.dots_x + i * (_pl.DOT + _pl.DOT_GAP), top, _pl.DOT, _pl.DOT)).fill()

    if lay.button is not None:
        bx, by, bw, bh = lay.button
        cap = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
            NSMakeRect(bx, by, bw, bh), bh / 2.0, bh / 2.0)
        hex_to_ns_color(_pl.BUTTON_FILL).set()
        cap.fill()
        label = _pill_text(pill.button["label"], _pl.BUTTON_PT, "semibold", _pl.BUTTON_INK)
        label.drawAtPoint_((bx + (bw - label.size().width) / 2.0,
                            by + _pill_text_top(bh, _pl.BUTTON_PT, "semibold")))

    if lay.close is not None:
        cx, cy, cw, ch = lay.close
        mx, my, arm = cx + cw / 2.0, cy + ch / 2.0, _pl.CROSS_ARM
        cross = NSBezierPath.bezierPath()
        cross.moveToPoint_((mx - arm, my - arm))
        cross.lineToPoint_((mx + arm, my + arm))
        cross.moveToPoint_((mx + arm, my - arm))
        cross.lineToPoint_((mx - arm, my + arm))
        cross.setLineWidth_(1.6)
        cross.setLineCapStyle_(1)
        hex_to_ns_color(_pl.CROSS).set()
        cross.stroke()


class MessagePillView(NSView):
    """The small pill. It takes clicks without taking the keyboard."""

    def initWithFrame_(self, frame):
        self = objc.super(MessagePillView, self).initWithFrame_(frame)
        if self:
            self._pill = None
            self._lay = None
            self._phase = 0
        return self

    def isOpaque(self):
        return False

    def isFlipped(self):
        return True

    def acceptsFirstMouse_(self, event):
        # The pill's window never becomes key: without this the first click
        # is swallowed as a "window activation" and the button seems dead.
        return True

    @objc.python_method
    def set_pill(self, pill, lay):
        self._pill, self._lay, self._phase = pill, lay, 0
        self.setNeedsDisplay_(True)

    # VoiceOver: one element that reads the long sentence.
    def isAccessibilityElement(self):
        return True

    def accessibilityRole(self):
        return getattr(AppKit, "NSAccessibilityStaticTextRole", "AXStaticText")

    def accessibilityLabel(self):
        pill = self._pill
        return _pill_spoken(pill) if pill is not None else ""

    def drawRect_(self, rect):
        try:
            if self._pill is not None and self._lay is not None:
                _draw_pill(self._pill, self._lay, self._phase)
        except Exception as e:
            print(f"[overlay_mac] MessagePillView.drawRect_ FAILED: {e}", file=sys.stderr, flush=True)

    def dotsTick_(self, timer):
        """The three dots of a Working pill take turns being the bright one."""
        self._phase = (self._phase + 1) % 3
        self.setNeedsDisplay_(True)

    def mouseDown_(self, event):
        try:
            pill, lay = self._pill, self._lay
            if pill is None or lay is None:
                return
            pt = self.convertPoint_fromView_(event.locationInWindow(), None)
            _toast_clicked(_pl.hit(lay, pt.x, pt.y))
        except Exception as e:
            _dbg("pill.click.error", err=str(e)[:80])


def _pill_spoken(pill) -> str:
    """What VoiceOver says: the long sentence, then the button."""
    said = pill.description or pill.text
    if pill.button:
        said = f"{said} Button: {pill.button['label']}."
    return said


# ── Progress label helpers ─────────────────────────────────────────────

def _clear_progress():
    """Clear any progress label drawn over the pill and request a redraw."""
    global _progress_text
    if _progress_text:
        _progress_text = ""
        if _g_view is not None:
            _g_view.setNeedsDisplay_(True)


def _show_progress(label: str, elapsed_seconds: float = 0.0):
    """Set the status label drawn over the pill so the user knows the app is
    doing work (transcribing / styling) and isn't frozen.

    Mirrors overlay_process_windows._show_progress formatting ("Styling…  3s").
    Pass label="" to clear. The actual drawing happens in WaffleView.drawRect_.
    """
    global _progress_text
    label = (label or "").strip()
    if not label:
        _clear_progress()
        return

    # Format the visible text: "Styling…  3s"
    if elapsed_seconds >= 1.0:
        _progress_text = f"{label}…  {int(elapsed_seconds)}s"
    else:
        _progress_text = f"{label}…"

    if _g_view is not None:
        _g_view.setNeedsDisplay_(True)


# ── Command dispatcher (runs on main thread via timer) ────────────────

def _reset_cells(level: float = 0.0):
    for i in range(NUM_CELLS):
        _targets[i] = level
    if _g_view is not None:
        _g_view.reset_cells(level)


def _enter_working(elapsed_seconds: float):
    """Keep the pill up after release in its working look (see the Windows
    twin in overlay_process_windows._enter_working)."""
    global _visible, _mode, _work_elapsed, _done_gen
    first = _mode != "working"
    _work_elapsed = int(max(0.0, elapsed_seconds))
    if first:
        _done_gen += 1           # cancels a pending tick
        _mode = "working"
        _clear_progress()
    if not _visible:
        # The pill comes up with no recording before it (a transform from
        # the menu): a message resting in its place gives the place back.
        _toast_make_way()
    _visible = True
    if _g_view is not None:
        _g_view.setNeedsDisplay_(True)
    # A message no longer hides the pill: the small pill sits above it.
    if first and _g_window is not None:
        _reassert_overlay_window()


def _end_working(result: str):
    """Leave the working look: a short tick, or straight back to hidden.
    Never touches a toast, so a message that is already up stays readable."""
    global _visible, _mode, _done_gen
    _done_gen += 1
    # A Working pill ("Tidying", "One moment") becomes "Done" in place, or
    # goes. Then, as before, the waffle's own tick is skipped while a message
    # is up: one sign that it is done is enough.
    _toast_work_ended(result)
    if result == "done" and _toast_win is None and _visible and _g_window is not None:
        _mode = "done"
        _reset_cells(1.0)        # a full waffle behind the tick
        if _g_view is not None:
            _g_view.setNeedsDisplay_(True)
        gen = _done_gen

        def _expire():
            try:
                _cmd_queue.put({"type": "_done_expire", "gen": gen})
            except Exception:
                pass
        timer = threading.Timer(DONE_TICK_S, _expire)
        timer.daemon = True
        timer.start()
        return
    _mode = "recording"
    _visible = False
    _reset_cells(0.0)
    if _g_window is not None:
        _g_window.orderOut_(None)
    # A message left above where the pill was comes down into its place.
    _toast_settle()


def _dispatch_cmd(cmd):
    global _g_window, _g_view, _visible, _mode, _done_gen
    ctype = cmd.get("type")

    if ctype == "show":
        global _show_gen
        _show_gen = int(cmd.get("gen", _show_gen + 1))
        _visible = True
        _done_gen += 1
        _mode = "recording"
        _reset_cells(0.0)
        _dbg("show.enter",
             gen=_show_gen,
             thread=threading.current_thread().name,
             is_main=(threading.current_thread() is threading.main_thread()),
             queue_depth=_cmd_queue.qsize())
        _hide_toast()
        _clear_progress()        # fresh recording — drop any leftover progress text
        if _g_window:
            # v3.14.53 — Recompute position on every show so the overlay
            # follows the cursor's screen on multi-monitor rigs and adapts
            # to dock moves, display plug-in, or display rearrangement
            # that happened since launch.
            global _waffle_x, _waffle_y
            new_x, new_y = _compute_overlay_position(verbose=True)
            if (new_x, new_y) != (_waffle_x, _waffle_y):
                _waffle_x = new_x
                _waffle_y = new_y
                try:
                    _g_window.setFrameOrigin_(NSMakePoint(_waffle_x, _waffle_y))
                except Exception as e:
                    _dbg("show.setFrameOrigin.error", gen=_show_gen, err=str(e)[:80])

            # Re-assert collection behaviour + level + orderFront. We use
            # orderFrontRegardless (not makeKeyAndOrderFront): stealing focus
            # from a full-screen app can prevent the auxiliary from appearing
            # on that Space at all.
            _reassert_overlay_window()
            if _g_view:
                _g_view.setNeedsDisplay_(True)

            # v3.14.68 — verify-and-retry. If the show landed while macOS was
            # mid Space-transition, the window may not actually be on the
            # active Space yet. Schedule a deferred check that re-asserts if
            # so. Without this, the old heartbeat assumed steady-state and
            # never re-orderFront'd, so a missed show stayed missed.
            _schedule_show_retry(1)
            _dbg("show.posted", gen=_show_gen, **_window_state_fields())

    elif ctype == "_space_changed":
        # Routed from SpaceChangeObserver. Runs on main thread (via animTick).
        if _visible:
            _dbg("space.handle.start", gen=_show_gen, **_window_state_fields())
            _reassert_overlay_window()
            _schedule_show_retry(1)
            _dbg("space.handle.done", gen=_show_gen, **_window_state_fields())
        else:
            _dbg("space.handle.skip", reason="not_visible")
            _idle_guarded(_idle_on_space_changed)

    elif ctype == "_retry_show":
        # Deferred check after a show or space-change. If the window isn't on
        # the active Space, re-assert + schedule the next backoff retry.
        attempt = int(cmd.get("attempt", 1))
        retry_gen = int(cmd.get("gen", _show_gen))
        if not _visible:
            _dbg("retry.skip", reason="not_visible", attempt=attempt, gen=retry_gen)
        elif retry_gen != _show_gen:
            # A newer show superseded this retry. Drop it.
            _dbg("retry.skip", reason="stale_gen",
                 attempt=attempt, retry_gen=retry_gen, current_gen=_show_gen)
        elif _g_window is None:
            _dbg("retry.skip", reason="no_window", attempt=attempt, gen=retry_gen)
        else:
            on_space = bool(_g_window.isOnActiveSpace())
            if on_space:
                _dbg("retry.ok", attempt=attempt, gen=retry_gen, **_window_state_fields())
            else:
                _dbg("retry.miss", attempt=attempt, gen=retry_gen, **_window_state_fields())
                _reassert_overlay_window()
                _schedule_show_retry(attempt + 1)

    elif ctype == "hide":
        _visible = False
        _done_gen += 1
        _mode = "recording"
        _hide_toast()
        _clear_progress()
        if _g_window:
            _g_window.orderOut_(None)

    elif ctype == "working":
        _enter_working(float(cmd.get("elapsed_seconds", 0.0)))

    elif ctype == "working_end":
        _end_working(str(cmd.get("result", "quiet")))

    elif ctype == "_done_expire":
        # The tick has shown long enough. Ignored if anything happened since.
        if _mode == "done" and int(cmd.get("gen", -1)) == _done_gen:
            _mode = "recording"
            _visible = False
            _reset_cells(0.0)
            if _g_window is not None:
                _g_window.orderOut_(None)
            _toast_settle()

    elif ctype == "level":
        if _mode != "recording":
            return               # a late VU frame after release: ignore it
        _clear_progress()        # active recording — VU bars resume, no status text
        raw_level = max(0.0, min(1.0, float(cmd.get("value", 0.0))))
        level = raw_level ** 0.4   # Power-curve: expand low volumes for responsiveness
        t = time.time()
        for row in range(GRID_ROWS):
            for col in range(GRID_COLS):
                i = row * GRID_COLS + col
                # Bottom rows fill first: row 3 (bottom) gets full level,
                # row 0 (top) only fills at high volumes
                inv_row = GRID_ROWS - 1 - row  # 3,2,1,0
                threshold = inv_row / GRID_ROWS  # 0.0, 0.25, 0.5, 0.75
                row_range = 1.0 / GRID_ROWS       # 0.25
                if level <= threshold:
                    cell_level = 0.0
                elif level >= threshold + row_range:
                    cell_level = 1.0
                else:
                    cell_level = (level - threshold) / row_range
                # Per-cell bounce: each cell wobbles at its own frequency/phase
                # giving a lively, bubbling-syrup look
                phase = i * 0.7 + col * 2.3 + row * 1.8
                bounce1 = math.sin(phase + t * 4.5) * 0.25
                bounce2 = math.sin(phase * 1.7 + t * 6.2) * 0.15
                jitter = random.uniform(-0.1, 0.1)
                wobble = 1.0 + bounce1 + bounce2 + jitter  # range ~0.5 to 1.5
                _targets[i] = max(0.0, min(1.0, cell_level * wobble))

        if _g_view:
            _g_view.setTargets_(_targets)

    elif ctype == "show_toast":
        _show_toast(
            style=cmd.get("style", "error"),
            heading=cmd.get("heading", ""),
            body=cmd.get("body", ""),
            buttons=cmd.get("buttons"),
            timeout=cmd.get("timeout"),
            anchor=_toast_anchor(True) if cmd.get("reposition") else None,
            pill=cmd.get("pill"),
        )

    elif ctype == "hide_toast":
        _hide_toast(cmd.get("style"))

    elif ctype == "_toast_click":
        # A click, said rather than made: scripts/drive_overlay.py uses it to
        # press the pill's button without touching the person's mouse. The
        # app never sends it.
        _toast_clicked(cmd.get("where"))

    elif ctype == "_toast_expire":
        # The pill's time is up. Ignored if another pill has taken its place.
        if int(cmd.get("gen", -1)) == _toast_gen:
            _hide_toast()

    elif ctype == "progress":
        _show_progress(cmd.get("label", ""), float(cmd.get("elapsed_seconds", 0.0)))

    elif ctype == "pill_config":
        _idle_guarded(_apply_pill_config, cmd)

    elif ctype == "pill_menu":
        _idle_guarded(_open_pill_menu, cmd.get("items"))

    elif ctype == "meeting":
        _idle_guarded(_apply_meeting, cmd)

    elif ctype == "_quit_patience":
        _answer_pending_quit(False)

    elif ctype == "quit":
        global _parent_asked_quit
        _parent_asked_quit = True
        _hide_toast()
        if not _answer_pending_quit(True):
            NSApplication.sharedApplication().terminate_(None)


# ── The small pill: showing and hiding ───────────────────────────────

def _toast_anchor(reposition: bool):
    """(x, y) a toast is placed relative to: where the pill last was, or, for
    a toast with no recording behind it (reposition=True), where the pill
    would appear now, on the cursor's screen. The pill's own position is left
    alone, so the next `show` still moves it to wherever it belongs."""
    if reposition:
        try:
            x, y = _compute_overlay_position()
            return float(x), float(y)
        except Exception as e:
            print(f"[overlay_mac] toast reposition failed: {e}", file=sys.stderr, flush=True)
    return _waffle_x, _waffle_y


def _toast_origin(anchor=None, width=0):
    """Window origin of a pill ``width`` wide for an anchor (default: the
    dictation pill's). As low as it can be (src/pill.py place): in the
    dictation pill's own resting place while that pill is not on screen,
    directly above it with a small gap while it is. Kept inside the screen's
    visible frame, so a wide message on a small screen, or one by a dictation
    pill that was dragged to an edge, never hangs off it."""
    ax, ay = anchor if anchor else (_waffle_x, _waffle_y)
    shown = (_waffle_x, _waffle_y, WIN_W, WIN_H) if _visible else None
    tx, ty = _pl.place((ax, ay), (WIN_W, WIN_H), width, shown)
    screen = _screen_at(ax + WIN_W / 2.0, ay + 1.0)
    if screen is not None:
        # Above a dictation pill that was dragged near the top there is no
        # room: it goes under that pill instead. Then inside the frame.
        tx, ty = _ip.toast_origin_inside(tx, ty, width, TOAST_H, ay,
                                         _rect(screen.visibleFrame()), TOAST_PAD)
    return tx, ty


def _toast_make_way():
    """The dictation pill is about to appear. A message that is resting in
    its place gives the place back: it ends, it does not jump out of the
    way. A message that is already clear of the dictation pill stays."""
    try:
        if _toast_win is None:
            return
        if _pl.overlaps(_rect(_toast_win.frame()), (_waffle_x, _waffle_y, WIN_W, WIN_H)):
            _dbg("pill.make_way")
            _hide_toast()
    except Exception as e:
        _dbg("pill.make_way.error", err=str(e)[:80])


def _toast_move_to(tx, ty):
    """Move the message that is up, with the same quick ease it appears
    with; with Reduce Motion it is simply there."""
    f = _toast_win.frame()
    rect = NSMakeRect(tx, ty, f.size.width, f.size.height)
    if _reduce_motion():
        _toast_win.setFrame_display_(rect, True)
        return
    try:
        ctx = AppKit.NSAnimationContext
        ctx.beginGrouping()
        ctx.currentContext().setDuration_(_pl.FADE_S)
        _toast_win.animator().setFrame_display_(rect, True)
        ctx.endGrouping()
    except Exception as e:
        _dbg("pill.move.error", err=str(e)[:80])
        _toast_win.setFrame_display_(rect, True)


def _toast_settle():
    """The dictation pill has just left the screen. A message that was
    sitting above it comes down into the resting place, unless it is a Done
    (two seconds: it stays where it is)."""
    try:
        if _toast_win is None or _visible:
            return
        f = _rect(_toast_win.frame())
        if not _pl.settles(_toast_pill, f, (_waffle_x, _waffle_y, WIN_W, WIN_H)):
            return
        tx, ty = _toast_origin(None, f[2])
        tx, ty = _clear_of_meeting(tx, ty, f[2])
        tx, ty = float(round(tx)), float(round(ty))
        if (tx, ty) != (f[0], f[1]):
            _dbg("pill.settle", x=tx, y=ty)
            _toast_move_to(tx, ty)
    except Exception as e:
        _dbg("pill.settle.error", err=str(e)[:80])


def _clear_of_meeting(tx, ty, width):
    """The origin moved, if it must be, so the pill does not cover the
    meeting bar: beside it, or under it when there is no room beside."""
    try:
        if _meet_win is None or not _meet_win.isVisible():
            return tx, ty
        screen = _meet_win.screen() or NSScreen.mainScreen()
        x, y, _w, _h = _pl.clear_of((tx, ty, width, TOAST_H), _rect(_meet_win.frame()),
                                    _rect(screen.visibleFrame()))
        return x, y
    except Exception as e:
        _dbg("pill.meeting.error", err=str(e)[:80])
        return tx, ty


def _reduce_motion() -> bool:
    """The person asked macOS for less motion: the pill just appears and
    disappears, and its dots stand still."""
    try:
        return bool(NSWorkspace.sharedWorkspace().accessibilityDisplayShouldReduceMotion())
    except Exception:
        return False


def _announce(pill):
    """VoiceOver says a Problem and a "Your call" aloud: the long sentence,
    not the three words on the pill."""
    if pill.kind not in (_pl.PROBLEM, _pl.ASK):
        return
    try:
        AppKit.NSAccessibilityPostNotificationWithUserInfo(
            NSApplication.sharedApplication(),
            AppKit.NSAccessibilityAnnouncementRequestedNotification,
            {AppKit.NSAccessibilityAnnouncementKey: _pill_spoken(pill),
             AppKit.NSAccessibilityPriorityKey: AppKit.NSAccessibilityPriorityHigh})
    except Exception as e:
        _dbg("pill.announce.error", err=str(e)[:80])


def _toast_seconds(pill):
    """How long a pill stays: its own time, or, for a Working pill, the cap
    after which it goes even if nobody said the work had ended. None: until
    it is answered, withdrawn or replaced."""
    if pill.seconds:
        return float(pill.seconds)
    if pill.kind == _pl.WORKING:
        return _pl.WORKING_CAP_S
    return None


def _stop_toast_timers():
    global _toast_auto_hide_timer, _toast_dots_timer
    if _toast_auto_hide_timer is not None:
        try:
            # threading.Timer cancels via .cancel(); .invalidate() is
            # NSTimer-only and would raise AttributeError.
            _toast_auto_hide_timer.cancel()
        except Exception:
            pass
        _toast_auto_hide_timer = None
    if _toast_dots_timer is not None:
        try:
            _toast_dots_timer.invalidate()
        except Exception:
            pass
        _toast_dots_timer = None


def _show_toast(style: str, heading: str, body: str, buttons=None, timeout=None, anchor=None,
                pill=None):
    """Show a message as the small pill.

    ``pill`` is what the app worked out (src/pill.py Pill.as_dict()). A
    command without one is the old card's (heading, body, buttons, timeout),
    and becomes its pill here by the same table, so there is only ever one
    look. ``anchor`` is described at _toast_anchor.
    """
    try:
        made = _pl.from_dict(pill) or _pl.pill_for(style, heading, body, buttons, timeout)
        if made is None:
            return
        _put_pill(made, style, anchor)
    except Exception as e:
        print(f"[overlay_mac] _show_toast FAILED: {e}", file=sys.stderr, flush=True)
        import traceback
        traceback.print_exc(file=sys.stderr)


def _put_pill(pill, style, anchor=None, in_place=False):
    """Put ``pill`` up. There is one pill at a time: a second one takes the
    first one's window, in the same place when ``in_place`` (a Working pill
    becoming its Done), without appearing all over again."""
    global _toast_win, _toast_view, _toast_style, _toast_pill, _toast_gen
    global _toast_auto_hide_timer, _toast_dots_timer
    _stop_toast_timers()
    _toast_gen += 1
    gen = _toast_gen
    lay = _pill_layout(pill)
    w = float(math.ceil(lay.width))
    still = _reduce_motion()

    replacing = _toast_win is not None
    if replacing and in_place:
        f = _toast_win.frame()
        tx, ty = f.origin.x + (f.size.width - w) / 2.0, f.origin.y
    else:
        tx, ty = _toast_origin(anchor, w)
        tx, ty = _clear_of_meeting(tx, ty, w)

    # Whole points: on a display that is not Retina a half point blurs it.
    tx, ty = float(round(tx)), float(round(ty))

    _dbg("pill.show", kind=pill.kind, style=str(style), width=w, x=tx, y=ty,
         replacing=replacing, seconds=_toast_seconds(pill))
    print(f"[overlay_mac] pill: kind={pill.kind}, style={style}, pos=({tx},{ty}), width={w}",
          file=sys.stderr, flush=True)

    if not replacing:
        # A non-activating panel: its button ("Send later", "Paste as is")
        # comes just before a paste, which must reach the user's app.
        _toast_win = _new_overlay_window(NSMakeRect(tx, ty, w, TOAST_H))
        # Match the dictation pill's level and behaviour so it also appears
        # over full-screen apps (+1 keeps it above the dictation pill).
        _toast_win.setLevel_(NSStatusWindowLevel + 1)
        _toast_win.setOpaque_(False)
        _toast_win.setBackgroundColor_(NSColor.clearColor())
        _toast_win.setHasShadow_(True)
        _toast_win.setCollectionBehavior_(
            NSWindowCollectionBehaviorCanJoinAllSpaces
            | NSWindowCollectionBehaviorStationary
            | NSWindowCollectionBehaviorFullScreenAuxiliary
            | NSWindowCollectionBehaviorIgnoresCycle
        )
        _toast_view = MessagePillView.alloc().initWithFrame_(NSMakeRect(0, 0, w, TOAST_H))
        _toast_win.setContentView_(_toast_view)

    _toast_style, _toast_pill = style, pill
    _toast_view.setFrame_(NSMakeRect(0, 0, w, TOAST_H))
    _toast_view.set_pill(pill, lay)

    if replacing or still:
        # In place, or with Reduce Motion: it is simply there.
        _toast_win.setFrame_display_(NSMakeRect(tx, ty, w, TOAST_H), True)
        _toast_win.setAlphaValue_(1.0)
        # Not makeKeyAndOrderFront_: it must never take the keyboard from
        # the app the user is typing in.
        _toast_win.orderFrontRegardless()
    else:
        # A quick fade and a slight rise.
        _toast_win.setFrame_display_(NSMakeRect(tx, ty - _pl.RISE, w, TOAST_H), True)
        _toast_win.setAlphaValue_(0.0)
        _toast_win.orderFrontRegardless()
        try:
            ctx = AppKit.NSAnimationContext
            ctx.beginGrouping()
            ctx.currentContext().setDuration_(_pl.FADE_S)
            _toast_win.animator().setAlphaValue_(1.0)
            _toast_win.animator().setFrame_display_(NSMakeRect(tx, ty, w, TOAST_H), True)
            ctx.endGrouping()
        except Exception as e:
            _dbg("pill.fade_in.error", err=str(e)[:80])
            _toast_win.setFrame_display_(NSMakeRect(tx, ty, w, TOAST_H), True)
            _toast_win.setAlphaValue_(1.0)
    _toast_win.display()
    try:
        _toast_win.invalidateShadow()       # its shape follows its words
    except Exception:
        pass

    _announce(pill)

    if pill.kind == _pl.WORKING and not still:
        _toast_dots_timer = NSTimer.timerWithTimeInterval_target_selector_userInfo_repeats_(
            0.45, _toast_view, b"dotsTick:", None, True)
        NSRunLoop.mainRunLoop().addTimer_forMode_(_toast_dots_timer, NSRunLoopCommonModes)

    # It goes by itself after its time, through the command queue: the
    # main-thread dispatcher takes it down. The generation keeps a timer that
    # fired late from taking down the pill that replaced its own.
    secs = _toast_seconds(pill)
    if secs:
        def _expire():
            try:
                _cmd_queue.put({"type": "_toast_expire", "gen": gen})
            except Exception:
                pass
        _toast_auto_hide_timer = threading.Timer(secs, _expire)
        _toast_auto_hide_timer.daemon = True
        _toast_auto_hide_timer.start()


def _hide_toast(style=None):
    """Take the pill down, if one is up. With ``style``, only a pill raised
    with that style goes (the pipeline withdraws its "still working" offer
    this way without touching a message that has replaced it). The dictation
    pill is not touched: the two are side by side now, neither hides the
    other."""
    global _toast_win, _toast_view, _toast_style, _toast_pill, _toast_gen
    if style and _toast_style != style:
        return
    _stop_toast_timers()
    _toast_gen += 1
    win = _toast_win
    _toast_win = _toast_view = _toast_style = _toast_pill = None
    if win is None:
        return
    _dbg("pill.hide")
    if _reduce_motion():
        win.orderOut_(None)
        return
    try:
        # Fade the window that was let go of; a pill shown meanwhile has a
        # window of its own.
        def _fade(ctx):
            ctx.setDuration_(_pl.FADE_S)
            win.animator().setAlphaValue_(0.0)
        AppKit.NSAnimationContext.runAnimationGroup_completionHandler_(
            _fade, lambda: win.orderOut_(None))
    except Exception as e:
        _dbg("pill.fade_out.error", err=str(e)[:80])
        win.orderOut_(None)


def _toast_clicked(where):
    """A click landed on the pill that is up: on its "button", its "close"
    cross or its "body". The answer is sent, then the pill goes. A click that
    sends nothing (the words of a "Your call") leaves it exactly as it is."""
    pill = _toast_pill
    if pill is None:
        return
    action = _pl.action_for(pill, where)
    _dbg("pill.click", where=str(where), kind=pill.kind, sent=bool(action))
    print(f"[overlay_mac] pill click: where={where}, kind={pill.kind}, "
          f"sent={action if action else 'nothing'}", file=sys.stderr, flush=True)
    if action:
        emit("toast_action", action=action)
        _hide_toast()


def _toast_work_ended(result: str):
    """The work ended. A Working pill that is still up becomes "Done" where
    it is, or goes; any other pill (a Problem that replaced it) stays."""
    pill = _toast_pill
    if pill is None or pill.kind != _pl.WORKING:
        return
    after = _pl.after_work(pill, result)
    if after is None:
        _hide_toast()
    else:
        _put_pill(after, _toast_style, in_place=True)



# ── The idle pill and its hover menu (S12) ───────────────────────────────
# A window of its own, never the recording pill's: everything that shows,
# hides, raises and re-asserts the recording pill is untouched, and the idle
# pill simply steps aside (orderOut) whenever the recording pill or a toast is
# up. Both its window and the menu's are non-activating panels, like the
# toasts, so hovering, dragging and clicking leave the app the person is typing
# in at the front. Only Open Waffler and the microphone item bring Waffler
# forward, and that is done by the app, not here.

IDLE_CAPSULE_W = 34
IDLE_CAPSULE_H = 8
MENU_W = 200
MENU_PAD = 5
MENU_ITEM_H = 24
MENU_CAPTION_ITEM_H = 36
MENU_BG = '#2A1F0E'
MENU_RING = '#C8A256'
MENU_HOT = '#3D2E14'
MENU_TEXT = '#F0E0C0'
MENU_TEXT_OFF = '#7A6A4E'
MENU_CAPTION = '#A89070'


def _idle_guarded(fn, *args):
    """Run a piece of the idle pill so that whatever goes wrong in it stays in
    it: logged, never raised into the animation tick or the dispatcher."""
    try:
        fn(*args)
    except Exception as e:
        _dbg("idle.error", fn=getattr(fn, "__name__", "?"), err=str(e)[:80])


def _rect(r):
    return (r.origin.x, r.origin.y, r.size.width, r.size.height)


def _point_in(frame, x, y) -> bool:
    fx, fy, fw, fh = frame
    return fx <= x < fx + fw and fy <= y < fy + fh


def _screen_key_of(screen) -> str:
    try:
        did = screen.deviceDescription()["NSScreenNumber"]
    except Exception:
        did = 0
    return _ip.screen_key(did, _rect(screen.frame()))


def _screen_at(x, y):
    """The screen holding the point (x, y), or None."""
    try:
        for sc in NSScreen.screens() or []:
            if _point_in(_rect(sc.frame()), x, y):
                return sc
    except Exception:
        pass
    return None


def _cursor_screen():
    """The screen the pointer is on, else the main one, else the first."""
    try:
        loc = NSEvent.mouseLocation()
        sc = _screen_at(loc.x, loc.y)
        if sc is not None:
            return sc
        return NSScreen.mainScreen() or (NSScreen.screens() or [None])[0]
    except Exception:
        return None


def _saved_origin_on(screen, w, h):
    """The origin of a ``w`` by ``h`` window at the spot saved for ``screen``,
    inside its visible frame; None when nothing is saved for it (a screen that
    is gone, or was never dragged on, has no entry)."""
    if not _saved_positions or screen is None:
        return None
    anchor = _saved_positions.get(_screen_key_of(screen))
    if anchor is None:
        return None
    try:
        return _ip.origin_at(anchor, w, h, _rect(screen.visibleFrame()))
    except Exception:
        return None


def _idle_target_origin():
    """Where the idle pill sits: the spot saved for the pointer's screen, or
    the bottom centre of its visible frame, where the recording pill sits."""
    screen = _cursor_screen()
    if screen is None:
        return 0.0, 0.0
    saved = _saved_origin_on(screen, _ip.IDLE_W, _ip.IDLE_H)
    if saved is not None:
        return saved
    vf = screen.visibleFrame()
    return vf.origin.x + (vf.size.width - _ip.IDLE_W) / 2.0, vf.origin.y + 16


def _ensure_idle_window():
    global _idle_win, _idle_view
    if _idle_win is not None:
        return
    _idle_win = _new_overlay_window(NSMakeRect(0, 0, _ip.IDLE_W, _ip.IDLE_H))
    _idle_win.setLevel_(NSStatusWindowLevel)
    _idle_win.setOpaque_(False)
    _idle_win.setBackgroundColor_(NSColor.clearColor())
    _idle_win.setHasShadow_(False)
    _idle_win.setIgnoresMouseEvents_(False)
    _idle_win.setCollectionBehavior_(_OVERLAY_COLLECTION_BEHAVIOR)
    _idle_view = IdlePillView.alloc().initWithFrame_(NSMakeRect(0, 0, _ip.IDLE_W, _ip.IDLE_H))
    _idle_win.setContentView_(_idle_view)


def _apply_pill_config(cmd):
    """pill_config: the setting and the saved spots. Turning it off hides the
    idle pill; a new set of spots (Reset pill position) moves it."""
    global _idle_enabled, _saved_positions
    _saved_positions = _ip.clean_positions({"screens": cmd.get("positions")})
    _idle_enabled = bool(cmd.get("idle"))
    _dbg("pill.config", idle=_idle_enabled, saved=len(_saved_positions))
    if _idle_enabled:
        _ensure_idle_window()
    if _idle_shown:
        if _idle_enabled:
            _idle_place()
        _idle_tick()


def _idle_place():
    x, y = _idle_target_origin()
    try:
        _idle_win.setFrameOrigin_(NSMakePoint(x, y))
    except Exception as e:
        _dbg("idle.place.error", err=str(e)[:80])


def _idle_show():
    global _idle_shown
    _idle_place()
    try:
        _idle_win.setCollectionBehavior_(_OVERLAY_COLLECTION_BEHAVIOR)
        _idle_win.setLevel_(NSStatusWindowLevel)
        _idle_win.orderFrontRegardless()     # never makeKey: the focus stays put
        _idle_shown = True
        if _idle_view is not None:
            _idle_view.setNeedsDisplay_(True)
    except Exception as e:
        _dbg("idle.show.error", err=str(e)[:80])


def _idle_hide():
    global _idle_shown, _idle_drag
    _close_pill_menu()
    _hover.closed()
    _idle_drag = None
    _idle_shown = False
    try:
        _idle_win.orderOut_(None)
    except Exception:
        pass


def _idle_tick():
    """Every animation tick while the idle pill exists: show it when nothing
    else is up, hide it when the recording pill or a toast is, and follow the
    pointer for the menu."""
    global _idle_ticks
    want = _idle_enabled and not _visible and _toast_win is None
    if want and not _idle_shown:
        _idle_show()
    elif not want and _idle_shown:
        _idle_hide()
    if not _idle_shown:
        return
    _idle_ticks += 1
    if _idle_ticks >= 30:            # the same quiet safety net as the pill's
        _idle_ticks = 0
        try:
            _idle_win.setCollectionBehavior_(_OVERLAY_COLLECTION_BEHAVIOR)
        except Exception:
            pass
    if _idle_drag is not None:
        return
    try:
        loc = NSEvent.mouseLocation()
        on_pill = _point_in(_rect(_idle_win.frame()), loc.x, loc.y)
        on_menu = _menu_win is not None and _point_in(_rect(_menu_win.frame()), loc.x, loc.y)
    except Exception:
        return
    if _idle_view is not None:
        _idle_view.set_hot(on_pill or _menu_win is not None)
    if _menu_view is not None:
        _menu_view.track(loc)
    step = _hover.tick(time.monotonic(), on_pill=on_pill, on_menu=on_menu)
    if step == "ask":
        emit("pill_hover")
    elif step == "close":
        _close_pill_menu()


def _idle_on_space_changed():
    """A Space change while no dictation is showing: bring the idle pill onto
    the new Space too. The recording pill's own handling is above, unchanged."""
    if not _idle_shown or _idle_win is None:
        return
    _close_pill_menu()
    _hover.closed()
    try:
        _idle_win.setCollectionBehavior_(_OVERLAY_COLLECTION_BEHAVIOR)
        _idle_win.orderFrontRegardless()
    except Exception as e:
        _dbg("idle.space.error", err=str(e)[:80])


def _open_pill_menu(items):
    """pill_menu: the app's answer to pill_hover. Opened above the idle pill
    only if the pointer is still there."""
    global _menu_win, _menu_view
    if not _idle_shown or _idle_drag is not None or _idle_win is None:
        return
    items = [i for i in (items or []) if isinstance(i, dict) and i.get("action") and i.get("label")][:8]
    if not items:
        return
    try:
        loc = NSEvent.mouseLocation()
        on_pill = _point_in(_rect(_idle_win.frame()), loc.x, loc.y)
    except Exception:
        return
    if not _hover.should_open(on_pill=on_pill, on_menu=False):
        return
    _close_pill_menu()
    h = MENU_PAD * 2 + sum(MENU_CAPTION_ITEM_H if i.get("caption") else MENU_ITEM_H for i in items)
    pill = _rect(_idle_win.frame())
    screen = _screen_at(pill[0] + pill[2] / 2.0, pill[1] + 1.0) or _cursor_screen()
    visible = _rect(screen.visibleFrame()) if screen is not None else pill
    x, y = _ip.menu_origin(pill, MENU_W, h, visible)
    try:
        _menu_win = _new_overlay_window(NSMakeRect(x, y, MENU_W, h))
        _menu_win.setLevel_(NSStatusWindowLevel + 1)
        _menu_win.setOpaque_(False)
        _menu_win.setBackgroundColor_(NSColor.clearColor())
        _menu_win.setHasShadow_(True)
        _menu_win.setCollectionBehavior_(_OVERLAY_COLLECTION_BEHAVIOR)
        _menu_view = PillMenuView.alloc().initWithFrame_(NSMakeRect(0, 0, MENU_W, h))
        _menu_view.set_items(items)
        _menu_win.setContentView_(_menu_view)
        _menu_win.orderFrontRegardless()     # never makeKey: the focus stays put
        _hover.opened()
    except Exception as e:
        _dbg("menu.open.error", err=str(e)[:80])
        _close_pill_menu()


def _close_pill_menu():
    global _menu_win, _menu_view
    if _menu_win is not None:
        try:
            _menu_win.orderOut_(None)
        except Exception:
            pass
    _menu_win = None
    _menu_view = None
    _hover.closed()


def _idle_press():
    global _idle_drag
    try:
        loc = NSEvent.mouseLocation()
        f = _idle_win.frame()
    except Exception:
        return
    _idle_drag = {"mx": loc.x, "my": loc.y, "wx": f.origin.x, "wy": f.origin.y, "moved": False}


def _idle_drag_to():
    if _idle_drag is None:
        return
    try:
        loc = NSEvent.mouseLocation()
    except Exception:
        return
    dx, dy = loc.x - _idle_drag["mx"], loc.y - _idle_drag["my"]
    if not _idle_drag["moved"] and dx * dx + dy * dy < 9:
        return                       # a click, so far
    if not _idle_drag["moved"]:
        _idle_drag["moved"] = True
        _close_pill_menu()
    try:
        _idle_win.setFrameOrigin_(NSMakePoint(_idle_drag["wx"] + dx, _idle_drag["wy"] + dy))
    except Exception:
        pass


def _idle_release():
    """The end of a press on the idle pill: a drag is kept (inside the screen
    it was dropped on, and saved for that screen); a click asks for the menu."""
    global _idle_drag
    drag, _idle_drag = _idle_drag, None
    if drag is None:
        return
    if not drag["moved"]:
        if _hover.ask_now(time.monotonic()):
            emit("pill_hover")
        return
    try:
        f = _rect(_idle_win.frame())
        screen = _screen_at(f[0] + f[2] / 2.0, f[1] + f[3] / 2.0) or _cursor_screen()
        if screen is None:
            return
        x, y = _ip.clamp_origin(f[0], f[1], f[2], f[3], _rect(screen.visibleFrame()))
        _idle_win.setFrameOrigin_(NSMakePoint(x, y))
        key = _screen_key_of(screen)
        anchor = _ip.anchor_of(x, y, _ip.IDLE_W)
        _saved_positions[key] = anchor
        _hover.dropped()
        emit("pill_moved", screen=key, cx=anchor["cx"], y=anchor["y"])
        _dbg("idle.moved", screen=key, cx=anchor["cx"], y=anchor["y"])
    except Exception as e:
        _dbg("idle.drop.error", err=str(e)[:80])


def _answer_pending_quit(yes: bool) -> bool:
    """Answer a quit from outside that is waiting (NSTerminateLater). True if
    there was one. Yes ends this process; no keeps it up."""
    global _terminate_pending
    if not _terminate_pending:
        return False
    _terminate_pending = False
    _dbg("quit.answer", yes=yes)
    NSApplication.sharedApplication().replyToApplicationShouldTerminate_(bool(yes))
    return True


class IdlePillView(NSView):
    """The idle pill: a small, quiet golden capsule. Brighter under the
    pointer. A drag moves it; a click opens the menu."""

    def initWithFrame_(self, frame):
        self = objc.super(IdlePillView, self).initWithFrame_(frame)
        if self:
            self._hot = False
        return self

    def isOpaque(self):
        return False

    def isFlipped(self):
        return True

    def acceptsFirstMouse_(self, event):
        return True

    @objc.python_method
    def set_hot(self, hot):
        hot = bool(hot)
        if hot != self._hot:
            self._hot = hot
            self.setNeedsDisplay_(True)

    def drawRect_(self, rect):
        b = self.bounds()
        NSColor.clearColor().set()
        NSBezierPath.fillRect_(b)
        # A fully clear pixel lets the click through to the window behind;
        # this all-but-invisible fill keeps the whole window a target.
        NSColor.colorWithCalibratedWhite_alpha_(0.0, 0.01).set()
        NSBezierPath.fillRect_(b)
        alpha = 1.0 if self._hot else 0.7
        x = (_ip.IDLE_W - IDLE_CAPSULE_W) / 2.0
        y = (_ip.IDLE_H - IDLE_CAPSULE_H) / 2.0
        r = IDLE_CAPSULE_H / 2.0
        path = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
            NSMakeRect(x, y, IDLE_CAPSULE_W, IDLE_CAPSULE_H), r, r)
        hex_to_ns_color(WAFFLE_BODY).colorWithAlphaComponent_(alpha).set()
        path.fill()
        hex_to_ns_color(WAFFLE_RIM).colorWithAlphaComponent_(alpha).set()
        path.setLineWidth_(1)
        path.stroke()
        # Three pockets, so it still reads as Waffler's.
        hex_to_ns_color(CELL_SHADOW).colorWithAlphaComponent_(alpha).set()
        for i in (-1, 0, 1):
            cx = _ip.IDLE_W / 2.0 + i * 7
            NSBezierPath.fillRect_(NSMakeRect(cx - 1.5, _ip.IDLE_H / 2.0 - 1.5, 3, 3))

    def mouseDown_(self, event):
        _idle_guarded(_idle_press)

    def mouseDragged_(self, event):
        _idle_guarded(_idle_drag_to)

    def mouseUp_(self, event):
        _idle_guarded(_idle_release)


# ── The meeting bar ───────────────────────────────────────────────────
# Its own small panel, apart from the dictation pill, so the two can be on
# screen together: a meeting records while the hotkey still dictates.

MEET_W, MEET_H = 300, 40
MEET_FINISH_W = 66
MEET_MARK_X = _pl.PAD_LEFT                    # the red waffle record mark, where a pill's mark is
MEET_MARK_Y = (MEET_H - _pl.MARK) / 2.0
MEET_TIME_X = MEET_MARK_X + _pl.MARK + 10
MEET_PULSE_TICK_S = 0.1                       # how often the mark is redrawn while it breathes
# Hearing both sides (src/meetings/hearing.py, sent by the app with each
# "meeting" command as "hear"): two short meters after the time, you on top
# in the ink, them under it in gold, as the Meetings page draws its wave. A
# side silent for a long while has a gold track and no fill, one that stopped
# a red track, one not recorded a faint one.
MEET_METER_X = MEET_TIME_X + 54               # after the time ("12:34"; an hour pushes it on)
MEET_METER_W, MEET_METER_H, MEET_METER_GAP = 34.0, 4.0, 3.0
# "Tell them" (src/meeting_notice.py): the note that the meeting is recorded,
# pasted where the person's cursor is in the call (the bar never takes the
# focus) or copied. A quiet capsule beside Finish.
MEET_TELL_W = 78
MEET_TELL_LABEL = "Tell them"
_meet_pulse_timer = None
_meet_pulse_from = 0.0                        # time.monotonic() when this recording's bar came up
_meet_win = None
_meet_view = None
_meet_elapsed = 0
_meet_done = False          # just finished: the bar reads "Writing the notes"
_meet_hear = {"mic": 0.0, "system": 0.0, "states": {"mic": "ok", "system": "ok"}}


def _apply_hear(hear):
    """Take the app's "hear" ({"mic", "system": levels 0..1, "states": {side:
    "ok" | "quiet" | "down" | "missing" | "off"}}). Anything else leaves the
    meters as they were. Never raises."""
    global _meet_hear
    try:
        if not isinstance(hear, dict):
            return
        states = hear.get("states") if isinstance(hear.get("states"), dict) else {}
        out = {"states": {}}
        for side in ("mic", "system"):
            try:
                out[side] = max(0.0, min(1.0, float(hear.get(side) or 0.0)))
            except (TypeError, ValueError):
                out[side] = 0.0
            st = states.get(side)
            out["states"][side] = st if st in ("ok", "quiet", "down", "missing", "off") else "ok"
        _meet_hear = out
    except Exception:
        pass


def _meet_tell_x():
    return MEET_W - MEET_FINISH_W - 6 - 6 - MEET_TELL_W


def _draw_meters(x, mid):
    """The two meters, their tops at mid - (MEET_METER_H + gap/2). After an
    hour the time is longer: they get shorter, never under Tell them."""
    h, g = MEET_METER_H, MEET_METER_GAP
    w = min(MEET_METER_W, _meet_tell_x() - 10 - x)
    if w < 14:
        return
    for i, (side, ink) in enumerate((("mic", "#F4F0EA"), ("system", "#E8C267"))):
        y = mid - h - g / 2.0 if i == 0 else mid + g / 2.0
        state = _meet_hear["states"].get(side, "ok")
        track = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(NSMakeRect(x, y, w, h), h / 2.0, h / 2.0)
        if state == "quiet":
            hex_to_ns_color("#E8C267").colorWithAlphaComponent_(0.55).set()
        elif state in ("down", "missing"):
            hex_to_ns_color(_pl.RED).colorWithAlphaComponent_(0.85).set()
        elif state == "off":
            NSColor.colorWithCalibratedWhite_alpha_(1.0, 0.07).set()
        else:
            NSColor.colorWithCalibratedWhite_alpha_(1.0, 0.14).set()
        track.fill()
        if state != "ok":
            continue
        level = _meet_hear.get(side, 0.0)
        fill_w = max(h, min(w, w * (level ** 0.8)))
        if level < 0.04:
            continue
        hex_to_ns_color(ink).set()
        NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(NSMakeRect(x, y, fill_w, h), h / 2.0, h / 2.0).fill()


def _meet_clock(seconds):
    s = max(0, int(seconds))
    if s >= 3600:
        return f"{s // 3600}:{(s // 60) % 60:02d}:{s % 60:02d}"
    return f"{s // 60}:{s % 60:02d}"


def _meet_mark_alpha():
    """How solid the red mark is now: it breathes slowly, and stands still
    for people who asked macOS for less motion."""
    return _pl.record_pulse(time.monotonic() - _meet_pulse_from, still=_reduce_motion())


class MeetingBarView(NSView):
    """A dark capsule: the red waffle record mark, the time, Finish."""

    def isOpaque(self):
        return False

    def isFlipped(self):
        return True

    def acceptsFirstMouse_(self, event):
        return True

    def drawRect_(self, rect):
        b = self.bounds()
        NSColor.clearColor().set()
        NSBezierPath.fillRect_(b)
        r = MEET_H / 2.0
        body = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
            NSMakeRect(0.5, 0.5, MEET_W - 1, MEET_H - 1), r, r)
        hex_to_ns_color("#14110F").set()
        body.fill()
        NSColor.colorWithCalibratedWhite_alpha_(1.0, 0.14).set()
        body.setLineWidth_(1)
        body.stroke()
        if _meet_done:
            # Finished: a gold tick and "Writing the notes", nothing to press,
            # in the middle of the bar.
            done_attrs = {NSFontAttributeName: NSFont.systemFontOfSize_(13),
                          NSForegroundColorAttributeName: hex_to_ns_color("#FDFCFB")}
            said = NSAttributedString.alloc().initWithString_attributes_("Writing the notes", done_attrs)
            left = max(17.0, (MEET_W - (21 + said.size().width)) / 2.0)
            tick = NSBezierPath.bezierPath()
            tick.moveToPoint_((left, MEET_H / 2.0 + 0.5))
            tick.lineToPoint_((left + 4, MEET_H / 2.0 + 4.5))
            tick.lineToPoint_((left + 11, MEET_H / 2.0 - 4))
            tick.setLineWidth_(1.8)
            tick.setLineCapStyle_(1)
            tick.setLineJoinStyle_(1)
            hex_to_ns_color("#E8C86C").set()
            tick.stroke()
            said.drawAtPoint_((left + 21, (MEET_H - said.size().height) / 2.0))
            return
        # recording now: the waffle record mark, in red
        _draw_record_mark(MEET_MARK_X, MEET_MARK_Y, _pl.MARK, recording=True, alpha=_meet_mark_alpha())
        # the time
        try:
            font = NSFont.monospacedDigitSystemFontOfSize_weight_(14, 0.0)
        except Exception:
            font = NSFont.systemFontOfSize_(14)
        time_attrs = {NSFontAttributeName: font,
                      NSForegroundColorAttributeName: hex_to_ns_color("#FDFCFB")}
        text = NSAttributedString.alloc().initWithString_attributes_(_meet_clock(_meet_elapsed), time_attrs)
        text.drawAtPoint_((MEET_TIME_X, (MEET_H - text.size().height) / 2.0))
        # hearing you, hearing them: two short meters after the time
        try:
            _draw_meters(max(MEET_METER_X, MEET_TIME_X + text.size().width + 12), MEET_H / 2.0)
        except Exception as e:
            _dbg("meeting.meters.error", err=str(e)[:80])
        # Tell them: a quiet capsule, a hairline round it
        try:
            tx = _meet_tell_x()
            tell = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                NSMakeRect(tx + 0.5, 6.5, MEET_TELL_W - 1, MEET_H - 13), (MEET_H - 13) / 2.0, (MEET_H - 13) / 2.0)
            NSColor.colorWithCalibratedWhite_alpha_(1.0, 0.06).set()
            tell.fill()
            NSColor.colorWithCalibratedWhite_alpha_(1.0, 0.18).set()
            tell.setLineWidth_(1)
            tell.stroke()
            tell_attrs = {NSFontAttributeName: NSFont.systemFontOfSize_weight_(12, 0.23),
                          NSForegroundColorAttributeName: hex_to_ns_color("#F4F0EA")}
            words = NSAttributedString.alloc().initWithString_attributes_(MEET_TELL_LABEL, tell_attrs)
            words.drawAtPoint_((tx + (MEET_TELL_W - words.size().width) / 2.0, (MEET_H - words.size().height) / 2.0))
        except Exception as e:
            _dbg("meeting.tell.error", err=str(e)[:80])
        # Finish
        fx = MEET_W - MEET_FINISH_W - 6
        pill = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
            NSMakeRect(fx, 6, MEET_FINISH_W, MEET_H - 12), (MEET_H - 12) / 2.0, (MEET_H - 12) / 2.0)
        hex_to_ns_color("#F4F0EA").set()
        pill.fill()
        label_attrs = {NSFontAttributeName: NSFont.boldSystemFontOfSize_(12),
                       NSForegroundColorAttributeName: hex_to_ns_color("#12100E")}
        label = NSAttributedString.alloc().initWithString_attributes_("Finish", label_attrs)
        label.drawAtPoint_((fx + (MEET_FINISH_W - label.size().width) / 2.0,
                            (MEET_H - label.size().height) / 2.0))

    def pulseTick_(self, timer):
        # Only the mark is redrawn: the time and Finish are as they were.
        self.setNeedsDisplayInRect_(NSMakeRect(MEET_MARK_X - 1, MEET_MARK_Y - 1, _pl.MARK + 2, _pl.MARK + 2))

    def mouseDown_(self, event):
        try:
            x = self.convertPoint_fromView_(event.locationInWindow(), None).x
            if not _meet_done and x >= MEET_W - MEET_FINISH_W - 10:
                emit("meeting_finish")
            elif not _meet_done and _meet_tell_x() - 2 <= x < MEET_W - MEET_FINISH_W - 10:
                emit("meeting_notice")              # Tell them: the app pastes or copies the note
        except Exception as e:
            _dbg("meeting.click.error", err=str(e)[:80])


def _meeting_origin():
    """Top centre of the main screen, just under the menu bar."""
    screen = NSScreen.mainScreen() or NSScreen.screens()[0]
    vf = screen.visibleFrame()
    return vf.origin.x + (vf.size.width - MEET_W) / 2.0, vf.origin.y + vf.size.height - MEET_H - 10


def _meet_pulse(on):
    """Start or stop the timer that lets the red mark breathe. It runs only
    while a meeting is being recorded and the bar shows it, and not at all
    with Reduce Motion."""
    global _meet_pulse_timer, _meet_pulse_from
    if on and _meet_view is not None and not _reduce_motion():
        if _meet_pulse_timer is None:
            _meet_pulse_from = time.monotonic()
            _meet_pulse_timer = NSTimer.timerWithTimeInterval_target_selector_userInfo_repeats_(
                MEET_PULSE_TICK_S, _meet_view, "pulseTick:", None, True)
            NSRunLoop.mainRunLoop().addTimer_forMode_(_meet_pulse_timer, NSRunLoopCommonModes)
        return
    if _meet_pulse_timer is not None:
        try:
            _meet_pulse_timer.invalidate()
        except Exception:
            pass
        _meet_pulse_timer = None


def _apply_meeting(cmd):
    global _meet_win, _meet_view, _meet_elapsed, _meet_done
    on = bool(cmd.get("on"))
    _meet_done = on and bool(cmd.get("done"))
    if not on:
        _meet_pulse(False)
        if _meet_win is not None:
            _meet_win.orderOut_(None)
        return
    _meet_elapsed = float(cmd.get("elapsed", 0.0) or 0.0)
    _apply_hear(cmd.get("hear"))
    if _meet_win is None:
        _meet_win = _new_overlay_window(NSMakeRect(0, 0, MEET_W, MEET_H))
        _meet_win.setLevel_(NSStatusWindowLevel)
        _meet_win.setOpaque_(False)
        _meet_win.setBackgroundColor_(NSColor.clearColor())
        _meet_win.setHasShadow_(True)
        _meet_win.setIgnoresMouseEvents_(False)
        _meet_win.setCollectionBehavior_(_OVERLAY_COLLECTION_BEHAVIOR)
        _meet_view = MeetingBarView.alloc().initWithFrame_(NSMakeRect(0, 0, MEET_W, MEET_H))
        _meet_win.setContentView_(_meet_view)
    if not _meet_win.isVisible():
        x, y = _meeting_origin()
        _meet_win.setFrameOrigin_((x, y))
        _meet_win.orderFrontRegardless()
        # A message that is up where the bar has just appeared steps aside.
        if _toast_win is not None:
            f = _toast_win.frame()
            tx, ty = _clear_of_meeting(f.origin.x, f.origin.y, f.size.width)
            if (tx, ty) != (f.origin.x, f.origin.y):
                _toast_win.setFrameOrigin_((tx, ty))
    _meet_pulse(not _meet_done)
    _meet_view.setNeedsDisplay_(True)


class PillMenuView(NSView):
    """The idle pill's menu: one line per item, the one under the pointer
    lit. A click on an enabled line sends pill_action and closes the menu."""

    def initWithFrame_(self, frame):
        self = objc.super(PillMenuView, self).initWithFrame_(frame)
        if self:
            self._items = []
            self._rows = []      # (top, height, item)
            self._hot = -1
        return self

    def isOpaque(self):
        return False

    def isFlipped(self):
        return True

    def acceptsFirstMouse_(self, event):
        return True

    @objc.python_method
    def set_items(self, items):
        self._items = list(items)
        self._rows = []
        top = MENU_PAD
        for it in self._items:
            h = MENU_CAPTION_ITEM_H if it.get("caption") else MENU_ITEM_H
            self._rows.append((top, h, it))
            top += h
        self.setNeedsDisplay_(True)

    @objc.python_method
    def _row_at(self, y):
        for i, (top, h, _it) in enumerate(self._rows):
            if top <= y < top + h:
                return i
        return -1

    @objc.python_method
    def track(self, global_loc):
        """Light the line under the pointer (global coordinates)."""
        try:
            f = self.window().frame()
            y = f.size.height - (global_loc.y - f.origin.y)
            inside = 0 <= global_loc.x - f.origin.x < f.size.width
            hot = self._row_at(y) if inside else -1
        except Exception:
            hot = -1
        if hot != self._hot:
            self._hot = hot
            self.setNeedsDisplay_(True)

    def drawRect_(self, rect):
        try:
            self._draw_menu()
        except Exception as e:
            print(f"[overlay_mac] PillMenuView.drawRect_ failed: {e}", file=sys.stderr, flush=True)

    @objc.python_method
    def _draw_menu(self):
        b = self.bounds()
        w, h = b.size.width, b.size.height
        NSColor.clearColor().set()
        NSBezierPath.fillRect_(b)
        bg = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
            NSMakeRect(0.5, 0.5, w - 1, h - 1), 10, 10)
        hex_to_ns_color(MENU_BG).colorWithAlphaComponent_(0.97).set()
        bg.fill()
        hex_to_ns_color(MENU_RING).set()
        bg.setLineWidth_(1)
        bg.stroke()
        para = NSMutableParagraphStyle.alloc().init()
        para.setLineBreakMode_(4)    # NSLineBreakByTruncatingTail
        for i, (top, rh, it) in enumerate(self._rows):
            on = bool(it.get("enabled", True))
            if i == self._hot and on:
                hot = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                    NSMakeRect(MENU_PAD, top, w - 2 * MENU_PAD, rh), 6, 6)
                hex_to_ns_color(MENU_HOT).set()
                hot.fill()
            text_top = top + (rh - 15) / 2.0
            if it.get("caption"):
                cap = {NSFontAttributeName: NSFont.systemFontOfSize_(9),
                       NSForegroundColorAttributeName: hex_to_ns_color(MENU_CAPTION),
                       NSParagraphStyleAttributeName: para}
                NSAttributedString.alloc().initWithString_attributes_(
                    str(it["caption"]), cap).drawInRect_(NSMakeRect(14, top + 4, w - 28, 12))
                text_top = top + 16
            attrs = {NSFontAttributeName: NSFont.systemFontOfSize_(12),
                     NSForegroundColorAttributeName: hex_to_ns_color(MENU_TEXT if on else MENU_TEXT_OFF),
                     NSParagraphStyleAttributeName: para}
            NSAttributedString.alloc().initWithString_attributes_(
                str(it["label"]), attrs).drawInRect_(NSMakeRect(14, text_top, w - 28, 16))

    def mouseDown_(self, event):
        loc = event.locationInWindow()
        y = self.bounds().size.height - loc.y
        i = self._row_at(y)
        if i < 0:
            return
        it = self._rows[i][2]
        if not it.get("enabled", True):
            return
        emit("pill_action", action=str(it["action"]))
        _close_pill_menu()


# ── Stdin reader (background thread) ─────────────────────────────────

def _stdin_reader():
    """Read JSON commands from stdin and push them onto the queue.

    v3.14.68 — uses sys.stdin.buffer.readline() (raw BufferedReader) instead
    of iterating sys.stdin. The TextIOWrapper iteration protocol does internal
    read-ahead that could hold a short {"type":"show"}\\n line in a CPython
    buffer for hundreds of milliseconds while waiting for a full block — most
    visibly during macOS Space transitions, where the subprocess's runloop is
    also throttled. Going through the raw buffered reader makes each command
    available the instant its terminating newline arrives in the pipe.
    """
    try:
        while True:
            raw = sys.stdin.buffer.readline()
            if not raw:
                break  # EOF (parent closed stdin)
            try:
                line = raw.decode("utf-8", errors="replace").strip()
            except Exception:
                continue
            if not line:
                continue
            try:
                cmd = json.loads(line)
                _cmd_queue.put(cmd)
                if cmd.get("type") not in _UNLOGGED_COMMANDS:
                    _dbg("stdin.cmd", type=cmd.get("type"),
                         depth=_cmd_queue.qsize(),
                         gen=cmd.get("gen", ""))
            except json.JSONDecodeError:
                pass
    except Exception as e:
        _dbg("stdin.error", err=str(e)[:80])
    # stdin closed — signal quit
    _cmd_queue.put({"type": "quit"})


# ── Main ──────────────────────────────────────────────────────────────

def main():
    global _g_window, _g_view, _waffle_x, _waffle_y

    # Background stdin reader
    threading.Thread(target=_stdin_reader, daemon=True, name="StdinReader").start()

    # NSApplication
    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(AppKit.NSApplicationActivationPolicyAccessory)
    global _app_delegate
    _app_delegate = OverlayAppDelegate.alloc().init()  # strong ref: PyObjC would free it
    app.setDelegate_(_app_delegate)

    # Initial position — full multi-monitor / dock-on-side handling lives
    # in _compute_overlay_position(). This is just a launch-time best
    # guess; the show dispatcher recomputes on every show so the overlay
    # always follows the user's cursor across displays.
    _waffle_x, _waffle_y = _compute_overlay_position(verbose=True)

    # Create NSWindow (borderless)
    # A non-activating panel, so a click on ■ or X leaves the user's app in
    # front (the paste after ■ goes there).
    _g_window = _new_overlay_window(NSMakeRect(_waffle_x, _waffle_y, WIN_W, WIN_H))
    # NSStatusWindowLevel (25) sits above another app's full-screen window;
    # NSFloatingWindowLevel (3) is below it, which is why the overlay went
    # missing whenever the active app was in macOS full-screen mode.
    _g_window.setLevel_(NSStatusWindowLevel)
    _g_window.setOpaque_(False)
    _g_window.setBackgroundColor_(NSColor.clearColor())
    _g_window.setHasShadow_(True)
    _g_window.setIgnoresMouseEvents_(False)
    # FullScreenAuxiliary lets the window be drawn on a full-screen Space —
    # without it macOS keeps the window in the original Space and you only
    # see the overlay if you Mission-Control back out of full-screen.
    # v3.14.68 — use the single _OVERLAY_COLLECTION_BEHAVIOR constant so the
    # creation site, _refresh_overlay_space_membership, and _reassert
    # can't drift out of sync (the previous code repeated the bitmask three
    # times). Stationary was dropped here too — see the constant's docstring.
    _g_window.setCollectionBehavior_(_OVERLAY_COLLECTION_BEHAVIOR)

    # Create custom view
    _g_view = WaffleView.alloc().initWithFrame_(NSMakeRect(0, 0, WIN_W, WIN_H))
    _g_window.setContentView_(_g_view)

    # Animation + command-drain timer (50 ms = 20 fps).
    #
    # v3.14.68 — runs in NSRunLoopCommonModes, not NSDefaultRunLoopMode.
    # Critical reason: during a trackpad Space swipe, the WindowServer puts
    # non-foreground accessory apps' runloops into a *tracking* mode
    # (similar to NSEventTrackingRunLoopMode). NSTimers scheduled in
    # NSDefaultRunLoopMode do NOT fire while the loop is in tracking mode,
    # which meant the previous code stopped processing the command queue
    # (and the heartbeat) for the entire duration of the swipe. A show
    # command queued mid-swipe sat undelivered until the swipe ended — by
    # which point the user had already swiped past, and the show would
    # land on the wrong Space. CommonModes makes the timer fire across
    # all the standard runloop modes, so the queue keeps draining.
    timer = NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
        0.05, _g_view, b"animTick:", None, True
    )
    NSRunLoop.mainRunLoop().addTimer_forMode_(timer, NSRunLoopCommonModes)
    _dbg("main.timer_scheduled", mode="NSRunLoopCommonModes", interval=0.05)

    # v3.14.51 — Space-change observer.
    # Subscribes to NSWorkspaceActiveSpaceDidChangeNotification so that
    # the moment the user finishes a trackpad swipe (or hits Ctrl+Arrow),
    # we immediately re-set CanJoinAllSpaces and re-order the overlay
    # front on the new Space. Without this, the only thing that fired
    # on a Space change was the 250 ms heartbeat — and within a swipe
    # storm (3+ Spaces in 2 s), some Spaces missed the heartbeat's
    # narrow re-assert window. Holding a strong reference to the
    # observer on the module-level _space_observer name so it isn't
    # garbage-collected after main() returns from the registration call.
    global _space_observer  # noqa: PLW0603 — module-level singleton by design
    _space_observer = SpaceChangeObserver.alloc().init()
    NSWorkspace.sharedWorkspace().notificationCenter().addObserver_selector_name_object_(
        _space_observer,
        b"spaceDidChange:",
        "NSWorkspaceActiveSpaceDidChangeNotification",
        None,
    )

    # Start hidden; the parent will send {"type": "show"} when ready
    _g_window.orderOut_(None)

    emit("ready")
    app.run()


if __name__ == "__main__":
    main()
