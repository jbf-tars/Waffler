"""Live words and the person's choice to keep meetings on this computer.

Found by the integration check of one-app (8 Dec 2026). A meeting's
transcript is never sent to a cloud service when the person chose to write
meetings down on this computer: a failure there waits for the model here,
"so that the audio stays on the device" (transcribe._transcribe_local). Live
words (src/meetings/live.py, merged last) chose their engine without asking
that: with the speech model not downloaded yet (just chosen, or still
downloading) and "Live words with my key" on from before, a meeting's audio
went to Groq while it recorded, although the person had chosen this
computer; and Settings offered "Live words with my key" in that mode too.

Now live words never use a key while meetings are written down on this
computer: none until the model here is ready, and Settings does not offer the
key (it says the free speech model is needed).
"""
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from _meeting_fakes import isolate  # noqa: E402
import local_stt  # noqa: E402
import meetings_bridge  # noqa: E402
from meetings import live as lw  # noqa: E402
from meetings import transcribe as mt  # noqa: E402


def _copies():
    """The engine's two copies: as `meetings` (here) and `src.meetings` (the bridge's)."""
    return (mt, meetings_bridge._engine("transcribe"))


@pytest.fixture(autouse=True)
def setup(monkeypatch):
    isolate(monkeypatch)
    for t in _copies():
        monkeypatch.setattr(t.keys, "get_key", lambda p: "made-up" if p == "groq" else "")
        monkeypatch.setattr(t, "_local_model_ready", lambda: False)
    monkeypatch.setattr(local_stt, "mode_is_local", lambda: False)


def test_live_words_never_use_a_key_when_meetings_stay_on_this_computer():
    assert lw.choose({"live_words": True, "live_words_cloud": True}) == ("cloud", ""), "the key, when asked"
    on_device = {"live_words": True, "live_words_cloud": True, "transcribe_provider": "local"}
    assert lw.choose(on_device) == ("", "setup"), "audio went to Groq although this computer was chosen"


def test_waffler_set_to_this_computer_counts_too(monkeypatch):
    monkeypatch.setattr(local_stt, "mode_is_local", lambda: True)
    assert lw.choose({"live_words": True, "live_words_cloud": True}) == ("", "setup")


def test_with_the_model_here_live_words_are_made_here_as_before(monkeypatch):
    for t in _copies():
        monkeypatch.setattr(t, "_local_model_ready", lambda: True)
    assert lw.choose({"live_words": True, "live_words_cloud": True, "transcribe_provider": "local"}) == ("local", "")


def test_settings_do_not_offer_the_key_when_meetings_stay_on_this_computer():
    info = meetings_bridge._live_info({"live_words": True, "transcribe_provider": "local"})
    assert info["provider"] == "" and info["cost"] == ""
    assert meetings_bridge._live_info({"live_words": True})["provider"] == "groq", "offered otherwise, as before"
