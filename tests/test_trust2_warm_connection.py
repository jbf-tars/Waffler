"""The providers are connected while the person speaks, so the request leaves the moment the key comes up.

Round two of the dictation audit (December 2026). The SDK clients kept a
connection for five seconds after a request, so a dictation after any longer
pause opened a new one (name lookup, TCP, TLS) after the key came up, for
speech to text and again for the clean-up. Now (src/provider_link.py) the
speech and clean-up clients are connected at key-down with one small GET of
the model's description through the very client the dictation uses, they keep
an idle connection for 20 s, a long take connects again every 15 s, and
pressing repeatedly is not a stream of requests.

Real SDK clients over httpx.MockTransport: nothing leaves the computer.
"""
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

import groq  # noqa: E402
import openai  # noqa: E402

import _pipeline_harness as H  # noqa: E402
import provider_link  # noqa: E402
import style_openai as so  # noqa: E402
import transcribe_whisper as tw  # noqa: E402
from _pipeline_harness import make_pipeline, wait_for  # noqa: E402


class Seen:
    """A provider that answers every request and remembers it."""

    def __init__(self, status=200, error=None):
        self.requests = []
        self.status = status
        self.error = error

    def __call__(self, request):
        self.requests.append((request.method, request.url.path, dict(request.extensions.get("timeout", {}))))
        if self.error is not None:
            raise self.error
        return httpx.Response(self.status, json={"id": "m", "object": "model", "created": 0,
                                                 "owned_by": "x"})


def groq_client(seen):
    return groq.Groq(api_key="gsk_test_not_a_key", max_retries=0,
                     http_client=httpx.Client(transport=httpx.MockTransport(seen)))


def openai_client(seen):
    return openai.OpenAI(api_key="sk-test-not-a-key", max_retries=0,
                         http_client=httpx.Client(transport=httpx.MockTransport(seen)))


def transcriber(groq_seen=None, openai_seen=None, order=("groq", "openai")):
    t = object.__new__(tw.WhisperTranscriber)
    t._backend = t._cloud_backend = "groq"
    t._cloud_order = list(order)
    t._groq_skip_until = t._openai_skip_until = 0.0
    t.model = "gpt-transcribe"
    t._groq_client = groq_client(groq_seen) if groq_seen is not None else None
    t.client = openai_client(openai_seen) if openai_seen is not None else None
    t._plus_would_take_it = lambda: False
    return t


@pytest.fixture(autouse=True)
def not_local(monkeypatch):
    monkeypatch.setattr(tw._local_stt, "mode_is_local", lambda *a, **k: False)


# ── the warm request ────────────────────────────────────────────────────────

def test_the_warm_request_is_one_small_get_through_the_dictations_own_client():
    seen = Seen()
    assert provider_link.warm(groq_client(seen), "whisper-large-v3") is True
    [(method, path, timeout)] = seen.requests
    assert method == "GET" and path == "/openai/v1/models/whisper-large-v3"
    assert timeout.get("connect") == provider_link.WARM_TIMEOUT_S


def test_any_answer_counts_and_a_failure_costs_nothing():
    assert provider_link.warm(groq_client(Seen(status=404)), "m") is True        # the connection is open
    assert provider_link.warm(groq_client(Seen(error=httpx.ConnectError("no"))), "m") is False
    assert provider_link.warm(object(), "m") is False                            # never raises


def test_the_clients_keep_an_idle_connection_long_enough_for_a_take():
    t = tw.WhisperTranscriber(api_key="sk-test-not-a-key", groq_api_key="gsk_test_not_a_key")
    for client in (t._groq_client, t.client):
        pool = client._client._transport._pool
        assert pool._keepalive_expiry == provider_link.KEEPALIVE_S
    s = so.OpenAIStyler(api_key="sk-test-not-a-key", groq_api_key="gsk_test_not_a_key",
                        cerebras_api_key="csk-test-not-a-key")
    for client in (s._groq_client, s.client, s._cerebras_client):
        assert client._client._transport._pool._keepalive_expiry == provider_link.KEEPALIVE_S
    assert provider_link.KEEPALIVE_S > provider_link.WARM_EVERY_S


def test_a_key_saved_in_settings_gets_the_same_kept_connection():
    t = tw.WhisperTranscriber(api_key="", groq_api_key="")
    t.set_groq_key("gsk_new_test_not_a_key")
    assert t._groq_client._client._transport._pool._keepalive_expiry == provider_link.KEEPALIVE_S


# ── which provider is connected ────────────────────────────────────────────

