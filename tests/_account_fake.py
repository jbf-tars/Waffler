"""A stand-in for the account service, for the tests: no network.

It answers the routes src/account.py and the sync client use, in the shapes
the service's own reference gives (sign-in by emailed code, devices, the
Claude connector link, and sync with its opaque cursor, paging and push size
limit). `transport()` is an httpx transport: every request the client makes
arrives at `handle`, and is kept in `requests` for the tests to read.

It speaks two contracts. `FakeAccountServer()` is the service as deployed
today ("old"): a 6-digit code, no "digits" in the answer, and DELETE /account
needs nothing but the session. `FakeAccountServer(contract="new")` is the
hardened one: `"digits"` (8) from /auth/email/start, a fresh emailed code to
delete the account (POST /account/delete/start, then DELETE /account with
{"code"}), a count of wrong codes and of codes asked for per address, and
refusals named in "error".

Both also speak the Waffler Plus contract (the service's docs/HOSTED.md,
"Waffler Plus (server side)"): `GET /account` says the plan, and
`POST /api/dictate` takes a recording and answers its text, for an account
that `give_plus` was called for. `has_plan = False` is a service from before
Plus: `GET /account` says nothing of a plan.

And the two routes that do a meeting's work and keep nothing:
`POST /api/plus/transcribe` (one audio upload in, timed segments out; `hear`
decides what was said) and `POST /api/plus/write` (the app's own prompt in,
the model's text out; `write_reply` decides what is written). Each has a list
of refusals, one per coming request (`None`: that one goes through), so a
test can fail the second part of a meeting, or end the day's allowance
part-way.

Billing is opt-in, so that every other test meets a service from before it:
`has_billing = True` adds the `billing` object to `GET /account` (`selling`,
`sell_plans`, and `subscribe` / `cancel_subscription` decide what it says),
and `POST /account/billing/checkout` and `/account/billing/portal` answer the
payment provider's page for it (`checkout_url`, `portal_url`), or one of
`billing_refusals`.

Team spaces (the service's docs/TEAMS.md) are opt-in too: `has_teams = True`
answers /api/team and its routes, `space=team` on sync (the team's own rows,
with `added_by` on each note, and 404 `no_team` for someone in no team),
moves between the spaces (new ids, a tombstone left behind), and
`POST /api/live/{id}` (kept in `live_posts`) and `GET /api/live?space=team`
(`team_live`). Without it, every /api/team route is 404 "Not found." as on a
service from before teams.
"""
from __future__ import annotations

import json
import re
import secrets
from datetime import datetime, timezone

import httpx


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _when(text: str) -> datetime:
    return datetime.fromisoformat(str(text).replace("Z", "+00:00"))


class Seen:
    """One request as the service saw it."""

    def __init__(self, request: httpx.Request):
        self.method = request.method
        self.path = request.url.path
        self.query = dict(request.url.params)
        self.auth = request.headers.get("authorization", "")
        self.body = request.content or b""

    def __repr__(self):
        return f"<{self.method} {self.path} {len(self.body)}b>"


