"""The Vocabulary shared between a person's devices (src/vocab_sync.py), the
client side of GET and PUT /api/vocab, against a stand-in service
(tests/_account_fake.py). Two computers are two data folders signed in to one
account. No network.
"""
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

import transcribe_whisper as tw  # noqa: E402
import vocab_rank  # noqa: E402
import vocab_sync as vs  # noqa: E402
from _account_fake import FakeAccountServer  # noqa: E402
from src import account  # noqa: E402

SERVER = "https://notes.example.test"
EMAIL = "ada@example.com"
T0 = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)


class Computer:
    def __init__(self, fake, folder, monkeypatch, name, sign_in=True):
        self.fake, self.folder, self.mp, self.name = fake, folder, monkeypatch, name
        folder.mkdir()
        self.use()
        if sign_in:
            self.sign_in()

    def sign_in(self):
        self.use()
        assert account.start(EMAIL)["ok"]
        assert account.verify(EMAIL, self.fake.mailbox[EMAIL], self.name)["ok"]

    def use(self):
        self.mp.setenv("WAFFLER_DATA_DIR", str(self.folder))
        self.mp.setattr(tw, "VOCAB_FILE", self.folder / "vocab.json")
        self.mp.setattr(tw, "VOCAB_SOUNDS_FILE", self.folder / "vocab_sounds.json")
        return self

    def save(self, words, sounds=None, starred=()):
        self.use()
        assert tw.save_vocab(words, sounds or {})["ok"]
        vocab_rank.save_stars(list(starred), tw.load_vocab())

    def words(self):
        self.use()
        return tw.load_vocab()

    def sounds(self):
        self.use()
        return tw.load_sounds_like()

    def stars(self):
        self.use()
        return vocab_rank.load_stars(tw.load_vocab())

    def sync(self, at=T0):
        self.use()
        return vs.sync_once(now=at)


@pytest.fixture
def fake(monkeypatch):
    fake = FakeAccountServer()
    monkeypatch.setenv(account.SERVER_ENV, SERVER)
    monkeypatch.setattr(account, "_digits", {})
    monkeypatch.setenv("NATTER_NO_KEYRING", "1")
    monkeypatch.setattr(account, "_transport", fake.transport())
    monkeypatch.setattr(account, "_notice", "")
    return fake


@pytest.fixture
def two(fake, tmp_path, monkeypatch):
    return (Computer(fake, tmp_path / "mac", monkeypatch, "Mac"),
            Computer(fake, tmp_path / "pc", monkeypatch, "PC"))


def test_a_word_added_on_one_computer_reaches_the_other(two, fake):
    mac, pc = two
    mac.save(["Siobhán", "PostHog"], {"PostHog": ["post hog"]}, starred=["PostHog"])
    assert mac.sync()["state"] == "shared"
    assert pc.sync(T0 + timedelta(minutes=1))["state"] == "shared"
    assert pc.words() == ["Siobhán", "PostHog"]
    assert pc.sounds() == {"PostHog": ["post hog"]} and pc.stars() == ["PostHog"]
    get = fake.calls("GET", "/api/vocab")[0]
    assert get.auth.startswith("Bearer natter_")


def test_the_first_sync_joins_both_lists_and_never_wipes_a_list(two, fake):
    mac, pc = two
    mac.save(["Siobhán"])
    pc.save(["PostHog"])
    mac.sync()
    pc.sync(T0 + timedelta(minutes=1))
    mac.sync(T0 + timedelta(minutes=2))
    assert sorted(mac.words()) == sorted(pc.words()) == ["PostHog", "Siobhán"]
    assert fake.vocab_words(EMAIL) == ["PostHog", "Siobhán"]


def test_an_empty_service_never_empties_this_computer(two, fake):
    mac, _ = two
    mac.save(["Siobhán", "Nour"])
    mac.sync()
    assert mac.words() == ["Siobhán", "Nour"]


def test_a_removed_word_is_removed_on_the_other_computer(two):
    mac, pc = two
    mac.save(["Siobhán", "PostHog"])
    mac.sync()
    pc.sync(T0 + timedelta(minutes=1))
    mac.save(["PostHog"])
    mac.sync(T0 + timedelta(minutes=2))
    pc.sync(T0 + timedelta(minutes=3))
    assert pc.words() == ["PostHog"]


def test_the_newest_change_wins(two):
    mac, pc = two
    mac.save(["PostHog"], {"PostHog": ["post hog"]})
    mac.sync(T0)
    pc.sync(T0 + timedelta(minutes=1))
    pc.save(["PostHog"], {"PostHog": ["posthog app"]})
    pc.sync(T0 + timedelta(minutes=5))
    mac.save(["PostHog"], {"PostHog": ["post hug"]})       # older than the PC's? no: newer
    mac.sync(T0 + timedelta(minutes=9))
    pc.sync(T0 + timedelta(minutes=10))
    assert mac.sounds() == pc.sounds() == {"PostHog": ["post hug"]}


