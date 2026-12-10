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
    found = sorted(p.relative_to(ROOT).as_posix() for p in list((ROOT / "src").rglob("*.py")) + [ROOT / "app.py"]
                   if listener.search(p.read_text(encoding="utf-8", errors="replace")))
    assert found == ["src/local_llm_server.py", "src/meetings/granola_import.py"]


# ── the voice model: only the pinned file, and never a bomb ─────────────────

@pytest.fixture
def no_onnxruntime(monkeypatch):
    import builtins
    real = builtins.__import__

    def fake(name, *a, **k):
        if name == "onnxruntime":
            raise ImportError("not here")
        return real(name, *a, **k)
    monkeypatch.setattr(builtins, "__import__", fake)
    monkeypatch.setattr(V, "MODEL_MIN_BYTES", 100)


def _put(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def test_a_model_file_is_used_only_when_its_digest_is_the_pinned_one_whatever_its_name(no_onnxruntime, monkeypatch):
    from src.meetings import paths
    data, _ = speaker_model(seed=11)
    digest = hashlib.sha256(data).hexdigest()
    _put(V.model_path(), data)
    assert isinstance(V.default_embedder(), V.SpectralEmbedder)               # nothing pinned: not used
    assert "pinned" in V.backend_status()["problem"]
    monkeypatch.setattr(V, "MODEL_SHA256", digest)
    assert isinstance(V.default_embedder(), V.OnnxEmbedder)                   # the pinned file: used
    V.model_path().unlink()
    legacy = _put(paths.data_dir() / "models" / V.LEGACY_FILE, speaker_model(seed=12)[0])
    assert isinstance(V.default_embedder(), V.SpectralEmbedder)               # an older name is no way round it
    assert "SHA-256" in V.backend_status()["problem"]
    legacy.write_bytes(data)
    assert isinstance(V.default_embedder(), V.OnnxEmbedder)
    monkeypatch.setattr(V, "MODEL_SHA256", "")
    with pytest.raises(ValueError):
        V.load_model(legacy)
    assert V.load_model(legacy, expected_sha256=digest).name == "model-" + digest[:12]   # the fetch script's way
    assert V.load_model(legacy, allow_unpinned=True).name.startswith("model-")           # a script run by hand


def _graph(nodes, inits):
    """A graph that ignores its input and answers 16 numbers, as the self-test wants."""
    tail = [node("Flatten", ["feats"], ["f"], axis=1), node("ReduceMean", ["f"], ["fm"], keepdims=1),
            node("Expand", ["fm", "sixteen"], ["embs"])]
    return model(nodes + tail, {**inits, "sixteen": np.array([16], np.int64)}, ["feats"], ["embs"])


_FEEDS = {"feats": np.zeros((1, 20, 80), np.float32)}
_I64 = np.int64


@pytest.mark.parametrize("name,nodes,inits", [
    ("ConstantOfShape: 1.4 GB from 270 bytes",
     [node("ConstantOfShape", ["s"], ["big"])], {"s": np.array([350_000_000], _I64)}),
    ("Expand to a huge shape",
     [node("ConstantOfShape", ["one"], ["x"]), node("Expand", ["x", "s"], ["big"])],
     {"one": np.array([1], _I64), "s": np.array([200_000, 2_000], _I64)}),
    ("Range of a billion",
     [node("Range", ["a", "b", "c"], ["big"])],
     {"a": np.array(0, _I64), "b": np.array(1_000_000_000, _I64), "c": np.array(1, _I64)}),
    ("broadcasting a column and a row",
     [node("ConstantOfShape", ["r"], ["row"]), node("ConstantOfShape", ["c"], ["col"]),
      node("Add", ["row", "col"], ["big"])],
     {"r": np.array([1, 100_000], _I64), "c": np.array([100_000, 1], _I64)}),
    ("Pad by millions",
     [node("ConstantOfShape", ["one"], ["x"]), node("Pad", ["x", "p"], ["big"])],
     {"one": np.array([4, 4], _I64), "p": np.array([0, 0, 50_000, 50_000], _I64)}),
    ("a convolution window of 300 x 300 (371 bytes ran for good)",
     [node("ConstantOfShape", ["xs"], ["x"]), node("ConstantOfShape", ["ws"], ["w"]), node("Conv", ["x", "w"], ["y"])],
     {"xs": np.array([1, 1, 1200, 1200], _I64), "ws": np.array([1, 1, 300, 300], _I64)}),
    ("convolutions within the window limit, one after another past the work limit",
     [node("ConstantOfShape", ["xs"], ["x"]), node("ConstantOfShape", ["ws"], ["w"])]
     + [node("Conv", ["x", "w"], [f"y{i}"]) for i in range(40)],
     {"xs": np.array([1, 64, 1024, 1024], _I64), "ws": np.array([64, 64, 3, 3], _I64)}),
])
def test_a_hostile_graph_cannot_take_the_memory_or_a_processor(name, nodes, inits):
    started = time.monotonic()
    with pytest.raises(OL.Unsupported):
        OL.Session(_graph(nodes, inits)).run(None, _FEEDS)
    # Refused, and soon: the graphs here ran for minutes or for good before the limits.
    # Thirty seconds, not three: a slow shared build machine took longer than three to
    # reach the work limit (the public repo's checks, 10 Dec 2026), and is still "soon".
    assert time.monotonic() - started < 30.0, name


def test_a_hostile_file_is_refused_while_it_is_read():
    def ld(field, payload):
        from test_onnx_lite import _ld
        return _ld(field, payload)
    from test_onnx_lite import _int
    many_dims = ld(1, b"\x01" * 2_000_000) + _int(2, 1) + ld(8, b"w") + ld(9, b"\x00" * 4)
    many_floats = _int(1, 3_000_000) + _int(2, 1) + ld(8, b"w") + ld(4, b"\x00" * 12_000_000)
    for tensor in (many_dims, many_floats):
        data = _int(1, 8) + ld(8, ld(1, b"") + _int(2, 13)) + ld(7, ld(5, tensor) + ld(11, ld(1, b"x")))
        started = time.monotonic()
        with pytest.raises(OL.Unsupported):
            OL.Session(data)
        assert time.monotonic() - started < 2.0
    one_node = ld(1, node("Relu", ["x"], ["x"]))
    data = _int(1, 8) + ld(8, ld(1, b"") + _int(2, 13)) + ld(7, one_node * (OL.MAX_NODES + 1))
    with pytest.raises(OL.Unsupported):
        OL.Session(data)


def test_the_real_speaker_model_fits_well_inside_the_limits():
    """WeSpeaker ResNet34 (32 channels, blocks 3-4-6-3) on 8 s of speech, by
    the same arithmetic the runner uses: at least twice under every limit."""
    frames = int(V.MODEL_MAX_S * 100) - 2
    work, biggest = 0, 0

    def conv(c, m, h, w, k, s, p):
        nonlocal work, biggest
        b, cost = OL._window_cost((1, c, h, w), (k, k), [p] * 4, [s, s], None, m)
        work, biggest = work + cost + 3 * b, max(biggest, b)
        return (h + 2 * p - k) // s + 1, (w + 2 * p - k) // s + 1
    h, w = conv(1, 32, 80, frames, 3, 1, 1)
    c = 32
    for m, blocks, s in ((32, 3, 1), (64, 4, 2), (128, 6, 2), (256, 3, 2)):
        for i in range(blocks):
            st = s if i == 0 else 1
            ho, wo = conv(c, m, h, w, 3, st, 1)
            conv(m, m, ho, wo, 3, 1, 1)
            if st != 1 or c != m:
                conv(c, m, h, w, 1, st, 0)
            h, w, c = ho, wo, m
    assert work * 2 < OL.MAX_WORK and biggest * 2 < OL.MAX_ELEMENTS and 9 <= OL.MAX_KERNEL


def test_a_small_speaker_model_still_runs_under_the_limits():
    data, _ = speaker_model(seed=13)
    out = OL.Session(data).run(None, {"feats": np.random.default_rng(1).normal(0, 1, (1, 798, 80)).astype(np.float32)})
    assert out[0].shape == (1, 16) and np.all(np.isfinite(out[0]))


# ── Loose Ends: what was deleted is gone, also from the AI connector ────────

SAID = "2026-12-07T10:00:00+00:00"


def _found(text, source):
    return LE.find(text, datetime.fromisoformat(SAID), "en", source)


@pytest.fixture
def loose_ends(monkeypatch):
    ST._cache.clear()
    data_file("settings.json").write_text(json.dumps({"loose_ends": {"on": True}, "claude_dictations": False}))
    yield
    ST._cache.clear()


def test_a_deleted_dictations_words_do_not_live_on_as_a_meetings_promise(loose_ends):
    import claude_connector as cc
    ST.add(_found("I'll send Sam the deck by Friday.", "dictation"),
           {"kind": "dictation", "id": 41, "at": SAID, "app": "Slack"}, SAID)
    ST.add(_found("I'll send Sam the deck.", "meeting"),
           {"kind": "meeting", "id": "m1", "title": "Weekly", "at": SAID, "line": "said"}, SAID)
    ST.mark_scanned("meeting", "m1", "fingerprint")
    [item] = ST.read_only("all")
    assert item["quote"] == "I'll send Sam the deck by Friday." and [s["kind"] for s in item["sources"]] == ["meeting"]
    ST.prune(0, gone_sources={("dictation", 41)})                 # deleted from the Journal
    assert all("by Friday" not in i["quote"] for i in ST.read_only("all"))
    assert ST.scanned("meeting", "m1") is None                    # read again, for its own words
    assert cc.get_loose_ends()["count"] == 0


def test_words_taken_out_of_a_dictation_go_even_when_said_elsewhere_too(loose_ends):
    ST.add(_found("I'll send Sam the deck by Friday.", "dictation"), {"kind": "dictation", "id": 7, "at": SAID}, SAID)
    ST.add(_found("I'll send Sam the deck.", "meeting"), {"kind": "meeting", "id": "m2", "at": SAID}, SAID)
    ST.mark_scanned("meeting", "m2", "fingerprint")
    ST.refresh_source("dictation", 7, lambda quote: False)        # the person edited those words out
    assert ST.read_only("all") == [] and ST.scanned("meeting", "m2") is None


def test_the_connector_never_gives_out_a_promise_from_something_deleted(loose_ends, machine):
    import claude_connector as cc
    from meetings.store import Store
    data_file("settings.json").write_text(json.dumps({"loose_ends": {"on": True}}))
    now = datetime.now().astimezone()
    stamp = now.isoformat(timespec="seconds")
    data_file("history.json").write_text(json.dumps([{"id": 1, "timestamp": stamp, "text": "x"}]))
    store = Store()
    kept, gone = store.create_note(title="Kept")["id"], store.create_note(title="Gone")["id"]
    for text, src in (("I'll call the bank tomorrow.", {"kind": "dictation", "id": 1}),
                      ("I'll ring the plumber tomorrow.", {"kind": "dictation", "id": 2}),   # deleted dictation
                      ("I'll book the venue tomorrow.", {"kind": "meeting", "id": kept}),
                      ("I'll email the lawyer tomorrow.", {"kind": "meeting", "id": gone})):
        ST.add(LE.find(text, now, "en", src["kind"]), {**src, "at": stamp}, stamp)
    store.db.execute("UPDATE notes SET deleted=1 WHERE id=?", (gone,))
    said = sorted(r["said"] for r in cc.get_loose_ends()["loose_ends"])
    assert said == ["I'll book the venue tomorrow.", "I'll call the bank tomorrow."]
    old = (now - timedelta(days=40)).isoformat(timespec="seconds")
    ST.add(LE.find("I'll renew the passport tomorrow.", now, "en", "dictation"),
           {"kind": "dictation", "id": 1, "at": old}, old)
    data_file("settings.json").write_text(json.dumps({"loose_ends": {"on": True}, "history_keep_days": 30}))
    assert all("passport" not in r["said"] for r in cc.get_loose_ends()["loose_ends"])   # past the Journal's keeping
    store.close()


def test_a_long_run_on_line_of_openers_is_read_quickly():
    started = time.monotonic()
    LE.find("let me " * 9000, datetime(2026, 12, 7, 10), "en", "meeting")
    assert time.monotonic() - started < 2.0                      # was about 40 s


# ── "Delete all my data" ─────────────────────────────────────────────────────

def test_delete_all_my_data_leaves_nothing_of_a_meeting_in_the_database(_isolated_data_dir):
    import privacy_data
    from meetings import links, people, people_memory, route, speakers
    from meetings.store import Store
    store = Store(Path(_isolated_data_dir) / "meetings" / "meetings.db")
    nid = store.create_note(title="Board")["id"]
    store.add_segments(nid, [{"id": "a1", "session_n": 1, "source": "mic", "start_s": 0, "end_s": 3,
                              "text": "I will send the plan to Sam"}])
    links.save(store, nid, {"iwillsendtheplantosam": ["a1"]})
    people.add_person(store, nid, "Sam Hill", "sam@example.com")
    route.note(store, nid, route.HEARD, "groq")
    speakers.ensure(store)
    speakers._hint(store, nid, "s1", "Sam", "said", "Thanks Sam", "a1")
    people_memory.ensure(store)
    store.db.execute("INSERT INTO people_known(id, name, emails, me, created_at, updated_at) "
                     "VALUES('p1', 'Sam', '[]', 0, 'x', 'x')")
    store.close()
    assert privacy_data._delete_meetings(Path(_isolated_data_dir))
    store = Store(Path(_isolated_data_dir) / "meetings" / "meetings.db")
    full = {}
    for (table,) in store.db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
        n = store.db.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]
        if n:
            full[table] = n
    store.close()
    # Kept by design (settings and templates stay, as Waffler's own do), and
    # the search index's own bookkeeping rows.
    allowed = {"settings", "folders", "templates", "people_meta", "notes_fts_data", "notes_fts_config",
               "segments_fts_data", "segments_fts_config", "sqlite_sequence"}
    assert set(full) <= allowed, full


# ── Let them know: the note pasted into another app ─────────────────────────

def test_the_note_keeps_no_control_or_direction_characters(machine, ctl):
    raw = "I'm recording\x1b[201~\x0f\x03\x7f‮ enil⁦ ok fine\r\nthanks\x00"
    kept = MN.clean(raw)
    assert all(unicodedata.category(c) != "Cc" for c in kept)
    assert not set(kept) & set("‪‫‬‭‮⁦⁧⁨⁩‎‏")
    assert kept.startswith("I'm recording[201~") and "\n" not in kept
    r = call(ctl, "PUT", "/settings", {"recording_notice": raw})
    assert r["status"] == 200
    assert call(ctl, "GET", "/app")["body"]["notice"]["text"] == kept
    pasted = []
    MN.let_them_know(raw, platform="darwin", front_pid=lambda: 42, own_pid=1, focus_kind=lambda: "text",
                     paste=lambda w: pasted.append(w) or True, copy=lambda w: True)
    assert pasted == [kept]
