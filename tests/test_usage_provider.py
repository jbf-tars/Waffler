"""The usage entry names the provider that did the work, not the one asked first.

Found in the owner's usage log (22 Dec 2026): 98 dictations OpenAI turned into
words, after Groq refused the key, were entered as Groq's, at Groq's price.
"""
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

import _pipeline_harness as H  # noqa: E402


def heard_by(*args):
    ns = {}
    H._module_defs(ns, ("_heard_by",))
    return ns["_heard_by"](*args)


@pytest.mark.parametrize("info,backend,name", [
    ({"backend": "groq", "_last_cloud_provider": "openai"}, "groq", "openai"),
    ({"backend": "groq", "_last_cloud_provider": "groq"}, "groq", "groq"),
    ({"backend": "api"}, "", "openai"),
    ({"backend": "mlx"}, "", "local"),
    ({"backend": "plus", "_last_cloud_provider": "plus"}, "", "plus"),
    ({"backend": "groq", "_last_cloud_provider": "local"}, "", "local"),
    ({}, "faster", "local"),
    (None, "", "groq"),
])
def test_who_heard_it(info, backend, name):
    assert heard_by(info, backend) == name


def test_a_dictation_openai_took_over_is_entered_as_openais(tmp_path, monkeypatch):
    H.fast_limits(monkeypatch)

    class TookOver(H.FakeTranscriber):
        def transcribe_sync(self, audio_bytes):
            text = super().transcribe_sync(audio_bytes)
            self._backend, self._last_cloud_provider = "groq", "openai"
            return text
    p = H.make_pipeline(tmp_path, transcriber=TookOver())
    rows = []
    p._process.__globals__["record_usage_safely"] = lambda *a, **k: rows.append((a[0], k.get("provider")))
    t = H.run_process(p, 1)
    t.join(8)
    assert ("whisper", "openai") in rows