class FakeAccountServer:
    def __init__(self, page_rows: int = 200, max_push_bytes: int = 16 * 1024 * 1024,
                 contract: str = "old"):
        assert contract in ("old", "new")
        self.new = contract == "new"
        self.digits = 8 if self.new else 6       # how long a code is
        self.delete_codes: dict[str, str] = {}   # email -> the code "sent" to delete the account (new)
        self.wrong: dict[str, int] = {}          # email -> wrong codes so far this hour (new)
        self.wrong_limit = 5
        self.codes_asked: dict[str, int] = {}    # email -> codes asked for (new)
        self.codes_limit = 5
        self.codes_retry_after: int | None = 1500   # Retry-After when that limit is hit (None: not said)
        self.writing_cap = False                 # 402, the day's writing is used up (new)
        self.page_rows = page_rows
        self.max_push_bytes = max_push_bytes
        self.mailbox: dict[str, str] = {}        # email -> the code "sent"
        self.users: dict[str, str] = {}          # email -> user id
        self.user_created: dict[str, str] = {}   # user id -> when the account was made
        self.sessions: dict[str, dict] = {}      # token -> {"user", "email", "device"}
        self.connectors: dict[str, dict] = {}    # user id -> {"token", "created_at"}
        self.rows: dict[str, dict] = {}          # user id -> {(kind, id): (seq, row)}
        self.seq: dict[str, int] = {}
        self.requests: list[Seen] = []
        self.offline = False                     # every request fails to connect
        self.too_many = False                    # 429 on the sign-in routes
        self.sync_too_many = False               # 429 on sync
        self.over_allowance = False              # 402 on a push
        self.disabled: set[str] = set()          # emails of disabled accounts
        self.signups_closed = False              # 403 signups_closed for an address with no account
        self.email_off: int | None = None        # 503 on start; the number is Retry-After (0: none sent)
        self.server_full = False                 # 507 server_full on a push
        self.model_calls_cap = False             # 402 model_calls_cap on a signed request
        self.deleted: list[str] = []             # emails of accounts that were deleted
        self.fail_pushes_after: int | None = None   # connection lost after this many pushes
        self.pushes = 0                          # pushes accepted
        self.accepted_sizes: list[int] = []      # ... and how large each was
        self.too_large = 0                       # pushes refused for their size
        self.hold = None                         # a threading.Event: sync waits on it
        # Waffler Plus
        self.month_usage: dict = {}              # GET /account "usage" (this month's use)
        self.month_limits: dict = {}             # ... and the Plus part of its "limits"
        self.has_plan = True                     # False: GET /account has no "plan" (an older service)
        self.plans: dict[str, str | None] = {}   # email -> when Plus ends (None: no end); absent: free
        self.heard = {"raw": "um so zebra quartz alpha you know", "text": "Zebra quartz, alpha."}
        self.dictate_refusal = None              # (status, detail, code, headers) for the next dictations
        self.clean_trouble = ""                  # "model_calls_cap" | "model_chars_cap" | "clean_failed"
        self.dictations: list[dict] = []         # each dictation's form, as the service read it
        # ... a whole recording (POST /api/plus/transcribe) and the app's own prompt (POST /api/plus/write)
        self.transcriptions: list[dict] = []     # each upload's form, with "seconds" (the audio's length)
        self.transcribe_refusals: list = []      # per coming request: (status, detail, code, headers) or None
        self.hear = lambda seconds, n: [{"start_s": 0.5, "end_s": 2.0, "text": f"Recording {n} said this."}]
        self.writes: list[dict] = []             # each request's JSON body
        self.write_refusals: list = []           # per coming request, as above
        self.write_reply = lambda body: "TITLE: Kitchen plans\n\n### Decisions\n- The cabinets arrive on the 14th."
        # Billing: what is on sale, and a subscription that can be managed
        self.has_billing = False                 # False: GET /account has no "billing" (an older service)
        self.selling = False                     # the owner's switch
        self.sell_plans = [{"id": "monthly", "label": "£2.99 a month"}, {"id": "yearly", "label": "£29.99 a year"}]
        self.subscriptions: dict[str, bool] = {}   # email -> True: renews by itself; False: cancelled, runs to its end
        self.checkout_url = "https://checkout.stripe.com/c/pay/cs_test_a1b2c3#fidkdWxOYHwnPyd1blpxYHZxWjA0"
        self.portal_url = "https://billing.stripe.com/p/session/test_YWNjdF8xT"
        self.billing_refusals: list = []         # per coming checkout or portal request: (status, detail, code, headers) or None
        self.checkouts: list[dict] = []          # each checkout's JSON body
        self.portals = 0                         # billing portals opened
        # The Vocabulary (GET and PUT /api/vocab): per account, a revision and
        # entries by word in any capitals, newest updated_at wins, a deleted
        # entry is a tombstone that wins by time too. `vocab_status`: answer
        # every vocab call with this status instead (404 or 501: a service
        # without it yet).
        self.vocab: dict[str, dict] = {}         # user id -> {"rev", "entries": {key: entry}}
        self.vocab_status: int | None = None
        self.vocab_puts: list[dict] = []         # each PUT's body
        # Team spaces
        self.has_teams = False
        self.teams: dict[str, dict] = {}         # team id -> {"id", "name", "owner", "created_at"}
        self.members: dict[str, dict] = {}       # user id -> {"team_id", "role", "name", "new_recordings", "joined_at", "email"}
        self.invites: dict[tuple, dict] = {}     # (team id, email) -> {"invited_by", "created_at"}
        self.emails_invites: bool | None = None  # what an invitation's answer says of its email (None: nothing)
        self.added: dict[str, dict] = {}         # team id -> {note id: {"id", "name"}}
        self.live_posts: list[dict] = []         # POST /api/live/{id}: {"user", "id", "body", "query"}
        self.team_live: list[dict] = []          # what GET /api/live?space=team lists

    def give_plus(self, email: str, until: str | None = None) -> None:
        """What the owner does by hand: this account has Plus (until `until`)."""
        self.plans[email] = until

    def end_plus(self, email: str) -> None:
        self.plans.pop(email, None)

    def subscribe(self, email: str, until: str, renews: bool = True) -> None:
        """What the payment provider's word to the service does: this account
        has paid, so it has Plus until `until` (which a renewing one is read
        again for) and a subscription to manage."""
        self.plans[email] = until
        self.subscriptions[email] = renews

    def cancel_subscription(self, email: str) -> None:
        """Cancelled in the billing portal: it runs to its end and no further."""
        self.subscriptions[email] = False

    def _billing(self, email: str) -> dict:
        renews = self.subscriptions.get(email)
        owner = email in self.plans and renews is None
        return {"selling": self.selling, "plans": list(self.sell_plans) if self.selling else [],
                "manage": renews is not None, "renews": renews,
                "sources": ["stripe"] if renews is not None else ["owner"] if owner else []}

    def _plan(self, email: str) -> dict:
        if email not in self.plans:
            return {"plan": "free", "plus_until": None}
        until = self.plans[email]
        if until and datetime.fromisoformat(until) <= datetime.now(timezone.utc):
            return {"plan": "free", "plus_until": None}
        return {"plan": "plus", "plus_until": until}

    @staticmethod
    def _form(request: httpx.Request) -> dict:
        """A multipart form: {"name": text, "file": {"filename", "type", "bytes"}}."""
        from email.parser import BytesParser
        from email.policy import HTTP
        head = b"Content-Type: " + request.headers.get("content-type", "").encode() + b"\r\n\r\n"
        out = {}
        for part in BytesParser(policy=HTTP).parsebytes(head + request.content).iter_parts():
            name = part.get_param("name", header="content-disposition")
            data = part.get_payload(decode=True) or b""
            if part.get_filename():
                out[name] = {"filename": part.get_filename(), "type": part.get_content_type(), "bytes": data}
            else:
                out[name] = data.decode("utf-8")
        return out

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    # ── helpers ─────────────────────────────────────────────────────────────
    @staticmethod
    def _json(status: int, body: dict, headers: dict | None = None) -> httpx.Response:
        return httpx.Response(status, json=body, headers=headers or {})

    def _refuse(self, status: int, detail: str, code: str = "", headers=None) -> httpx.Response:
        body = {"detail": detail}
        if code:
            body["code"] = code
        return self._json(status, body, headers)

    def _who(self, request: httpx.Request):
        token = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
        return token, self.sessions.get(token)

    def _device_view(self, device: dict, current: bool) -> dict:
        return {**device, "signed_in_with": "email", "current": current}

    def devices_of(self, user: str) -> list[dict]:
        return [s["device"] for s in self.sessions.values() if s["user"] == user]

    def tokens_of(self, email: str) -> list[str]:
        return [t for t, s in self.sessions.items() if s["email"] == email]

    def notes_of(self, email: str) -> dict:
        user = self.users.get(email, "")
        return {key[1]: row for key, (_, row) in self.rows.get(user, {}).items() if key[0] == "notes"}

    def _code(self) -> str:
        return f"{secrets.randbelow(10 ** self.digits):0{self.digits}d}"

    def _may_ask(self, email: str) -> bool:
        self.codes_asked[email] = self.codes_asked.get(email, 0) + 1
        return self.codes_asked[email] <= self.codes_limit

    def _too_many_codes(self) -> httpx.Response:
        headers = {"Retry-After": str(self.codes_retry_after)} if self.codes_retry_after else None
        return self._json(429, {"error": "too_many_codes"}, headers)

    def _too_many_wrong(self) -> httpx.Response:
        return self._json(429, {"error": "too_many_wrong_codes"})

    def calls(self, method: str, path: str) -> list[Seen]:
        return [r for r in self.requests if r.method == method and r.path == path]

    # ── team spaces ─────────────────────────────────────────────────────────
    def team_of(self, user: str) -> dict | None:
        m = self.members.get(user)
        return self.teams.get(m["team_id"]) if m else None

    def team_key(self, team_id: str) -> str:
        """The team's rows live beside the users', under this key."""
        return "team:" + team_id

    def team_notes(self, team_id: str) -> dict:
        return {key[1]: row for key, (_, row) in self.rows.get(self.team_key(team_id), {}).items()
                if key[0] == "notes"}

    def make_team(self, email: str, name: str, your_name: str = "") -> str:
        """What POST /api/team does, for a test to set up directly."""
        user = self.users[email]
        tid = secrets.token_hex(16)
        self.teams[tid] = {"id": tid, "name": name, "owner": user, "created_at": _now()}
        self.members[user] = {"team_id": tid, "role": "owner", "name": your_name or email.split("@")[0],
                              "new_recordings": "me", "joined_at": _now(), "email": email}
        return tid

    def add_member(self, team_id: str, email: str, your_name: str = "") -> None:
        user = self.users[email]
        self.members[user] = {"team_id": team_id, "role": "member", "name": your_name or email.split("@")[0],
                              "new_recordings": "me", "joined_at": _now(), "email": email}
        self.invites.pop((team_id, email), None)

    def _team_view(self, user: str, email: str) -> dict:
        team = self.team_of(user)
        invites = [{"team_id": tid, "team_name": self.teams[tid]["name"],
                    "invited_by": next((m["name"] for u, m in self.members.items()
                                        if u == v["invited_by"]), ""), "invited_at": v["created_at"]}
                   for (tid, e), v in self.invites.items() if e == email and tid in self.teams]
        if team is None:
            return {"team": None, "invites": invites}
        me = self.members[user]
        members = [{"user_id": u, "name": m["name"], "email": m["email"], "role": m["role"],
                    "joined_at": m["joined_at"], "you": u == user}
                   for u, m in self.members.items() if m["team_id"] == team["id"]]
        invited = [{"email": e, "invited_at": v["created_at"]} for (tid, e), v in self.invites.items()
                   if tid == team["id"]]
        return {"team": {"id": team["id"], "name": team["name"], "role": me["role"],
                         "created_at": team["created_at"],
                         "you": {"user_id": user, "name": me["name"], "new_recordings": me["new_recordings"]},
                         "members": members, "invited": invited, "max_members": 10},
                "invites": invites}

    def _no_team(self) -> httpx.Response:
        return self._json(404, {"code": "no_team", "detail": "You are not in a team."})

    def _sync_owner(self, user: str, request: httpx.Request):
        """Whose rows a sync request is for: (key, team or None), or a refusal."""
        space = request.url.params.get("space", "")
        if space in ("", "own", "mine", "me"):
            return user, None
        if space != "team":
            return self._refuse(400, "space must be own or team."), None
        team = self.team_of(user) if self.has_teams else None
        if team is None:
            return self._no_team(), None
        return self.team_key(team["id"]), team

    def _live_elsewhere(self, user: str, team: dict | None, ids) -> list:
        """Notes live in the person's other space (a meeting is in one space only)."""
        mine_team = self.team_of(user) if self.has_teams else None
        if mine_team is None:
            return []
        other = self.rows.get(user if team is not None else self.team_key(mine_team["id"]), {})
        return sorted(i for i in ids if ("notes", i) in other and not other[("notes", i)][1].get("deleted"))

    def _move(self, user: str, note_id: str, into_team: bool) -> httpx.Response:
        team = self.team_of(user)
        if team is None:
            return self._no_team()
        src, dst = (user, self.team_key(team["id"])) if into_team else (self.team_key(team["id"]), user)
        have = self.rows.get(src, {}).get(("notes", note_id))
        if have is None or have[1].get("deleted"):
            return self._refuse(404, "That meeting isn't there.")
        if not into_team:
            by = self.added.get(team["id"], {}).get(note_id) or {}
            if by.get("id") != user:
                return self._json(409, {"code": "not_added_by_you",
                                        "detail": "Only the person who added a meeting can take it back out."})
        if have[1].get("status") in ("recording", "processing"):
            return self._json(409, {"code": "busy", "detail": "Wait until it is ready."})
        new = secrets.token_hex(16)
        row = json.loads(json.dumps(have[1]))
        row["id"] = new
        moment = datetime.now(timezone.utc).isoformat(timespec="milliseconds")   # as the service stamps a move
        row["updated_at"] = moment
        row["sessions"] = [{**x, "id": secrets.token_hex(16), "note_id": new} for x in row.get("sessions", [])]
        row["segments"] = [{**x, "id": secrets.token_hex(16), "note_id": new} for x in row.get("segments", [])]
        row["folder_id"] = None
        row.pop("added_by", None)
        self._put(dst, "notes", row)
        gone = {"id": note_id, "title": "", "title_locked": 0, "my_notes": "", "summary": "",
                "template_id": "general", "folder_id": None, "status": "ready", "error": "", "duration_s": 0,
                "created_at": have[1]["created_at"], "updated_at": moment, "deleted": 1,
                "sessions": [], "segments": []}
        self._put(src, "notes", gone)
        if into_team:
            self.added.setdefault(team["id"], {})[new] = {"id": user, "name": self.members[user]["name"]}
        return self._json(200, {"id": new, "from": note_id, "space": "team" if into_team else "own"})

    def _put(self, key: str, kind: str, row: dict) -> None:
        self.seq[key] = self.seq.get(key, 0) + 1
        self.rows.setdefault(key, {})[(kind, row["id"])] = (self.seq[key], row)

    def _teams_route(self, method: str, path: str, body: dict, user: str, email: str, request):
        """The /api/team routes, or None for a path that is not one."""
        team = self.team_of(user)
        view = lambda: self._json(200, self._team_view(user, email))   # noqa: E731
        if path == "/api/team":
            if method == "GET":
                return view()
            if method == "POST":
                if team is not None:
                    return self._json(409, {"code": "already_in_team", "detail": "You are in a team already."})
                name = " ".join(str(body.get("name") or "").split())
                if not name:
                    return self._json(400, {"code": "bad_name", "detail": "Give the team a name."})
                self.make_team(email, name, str(body.get("your_name") or ""))
                return view()
            if team is None:
                return self._no_team()
            if self.members[user]["role"] != "owner":
                return self._json(409, {"code": "owner_only", "detail": "Only the team's owner can do that."})
            if method == "PATCH":
                team["name"] = " ".join(str(body.get("name") or "").split()) or team["name"]
                return view()
            if method == "DELETE":
                if body.get("confirm") != "DELETE":
                    return self._json(409, {"code": "confirm_required", "meetings": len(self.team_notes(team["id"])),
                                            "members": 1, "detail": "This deletes the team for everyone."})
                for u in [u for u, m in self.members.items() if m["team_id"] == team["id"]]:
                    del self.members[u]
                del self.teams[team["id"]]
                return self._json(200, {"deleted": True})
        if path == "/api/team/invites":
            if team is None:
                return self._no_team()
            if self.members[user]["role"] != "owner":
                return self._json(409, {"code": "owner_only", "detail": "Only the team's owner can invite."})
            if method == "POST":
                address = str(body.get("email") or "").strip().lower()
                if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", address):
                    return self._json(400, {"code": "bad_email", "detail": "That is not an email address."})
                self.invites[(team["id"], address)] = {"invited_by": user, "created_at": _now()}
                if self.emails_invites is None:          # a service from before invitation emails
                    return view()
                return self._json(200, {**json.loads(view().content), "emailed": self.emails_invites})
            if method == "DELETE":
                if self.invites.pop((team["id"], request.url.params.get("email", "")), None) is None:
                    return self._refuse(404, "No invitation is waiting for that address.")
                return view()
        if path == "/api/team/join" and method == "POST":
            tid = str(body.get("team_id") or "")
            if (tid, email) not in self.invites:
                return self._json(404, {"code": "no_invite", "detail": "That invitation isn't there any more."})
            if team is not None:
                return self._json(409, {"code": "already_in_team", "detail": "You are in a team already."})
            self.add_member(tid, email, str(body.get("your_name") or ""))
            return view()
        if path == "/api/team/decline" and method == "POST":
            self.invites.pop((str(body.get("team_id") or ""), email), None)
            return self._json(200, {"ok": True})
        if path == "/api/team/me" and method == "PUT":
            if team is None:
                return self._no_team()
            if "new_recordings" in body:
                if body["new_recordings"] not in ("me", "team"):
                    return self._json(400, {"code": "bad_value", "detail": "new_recordings is me or team."})
                self.members[user]["new_recordings"] = body["new_recordings"]
            if "name" in body:
                self.members[user]["name"] = str(body["name"])
            return view()
        m = re.fullmatch(r"/api/team/members/([0-9a-f]+)", path)
        if m and method == "DELETE":
            if team is None:
                return self._no_team()
            if self.members[user]["role"] != "owner":
                return self._json(409, {"code": "owner_only", "detail": "Only the team's owner can remove someone."})
            if m.group(1) not in self.members or self.members[m.group(1)]["team_id"] != team["id"]:
                return self._json(404, {"code": "not_member", "detail": "They aren't in the team."})
            del self.members[m.group(1)]
            return view()
        if path == "/api/team/leave" and method == "POST":
            if team is None:
                return self._no_team()
            if sum(1 for x in self.members.values() if x["team_id"] == team["id"]) == 1:
                return self._json(409, {"code": "last_member", "detail": "You are the only one in the team: delete it instead."})
            del self.members[user]
            return self._json(200, {"left": True})
        m = re.fullmatch(r"/api/team/meetings/([A-Za-z0-9_-]+)/(add|take-back)", path)
        if m and method == "POST":
            return self._move(user, m.group(1), m.group(2) == "add")
        return None

    # ── the routes ──────────────────────────────────────────────────────────
    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(Seen(request))
        if self.offline:
            raise httpx.ConnectError("no route to host", request=request)
        method, path = request.method, request.url.path
        body = {}
        if request.content and method in ("POST", "PUT", "PATCH", "DELETE") \
                and not request.headers.get("content-type", "").startswith("multipart/"):
            body = json.loads(request.content)

        if path == "/auth/email/start" and method == "POST":
            if self.too_many:
                return self._refuse(429, "Too many codes were asked for.", headers={"Retry-After": "600"})
            email = str(body.get("email", "")).strip().lower()
            if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
                return self._refuse(400, "That is not an email address.")
            if self.email_off is not None:
                return self._refuse(503, "The server has sent as many sign-in emails as it may for now. "
                                         "Try again later.",
                                    headers={"Retry-After": str(self.email_off)} if self.email_off else None)
            if self.new and not self._may_ask(email):
                return self._too_many_codes()
            self.mailbox[email] = self._code()
            return self._json(200, {"ok": True, "expires_in": 600,
                                    **({"digits": self.digits} if self.new else {})})

        if path == "/auth/email/verify" and method == "POST":
            if self.too_many:
                return self._refuse(429, "Too many sign-in requests.", headers={"Retry-After": "60"})
            email = str(body.get("email", "")).strip().lower()
            code = re.sub(r"[\s-]", "", str(body.get("code", "")))
            if email in self.disabled:
                return self._refuse(403, "This account is disabled.", "account_disabled")
            if self.new and self.wrong.get(email, 0) >= self.wrong_limit:
                return self._too_many_wrong()
            if not code or self.mailbox.get(email) != code:
                self.wrong[email] = self.wrong.get(email, 0) + 1
                return self._refuse(401, "That code is wrong or has expired.")
            del self.mailbox[email]                          # a code works once
            if email not in self.users and self.signups_closed:
                why = {} if self.signups_closed is True else {"reason": self.signups_closed}
                return self._json(403, {"detail": "This server is not taking new accounts at the moment.",
                                        "code": "signups_closed", **why})
            user = self.users.setdefault(email, secrets.token_hex(16))
            made = self.user_created.setdefault(user, _now())
            token = "natter_" + secrets.token_urlsafe(32)
            device = {"id": secrets.token_hex(8), "name": str(body.get("device_name") or "A device")[:80],
                      "created_at": _now(), "last_used_at": _now()}
            self.sessions[token] = {"user": user, "email": email, "device": device}
            return self._json(200, {"token": token,
                                    "user": {"id": user, "email": email, "created_at": made},
                                    "device": self._device_view(device, True)})

        token, session = self._who(request)
        if session is None:
            return self._refuse(401, "Sign in again.")
        if session["email"] in self.disabled:
            return self._refuse(403, "This account is disabled.", "account_disabled")
        user = session["user"]

        if path == "/account" and method == "GET":           # free for every account
            return self._json(200, {
                **(self._plan(session["email"]) if self.has_plan else {}),
                "user": {"id": user, "email": session["email"], "created_at": self.user_created.get(user)},
                "usage": dict(self.month_usage), "devices": [self._device_view(s["device"], s is session)
                                         for s in self.sessions.values() if s["user"] == user],
                "connector": {"exists": user in self.connectors},
                "limits": {"max_upload_mb": 200, "max_dictate_seconds": 300.0, **self.month_limits},
                **({"billing": self._billing(session["email"])} if self.has_billing else {})})

        if path in ("/account/billing/checkout", "/account/billing/portal") and method == "POST":
            refusal = self.billing_refusals.pop(0) if self.billing_refusals else None
            if refusal:
                return self._refuse(*refusal)
            if path.endswith("checkout"):
                if not self.selling:
                    return self._refuse(403, "Waffler Plus isn't on sale at the moment.", "selling_off")
                if self._plan(session["email"])["plan"] == "plus":
                    return self._refuse(409, "This account already has Waffler Plus.", "already_plus")
                if body.get("plan") not in [p["id"] for p in self.sell_plans]:
                    return self._refuse(400, "Choose one of the plans on offer.", "bad_plan")
                self.checkouts.append(body)
                return self._json(200, {"url": self.checkout_url}, {"Cache-Control": "no-store"})
            if session["email"] not in self.subscriptions:
                return self._refuse(404, "This account has no subscription to manage.", "no_subscription")
            self.portals += 1
            return self._json(200, {"url": self.portal_url}, {"Cache-Control": "no-store"})

        if path == "/api/dictate" and method == "POST":
            if self._plan(session["email"])["plan"] != "plus":   # before any of the body is read
                return self._refuse(402, "This needs Waffler Plus.", "plus_required")
            if self.dictate_refusal:
                return self._refuse(*self.dictate_refusal)
            form = self._form(request)
            if not isinstance(form.get("file"), dict):
                return self._refuse(400, "Send the recording as a file.")
            self.dictations.append(form)
            clean = str(form.get("clean", "true")).strip().lower() not in ("false", "0", "no", "off")
            raw, text = self.heard["raw"], self.heard["text"]
            answer = {"text": text if clean else raw, "raw": raw, "seconds": 3.0, "cleaned": clean}
            if self.heard.get("segments") is not None:       # a server from 26 Nov 2026 on
                answer["segments"] = self.heard["segments"]
            if clean and self.clean_trouble:
                answer.update(text=raw, cleaned=False, code=self.clean_trouble,
                              detail="Today's AI allowance is used. There is more after midnight UTC."
                              if "cap" in self.clean_trouble else "The text could not be tidied just now.")
            return self._json(200, answer, {"Cache-Control": "no-store"})

        if path in ("/api/plus/transcribe", "/api/plus/write") and method == "POST":
            if self._plan(session["email"])["plan"] != "plus":   # before any of the body is read
                return self._refuse(402, "This needs Waffler Plus.", "plus_required")
            refusals = self.transcribe_refusals if path.endswith("transcribe") else self.write_refusals
            refusal = refusals.pop(0) if refusals else None
            if refusal:
                return self._refuse(*refusal)
            if path.endswith("write"):
                msgs = body.get("messages")
                if not (isinstance(msgs, list) and 1 <= len(msgs) <= 40 and all(
                        isinstance(m, dict) and m.get("role") in ("user", "assistant")
                        and isinstance(m.get("content"), str) and m["content"] for m in msgs)
                        and msgs[0]["role"] == msgs[-1]["role"] == "user"
                        and isinstance(body.get("system", ""), str)):
                    return self._refuse(400, "messages must be 1 to 40 messages, the first and last the user's.")
                self.writes.append(body)
                return self._json(200, {"text": self.write_reply(body)}, {"Cache-Control": "no-store"})
            form = self._form(request)
            if not isinstance(form.get("file"), dict):
                return self._refuse(400, "Send the recording as a file.")
            import io
            import soundfile as sf
            try:
                info = sf.info(io.BytesIO(form["file"]["bytes"]))
            except Exception:
                return self._refuse(400, "That file is not audio.")
            form["seconds"] = info.frames / info.samplerate
            self.transcriptions.append(form)
            return self._json(200, {"segments": self.hear(form["seconds"], len(self.transcriptions)),
                                    "seconds": form["seconds"], "language": form.get("language", "")},
                              {"Cache-Control": "no-store"})

        if self.model_calls_cap:
            return self._refuse(402, "Today's questions and rewrites are used up. The count starts again "
                                     "tomorrow (midnight UTC).", "model_calls_cap")

        if path == "/auth/logout" and method == "POST":
            del self.sessions[token]
            return self._json(200, {"ok": True})

        if self.writing_cap:
            return self._json(402, {"error": "writing_cap", "detail": "Today's writing is used up."})

        if path == "/account/delete/start" and method == "POST" and self.new:
            email = session["email"]
            if not self._may_ask(email):
                return self._too_many_codes()
            self.delete_codes[email] = self._code()
            return self._json(200, {"ok": True, "digits": self.digits, "expires_in": 600})

        if path == "/account" and method == "DELETE":        # every device, the link, the notes, the address
            if self.new:
                email = session["email"]
                code = re.sub(r"[\s-]", "", str(body.get("code") or ""))
                if not code:
                    return self._json(403, {"error": "code_required"})
                if self.wrong.get(email, 0) >= self.wrong_limit:
                    return self._too_many_wrong()
                if self.delete_codes.get(email) != code:
                    self.wrong[email] = self.wrong.get(email, 0) + 1
                    return self._json(403, {"error": "wrong_code"})
                del self.delete_codes[email]
            for t, s in list(self.sessions.items()):
                if s["user"] == user:
                    del self.sessions[t]
            self.connectors.pop(user, None)
            self.rows.pop(user, None)
            self.users.pop(session["email"], None)
            self.user_created.pop(user, None)
            self.deleted.append(session["email"])
            return self._json(200, {"deleted": True})

        if path == "/account/devices" and method == "GET":
            return self._json(200, {"devices": [
                self._device_view(s["device"], s is session)
                for s in self.sessions.values() if s["user"] == user]})

        m = re.fullmatch(r"/account/devices/([^/]+)", path)
        if m and method == "DELETE":
            for t, s in list(self.sessions.items()):
                if s["user"] == user and s["device"]["id"] == m.group(1):
                    del self.sessions[t]
                    return self._json(200, {"ok": True})
            return self._refuse(404, "No such device.")

        if path == "/account/connector":
            have = self.connectors.get(user)
            if method == "GET":
                return self._json(200, {"exists": bool(have), "created_at": have and have["created_at"],
                                        "last_used_at": None})
            if method == "POST":
                ctoken = "natterc_" + secrets.token_urlsafe(32)
                self.connectors[user] = {"token": ctoken, "created_at": _now()}
                base = f"{request.url.scheme}://{request.url.netloc.decode()}"
                return self._json(200, {"exists": True, "created_at": _now(), "last_used_at": None,
                                        "token": ctoken, "path": f"/connect/{ctoken}/mcp",
                                        "url": f"{base}/connect/{ctoken}/mcp"})
            if method == "DELETE":
                self.connectors.pop(user, None)
                return self._json(200, {"exists": False, "created_at": None, "last_used_at": None})

        if path.startswith("/api/team"):
            if not self.has_teams:
                return self._refuse(404, "Not Found")
            answer = self._teams_route(method, path, body, user, session["email"], request)
            if answer is not None:
                return answer

        if path.startswith("/api/live") and self.has_teams:
            m = re.fullmatch(r"/api/live/([0-9a-f]{32})", path)
            if m and method == "POST":
                if body.get("space") == "team" and self.team_of(user) is None:
                    return self._no_team()
                self.live_posts.append({"user": user, "id": m.group(1), "body": body})
                return self._json(200, {"ok": True, "words": True, "lines": len(body.get("lines") or []),
                                        **({"space": "team"} if body.get("space") == "team" else {})})
            if path == "/api/live" and method == "GET":
                if request.url.params.get("space") == "team":
                    if self.team_of(user) is None:
                        return self._no_team()
                    return self._json(200, {"meetings": [dict(x, mine=(x.get("by") or {}).get("id") == user)
                                                         for x in self.team_live], "space": "team"})
                return self._json(200, {"meetings": []})

        if path == "/api/sync/changes" and method == "GET":
            if self.hold is not None:
                self.hold.wait(10)
            if self.sync_too_many:
                return self._refuse(429, "Too many requests.", headers={"Retry-After": "30"})
            owner, team = self._sync_owner(user, request) if self.has_teams else (user, None)
            if isinstance(owner, httpx.Response):
                return owner
            out = self._changes(owner, request.url.params.get("since", ""))
            if team is not None:
                names = {u: m["name"] for u, m in self.members.items()}
                for n in out["notes"]:
                    by = self.added.get(team["id"], {}).get(n["id"])
                    n["added_by"] = {"id": by["id"], "name": names.get(by["id"], by["name"])} if by else None
                out["space"], out["team_id"] = "team", team["id"]
            return self._json(200, out)

        if path == "/api/sync/push" and method == "POST":
            if self.sync_too_many:
                return self._refuse(429, "Too many requests.", headers={"Retry-After": "30"})
            if self.fail_pushes_after is not None and self.pushes >= self.fail_pushes_after:
                raise httpx.ReadError("connection lost", request=request)
            if len(request.content) > self.max_push_bytes:
                self.too_large += 1
                return self._refuse(413, "That is too much for one sync. Send fewer notes at a time.")
            if self.server_full:
                return self._refuse(507, "The server is full at the moment. Try again later.", "server_full",
                                    headers={"Retry-After": "3600"})
            if self.over_allowance:
                return self._refuse(402, "Your account's storage is full. Delete some notes to make room.",
                                    "storage_cap")
            owner, team = self._sync_owner(user, request) if self.has_teams else (user, None)
            if isinstance(owner, httpx.Response):
                return owner
            self.pushes += 1
            self.accepted_sizes.append(len(request.content))
            skipped = self._live_elsewhere(user, team, [n["id"] for n in body.get("notes", []) if not n.get("deleted")])
            if skipped:
                body = {**body, "notes": [n for n in body.get("notes", []) if n["id"] not in skipped]}
            if team is not None:
                held = {k[1] for k in self.rows.get(owner, {}) if k[0] == "notes"}
                for n in body.get("notes", []):
                    if n["id"] not in held:
                        self.added.setdefault(team["id"], {})[n["id"]] = {"id": user, "name": self.members[user]["name"]}
            done = {"applied": self._merge(owner, body)}
            if team is not None:
                done["space"] = "team"
            if skipped:
                done["skipped"] = skipped
            return self._json(200, done)

        if path == "/api/vocab" and method in ("GET", "PUT"):
            if self.vocab_status is not None:
                return self._refuse(self.vocab_status, "Not here yet.")
            doc = self.vocab.setdefault(user, {"rev": 0, "entries": {}})
            if method == "PUT":
                self.vocab_puts.append(body)
                changed = False
                for e in body.get("entries") or []:
                    key = " ".join(str(e.get("word", "")).split()).casefold()
                    if not key:
                        continue
                    have = doc["entries"].get(key)
                    if have is None or _when(e["updated_at"]) > _when(have["updated_at"]):
                        doc["entries"][key] = {"word": e["word"], "sounds_like": list(e.get("sounds_like") or []),
                                               "starred": bool(e.get("starred")),
                                               "updated_at": e["updated_at"], "deleted": bool(e.get("deleted"))}
                        changed = True
                if changed:
                    doc["rev"] += 1
            return self._json(200, {"rev": doc["rev"], "entries": [dict(v) for v in doc["entries"].values()]})

        return self._refuse(404, "Not found.")

    def vocab_words(self, email: str) -> list[str]:
        """The account's live Vocabulary words, as the service holds them."""
        doc = self.vocab.get(self.users.get(email, ""), {"entries": {}})
        return sorted(e["word"] for e in doc["entries"].values() if not e["deleted"])

    # ── sync: a sequence per user, an opaque cursor, pages ──────────────────
    def _changes(self, user: str, since: str) -> dict:
        tag = user[:8]
        after = 0
        m = re.fullmatch(rf"{tag}-(\d+)", since or "")
        if m:
            after = int(m.group(1))                          # any other cursor: from the beginning
        rows = sorted(((seq, key, row) for key, (seq, row) in self.rows.get(user, {}).items()
                       if seq > after), key=lambda r: r[0])
        page, rest = rows[:self.page_rows], rows[self.page_rows:]
        out = {"notes": [], "folders": [], "templates": []}
        for _, key, row in page:
            out[key[0]].append(row)
        out["now"] = f"{tag}-{page[-1][0] if page else after}"
        out["more"] = bool(rest)
        return out

    def _merge(self, user: str, changes: dict) -> int:
        rows = self.rows.setdefault(user, {})
        applied = 0
        for kind in ("notes", "folders", "templates"):
            for row in changes.get(kind, []):
                key = (kind, row["id"])
                have = rows.get(key)
                merged = dict(row)
                if have is not None:
                    old = have[1]
                    if kind == "notes":                      # segments from both sides, by id
                        seen = {s["id"] for s in row.get("segments", [])}
                        extra = [s for s in old.get("segments", []) if s["id"] not in seen]
                        if row["updated_at"] <= old["updated_at"]:
                            merged = dict(old)
                            merged["segments"] = old.get("segments", []) + [
                                s for s in row.get("segments", [])
                                if s["id"] not in {x["id"] for x in old.get("segments", [])}]
                            if merged == old:
                                continue                     # nothing new: no new sequence number
                        else:
                            merged["segments"] = row.get("segments", []) + extra
                    elif row["updated_at"] <= old["updated_at"]:
                        continue
                self.seq[user] = self.seq.get(user, 0) + 1
                rows[key] = (self.seq[user], merged)
                if kind == "notes":
                    applied += 1
        return applied
