"""Where Loose Ends keeps what it found (src/loose_ends_store.py): one file in
the data folder, written atomically, small, private, and gone with "Delete all
my data". Every promise here is made up; each test has its own data folder
(tests/conftest.py)."""
import json
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import loose_ends as L  # noqa: E402
import loose_ends_store as S  # noqa: E402
from data_paths import data_file  # noqa: E402

MONDAY = datetime(2026, 12, 7, 9, 30).astimezone()
TODAY = date(2026, 12, 7)


def dictation(n=1, app="Mail"):
    return {"kind": "dictation", "id": n, "app": app, "at": MONDAY.isoformat()}


def meeting(note="n1", line="said", seg="s9"):
    return {"kind": "meeting", "id": note, "title": "Weekly sync", "line": line, "segment": seg,
            "start_s": 754.2, "at": MONDAY.isoformat()}


def add(text, source=None, said=MONDAY):
    return S.add(L.find(text, said), source or dictation(), said.isoformat())


def items():
    return json.loads(data_file(S.FILE).read_text(encoding="utf-8"))["items"]


def test_settings_default_off_and_only_true_or_false_changes_them():
    assert S.settings_of({}) == {"on": False, "nudge": True, "model_check": False}
    assert S.settings_of({"loose_ends": {"on": "yes", "nudge": False}}) == \
        {"on": False, "nudge": False, "model_check": False}
    assert S.settings_of({"loose_ends": {"on": True}})["on"] is True
    assert S.merged_settings({}, {"on": False})["on"] is False
    for bad in ({"on": "false"}, {"colour": True}):
        try:
            S.merged_settings({}, bad)
        except ValueError:
            continue
        raise AssertionError(bad)


def test_a_promise_is_kept_with_its_quote_source_date_and_person():
    [iid] = add("Hi Sam, I'll send you the deck by Friday.")
    [it] = items()
    assert it["id"] == iid and it["quote"] == "I'll send you the deck by Friday."
    assert it["source"] == {"kind": "dictation", "id": 1, "app": "Mail", "at": MONDAY.isoformat()}
    assert (it["due"], it["due_hint"], it["person"], it["state"]) == ("2026-12-11", "by Friday", "Sam", "open")


def test_the_same_words_from_the_same_source_are_kept_once():
    assert add("I'll call the bank tomorrow.")
    assert add("I'll call the bank tomorrow.") == []
    assert len(items()) == 1


def test_the_same_promise_dictated_twice_is_one_item_with_two_sources():
    add("I'll send you the deck by Friday.", dictation(1))
    assert add("Just to say I'll send the deck on Friday.", dictation(2)) == []
    [it] = items()
    assert [s["id"] for s in it["sources"]] == [2]


def test_said_in_a_meeting_and_written_in_its_notes_is_one_item_in_the_persons_own_words():
    noted = L.my_next_steps("### Next steps\n- Me: Send Sam the deck by Friday", said_at=MONDAY)
    S.add(noted, meeting(line="next_step"), MONDAY.isoformat())
    S.add(L.find("Yeah, I'll send you the deck by Friday.", MONDAY, "en", "meeting"), meeting(), MONDAY.isoformat())
    [it] = items()
    assert it["kind"] == "said" and it["quote"] == "Yeah, I'll send you the deck by Friday."
    assert it["sources"][0]["line"] == "next_step"
    assert it["person"] == "Sam"


def test_different_promises_stay_apart():
    add("I'll send you the deck by Friday.", dictation(1))
    add("I'll send you the invoice by Friday.", dictation(2))
    assert len(items()) == 2


def test_not_a_promise_teaches_a_pattern_that_is_never_offered_again_and_undo_forgets_it():
    [iid] = add("I'll pick the kids up at three.", dictation(1))
    assert S.answer(iid, "not_promise")["ok"]
    assert add("I'll pick the kids up tomorrow.", dictation(2)) == []
    assert S.answer(iid, "undo")["ok"]
    # Offered again: it joins the promise that is open again, rather than being left out.
    add("I'll pick the kids up on Friday.", dictation(3))
    assert [s["id"] for s in S.get(iid)["sources"]] == [3]


def test_done_snooze_wake_and_undo():
    [iid] = add("I'll call the bank tomorrow.")
    assert S.answer(iid, "snooze", "2026-12-07", today=TODAY)["ok"] is False      # not today or before
    assert S.answer(iid, "snooze", "2026-12-09", today=TODAY)["ok"]
    v = S.view(TODAY)
    assert v["open"] == 0 and v["snoozed"] == 1
    woke = S.view(date(2026, 12, 9))
    assert [r["id"] for r in woke["groups"]["today"]] == [iid]
    assert S.answer(iid, "done")["ok"]
    assert S.view(date(2026, 12, 9))["open"] == 0
    assert S.answer(iid, "undo")["ok"]
    assert S.get(iid)["state"] == "open"
    assert S.answer(iid, "fly")["ok"] is False
    assert S.answer("le_nope", "done")["ok"] is False


