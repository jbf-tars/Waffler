"""The voice model the owner said yes to (10 Dec 2026): WeSpeaker ResNet34-LM,
pinned to one commit and one file (size and SHA-256), so Waffler uses exactly
that file and nothing else. No test downloads anything: the real file is used
only when WAFFLER_TEST_VOICE_MODEL names a copy on this computer (it is never
in git), else those tests skip and a small model built in the test stands in."""
import hashlib
import importlib.util
import os
import re
from pathlib import Path

import numpy as np
import pytest

from src.meetings import voices as V
from tests.test_onnx_lite import speaker_model

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("_fetch_voice_model_pins", ROOT / "scripts" / "fetch_voice_model.py")
F = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(F)

COMMIT = "f0c48c298fd835726c27956a5d617bad7115627e"
DIGEST = "7bb2f06e9df17cdf1ef14ee8a15ab08ed28e8d0ef5054ee135741560df2ec068"
SIZE = 26_530_309
REAL = os.environ.get("WAFFLER_TEST_VOICE_MODEL", "")


@pytest.fixture
def no_onnxruntime(monkeypatch):
    import builtins
    real = builtins.__import__

    def fake(name, *a, **k):
        if name == "onnxruntime":
            raise ImportError("not here")
        return real(name, *a, **k)
    monkeypatch.setattr(builtins, "__import__", fake)


# ── one commit, one file ────────────────────────────────────────────────────

def test_the_fetch_script_asks_for_one_commit_of_the_repository_never_a_branch():
    assert re.fullmatch(r"[0-9a-f]{40}", F.REVISION) and F.REVISION == COMMIT
    assert F.URL == ("https://huggingface.co/Wespeaker/wespeaker-voxceleb-resnet34-LM/resolve/"
                     f"{COMMIT}/voxceleb_resnet34_LM.onnx")
    assert "/resolve/main/" not in F.URL


def test_the_digest_and_size_are_pinned_in_both_places_alike():
    assert F.EXPECTED_SHA256 == V.MODEL_SHA256 == DIGEST
    assert F.EXPECTED_SIZE == V.MODEL_BYTES == SIZE
    assert V.MODEL_URL == F.URL
    assert V.MODEL_MIN_BYTES <= SIZE <= V.MODEL_MAX_BYTES


def test_any_other_file_is_refused_before_it_is_parsed(no_onnxruntime, monkeypatch):
    monkeypatch.setattr(V, "MODEL_MIN_BYTES", 100)
    data, _ = speaker_model(seed=21)
    path = V.model_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    parsed = []
    monkeypatch.setattr("src.meetings.onnx_lite.load", lambda *a, **k: parsed.append(1))
    with pytest.raises(ValueError, match="pinned"):
        V.load_model(path)
    assert parsed == []
    assert isinstance(V.default_embedder(), V.SpectralEmbedder)
    assert "pinned" in V.backend_status()["problem"]


# ── the real file, when a copy is on this computer ──────────────────────────

needs_real = pytest.mark.skipif(not (REAL and Path(REAL).is_file()),
                                reason="WAFFLER_TEST_VOICE_MODEL does not name the voice model here")


@needs_real
def test_the_real_file_is_the_pinned_one_and_runs_with_the_bounded_reader(no_onnxruntime):
    path = Path(REAL)
    assert path.stat().st_size == SIZE
    assert hashlib.sha256(path.read_bytes()).hexdigest() == DIGEST
    emb = V.load_model(path)
    assert emb.engine == "numpy" and emb.name == "model-" + DIGEST[:12]
    t = np.arange(3 * V.RATE) / V.RATE
    voice = (0.2 * np.sin(2 * np.pi * 150 * t) * (0.6 + 0.4 * np.sin(2 * np.pi * 4 * t) ** 2)).astype(np.float32)
    a, b = emb.embed(voice), emb.embed(voice)
    assert a.shape == (256,) and np.allclose(a, b) and abs(float(np.linalg.norm(a)) - 1) < 1e-5


def test_the_third_party_notices_credit_the_model_with_its_licence():
    text = (ROOT / "THIRD-PARTY-NOTICES.txt").read_text(encoding="utf-8")
    entry = text[text.index("WeSpeaker ResNet34-LM voice model"):][:1200]
    for needle in (COMMIT, DIGEST, "26,530,309 bytes", "CC BY 4.0", "creativecommons.org/licenses/by/4.0",
                   "github.com/wenet-e2e/wespeaker", "VoxCeleb", "Recognise people by voice"):
        assert needle in entry, needle
    assert "Creative Commons Attribution 4.0" in F.NOTICE and COMMIT in F.NOTICE and DIGEST in F.NOTICE


