"""Dictating with no network: nothing is lost, and the model here is used when it is downloaded.

What the dictation audit (December 2026) found, end to end with the real
transcriber and a speech service that cannot be reached:

* The recording is kept as a Not sent card ("Waffler couldn't reach Groq ...
  Waffler will send it when you're back online"), and it is sent by itself
  once a provider answers. Nothing is lost. That was already so, and is pinned
  here.
* But a person with the model on this computer downloaded (Settings, Speech
  to text) and a provider chosen got that card all the same: the words waited
  for the network while the model that could have heard them sat on disk.
  Now, when every provider failed because it could not be reached (no
  connection, or a network that refuses it, such as a VPN), and the model
  here is ready, it hears the dictation instead, and the words are pasted as
  usual. If it cannot (it is not downloaded, or fails), the card is kept
  exactly as before, with the network as the reason.

No network, no keys: the providers are fakes raising the SDKs' own errors.
"""
import os
import sys
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

import groq  # noqa: E402

import local_stt  # noqa: E402
import transcribe_whisper as tw  # noqa: E402
import unsent  # noqa: E402
from _pipeline_harness import fast_limits, history, make_pipeline, run_process, speech_wav  # noqa: E402

_REQ = httpx.Request("POST", "https://api.groq.com/openai/v1/audio/transcriptions")


class Unreachable:
    """A Groq client on a computer with no connection."""

    def __init__(self):
        self.calls = 0
        self.audio = self
        self.transcriptions = self
        self.online = False

    def create(self, **kw):
        self.calls += 1
        if not self.online:
            raise groq.APIConnectionError(request=_REQ)
        return "ok so ship it on monday" if kw["response_format"] == "text" else _Words()


class _Words:
    text = " ok so ship it on monday"
    segments = None


class Blocked(Unreachable):
    def create(self, **kw):
        self.calls += 1
        raise groq.PermissionDeniedError("Error code: 403 - Access denied",
                                         response=httpx.Response(403, request=_REQ), body=None)


def _transcriber(client):
    t = object.__new__(tw.WhisperTranscriber)
    t._backend = t._cloud_backend = "groq"
    t._cloud_order = ["groq", "openai"]
    t._groq_skip_until = 0.0
    t._groq_client = client
    t.client = None
    return t


@pytest.fixture
def offline(monkeypatch, tmp_path):
    fast_limits(monkeypatch, TRANSCRIBE_DEADLINE_MIN_S=5, TRANSCRIBE_DEADLINE_BASE_S=5,
                TRANSCRIBE_DEADLINE_MAX_S=5)
    monkeypatch.setattr(tw, "_retry_sleep", lambda s: None)
    monkeypatch.setattr(tw, "load_vocab", lambda: [])
    monkeypatch.setattr(tw, "load_settings", lambda: {})
    monkeypatch.setattr(local_stt, "mode_is_local", lambda stored=None: False)
    return tmp_path


def _local(monkeypatch, state="ready", text="ok so ship it on monday", error=None):
    heard = []
    monkeypatch.setattr(local_stt, "model_status", lambda stored=None: {"state": state})

    def transcribe(audio, language=None, prompt=None):
        heard.append(len(audio))
        if error is not None:
            raise error
        return text
    monkeypatch.setattr(local_stt, "transcribe", transcribe)
    return heard


def _dictate(p):
    run_process(p).join(10)
    return p


# ── no model here: the card, as before ──────────────────────────────────────

def test_no_connection_keeps_the_recording_and_says_so(offline, monkeypatch):
    _local(monkeypatch, state="missing")
    client = Unreachable()
    p = _dictate(make_pipeline(offline, transcriber=_transcriber(client)))
    [card] = history(p)
    assert card["failed"] and card["not_sent_reason"] == unsent.REASON_OFFLINE
    assert Path(card["audio_path"]).exists() and card["will_retry"] is True
    [toast] = p.overlay.toasts()
    assert toast["heading"] == "Not sent"
    assert "couldn't reach Groq" in toast["body"] and "back online" in toast["body"]
    assert p.clipboard.pastes == []
    # Back online: the waiting card is sent by itself and filled with the words.
    client.online = True
    p._drain_unsent("test", ignore_backoff=True)
    assert history(p)[0].get("failed") is None
    assert history(p)[0]["styled"] == "Ok so ship it on monday."


# ── the model here is ready: it hears the dictation ─────────────────────────

def test_no_connection_with_the_model_here_pastes_the_words(offline, monkeypatch):
    heard = _local(monkeypatch)
    p = _dictate(make_pipeline(offline, transcriber=_transcriber(Unreachable())))
    assert heard, "the model on this computer heard it"
    assert p.clipboard.pastes == ["Ok so ship it on monday."]
    [entry] = history(p)
    assert not entry.get("failed") and entry["provider"]["stt"] == "local"


def test_a_vpn_that_refuses_the_provider_also_uses_the_model_here(offline, monkeypatch):
    heard = _local(monkeypatch)
    p = _dictate(make_pipeline(offline, transcriber=_transcriber(Blocked())))
    assert heard and p.clipboard.pastes == ["Ok so ship it on monday."]


def test_the_model_here_failing_keeps_the_card_with_the_network_reason(offline, monkeypatch):
    _local(monkeypatch, error=local_stt.LocalSTTError("The model could not run.", "failed"))
    p = _dictate(make_pipeline(offline, transcriber=_transcriber(Unreachable())))
    [card] = history(p)
    assert card["failed"] and card["not_sent_reason"] == unsent.REASON_OFFLINE
    assert card["will_retry"] is True


def test_a_provider_that_answered_with_an_error_is_not_offline(offline, monkeypatch):
    """A limit, a refused key, a server error: the network works, the model
    here is not asked (the person chose the provider), and the card is kept."""
    heard = _local(monkeypatch)

    class Limited(Unreachable):
        def create(self, **kw):
            raise groq.RateLimitError("Error code: 429", response=httpx.Response(429, request=_REQ),
                                      body=None)
    p = _dictate(make_pipeline(offline, transcriber=_transcriber(Limited())))
    assert heard == []
    assert history(p)[0]["not_sent_reason"] == unsent.REASON_RATE_LIMITED


def test_the_next_dictation_goes_to_the_provider_again(offline, monkeypatch):
    _local(monkeypatch)
    client = Unreachable()
    t = _transcriber(client)
    assert t.transcribe_sync(speech_wav(3.0)) == "ok so ship it on monday"
    assert t._backend == "local"
    client.online = True
    before = client.calls
    t.transcribe_sync(speech_wav(3.0))
    assert client.calls > before and t._backend == "groq"
