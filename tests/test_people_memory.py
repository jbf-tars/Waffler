"""People Waffler knows by voice (src/meetings/people_memory.py): learned only
from names the person gives, recognised in later meetings with calibrated
care (a confident name, a suggestion, or nothing), corrected by renaming,
ticking, saying no or moving a line, kept on this computer, forgotten on
request and with the meetings they came from."""
import json

import numpy as np
import pytest

from src.meetings import people, people_memory as PM, speakers as S, voices as V
from src.meetings.store import Store
from tests.test_meeting_speakers import chunk, labels

RATE = 16000
DIM = 16


def _dirs(seed=0):
    rng = np.random.default_rng(seed)
    d = {k: rng.normal(0, 1, DIM) for k in range(1, 10)}
    d = {k: v / np.linalg.norm(v) for k, v in d.items()}
    # voice 7 sounds like voice 1 (about 0.88 alike); voice 8 a little like voice 1 (about 0.65)
    for k, (base, share) in {7: (1, 0.88), 8: (1, 0.65)}.items():
        o = d[k] - (d[k] @ d[base]) * d[base]
        o /= np.linalg.norm(o)
        d[k] = share * d[base] + np.sqrt(1 - share ** 2) * o
    return d


class FakeModel(V.Embedder):
    """A trained model's voiceprints, made up: a voice is a constant level in
    the audio (0.1 is voice 1, as tests.test_meeting_speakers.talk makes it),
    its print that voice's direction plus a little noise."""
    name = "model-test"

    def __init__(self, noise=0.02, seed=0, dirs=None):
        self.noise, self.rng, self.dirs = noise, np.random.default_rng(seed), dirs or _dirs()

    def embed(self, audio):
        if audio is None or len(audio) < 0.8 * RATE or float(np.abs(audio).mean()) < 0.01:
            return None
        k = int(round(float(np.abs(audio).mean()) * 10))
        v = self.dirs[k] + self.rng.normal(0, self.noise, DIM)
        return (v / np.linalg.norm(v)).astype(np.float32)


@pytest.fixture
def store(tmp_path):
    """A meetings store where the person has turned "Recognise people by
    voice" on (it is off by default: tests/test_voice_model.py)."""
    st = Store(tmp_path / "m.db")
    st.set_settings({PM.SETTING: True})
    return st


def meeting(store, title, turns, emb=None, invited=None, mic=None, settings=None, seed=0):
    """One meeting: `turns` [(voice, seconds)] on the call, in chunks of 20 s or so."""
    note = store.create_note(title)
    if invited:
        people.set_people(store, note["id"], invited, "calendar")
    emb = emb or FakeModel(seed=seed)
    start, part = 0.0, []
    for t in turns + [None]:
        if t is None or sum(s for _, s in part) + t[1] > 24:
            if part:
                chunk(store, note["id"], start, part, emb=emb, settings=settings)
                start += sum(s for _, s in part) + 1.0
            part = []
        if t is not None:
            part.append(t)
    if mic:
        chunk(store, note["id"], start, mic, source="mic", emb=emb, settings=settings)
    S.settle(store, note["id"])
    return note["id"]


def speaker_of(store, note_id, voice_first_line_index):
    return store.segments(note_id)[voice_first_line_index]["speaker"]


def page(store, note_id):
    return {s["id"]: s for s in S.for_page(store, note_id)["speakers"]}


def named_week(store):
    """Monday: Sarah (voice 1) and Tom (voice 2), named by the person."""
    mon = meeting(store, "Monday", [(1, 6), (2, 6), (1, 5), (2, 5)])
    S.rename(store, mon, speaker_of(store, mon, 0), "Sarah")
    S.rename(store, mon, speaker_of(store, mon, 1), "Tom")
    return mon


# ── learning from names ─────────────────────────────────────────────────────