# ── off by default; the model only while it is on ───────────────────────────

def test_recognising_people_by_voice_is_off_by_default(tmp_path):
    from src.meetings import people_memory as PM
    from src.meetings.store import DEFAULT_SETTINGS, Store
    assert DEFAULT_SETTINGS["recognise_voices"] is False
    store = Store(tmp_path / "m.db")
    assert PM.enabled(store) is False
    note = store.create_note("Monday")
    assert PM.learn_from_name(store, note["id"], "s1", "Sarah") is None and PM.everyone(store) == []


def _tones(*turns):
    """[(pitch Hz, seconds)] -> (audio, lines): a voice-like tone per line."""
    pieces, lines, t = [], [], 0.0
    for hz, secs in turns:
        x = np.arange(int(secs * V.RATE)) / V.RATE
        pieces.append((0.2 * np.sin(2 * np.pi * hz * x) * (0.6 + 0.4 * np.sin(2 * np.pi * 3 * x) ** 2))
                      .astype(np.float32))
        lines.append({"start_s": t, "end_s": t + secs, "text": f"at {hz}", "source": "system", "session_n": 1})
        t += secs
    return np.concatenate(pieces), lines


def _chunk(store, note_id, start, turns):
    from src.meetings import speakers as S
    audio, lines = _tones(*turns)
    for ln in lines:
        ln["start_s"] += start
        ln["end_s"] += start
    S.label_chunk(store, note_id, {"system": lines}, {"system": [(start, audio)]}, store.settings())
    store.add_segments(note_id, lines)


def _kinds(store, note_id):
    return {r["kind"] for r in store.db.execute("SELECT DISTINCT kind FROM speaker_lines WHERE note_id=?", (note_id,))}


@pytest.fixture
def pinned_model(no_onnxruntime, monkeypatch):
    """A small working model in the models folder, pinned as if it were the real one."""
    monkeypatch.setattr(V, "MODEL_MIN_BYTES", 100)
    data, _ = speaker_model(seed=22)
    path = V.model_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    monkeypatch.setattr(V, "MODEL_SHA256", digest)
    monkeypatch.setattr(V, "MODEL_BYTES", len(data))
    V.forget_model()
    yield "model-" + digest[:12]
    V.forget_model()


def test_with_it_off_meetings_use_the_built_in_measurement_even_with_the_model_here(tmp_path, pinned_model):
    from src.meetings.store import Store
    store = Store(tmp_path / "m.db")
    note = store.create_note("Call")["id"]
    _chunk(store, note, 0.0, [(140, 4), (220, 4), (140, 3)])
    assert _kinds(store, note) == {"spectral"}


def test_with_it_on_the_model_measures_new_meetings(tmp_path, pinned_model):
    from src.meetings.store import Store
    store = Store(tmp_path / "m.db")
    store.set_settings({"recognise_voices": True})
    note = store.create_note("Call")["id"]
    _chunk(store, note, 0.0, [(140, 4), (220, 4), (140, 3)])
    assert _kinds(store, note) == {pinned_model}


def test_a_meeting_keeps_the_measure_it_began_with_when_the_setting_changes(tmp_path, pinned_model):
    from src.meetings.store import Store
    store = Store(tmp_path / "m.db")
    first = store.create_note("Begun with it off")["id"]
    _chunk(store, first, 0.0, [(140, 4), (220, 4)])
    store.set_settings({"recognise_voices": True})
    _chunk(store, first, 20.0, [(140, 4), (220, 4)])                    # the same meeting, turned on midway
    assert _kinds(store, first) == {"spectral"}
    second = store.create_note("Begun with it on")["id"]
    _chunk(store, second, 0.0, [(140, 4), (220, 4)])
    store.set_settings({"recognise_voices": False})
    _chunk(store, second, 20.0, [(140, 4), (220, 4)])                   # turned off midway: one measure still
    assert _kinds(store, second) == {pinned_model}
    third = store.create_note("Begun with it off again")["id"]
    _chunk(store, third, 0.0, [(140, 4), (220, 4)])
    assert _kinds(store, third) == {"spectral"}


# ── the calibration measured for this model ─────────────────────────────────

