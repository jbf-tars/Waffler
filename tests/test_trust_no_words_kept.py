"""A take with a clear voice in it that comes back with no words is kept.

Found in the dictation audit (December 2026). When speech to text came back
empty (the provider sent nothing, or one of the filters threw its words away
as invented) the dictation simply ended: no Journal card, no Try again, and
the message was "We couldn't hear you. Check your mic is connected and not
muted." That is wrong when the microphone plainly heard someone: the person
spoke for several seconds and has nothing to show for it. The recording was
at most in the recent-audio folder, which nothing in the Journal points at.

Now, with a second or more of voice beyond doubt (the strict measure,
transcribe_whisper._voiced_seconds) and no words, the recording is kept as a
Not sent card: no words came back, Try again sends it, and it is not sent by
itself (a provider that heard nothing once is likely to hear nothing again, and
each try is paid for). A quiet take, a cough or a brush of the key is as
before: no card.

The real pipeline from app.py runs against tests/_pipeline_harness.py: no
network, no keys, no clipboard, no overlay.
"""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

import unsent  # noqa: E402
from _pipeline_harness import (  # noqa: E402
    FakeTranscriber, fast_limits, history, make_pipeline, run_process,
)
from test_ui_logic import js, needs_node  # noqa: E402


@pytest.fixture
def limits(monkeypatch):
    fast_limits(monkeypatch)


def _dictate(p, timeout=5):
    worker = run_process(p)
    worker.join(timeout)
    assert not worker.is_alive()
    return p


def _heard_nothing(voiced):
    t = FakeTranscriber(text="")
    t.last_voiced_seconds = voiced
    return t


def test_a_clear_voice_with_no_words_is_kept_as_a_card(tmp_path, limits):
    p = _dictate(make_pipeline(tmp_path, transcriber=_heard_nothing(4.2)))
    [card] = history(p)
    assert card["failed"] is True
    assert card["not_sent_reason"] == unsent.REASON_NO_WORDS
    assert Path(card["audio_path"]).exists(), "the recording is on disk"
    assert card["will_retry"] is False, "not sent again by itself"
    assert p.clipboard.pastes == [] and p.clipboard.copies == []
    [toast] = p.overlay.toasts()
    assert "couldn't hear you" not in toast["heading"].lower()
    assert "Journal" in toast["body"]
    assert p.page.statuses[-1] == "not_sent"


def test_try_again_is_offered_and_works(tmp_path, limits):
    p = _dictate(make_pipeline(tmp_path, transcriber=_heard_nothing(4.2)))
    [card] = history(p)
    p.transcriber.text = "ok so ship it on monday"
    result = p.resend_unsent(card["unsent_id"])
    assert result["ok"] is True
    assert history(p)[0]["styled"] == "Ok so ship it on monday."


def test_it_is_not_sent_by_itself():
    card = {"failed": True, "timestamp": "2026-12-07T10:00:00", "unsent_id":
            "recording-2026-12-07T10-00-00.wav", "not_sent_reason": unsent.REASON_NO_WORDS}
    from datetime import datetime
    assert not unsent.auto_retry_due(card, now=datetime(2026, 12, 7, 10, 30), ignore_backoff=True)
    assert not unsent.will_auto_retry(card, now=datetime(2026, 12, 7, 10, 30))
    assert not unsent.is_waiting(card)


@pytest.mark.parametrize("voiced", [None, 0.0, 0.4, 0.9])
def test_no_clear_voice_is_as_before_no_card(tmp_path, limits, voiced):
    p = _dictate(make_pipeline(tmp_path, transcriber=_heard_nothing(voiced)))
    assert history(p) == []
    assert [t["heading"] for t in p.overlay.toasts()] == ["We couldn't hear you"]


@needs_node
def test_the_card_says_what_happened_and_offers_try_again():
    card = {"failed": True, "unsent_id": "recording-2026-12-07T10-00-00.wav",
            "not_sent_reason": "no_words", "provider_name": "Groq"}
    view = js(f"L.notSentView({json.dumps(card)})")
    assert view["canRetry"] is True
    # The microphone heard someone: the card says so, not "couldn't hear you".
    assert view["text"].startswith("Waffler heard you speak but couldn't make out any words.")
    assert view["next"] == "Click Try again to send it now."


def test_the_message_matches_the_card():
    heading, body = unsent.toast_text(unsent.REASON_NO_WORDS, "Groq")
    assert heading == "No words came back"
    assert body.startswith("Waffler heard you speak but couldn't make out any words.")
    assert "Journal" in body
