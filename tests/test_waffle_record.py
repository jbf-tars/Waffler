"""The record mark: one flat mark from one file, and the live dot.

The new look (Waffler new look/the-look.md, rule 10) replaces the shaded
waffle inside the window with a flat mark: a honey circle with a plain
microphone, kept behind ONE file name, ui/mark.svg, so the final logo can be
swapped in by replacing that file. While Waffler records, the mark gives way
to the live dot, the only place the recording red is used (rule 4).

  * the page (ui/components.css .wrec, ui/icons.js mark()): the top bar,
    Home's "Record a meeting", About, the toast, setup; and the dictation's
    own signs of recording (the status, Home's live strip, setup's chip);
  * the Meetings tab (ui/meetings-app, built from natter-notes): New
    recording, Add more, Finish, and the meeting being recorded in the list.

The meeting bar and the menu bar are drawn natively (src/pill.py) and keep
their waffle until the final logo is chosen; those tests are unchanged.
No behaviour changed: the names a screen reader says, the keys and what a
press does are as they were.
"""
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "src"))

from test_ui_logic import _css_rules_of, code_only, read  # noqa: E402

GOLD, GOLD_GRID = "#E8C267", "#B8892F"
SHEETS = ("tokens.css", "components.css", "style.css", "setup.css", "meetings.css")


def _rules(name, selector_part):
    return [(s, d) for s, d in _css_rules_of(name) if selector_part in s]


def _pockets(decls):
    """(x%, y%, size%) of every pocket a rule draws."""
    return [(float(x), float(y), float(w))
            for x, y, w in re.findall(r"var\(--wrec-c\)\s+([\d.]+)%\s+([\d.]+)%\s*/\s*([\d.]+)%\s+[\d.]+%\s+no-repeat", decls)]


# ── one mark, one file ───────────────────────────────────────────────────────

MARK = "mark.svg"


def test_the_mark_is_one_flat_file():
    svg = read(MARK)
    assert svg.lstrip().startswith("<svg") and "#F0C24B" in svg       # honey
    assert "gradient" not in svg and "filter" not in svg and "<image" not in svg
    icons = code_only(read("icons.js"))
    assert icons.count("'mark.svg'") == 1, "the file is named once"
    assert "kind === 'logo' ? mark(size)" in icons                      # every [data-waffle="logo"] slot
    comp = code_only(read("components.css"))
    assert comp.count('url("mark.svg")') == 1
    assert "WI.mark(22)" in code_only(read("app.js"))                   # the toast
    # Nothing in the window loads the old shaded picture.
    for name in ("index.html", "app.js", "style.css", "components.css", "setup.css", "meetings.css"):
        assert "logo-icon.png" not in read(name), name


def test_the_record_control_wears_the_mark_and_recording_is_the_live_dot():
    rules = dict((s, d) for s, d in _css_rules_of("components.css"))
    rest = rules[".wrec"]
    assert 'url("mark.svg")' in rest and "border-radius: 50%" in rest
    live = rules[".wrec.is-rec,\n.is-on > .wrec"] if ".wrec.is-rec,\n.is-on > .wrec" in rules else \
        next(d for s, d in _css_rules_of("components.css") if s.startswith(".wrec.is-rec") and "is-on" in s)
    assert "var(--rec)" in live and "mark.svg" not in live


@pytest.mark.parametrize("selector", [
    ".status.listening .status-dot",
    ".status.recording .status-dot",
    '.j-live[data-state="listening"] .j-live-dot',
    ".ob-recchip:not(.ob-recchip-honey):not(.ob-recchip-off) i",
    ".dot-rec",
])
def test_a_dictation_being_recorded_shows_the_live_dot(selector):
    dots = [d for s, d in _css_rules_of("components.css")
            if selector in " ".join(s.split()) and "background: var(--rec)" in d]
    assert dots and "width: 8px" in dots[0] and "border-radius: 50%" in dots[0], selector


def test_the_live_dot_breathes_only_for_people_who_have_not_asked_for_less_motion():
    css = code_only(read("components.css"))
    media = css[css.index("@media (prefers-reduced-motion: no-preference)"):]
    assert "animation: wrec-pulse 2.4s ease-in-out infinite;" in media[:media.index("}")]
    assert css.count("animation: wrec-pulse") == 1
    frames = css[css.index("@keyframes wrec-pulse"):][:120]
    assert "opacity: 1" in frames and "transform" not in frames         # it fades; nothing moves
    assert "animation-iteration-count: 1 !important" in code_only(read("style.css"))


