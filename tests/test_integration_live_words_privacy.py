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
    # This computer's own load and power never decide a test (live words rest
    # under load and in Low Power Mode), as in tests/test_meetings_live_words.py.
    monkeypatch.setattr(lw, "battery_saver", lambda: False)
    monkeypatch.setattr(lw._Load, "read", lambda self: 0.1)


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


def test_where_it_went_still_names_the_live_words_provider_after_transcribe_again(monkeypatch, tmp_path):
    """Live words with a key note that the provider heard some of the meeting
    (where it went). "Transcribe again" forgot every "heard" fact before the
    new lines said who heard them, so a meeting written down by Waffler Plus,
    with live words sent to Groq while it recorded, then said only "Heard by
    Waffler Plus". What went to Groq while it recorded still went."""
    import numpy as np
    from _meeting_fakes import FakeClock, speech
    from meetings import route
    from meetings.store import Store
    from test_meetings_live_words import _play, _silence
    sent = []

    def provider(audio, key, base_url, model, language, prompt=""):
        sent.append(len(audio))
        return [{"start": 0.0, "end": len(audio) / 16000, "text": "Words from the provider.", "avg_logprob": -0.2,
                 "no_speech_prob": 0.02}]
    monkeypatch.setattr(mt, "_call_openai_compatible", provider)
    store = Store(tmp_path / "m.db")
    try:
        store.set_settings({"live_words": True, "live_words_cloud": True, "transcribe_provider": "groq"})
        nid = store.create_note(title="A meeting")["id"]
        clock = FakeClock(1000.0)
        live = lw.LiveWords(store, clock=clock, run=False)
        live.begin(nid, 1, 0.0, ["mic"])
        assert live.state()["engine"] == "cloud"
        _play(live, clock, {"mic": np.concatenate([speech(4.0), _silence(1.0)] * 3)})
        live.end()
        assert sent and route.facts(store, nid)["heard"] == ["groq"]
        store.chunks_written(nid, [])                          # the transcript, by Waffler Plus
        route.heard_by("plus")
        store.add_chunk_lines(nid, [{"source": "mic", "start_s": 0.0, "end_s": 3.0, "text": "Hello."}], ["c1"])
        store.replace_transcript(nid, rewriting=True)          # Transcribe again, by Plus once more
        route.heard_by("plus")
        store.add_segments(nid, [{"source": "mic", "start_s": 0.0, "end_s": 3.0, "text": "Hello there."}])
        assert set(route.facts(store, nid)["heard"]) == {"groq", "plus"}, route.facts(store, nid)
    finally:
        store.close()


def test_settings_do_not_offer_the_key_when_meetings_stay_on_this_computer():
    info = meetings_bridge._live_info({"live_words": True, "transcribe_provider": "local"})
    assert info["provider"] == "" and info["cost"] == ""
    assert meetings_bridge._live_info({"live_words": True})["provider"] == "groq", "offered otherwise, as before"
