"""The one-command fetch of the voice model (scripts/fetch_voice_model.py),
with the network replaced: it checks size, digest and that the model works,
and installs into the app's models folder with the licence notice beside it,
or installs nothing. The real file's size and digest are pinned (10 Dec 2026,
tests/test_voice_model.py); a small model built here stands in for it, with
the pins set to its own, or taken off as for a new model's first fetch."""
import hashlib
import importlib.util
import io
from pathlib import Path

import pytest

from src.meetings import voices as V
from tests.test_onnx_lite import speaker_model

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("_fetch_voice_model", ROOT / "scripts" / "fetch_voice_model.py")
F = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(F)


class Opener:
    def __init__(self, data):
        self.data, self.urls = data, []

    def __call__(self, url):
        self.urls.append(url)
        return io.BytesIO(self.data)


@pytest.fixture
def small(monkeypatch):
    monkeypatch.setattr(V, "MODEL_MIN_BYTES", 100)
    data, _ = speaker_model(seed=9)
    return data


@pytest.fixture
def unpinned(monkeypatch):
    """As for a new model, before its first fetch: no digest pinned."""
    monkeypatch.setattr(F, "EXPECTED_SHA256", F.PLACEHOLDER)


def test_with_no_digest_pinned_it_refuses_without_asking_the_network(small, unpinned):
    opener = Opener(small)
    with pytest.raises(SystemExit) as e:
        F.fetch(opener=opener, out=lambda *_: None)
    assert "--first-fetch" in str(e.value) and opener.urls == []
    assert not V.model_path().exists()


def test_the_first_fetch_installs_it_and_prints_the_digest_to_pin(small, unpinned):
    said = []
    path = F.fetch(first_fetch=True, opener=Opener(small), out=said.append)
    assert path == V.model_path() and path.read_bytes() == small
    assert path.parent.name == "voice" and path.parent.parent.name == "models"
    assert any(hashlib.sha256(small).hexdigest() in s for s in said)
    notice = path.with_name(path.stem + ".NOTICE.txt").read_text()
    assert "CC BY 4.0" in notice and "huggingface.co/Wespeaker" in notice
    assert [p.name for p in path.parent.iterdir() if p.name.startswith(".fetch-")] == []


def test_a_digest_that_does_not_match_installs_nothing(small, monkeypatch):
    monkeypatch.setattr(F, "EXPECTED_SHA256", "0" * 64)
    monkeypatch.setattr(F, "EXPECTED_SIZE", len(small))
    with pytest.raises(SystemExit) as e:
        F.fetch(opener=Opener(small), out=lambda *_: None)
    assert "not the pinned one" in str(e.value) and not V.model_path().exists()
    assert list(V.model_path().parent.iterdir()) == []


def test_the_pinned_digest_lets_it_through(small, monkeypatch):
    monkeypatch.setattr(F, "EXPECTED_SHA256", hashlib.sha256(small).hexdigest())
    monkeypatch.setattr(F, "EXPECTED_SIZE", len(small))
    assert F.fetch(opener=Opener(small), out=lambda *_: None).is_file()


def test_a_download_of_another_size_than_the_pinned_one_installs_nothing(small):
    # the real pins (26,530,309 bytes): the small model is not that file
    with pytest.raises(SystemExit) as e:
        F.fetch(opener=Opener(small), out=lambda *_: None)
    assert "not the pinned" in str(e.value) and not V.model_path().exists()
    assert list(V.model_path().parent.iterdir()) == []


def test_too_large_a_download_is_stopped(small, unpinned, monkeypatch):
    monkeypatch.setattr(F, "MAX_BYTES", 1000)
    with pytest.raises(SystemExit):
        F.fetch(first_fetch=True, opener=Opener(small), out=lambda *_: None)
    assert not V.model_path().exists()


def test_a_file_that_is_not_a_working_model_installs_nothing(small, unpinned):
    with pytest.raises(SystemExit) as e:
        F.fetch(first_fetch=True, opener=Opener(b"\x08\x01" * 500), out=lambda *_: None)
    assert "does not work" in str(e.value) and not V.model_path().exists()


def test_only_the_pinned_address_is_ever_asked_for():
    assert F.URL.startswith("https://huggingface.co/Wespeaker/wespeaker-voxceleb-resnet34-LM/resolve/")
    assert F.URL.endswith("/voxceleb_resnet34_LM.onnx") and V.MODEL_FILE == "voxceleb_resnet34_LM.onnx"
    assert "Creative Commons Attribution 4.0" in F.NOTICE
