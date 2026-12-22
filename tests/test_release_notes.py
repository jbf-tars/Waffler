"""The public page of a release says what is new (scripts/release_notes.py)."""
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import release_notes  # noqa: E402

LOG = """# Changelog

## [4.3.0] - 2026-12-21

Share your meetings
with your team.

### Added
- **Team spaces.** Start a team
  in Settings.
- **Another.** One line.

## [4.2.0] - 2026-12-17

Older.
"""


def test_a_version_gets_its_own_part_with_each_point_on_one_line():
    said = release_notes.notes(LOG, "v4.3.0")
    assert said.startswith("Share your meetings with your team.\n\n### Added\n"
                           "- **Team spaces.** Start a team in Settings.\n- **Another.** One line.\n")
    assert "Older" not in said and "Waffler-4.3.0-mac.dmg" in said and "Waffler-Setup-4.3.0.exe" in said
    assert "Older." in release_notes.notes(LOG, "4.2.0")


def test_a_version_the_changelog_does_not_have_stops_the_release():
    with pytest.raises(SystemExit):
        release_notes.notes(LOG, "v9.9.9")


def test_this_version_has_notes_and_both_workflows_publish_them():
    sys.path.insert(0, str(ROOT / "src"))
    version = {}
    exec((ROOT / "src" / "__init__.py").read_text(encoding="utf-8"), version)
    assert release_notes.notes(release_notes.CHANGELOG.read_text(encoding="utf-8"), version["__version__"])
    for name in ("macos-release.yml", "windows-release.yml"):
        flow = (ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8")
        assert "scripts/release_notes.py" in flow and "body_path: release-notes.md" in flow
        assert "generate_release_notes" not in flow
