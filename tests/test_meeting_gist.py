"""Home's one-line preview of a meeting (ui/meetings.js gist): the points of
its notes, joined as sentences, so two points never run together."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="needs Node.js to run ui/meetings.js")


def _gist(preview):
    src = (ROOT / "ui" / "meetings.js").read_text(encoding="utf-8")
    body = src[src.index("  function gist(preview) {"):src.index("  window._meetingGist = gist;")]
    code = body + "\nprocess.stdout.write(JSON.stringify(gist(%s)));" % json.dumps(preview)
    done = subprocess.run([NODE, "-e", code], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def test_list_items_are_joined_as_sentences():
    md = "### Decisions\n- Beta ships Monday\n- The pricing page stays as it is\n- Ask Priya"
    assert _gist(md) == "Beta ships Monday. The pricing page stays as it is. Ask Priya"


def test_no_doubled_full_stop_and_none_after_a_question_or_exclamation():
    md = "- Rent review in March.\n- Who pays for the boiler?\n- Opening day is set!\n- Order chairs"
    assert _gist(md) == "Rent review in March. Who pays for the boiler? Opening day is set! Order chairs"


def test_headings_and_empty_next_steps_still_left_out():
    md = "## Summary\n- **Agreed** the date\n### Next steps\n- None."
    assert _gist(md) == "Agreed the date"
