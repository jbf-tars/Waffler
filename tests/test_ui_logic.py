"""The window's small decisions, checked without opening it.

ui/logic.js holds the pure parts of the UI (labels, hotkey presets, what the
Journal shows for a search, the update messages). These tests run it in Node,
which the CI runners have; without Node those checks are skipped and the
source checks below still run. No network, no keys, no private data.
"""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
UI = ROOT / "ui"
LOGIC = UI / "logic.js"
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="needs Node.js to run ui/logic.js")


def js(expr, setup=""):
    """Evaluate a JavaScript expression with ui/logic.js loaded as L."""
    code = (f"const L = require({json.dumps(str(LOGIC))});\n{setup}\n"
            f"Promise.resolve({expr}).then((v) => process.stdout.write(JSON.stringify(v === undefined ? null : v)));")
    out = subprocess.run([NODE, "-e", code], capture_output=True, text=True, timeout=60,
                         encoding="utf-8")
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def read(name):
    return (UI / name).read_text(encoding="utf-8")


def code_only(src):
    """JavaScript or CSS with comments removed, so a comment explaining an
    old bug does not count as the bug."""
    src = re.sub(r"/\*.*?\*/", "", src, flags=re.S)
    return re.sub(r"(?m)^\s*//.*$", "", src)


# ── the status pill (QW1) ────────────────────────────────────────────────────

@needs_node
def test_each_status_has_one_plain_label():
    views = js("['idle','listening','paused','processing','done'].map((s) => L.statusView(s))")
    assert [v["label"] for v in views] == ["Ready", "Recording", "Paused", "Cleaning up", "Done"]
    assert [v["cls"] for v in views] == ["idle", "listening", "paused", "processing", "done"]


@needs_node
def test_an_unknown_status_shows_ready_not_its_raw_name():
    assert js("L.statusView('bogus')") == {"cls": "idle", "label": "Ready"}
    assert js("L.statusView('__proto__')") == {"cls": "idle", "label": "Ready"}


@needs_node
def test_done_goes_back_to_ready_after_three_seconds():
    assert js("L.DONE_RESET_MS") == 3000


@needs_node
def test_every_status_python_sends_has_a_view():
    sent = set(re.findall(r'notify_js_status\("(\w+)"\)', (ROOT / "app.py").read_text(encoding="utf-8")))
    assert sent, "app.py should send statuses to the window"
    known = set(js("Object.keys(L.STATUS_VIEWS)"))
    assert sent <= known, f"statuses with no label: {sorted(sent - known)}"


def test_status_update_keeps_the_pill_class_and_needs_no_missing_element():
    app = code_only(read("app.js"))
    body = app[app.index("window.waffler_status"):]
    body = body[:body.index("\n};") + 3]
    # Assigning className wiped j-listen, the class that styles the pill.
    assert "className" not in body
    assert "classList.remove(...WL.STATUS_CLASSES)" in app
    # #recordingOverlay is not in index.html; touching it threw on every update.
    assert "recordingOverlay" not in app
    assert 'id="recordingOverlay"' not in read("index.html")


def test_the_idle_pill_says_ready():
    html = read("index.html")
    assert "Waiting for activation" not in html
    assert re.search(r'id="statusText"[^>]*>Ready<', html)


def test_logic_loads_before_app():
    html = read("index.html")
    assert html.index('<script src="logic.js"></script>') < html.index('<script src="app.js"></script>')


# ── the setup wizard (QW2) ───────────────────────────────────────────────────

def _css_rules():
    css = code_only(read("style.css"))
    return [(" ".join(m.group(1).split()), m.group(2))
            for m in re.finditer(r"([^{}@;]+)\{([^{}]*)\}", css)]


def _css_rules_of(name):
    css = code_only(read(name))
    return [(" ".join(m.group(1).split()), m.group(2))
            for m in re.finditer(r"([^{}@;]+)\{([^{}]*)\}", css)]


def _z(selector):
    zs = [int(m.group(1)) for sel, body in _css_rules() if sel == selector
          for m in [re.search(r"z-index:\s*(\d+)", body)] if m]
    assert zs, f"no z-index for {selector}"
    return max(zs)


def test_toasts_and_the_hotkey_dialog_sit_above_the_wizard():
    wizard = _z(".wizard-overlay")
    assert _z(".toast") > _z(".hotkey-modal-overlay") > wizard
    shown = [body for sel, body in _css_rules() if sel == ".toast.visible"]
    assert shown and "pointer-events: auto" in shown[0]


def test_on_home_a_message_sits_just_above_the_ask_bar_and_record_a_meeting():
    """Both are 46 px high and 24 px up from the bottom of the window
    (meetings.css, the new look), where the message used to sit on top of them."""
    meetings = {}
    for sel, body in _css_rules_of("meetings.css"):
        meetings.setdefault(sel, body)          # the first rule, not a narrow window's
    for sel in (".j-rec", ".j-ask"):
        assert "position: fixed" in meetings[sel] and "bottom: 24px" in meetings[sel], sel
    assert "height: 46px" in meetings[".j-rec"] and "height: 46px" in meetings[".j-ask-box"]
    rule = [body for sel, body in _css_rules() if sel == 'body[data-page="home"] .toast:not(.over-wizard)']
    assert rule, "no placement for a message on Home"
    up = int(re.search(r"bottom:\s*(\d+)px", rule[0]).group(1))
    assert up >= 24 + 46 + 8, "clear of the row"
    assert up <= 26 + 54 + 16, "and no higher than it needs to be"
    assert '<body data-page="home">' in read("index.html")
    assert "document.body.dataset.page = page;" in read("app.js")


def test_a_message_over_the_wizard_sits_clear_of_its_buttons():
    """Bottom right, "Sent! That's how dictation works in any app." covered
    96% of Finish Setup, so the first click only closed the message (and
    "Hotkey is now Ctrl + Shift" covered Next). Over the wizard a message now
    goes to the top centre, away from Back, Next and Finish Setup."""
    app = code_only(read("app.js"))
    show = app[app.index("function showToast("):]
    show = show[:show.index("\n}")]
    assert "_wizardVisible()" in show and "over-wizard" in show
    rule = [body for sel, body in _css_rules() if sel == ".toast.over-wizard"]
    assert rule, "no placement for a message over the wizard"
    assert re.search(r"top:\s*\d+px", rule[0]) and "bottom: auto" in rule[0]
    assert "left: 50%" in rule[0] and "right: auto" in rule[0]
    shown = [body for sel, body in _css_rules() if sel == ".toast.over-wizard.visible"]
    assert shown and "translate(-50%, 0)" in shown[0]
    # The wizard's buttons sit at the bottom of the window.
    assert '<nav class="wiz-nav ob-foot">' in read("index.html")
    foot = [body for sel, body in _css_rules_of("setup.css") if sel == ".ob-foot"]
    assert foot and "height: 76px" in foot[0]


def test_a_disabled_continue_button_looks_disabled():
    """Continue (and Done) is the shared .btn-pri; while it can't be used it
    takes the shared disabled look, so it never looks like the main action."""
    html = read("index.html")
    assert re.search(r'<button class="btn btn-pri btn-lg ob-next" id="wizBtnNext" data-onclick="wizNext\(\)" disabled>', html)
    rule = [body for sel, body in _css_rules_of("components.css") if sel.startswith(".btn:disabled")]
    assert rule, "no disabled style for buttons"
    # The new look: a quiet fill and faint label, never honey.
    assert "background: var(--surface)" in rule[0] and "color: var(--faint)" in rule[0]
    assert "box-shadow: none" in rule[0]
    # wizNext refuses while it is disabled, even if the click gets through.
    app = code_only(read("app.js"))
    nxt = app[app.index("async function wizNext()"):]
    assert "if (btn && btn.disabled) return;" in nxt[:nxt.index("\n}")]