def test_the_recording_red_is_only_the_live_dot():
    for name in SHEETS:
        for sel, decls in _css_rules_of(name):
            if "var(--rec)" in decls:
                ok = ("wrec" in sel or "status-dot" in sel or "j-live-dot" in sel or "dot-rec" in sel
                      or "ob-recchip" in sel)
                assert ok, f"{name}: {sel} uses the recording red outside the live dot"
    html = read("index.html")
    for gone in ("j-rec-dot", "j-rec-stop", "mt-dot ", "mt-rec", "mt-live"):
        assert gone not in html and gone not in read("meetings.css") and gone not in read("meetings.js"), gone


# ── Home's Record a meeting ──────────────────────────────────────────────────

def test_homes_button_wears_the_mark_and_says_what_it_always_said():
    html = read("index.html")
    button = html[html.index('<button type="button" class="j-rec" id="jRecord"'):]
    button = button[:button.index("</button>")]
    assert 'aria-label="Record a meeting"' in button and button.count("<span") == 3
    assert '<span class="wrec j-rec-mark" aria-hidden="true"></span>' in button
    assert '<span class="j-rec-label" id="jRecordLabel">Record a meeting</span>' in button
    src = code_only(read("meetings.js"))
    assert "jr.classList.toggle('is-on', !!s.recording);" in src         # .is-on > .wrec: the live dot
    assert "jr.setAttribute('aria-label', s.recording ? 'Finish the meeting and write the notes' : 'Record a meeting');" in src
    assert "$('jRecordLabel').textContent = s.recording ? 'Finish' : 'Record a meeting';" in src
    assert "$('jRecord').addEventListener('click', toggle);" in src


def test_homes_button_is_the_one_honey_action_and_does_not_turn_red():
    rules = {}
    for sel, decls in _css_rules_of("meetings.css"):
        rules.setdefault(sel, decls)            # the first rule, not a narrow window's
    assert "background: var(--btn-pri-bg)" in rules[".j-rec"]
    assert "background: var(--btn-pri-fg)" in rules[".j-rec .wrec"]     # an ink dot on honey
    assert "background: var(--rec)" in rules[".j-rec.is-on > .wrec"]    # the live dot while it records
    assert "danger-solid" not in code_only(read("meetings.css")).split("/* Ask. */")[0].split(".j-rec {")[1]


def test_the_other_states_keep_their_dots():
    comp = code_only(read("components.css"))
    assert re.search(r"\.status\.idle \.status-dot,\s*\.status\.done \.status-dot \{ background: var\(--ok\);", comp)
    assert re.search(r"\.status\.processing \.status-dot,\s*\.status\.not-sent \.status-dot \{ background: var\(--honey\); \}", comp)
    style = code_only(read("style.css"))
    assert '.j-live[data-state="processing"] .j-live-dot { background: var(--honey);' in style
    assert '.j-live[data-state="paused"] .j-live-dot { background: var(--muted);' in style


# ── the meeting bar and the menu bar (src/pill.py, src/overlay_process.py, app.py) ──

MAC = (ROOT / "src" / "overlay_process.py").read_text(encoding="utf-8")
WIN = (ROOT / "src" / "overlay_process_windows.py").read_text(encoding="utf-8")
APP = (ROOT / "app.py").read_text(encoding="utf-8")


def test_the_numbers_of_the_mark_gold_at_rest_red_while_recording():
    import pill
    gold, red = pill.record_mark(22), pill.record_mark(22, recording=True)
    assert (gold.body, gold.cell) == (GOLD, GOLD_GRID) == (pill.GOLD, pill.REC_GOLD_GRID)
    assert (red.body, red.cell) == (pill.RED, pill.REC_RED_GRID) == ("#F0624F", "#A8322A")
    assert gold.pockets == red.pockets and gold.radius == red.radius      # the SAME waffle
    assert len(gold.pockets) == 16 and gold.radius == pytest.approx(22 * 0.27)
    xs = sorted({x for x, _, _ in gold.pockets})
    side = gold.pockets[0][2]
    assert len(xs) == 4 and xs[0] == pytest.approx(22 * 3 / 24) and side == pytest.approx(22 * 3 / 24)
    assert xs[-1] + side == pytest.approx(22 - xs[0]), "the same rim on every side"
    for a, b in zip(xs, xs[1:]):
        assert b - (a + side) == pytest.approx(22 * 2 / 24)             # the ridge between two pockets
    # Any size: Home's is the same drawing, larger.
    big = pill.record_mark(30)
    assert [round(v / 30, 6) for v in big.pockets[5]] == [round(v / 22, 6) for v in gold.pockets[5]]