def test_naming_a_speaker_makes_a_person_with_that_voice(store):
    named_week(store)
    got = {p["name"]: p for p in PM.everyone(store)}
    assert set(got) == {"Sarah", "Tom"}
    assert got["Sarah"]["voice"] and got["Sarah"]["voice_meetings"] == 1 and got["Sarah"]["seconds"] == 11.0
    assert "vec" not in json.dumps(PM.everyone(store))                      # the list never carries a voiceprint


def test_a_known_voice_is_recognised_in_a_later_meeting_and_marked_so(store):
    named_week(store)
    tue = meeting(store, "Tuesday", [(2, 6), (1, 6), (2, 5), (1, 5)], seed=3)
    assert labels(store, tue) == ["Tom", "Sarah", "Tom", "Sarah"]
    p = page(store, tue)
    assert all(s["recognised"] and not s["confirmed"] and s["person_id"] for s in p.values())


def test_a_stranger_gets_no_name_and_no_suggestion(store):
    named_week(store)
    wed = meeting(store, "Wednesday", [(3, 6), (2, 6), (3, 5), (2, 5)], seed=4)
    p = page(store, wed)
    stranger = p[speaker_of(store, wed, 0)]
    assert stranger["label"] == "Speaker 1" and stranger["name"] == "" and stranger["hints"] == []
    assert p[speaker_of(store, wed, 1)]["name"] == "Tom"


def test_a_voice_only_like_a_known_person_is_offered_not_named(store):
    named_week(store)
    thu = meeting(store, "Thursday", [(8, 6), (2, 6), (8, 5), (2, 5)], seed=5)      # 0.65 like Sarah
    s = page(store, thu)[speaker_of(store, thu, 0)]
    assert s["name"] == "" and [h["name"] for h in s["hints"]] == ["Sarah"] and s["hints"][0]["why"] == "voice"
    assert "earlier meeting" in s["hints"][0]["evidence"]


def test_the_calendar_makes_an_invited_person_surer(store):
    named_week(store)
    invited = [{"name": "Sarah Jones", "email": "sarah@example.com"}, {"name": "Me", "email": "me@x.com", "me": True}]
    fri = meeting(store, "Friday", [(8, 6), (2, 6), (8, 5), (2, 5)], invited=invited, seed=6)
    assert page(store, fri)[speaker_of(store, fri, 0)]["name"] == "Sarah"        # invited: named
    others = [{"name": "Priya", "email": "p@example.com"}]
    sat = meeting(store, "Saturday", [(8, 6), (3, 6), (8, 5), (3, 5)], invited=others, seed=7)
    s = page(store, sat)[speaker_of(store, sat, 0)]
    assert s["name"] == "" and [h["name"] for h in s["hints"]] == ["Sarah"]      # not invited: only offered


def test_two_known_voices_too_alike_are_never_named_with_confidence(store):
    named_week(store)
    mon2 = meeting(store, "Monday 2", [(7, 6), (3, 6), (7, 5), (3, 5)], seed=8)   # 7 sounds like Sarah (voice 1)
    S.rename(store, mon2, speaker_of(store, mon2, 0), "Ann")
    tue = meeting(store, "Tuesday", [(7, 6), (2, 6), (7, 5), (2, 5)], seed=9)
    s = page(store, tue)[speaker_of(store, tue, 0)]
    assert not s["recognised"] or s["name"] == "Ann"                              # never Sarah by itself


def test_a_voice_heard_only_briefly_is_not_named(store):
    named_week(store)
    sun = meeting(store, "Sunday", [(1, 2.5), (2, 9), (1, 2.5), (2, 8)], seed=10)
    assert page(store, sun)[speaker_of(store, sun, 0)]["name"] == ""


def test_each_meeting_improves_the_print_and_a_wrong_one_is_left_out(store):
    for i in range(4):
        n = meeting(store, f"M{i}", [(1, 6), (2, 6), (1, 5), (2, 5)], seed=20 + i)
        sid = speaker_of(store, n, 0)
        if not page(store, n)[sid]["name"]:
            S.rename(store, n, sid, "Sarah")
        else:
            S.confirm(store, n, sid)
    bad = meeting(store, "Mistake", [(3, 6), (2, 6), (3, 5), (2, 5)], seed=30)
    S.rename(store, bad, speaker_of(store, bad, 0), "Sarah")                      # a wrong name, once
    pid = PM.find(store, "Sarah")
    pr = PM.print_of(store, pid, "model-test")
    assert pr["meetings"] == 4                                                    # five samples, one left out
    assert V.similarity(pr["vec"], _dirs()[1]) > 0.98


