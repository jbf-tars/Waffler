"""The rest of the meetings features, end to end through the page's own calls,
against scripts/e2e/server.py (same stand-ins as scripts/e2e_meeting_check.py).

    python scripts/e2e/more_checks.py RUN_DIR [--speed 6]

Covers: a failed transcription retried by itself and one unreadable chunk
set aside (3), a source dropping and coming back (4), templates and saved
prompts (7), Ask while recording (8), Ask across meetings (9), speakers
(11), people, filter, export and settings (13)."""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE.parent.parent))

import make_audio  # noqa: E402
from e2e_meeting_check import RESULTS, Server, check, free_port  # noqa: E402


def meeting(c, script, speed, until=None, during=None):
    """Record the meeting (or `until` seconds of it), calling `during(c, nid)`
    half way through; returns the note id once it is finished."""
    length = until or script["length_s"] + 1
    c.control("clock", speed=speed)
    nid = c.data("POST", "/record/start", {})["note"]["id"]
    time.sleep(length / speed / 2)
    if during:
        during(c, nid)
    time.sleep(length / speed / 2)
    c.data("POST", "/record/stop", {})
    return nid


def retry_checks(server, script, speed):
    print("3  a failed transcription is retried by itself", flush=True)
    c = server.client
    c.control("fail_transcribe", always=1)
    nid = meeting(c, script, speed, until=90)
    note = c.wait_note(nid, lambda n: n["status"] != "processing", timeout=120)
    folder = server.run / "meetings" / "audio" / nid
    waiting = sorted(folder.glob("*.wait.flac"))
    check("failed parts keep their audio on disk", len(waiting) > 0, f"{len(waiting)} waiting")
    check("the meeting says what went wrong", bool(note["error"]), note["error"][:80])
    booked = c.control("retries")["retries"].get(nid)
    check("a retry is booked", booked is not None, json.dumps(booked))
    if booked:
        wait_s = booked["next_at"] - time.time()
        check("first retry in about a minute", 30 <= wait_s <= 75, f"{wait_s:.0f} s")
    # One chunk made unreadable: the rest must still be written down.
    bad = waiting[len(waiting) // 2] if waiting else None
    if bad:
        bad.write_bytes(b"not audio")
    c.control("fail_transcribe", n=0, always=0)
    calls_before = c.control("info")["transcribe_calls"]
    # The first try is due in a minute: wait for it to fire by itself.
    # The first try is due in a minute and must fire by itself; the
    # unreadable chunk then needs three tries in all, so later tries are
    # asked for at once rather than waiting 5 and 30 minutes.
    t0 = time.time()
    fired = None
    while time.time() < t0 + 240:
        note = c.data("GET", f"/notes/{nid}")
        if fired is None and c.control("info")["transcribe_calls"] > calls_before:
            fired = time.time() - t0
        if note["status"] == "ready" and note["summary"] and not list(folder.glob("*.wait.flac")):
            break
        if fired is not None and time.time() > t0 + fired + 10:
            c.control("retry_now")
        time.sleep(2)
    check("the first retry fired by itself, about a minute later", fired is not None and fired <= 75,
          f"{fired:.0f} s after the failure" if fired else "never")
    texts = [s["text"] for s in note["segments"]]
    check("the retry fired by itself and the meeting finished", note["status"] == "ready" and bool(note["summary"]),
          f"{note['status']} {note['error'][:60]!r}")
    check("no audio left waiting", not list(folder.glob("*.wait.flac")))
    if bad:
        check("the unreadable chunk is set aside, kept, and named in the transcript",
              any("couldn't be transcribed" in t for t in texts) and any(folder.glob("*.unreadable")),
              next((t for t in texts if "couldn't" in t), "none"))
    check("no line twice after retries", len(texts) == len(set(texts)))


def drop_checks(server, script, speed):
    print("4  a source drops and comes back", flush=True)
    c = server.client
    seen = {}

    def during(c, nid):
        c.control("fault", name="drop-mic")            # the helper dies: it is started again
        time.sleep(3)
        seen["after_drop"] = c.data("GET", "/state")
        c.control("fault", name="stall-mic")           # stays alive, sends nothing
        time.sleep(9)
        seen["stalled"] = c.data("GET", "/state")
        c.control("fault", name="stall-mic", off=1)
        time.sleep(5)
        seen["back"] = c.data("GET", "/state")
        c.control("fault", name="drop-system")         # the computer-sound helper dies
        time.sleep(4)
        seen["system_drop"] = c.data("GET", "/state")
    nid = meeting(c, script, speed, until=200, during=during)
    note = c.wait_note(nid, lambda n: n["status"] != "processing", timeout=120)
    check("a quick microphone drop is not mentioned", not seen["after_drop"]["warnings"],
          str(seen["after_drop"]["warnings"]))
    check("still recording after the drop", seen["after_drop"]["recording"])
    st = seen["stalled"]
    check("a microphone silent for 9 s is shown as lost", "mic" in st["sources_down"]
          and any(w.startswith("Microphone lost") for w in st["warnings"]), str(st["warnings"]))
    check("and its return is shown", not seen["back"]["sources_down"]
          and any("back" in w for w in seen["back"]["warnings"]), str(seen["back"]["warnings"]))
    sd = seen["system_drop"]
    check("computer sound helper dying is restarted quietly", sd["recording"] and not sd["sources_down"],
          str(sd["warnings"]))
    srcs = {s["source"] for s in note["segments"] if s["start_s"] > 100 / 1}
    check("both sides have lines after the faults", srcs == {"mic", "system"}, str(srcs))
    check("meeting finished", note["status"] == "ready", note["error"])
    return nid


def call_offer_checks(c, speed):
    print("5  'Record this call?' and the offer to finish", flush=True)
    c.control("clock", speed=speed)
    r = c.control("assist", holders="self", advance=5)
    check("Waffler holding the microphone itself is not a call", not r["shown"])
    r = c.control("assist", holders="zoom", advance=3)
    offer = r["shown"][-1] if r["shown"] else {}
    check("Zoom on the microphone brings 'Record this Zoom call?'", offer.get("heading") == "Record this Zoom call?",
          offer.get("heading", "nothing"))
    check("offer has Record and Not now", offer.get("buttons") == ["Record", "Not now"], str(offer.get("buttons")))
    r = c.control("assist", advance=60)
    check("left alone it never starts recording by itself", not r["state"]["recording"])
    check("asked once per call", len(r["shown"]) == 1, f"{len(r['shown'])} offers")
    r = c.control("assist", action="meeting_record", advance=2)
    check("Record starts the meeting", r["state"]["recording"])
    nid = r["state"]["note_id"]
    c.control("assist", advance=3)                  # the call goes on while it records
    r = c.control("assist", holders="", advance=5)
    fin = r["shown"][-1]
    check("the call ending offers to finish", fin["heading"] == "Call ended. Finish the meeting?", fin["heading"])
    r = c.control("assist", advance=90)
    check("left alone it never stops by itself", r["state"]["recording"])
    r = c.control("assist", action="meeting_not_now", advance=2)
    check("Not now leaves it recording", r["state"]["recording"])
    r = c.control("assist", action=f"meeting_finish:{nid}", advance=1)
    check("Finish stops it", not r["state"]["recording"])
    c.wait_note(nid, lambda n: n["status"] != "processing", timeout=120)
    n0 = len(r["shown"])
    r = c.control("assist", holders="chrome", advance=12)
    check("a browser on the microphone for 10 s brings an offer", len(r["shown"]) == n0 + 1
          and r["shown"][-1]["heading"] == "Record this call?", r["shown"][-1]["heading"])
    r = c.control("assist", action="meeting_not_now", holders="", advance=5)
    r = c.control("assist", holders="chrome", advance=15 * 60)
    check("Not now on a browser's offer keeps it quiet", len(r["shown"]) == n0 + 1, f"{len(r['shown']) - n0} offers")
    r = c.control("assist", holders="", advance=5)
    r = c.control("assist", holders="zoom", advance=5, setting=0)
    check("with Notice calls off, no offer", len(r["shown"]) == n0 + 1)
    c.control("assist", holders="", setting=1, advance=1)
    try:
        from src import mic_users
        real = mic_users.holders()
        check("the real microphone-users query runs on this Mac (read only)", isinstance(real, list),
              f"{len(real)} programs hold the microphone now")
    except Exception as e:  # noqa: BLE001
        check("the real microphone-users query runs on this Mac (read only)", False, type(e).__name__)


def calendar_checks(c, nids):
    print("10 calendar (made-up events through the real MacCalendar)", flush=True)
    if nids:     # a past meeting with Priya, for the brief
        c.data("POST", f"/notes/{nids[0]}/people", {"name": "Priya Shah", "email": "priya@example.com"})
    n0 = len(c.control("assist")["shown"])
    r = c.control("assist", calendar=1, holders="", advance=2)
    new = r["shown"][n0:]
    rem = next((s for s in new if s["kind"] == "meeting_reminder"), None)
    check("a reminder a minute before a meeting with others", rem is not None and rem["heading"] == "Meeting in a minute",
          rem["heading"] if rem else "none")
    if rem:
        check("the reminder names the meeting", rem["body"].startswith("Launch plan check-in"), rem["body"][:100])
        check("the reminder carries a brief from past meetings with them", len(rem["body"]) > len("Launch plan check-in."),
              rem["body"][:160])
    r = c.control("assist", action="meeting_record", advance=60)       # the event has started by now
    nid = r["state"]["note_id"]
    c.control("assist", advance=3)
    note = c.data("GET", f"/notes/{nid}")
    check("the meeting takes the event's title", note["title"] == "Launch plan check-in", note["title"])
    names = sorted(p["name"] for p in note["people"])
    check("the meeting takes the event's people", {"Priya Shah", "Tom Reed"} <= set(names), str(names))
    c.data("POST", "/record/stop", {})
    c.wait_note(nid, lambda n: n["status"] != "processing", timeout=120)


def template_prompt_checks(c, nid):
    print("7  templates and saved prompts", flush=True)
    t = c.data("POST", "/templates", {"name": "Board meeting", "sections": [
        {"heading": "Decisions", "instruction": "What was agreed."},
        {"heading": "Risks", "instruction": "What could go wrong."}]})
    mine = next((x for x in t if x["name"] == "Board meeting"), None)
    check("template created", mine is not None)
    t = c.data("PUT", f"/templates/{mine['id']}", {"name": "Board meeting", "sections": [
        {"heading": "Decisions", "instruction": "What was agreed, and why."}]})
    mine = next(x for x in t if x["id"] == mine["id"])
    check("template edited", "and why" in json.dumps(mine["sections"]))
    c.data("POST", f"/notes/{nid}/enhance", {"template_id": mine["id"]})
    note = c.wait_note(nid, lambda n: n["status"] != "processing", timeout=60)
    check("notes rewritten with the template", "### Decisions" in note["summary"] and note["template_id"] == mine["id"],
          note["summary"][:40])
    t = c.data("DELETE", f"/templates/{mine['id']}")
    check("template deleted", all(x["id"] != mine["id"] for x in t))
    c.data("GET", "/app")
    p = c.data("GET", "/prompts")
    email = next((x for x in p if x["id"] == "follow-up-email"), None)
    check("Follow-up email is offered with a / shortcut", email is not None and email.get("shortcut"),
          email and email.get("shortcut"))
    ans = c.data("POST", "/ask", {"question": email["prompt"], "note_id": nid})
    check("the follow-up email comes back", "Subject" in ans.get("answer", ""), ans.get("answer", "")[:60])
    p = c.data("POST", "/prompts", {"name": "Risks only", "prompt": "List the risks raised."})
    own = next((x for x in p if x["name"] == "Risks only"), None)
    check("own saved prompt created", own is not None)
    p = c.data("PUT", f"/prompts/{own['id']}", {"name": "Risks only", "prompt": "List every risk raised."})
    check("own saved prompt edited", any(x["prompt"] == "List every risk raised." for x in p))
    p = c.data("DELETE", f"/prompts/{own['id']}")
    check("own saved prompt deleted", all(x["id"] != own["id"] for x in p))
    r = c.call("PUT", "/prompts/follow-up-email", {"name": "x", "prompt": "y"})
    check("a built-in prompt cannot be changed", r["status"] == 400, r["body"].get("detail", ""))


def ask_live_checks(c, script, speed):
    print("8  Ask while the meeting records", flush=True)
    answers = {}

    def during(c, nid):
        starters = c.data("GET", "/ask/starters")["live"]
        answers["starters"] = starters
        for q in ("Catch me up", "What was just decided?", "What should I ask next?"):
            t = time.time()
            r = c.data("POST", "/ask", {"question": q, "note_id": nid})
            answers[q] = (r, time.time() - t, c.data("GET", "/state")["recording"])
    nid = meeting(c, script, speed, until=240, during=during)
    check("live starters offered", len(answers["starters"]) >= 3, str(answers["starters"])[:100])
    for q in ("Catch me up", "What was just decided?", "What should I ask next?"):
        r, took, rec = answers[q]
        check(f"'{q}' answers during the recording, pointing at lines", bool(r.get("answer")) and bool(r.get("refs"))
              and rec, f"{took:.1f} s: {r.get('answer', '')[:60]}")
    c.wait_note(nid, lambda n: n["status"] != "processing", timeout=120)
    return nid


def ask_all_checks(c, nids):
    print("9  Ask across all meetings", flush=True)
    note = c.data("GET", f"/notes/{nids[0]}")
    c.data("POST", f"/notes/{nids[0]}/people", {"name": "Priya Shah", "email": "priya@example.com"})
    for q, scope_key in (("What did we decide about the press release?", None),
                         ("What did we discuss this week?", "from"),
                         ("What did Priya Shah agree to?", "people")):
        r = c.data("POST", "/ask", {"question": q})
        refs = r.get("refs") or {}
        sources = r.get("sources") or []
        ok = bool(r.get("answer")) and (bool(refs) or bool(sources))
        if scope_key:
            ok = ok and scope_key in (r.get("scope") or {})
        check(f"'{q}' answers with sources", ok,
              f"scope {r.get('scope')}, {len(refs)} line links, {len(sources)} meetings")
        for src in sources[:2]:
            opened = c.call("GET", f"/notes/{src['id']}")
            check(f"  meeting source '{src['title']}' opens", opened["status"] == 200)
        for k, ref in list(refs.items())[:2]:
            target = c.call("GET", f"/notes/{ref['note_id']}")
            seg_ids = {s["id"] for s in target["body"].get("segments", [])}
            check(f"  source [{k}] opens the right meeting at its line", target["status"] == 200
                  and bool(set(ref.get("segments") or [ref.get("id")]) & seg_ids), ref.get("title", ""))
    del note


def speaker_checks(c, nid):
    print("11 speakers", flush=True)
    note = c.data("GET", f"/notes/{nid}")
    sp = note["speakers"]
    check("'Them' is split into numbered speakers", len([s for s in sp if not s["me"]]) >= 1,
          ", ".join(s["label"] for s in sp))
    hints = [(s["id"], h) for s in sp for h in s.get("hints", [])]
    check("names are suggested from what was said", len(hints) >= 1,
          "; ".join(f"{h.get('name')}" for _, h in hints))
    if hints:
        sid, h = hints[0]
        n2 = c.data("POST", f"/notes/{nid}/speakers", {"speaker_id": sid, "name": h["name"]})
        lines = [s for s in n2["segments"] if s.get("speaker") == sid]
        check("accepting a suggestion names every line of that voice", lines and all(s["who"] == h["name"] for s in lines),
              f"{len(lines)} lines")
        if len(hints) > 1:
            sid2, h2 = hints[1]
            n3 = c.data("POST", f"/notes/{nid}/speakers", {"speaker_id": sid2, "name": h2["name"], "dismiss": True})
            left = [x for s in n3["speakers"] if s["id"] == sid2 for x in s.get("hints", []) if x["name"] == h2["name"]]
            check("declining a suggestion keeps it from coming back", not left)
    other = next((s for s in sp if not s["me"]), None)
    if other:
        n4 = c.data("POST", f"/notes/{nid}/speakers", {"speaker_id": other["id"], "name": "Alex Brown"})
        lines = [s for s in n4["segments"] if s.get("speaker") == other["id"]]
        check("renaming a speaker applies to the whole meeting", lines and all(s["who"] == "Alex Brown" for s in lines))
        check("the new name is in the notes' material", "Alex Brown" in c.data("GET", f"/notes/{nid}/transcript-text")["text"])


def people_export_settings_checks(server, nid):
    print("13 people, filter, export, settings", flush=True)
    c = server.client
    n = c.data("POST", f"/notes/{nid}/people", {"name": "Tom Reed", "email": "tom@example.com"})
    tom = next((p for p in n["people"] if p["name"] == "Tom Reed"), None)
    check("person added to a meeting", tom is not None)
    everyone = c.data("GET", "/people")
    check("people list has them", any("Tom" in json.dumps(p) for p in everyone), str(everyone)[:100])
    key = next((p["key"] for p in everyone if p["name"] == "Tom Reed"), "")
    only = c.data("GET", f"/notes?person={key}")
    check("filter by person lists only their meetings", nid in [x["id"] for x in only]
          and all("Tom Reed" in x.get("people", []) for x in only), f"{len(only)} meetings")
    n = c.data("POST", f"/notes/{nid}/people/remove", {"key": key})
    check("person removed", all(p["name"] != "Tom Reed" for p in n["people"]))
    r = c.data("POST", f"/notes/{nid}/export", {})
    path = server.run / "home" / "Desktop" / r["name"]
    text = path.read_text() if path.exists() else ""
    note = c.data("GET", f"/notes/{nid}")
    missing = [s["text"] for s in note["segments"] if s["text"] not in text]
    check("export file written and readable", bool(text) and note["title"] in text, r["name"])
    check("export has the notes and every transcript line", not missing and "Launch moves" in text,
          f"{len(missing)} lines missing")
    out = c.data("PUT", "/settings", {"keep_audio": False})
    check("meeting setting saved", out.get("keep_audio") is False)
    c.data("PUT", "/settings", {"keep_audio": True})


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("run_dir")
    ap.add_argument("--speed", type=float, default=6.0)
    ap.add_argument("--only", default="")
    args = ap.parse_args()
    run = Path(args.run_dir)
    run.mkdir(parents=True, exist_ok=True)
    import shutil
    import tempfile
    cache = Path(tempfile.gettempdir()) / "waffler-e2e-audio"
    script = make_audio.build(cache)
    shutil.copytree(cache, run / "audio", dirs_exist_ok=True)
    server = Server(run, free_port())
    want = (lambda k: not args.only or k in args.only.split(","))
    try:
        server.start()
        c = server.client
        nids = []
        if want("5"):
            call_offer_checks(c, args.speed)
        if want("3"):
            retry_checks(server, script, args.speed)
        if want("4"):
            nids.append(drop_checks(server, script, args.speed))
        if want("8"):
            nids.append(ask_live_checks(c, script, args.speed))
        if want("7") and nids:
            template_prompt_checks(c, nids[0])
        if want("11") and nids:
            speaker_checks(c, nids[-1])
        if want("9") and nids:
            ask_all_checks(c, nids)
        if want("10"):
            calendar_checks(c, nids)
        if want("13") and nids:
            people_export_settings_checks(server, nids[0])
    except Exception as e:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        check("ran to the end", False, f"{type(e).__name__}: {e}")
    finally:
        server.stop()
    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)} passed, {len(failed)} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