def test_try_it_always_offers_skip_for_now():
    """A microphone problem never strands anyone: "Skip for now" is there on
    the practice until one dictation works, and goes on to the last step
    (Notepad or TextEdit, start at sign-in), not straight out of setup."""
    html = read("index.html")
    assert re.search(r'<button class="btn btn-quiet ob-skip" id="wizBtnSkip" data-onclick="wizSkipTryIt\(\)" hidden>Skip for now</button>', html)
    app = code_only(read("app.js"))
    skip = app[app.index("async function wizSkipTryIt()"):]
    assert "wizShowStep('anywhere');" in skip[:skip.index("\n}")]
    assert "skip.hidden = !(step === 'try' && !_wizardMicTested);" in app
    # Continue unlocks after one practice dictation.
    assert "if (step === 'try') enabled = _wizardMicTested;" in app


def test_steps_are_shown_without_an_inline_display():
    """An inline display:block once overrode a step's grid and stacked it two
    screens tall. The shown step gets no inline display, so setup.css's
    two-column grid applies, and every step has one."""
    app = code_only(read("app.js"))
    show = app[app.index("function wizShowStep("):]
    show = show[:show.index("\nfunction ")]
    assert "'block'" not in show, "an inline display:block overrode the step's grid"
    assert "con.style.removeProperty('display')" in show
    grid = [body for sel, body in _css_rules_of("setup.css") if sel == ".ob-step"]
    assert grid and "display: grid" in grid[0]
    html = read("index.html")
    for step in ("connect", "permissions", "try", "anywhere"):
        assert re.search(rf'<section class="ob-step" id="\w+" data-step="{step}"', html), step
    # A step's parts show by state (data-when), so a hidden part can't leak.
    assert "el.hidden = !el.dataset.when.split(' ').includes(state);" in app
    assert ".ob [hidden] { display: none !important; }" in read("setup.css")


def test_keycaps_are_never_overwritten_with_plain_text():
    app = code_only(read("app.js"))
    # wizLoadHotkeyInfo and wizInitTryItStep set the keycap's textContent to
    # the display name, wiping its light label and icon.
    assert not re.search(r"getElementById\('wizTryHotkeyBadge'\)[^;]*;\s*if \(\w+\) \w+\.textContent", app)
    body = app[app.index("async function wizInitTryItStep()"):]
    body = body[:body.index("\n}")]
    assert "textContent = info.hotkey" not in body
    assert "wizRefreshHotkey()" in body
    # The big key is drawn from the saved keys: an icon, then each label
    # escaped, never one display string written over the icon.
    render = app[app.index("function wizRenderHotkey("):]
    render = render[:render.index("\n}")]
    assert "hold.innerHTML = caps.map(" in render and "escHtml(c.label)" in render
    assert "hold.textContent" not in render
    # Keycap icons draw in the label colour, not a hard-coded near-black.
    assert 'fill="#1A1A1A"' not in app and 'stroke="#1A1A1A"' not in app
    # The new look: a flat keycap in the theme's own key colours.
    assert "holdkey {" in read("components.css") and "color: var(--kc-fg);" in read("components.css")


def test_try_it_without_a_key_points_at_the_right_step():
    src = (ROOT / "app.py").read_text(encoding="utf-8")
    body = src[src.index("def wizard_start_hotkey_test"):src.index("def wizard_stop_hotkey_test")]
    assert "Step 1" not in body.replace('this used to say "Complete Step 1"', "")
    assert '"No API key found. Go back a step and add your key."' in body
    assert '"error": str(e)' not in body


@needs_node
def test_keycaps_come_from_the_saved_keys_in_one_order():
    caps = js("[L.keycaps(['ctrl','win'], false), L.keycaps(['win','ctrl'], false), L.keycaps(['fn'], true), "
              "L.keycaps(['shift','ctrl'], false), L.keycaps(['cmd','shift'], true), L.keycaps([], false)]")
    assert caps[0] == caps[1] == [{"key": "win", "label": "Win", "icon": "windows"},
                                  {"key": "ctrl", "label": "Ctrl", "icon": None}]
    assert caps[2] == [{"key": "fn", "label": "fn", "icon": "globe"}]
    assert [c["label"] for c in caps[3]] == ["Ctrl", "Shift"]
    assert [c["label"] for c in caps[4]] == ["Command", "Shift"]
    assert [c["label"] for c in caps[5]] == ["Win", "Ctrl"]      # nothing saved yet: the default


@needs_node
def test_hotkey_names_match_the_backend_order():
    names = js("[L.hotkeyName(['ctrl','win'], false), L.hotkeyName(['shift','ctrl'], false), "
               "L.hotkeyName(['k','alt','ctrl'], false), L.hotkeyName(['fn'], true), "
               "L.hotkeyName(['option','shift'], true), L.hotkeyName(['f9','ctrl'], false)]")
    assert names == ["Win + Ctrl", "Ctrl + Shift", "Ctrl + Alt + K", "Fn", "Option + Shift", "Ctrl + F9"]


@needs_node
def test_press_ctrl_first_is_a_tip_not_a_different_name():
    hints = js("[L.pressOrderHint(['win','ctrl'], false), L.pressOrderHint(['ctrl','shift'], false), "
               "L.pressOrderHint(['fn'], true)]")
    assert hints == ["Tip: press Ctrl first, then Win.", "", ""]


# ── hotkey choices per platform (QW3) ────────────────────────────────────────

import string  # noqa: E402
import sys  # noqa: E402

sys.path.insert(0, str(ROOT / "src"))
import hotkey_rules as hr  # noqa: E402

# The listeners' key tables, as rebuilt in tests/test_hotkey_save.py.
WIN_KEYS = {"win", "ctrl", "alt", "shift"} | {f"f{i}" for i in range(1, 25)} \
    | set(string.ascii_lowercase) | set(string.digits)
WIN_MODS = {"win", "ctrl", "alt", "shift"}
MAC_MODS = {"cmd", "command", "shift", "option", "alt", "control", "ctrl", "fn"}
MAC_KEYS = MAC_MODS | {"space", "return", "enter", "tab", "delete", "escape", "esc",
                       "f13", "f14", "f15", "f16", "f17", "f18", "f19"} | set(string.ascii_lowercase)


@needs_node
def test_every_hotkey_windows_is_offered_saves_on_windows():
    presets = js("L.hotkeyPresets(false)")
    fixed = [p for p in presets if not p.get("custom")]
    assert [p["label"] for p in fixed] == ["Win + Ctrl", "Ctrl + Shift"]
    assert any(p.get("custom") for p in presets), "Windows offers a custom hotkey"
    for p in fixed:
        verdict = hr.check(p["keys"], hr.WINDOWS, WIN_KEYS, WIN_MODS)
        assert verdict["ok"], (p, verdict)
        # One name everywhere: the button says what the backend will call it.
        assert p["label"] == verdict["display"]
        assert not {"fn", "cmd", "command", "option", "space"} & set(p["keys"])