# ── corrections ─────────────────────────────────────────────────────────────

def test_a_wrong_recognition_corrected_is_not_made_again(store):
    named_week(store)
    tue = meeting(store, "Tuesday", [(7, 6), (2, 6), (7, 5), (2, 5)], seed=11)    # 7 sounds like Sarah ...
    s = speaker_of(store, tue, 0)
    assert page(store, tue)[s]["name"] == "Sarah" and page(store, tue)[s]["recognised"]
    S.rename(store, tue, s, "Ann")                                                # ... but is Ann
    sarah = PM.print_of(store, PM.find(store, "Sarah"), "model-test")
    assert sarah["look_alike"] > 0.8                                              # Sarah's bar rose above Ann's voice
    wed = meeting(store, "Wednesday", [(7, 6), (1, 6), (7, 5), (1, 5)], seed=12)
    p = page(store, wed)

    def said(sid):                                     # the name given, or the one offered
        return p[sid]["name"] or (p[sid]["hints"] or [{"name": ""}])[0]["name"]
    assert said(speaker_of(store, wed, 0)) == "Ann" and said(speaker_of(store, wed, 1)) == "Sarah"
    # two known voices this alike: neither is named by itself any more, only offered
    assert not any(s["recognised"] for s in p.values())


def test_naming_one_voice_settles_a_look_alike_in_the_same_meeting(store):
    named_week(store)
    mon2 = meeting(store, "Monday 2", [(7, 6), (3, 6), (7, 5), (3, 5)], seed=8)   # 7 sounds like Sarah (voice 1)
    S.rename(store, mon2, speaker_of(store, mon2, 0), "Ann")
    tue = meeting(store, "Tuesday", [(1, 6), (7, 6), (1, 5), (7, 5)], seed=17)
    p = page(store, tue)
    a, b = speaker_of(store, tue, 0), speaker_of(store, tue, 1)
    assert not p[a]["recognised"] and not p[b]["recognised"]                     # too alike to name either alone
    S.rename(store, tue, a, "Sarah")                                              # the person names one ...
    after = page(store, tue)
    assert after[b]["name"] == "Ann" and after[b]["recognised"]                   # ... and the other follows


def test_ticking_a_recognised_name_teaches_the_voice(store):
    named_week(store)
    tue = meeting(store, "Tuesday", [(1, 6), (2, 6), (1, 5), (2, 5)], seed=13)
    s = speaker_of(store, tue, 0)
    pid = PM.find(store, "Sarah")
    assert PM.print_of(store, pid, "model-test")["meetings"] == 1                 # recognised: nothing learned yet
    p = S.confirm(store, tue, s)
    me = next(x for x in p["speakers"] if x["id"] == s)
    assert me["confirmed"] and not me["recognised"]
    assert PM.print_of(store, pid, "model-test")["meetings"] == 2


def test_saying_no_to_a_suggestion_is_remembered(store):
    named_week(store)
    thu = meeting(store, "Thursday", [(8, 6), (2, 6), (8, 5), (2, 5)], seed=14)
    s = speaker_of(store, thu, 0)
    S.dismiss(store, thu, s, "Sarah")
    assert page(store, thu)[s]["hints"] == []
    assert PM.print_of(store, PM.find(store, "Sarah"), "model-test")["look_alike"] > 0.5
    fri = meeting(store, "Friday", [(8, 6), (2, 6), (8, 5), (2, 5)], seed=15)
    assert page(store, fri)[speaker_of(store, fri, 0)]["hints"] == []             # not offered again


