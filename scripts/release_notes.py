#!/usr/bin/env python3
"""The words on a release's public page: that version's part of CHANGELOG.md.

    python scripts/release_notes.py v4.3.0 > release-notes.md

Both release workflows publish what this prints, so the page says what is new
in plain words. (GitHub's own "generated notes" were a bare link to the code,
and stood there twice, once from each workflow.) The changelog's hard line
breaks are joined up, because GitHub shows a release's line breaks as they are.
Exits 1 when CHANGELOG.md has nothing for the version."""
from __future__ import annotations

import re
import sys
from pathlib import Path

CHANGELOG = Path(__file__).resolve().parent.parent / "CHANGELOG.md"
DOWNLOADS = ("**Mac:** download `Waffler-{v}-mac.dmg`. **Windows:** download `Waffler-Setup-{v}.exe`. "
             "Both are under Assets below.\n\n"
             "Already have Waffler? Open Settings, About, and check for updates.")


def section(changelog: str, version: str) -> str:
    """The text under "## [version]", without its heading; "" when there is none."""
    m = re.search(rf"^## \[{re.escape(version)}\][^\n]*\n(.*?)(?=^## \[|\Z)", changelog, re.M | re.S)
    return m.group(1).strip() if m else ""


def unwrap(text: str) -> str:
    """Each paragraph and each point of a list on one line."""
    out: list[str] = []
    for line in text.splitlines():
        starts = not line.strip() or re.match(r"\s*([-*]|\d+\.)\s|#", line)
        if starts or not out or not out[-1].strip() or out[-1].startswith("#"):
            out.append(line.rstrip())
        else:
            out[-1] += " " + line.strip()
    return "\n".join(out)


def notes(changelog: str, version: str) -> str:
    version = version.removeprefix("v")
    said = section(changelog, version)
    if not said:
        raise SystemExit(f"CHANGELOG.md has nothing for {version}")
    return f"{unwrap(said)}\n\n---\n\n{DOWNLOADS.format(v=version)}\n"


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    print(notes(CHANGELOG.read_text(encoding="utf-8"), sys.argv[1]), end="")