@needs_node
@pytest.mark.skipif(sys.platform != "win32", reason="windows_hotkey needs Win32")
def test_every_windows_preset_passes_the_real_listener_table():
    import windows_hotkey
    for p in js("L.hotkeyPresets(false)"):
        if not p.get("custom"):
            assert hr.check(p["keys"], hr.WINDOWS, windows_hotkey.KEY_TO_VK,
                            windows_hotkey.MODIFIER_KEYS)["ok"], p


@needs_node
def test_every_hotkey_a_mac_is_offered_saves_on_a_mac():
    presets = js("L.hotkeyPresets(true)")
    assert [p["label"] for p in presets] == ["Fn", "Command + Shift", "Option + Shift"]
    for p in presets:
        verdict = hr.check(p["keys"], hr.MAC, MAC_KEYS, MAC_MODS)
        assert verdict["ok"], (p, verdict)
        assert p["label"] == verdict["display"]


def test_settings_draws_its_hotkey_buttons_per_platform():
    html = read("index.html")
    # The Mac buttons were hard-coded, so Windows showed Fn and Command too.
    assert "changeSettingsHotkey(['fn'])" not in html
    assert 'id="settingsHotkeyPresets"' in html and 'id="settingsHotkeyError"' in html
    app = code_only(read("app.js"))
    assert "renderSettingsHotkeyPresets();" in app
    assert "WL.hotkeyPresets(isMacPlatform)" in app


def _body(app, head):
    body = app[app.index(head):]
    return body[:body.index("\n}\n")]


def test_saving_a_hotkey_checks_the_answer_before_saying_it_worked():
    app = code_only(read("app.js"))
    settings = _body(app, "async function changeSettingsHotkey(keys)")
    assert settings.index("if (!result || !result.ok)") < settings.index("_onHotkeySaved(result)") \
        < settings.index("showToast(`Hotkey is now")
    assert "_showSettingsHotkeyError(msg)" in settings
    wizard = _body(app, "async function selectHotkeyPreset(keys)")
    assert wizard.index("if (!result || !result.ok)") < wizard.index("_onHotkeySaved(result)")
    # The keycaps are redrawn from the keys the backend saved.
    saved = _body(app, "async function _onHotkeySaved(result)")
    assert "wizRenderHotkey(result.keys)" in saved
    assert "wizHotkeyBadge" not in app


def test_no_screen_calls_the_default_ctrl_plus_win():
    for path in [UI / "app.js", UI / "index.html", UI / "logic.js", ROOT / "app.py"]:
        text = path.read_text(encoding="utf-8")
        text = code_only(text) if path.suffix == ".js" else text
        assert not re.search(r"Ctrl ?\+ ?Win", text), f"{path.name} names the hotkey 'Ctrl + Win'"
        assert "Ctrl + Alt + Space" not in text or path.suffix != ".js"


# ── plain messages on screen (QW8) ───────────────────────────────────────────

import user_messages as um  # noqa: E402


@needs_node
def test_the_screen_fallbacks_are_the_backends_sentences():
    ui = js("({text: L.UPDATE_TEXT, page: L.DOWNLOAD_PAGE})")
    assert ui["page"] == um.DOWNLOAD_PAGE
    assert ui["text"] == {
        "checkFailed": um.UPDATE_CHECK_FAILED,
        "noInstaller": um.UPDATE_NO_INSTALLER,
        "downloadFailed": um.UPDATE_DOWNLOAD_FAILED,
        "installFailed": um.UPDATE_INSTALL_FAILED,
    }


@needs_node
def test_a_failed_update_check_shows_the_backends_sentence():
    for msg in (um.UPDATE_CHECK_FAILED, um.UPDATE_CHECK_OFFLINE):
        v = js(f"L.updateCheckView({{update_available: false, current_version: '3.14.100', error: {json.dumps(msg)}}})")
        assert v["kind"] == "error"
        assert v["title"] == "Couldn't check for updates"
        assert v["subtitle"].startswith(msg.split(". ", 1)[1])
        assert v["subtitle"].endswith("You have 3.14.100.")
        assert "primary" not in v


@needs_node
def test_a_release_with_no_installer_opens_its_page():
    v = js("L.updateCheckView({update_available: true, latest_version: '3.14.101', current_version: '3.14.100', "
           "download_url: '', release_url: 'https://github.com/jbf-tars/Waffler/releases/tag/v3.14.101', "
           f"no_installer: true, no_installer_message: {json.dumps(um.UPDATE_NO_INSTALLER)}}})")
    assert v["kind"] == "no_installer"
    assert v["subtitle"] == um.UPDATE_NO_INSTALLER
    assert v["primary"] == {"label": "Open release page",
                            "url": "https://github.com/jbf-tars/Waffler/releases/tag/v3.14.101"}
    # Without a release page it falls back to the download page, never a download.
    v = js("L.updateCheckView({update_available: true, latest_version: '9', current_version: '1', download_url: ''})")
    assert v["primary"] == {"label": "Open download page", "url": um.DOWNLOAD_PAGE}


@needs_node
def test_an_update_with_an_installer_downloads_it():
    v = js("L.updateCheckView({update_available: true, latest_version: '3.14.101', current_version: '3.14.100', "
           "download_url: 'https://github.com/x/releases/download/v3.14.101/Waffler-Setup.exe'})")
    assert v["primary"] == {"label": "Update now",
                            "download": "https://github.com/x/releases/download/v3.14.101/Waffler-Setup.exe"}
    assert v["browserUrl"] == um.DOWNLOAD_PAGE


@needs_node
def test_a_failed_download_is_one_sentence_and_the_download_page():
    v = js(f"L.updateFailureView({{error: {json.dumps(um.UPDATE_DOWNLOAD_FAILED)}, "
           f"error_detail: 'curl: (28) Operation timed out', download_page: {json.dumps(um.DOWNLOAD_PAGE)}}})")
    assert v == {"icon": "alert", "title": "The update didn't download",
                 "subtitle": "Try again, or get it from the download page.", "browserUrl": um.DOWNLOAD_PAGE}
    # A bridge failure with no answer at all still gets the plain sentence.
    v = js("L.updateFailureView(null, L.UPDATE_TEXT.installFailed)")
    assert v["title"] == "The update couldn't be installed"
    assert v["browserUrl"] == um.DOWNLOAD_PAGE


def test_no_raw_error_text_reaches_the_screen():
    app = code_only(read("app.js"))
    # Exception text and the backend's str(e) answers used to be shown as-is.
    assert "'Error: ' +" not in app
    assert "subtitle: String(e)" not in app
    assert "subtitle: p.error" not in app
    assert "throw new Error(r.error" not in app
    html = read("index.html")
    assert "Download in browser" not in html and ">Open download page<" in html
    for text in (app, html, code_only(read("logic.js"))):
        for jargon in ("HTTPSConnectionPool", "HTTP 403", "provider key", "untrusted URL"):
            assert jargon not in text


# ── Settings tells the truth (QW9) ───────────────────────────────────────────

import ast  # noqa: E402
import os  # noqa: E402
import types  # noqa: E402

import style_openai  # noqa: E402


@needs_node
def test_the_ui_starts_from_the_engines_provider_order():
    assert js("L.DEFAULT_PROVIDER_ORDER") == style_openai._DEFAULT_PROVIDER_ORDER
    assert js("L.normalizeProviderOrder(null)") == style_openai._normalize_provider_order(None)