def test_a_recognised_name_taken_off_is_not_given_back_when_the_meeting_settles_again(store):
    named_week(store)
    tue = meeting(store, "Tuesday", [(1, 6), (3, 6), (1, 5), (3, 5)], seed=16)
    s = speaker_of(store, tue, 0)
    assert page(store, tue)[s]["name"] == "Sarah"
    S.rename(store, tue, s, "")
    S.settle(store, tue)                                                          # a resumed recording ends
    assert page(store, tue)[s]["name"] == "" and not page(store, tue)[s]["recognised"]


def test_taking_a_name_off_forgets_that_meetings_sample(store):
    mon = named_week(store)
    pid = PM.find(store, "Sarah")
    S.rename(store, mon, speaker_of(store, mon, 0), "")
    assert PM.print_of(store, pid, "model-test") is None and PM.get(store, pid)


def test_naming_one_voice_offers_the_name_for_the_same_voice_heard_as_another(store):
    note = meeting(store, "Call", [(1, 6), (2, 6), (1, 5), (2, 5)])
    a, b = speaker_of(store, note, 0), speaker_of(store, note, 1)
    # as if the grouping had heard Sarah as two voices: her second line given a speaker of its own
    with store._write:
        store.db.execute("INSERT INTO note_speakers(note_id, id, side, n, updated_at) VALUES(?,?,?,?,?)",
                         (note, "s9", "system", 9, "x"))
        t = store.segments(note)[2]
        store.db.execute("UPDATE segments SET speaker='s9' WHERE id=?", (t["id"],))
        store.db.execute("UPDATE speaker_lines SET speaker='s9' WHERE note_id=? AND start_s=?", (note, t["start_s"]))
    S.rename(store, note, a, "Sarah")
    hints = S.for_page(store, note)["speakers"]
    nine = next(s for s in hints if s["id"] == "s9")
    assert [h["name"] for h in nine["hints"]] == ["Sarah"]
    S.rename(store, note, "s9", "Sarah")                                          # taking it joins the two
    assert labels(store, note)[2] == "Sarah" and b != a


def test_a_moved_line_stays_and_lines_of_the_same_voice_follow(store):
    note = meeting(store, "Call", [(1, 6), (2, 6), (1, 5), (2, 5), (2, 6)])
    a = speaker_of(store, note, 0)
    segs = store.segments(note)
    with store._write:                                 # the grouping heard both voices as one
        store.db.execute("UPDATE segments SET speaker=? WHERE note_id=?", (a, note))
        store.db.execute("UPDATE speaker_lines SET speaker=? WHERE note_id=?", (a, note))
    got = S.move_line(store, note, segs[1]["id"], "new")
    new = store.segments(note)[1]["speaker"]
    assert new not in (a, "") and set(got["moved"]) == {segs[1]["id"], segs[3]["id"], segs[4]["id"]}
    assert [s["speaker"] == new for s in store.segments(note)] == [False, True, False, True, True]
    S.settle(store, note)                                                         # regrouping keeps it there
    assert store.segments(note)[1]["speaker"] == new


def test_a_moved_line_teaches_the_named_voice(store):
    note = meeting(store, "Call", [(1, 6), (2, 6), (1, 5), (2, 5)])
    a = speaker_of(store, note, 0)
    S.rename(store, note, a, "Sarah")
    pid = PM.find(store, "Sarah")
    before = PM.print_of(store, pid, "model-test")["seconds"]
    S.move_line(store, note, store.segments(note)[1]["id"], a)
    assert PM.print_of(store, pid, "model-test")["seconds"] > before


def test_a_line_cannot_move_to_the_other_side(store):
    note = meeting(store, "Call", [(1, 6), (2, 6)], mic=[(3, 5)], settings={"split_room_voices": True})
    mic_line = next(s for s in store.segments(note) if s["source"] == "mic")
    with pytest.raises(ValueError):
        S.move_line(store, note, mic_line["id"], speaker_of(store, note, 0))
    with pytest.raises(KeyError):
        S.move_line(store, note, "nope", "new")


