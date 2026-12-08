"""Where a dictation's time goes, on one line of app.log, numbers only.

The dictation audit (December 2026) wanted to say where the wait between the
key coming up and the words appearing comes from. app.log said how long
speech to text, the clean-up and the paste took, and nothing about stopping
the recording, the checks before speech to text, the Vocabulary, the style
and snippets after the clean-up, the quality checks or the Journal write, nor
how long the person actually waited. One line now has every stage:

    [pipeline] timing: stop=152ms checks=1ms speech=412ms vocab=0ms
        cleanup=356ms finish=0ms paste=63ms key-up-to-words=985ms
        quality=2ms save=4ms total=991ms

The real pipeline runs against tests/_pipeline_harness.py with a speech
service and a clean-up that take a known time: no network, no keys.
"""
import re
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

import pipeline_watchdog as pw  # noqa: E402
from _pipeline_harness import (  # noqa: E402
    FakeStyler, FakeTranscriber, fast_limits, make_pipeline, run_process,
)


class SlowTranscriber(FakeTranscriber):
    def transcribe_sync(self, audio_bytes):
        time.sleep(0.25)
        return super().transcribe_sync(audio_bytes)


class SlowStyler(FakeStyler):
    def style(self, transcript, app_context=None):
        time.sleep(0.15)
        return super().style(transcript, app_context=app_context)


def _timing(p):
    lines = [line for line in p.logged if line.startswith("[pipeline] timing:")]
    assert len(lines) == 1, p.logged
    return lines[0], {k: float(v) for k, v in re.findall(r"([a-z\-]+)=(\d+)ms", lines[0])}


def test_every_stage_is_on_one_line(tmp_path, monkeypatch):
    fast_limits(monkeypatch, TRANSCRIBE_DEADLINE_MIN_S=5, TRANSCRIBE_DEADLINE_BASE_S=5,
                TRANSCRIBE_DEADLINE_MAX_S=5, STYLE_DEADLINE_S=5)
    p = make_pipeline(tmp_path, transcriber=SlowTranscriber(), styler=SlowStyler())
    run_process(p).join(5)
    line, ms = _timing(p)
    for stage in ("stop", "checks", "speech", "vocab", "cleanup", "finish", "paste",
                  "quality", "save", "key-up-to-words", "total"):
        assert stage in ms, stage
    assert 240 <= ms["speech"] < 600
    assert 140 <= ms["cleanup"] < 500
    assert ms["speech"] + ms["cleanup"] <= ms["key-up-to-words"] <= ms["total"] + 1


def test_the_line_has_no_words_in_it(tmp_path, monkeypatch):
    fast_limits(monkeypatch)
    p = make_pipeline(tmp_path)
    run_process(p).join(5)
    line, _ms = _timing(p)
    for word in ("ship", "monday", "Ok"):
        assert word not in line


def test_the_clock_counts_each_stage_from_the_one_before():
    now = [100.0]
    clock = pw.StageClock(clock=lambda: now[0])
    now[0] += 0.150
    clock.mark("stop")
    now[0] += 0.400
    clock.mark("speech")
    clock.words_ready()
    now[0] += 0.010
    clock.mark("save")
    assert clock.line() == ("[pipeline] timing: stop=150ms speech=400ms save=10ms "
                            "key-up-to-words=550ms total=560ms")
