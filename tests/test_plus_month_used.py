"""This month's Waffler Plus is used up: Waffler carries on another way.

The price card and the terms promise it: "If you use up your allowance,
Waffler carries on using your device, or your own key." It did not: a
dictation failed and waited under Not sent, and a meeting was not written
down, every time until the next month, with a key or the model on this
computer there to use. Now the month's allowance (402 `minutes_cap` and
`month_used`) goes the way a fault on the service's side already went
(tests/test_plus_service_fault.py, tests/test_plus_meetings_service_fault.py):
the person's key, else the model on this computer, with one quiet line. With
neither, the recording is kept and the service's own sentence says why.
"""
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

import _pipeline_harness as H  # noqa: E402
import transcribe_whisper as tw  # noqa: E402
import user_messages as um  # noqa: E402
from meetings import llm, transcribe as mt  # noqa: E402
from meetings.service import Service  # noqa: E402
from meetings.store import Store  # noqa: E402
from src import account  # noqa: E402
from test_plus_dictation import RAW, dictate, pipeline, plus as _dictation_plus, transcriber, wav  # noqa: E402
from test_plus_meetings import _meeting, _waiting, plus as _meeting_plus  # noqa: E402
from test_plus_meetings_service_fault import _asked_plus, _nothing_else, key  # noqa: E402,F401
from test_plus_write import Provider, chat, plus as _write_plus, styler  # noqa: E402

said, met, wrote = _dictation_plus, _meeting_plus, _write_plus      # the three stand-ins, by what they are for

MINUTES = (402, "The month's minutes are used up.", "minutes_cap")
MONTH = (402, "You have used this month's Waffler Plus.", "month_used")
USED = [(MINUTES, account.PLUS_MINUTES_USED), (MONTH, account.PLUS_MONTH_USED)]


# ── a dictation ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("refusal", [MINUTES, MONTH], ids=lambda r: r[2])
def test_the_dictation_goes_through_the_key(said, monkeypatch, refusal):
    said.dictate_refusal = refusal
    t, cloud = transcriber(monkeypatch)
    assert t.transcribe_sync(wav()) == "from my own key" and cloud.calls == 1
    assert t.last_plus_gone == "used_up" and t.last_plus is None


def test_with_no_key_it_is_heard_on_this_computer(said, monkeypatch):
    said.model, said.dictate_refusal = "ready", MINUTES
    t, cloud = transcriber(monkeypatch, groq="")
    assert t.transcribe_sync(wav()) == "heard on this computer" and cloud.calls == 0
    assert t.last_plus_gone == "used_up"