def test_earlier_meetings_are_listed_not_changed(store):
    mon = meeting(store, "Monday", [(1, 6), (2, 6), (1, 5), (2, 5)])              # nobody named
    tue = meeting(store, "Tuesday", [(1, 6), (3, 6), (1, 5), (3, 5)], seed=2)
    S.rename(store, tue, speaker_of(store, tue, 0), "Sarah")
    found = PM.past_matches(store, PM.find(store, "Sarah"))
    assert [(m["note_id"], m["speaker_id"]) for m in found] == [(mon, speaker_of(store, mon, 0))]
    assert found[0]["title"] == "Monday" and found[0]["label"] == "Speaker 1" and found[0]["likely"]
    assert labels(store, mon) == ["Speaker 1", "Speaker 2", "Speaker 1", "Speaker 2"]      # untouched


# ── the owner ───────────────────────────────────────────────────────────────

def test_the_owners_voice_is_learned_from_the_microphone(store):
    invited = [{"name": "James Farr", "email": "j@x.com", "me": True}, {"name": "Tom", "email": "t@x.com"}]
    meeting(store, "Call", [(2, 6), (2, 6)], mic=[(5, 8), (5, 9), (5, 8)], invited=invited)
    me = next(p for p in PM.everyone(store) if p["me"])
    assert me["name"] == "James Farr" and me["voice"] and me["seconds"] >= 20


def test_a_voice_on_the_call_like_the_owner_is_never_given_another_name(store):
    meeting(store, "Mine", [(2, 6), (2, 6)], mic=[(1, 8), (1, 9), (1, 8)])         # the owner is voice 1 ...
    other = meeting(store, "Other", [(1, 6), (3, 6), (1, 5), (3, 5)], seed=2)
    S.rename(store, other, speaker_of(store, other, 0), "Sarah")                  # ... named Sarah by mistake once
    third = meeting(store, "Third", [(1, 6), (2, 6), (1, 5), (2, 5)], seed=3)
    assert page(store, third)[speaker_of(store, third, 0)]["name"] == ""


def test_with_the_room_split_the_owners_voice_is_me_even_when_heard_less(store):
    meeting(store, "Mine", [(2, 6), (2, 6)], mic=[(1, 8), (1, 9), (1, 8)])         # the owner is voice 1
    on = {"split_room_voices": True}
    room = meeting(store, "Room", [], mic=[(3, 9), (1, 6), (3, 9), (1, 4)], settings=on, seed=5)
    assert labels(store, room) == ["Speaker 1", "Me", "Speaker 1", "Me"]


# ── what is kept, and forgetting ────────────────────────────────────────────

def test_deleting_a_meeting_takes_what_was_learned_from_it(store):
    mon = named_week(store)
    tue = meeting(store, "Tuesday", [(1, 6), (3, 6), (1, 5), (3, 5)], seed=2)
    S.confirm(store, tue, speaker_of(store, tue, 0))
    pid = PM.find(store, "Sarah")
    assert PM.print_of(store, pid, "model-test")["meetings"] == 2
    store.delete_note(mon)
    assert PM.print_of(store, pid, "model-test")["meetings"] == 1
    assert store.db.execute("SELECT COUNT(*) FROM people_samples WHERE note_id=?", (mon,)).fetchone()[0] == 0