def test_app_js_takes_its_starting_order_from_logic_js():
    app = code_only(read("app.js"))
    assert "let _providerOrder = WL.DEFAULT_PROVIDER_ORDER.slice();" in app
    # No hand-typed order left anywhere in the screen code.
    assert not re.search(r"\[\s*'groq'\s*,\s*'(?:cerebras|openai)'\s*,\s*'(?:cerebras|openai)'\s*\]", app)


@needs_node
@pytest.mark.parametrize("order", [
    [], ["openai"], ["cerebras", "groq"], ["OpenAI", "groq", "groq", "bogus"],
    ["cerebras", "openai", "groq"], [" Groq ", "CEREBRAS"],
])
def test_the_ui_cleans_an_order_the_same_way_as_the_engine(order):
    assert js(f"L.normalizeProviderOrder({json.dumps(order)})") == \
        style_openai._normalize_provider_order(order)


@needs_node
def test_providers_without_a_key_are_marked_in_the_order_list():
    rows = js("L.providerOrderRows(['cerebras','groq','openai'], "
              "{groq_key_set: true, api_key_set: false, cerebras_key_set: false})")
    assert [(r["id"], r["rank"], r["name"], r["hasKey"]) for r in rows] == [
        ("cerebras", 1, "Cerebras", False), ("groq", 2, "Groq", True), ("openai", 3, "OpenAI", False)]
    # Before settings load, nothing claims to have a key.
    assert [r["hasKey"] for r in js("L.providerOrderRows(null, null)")] == [False, False, False]


@needs_node
def test_each_provider_row_says_its_role_its_key_and_its_state():
    """3.15: keys and the order are one list (logic.js keyRows, built on
    providerOrderRows). Groq is recommended; OpenAI and Cerebras optional."""
    rows = js("L.keyRows(['groq','openai','cerebras'], {groq_key_set: true, groq_key_masked: 'gsk_4f9a…7Qe2', "
              "api_key_set: true, api_key_masked: 'sk-proj-…0jUe', cerebras_key_set: false, "
              "transcription_backend: 'groq', styling_backend: 'groq'})")
    assert [(r["id"], r["chip"], r["status"], r["button"], r["masked"]) for r in rows] == [
        ("groq", "Recommended", "In use", "Replace", "gsk_4f9a…7Qe2"),
        ("openai", "Optional", "Saved", "Replace", "sk-proj-…0jUe"),
        ("cerebras", "Optional", "Not set", "Add key", "")]
    assert rows[0]["desc"] == "Speech to text and clean-up. Free plan."
    # How much the free plan covers is under the section's "How it works".
    keys = read("index.html")
    assert "Groq is free for roughly 30 cleaned dictations a day." in keys[keys.index('id="keysHow"'):keys.index('id="secClaude"')]
    assert "Prepaid" in rows[1]["desc"] and rows[2]["desc"] == "Clean-up only. No speech to text."
    # The order is the user's, and nothing claims a key before settings load.
    assert [r["id"] for r in js("L.keyRows(['cerebras','groq'], null)")] == ["cerebras", "groq", "openai"]
    assert {r["status"] for r in js("L.keyRows(null, null)")} == {"Not set"}


def test_the_order_list_greys_out_providers_with_no_key():
    app = code_only(read("app.js"))
    assert "WL.keyRows(_providerOrder, _lastSettings)" in app
    assert "providerOrderRows(order, settings)" in code_only(read("logic.js"))
    assert "po-nokey" in app
    assert re.search(r"\.provider-order-item\.po-nokey\s*\{", code_only(read("style.css")))


@needs_node
@pytest.mark.parametrize("settings, line", [
    ({"transcription_backend": "groq", "styling_backend": "groq"},
     "Speech to text: Groq · Clean-up: Groq"),
    ({"transcription_backend": "api", "styling_backend": "cerebras"},
     "Speech to text: OpenAI · Clean-up: Cerebras"),
    ({"transcription_backend": "mlx", "styling_backend": "openai"},
     "Speech to text: on this Mac · Clean-up: OpenAI"),
    ({"transcription_backend": "none", "styling_backend": "cerebras"},
     "Speech to text: no key yet · Clean-up: Cerebras"),
    # Still starting: worked out from the keys and the order.
    ({"transcription_backend": "unknown", "styling_backend": "unknown", "groq_key_set": True,
      "cerebras_key_set": True, "provider_order": ["cerebras", "groq", "openai"]},
     "Speech to text: Groq · Clean-up: Cerebras"),
    ({"transcription_backend": "unknown", "styling_backend": "unknown"},
     "Speech to text: no key yet · Clean-up: no key yet"),
])
def test_the_in_use_line_says_what_each_stage_uses(settings, line):
    assert js(f"L.backendsLine({json.dumps(settings)})") == line


@needs_node
def test_the_about_line_names_the_models_in_use():
    about = js("L.aboutLine('3.14.100', {transcription_backend: 'groq', styling_backend: 'groq'})")
    assert about == "v3.14.100 · Powered by Whisper large v3 and gpt-oss-120b"
    assert "LLaMA" not in about
    assert js("L.aboutLine('3.14.100', {transcription_backend: 'api', styling_backend: 'openai'})") == \
        "v3.14.100 · Powered by gpt-transcribe and gpt-6-luna"
    # Nothing known yet: just the version, never a guess.
    assert js("L.aboutLine('3.14.100', null)") == "v3.14.100"


def test_settings_lists_groq_then_openai_then_cerebras():
    html = read("index.html")
    groq, openai, cerebras = (html.index(f'id="{n}KeyEditor"') for n in ("groq", "api", "cerebras"))
    assert groq < openai < cerebras
    # OpenAI and Cerebras say they are optional where their key goes in.
    for n in ("api", "cerebras"):
        editor = html[html.index(f'id="{n}KeyEditor"'):]
        assert '<p class="key-help">Optional.' in editor[:editor.index("</p>") + 4]


def test_the_header_and_settings_carry_no_stale_labels():
    html = read("index.html")
    app = code_only(read("app.js"))
    # The one-option mode menu is gone from the header.
    assert 'id="modeSelect"' not in html and "✨ Normal" not in html
    assert "loadMode(" not in app and "onModeChange" not in app
    assert "Active Backends" not in html and "STT: ${" not in app
    for text in (html, app):
        assert "LLaMA" not in text
        assert "Waiting for activation" not in text
    assert "WL.backendsLine(_lastSettings)" in app
    assert "WL.aboutLine(ver, _lastSettings)" in app


# get_settings() in app.py, lifted out of the source and run against the real
# WhisperTranscriber and OpenAIStyler built with made-up keys (no network).

def _get_settings(pipeline, stored=None):
    tree = ast.parse((ROOT / "app.py").read_text(encoding="utf-8"))
    klass = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "Api")
    fn = next(n for n in klass.body if isinstance(n, ast.FunctionDef) and n.name == "get_settings")
    ns = {"os": os, "_pipeline": pipeline, "_languages": __import__("languages")}
    exec(compile(ast.Module([fn], []), "<app.py>", "exec"), ns)
    this = types.SimpleNamespace(_load_settings_file=lambda: dict(stored or {}))
    return ns["get_settings"](this)


