"""Waffler's own account and meeting code against the real account service, from sign-up to the
bill, on this computer: a new person signs in, pays, records a call, dictates, sees what it
cost, uses the month up and goes on with their own key, is billed, carries on, cancels.

    python scripts/money_path.py SERVICE_FOLDER [SERVICE_PYTHON]

SERVICE_FOLDER is a checkout of the service with scripts/money_server.py. Stripe, the mail and
the speech provider are stand-ins there; everything between them and this app is the real thing.
Nothing outside this computer is reached and nothing of the person's is read.
"""
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FOLDER = tempfile.mkdtemp(prefix="waffler-money-app-")
os.environ.update(WAFFLER_DATA_DIR=FOLDER, WAFFLER_MEETINGS_HOME=str(Path(FOLDER) / "meetings"), NATTER_NO_KEYRING="1")
for name in ("GROQ_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "NATTER_CUSTOM_API_KEY"):
    os.environ[name] = ""
sys.path[:0] = [str(ROOT / "src"), str(ROOT)]

import httpx  # noqa: E402
import numpy as np  # noqa: E402
import webbrowser  # noqa: E402

RATE, failures = 16000, []


def check(what, ok, seen=""):
    print(("  ok    " if ok else "  WRONG ") + what + (f"   ({seen})" if seen != "" else ""))
    if not ok:
        failures.append(what)


def speech(seconds, pitch=220):
    t = np.arange(int(seconds * RATE)) / RATE
    return (0.2 * np.sin(2 * np.pi * pitch * t) * (np.sin(2 * np.pi * 0.8 * t) > -0.3)).astype(np.float32)


def dictation(key):
    """What one dictation comes to: (its words, or the sentence that says why not; how it went).
    `key`: this person has their own Groq key, which hears "from my own key"."""
    import transcribe_whisper as tw
    tw.WhisperTranscriber._transcribe_groq = lambda self, audio: "from my own key"
    t = tw.WhisperTranscriber(api_key="", groq_api_key="gsk_not_a_real_key" if key else "")
    if key:
        t._groq_client = object()
    t.plus_allowed = True
    sound = io.BytesIO()
    with wave.open(sound, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes((speech(4) * 32767).astype(np.int16).tobytes())
    try:
        return t.transcribe_sync(sound.getvalue()), t.last_plus_gone
    except tw.PlusError as e:
        return str(e), "not sent"


def month_used_up(plan, email, do, account, call):
    """The promise on the price card: Waffler carries on with your device, or your own key."""
    import local_llm
    import local_stt
    from meetings import transcribe as mt
    local_stt._is_ready = lambda *a, **k: False              # no model on this computer, whichever one this is
    local_llm.should_use = lambda *a, **k: False
    said, how = dictation(key=True)
    check("a dictation goes through Plus, key or no key", said.startswith("This is sentence") and how == "", said)
    do("use_up", email)
    account.refresh_plan()
    if plan == "payg":
        so_far = ((account.status()["billing"] or {}).get("payg") or {}).get("so_far")
        check("a month never comes to more than it says", so_far == "£19.80", so_far)
    said, how = dictation(key=False)
    check("used up, with nothing else here: a dictation is kept and says why", "used up" in said and how == "not sent", said)
    note = call(60, ("mic",), used_up=True)
    check("and so is a meeting", "used up" in note["error"] and note["audio"] and not note["segments"], note["error"])
    said, how = dictation(key=True)
    check("used up, with a key: the dictation goes on", (said, how) == ("from my own key", "used_up"), f"{said}; {how}")
    mt._rest_until.clear()
    mt._call_openai_compatible = lambda *a, **k: [{"start": 0.5, "end": 2.0, "text": "From my own key."}]
    os.environ["GROQ_API_KEY"] = "gsk_not_a_real_key"
    note = call(60, ("mic",), used_up=True)
    check("and so does the meeting", [s["text"] for s in note["segments"]] == ["From my own key."], note["error"] or "its words are there")
    os.environ["GROQ_API_KEY"] = ""
    mt._rest_until.clear()                                    # the few minutes before Plus is asked again


def journey(plan, do):
    from meetings import recorder
    from meetings.service import Service
    from meetings.store import Store, wait_until
    from src import account
    email = f"new-{plan}@example.com"
    print(f"\n{plan}")
    check("a code is asked for", account.start(email)["ok"])
    check("signed in with it", account.verify(email, do("code", email)["code"], "A Mac")["ok"])
    account.refresh_plan()
    seen = account.status()
    check("a new account is free", seen["plan"] == "free", seen["plan"])
    sale = {p["id"]: p["label"] for p in seen["billing"]["plans"]}
    check("the plan is on sale", plan in sale, sale.get(plan, "not there"))
    notes = {p["id"]: p.get("note", "") for p in seen["billing"]["plans"]}
    check("pay as you go is explained", "30-minute meeting" in notes["payg"] and "never more than" in notes["payg"], notes["payg"])
    refused = account.transcribe(b"x" * 100)
    check("Plus is refused before paying", not refused["ok"], refused.get("error"))
    pages = []
    webbrowser.open = lambda url, new=0: pages.append(url) or True
    bought = account.checkout(plan)
    check("the button opens Stripe's page", bought["ok"] and pages and pages[0].startswith("https://checkout.stripe.com/"),
          bought.get("error", ""))
    check("Stripe's news of the payment is taken", do("pay", email)["status"] == 200)
    check("the app looks again soon after", account.plan_due() or account.refresh_plan()["ok"])
    account.refresh_plan()
    seen = account.status()
    check("Plus is there", seen["plan"] == "plus", seen["plan"])
    check("the app knows it was bought here, and runs on it", account.bought_here())
    (Path(FOLDER) / "settings.json").write_text(json.dumps({account.PLUS_SETTING: True}), encoding="utf-8")   # app.py's part
    account.bought_done()
    check("once", not account.bought_here())

    def call(seconds, sides=("mic", "system"), used_up=False):
        before = do("seen", email)
        service = Service(store=Store())
        note = service.store.create_note(template_id="general")["id"]
        session = service.store.start_session(note)
        rec = service.recorder
        rec._finishing.add(note)
        with rec._pending_lock:
            rec._pending += 1
        rec._jobs.put(recorder._Job(note, session["n"], 0.0,
                                    audio={s: speech(seconds, 220 + 90 * i) for i, s in enumerate(sides)}))
        service.store.end_session(session["id"], note, float(seconds))
        service.store.update_note(note, status="processing")
        rec._jobs.put(("done", note))
        done = wait_until(lambda: service.store.get_note(note)["status"] == "ready", timeout=60)
        got, after = service.store.get_note(note, with_segments=True), do("seen", email)
        got["audio"] = service.has_audio(note)
        service.close()
        if used_up:
            return got
        check(f"a {seconds} s recording ({' and '.join(sides)}) has its words and its notes",
              done and got["segments"] and got["summary"] and not got["error"], got["error"] or got["title"])
        return {k: round(after[k] - before[k], 1) for k in after}

    both = call(300)
    check("both sides were written down", both["heard_s"] > 500, f"{both['heard_s']} s sent to the provider")
    check("a call is counted once", 295 <= both["counted_s"] <= 301, f"{both['counted_s']} s")
    one = call(60, ("mic",))
    check("one side is counted whole", 55 <= one["counted_s"] <= 61, f"{one['counted_s']} s")
    if plan == "payg":
        check("Stripe is told the same", abs(both["billed_s"] - both["counted_s"]) < 1 and abs(one["billed_s"] - one["counted_s"]) < 1,
              f"{both['billed_s']} s and {one['billed_s']} s")
    else:
        check("Stripe is told nothing of a plan with its hours in it", both["billed_s"] == one["billed_s"] == 0)
    account.refresh_plan()
    seen = account.status()
    if plan == "payg":
        so_far = ((seen["billing"] or {}).get("payg") or {}).get("so_far")
        check("the app says what it comes to", so_far == "£0.10", so_far)
    month_used_up(plan, email, do, account, call)
    check("the month turns and the bill is paid", do("bill", email)["status"] == 200)
    account.refresh_plan()
    seen = account.status()
    check("Plus carries on", seen["plan"] == "plus" and seen["billing"]["renews"] is True)
    call(60, ("mic",))
    if plan == "payg":
        so_far = ((seen["billing"] or {}).get("payg") or {}).get("so_far")
        check("the new month starts at nothing", so_far == "£0.00", so_far)
    pages.clear()
    managed = account.manage()
    check("Manage opens Stripe's page", managed["ok"] and pages[0].startswith("https://billing.stripe.com/"))
    check("cancelling is taken", do("stop", email)["status"] == 200)
    account.refresh_plan()
    seen = account.status()
    check("it runs to the end of the month", seen["plan"] == "plus" and seen["billing"]["renews"] is False)
    check("the end is taken", do("end", email)["status"] == 200)
    account.refresh_plan()
    seen = account.status()
    check("then the account is free, and Plus is on sale again", seen["plan"] == "free" and seen["billing"]["plans"])
    refused = account.transcribe(b"x" * 100)
    check("Plus is refused again", not refused["ok"], refused.get("error"))
    account.sign_out()


def main():
    folder = Path(sys.argv[1]).resolve()
    python = sys.argv[2] if len(sys.argv) > 2 else str(folder / ".venv/bin/python")
    server = subprocess.Popen([python, "scripts/money_server.py"], cwd=folder, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True, env={**os.environ, "PYTHONPATH": str(folder)})
    try:
        where = json.loads(server.stdout.readline())
        from src import account
        os.environ[account.SERVER_ENV] = where["app"]

        def do(what, email):
            r = httpx.post(where["control"], json={"do": what, "email": email}, timeout=60)
            r.raise_for_status()
            return r.json()
        for plan in ("payg", "monthly"):
            journey(plan, do)
    finally:
        with contextlib.suppress(OSError):
            server.stdin.close()
        server.wait(timeout=20)
        shutil.rmtree(FOLDER, ignore_errors=True)
    print(f"\n{len(failures)} wrong" + "".join(f"\n- {f}" for f in failures))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