def test_forgetting_a_person_removes_their_voice_everywhere(store):
    mon = named_week(store)
    tue = meeting(store, "Tuesday", [(1, 6), (3, 6), (1, 5), (3, 5)], seed=2)
    assert labels(store, tue)[0] == "Sarah"                                       # recognised
    pid = PM.find(store, "Sarah")
    sid_mon, sid_tue = speaker_of(store, mon, 0), speaker_of(store, tue, 0)
    assert PM.forget(store, pid)
    assert PM.get(store, pid) is None and PM.find(store, "Sarah") is None
    for table in ("people_samples", "people_prints", "people_lookalikes"):
        assert store.db.execute(f"SELECT COUNT(*) FROM {table} WHERE person_id=?", (pid,)).fetchone()[0] == 0
    assert store.db.execute("SELECT COUNT(*) FROM speaker_people WHERE person_id=?", (pid,)).fetchone()[0] == 0
    for note, sid in ((mon, sid_mon), (tue, sid_tue)):
        assert store.db.execute("SELECT COUNT(*) FROM speaker_lines WHERE note_id=? AND speaker=?",
                                (note, sid)).fetchone()[0] == 0
        assert store.db.execute("SELECT COUNT(*) FROM speaker_voices WHERE note_id=? AND id=?",
                                (note, sid)).fetchone()[0] == 0
    assert labels(store, mon)[0] == "Sarah"                                       # the name the person typed stays
    assert labels(store, tue)[0] == "Speaker 1"                                   # the one Waffler gave goes
    S.settle(store, tue)
    assert labels(store, tue)[0] == "Speaker 1"                                   # and is not given again


def test_delete_all_my_data_forgets_everyone(store):
    named_week(store)
    store.wipe()
    assert PM.everyone(store) == []
    for table in ("people_known", "people_samples", "people_prints", "speaker_people", "owner_samples"):
        assert store.db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0


def test_no_voice_or_person_leaves_with_sync(store):
    named_week(store)
    tue = meeting(store, "Tuesday", [(1, 6), (2, 6), (1, 5), (2, 5)], seed=2)
    out = json.dumps(store.export_changes(""))
    assert '"voice"' not in out and "people_" not in out and "person" not in out
    assert all(set(r) == {"id", "side", "n", "name", "me", "merged_into", "updated_at"}
               for n in store.export_changes("")["notes"] for r in n["speakers"])
    assert labels(store, tue)[0] == "Sarah"


def test_turned_off_nothing_is_learned_or_recognised(store):
    store.set_settings({"recognise_voices": False})
    named_week(store)
    assert PM.everyone(store) == []
    store.set_settings({"recognise_voices": True})
    named_week(store)
    store.set_settings({"recognise_voices": False})
    tue = meeting(store, "Tuesday", [(1, 6), (2, 6), (1, 5), (2, 5)], seed=2)
    assert labels(store, tue)[:2] == ["Speaker 1", "Speaker 2"]


# ── the people list ─────────────────────────────────────────────────────────

def test_people_can_be_renamed_given_addresses_and_merged(store):
    mon = named_week(store)
    tom = PM.find(store, "Tom")
    PM.update(store, tom, name="Tom Baker", emails=["TOM@example.com", "bad"])
    assert PM.get(store, tom)["name"] == "Tom Baker" and PM.get(store, tom)["emails"] == ["tom@example.com"]
    assert labels(store, mon)[1] == "Tom"                                         # a meeting is never rewritten
    tue = meeting(store, "Tuesday", [(2, 6), (3, 6), (2, 5), (3, 5)], seed=2)
    assert labels(store, tue)[0] == "Tom Baker"                                   # the new name from now on
    twin = PM.create(store, "Thomas", ["thomas@example.com"])
    merged = PM.merge(store, twin, tom)
    assert merged["id"] == tom and set(merged["emails"]) == {"tom@example.com", "thomas@example.com"}
    assert PM.get(store, twin) is None
    with pytest.raises(KeyError):
        PM.merge(store, "nope", tom)
    with pytest.raises(ValueError):
        PM.update(store, tom, name="  ")


def test_a_typed_first_name_finds_the_invited_person_and_their_address(store):
    invited = [{"name": "Sarah Jones", "email": "sarah@example.com"}]
    note = meeting(store, "Call", [(1, 6), (2, 6), (1, 5), (2, 5)], invited=invited)
    S.rename(store, note, speaker_of(store, note, 0), "Sarah")
    p = PM.get(store, PM.find(store, email="sarah@example.com"))
    assert p["name"] == "Sarah" and p["emails"] == ["sarah@example.com"]