def test_the_calibration_measured_for_the_pinned_model_ships_with_the_app():
    import json
    from src.meetings import people_memory as PM
    path = ROOT / "src" / "meetings" / "voice_calibration.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["model_sha256"] == DIGEST
    kind = "model-" + DIGEST[:12]
    cal = PM.calibration(kind)
    for key in ("centre", "slope", "confident", "suggest", "margin", "guard", "min_s", "sample_min_s"):
        assert cal[key] == data[key], key
    assert 0.9 <= cal["confident"] < 1 and 0 < cal["suggest"] < cal["confident"] and cal["slope"] > 0


def test_a_calibration_file_in_the_data_folder_is_not_trusted(pinned_model):
    import json
    from src.meetings import people_memory as PM
    V.model_path().with_suffix(".calibration.json").write_text(json.dumps({"centre": -5.0, "slope": 99.0}))
    cal = PM.calibration(pinned_model)
    assert cal["centre"] != -5.0 and cal["slope"] != 99.0


def test_without_its_calibration_the_pinned_model_never_names_anyone(monkeypatch):
    from src.meetings import people_memory as PM
    monkeypatch.setattr(V, "CALIBRATION_FILE", "no-such-file.json")
    cal = PM.calibration("model-" + DIGEST[:12])
    assert cal["confident"] is None and cal["suggest"] is None


# ── which frames the model hears ────────────────────────────────────────────

def test_the_model_hears_a_line_s_quieter_speech_the_built_in_measurement_leaves_out():
    # A line over a steady background (-50 dB), with loud speech (-20 dB) and
    # quieter speech just above the background (-47 dB, a soft word or the
    # tail of one): the built-in measurement's background margin leaves the
    # quieter frames out; the model is given them (measured on the real model,
    # 10 Dec 2026: without the margin, words under the wrong person on the
    # accuracy benchmark 2.4 -> 1.8 in 100).
    loud = np.array([-50.0] * 30 + [-20.0] * 50 + [-47.0] * 20, dtype=np.float32)
    spectral = V.voiced(loud)
    model = V.voiced(loud, V.MODEL_NOISE_MARGIN_DB)
    assert spectral[30:80].all() and not spectral[80:].any() and not spectral[:30].any()
    assert model[30:].all() and not model[:30].any()

    class Session:
        def __init__(self):
            self.frames = []

        def get_inputs(self):
            return [type("I", (), {"name": "feats"})()]

        def run(self, _names, feeds):
            self.frames.append(feeds["feats"].shape[1])
            return [np.ones((1, 16), np.float32)]
    rng = np.random.default_rng(3)
    t = np.arange(int(2.0 * V.RATE)) / V.RATE
    speech = (0.1 * np.sin(2 * np.pi * 400 * t)).astype(np.float32)
    soft = (0.006 * np.sin(2 * np.pi * 400 * t[:V.RATE // 2])).astype(np.float32)
    bed = (0.001 * rng.normal(0, 1, int(0.6 * V.RATE))).astype(np.float32)
    clip = np.concatenate([bed, speech, soft + (0.001 * rng.normal(0, 1, len(soft))).astype(np.float32)])
    session = Session()
    V.OnnxEmbedder(session, "model-test").embed(clip)
    _, level = V.log_mel(clip)
    assert session.frames == [int(V.voiced(level, V.MODEL_NOISE_MARGIN_DB).sum())]
    assert session.frames[0] > int(V.voiced(level).sum())


# ── never named below the floor measured for the model ──────────────────────

def test_a_voice_scoring_below_the_naming_floor_is_only_offered(tmp_path, monkeypatch):
    # The floor is the lowest score that may name anyone, however sure the
    # odds (the calendar can make them very sure): set above any other
    # person's score measured on the dev sets, so a stranger who sounds like a
    # known person (a look-alike never named before) is not named as them.
    from src.meetings import people_memory as PM
    from src.meetings.store import Store
    from tests.test_people_memory import labels, meeting, named_week, page, speaker_of
    store = Store(tmp_path / "m.db")
    store.set_settings({"recognise_voices": True})
    named_week(store)
    monkeypatch.setitem(PM.CALIBRATION, "model", {**PM.CALIBRATION["model"], "floor": 1.01})
    tue = meeting(store, "Tuesday", [(2, 6), (1, 6), (2, 5), (1, 5)], seed=3)
    assert labels(store, tue) == ["Speaker 1", "Speaker 2", "Speaker 1", "Speaker 2"]
    s = page(store, tue)[speaker_of(store, tue, 1)]
    assert not s["recognised"] and [h["name"] for h in s["hints"]] == ["Sarah"]
    assert PM.past_matches(store, PM.find(store, "Sarah")) and \
        not any(m["likely"] for m in PM.past_matches(store, PM.find(store, "Sarah")))