def _pipeline(groq="", openai="", cerebras="", order=None):
    import transcribe_whisper as tw
    return types.SimpleNamespace(
        transcriber=tw.WhisperTranscriber(api_key=openai, groq_api_key=groq, provider_order=order),
        styler=style_openai.OpenAIStyler(api_key=openai, groq_api_key=groq,
                                         cerebras_api_key=cerebras, provider_order=order),
    )


FAKE = {"groq": "gsk_test_not_a_real_key", "openai": "sk-test-not-a-real-key",
        "cerebras": "csk-test-not-a-real-key"}


@pytest.mark.parametrize("keys, order, speech, cleanup", [
    # A Cerebras key used to make Settings name Cerebras for clean-up even
    # with Groq first in the order.
    (("groq", "cerebras"), None, "groq", "groq"),
    (("groq", "cerebras"), ["cerebras", "groq", "openai"], "groq", "cerebras"),
    (("groq", "openai"), ["openai", "groq", "cerebras"], "api", "openai"),
    (("openai",), None, "api", "openai"),
    (("cerebras",), None, "none", "cerebras"),
])
def test_get_settings_names_the_provider_each_stage_tries_first(monkeypatch, keys, order, speech, cleanup):
    monkeypatch.delenv("LOCAL_WHISPER", raising=False)
    p = _pipeline(order=order, **{k: FAKE[k] for k in keys})
    s = _get_settings(p, {"provider_order": order} if order else {})
    assert (s["transcription_backend"], s["styling_backend"]) == (speech, cleanup)