def test_names_kept_by_an_older_waffler_become_people(store):
    note = meeting(store, "Old", [(1, 6), (2, 6), (1, 5), (2, 5)])
    sid = speaker_of(store, note, 0)
    v = PM.voices_of(store, note)[sid]["vec"]
    with store._write:
        store.db.execute("INSERT INTO known_voices(note_id, id, name, voice) VALUES(?,?,?,?)",
                         (note, sid, "Priya", json.dumps([float(x) for x in v])))
        store.db.execute("DELETE FROM people_meta")
    store._people_memory_ready = False
    PM.ensure(store)
    pid = PM.find(store, "Priya")
    assert pid and PM.print_of(store, pid, "model-test")["meetings"] == 1
    assert PM.links(store, note)[sid]["status"] == "confirmed"


# ── the notes ───────────────────────────────────────────────────────────────

def test_the_notes_writer_reads_a_guessed_name_as_a_guess(store):
    named_week(store)
    thu = meeting(store, "Thursday", [(8, 6), (2, 6), (8, 5), (2, 5)], seed=5)
    who = [s["who"] for s in S.for_writer(store, thu, store.segments(thu))]
    assert who == ["Speaker 1 (maybe Sarah)", "Tom", "Speaker 1 (maybe Sarah)", "Tom"]
    assert labels(store, thu)[0] == "Speaker 1"                                   # the page still says Speaker 1


def test_settling_a_guess_puts_the_name_in_the_notes(store):
    named_week(store)
    thu = meeting(store, "Thursday", [(8, 6), (2, 6), (8, 5), (2, 5)], seed=5)
    store.update_note(thu, summary="### Next steps\n- Speaker 1 (maybe Sarah) to send the contract.\n"
                                   "- Tom to book the room.")
    S.rename(store, thu, speaker_of(store, thu, 0), "Priya")
    assert store.get_note(thu)["summary"] == ("### Next steps\n- Priya to send the contract.\n"
                                               "- Tom to book the room.")


# ── the built-in measurement ────────────────────────────────────────────────

def test_the_built_in_measurement_learns_but_never_names_by_itself(store):
    from tests import _synth_voices as SV
    sarah, tom = SV.speaker(1, "high"), SV.speaker(2, "low")

    def call(title, seed):
        note = store.create_note(title)
        audio, lines = SV.meeting([sarah, tom], [(0, 7), (1, 7), (0, 6), (1, 6), (0, 6)], seed=seed)
        segs = [{"start_s": ln["start_s"], "end_s": ln["end_s"], "text": "words", "source": "system",
                 "session_n": 1} for ln in lines]
        S.label_chunk(store, note["id"], {"system": segs}, {"system": [(0.0, audio)]}, settings={},
                      embedder_=V.SpectralEmbedder())
        store.add_segments(note["id"], segs)
        S.settle(store, note["id"])
        return note["id"]
    mon = call("Monday", 1)
    S.rename(store, mon, store.segments(mon)[0]["speaker"], "Sarah")
    pid = PM.find(store, "Sarah")
    assert PM.print_of(store, pid, "spectral")["meetings"] == 1
    tue = call("Tuesday", 2)
    assert not any(s["recognised"] for s in S.for_page(store, tue)["speakers"])


def test_calibration_never_names_with_an_unknown_kind():
    assert PM.calibration("something-else")["confident"] is None
    assert PM.calibration("spectral")["confident"] is None
    assert PM.calibration("model-test")["confident"] == PM.CALIBRATION["model"]["confident"]


def test_a_future_sync_shape_carries_names_and_only_optionally_prints(store, tmp_path):
    named_week(store)
    rows = PM.export_rows(store)
    assert {r["name"] for r in rows} == {"Sarah", "Tom"} and all("prints" not in r for r in rows)
    assert all(r["prints"] for r in PM.export_rows(store, with_prints=True))
    other = Store(tmp_path / "other.db")
    assert PM.take_rows(other, rows) == 2 and {p["name"] for p in PM.everyone(other)} == {"Sarah", "Tom"}
    assert PM.take_rows(other, rows) == 0                                         # not newer: nothing taken