def test_a_word_removed_while_offline_goes_when_back_online(two, fake):
    mac, pc = two
    mac.save(["Siobhán", "PostHog"])
    mac.sync()
    pc.sync(T0 + timedelta(minutes=1))
    fake.offline = True
    mac.save(["PostHog"])
    assert mac.sync(T0 + timedelta(minutes=2))["state"] == "offline"
    assert mac.words() == ["PostHog"]
    fake.offline = False
    mac.sync(T0 + timedelta(minutes=3))
    pc.sync(T0 + timedelta(minutes=4))
    assert pc.words() == ["PostHog"]


def test_a_service_without_the_vocabulary_is_only_this_computer(two, fake):
    mac, _ = two
    mac.save(["Siobhán"])
    for status in (404, 501):
        fake.vocab_status = status
        out = mac.sync()
        assert out["state"] == "unavailable" and mac.words() == ["Siobhán"]
        assert vs.status()["shared"] is False
    assert not fake.calls("PUT", "/api/vocab")


def test_signed_out_is_only_this_computer_and_nothing_is_sent(fake, tmp_path, monkeypatch):
    mac = Computer(fake, tmp_path / "mac", monkeypatch, "Mac", sign_in=False)
    mac.save(["Siobhán"])
    assert mac.sync()["state"] == "local"
    assert not fake.calls("GET", "/api/vocab") and mac.words() == ["Siobhán"]
    assert vs.status()["shared"] is False


def test_only_changed_words_are_sent(two, fake):
    mac, _ = two
    mac.save(["Siobhán", "PostHog"])
    mac.sync()
    mac.save(["Siobhán", "PostHog", "Groq"])
    mac.sync(T0 + timedelta(minutes=1))
    last = fake.vocab_puts[-1]
    assert [e["word"] for e in last["entries"]] == ["Groq"]
    assert isinstance(last["base_rev"], int)
    e = last["entries"][0]
    assert set(e) == {"word", "sounds_like", "starred", "updated_at", "deleted"}
    assert e["updated_at"].endswith("Z")


def test_a_list_too_big_keeps_starred_then_newest(two, fake, monkeypatch):
    monkeypatch.setattr(vs, "MAX_ENTRIES", 3)
    mac, pc = two
    mac.save(["Old", "Starred"], starred=["Starred"])
    mac.sync(T0)
    pc.save(["New1", "New2"])
    pc.sync(T0 + timedelta(minutes=5))
    assert sorted(pc.words()) == ["New1", "New2", "Starred"]
    # The word left out is not removed from the account.
    assert "Old" in fake.vocab_words(EMAIL)
    pc.sync(T0 + timedelta(minutes=6))
    assert "Old" in fake.vocab_words(EMAIL)


def test_a_case_change_is_the_same_word(two):
    mac, pc = two
    mac.save(["Posthog"])
    mac.sync(T0)
    pc.sync(T0 + timedelta(minutes=1))
    pc.save(["PostHog"])
    pc.sync(T0 + timedelta(minutes=2))
    mac.sync(T0 + timedelta(minutes=3))
    assert mac.words() == ["PostHog"]


def test_a_bad_answer_changes_nothing(two, fake, monkeypatch):
    mac, _ = two
    mac.save(["Siobhán"])
    fake.vocab_status = 500
    assert mac.sync()["state"] == "offline"
    assert mac.words() == ["Siobhán"]


def test_garbage_from_the_service_is_ignored(two, fake):
    mac, _ = two
    mac.save(["Siobhán"])
    user = fake.users[EMAIL]
    fake.vocab[user] = {"rev": 4, "entries": {
        "x": {"word": "", "sounds_like": [], "starred": False, "updated_at": "2026-12-01T00:00:00Z", "deleted": False},
        "y": {"word": "Fine", "sounds_like": "nope", "starred": False, "updated_at": "bad", "deleted": False},
        "z": {"word": "Groq", "sounds_like": ["grok"], "starred": False, "updated_at": "2026-11-30T00:00:00Z",
              "deleted": False}}}
    mac.sync()
    assert sorted(mac.words()) == ["Groq", "Siobhán"]


def test_the_local_file_says_its_version(two):
    mac, _ = two
    mac.save(["Siobhán"])
    mac.sync()
    saved = json.loads((mac.folder / vs.FILE).read_text(encoding="utf-8"))
    assert saved["version"] == vs.VERSION and "siobhán" in saved["entries"]


def test_sync_once_never_raises(two, monkeypatch):
    mac, _ = two
    monkeypatch.setattr(vs, "_get", lambda *a, **k: 1 / 0)
    assert mac.sync()["state"] in ("offline", "local", "unavailable")
