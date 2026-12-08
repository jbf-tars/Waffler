"""Security review, round two (8 December 2026, reports/security-round2.md):
the attacks tried on the code merged on 7-8 December, pinned so they stay
refused. Fakes, made-up models and a temporary data folder only: no device,
no provider, no clipboard, no download, no real data folder."""
import hashlib
import json
import re
import sys
import time
import unicodedata
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

import loose_ends as LE  # noqa: E402
import loose_ends_store as ST  # noqa: E402
import meeting_notice as MN  # noqa: E402
from data_paths import data_file  # noqa: E402
from meetings.paths import audio_dir  # noqa: E402
from src.meetings import onnx_lite as OL, voices as V  # noqa: E402
from test_free_meetings import call, ctl, machine  # noqa: E402,F401
from test_onnx_lite import model, node, speaker_model  # noqa: E402

RATE = 16000


# ── the Meetings page's clip route (GET /notes/<id>/clip) ───────────────────

def test_a_clip_is_only_a_known_meetings_audio_and_only_a_short_stretch(machine, ctl):
    svc = ctl._svc()
    nid = svc.store.create_note()["id"]
    sf.write(str(audio_dir(nid) / "s01_000000000_mic.flac"), np.full(RATE * 60, 0.3, np.float32), RATE,
             format="FLAC", subtype="PCM_16")
    for bad_id in ("..", "%2e%2e", "..%2F..%2Fetc", f"{nid}%2F..", "", "a" * 65):
        r = call(ctl, "GET", f"/notes/{bad_id}/clip?start=1&end=5&source=mic")
        assert r["status"] == 404, bad_id
    for bad in ("start=nan&end=5", "start=0&end=inf", "start=-1&end=5", "start=0&end=1e300",
                "start=5&end=5", "start=x&end=5"):
        assert call(ctl, "GET", f"/notes/{nid}/clip?{bad}&source=mic")["status"] == 400, bad
    assert call(ctl, "GET", f"/notes/{nid}/clip?start=0&end=5&source=..%2Fmic")["status"] == 400
    r = call(ctl, "GET", f"/notes/{nid}/clip?start=0&end=172000&source=mic")
    assert r["status"] == 200 and r["body"]["end_s"] - r["body"]["start_s"] <= 45.0    # never more than 45 s
    svc.store.delete_note(nid) if hasattr(svc.store, "delete_note") else call(ctl, "DELETE", f"/notes/{nid}")
    assert call(ctl, "GET", f"/notes/{nid}/clip?start=0&end=5&source=mic")["status"] == 404


def test_the_desktop_listens_on_no_new_socket():
    """The page reaches Python through pywebview's bridge, never a server: the
    only listeners are the ones reviewed on 7 December (the Granola sign-in's
    one-shot callback on 127.0.0.1 and the local writing model's port probe)."""
    listener = re.compile(r"HTTPServer\(|serve_forever|socketserver|create_server\(|\.listen\(|\.bind\(\(")
    found = sorted(str(p.relative_to(ROOT)) for p in list((ROOT / "src").rglob("*.py")) + [ROOT / "app.py"]
                   if listener.search(p.read_text(encoding="utf-8", errors="replace")))
    assert found == ["src/local_llm_server.py", "src/meetings/granola_import.py"]
