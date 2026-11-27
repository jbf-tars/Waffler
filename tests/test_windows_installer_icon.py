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