def test_speech_connects_to_the_first_provider_in_the_order():
    g, o = Seen(), Seen()
    assert transcriber(g, o).warm_connection() == "groq"
    assert [r[1] for r in g.requests] == ["/openai/v1/models/whisper-large-v3"] and o.requests == []
    g, o = Seen(), Seen()
    assert transcriber(g, o, order=("openai", "groq")).warm_connection() == "openai"
    assert [r[1] for r in o.requests] == ["/v1/models/gpt-transcribe"] and g.requests == []


def test_a_paused_provider_is_skipped_when_another_can_take_the_take():
    g, o = Seen(), Seen()
    t = transcriber(g, o)
    t._groq_skip_until = time.monotonic() + 60
    assert t.warm_connection() == "openai" and g.requests == []


def test_nothing_is_connected_for_the_model_on_this_computer_or_for_plus(monkeypatch):
    g = Seen()
    t = transcriber(g)
    monkeypatch.setattr(tw._local_stt, "mode_is_local", lambda *a, **k: True)
    assert t.warm_connection() == ""
    monkeypatch.setattr(tw._local_stt, "mode_is_local", lambda *a, **k: False)
    t._backend = "groq"
    t._plus_would_take_it = lambda: True
    assert t.warm_connection() == ""
    assert g.requests == []


def test_pressing_again_and_again_is_not_a_stream_of_requests():
    g = Seen()
    t = transcriber(g)
    for _ in range(5):
        t.warm_connection()
    assert len(g.requests) == 1


def test_the_clean_up_connects_to_its_first_provider_and_skips_one_in_cooldown(monkeypatch):
    g, o = Seen(), Seen()
    s = object.__new__(so.OpenAIStyler)
    s._provider_order = ["groq", "openai", "cerebras"]
    s._use_groq, s._use_cerebras = True, False
    s._groq_client, s.client, s._cerebras_client = groq_client(g), openai_client(o), None
    s._groq_model, s.model = "openai/gpt-oss-120b", "gpt-6-luna"
    s._groq_skip_until = s._cerebras_skip_until = s._openai_skip_until = 0.0
    s._local_cleanup = lambda: False
    assert s.warm_connection() == "groq"
    assert [r[1] for r in g.requests] == ["/openai/v1/models/openai/gpt-oss-120b"]
    s.__dict__.pop("_warm_gate")
    s._groq_skip_until = time.monotonic() + 60          # Groq's limit was reached
    assert s.warm_connection() == "openai"
    assert [r[1] for r in o.requests] == ["/v1/models/gpt-6-luna"]
    s.__dict__.pop("_warm_gate")
    s._local_cleanup = lambda: True
    assert s.warm_connection() == ""


# ── the app asks at key-down ────────────────────────────────────────────────

class Warmable:
    def __init__(self):
        self.warmed = threading.Event()
        self.calls = 0

    def warm_connection(self):
        self.calls += 1
        self.warmed.set()
        return "groq"


def test_key_down_connects_speech_and_clean_up(tmp_path):
    p = make_pipeline(tmp_path)
    p.transcriber.warm_connection = (speech := Warmable()).warm_connection
    p.styler.warm_connection = (cleanup := Warmable()).warm_connection
    p.is_recording, p._processing_id, p._current_press_id = False, 0, 0
    p.on_hotkey_press()
    assert speech.warmed.wait(2) and cleanup.warmed.wait(2)
    with p._processing_lock:
        p.is_recording = False


def test_with_the_clean_up_off_only_speech_is_connected(tmp_path):
    (tmp_path / "settings.json").write_text('{"cleanup": "off"}')
    p = make_pipeline(tmp_path)
    p.transcriber.warm_connection = (speech := Warmable()).warm_connection
    p.styler.warm_connection = (cleanup := Warmable()).warm_connection
    p._warm_connections()
    assert speech.warmed.wait(2)
    time.sleep(0.2)
    assert cleanup.calls == 0


def test_a_long_take_connects_again_while_it_records(tmp_path, monkeypatch):
    import types
    monkeypatch.setattr(provider_link, "WARM_EVERY_S", 0.1)
    p = make_pipeline(tmp_path)
    p.transcriber.warm_connection = (speech := Warmable()).warm_connection
    p.styler.warm_connection = Warmable().warm_connection
    with p._processing_lock:
        p.is_recording = True
    loop = threading.Thread(target=types.MethodType(p.ns["_level_loop"], p), daemon=True)
    loop.start()
    assert wait_for(lambda: speech.calls >= 3, timeout=3)
    with p._processing_lock:
        p.is_recording = False
    loop.join(2)


def test_a_warm_up_that_fails_never_reaches_the_take(tmp_path):
    p = make_pipeline(tmp_path)

    def broken():
        raise RuntimeError("no network")
    p.transcriber.warm_connection = broken
    p.styler.warm_connection = broken
    p._warm_connections()                                  # never raises
    H.run_process(p).join(5)
    assert p.clipboard.pastes == ["Ok so ship it on monday."]