def test_the_red_mark_breathes_slowly_and_stands_still_on_request():
    import pill
    assert pill.REC_PULSE_S >= 2.0 and 0.6 <= pill.REC_PULSE_LOW < 1.0     # slow, and soft: never near gone
    assert pill.record_pulse(0) == pytest.approx(1.0)
    assert pill.record_pulse(pill.REC_PULSE_S / 2) == pytest.approx(pill.REC_PULSE_LOW)
    assert pill.record_pulse(pill.REC_PULSE_S * 3) == pytest.approx(1.0)
    values = [pill.record_pulse(t / 10.0) for t in range(0, 100)]
    assert min(values) >= pill.REC_PULSE_LOW - 1e-9 and max(values) <= 1.0 + 1e-9
    assert all(pill.record_pulse(t / 10.0, still=True) == 1.0 for t in range(0, 50))


def test_the_meeting_bar_shows_the_red_waffle_the_time_and_finish():
    bar = MAC[MAC.index("class MeetingBarView(NSView):"):MAC.index("def _meeting_origin():")]
    assert "_draw_record_mark(MEET_MARK_X, MEET_MARK_Y, _pl.MARK, recording=True, alpha=_meet_mark_alpha())" in bar
    assert "bezierPathWithOvalInRect_" not in bar, "no red dot"
    assert "_meet_clock(_meet_elapsed)" in bar and "MEET_TIME_X" in bar          # the time stays beside it
    assert '"Finish"' in bar and '"Writing the notes"' in bar
    assert 'if not _meet_done and x >= MEET_W - MEET_FINISH_W - 10:' in bar and 'emit("meeting_finish")' in bar
    draw = MAC[MAC.index("def _draw_record_mark("):MAC.index("class WaffleView(NSView):")]
    assert "_pl.record_mark(size, recording)" in draw and "for px, py, side in mark.pockets:" in draw
    assert not re.search(r"#[0-9A-Fa-f]{6}", draw), "its colours are src/pill.py's"


def test_the_bars_mark_breathes_only_while_recording_and_never_with_reduce_motion():
    alpha = MAC[MAC.index("def _meet_mark_alpha():"):MAC.index("class MeetingBarView(NSView):")]
    assert "_pl.record_pulse(time.monotonic() - _meet_pulse_from, still=_reduce_motion())" in alpha
    pulse = MAC[MAC.index("def _meet_pulse(on):"):MAC.index("def _apply_meeting(cmd):")]
    assert "if on and _meet_view is not None and not _reduce_motion():" in pulse
    assert "_meet_pulse_timer.invalidate()" in pulse
    apply = MAC[MAC.index("def _apply_meeting(cmd):"):MAC.index("class PillMenuView(NSView):")]
    off = apply[:apply.index("_meet_elapsed = float(")]
    assert "_meet_pulse(False)" in off                                    # the bar is gone: nothing ticks
    assert "_meet_pulse(not _meet_done)" in apply                         # nor while it says "Writing the notes"
    # Only the mark is redrawn on a tick, not the whole bar.
    assert "self.setNeedsDisplayInRect_(NSMakeRect(MEET_MARK_X - 1, MEET_MARK_Y - 1, _pl.MARK + 2, _pl.MARK + 2))" in MAC


def test_windows_has_no_meeting_bar_so_no_dot_to_replace():
    assert '"meeting"' not in WIN and "MeetingBar" not in WIN
    assert "The meeting bar (Mac)" in (ROOT / "src" / "overlay.py").read_text(encoding="utf-8")


