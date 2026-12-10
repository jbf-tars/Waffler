"""The Windows installer, and the entry it leaves in Add/Remove Programs, show
Waffler's icon.

Seen on the PC (27 Nov 2026, the d18b4f4 build installed): the running
window and the Start menu shortcut showed the new icon (Waffler.exe carries
all seven sizes of icon.ico, byte for byte), but the uninstall entry had no
DisplayIcon, so Windows showed the uninstaller's icon, Inno Setup's own; and
the installer had Inno's icon too (SetupIconFile was empty from the first
commit).
"""
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
ISS = ROOT / "installer" / "windows" / "Waffler.iss"


def _setting(name):
    lines = [line.strip() for line in ISS.read_text(encoding="utf-8").splitlines()
             if line.strip().lower().startswith(name.lower() + "=")]
    assert len(lines) == 1, (name, lines)
    return lines[0].split("=", 1)[1].strip()


def test_add_remove_programs_shows_waffler_s_icon():
    # Inno writes it as the uninstall key's DisplayIcon: the installed exe, whose icon is icon.ico.
    assert _setting("UninstallDisplayIcon") == r"{app}\{#MyAppExeName}"
    assert '#define MyAppExeName "Waffler.exe"' in ISS.read_text(encoding="utf-8")


def test_the_installer_itself_shows_waffler_s_icon():
    value = _setting("SetupIconFile")
    assert value, "SetupIconFile is empty"
    assert (ISS.parent / value.replace("\\", "/")).resolve() == (ROOT / "icon.ico").resolve()


# -- the wizard in Waffler's dark look (Inno Setup 6.6+; CI's runner has 6.7.1) --

LARGE = [(164, 314), (192, 386), (246, 459), (273, 556), (328, 604), (355, 700), (410, 797)]
SMALL = [(55, 55), (64, 68), (83, 80), (92, 97), (110, 106), (119, 123), (138, 140)]


def _app_dark_background():
    """The colour the app paints its window with on the dark theme (Home,
    Meetings, Settings): --bg in ui/meetings.css's dark rule, which wins over
    ui/tokens.css (measured in the app's own screenshots: #12100E)."""
    css = (ROOT / "ui" / "meetings.css").read_text(encoding="utf-8")
    m = re.search(r'body\[data-theme="dark"\]\s*\{[^}]*--bg:\s*(#[0-9A-Fa-f]{6})', css)
    assert m, "no dark --bg in ui/meetings.css"
    return m.group(1).upper()


def _rgb(hex_colour):
    return tuple(int(hex_colour[i:i + 2], 16) for i in (1, 3, 5))


def test_the_wizard_is_dark_like_the_app():
    assert _setting("WizardStyle").split() == ["modern", "dark", "windows11", "hidebevels"]
    # The old look's dark brown, which James kept on 30 Nov 2026, not the
    # refresh's near-black #121110 that he turned down.
    assert _app_dark_background() == "#12100E"
    assert _setting("WizardBackColor").upper() == _app_dark_background()
    assert _setting("WizardImageBackColor").upper() == _app_dark_background()


def _pictures(name):
    return [ISS.parent / p.strip().replace("\\", "/") for p in _setting(name).split(",")]


def test_the_wizard_shows_waffler_s_pictures_at_every_dpi():
    # Pillow is a build tool, not something Waffler needs to run: where it is not
    # installed (the public repo's checks), these two are skipped, not failed.
    pytest.importorskip("PIL")
    from PIL import Image
    for name, sizes in (("WizardImageFile", LARGE), ("WizardSmallImageFile", SMALL)):
        files = _pictures(name)
        assert [Image.open(f).size for f in files] == sizes, name


def test_the_pictures_are_made_from_the_app_icon(tmp_path):
    import importlib.util
    pytest.importorskip("PIL")
    from PIL import Image
    spec = importlib.util.spec_from_file_location("installer_images", ROOT / "scripts" / "installer_images.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    out = mod.main(tmp_path)
    made = sorted(p.name for p in out.iterdir())
    assert made == sorted([f"large-{w}x{h}.png" for w, h in LARGE] + [f"small-{w}x{h}.png" for w, h in SMALL])
    # The last page's panel is the app's dark background with the waffle on it.
    bg = _rgb(_app_dark_background())
    panel = Image.open(out / "large-164x314.png").convert("RGB")
    assert panel.getpixel((3, 3)) == bg and panel.getpixel((3, 310)) == bg
    assert panel.getpixel((82, 113)) != bg                                  # the waffle, a third of the way down