def test_plus_is_asked_again_only_now_and_then_and_is_back_with_the_new_month(said, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(tw.time, "monotonic", lambda: clock[0])
    said.dictate_refusal = MINUTES
    t, cloud = transcriber(monkeypatch)
    asked = lambda: len(said.calls("POST", "/api/dictate"))  # noqa: E731
    t.transcribe_sync(wav())
    clock[0] += 60
    t.transcribe_sync(wav())
    assert asked() == 1 and cloud.calls == 2 and t.last_plus_gone == "used_up", "the reason is still the month"
    said.dictate_refusal = None
    clock[0] += tw.PLUS_REST_S
    assert t.transcribe_sync(wav()) == RAW and t.last_plus_gone == ""


@pytest.mark.parametrize("refusal, sentence", USED + [((503, "Busy.", ""), account.DICTATE_BUSY)])
def test_with_nothing_else_every_try_is_kept_with_the_services_sentence(said, monkeypatch, refusal, sentence):
    """The second one too: Plus does not rest when there is nothing to rest it for."""
    said.dictate_refusal = refusal
    t, _ = transcriber(monkeypatch, groq="")
    for _ in range(2):
        with pytest.raises(tw.PlusError) as e:
            t.transcribe_sync(wav())
        assert str(e.value) == sentence


def test_it_is_pasted_with_one_quiet_line(said, monkeypatch):
    said.dictate_refusal = MINUTES
    p = dictate(pipeline(said, monkeypatch))
    assert p.clipboard.pastes and p.cloud.calls == 1 and not H.history(p)[-1].get("failed")
    (toast,) = p.overlay.toasts()
    assert toast["heading"] == "Plus used up. Using your key." and p.stored == []
    for local, using in ((False, "your key"), (True, "this computer")):
        heading, body = um.plus_gone_message("used_up", local)
        assert heading == f"Plus used up. Using {using}." and len(heading.split()) <= 6
        assert body == (f"This month's Waffler Plus is used up, so this dictation used {using}. "
                        "Your words were pasted as usual.")


def test_the_words_came_but_the_months_writing_is_used_and_the_key_tidies_them(said, monkeypatch):
    said.clean_trouble = "month_used"
    p = dictate(pipeline(said, monkeypatch))
    assert p.styler.calls == 1 and p.cloud.calls == 0 and p.clipboard.pastes


def test_the_months_clean_ups_are_never_called_todays():
    body = um.cleanup_skipped_message("PLUS|month_used")[1]
    assert "This month's" in body and "tomorrow" not in body and "as you said them" in body
    assert um.cleanup_skipped_message("PLUS|model_calls_cap")[1] == um.PLUS_CLEANUP_USED


# ── a meeting ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("refusal", [MINUTES, MONTH], ids=lambda r: r[2])
def test_the_meeting_is_written_down_with_the_key(met, key, refusal):
    met.transcribe_refusals = [refusal]
    note = _meeting(Service(store=Store()))
    assert [s["text"] for s in note["segments"]] == ["From my own key."]
    assert note["error"] == "" and note["summary"] and _waiting(note["id"]) == []
    assert _asked_plus(met) == 1


@pytest.mark.parametrize("refusal, sentence", USED)
def test_a_meeting_with_nothing_else_keeps_its_audio_and_says_the_month_is_used(met, monkeypatch, refusal, sentence):
    _nothing_else(monkeypatch)
    met.transcribe_refusals = [refusal]
    service = Service(store=Store())
    note = _meeting(service)
    assert note["error"] == sentence and note["segments"] == [], "never 'isn't working right now'"
    assert _waiting(note["id"]) and service.has_audio(note["id"])


def test_the_notes_are_written_with_the_key(met, key):
    met.write_refusals = [MONTH]
    note = _meeting(Service(store=Store()))
    assert note["summary"] and note["error"] == "" and key["written"] == [llm.notes_system("anthropic")]


def test_notes_with_no_other_writer_say_the_month_is_used(met, monkeypatch):
    _nothing_else(monkeypatch)
    met.write_refusals = [MONTH, MONTH, MONTH]
    note = _meeting(Service(store=Store()))
    assert note["segments"] and note["summary"] == "" and note["error"] == account.PLUS_MONTH_USED


def test_todays_limits_are_still_their_own_sentence(met, key):
    met.write_refusals = [(402, "Today's requests are used.", "model_calls_cap")]
    note = _meeting(Service(store=Store()))
    assert note["error"] == account.MODEL_CALLS_CAP and key["written"] == []


def test_the_check_before_a_meeting_says_the_month_is_used_not_that_plus_broke(monkeypatch):
    from test_preflight import line, make, refused, run
    mic = line(run(make(monkeypatch, transcribe=refused("plus_down", account.PLUS_MINUTES_USED))), "mic")
    assert mic["state"] == "fail" and mic["line"].startswith(account.PLUS_MINUTES_USED)
    assert mic["fix"]["target"] == "account"


# ── Transforms and Command mode ──────────────────────────────────────────────

def test_a_transform_uses_the_key(wrote):
    wrote.write_refusals = [MONTH]
    groq = Provider("From my own key.")
    assert chat(styler(groq)).text == "From my own key." and groq.calls == 1


def test_a_transform_with_no_key_says_the_month_is_used(wrote):
    from style_openai import ChatError
    wrote.write_refusals = [MONTH]
    with pytest.raises(ChatError) as e:
        chat(styler())
    assert e.value.reason == "PLUS|" + account.PLUS_MONTH_USED
