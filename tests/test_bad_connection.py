"""A long journey with no internet, or hardly any: every kept dictation is still sent.

22 December 2026, on a train losing 40% of its packets. The Not sent card says "Waffler will
send it when you're back online", but three tries, all over within half an hour of no signal,
were all a card ever got. And a connection that never opened reads "Request timed out.", so it
was put down to a slow provider. With the model on this computer downloaded, one refused key or
one stalled request was enough for it not to be asked.

No network and no keys: the providers are fakes raising the SDKs' own errors.
"""
import sys
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

import groq  # noqa: E402
import openai  # noqa: E402

import transcribe_whisper as tw  # noqa: E402
import unsent  # noqa: E402
from _pipeline_harness import history, make_pipeline, speech_wav  # noqa: E402
from test_trust_offline import _dictate, _local, offline  # noqa: E402,F401

_REQ = httpx.Request("POST", "https://api.openai.com/v1/audio/transcriptions")


def never_opened(sdk=openai):
    """What the SDKs raise when connecting runs out of time: it says "Request timed out."."""
    try:
        try:
            raise httpx.ConnectTimeout("_ssl.c:1011: The handshake operation timed out")
        except httpx.ConnectTimeout as e:
            raise sdk.APITimeoutError(request=_REQ) from e
    except sdk.APITimeoutError as e:
        return e


def no_answer():
    try:
        try:
            raise httpx.ReadTimeout("The read operation timed out")
        except httpx.ReadTimeout as e:
            raise openai.APITimeoutError(request=_REQ) from e
    except openai.APITimeoutError as e:
        return e


def refused_key():
    return groq.AuthenticationError("Error code: 401 - Invalid API Key",
                                    response=httpx.Response(401, request=_REQ), body=None)


class Fake:
    def __init__(self, error):
        self.error, self.calls = error, 0
        self.audio = self.transcriptions = self

    def create(self, **kw):
        self.calls += 1
        raise self.error


def two_providers(groq_error, openai_error):
    t = object.__new__(tw.WhisperTranscriber)
    t._backend = t._cloud_backend = "groq"
    t._cloud_order = ["groq", "openai"]
    t._groq_skip_until = 0.0
    t.model = "whisper-1"
    t._groq_client, t.client = Fake(groq_error), Fake(openai_error)
    return t


# ── a journey longer than three tries ───────────────────────────────────────

def test_hours_with_no_connection_do_not_use_up_the_tries(offline, monkeypatch):
    _local(monkeypatch, state="missing")
    p = _dictate(make_pipeline(offline, transcriber=two_providers(never_opened(groq), never_opened())))
    for _ in range(12):
        p._drain_unsent("the regular check", ignore_backoff=True)
        [card] = history(p)
        assert card["not_sent_reason"] == unsent.REASON_OFFLINE
        assert card["will_retry"] is True
    p.transcriber.transcribe_sync = lambda *a, **k: "ok so ship it on monday"
    p._drain_unsent("the regular check", ignore_backoff=True)
    [card] = history(p)
    assert card.get("failed") is None and card["styled"] == "Ok so ship it on monday."
    assert "offline_tries" not in card


def test_with_no_connection_the_waits_grow_to_five_minutes_and_stay_there():
    now = datetime(2026, 12, 22, 10, 0, 0)
    card = {"failed": True, "timestamp": now.isoformat(), "not_sent_reason": "offline"}
    waits = []
    for _ in range(6):
        waited = next(s for s in range(0, 2000, 10)
                      if unsent.auto_retry_due(card, now + timedelta(seconds=s)))
        waits.append(waited)
        now += timedelta(seconds=waited)
        card = unsent.with_attempt(card, auto=True, reason="offline", now=now)
    assert waits == [60, 300, 300, 300, 300, 300]


def test_tries_a_provider_took_are_still_three_at_most():
    now = datetime.now()
    card = {"failed": True, "timestamp": now.isoformat(), "not_sent_reason": "offline"}
    for reason in ("offline", "timeout", "offline", "rate_limited", "offline", "timeout"):
        assert card.get("will_retry", True) is True
        card = unsent.with_attempt(card, auto=True, reason=reason, now=now)
    assert card["auto_attempts"] == unsent.AUTO_MAX_ATTEMPTS and card["will_retry"] is False


def test_a_day_later_it_waits_for_try_again_as_before():
    now = datetime.now()
    card = {"failed": True, "timestamp": (now - timedelta(hours=25)).isoformat(), "not_sent_reason": "offline"}
    assert unsent.auto_retry_due(card, now, ignore_backoff=True) is False


# ── what went wrong is named for what it was ────────────────────────────────

@pytest.mark.parametrize("error, reason", [
    (never_opened(), unsent.REASON_OFFLINE),
    (never_opened(groq), unsent.REASON_OFFLINE),
    (no_answer(), unsent.REASON_TIMEOUT),
    (openai.APIConnectionError(request=_REQ), unsent.REASON_OFFLINE),
    (refused_key(), unsent.REASON_BLOCKED),
    (RuntimeError("no transcription backend available"), unsent.REASON_OFFLINE),
    (RuntimeError("something else"), unsent.REASON_ERROR),
], ids=["never-opened-openai", "never-opened-groq", "no-answer", "no-connection", "key", "none", "other"])
def test_a_connection_that_never_opened_is_not_a_slow_provider(error, reason):
    assert unsent.classify_reason(unsent.reason_text(error)) == reason


def test_a_refused_key_does_not_hide_that_the_other_could_not_be_reached():
    t = two_providers(refused_key(), never_opened())
    t._cloud_order = ["openai", "groq"]
    with pytest.raises(openai.APITimeoutError):
        t._dispatch_one(speech_wav(3.0))


# ── the model on this computer steps in ─────────────────────────────────────

@pytest.mark.parametrize("groq_error, openai_error", [
    (refused_key(), never_opened()),
    (never_opened(groq), no_answer()),
    (refused_key(), no_answer()),
], ids=["dead-key-and-no-connection", "no-connection-and-no-answer", "dead-key-and-no-answer"])
def test_the_model_here_hears_it_when_nothing_else_could(offline, monkeypatch, groq_error, openai_error):
    heard = _local(monkeypatch)
    p = _dictate(make_pipeline(offline, transcriber=two_providers(groq_error, openai_error)))
    assert len(heard) == 1
    assert history(p)[0]["styled"] == "Ok so ship it on monday."


def test_keys_that_are_all_refused_are_not_a_bad_connection(offline, monkeypatch):
    heard = _local(monkeypatch)
    _dictate(make_pipeline(offline, transcriber=two_providers(
        refused_key(), openai.AuthenticationError("Error code: 401", response=httpx.Response(401, request=_REQ), body=None))))
    assert heard == []