@pytest.mark.skipif(sys.platform != "darwin", reason="draws with AppKit")
def test_the_bar_really_draws_a_red_waffle_at_22_points():
    """The real view, drawn off screen (no window): the mark's body and its
    pockets come out in the two reds, where the numbers say they are."""
    pytest.importorskip("AppKit")
    code = r"""
import sys, json
sys.path.insert(0, %r)
import AppKit
from AppKit import NSBitmapImageRep, NSGraphicsContext, NSMakeRect
import overlay_process as op, pill as pl
AppKit.NSApplication.sharedApplication()
S = 4
rep = NSBitmapImageRep.alloc().initWithBitmapDataPlanes_pixelsWide_pixelsHigh_bitsPerSample_samplesPerPixel_hasAlpha_isPlanar_colorSpaceName_bytesPerRow_bitsPerPixel_(
    None, op.MEET_W * S, op.MEET_H * S, 8, 4, True, False, AppKit.NSCalibratedRGBColorSpace, 0, 0)
rep.setSize_((op.MEET_W, op.MEET_H))
op._meet_elapsed, op._meet_done = 754, False
op._meet_mark_alpha = lambda: 1.0
view = op.MeetingBarView.alloc().initWithFrame_(NSMakeRect(0, 0, op.MEET_W, op.MEET_H))
ctx = NSGraphicsContext.graphicsContextWithBitmapImageRep_(rep)
flipped = NSGraphicsContext.graphicsContextWithCGContext_flipped_(ctx.CGContext(), True)
NSGraphicsContext.saveGraphicsState(); NSGraphicsContext.setCurrentContext_(flipped)
t = AppKit.NSAffineTransform.transform(); t.translateXBy_yBy_(0, op.MEET_H); t.scaleXBy_yBy_(1.0, -1.0); t.concat()
view.drawRect_(NSMakeRect(0, 0, op.MEET_W, op.MEET_H))
NSGraphicsContext.restoreGraphicsState()
def at(x, y):
    c = rep.colorAtX_y_(int(x * S), int(y * S))
    return [round(c.redComponent() * 255), round(c.greenComponent() * 255), round(c.blueComponent() * 255)]
m = pl.record_mark(pl.MARK, True)
px, py, side = m.pockets[5]
ox, oy = op.MEET_MARK_X, op.MEET_MARK_Y
print(json.dumps({"pocket": at(ox + px + side / 2, oy + py + side / 2),
                  "ridge": at(ox + px + side + (pl.MARK * 1 / 24), oy + py + side / 2),
                  "outside": at(ox + pl.MARK + 5, oy + pl.MARK / 2), "body": m.body, "cell": m.cell}))
""" % str(ROOT / "src")
    import json, os, tempfile
    env = dict(os.environ, WAFFLER_DATA_DIR=tempfile.mkdtemp(prefix="waffler-test-mark-"))
    done = subprocess.run([sys.executable, "-W", "ignore", "-c", code], capture_output=True, text=True, timeout=120, env=env)
    assert done.returncode == 0, done.stderr[-800:]
    got = json.loads(done.stdout.strip().splitlines()[-1])
    rgb = lambda h: [int(h[i:i + 2], 16) for i in (1, 3, 5)]            # noqa: E731
    near = lambda a, b: all(abs(x - y) <= 14 for x, y in zip(a, b))     # noqa: E731
    assert near(got["pocket"], rgb(got["cell"])), got
    assert near(got["ridge"], rgb(got["body"])), got
    assert near(got["outside"], rgb("#14110F")), got                    # the bar itself, not a red disc


def test_the_menu_bar_shows_the_red_waffle_and_the_time_not_a_dot():
    clock = APP[APP.index("def _meeting_clock():"):APP.index("def _dictations_for_ask(")]
    assert "\\u25cf" not in clock and "\u25cf" not in clock and "●" not in clock
    assert "set_title(clock)" in clock and 'set_title("", on=False)' in clock
    assert "set_bar(True, s)" in clock and "set_bar(True, 0, done=True)" in clock      # the bar, as before
    image = APP[APP.index("def _record_mark_image("):APP.index("def _menubar_show_recording(")]
    assert "_pill.record_mark(size, recording=True)" in image and "image.setTemplate_(False)" in image


class _Button:
    def __init__(self, image="waffle-template"):
        self._image, self.title, self.set = image, None, []

    def image(self):
        return self._image

    def setImage_(self, image):
        self._image = image
        self.set.append(image)

    def setTitle_(self, title):
        self.title = title


class _Item:
    def __init__(self, button):
        self._button = button

    def button(self):
        return self._button


def _menubar(image_fn):
    part = APP[APP.index("def _menubar_show_recording("):APP.index("def _meeting_clock():")]
    ns = {"_menubar_plain_image": None, "_record_mark_image": image_fn}
    exec(part, ns)
    return ns


