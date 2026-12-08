"""Check before a meeting in the window (ui/preflight.js, ui/preflight.css,
the two lines in ui/index.html, and the Meetings tab's Check first): what it
may call, how it looks after itself, and the words and order its pure
functions work out (run with Node)."""
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
UI = ROOT / "ui"
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="needs Node.js to run the page's scripts")


def read(name):
    return (UI / name).read_text(encoding="utf-8")


def node(script):
    out = subprocess.run([NODE, "-e", script], cwd=str(UI), capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_its_files_load_after_the_shared_ones():
    html = read("index.html")
    assert html.index('href="loose_ends.css"') < html.index('href="preflight.css"') < html.index("</head>")
    scripts = re.findall(r'<script src="([^"]+)"', html)
    assert scripts.index("preflight.js") > scripts.index("app.js") > scripts.index("icons.js")


def test_the_window_calls_python_only_through_the_one_allowed_name():
    sys.path.insert(0, str(ROOT / "src"))
    import bridge_gate
    js = read("preflight.js")
    called = set(re.findall(r"\ba\.([a-z_]+)\(", js)) | set(re.findall(r"pywebview\.api\.(\w+)", js))
    assert called == {"preflight"} and "preflight" in bridge_gate.ALLOWED
    for action in ("'status'", "'start'", "'cancel'", "'fix'", "'offer'"):
        assert f"call({action}" in js, action


def test_no_inline_handlers_no_network_and_no_colours_of_its_own():
    for name in ("preflight.js", "preflight.css"):
        text = read(name)
        assert not re.search(r"(?<![\w.-])on[a-z]+=[\"'\\]", text), name
        assert "http://" not in text and "https://" not in text and "fetch(" not in text, name
    css = read("preflight.css")
    assert not re.findall(r"#[0-9a-fA-F]{3,8}\b", css), "colours come from tokens.css"
    assert not re.search(r"rgba?\(", css), "colours come from tokens.css"
    assert "prefers-reduced-motion" in css


def test_it_says_waffler_and_never_the_old_name():
    for name in ("preflight.js", "preflight.css"):
        assert "natter" not in read(name).lower()
    js = read("preflight.js")
    for words in ("Check before a meeting", "About 20 seconds. Nothing is saved.", "When Waffler is listening, say",
                  "Start the check", "Check again", "t offer again"):
        assert words in js, words


def test_the_sheet_is_a_proper_dialog():
    js = read("preflight.js")
    for part in ("role', 'dialog'", "aria-modal', 'true'", "aria-labelledby', 'pfTitle'", 'aria-live="polite"',
                 "e.key === 'Escape'", "e.key !== 'Tab'", "opener.focus"):
        assert part in js, part
    assert "if (state && state.phase === 'running') call('cancel');" in js, "closing a running check stops it"


def test_everything_drawn_is_escaped():
    js = read("preflight.js")
    sheet = js[js.index("// ── The sheet and the Settings rows"):]
    for field in ("item.line", "item.title", "item.fix.label", "item.how", "item.device", "v.title"):
        for use in re.findall(r"\$\{[^}]*" + re.escape(field) + r"[^}]*\}", sheet):
            assert "esc(" in use, use


def test_the_settings_rows_are_built_beside_the_meetings_rows():
    js = read("preflight.js")
    assert "$('noticeCallsRow')" in js and "first.parentElement.insertBefore(r, first)" in js
    assert "$('useCalendarRow')" in js and "cal.insertAdjacentElement('afterend', o)" in js
    html = read("index.html")
    assert 'id="noticeCallsRow"' in html and 'id="useCalendarRow"' in html
    assert "id=\"pfRow\"" not in html, "index.html is left as it was"


def test_the_meetings_tab_has_check_first():
    page = (UI / "meetings-app" / "index.html").read_text(encoding="utf-8")
    js = (UI / "meetings-app" / page.split('src="./')[1].split('"')[0]).read_text(encoding="utf-8")
    assert "Check first" in js and "wafflerPreflightOpen" in js and '"meetings"' in js
    assert "wafflerPreflightOpen = function" in read("preflight.js")


@needs_node
def test_the_words_and_the_order_it_works_out():
    got = node("""
      const V = require('./preflight.js');
      const items = (states) => Object.entries(states).map(([id, state]) => ({ id, state, title: id, line: id + ' line' }));
      const done = { phase: 'done', items: items({ mic: 'ok', sound: 'fail', disk: 'ok', database: 'warn', notes: 'ok',
        sync: 'skip', shortcut: 'ok', helpers: 'fail' }), verdict: { kind: 'fix', fails: 2, warns: 1 } };
      const rows = V.rowsFor(done);
      console.log(JSON.stringify({
        ago: [V.agoText(10), V.agoText(61), V.agoText(9 * 60), V.agoText(3600), V.agoText(7300), V.agoText(90000), V.agoText(4 * 86400)],
        last: [V.lastLine({ at: 1000, kind: 'ready' }, 1000 + 540), V.lastLine({ at: 1000, kind: 'fix', fails: 2 }, 1300),
               V.lastLine({ at: 1000, kind: 'notes', warns: 1 }, 1010), V.lastLine(null, 5)],
        problems: rows.problems.map((r) => r.id), fine: rows.fine.map((r) => r.id),
        empty: V.syrup(0).every((x) => x === 0), full: JSON.stringify(V.syrup(1)) === JSON.stringify(V.LOGO),
        half: V.syrup(0.5).map((x, i) => (x > 0 ? 1 : 0)),
        fullness: [V.fullness(done), V.fullness({ verdict: { kind: 'ready' } })],
        listening: V.nowLine({ phase: 'running', step: 'mic', mic: { step: 'listening' } }),
        writing: V.nowLine({ phase: 'running', step: 'mic', mic: { step: 'writing', engine: 'Groq' } }),
        local: V.nowLine({ phase: 'running', step: 'mic', mic: { step: 'writing', engine: 'this computer' } }),
        sound: V.nowLine({ phase: 'running', step: 'sound', sound: { step: 'playing' } }),
        spoken: V.spoken({ phase: 'done', verdict: { title: 'Ready for your meeting', line: 'All good.' } }),
        progress: [V.progressOf({ phase: 'running', items: items({ mic: 'running', sound: 'waiting', disk: 'running',
          database: 'running', notes: 'running', sync: 'running', shortcut: 'running', helpers: 'running' }), mic: { step: 'opening' }, sound: {} }),
          V.progressOf({ phase: 'running', items: items({ mic: 'ok', sound: 'running', disk: 'ok', database: 'ok',
          notes: 'ok', sync: 'ok', shortcut: 'ok', helpers: 'running' }), mic: { step: 'done' }, sound: { step: 'playing' } }),
          V.progressOf(done)],
      }));""")
    assert got["ago"] == ["just now", "a minute ago", "9 minutes ago", "an hour ago", "2 hours ago", "yesterday",
                          "4 days ago"]
    assert got["last"] == ["Checked 9 minutes ago: ready.", "Checked 5 minutes ago: 2 things to fix.",
                           "Checked just now: ready, with 1 thing to know.", ""]
    assert got["problems"] == ["sound", "helpers", "database"], "what to fix first, in order, then what to know"
    assert got["fine"] == ["mic", "disk", "notes", "shortcut"], "a line not checked (signed out) is left out"
    assert got["empty"] and got["full"]
    assert got["half"] == [0] * 8 + [1] * 8, "the syrup rises from the bottom row"
    assert got["fullness"][0] == pytest.approx(4 / 7) and got["fullness"][1] == 1
    assert (got["listening"], got["writing"], got["local"], got["sound"]) == (
        "Listening", "Writing it down with Groq", "Writing it down on this computer", "Playing a short sound")
    assert got["spoken"] == "Ready for your meeting. All good."
    p0, p1, p2 = got["progress"]
    assert p0 == 0 and 0.75 < p1 < 1 and p2 == 1


@needs_node
def test_the_page_script_loads_without_a_window():
    got = node("const V = require('./preflight.js'); console.log(JSON.stringify(Object.keys(V).sort()));")
    assert {"agoText", "lastLine", "rowsFor", "progressOf", "syrup", "nowLine", "spoken", "fullness"} <= set(got)