def test_get_settings_reports_the_engines_order_when_none_is_saved(monkeypatch):
    for k in ("OPENAI_API_KEY", "GROQ_API_KEY", "CEREBRAS_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    s = _get_settings(None)
    # It said groq, cerebras, openai while the engine ran groq, openai, cerebras.
    assert s["provider_order"] == style_openai._DEFAULT_PROVIDER_ORDER
    assert (s["transcription_backend"], s["styling_backend"]) == ("unknown", "unknown")
    # A saved order comes back cleaned, as the engine applies it.
    s = _get_settings(None, {"provider_order": ["Cerebras", "bogus"]})
    assert s["provider_order"] == ["cerebras", "groq", "openai"]


# ── Usage is counts first, and the money is labelled an estimate (QW10) ─────

USAGE_NOTE = "Estimated at each provider's published paid rates. Waffler can't see your bill."


@needs_node
def test_usage_shows_counts_and_a_labelled_estimate():
    v = js("L.usageView({transcription_count: 3291, today_cost_usd: 0.012, week_cost_usd: 0.0567, "
           "month_cost_usd: 0.06, total_cost_usd: 5.4321, avg_cost_per_transcription: 0.00165}, "
           "{total_words: 110457})")
    assert v["dictations"] == "3,291"
    assert v["words"] == "110,457"
    assert v["costs"] == {"today": "$0.01", "week": "$0.06", "month": "$0.06", "total": "$5.43",
                          "perDictation": "$0.002"}
    assert v["note"] == USAGE_NOTE
    # Nothing loaded yet: zeros, never "undefined" or "NaN".
    v = js("L.usageView(null, null)")
    assert v["dictations"] == "0" and v["words"] == "0" and v["costs"]["total"] == "$0.00"


def _usage_section():
    html = read("index.html")
    start = html.index('<section class="s-sec" id="secUsage"')
    return html[start:html.index('</section>', start)]


def test_usage_puts_the_counts_before_the_money():
    usage = _usage_section()
    assert usage.index('id="usageTodayCount"') < usage.index('id="usageAllWords"') \
        < usage.index("Estimated cost") < usage.index('id="usageTotalCost"') < usage.index('id="usageTodayCost"')
    assert ">dictations<" in usage and "all time, estimated" in usage
    assert USAGE_NOTE in usage
    # decisions.md: the panel is never presented as what you spent.
    for word in ("spent", "spend", ">Transcriptions<", ">Avg Cost<"):
        assert word not in usage


def test_usage_fills_in_from_the_logic_helper():
    app = code_only(read("app.js"))
    body = app[app.index("async function loadUsageStats"):]
    body = body[:body.index("\n}\n") + 3]
    assert "WL.usageView(" in body
    assert "get_stats()" in body


# ── Journal search (QW11) ────────────────────────────────────────────────────

@needs_node
def test_a_search_with_no_matches_says_so_and_keeps_the_journal():
    assert js("L.feedView(0, '', 0)") == {"kind": "empty"}
    assert js("L.feedView(0, 'invoice', 0)") == {"kind": "empty"}
    assert js("L.feedView(60, '', 60)") == {"kind": "list"}
    assert js("L.feedView(60, 'invoice', 3)") == {"kind": "list"}
    # It used to show the first-run "Your journal is empty." here.
    assert js("L.feedView(60, '  quarterly budget ', 0)") == \
        {"kind": "no_match", "label": 'No entries match "quarterly budget"'}
    long = js("L.feedView(60, 'x'.repeat(80), 0)")["label"]
    assert long == 'No entries match "' + "x" * 40 + '…"'


@needs_node
def test_search_waits_for_a_pause_in_typing():
    assert 100 <= js("L.SEARCH_DEBOUNCE_MS") <= 200
    # A fake clock: five quick keystrokes make one render, with the last text.
    setup = """
      let now = 0, seq = 0; const timers = new Map();
      const T = { setTimeout: (f, ms) => { const id = ++seq; timers.set(id, [now + ms, f]); return id; },
                  clearTimeout: (id) => timers.delete(id) };
      const tick = (ms) => { now += ms; for (const [id, [at, f]] of [...timers]) if (at <= now) { timers.delete(id); f(); } };
      const seen = [];
      const run = L.debounce((q) => seen.push(q), 150, T);
    """
    assert js("(() => { ['i','in','inv','invo','invoice'].forEach((q) => { run(q); tick(40); }); "
              "const before = seen.length; tick(150); return [before, seen]; })()", setup) == [0, ["invoice"]]
    # cancel() drops a pending render (Clear search renders at once instead).
    assert js("(() => { run('a'); run.cancel(); tick(500); return seen; })()", setup) == []



@needs_node
def test_debounce_calls_the_browser_timers_the_way_a_browser_allows():
    # A browser's setTimeout throws "Illegal invocation" when called as a
    # method of another object, which Node allows; make Node strict too.
    setup = """
      const realSet = setTimeout;
      globalThis.setTimeout = function (f, d) {
        if (this !== undefined && this !== globalThis) throw new TypeError('Illegal invocation');
        return realSet(f, d);
      };
    """
    assert js("new Promise((done) => { const run = L.debounce((q) => done(q), 5); run('a'); run('b'); })",
              setup) == "b"

def test_search_input_is_debounced_and_clear_search_exists():
    app = code_only(read("app.js"))
    body = app[app.index("function onSearchInput"):]
    body = body[:body.index("\n}\n") + 3]
    assert "_renderFeedSoon()" in body and "renderFeed()" not in body
    assert "WL.debounce(() => renderFeed(), WL.SEARCH_DEBOUNCE_MS)" in app
    # A search asks the backend for its first page (get_history's query).
    assert "WL.feedView(_histTotal, _searchText, history.length)" in app
    assert "get_history(PAGE_SIZE, 0, query)" in app
    assert "function clearSearch()" in app
    html = read("index.html")
    no_match = html[html.index('id="noMatchState"'):]
    no_match = no_match[:no_match.index("</button>")]
    assert 'data-onclick="clearSearch()"' in no_match and ">Clear search" in no_match


# ── 3.15 screens: Journal, Settings and Usage helpers ────────────────────────

@needs_node
def test_quality_flags_are_a_chip_and_plain_sentences():
    v = js("L.qualityView({quality: {level: 'check', flags: ['truncated_midsentence']}})")
    assert v == {"chip": "Worth a look", "level": "check", "asSaid": "",
                 "reasons": ["Ends mid-sentence, so some of what you said may be missing."]}
    assert js("L.qualityView({quality: {level: 'low', flags: ['low_word_rate']}})")["chip"] == "Check this one"
    # A clean dictation shows nothing.
    assert js("L.qualityView({})") == {"chip": "", "level": "", "reasons": [], "asSaid": ""}
    # A limit: the entry is tagged, and the clean-up flag isn't said twice.
    v = js("L.qualityView({as_said: 'limit', quality: {level: 'low', flags: ['styling_fallback']}})")
    assert v == {"chip": "", "level": "", "reasons": [], "asSaid": "As said: limit reached"}
    # Every flag the pipeline can set has a sentence, with no dash or jargon.
    reasons = js("['low_word_rate','styled_dropped_words','styling_fallback','truncated_midsentence',"
                 "'unterminated_ending','asr_filter_edited','retry_used','retry_rejected','styling_deadline']"
                 ".map((f) => L.qualityView({quality: {level: 'check', flags: [f]}}).reasons[0])")
    assert all(reasons) and not any(" - " in r or "\u2014" in r or "cleanup" in r for r in reasons)


@needs_node
def test_day_rows_and_stat_numbers():
    assert js("L.dayKey('2026-09-25T16:31:02')") == "2026-09-25"
    assert js("L.dayLabel('2026-09-25', new Date(2026, 8, 25))") == {"day": "Friday", "date": "25 September"}
    assert js("L.dayLabel('2025-12-31', new Date(2026, 8, 25))") == {"day": "Wednesday", "date": "31 December 2025"}
    assert js("[L.statNumber(967), L.statNumber(31920), L.statNumber(110457), L.statNumber(null)]") == \
        ["967", "31,920", "110k", "0"]


@needs_node
def test_usage_counts_each_period_from_the_journal():
    v = js("L.usageView({}, {today_count: 1, today_words: 12, week_count: 96, week_words: 2310, "
           "month_count: 312, month_words: 7540, total_count: 1284, total_words: 31920})")
    assert [(p["label"], p["count"], p["countLabel"], p["words"]) for p in v["periods"]] == [
        ("Today", "1", "dictation", "12 words"), ("This week", "96", "dictations", "2,310 words"),
        ("This month", "312", "dictations", "7,540 words"), ("All time", "1,284", "dictations", "31,920 words")]


@needs_node
def test_one_honey_bar_and_estimates_marked():
    rows = js("L.usageProviderRows({openai: {cost_usd: 0.15, count: 94, estimated_count: 0}, "
              "groq: {cost_usd: 1.9, count: 1190, estimated_count: 0}, cerebras: {cost_usd: 0.004, count: 3, estimated_count: 3}})")
    assert [(r["name"], r["calls"], r["cost"], r["top"], r["estimate"]) for r in rows] == [
        ("Groq", "1,190 calls", "$1.90", True, False), ("OpenAI", "94 calls", "$0.15", False, False),
        ("Cerebras", "3 calls", "~$0.0040", False, True)]
    assert js("L.usageProviderRows(null)") == []


@needs_node
def test_about_names_what_each_job_uses():
    assert js("L.usesView({transcription_backend: 'groq', styling_backend: 'groq'})") == \
        {"speech": "Whisper large v3 on Groq", "cleanup": "gpt-oss-120b on Groq"}
    assert js("L.usesView({transcription_backend: 'mlx', styling_backend: 'openai'})") == \
        {"speech": "Whisper, on this Mac", "cleanup": "gpt-6-luna on OpenAI"}
    assert js("L.usesView(null)") == {"speech": "No key yet", "cleanup": "No key yet"}


def test_the_journal_starts_once_and_adds_new_entries_without_redrawing():
    """SR4: each start asked for the whole history five times, and every
    dictation rebuilt every card. Now one start-up, pages of 50, older ones
    on scroll, and a new entry added at the top."""
    app = code_only(read("app.js"))
    assert app.count("addEventListener('pywebviewready', boot)") == 1
    assert "addEventListener('pywebviewready', checkOnboarding)" not in app
    assert "if (_booted || !window.pywebview || !window.pywebview.api) return;" in app
    assert "const PAGE_SIZE = 50;" in app
    # Older pages start after the oldest entry held, by id, or by
    # count for an entry that predates ids (logic.js pageCursor).
    assert "WL.pageCursor(history)" in app
    assert "get_history(PAGE_SIZE, at.offset, _searchText, at.beforeId)" in app
    assert "new IntersectionObserver(" in app
    refresh = app[app.index("window.waffler_refresh"):]
    refresh = refresh[:refresh.index("\n};")]
    assert "_prependCard(newItem)" in refresh and "renderFeed()" not in refresh


def test_settings_has_six_sections_and_privacy_says_what_is_kept():
    html = read("index.html")
    for sec in ("general", "keys", "hotkey", "usage", "privacy", "about"):
        assert f'data-sec="{sec}" data-onclick="showSettingsSection(\'{sec}\')"' in html, sec
    privacy = html[html.index('id="secPrivacy"'):]
    privacy = privacy[:privacy.index("</section>")]
    for part in ('id="recentAudioToggle"', 'data-onclick="deleteRecentAudio(this)"', 'id="unsentRow"',
                 'data-onclick="downloadLogs(this)"', 'data-onclick="factoryReset(this)"'):
        assert part in privacy, part
    app = code_only(read("app.js"))
    for call in ("get_recent_audio()", "set_recent_audio(", "delete_recent_audio()", "get_cleanup_pause()"):
        assert call in app, call
    # Delete all my data asks first, in the page (not a native confirm()).
    assert "confirm(" not in app


# ── "Show what you said" on Journal cards ────────────────────────────────────
# Since 3.14.97 an entry keeps Whisper's words in asr_text and a filtered copy
# in text. The button compared the clean text with the filtered copy, so it
# was hidden on nearly half of recent entries although what was said differed.

@needs_node
def test_original_is_what_whisper_heard_when_kept():
    item = {"asr_text": "Um, so send it to John, sorry, James.", "text": "Send it to James.",
            "styled": "Send it to James.", "text_is": "asr_filtered"}
    assert js(f"L.originalText({json.dumps(item)})") == item["asr_text"]
    assert js(f"L.hasOriginal({json.dumps(item)})") is True


@needs_node
def test_older_entries_fall_back_to_text():
    item = {"text": "um hi sam", "styled": "Hi Sam,"}
    assert js(f"L.originalText({json.dumps(item)})") == "um hi sam"
    assert js(f"L.hasOriginal({json.dumps(item)})") is True


@needs_node
def test_no_button_when_nothing_differs():
    assert js("L.hasOriginal({asr_text: 'Thanks.', text: 'Thanks.', styled: 'Thanks.'})") is False
    assert js("L.hasOriginal({text: 'Thanks.'})") is False
    assert js("L.hasOriginal(null)") is False


def test_cards_use_the_helpers():
    src = code_only(read("app.js"))
    assert "WL.originalText(item)" in src and "WL.hasOriginal(item)" in src
    assert "item.styled !== item.text" not in src


# ── Settings, the Atelier design (3.15) ──────────────────────────────────────

@needs_node
def test_the_spelling_row_shows_words_in_the_chosen_spelling():
    assert js("L.spellingSpecimen('en-GB')") == {"words": ["colour", "organise", "travelled"], "not": "not color"}
    assert js("L.spellingSpecimen('en-US')") == {"words": ["color", "organize", "traveled"], "not": "not colour"}
    assert js("L.spellingSpecimen('auto')") is None


@needs_node
def test_the_microphone_meter_follows_the_level():
    assert js("L.micMeter(0)") == [""] * 16
    assert js("L.micMeter(1)") == ["f"] * 16
    assert js("L.micMeter('nonsense')") == [""] * 16
    # The overlay's curve: a quarter of full scale lights more than a quarter.
    quarter = js("L.micMeter(0.25)")
    lit = quarter.count("f")
    assert 8 <= lit <= 10 and quarter[:lit] == ["f"] * lit and quarter[lit + 1:] == [""] * (15 - lit)
    assert js("L.micMeter(0.5, 4)") == ["f", "f", "f", ""]


@needs_node
def test_the_usage_chart_draws_the_real_days():
    daily = [0] * 22 + [610, 1240, 0, 420, 1630, 2210, 1105, 980]
    v = js(f"L.usageChart({daily}, '2026-09-08')")
    assert v["empty"] is False and len(v["bars"]) == 30
    assert v["start"] == "8 September"
    assert [g["label"] for g in v["grid"]] == ["1,000", "2,000"]
    tallest = max(v["bars"], key=lambda b: b["h"])
    assert tallest["words"] == 2210 and 90 < tallest["h"] < 100
    assert [b["cls"] for b in v["bars"]][-8:] == ["old"] + ["wk"] * 6 + ["today"]
    assert v["bars"][-1]["label"] == "Today: 980 words"
    assert v["bars"][0]["label"] == "8 September: 0 words" and v["bars"][0]["h"] == 0
    assert v["bars"][-6]["label"] == "2 October: 0 words"
    # A day with a few words still shows as a sliver.
    assert js("L.usageChart([1, 5000], '2026-10-06')")["bars"][0]["h"] == 2
    assert js("L.usageChart([0, 0], '2026-10-06')")["empty"] is True
    assert js("L.usageChart(null, '')") == {"empty": True, "bars": [], "grid": [], "start": ""}
    assert [g["value"] for g in js("L.usageChart([7], '2026-10-07')")["grid"]] == [2, 4, 6]


@needs_node
def test_the_usage_figures_come_from_the_journal_counts():
    assert js("L.usageFacts({total_count: 2316, total_words: 49035})") == \
        {"dictations": "2,316", "dictationsLabel": "dictations", "perDictation": "21"}
    assert js("L.usageFacts(null)") == {"dictations": "0", "dictationsLabel": "dictations", "perDictation": "0"}
    assert js("L.usageFacts({total_count: 1, total_words: 9})")["dictationsLabel"] == "dictation"


@needs_node
def test_the_keys_page_draws_what_a_dictation_goes_through():
    s = {"transcription_backend": "groq", "styling_backend": "groq", "auto_paste": True}
    assert js(f"L.flowView({json.dumps(s)})") == {
        "speech": {"by": "Groq", "model": "Whisper large v3"},
        "cleanup": {"by": "Groq", "model": "gpt-oss-120b"}, "out": "Pasted"}
    s = {"transcription_backend": "api", "styling_backend": "cerebras", "auto_paste": False}
    assert js(f"L.flowView({json.dumps(s)})") == {
        "speech": {"by": "OpenAI", "model": "gpt-transcribe"},
        "cleanup": {"by": "Cerebras", "model": "gpt-oss-120b"}, "out": "Copied"}
    assert js("L.flowView(null)") == {"speech": None, "cleanup": None, "out": "Pasted"}


@needs_node
def test_each_provider_says_in_use_standby_or_no_key():
    rows = js("L.keyRows(['groq','openai','cerebras'], {groq_key_set: true, api_key_set: true, "
              "transcription_backend: 'groq', styling_backend: 'groq'}).map(L.providerPill)")
    assert rows == [{"pill": "In use", "pillCls": "ok"}, {"pill": "Standby", "pillCls": ""},
                    {"pill": "No key", "pillCls": ""}]


@needs_node
def test_privacy_names_where_your_voice_really_goes():
    assert js("L.privacyFlow({transcription_backend: 'groq', styling_backend: 'groq'})") == \
        {"id": "groq", "name": "Groq", "mark": "g", "what": "your voice, while you hold"}
    assert js("L.privacyFlow({transcription_backend: 'api', styling_backend: 'openai'})")["name"] == "OpenAI"
    # Speech to text on this computer: only the words go, for the clean-up.
    assert js("L.privacyFlow({transcription_backend: 'faster', styling_backend: 'cerebras'})") == \
        {"id": "cerebras", "name": "Cerebras", "mark": "C", "what": "your words, for the clean-up"}
    assert js("L.privacyFlow({transcription_backend: 'none', styling_backend: 'none'})") is None


@needs_node
def test_the_hotkey_test_line():
    assert js("L.hotkeyTestLine(false, ['win','ctrl'], false)") == "Hold it now to test it."
    assert js("L.hotkeyTestLine(true, ['ctrl','win'], false)") == "Heard Win + Ctrl. That's working."
    assert js("L.hotkeyTestLine(true, ['fn'], true)") == "Heard Fn. That's working."


@needs_node
def test_whats_new_is_in_the_changelog():
    v = js("L.whatsNew('3.15.0')")
    assert v["title"] == "New in 3.15" and len(v["items"]) == 3
    log = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    section = log[log.index("## [3.15.0]"):log.index("## [3.14.100]")]
    for needle in ("looks like the website", "three steps on Windows and four on a Mac",
                   "Choose how long your history is kept"):
        assert needle in section, needle
    assert js("L.whatsNew('3.14.100')") is None and js("L.whatsNew(null)") is None


@needs_node
def test_whats_new_3_16_is_in_the_changelog():
    v = js("L.whatsNew('3.16.0')")
    assert v["title"] == "New in 3.16" and len(v["items"]) == 4
    log = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    # 3.16 is two releases: 3.16.1 sits above 3.16.0, and the What's new covers both.
    section = log[log.index("## [3.16.1]"):log.index("## [3.15.1]")]
    for needle in ("Paste that keeps your clipboard", "Paste last", "A style for each kind of app",
                   "Clean-up, On or Off", "Transforms (beta)", "Command mode (beta)", "One click updates Waffler"):
        assert needle in section, needle


@needs_node
def test_whats_new_4_0_is_in_the_changelog():
    """Settings, About lists 4.0's news; it was empty for 4.0 (no entry)."""
    v = js("L.whatsNew('4.0.0', false)")
    assert v["title"] == "New in 4.0" and len(v["items"]) == 4
    assert js("L.whatsNew('4.0.0', true)") == v
    log = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    section = log[log.index("## [4.0.0]"):log.index("## [3.17.2]")]
    for needle in ("**Meetings.**", "notes with next steps", "**Free, with no key.**", "**An account, optional.**",
                   "**A new look.**", "Vocabulary** moved to Settings, Words"):
        assert needle in section, needle


@needs_node
def test_home_says_which_version_an_update_installed():
    assert js("L.justUpdatedView('4.0.0')") == {
        "title": "Updated to Waffler 4.0.0", "desc": "See what's new in Settings, About.", "action": "What's new"}
    for nothing in ("", None, "unknown", "4", "<b>4.0</b>"):
        assert js(f"L.justUpdatedView({json.dumps(nothing)})") is None, nothing


def test_settings_pages_are_wired_to_real_data():
    """The Atelier Settings: every figure comes from the app. The meter polls
    get_mic_level only while General is on screen, the hotkey test is the
    app's own status, the chart is journal_data's daily_words, and the
    provider order can be changed by drag or by the arrow keys."""
    app = code_only(read("app.js"))
    meter = app[app.index("function _micMeterWanted"):app.index("async function _tickMicMeter")]
    assert "_currentPage === 'settings'" in meter and "_settingsSection === 'general'" in meter
    assert "!_windowHidden()" in meter and "clearInterval(_micTimer)" in meter
    assert "get_mic_level()" in app and "WL.micMeter(" in app
    status = app[app.index("window.waffler_status = function"):]
    assert "_hotkeyTestStatus(view.cls)" in status[:status.index("\n};")]
    assert "WL.usageChart(st.daily_words, st.daily_start)" in app
    assert "_onGripKey" in app and "'ArrowUp'" in app and "saveProviderOrder(order)" in app
    html = read("index.html")
    settings = html[html.index('id="settingsPanel"'):html.index("<!-- Meetings: the meetings interface")]
    # The mock-ups' NEW badges are notes for the owner, not part of the app.
    assert "newtag" not in settings and ">New<" not in settings
    for part in ('id="themeSeg" role="radiogroup"', 'id="micMeter"', 'id="keysFlow"', 'id="hkTest"',
                 'id="hotkeyPresetCards"', 'id="usageChart"', 'id="privTo"', 'id="aboutNewList"'):
        assert part in settings, part


# ── Settings, Language (S1) ──────────────────────────────────────────────────

_LANGS = [
    {"code": "auto", "name": "Auto-detect"}, {"code": "en", "name": "English"},
    {"code": "es", "name": "Spanish"}, {"code": "de", "name": "German"},
    {"code": "af", "name": "Afrikaans"}, {"code": "zh", "name": "Chinese"},
]


@needs_node
def test_the_language_picker_lists_auto_and_english_first_then_a_to_z():
    got = js(f"L.languageOptions({json.dumps(_LANGS)})")
    assert [o["name"] for o in got] == ["Auto-detect", "English", "Afrikaans", "Chinese", "German", "Spanish"]
    assert [o["code"] for o in got] == ["auto", "en", "af", "zh", "de", "es"]


@needs_node
def test_the_language_picker_drops_what_is_not_a_language_and_never_throws():
    junk = [None, 5, "es", {}, {"code": "es"}, {"name": "Spanish"}, {"code": "", "name": "x"},
            {"code": "fr", "name": "French", "extra": 1}]
    assert js(f"L.languageOptions({json.dumps(junk)})") == [{"code": "fr", "name": "French"}]
    assert js("L.languageOptions(null)") == []
    assert js("L.languageOptions('es')") == []


@needs_node
def test_the_language_line_says_what_happens_to_the_words():
    assert js("L.languageDesc('es', 'Spanish')") == "Written in Spanish, never translated."
    assert js("L.languageDesc('en', 'English')") == "Written in English, never translated."
    assert js("L.languageDesc('auto', 'Auto-detect')") == "Works out the language each time."
    # A name that did not arrive: the code, rather than a hole.
    assert js("L.languageDesc('xx', '')") == "Written in xx, never translated."
    # That short clips are harder to tell apart is under General's "How it works".
    general = read("index.html")
    general = general[general.index('id="generalHow"'):general.index('id="secStyle"')]
    assert "never translates it" in general and "a little less sure on very short clips" in general


@needs_node
def test_the_language_toast_is_one_plain_sentence():
    assert js("L.languageSaved('de', 'German')") == "Language set to German."
    assert js("L.languageSaved('auto', 'Auto-detect')") == "Waffler will work out the language each time."
    for line in (js("L.languageSaved('de', 'German')"), js("L.languageSaved('auto', '')"),
                 js("L.languageDesc('auto')"), js("L.spellingNote('fr')")):
        assert "—" not in line and "–" not in line and line.endswith(".")


@needs_node
def test_spelling_says_it_is_for_english_only_in_another_language():
    assert js("L.spellingNote('en')") == ""
    assert js("L.spellingNote('')") == "" and js("L.spellingNote(undefined)") == ""
    assert js("L.spellingNote('fr')") == "Used when your language is English."
    assert js("L.spellingNote('auto')") == "Used when your language is English."


def test_the_language_row_is_in_general_and_wired():
    html = read("index.html")
    general = html[html.index('id="secGeneral"'):html.index('id="secKeys"')]
    assert '<label for="languageSelect">Language</label>' in general
    assert 'id="languageSelect" class="select" data-onchange="onLanguageChange(this)"' in general
    # Beside Spelling, in the Dictation sheet, above it.
    assert general.index('id="languageRow"') < general.index('id="dialectSelect"')
    assert general.index('<h2 class="sh2">Dictation</h2>') < general.index('id="languageRow"')
    app = code_only(read("app.js"))
    assert "pywebview.api.get_languages()" in app and "WL.languageOptions(" in app
    assert "saveSetting('language', code)" in app
    # A refused save puts the picker back where it was.
    assert "sel.value = previous" in app
    assert "WL.spellingNote(_language)" in app


def test_the_language_texts_have_no_em_dash_and_the_row_has_no_jargon():
    src = read("logic.js")
    block = src[src.index("function languageOptions"):src.index("function spellingNote")]
    assert "—" not in block and "–" not in block
    row = read("index.html")
    row = row[row.index('id="languageRow"'):row.index('id="dialectSelect"')]
    for word in ("Whisper", "ISO", "locale", "API", "model"):
        assert word not in row, word


def test_nothing_in_the_journal_can_paint_over_the_top_bar():
    """Home's fixed controls sit inside the scrolling Journal at the top bar's
    own z-index; the Journal is isolated so neither they nor the rows can be
    drawn over the bar's bottom edge while the list scrolls (WebView2)."""
    rules = _css_rules_of("style.css")
    journal = " ".join(b for s, b in rules if s == ".journal")
    assert "isolation: isolate" in journal and "overflow-y: auto" in journal
    bar = " ".join(b for s, b in rules if s == ".topbar")
    assert "background: var(--bg)" in bar and re.search(r"z-index:\s*[1-9]", bar)
    app = " ".join(b for s, b in rules if s == ".app")
    assert "overflow: clip" in app, "the window's frame cannot be scrolled by code"
    # The fade behind the controls is solid up to their top edge (24 + 46 px)
    # and the list ends above it.
    meetings = {}
    for sel, body in _css_rules_of("meetings.css"):
        meetings.setdefault(sel, body)
    fade = meetings[".journal::after"]
    assert "pointer-events: none" in fade and "var(--bg) 74px" in fade and "height: 150px" in fade
    pad = [b for s, b in _css_rules_of("meetings.css") if s == ".journal" and "padding-bottom" in b]
    assert pad and int(re.search(r"padding-bottom:\s*(\d+)px", pad[-1]).group(1)) >= 150