def test_the_menu_bar_icon_is_the_red_waffle_while_recording_and_comes_back_after():
    ns = _menubar(lambda: "red-waffle")
    button = _Button()
    show = ns["_menubar_show_recording"]
    show(_Item(button), True, "0:01")
    show(_Item(button), True, "0:02")
    assert button.image() == "red-waffle" and button.set == ["red-waffle"], "set once, not every second"
    assert button.title == " 0:02"
    show(_Item(button), False)
    assert button.image() == "waffle-template" and button.title == ""
    show(_Item(button), False)                                            # twice is harmless
    assert button.image() == "waffle-template" and ns["_menubar_plain_image"] is None


def test_the_menu_bar_still_shows_the_time_if_the_mark_cannot_be_drawn():
    def broken():
        raise RuntimeError("no AppKit")
    ns = _menubar(broken)
    button = _Button()
    ns["_menubar_show_recording"](_Item(button), True, "1:05")
    assert button.image() == "waffle-template" and button.title == " 1:05"
    ns["_menubar_show_recording"](_Item(button), False)
    assert button.image() == "waffle-template" and button.title == ""
    # With no icon at all (the image could not be loaded) only the time shows.
    bare = _Button(image=None)
    _menubar(lambda: "red-waffle")["_menubar_show_recording"](_Item(bare), True, "0:09")
    assert bare.image() is None and bare.title == " 0:09"


# ── the Meetings tab (ui/meetings-app, built from natter-notes ui/) ──────────

def _built(kind):
    (one,) = sorted((ROOT / "ui" / "meetings-app" / "assets").glob(f"*.{kind}"))
    return one.read_text(encoding="utf-8")


def _built_rules():
    css = re.sub(r"/\*.*?\*/", "", _built("css"), flags=re.S)
    return [(" ".join(s.split()), d) for s, d in re.findall(r"([^{}@;]+)\{([^{}]*)\}", css)]


def _built_rule(selector):
    found = [d for s, d in _built_rules() if s == selector]
    assert found, selector
    return ";".join(found)


def test_the_meetings_tab_loads_the_same_mark_file():
    """The frame has its own stylesheet, so the rule is repeated there, loading
    the same ui/mark.svg (two folders up from meetings-app/assets/)."""
    theirs = _built_rule(".in-waffler .wrec").replace(" ", "")
    assert 'url("../../mark.svg")' in theirs or "url(../../mark.svg)" in theirs
    assert (ROOT / "ui" / "meetings-app" / "assets").is_dir() and (ROOT / "ui" / MARK).is_file()
    red = _built_rule(".in-waffler .wrec.is-rec").replace(" ", "")
    assert "background:var(--rec)" in red
    css = _built("css")
    tight = css.replace(" ", "")
    assert tight.count("animation:wrec-pulse") == 1
    assert ("@media(prefers-reduced-motion:no-preference){.in-waffler.wrec.is-rec"
            "{animation:wrec-pulse2.4sease-in-outinfinite}}") in tight
    sent = code_only(read("meetings.js"))
    assert "'--rec'" in sent


def test_every_record_control_in_the_meetings_tab_wears_it():
    js_ = _built("js")
    # One component: the mark inside Waffler, the old dot in stand-alone Natter.
    assert '"wrec is-rec":"wrec"' in js_ and '"dot live":"dot"' in js_
    assert re.search(r'!\w+&&\w+\.jsx\("span",\{className:"dot live"\}\),\w+\.jsx\("span",\{className:"timer"', js_)
    for words in ("New recording", "Add more", "Finish", "Ctrl N"):
        assert words in js_, words
    assert "Finish recording and write the notes" in js_               # the stop control's title, as it was
    # On a honey button the mark is a small ink dot; in the list, the live dot.
    assert "width:8px;height:8px" in _built_rule(".in-waffler .rail .record .wrec").replace(" ", "")
    assert "width:8px;height:8px" in _built_rule(".in-waffler .item .t .wrec").replace(" ", "")
    assert "opacity:.45" in _built_rule(".in-waffler .record:disabled .wrec").replace(" ", "").replace("0.45", ".45")


def test_finish_in_the_meetings_tab_is_the_honey_button_with_the_live_dot():
    stop = _built_rule(".in-waffler .stop").replace(" ", "")
    assert "background:var(--btn-pri-bg)" in stop and "color:var(--btn-pri-fg)" in stop
    assert "danger-solid" not in stop, "not a red button"
    for selector, decls in _built_rules():
        if ".in-waffler" in selector and "var(--rec)" in decls:
            assert "wrec" in selector, f"{selector}: a red of its own"
