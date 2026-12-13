"""The "Recognise people by voice" row in Settings (ui/meeting_settings.js):
off unless the person turned it on, a plain sentence that the voices of the
people they name are remembered on this computer only and can be forgotten,
the voice model's size before it is fetched (27 MB, once), and how its fetch
is going. The line's own function is run with Node."""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
JS = (ROOT / "ui" / "meeting_settings.js").read_text(encoding="utf-8")
NODE = shutil.which("node")


def test_the_row_says_plainly_what_is_kept_where_and_that_it_can_be_forgotten():
    about = re.search(r"const VOICE_ABOUT = '([^']+)';", JS).group(1)
    assert about == ("Waffler remembers the voices of people you name, on this computer only. "
                     "You can forget any of them below.")
    assert "which isn’t installed yet" not in JS                  # the wording before the model could be fetched


def test_the_switch_is_on_only_when_the_person_turned_it_on():
    assert "k === 'recognise_voices' ? s[k] === true : s[k] !== false" in JS


@pytest.mark.skipif(NODE is None, reason="needs Node.js to run the page's script")
def test_the_line_under_the_switch_follows_the_voice_model():
    fn = JS[JS.index("  function voiceStatus(on, dl) {"):]
    fn = fn[:fn.index("\n  }\n") + 4]
    cases = {
        "off, not here": [False, {"state": "not_downloaded", "size_mb": 27}],
        "on, fetching": [True, {"state": "downloading", "percent": 40, "size_mb": 27}],
        "on, failed": [True, {"state": "failed", "error": "The voice model couldn't be downloaded. Check you're online, "
                                                          "then turn this off and on again.", "size_mb": 27}],
        "off, failed before": [False, {"state": "failed", "error": "x", "size_mb": 27}],
        "on, ready": [True, {"state": "ready", "size_mb": 27}],
        "off, here": [False, {"state": "ready", "size_mb": 27}],
    }
    script = fn + "\nconst cases = " + json.dumps(cases) + ";\n" + \
        "const out = {}; for (const k in cases) out[k] = voiceStatus(...cases[k]);\nconsole.log(JSON.stringify(out));"
    got = json.loads(subprocess.run([NODE, "-e", script], capture_output=True, text=True, encoding="utf-8", check=True).stdout)
    assert got == {
        "off, not here": "Turning this on downloads the voice model (27 MB), once.",
        "on, fetching": "Downloading the voice model (27 MB)… 40%",
        "on, failed": "The voice model couldn't be downloaded. Check you're online, then turn this off and on again.",
        "off, failed before": "Turning this on downloads the voice model (27 MB), once.",
        "on, ready": "",
        "off, here": "",
    }
