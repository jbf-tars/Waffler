"""A provider that no longer accepts the person's key, with another one to take over.

Found on the owner's Mac (22 Dec 2026): the Groq key had been refused 108
times. Every dictation still worked, because OpenAI did it, at OpenAI's price;
only app.log said why. Now the person is told, once a week for each provider,
with a button for the page where a new key goes. Another provider taking over
because of the network still says nothing: that passes by itself.
"""
import json
import sys
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

import _net_fakes as nf  # noqa: E402
import _pipeline_harness as H  # noqa: E402
import net_health as nh  # noqa: E402
import notifier as N  # noqa: E402
import user_messages as um  # noqa: E402
from test_vpn_failover_cleanup import TEXT, chat_works, styler  # noqa: E402
from test_vpn_failover_notice import FailedOverStyler, FailedOverTranscriber, dictate  # noqa: E402

WEEK = 7 * 24 * 3600
REFUSED = {"provider": "groq", "used": "openai", "kind": "key", "stage": "speech"}


def refuses_the_key():
    def mode(p, request, t):
        p.net.now += 0.1
        return httpx.Response(401, content=json.dumps({"error": {"message": "Invalid API Key"}}),
                              headers={"content-type": "application/json"})
    return mode


@pytest.fixture
def net(monkeypatch):
    return nf.FakeNet(monkeypatch)


@pytest.fixture
def limits(monkeypatch):
    H.fast_limits(monkeypatch)


def test_the_speech_records_it(net):
    t, g, o = nf.transcriber(net, refuses_the_key(), nf.works("from openai"))
    assert t._dispatch_one(nf.AUDIO) == "from openai"
    assert t.last_failovers == [REFUSED]


def test_the_cleanup_records_it(net):
    s, g, c, o = styler(net, groq=refuses_the_key(), openai=chat_works())
    _, usage = s.style(TEXT)
    assert usage["failovers"] == [dict(REFUSED, stage="cleanup")]


def test_with_nobody_to_take_over_it_is_the_message_it_always_was(net):
    t, g, o = nf.transcriber(net, refuses_the_key(), refuses_the_key())
    with pytest.raises(Exception):
        t._dispatch_one(nf.AUDIO)
    assert getattr(t, "last_failovers", []) == []


@pytest.mark.parametrize("where", ["speech", "cleanup"])
def test_the_person_is_told_after_the_paste(tmp_path, limits, where):
    kw = ({"transcriber": FailedOverTranscriber([REFUSED])} if where == "speech"
          else {"styler": FailedOverStyler([dict(REFUSED, stage="cleanup")])})
    p = dictate(H.make_pipeline(tmp_path, **kw))
    assert p.clipboard.pastes == ["Ok so ship it on monday."]
    assert [t["heading"] for t in p.overlay.toasts()] == ["Groq key refused"]
    assert "OpenAI" in p.overlay.toasts()[0]["body"]


def test_speech_and_cleanup_refused_is_said_once():
    events = [REFUSED, dict(REFUSED, stage="cleanup"), dict(REFUSED, kind="blocked"), "junk", None]
    assert nh.refused_keys(events) == [REFUSED]


def test_once_a_week_for_each_provider():
    clock = [1_000_000.0]
    n = N.Notifier(clock=lambda: clock[0])
    assert n.request("key_refused_groq").show is True
    clock[0] += WEEK - 60
    assert n.request("key_refused_groq").show is False
    assert n.request("key_refused_openai").show is True, "another key is another message"
    clock[0] += 120
    assert n.request("key_refused_groq").show is True


def test_the_words_are_plain():
    for provider in nh.REFUSED_KEY_KINDS:
        heading, body = um.key_refused_message(provider, "openai")
        for jargon in ("API", "401", "!", "auth"):
            assert jargon not in heading + body
