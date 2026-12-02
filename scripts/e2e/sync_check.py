"""Speaker names, corrected lines and deleted lines travel between two
computers through a local copy of the account service.

    python scripts/e2e/sync_check.py RUN_DIR SERVICE_URL [--speed 6]

SERVICE_URL is an account service started on this computer with dev sign-in
(natter-notes-hosted: NATTER_HOSTED_DEV_LOGIN=1 python -m natter hosted
--host 127.0.0.1 --port N, on a data folder of its own). Never the live one.
Two profiles (A and B), each a scripts/e2e/server.py with its own folders,
sign in to one made-up account and sync with "Sync now"."""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

import make_audio  # noqa: E402
from e2e_meeting_check import RESULTS, Server, check, free_port  # noqa: E402


def sign_in(service: str, run: Path, device: str) -> None:
    assert service.startswith("http://127.0.0.1:"), "only a service on this computer"
    req = urllib.request.Request(f"{service}/auth/dev", method="POST",
                                 data=json.dumps({"name": "e2e-check", "device_name": device}).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        ans = json.loads(r.read())
    (run / "data").mkdir(parents=True, exist_ok=True)
    path = run / "data" / "account.json"
    path.write_text(json.dumps({"server": service, "token": ans["token"], "user_id": ans["user"]["id"]}))
    path.chmod(0o600)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("run_dir")
    ap.add_argument("service")
    ap.add_argument("--speed", type=float, default=6.0)
    args = ap.parse_args()
    os.environ["WAFFLER_ACCOUNT_SERVER"] = args.service
    import shutil
    import tempfile
    cache = Path(tempfile.gettempdir()) / "waffler-e2e-audio"
    script = make_audio.build(cache)
    servers = {}
    try:
        for name in ("a", "b"):
            run = Path(args.run_dir) / name
            run.mkdir(parents=True, exist_ok=True)
            shutil.copytree(cache, run / "audio", dirs_exist_ok=True)
            sign_in(args.service, run, f"desk-{name}")
            servers[name] = Server(run, free_port())
            servers[name].start()
        a, b = servers["a"].client, servers["b"].client
        print("14 sync between two computers", flush=True)
        a.control("clock", speed=args.speed)
        nid = a.data("POST", "/record/start", {})["note"]["id"]
        time.sleep(150 / args.speed)
        a.data("POST", "/record/stop", {})
        note = a.wait_note(nid, lambda n: n["status"] != "processing", timeout=120)
        segs = note["segments"]
        them = next(s for s in note["speakers"] if not s["me"])
        a.data("POST", f"/notes/{nid}/speakers", {"speaker_id": them["id"], "name": "Priya Shah"})
        fix = next(s for s in segs if "nine days" in s["text"])
        a.data("PATCH", f"/notes/{nid}/segments/{fix['id']}", {"text": fix["text"].replace("nine days", "9 days")})
        gone = next(s for s in segs if "press release is already booked" in s["text"])
        a.data("POST", f"/notes/{nid}/segments/delete", {"ids": [gone["id"]]})
        ra = a.control("sync")
        check("A syncs", ra.get("ok"), json.dumps(ra)[:120])
        rb = b.control("sync")
        check("B syncs", rb.get("ok"), json.dumps(rb)[:120])
        nb = b.call("GET", f"/notes/{nid}")
        check("the meeting reaches B", nb["status"] == 200)
        if nb["status"] == 200:
            nb = nb["body"]
            texts = [s["text"] for s in nb["segments"]]
            check("B: corrected line has the new words", any("9 days" in t for t in texts)
                  and not any("nine days" in t for t in texts))
            check("B: deleted line is not there", gone["text"] not in texts)
            check("B: speaker name applies to that voice's lines",
                  any(s.get("who") == "Priya Shah" for s in nb["segments"]),
                  str({s.get("who") for s in nb["segments"]}))
            check("B: same number of lines as A", len(nb["segments"]) == len(a.data("GET", f"/notes/{nid}")["segments"]))
            # B changes something; it comes back to A.
            other = next(s for s in nb["segments"] if "Morning. That works" in s["text"])
            b.data("PATCH", f"/notes/{nid}/segments/{other['id']}", {"text": "Morning. That works for me, thanks."})
            gone2 = next(s for s in nb["segments"] if "help articles drafted already" in s["text"])
            b.data("POST", f"/notes/{nid}/segments/delete", {"ids": [gone2["id"]]})
            b.control("sync")
            a.control("sync")
            na = a.data("GET", f"/notes/{nid}")
            ta = [s["text"] for s in na["segments"]]
            check("A: B's correction arrived", "Morning. That works for me, thanks." in ta)
            check("A: B's deletion arrived", gone2["text"] not in ta)
            check("A: its own deletion did not come back", gone["text"] not in ta)
            check("A: no line twice", len(ta) == len(set(ta)))
            # Written down again on A: B gets the new transcript, not both.
            a.data("POST", f"/notes/{nid}/retranscribe", {})
            a.wait_note(nid, lambda n: n["status"] != "processing", timeout=120, every=0.5)
            a.control("sync")
            b.control("sync")
            nb2 = b.data("GET", f"/notes/{nid}")
            tb = [s["text"] for s in nb2["segments"]]
            na2 = a.data("GET", f"/notes/{nid}")
            check("after a re-transcribe on A, B has no line twice", len(tb) == len(set(tb)), f"{len(tb)} lines")
            check("after a re-transcribe, B matches A", sorted(tb) == sorted(s["text"] for s in na2["segments"]),
                  f"A {len(na2['segments'])}, B {len(tb)}")
            check("after a re-transcribe, deleted lines stay gone on B",
                  gone["text"] not in tb and gone2["text"] not in tb)
    except Exception as e:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        check("ran to the end", False, f"{type(e).__name__}: {e}")
    finally:
        for s in servers.values():
            s.stop()
    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)} passed, {len(failed)} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
