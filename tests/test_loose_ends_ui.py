"""Loose Ends in the window (ui/loose_ends.js, ui/loose_ends.css, the hooks in
ui/index.html and ui/app.js): where the card sits, what it may call, the
Settings rows, and the words its pure functions work out (run with Node)."""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
UI = ROOT / "ui"
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="needs Node.js to run the page's scripts")


def read(name):
    return (UI / name).read_text(encoding="utf-8")


def test_the_card_sits_at_the_top_of_homes_column_and_starts_hidden():
    html = read("index.html")
    col = html[html.index('<div class="j-col">'):html.index('id="transcriptFeed"')]
    card = '<section class="le" id="looseEnds" aria-labelledby="leTitle" hidden></section>'
    assert card in col
    assert col.index('id="statStrip"') < col.index(card) < col.index('id="journalLive"')


def test_its_files_load_after_the_shared_ones():
    html = read("index.html")
    assert html.index('href="meetings.css"') < html.index('href="loose_ends.css"') < html.index("</head>")
    assert html.index('<script src="app.js"></script>') < html.index('<script src="loose_ends.js"></script>')
    assert html.index('<script src="icons.js"></script>') < html.index('<script src="loose_ends.js"></script>')


def test_settings_privacy_has_the_switch_and_its_one_sentence():
    html = read("index.html")
    sec = html[html.index('id="secPrivacy"'):html.index('id="secAbout"')]
    rows = sec[sec.index('id="leSettings"'):sec.index('<h2 class="sh2">Help</h2>')]
    assert "It runs on this device and reads only your words." in rows
    assert 'id="leOn" checked' in rows and "leSetting('on', this.checked)" in rows
    for row in ("leNudgeRow", "leLookRow", "leCheckRow"):
        assert f'id="{row}"' in rows
    assert 'id="leCheckRow" hidden' in rows                  # only with a writing model set up
    how = sec[sec.index('id="privHow"'):]
    assert 'id="privHowLooseEnds"' in how and "never in what other people said" in how


def test_the_window_calls_python_only_through_the_one_allowed_name():
    import sys
    sys.path.insert(0, str(ROOT / "src"))
    import bridge_gate
    js = read("loose_ends.js")
    called = set(re.findall(r"\ba\.([a-z][a-z0-9]*_[a-z0-9_]+)\(", js)) | set(re.findall(r"pywebview\.api\.(\w+)", js))
    assert called == {"loose_ends"} and "loose_ends" in bridge_gate.ALLOWED
    assert not re.search(r"pywebview\.api\.\w+\.\w+\s*\(", js)


def test_no_inline_handlers_and_no_network():
    for name in ("loose_ends.js", "loose_ends.css"):
        text = read(name)
        assert not re.search(r"(?<![\w.-])on[a-z]+=[\"'\\]", text), name
        assert "http://" not in text and "https://" not in text and "fetch(" not in text, name


def test_it_says_waffler_and_never_the_old_name():
    for name in ("loose_ends.js", "loose_ends.css"):
        assert "natter" not in read(name).lower()
    assert "Waffler keeps it here." in read("loose_ends.js")


def test_journal_cards_carry_their_id_for_show_in_your_journal():
    app = read("app.js")
    body = app[app.index("function makeCard(item, isNew) {"):]
    body = body[:body.index("\n}\n")]
    assert "if (item && item.id) div.dataset.id = String(item.id);" in body


def test_the_card_uses_the_shared_tokens_not_new_colours():
    css = read("loose_ends.css")
    hexes = set(re.findall(r"#[0-9a-fA-F]{3,8}\b", css))
    assert not hexes, f"colours should come from tokens.css: {hexes}"


def node(script):
    out = subprocess.run([NODE, "-e", script], cwd=str(UI), capture_output=True, text=True,
                         encoding="utf-8", timeout=60)       # not the Windows code page
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


@needs_node
def test_the_words_the_card_works_out():
    got = node("""
      const V = require('./loose_ends.js');
      const t = '2026-12-07';
      const it = (o) => Object.assign({ source: { kind: 'dictation', id: 1, app: 'Mail', at: '2026-12-07T09:41:00' }, sources: [] }, o);
      console.log(JSON.stringify({
        late: V.dueLabel(it({ due: '2026-12-06' }), t), today: V.dueLabel(it({ due: '2026-12-07' }), t),
        tomorrow: V.dueLabel(it({ due: '2026-12-08' }), t), friday: V.dueLabel(it({ due: '2026-12-11' }), t),
        far: V.dueLabel(it({ due: '2027-01-14' }), t), none: V.dueLabel(it({}), t),
        src: V.sourceLabel(it({}), t), twice: V.sourceLabel(it({ sources: [{}] }), t),
        thrice: V.sourceLabel(it({ sources: [{}, {}] }), t),
        meeting: V.sourceText({ kind: 'meeting', title: 'Weekly sync', line: 'next_step', at: '2026-12-06T14:00:00' }, t),
        yesterday: V.whenLabel('2026-12-06T10:00:00', t), weekday: V.whenLabel('2026-12-03T10:00:00', t),
        older: V.whenLabel('2026-11-20T10:00:00', t),
        remind: V.remindChoices(t), remindFri: V.remindChoices('2026-12-11'),
        cut: V.quoteText({ quote: 'I will send it', cut_left: true, cut_right: false }),
      }));""")
    assert got["late"] == {"text": "Due yesterday", "tone": "late"}
    assert got["today"] == {"text": "Due today", "tone": "today"}
    assert got["tomorrow"]["text"] == "Due tomorrow" and got["friday"]["text"] == "Due Friday"
    assert got["far"]["text"] == "Due Thu 14 Jan" and got["none"] is None
    assert got["src"] == "Mail · 09:41" and got["twice"].endswith("said twice")
    assert got["thrice"].endswith("said 3 times")
    assert got["meeting"] == "Next step from Weekly sync · yesterday"
    assert (got["yesterday"], got["weekday"], got["older"]) == ("yesterday", "Thursday", "20 Nov")
    assert [c["label"] for c in got["remind"]] == ["Tomorrow", "In a week"]       # Monday: Monday is in a week
    assert [c["label"] for c in got["remindFri"]] == ["Tomorrow", "Monday", "In a week"]
    assert got["remindFri"][1]["date"] == "2026-12-14"
    assert got["cut"] == "…I will send it"


@needs_node
def test_home_shows_a_short_list_soonest_first():
    got = node("""
      const V = require('./loose_ends.js');
      const rows = (k, n) => Array.from({ length: n }, (_, i) => ({ id: k + i }));
      const g = { today: rows('t', 2), week: rows('w', 2), later: rows('l', 1), nodate: rows('n', 2) };
      const short = V.shown(g, 4, false), all = V.shown(g, 4, true);
      console.log(JSON.stringify({ keys: short.groups.map((x) => x[0]), hidden: short.hidden,
        allKeys: all.groups.map((x) => x[0]), allHidden: all.hidden }));""")
    assert got == {"keys": ["today", "week"], "hidden": 3,
                   "allKeys": ["today", "week", "later", "nodate"], "allHidden": 0}