def test_the_list_is_grouped_today_this_week_later_and_no_date():
    add("I'll call the bank today.", dictation(1))
    add("I'll send the forms by Friday.", dictation(2))
    add("I'll renew my passport next month.", dictation(3))
    add("I'll order more printer paper.", dictation(4))
    groups = S.view(TODAY)["groups"]
    assert [len(groups[g]) for g in ("today", "week", "later", "nodate")] == [1, 1, 1, 1]


def test_an_old_open_promise_with_no_date_ahead_moves_to_older():
    old = MONDAY - timedelta(days=20)
    add("I'll order more printer paper.", dictation(1), said=old)
    v = S.view(TODAY)
    assert v["open"] == 0 and len(v["older"]) == 1


def test_looks_done_is_only_a_suggestion_and_can_be_declined():
    [iid] = add("I'll send you the deck by Friday.")
    assert S.suggest_done(iid, "Here's the deck.", dictation(2))
    assert S.get(iid)["state"] == "open" and S.get(iid)["looks_done"]["quote"] == "Here's the deck."
    S.answer(iid, "looks_done_no")
    assert not S.suggest_done(iid, "Here is the deck again.", dictation(3))


def test_retention_follows_the_journal_and_closed_ones_go_after_a_month():
    add("I'll call the bank tomorrow.", dictation(1), said=MONDAY - timedelta(days=40))
    [iid] = add("I'll send the forms tonight.", dictation(2))
    S.answer(iid, "done")
    assert S.prune(keep_days=30) == 1
    assert S.prune(keep_days=0, now=datetime.now().astimezone() + timedelta(days=31)) == 1
    assert items() == []


def test_a_promise_goes_when_its_dictation_or_meeting_is_deleted():
    add("I'll call the bank tomorrow.", dictation(1))
    add("I'll send the forms tonight.", dictation(2))
    S.prune(gone_sources={("dictation", 1)})
    assert [i["source"]["id"] for i in items()] == [2]


def test_bounded():
    for n in range(S.MAX_OPEN + 20):
        S.add([{"quote": f"I'll write chapter {n} tonight.", "key": f"chapter{n}|writ", "pattern": f"p{n}"}],
              dictation(n + 1), (MONDAY + timedelta(minutes=n)).isoformat())
    kept = items()
    assert len(kept) == S.MAX_OPEN
    assert kept[0]["quote"] == "I'll write chapter 20 tonight."          # the oldest went first


def test_delete_all_my_data_wipes_the_file_and_work_begun_before_it_is_not_written_back():
    add("I'll call the bank tomorrow.")
    gen = S.generation()
    assert S.wipe()
    assert not data_file(S.FILE).exists()
    assert S.add(L.find("I'll send the forms tonight.", MONDAY), dictation(2), MONDAY.isoformat(), gen) == []
    S.mark_scanned("dictation", 2, "abc", gen)
    assert not data_file(S.FILE).exists()


def test_an_unreadable_file_is_started_afresh_not_a_crash():
    data_file(S.FILE).parent.mkdir(parents=True, exist_ok=True)
    data_file(S.FILE).write_text("{not json", encoding="utf-8")
    assert S.view(TODAY)["open"] == 0
    assert add("I'll call the bank tomorrow.")


def test_the_file_holds_no_text_of_what_was_scanned():
    add("I'll call the bank tomorrow.")
    S.mark_scanned("dictation", 1, L.text_hash("I'll call the bank tomorrow. And some private words."))
    raw = data_file(S.FILE).read_text(encoding="utf-8")
    assert "private words" not in raw
    assert json.loads(raw)["scanned"] == {"d:1": L.text_hash("I'll call the bank tomorrow. And some private words.")}


def test_read_only_for_the_connector_never_writes():
    add("I'll call the bank tomorrow.")
    before = data_file(S.FILE).stat().st_mtime_ns
    assert [i["quote"] for i in S.read_only()] == ["I'll call the bank tomorrow."]
    assert data_file(S.FILE).stat().st_mtime_ns == before


def test_switched_back_on_it_watches_from_then():
    first = S.start_watching("2026-12-01T09:00:00+00:00")
    assert S.start_watching("2026-12-05T09:00:00+00:00") == first
    assert S.restart_watching("2026-12-07T09:00:00+00:00") == "2026-12-07T09:00:00+00:00"
