"""A team of two, through two real copies of Waffler's meetings engine and a
local copy of the account service.

    python scripts/e2e/team_check.py RUN_DIR SERVICE_URL SERVICE_LOG [--speed 6]

SERVICE_URL is an account service started on this computer with codes written
to its log (NATTER_EMAIL_DEV_LOG=1 python -m natter hosted --host 127.0.0.1
--port N, on a data folder of its own); SERVICE_LOG is that log. Never the
live one. Ana starts a team and invites Ben by his address; Ben signs in with
it, joins, and both work in it: a meeting moved in and out, one recorded
straight into it, one edited by the other, someone taken out."""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

import make_audio  # noqa: E402
from e2e_meeting_check import RESULTS, Server, check, free_port  # noqa: E402


class Person:
    """Someone signed in with an emailed code, as Waffler does it."""

    def __init__(self, service: str, log: Path, run: Path, name: str, email: str):
        assert service.startswith("http://127.0.0.1:"), "only a service on this computer"
        self.service, self.email, self.token = service, email, ""
        seen = len(log.read_text(errors="replace"))
        self.ask("POST", "/auth/email/start", {"email": email})
        code = ""
        for _ in range(50):
            found = re.search(re.escape(email) + r": (\w[\w -]*?) \(no email", log.read_text(errors="replace")[seen:])
            if found:
                code = found.group(1)
                break
            time.sleep(0.1)
        ans = self.ask("POST", "/auth/email/verify", {"email": email, "code": code, "device_name": f"desk-{name}"})
        self.token, self.id = ans["token"], ans["user"]["id"]
        (run / "data").mkdir(parents=True, exist_ok=True)
        path = run / "data" / "account.json"
        path.write_text(json.dumps({"server": service, "token": self.token, "user_id": self.id, "email": email}))
        path.chmod(0o600)

    def ask(self, method: str, path: str, body=None, ok: bool = True):
        req = urllib.request.Request(self.service + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Content-Type": "application/json",
                                              **({"Authorization": f"Bearer {self.token}"} if self.token else {})})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            if ok:
                raise RuntimeError(f"{method} {path}: {e.code} {e.read()[:200]!r}") from None
            return {"status": e.code, **json.loads(e.read() or b"{}")}


def record(c, speed: float, seconds: float) -> str:
    nid = c.data("POST", "/record/start", {})["note"]["id"]
    time.sleep(seconds / speed)
    c.data("POST", "/record/stop", {})
    c.wait_note(nid, lambda n: n["status"] != "processing", timeout=120, every=0.5)
    return nid


def titles(c, space: str) -> set[str]:
    got = c.data("GET", f"/notes?space={space}")
    return {n["id"] for n in (got["notes"] if isinstance(got, dict) else got)}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("run_dir")
    ap.add_argument("service")
    ap.add_argument("service_log")
    ap.add_argument("--speed", type=float, default=6.0)
    args = ap.parse_args()
    os.environ["WAFFLER_ACCOUNT_SERVER"] = args.service
    cache = Path(tempfile.gettempdir()) / "waffler-e2e-audio"
    make_audio.build(cache)
    log, servers, people = Path(args.service_log), {}, {}
    try:
        for name in ("ana", "ben"):
            run = Path(args.run_dir) / name
            run.mkdir(parents=True, exist_ok=True)
            shutil.copytree(cache, run / "audio", dirs_exist_ok=True)
            people[name] = Person(args.service, log, run, name, f"{name}@example.com")
            servers[name] = Server(run, free_port())
            servers[name].start()
        a, b = servers["ana"].client, servers["ben"].client
        ana, ben = people["ana"], people["ben"]
        a.control("clock", speed=args.speed)
        b.control("clock", speed=args.speed)

        print("15 a team of two", flush=True)
        private = record(a, args.speed, 40)                    # Ana's own: Ben must never see it
        shared = record(a, args.speed, 90)
        a.control("sync")
        team = a.control("team", do="create", name="Launch-team", your_name="Ana")["team"]
        a.control("team", do="invite", email=ben.email)
        invites = b.control("team", do="get")["invites"]
        check("Ben sees the invitation", [i["team_id"] for i in invites] == [team["id"]], str(invites)[:120])
        check("before he joins, Ben reads nothing of the team",
              ben.ask("GET", "/api/sync/changes?space=team", ok=False).get("status") in (403, 404, 405))
        joined = b.control("team", do="join", team_id=team["id"], your_name="Ben")["team"]
        check("both are in it", {m["name"] for m in joined["members"]} == {"Ana", "Ben"}, str(joined["members"])[:160])
        for c in (a, b):
            c.control("sync")

        moved = a.data("POST", f"/notes/{shared}/move-to-team", {})["id"]
        b.control("sync")
        check("Ana's list: the meeting is the team's now", moved in titles(a, "team") and shared not in titles(a, "mine"))
        check("Ben has the meeting Ana moved in", moved in titles(b, "team"), str(titles(b, "team")))
        nb = b.data("GET", f"/notes/{moved}")
        na = a.data("GET", f"/notes/{moved}")
        check("with all its words", len(nb["segments"]) == len(na["segments"]) > 3,
              f"Ana {len(na['segments'])}, Ben {len(nb['segments'])}")
        check("and its notes", bool(nb.get("summary")) and nb.get("summary") == na.get("summary"))
        check("and who added it", "Ana" in json.dumps(nb.get("added_by")) and nb.get("added_by_me") is False,
              str((nb.get("added_by"), nb.get("added_by_me"))))
        check("Ana's private meeting never reaches Ben", private not in titles(b, "team") | titles(b, "mine")
              and private in titles(a, "mine"))

        line = nb["segments"][1]
        b.data("PATCH", f"/notes/{moved}/segments/{line['id']}", {"text": "Ben put this line right."})
        b.control("sync")
        a.control("sync")
        check("Ben's correction reaches Ana",
              any(s["text"] == "Ben put this line right." for s in a.data("GET", f"/notes/{moved}")["segments"]))
        r = b.call("POST", f"/notes/{moved}/take-back", {})
        check("Ben can't take out what Ana added", r["status"] == 409, str(r["body"])[:120])

        b.control("team", do="set", new_recordings="team")
        straight = record(b, args.speed, 60)
        b.control("sync")
        a.control("sync")
        check("a meeting Ben records for the team reaches Ana", straight in titles(a, "team"))
        got = a.data("GET", f"/notes/{straight}") if straight in titles(a, "team") else {}
        check("as Ben's", "Ben" in json.dumps(got.get("added_by")) and got.get("added_by_me") is False,
              str(got.get("added_by")))

        back = a.data("POST", f"/notes/{moved}/take-back", {})["id"]
        b.control("sync")
        check("Ana takes hers back: it is only hers again", back in titles(a, "mine") and moved not in titles(b, "team")
              and back not in titles(b, "team") | titles(b, "mine"))
        check("with the words it had, Ben's correction too",
              any(s["text"] == "Ben put this line right." for s in a.data("GET", f"/notes/{back}")["segments"]))

        a.control("team", do="remove", user_id=ben.id)
        b.control("sync")
        check("taken out, Ben has none of the team's meetings", not titles(b, "team"), str(titles(b, "team")))
        check("and the service gives him none", ben.ask("GET", "/api/team")["team"] is None)
        check("what Ben recorded for the team stays with it", straight in titles(a, "team"))
        fresh = record(b, args.speed, 40)
        check("his next recording is his own", fresh in titles(b, "mine"))
        a.control("sync")
        check("and does not reach Ana", fresh not in titles(a, "team") | titles(a, "mine"))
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
