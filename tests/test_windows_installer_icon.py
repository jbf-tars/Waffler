"""The Windows installer, and the entry it leaves in Add/Remove Programs, show
Waffler's icon.

Seen on the PC (27 Nov 2026, the d18b4f4 build installed): the running
window and the Start menu shortcut showed the new icon (Waffler.exe carries
all seven sizes of icon.ico, byte for byte), but the uninstall entry had no
DisplayIcon, so Windows showed the uninstaller's icon, Inno Setup's own; and
the installer had Inno's icon too (SetupIconFile was empty from the first
commit).
"""
from pathlib import Path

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


def test_the_wizard_is_dark_like_the_app():
    assert _setting("WizardStyle").split() == ["modern", "dark", "windows11", "hidebevels"]
    assert _setting("WizardBackColor") == "#121110"
    assert _setting("WizardImageBackColor") == "#121110"


def _pictures(name):
    return [ISS.parent / p.strip().replace("\\", "/") for p in _setting(name).split(",")]


def test_the_wizard_shows_waffler_s_pictures_at_every_dpi():
    from PIL import Image
    for name, sizes in (("WizardImageFile", LARGE), ("WizardSmallImageFile", SMALL)):
        files = _pictures(name)
        assert [Image.open(f).size for f in files] == sizes, name


def test_the_pictures_are_made_from_the_app_icon(tmp_path):
    import importlib.util
    from PIL import Image
    spec = importlib.util.spec_from_file_location("installer_images", ROOT / "scripts" / "installer_images.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    out = mod.main(tmp_path)
    made = sorted(p.name for p in out.iterdir())
    assert made == sorted([f"large-{w}x{h}.png" for w, h in LARGE] + [f"small-{w}x{h}.png" for w, h in SMALL])
    # The last page's panel is the app's dark background with the mark on it.
    panel = Image.open(out / "large-164x314.png").convert("RGB")
    assert panel.getpixel((3, 3)) == (0x12, 0x11, 0x10) and panel.getpixel((3, 310)) == (0x12, 0x11, 0x10)
    assert panel.getpixel((82, 113)) != (0x12, 0x11, 0x10)                 # the mark, a third of the way down
