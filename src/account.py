"""An account: sign in on each computer and the meetings stay in step.

The client for the account service (another program; its reference is
docs/HOSTED.md in that project). A person types their email, is sent a
code (as many digits as the service says: 8, or 6 from an older service that
does not say), and this computer becomes one of the account's devices. From
then on the meetings sync with the account (src/meetings/sync.py, driven by
src/meetings_ctl.py), and the account can hand Claude a private link to read
them. An account may also have Waffler Plus, which the service sells (and
the owner may give): the app sells nothing itself. It shows what the service
says is on sale, and opens the payment provider's own page in the person's
browser to buy or to manage it (checkout, manage), so no card number ever
passes through Waffler.

Where the service is: the environment variable WAFFLER_ACCOUNT_SERVER, else
"account_server" in settings.json, else, in a packaged Waffler (the app a
person downloads), the public service (RELEASE_SERVER); run from source, else
nowhere. With no address the feature is off: the page says accounts are coming soon and nothing is contacted. An
address must be https, or this computer itself (http://127.0.0.1, for
development), because the session token travels with every request.

The session token is a secret. Waffler has no credential-store code (its
keys live in a file in the data folder), so the token is kept the same way:
`account.json` in the data folder, readable by its owner only (mode 600; on
Windows, where a mode means nothing, by an access list naming the current
user alone: `_owner_only`). It is never written to settings.json or a log and
never handed to the page, and it is only ever sent to the service that issued
it.

Every function here answers a dict and never raises: {"ok": True, ...} or
{"ok": False, "error": <one plain sentence>, "reason": <a word>}.
"""
from __future__ import annotations

import contextlib
import functools
import json
import math
import os
import platform
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

try:
    from src.atomic_json import replace_with_retry, unlink_with_retry
    from src.data_paths import data_file
except ImportError:                                   # run from inside src/
    from atomic_json import replace_with_retry, unlink_with_retry
    from data_paths import data_file

SERVER_ENV = "WAFFLER_ACCOUNT_SERVER"
SERVER_SETTING = "account_server"                     # settings.json
RELEASE_SERVER = "https://account.wafflerai.com"      # a packaged app's, when nothing else is named
SESSION_FILE = "account.json"                         # in the data folder, mode 600
TIMEOUT_S = 20.0
SYNC_TIMEOUT_S = 60.0

NOT_AVAILABLE = "Accounts are coming soon."
NOT_SIGNED_IN = "Sign in first."
NO_INTERNET = "Waffler couldn't reach the account service. Check your internet connection and try again."
BAD_EMAIL = "That doesn't look like an email address."
BAD_CODE = "Enter the {n}-digit code from the email."
BAD_CODE_ANY = "Enter the code from the email."       # no code was asked for since Waffler opened
WRONG_CODE = "That code is wrong or has expired. Check it, or send a new one."
CODE_NOT_SENT = "The code couldn't be sent just now. Try again in a moment."
EMAILS_USED_UP = "Waffler has sent all the sign-in emails it can for now. Try again in {wait}."
# 403 `signups_closed`, by the service's `reason`. One that does not say why is at
# its limit for the day or in all; only an owner's list makes accounts invite-only.
SIGNUPS_CLOSED = "No new Waffler accounts today, so try again tomorrow."
SIGNUPS_CLOSED_FOR = {
    "full": "Waffler can't take any new accounts just now. Everything on this computer still works.",
    "list": "Waffler accounts are invite-only for now."}
MODEL_CALLS_CAP = "Today's questions and rewrites are used up. There are more tomorrow."
WRITING_CAP = "Today's writing allowance is used up. There is more tomorrow."
ALLOWANCE_USED = "Your account's allowance is used up for now. Try again tomorrow."
TOO_LARGE = "That is too long to send in one go. Try it with less text."
TOO_MANY_WRONG_CODES = "Too many wrong codes for this address. Wait {wait}, then ask for a new code."
TOO_MANY_CODES = "Too many codes have been requested for this address. Try again {when}."
SERVER_FULL = ("The account service is full just now. Nothing is lost: your meetings stay on this "
               "computer and sync when there is room.")
TYPE_DELETE = "Type DELETE to confirm."
CODE_REQUIRED = "Deleting your account needs a code from your email. Ask for one, then try again."
NOT_DELETED = "Your account was not deleted. "
ACCOUNT_DELETED = "Your account is deleted. The meetings on this computer are still here."
OVER_ALLOWANCE = "Your account is over its allowance. Nothing more can be added until there is room."
DISABLED = "This account has been disabled."
SIGNED_OUT = "This computer was signed out of the account. Sign in again."
SIGNED_OUT_OFFLINE = ("Signed out on this computer. The account service couldn't be reached, so "
                      "remove this computer from another of your devices to finish.")
REMOVE_SELF = "To remove this computer, use Sign out."
BAD_LINK = ("The account service answered with a link that is not its own, so Waffler did not keep it. "
            "Try again.")
DEVICE_GONE = "That device is no longer signed in."
BUSY = "The account service is busy. Try again in a moment."
SYNC_TOO_OFTEN = "The account service asked Waffler to wait. It will try again shortly."
SYNC_TOO_LARGE = "The account service sent more than Waffler accepts in one answer, so nothing was changed."
FAILED = "That didn't work. Try again."
# Waffler Plus bought or managed (checkout, manage): what a refusal says when
# the service sent no sentence of its own to show.
BAD_PAY_LINK = ("The account service answered with a payment page that Waffler does not trust, so it was "
                "not opened. Try again later.")
NO_BROWSER = "Waffler couldn't open your browser. Try again."
SELLING_OFF = "Waffler Plus isn't on sale just now."
ALREADY_PLUS = "This account already has Waffler Plus."
NO_SUBSCRIPTION = "This account has no subscription to manage."
BILLING_BUSY = "Payments aren't available just now. Try again in a moment."
# Waffler Plus: a dictation the service did not take (dictate). These are only
# ever used by an account that already has it.
PLUS_REQUIRED = "This account no longer has Waffler Plus."
PLUS_MINUTES_USED = "This month's Waffler Plus minutes are used up."
PLUS_MONTH_USED = "This month's Waffler Plus is used up."      # 402 `month_used`: text in and out, by the month
# The month's allowance has gone, as reasons and as sentences. Waffler then goes
# on with the person's key or this computer until the next month: the price card
# and the terms say so. (A day's limit is not in here: it keeps its sentence.)
PLUS_USED_UP = frozenset({"minutes_cap", "month_used"})
PLUS_USED_UP_SAID = frozenset({PLUS_MINUTES_USED, PLUS_MONTH_USED})
PLUS_OFFLINE = "Waffler couldn't reach Waffler Plus. Check your internet connection and try again."
DICTATE_TOO_OFTEN = "That is too many dictations in a minute. Wait a moment, then try again."
DICTATE_TOO_LARGE = "That recording is too large to send."
DICTATE_TOO_LONG = "Waffler Plus takes at most 5 minutes of audio at a time."
DICTATE_UNREADABLE = "Waffler Plus couldn't read that recording."
DICTATE_SLOW = "The recording took too long to send. Check your internet connection and try again."
DICTATE_BUSY = "Waffler Plus couldn't take this dictation just now. Try again in a moment."
# ... a meeting's recording it did not take (transcribe), and a prompt it did
# not answer (write: notes, Ask, a transform, a command).
TRANSCRIBE_TOO_OFTEN = "That is too many recordings in a minute. Wait a moment, then try again."
TRANSCRIBE_TOO_LONG = "That recording is too long for Waffler Plus to take in one go."
TRANSCRIBE_BUSY = "Waffler Plus couldn't take this recording just now. Try again in a moment."
TRANSCRIBE_FAILED = "Waffler Plus couldn't finish writing this recording down. Try again in a moment."
TRANSCRIBE_TIMEOUT = "Waffler Plus ran out of time on this recording. Try again in a moment."
PLUS_FULL = "Waffler Plus has no room just now. Try again later."
WRITE_TOO_OFTEN = "That is too many requests in a minute. Wait a moment, then try again."
WRITE_REFUSED = "Waffler Plus declined to write that."
WRITE_FAILED = "Waffler Plus couldn't write that just now. Try again in a moment."
_PLUS_SENTENCES = (PLUS_REQUIRED, PLUS_MINUTES_USED, PLUS_MONTH_USED, PLUS_OFFLINE, DICTATE_TOO_OFTEN, DICTATE_TOO_LARGE,
                   DICTATE_TOO_LONG, DICTATE_UNREADABLE, DICTATE_SLOW, DICTATE_BUSY,
                   TRANSCRIBE_TOO_OFTEN, TRANSCRIBE_TOO_LONG, TRANSCRIBE_BUSY, TRANSCRIBE_FAILED,
                   TRANSCRIBE_TIMEOUT, PLUS_FULL, WRITE_TOO_OFTEN, WRITE_REFUSED, WRITE_FAILED,
                   MODEL_CALLS_CAP, WRITING_CAP, TOO_LARGE)

PLUS_SETTING = "dictation_plus"                       # settings.json: True when Waffler Plus is the chosen way
PLAN_MAX_AGE_S = 300.0                                # the plan is asked for again when older than this
# After the browser is opened on a payment page (checkout, manage) the person is
# on their way back with something changed: for this long the plan is asked for
# again once it is only this old, so the window sees it within seconds.
PAYING_WINDOW_S, PAYING_MAX_AGE_S = 600.0, 10.0
PAY_HOSTS = ("stripe.com", "link.com")                # a payment page is on one of these, or a subdomain of one
BILLING_PLANS_MAX, BILLING_LABEL_MAX = 4, 40          # as many plans as the window draws; a label is a few words
BILLING_NOTE_MAX = 200                                # what a plan means, in a sentence or three
DICTATE_WORDS, DICTATE_WORD_CHARS = 200, 40           # how much of the Vocabulary the service uses
# The service holds a transcription open while it works and stops it at ten
# minutes; a prompt is one request to its model.
PLUS_TRANSCRIBE_TIMEOUT_S = 660.0
PLUS_WRITE_TIMEOUT_S = 180.0                          # a transform, a command
PLUS_NOTES_TIMEOUT_S = 600.0                          # a meeting's notes, an answer: as long as a provider gets

DIGITS_OLD = 6               # a service that does not say how long its codes are
_LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")
_digits: dict[str, int] = {}  # the address a code was asked for -> how many digits the service said
_transport = None            # the tests put a stand-in service here (an httpx transport)
_notice = ""                 # why this computer is no longer signed in, until the next sign-in
_plan: dict = {}             # the plan as the service last said it, for one token (memory only: see plan)
BUYING_KEPT_S = 86400.0      # how long after the checkout page opened a new Plus counts as bought here
_paying: dict = {}           # {"token", "until"}: a payment page was opened for that token (see plan_due)


class AccountError(Exception):
    """A refusal, as one sentence for the person and a word for the log."""

    def __init__(self, sentence: str, reason: str = "failed"):
        super().__init__(sentence)
        self.sentence, self.reason = sentence, reason


# ── where the service is ────────────────────────────────────────────────────

def _settings() -> dict:
    try:
        data = json.loads(data_file("settings.json").read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _clean_server(raw) -> str:
    """The address as it is used, or "" for one that is not acceptable."""
    raw = str(raw or "").strip().rstrip("/")
    try:
        parts = urlsplit(raw)
        host = parts.hostname or ""
        parts.port                                    # a port that is not a number raises
    except ValueError:
        return ""
    if not host or parts.username or parts.password or parts.query or parts.fragment:
        return ""
    if parts.scheme == "https" or (parts.scheme == "http" and host in _LOCAL_HOSTS):
        return raw
    return ""


def server_url() -> str:
    """The account service's address, or "" when accounts are switched off."""
    raw = os.environ.get(SERVER_ENV, "").strip() or _settings().get(SERVER_SETTING)
    if not raw and getattr(sys, "frozen", False):
        raw = RELEASE_SERVER
    return _clean_server(raw)


def default_device_name() -> str:
    """What this computer is called in the account's list of devices."""
    name = (platform.node() or "").strip()
    for ending in (".local", ".lan", ".home"):
        if name.lower().endswith(ending):
            name = name[:-len(ending)]
    kind = {"Darwin": "Mac", "Windows": "Windows PC"}.get(platform.system(), "computer")
    return (name or f"A {kind}")[:80]


# ── the session: one small owner-only file ──────────────────────────────────

def _session_path() -> Path:
    return data_file(SESSION_FILE)


def _read_session() -> dict | None:
    try:
        data = json.loads(_session_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("token"), str) or not data["token"] \
            or not isinstance(data.get("server"), str):
        return None
    return data


def _owner_only(path: Path, windows: bool = os.name == "nt") -> bool:
    """Windows: make `path` readable by the current user alone. A mode of
    600 does nothing there: a new file takes the permissions of its folder,
    which inside a profile also let SYSTEM and the Administrators group in.
    Two calls to icacls, which ships with Windows: grant the current user
    full control, then (only if that worked, so the file is never left with
    nobody allowed in) drop every inherited permission. An administrator can
    still take ownership of any file; nothing a program does prevents that.
    Never raises; False means the file kept its folder's permissions (it is
    still inside the person's own profile). Written from the documentation:
    not yet run on a Windows computer."""
    if not windows:
        return True
    try:
        import subprocess
        user, domain = os.environ.get("USERNAME", ""), os.environ.get("USERDOMAIN", "")
        if not user:
            return False
        who = f"{domain}\\{user}" if domain else user
        for change in (["/grant:r", f"{who}:F"], ["/inheritance:r"]):
            done = subprocess.run(["icacls", str(path), *change], capture_output=True, timeout=15,
                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if done.returncode != 0:
                return False
        return True
    except Exception:  # noqa: BLE001 — signing in never fails over this
        return False


def _write_session(data: dict) -> None:
    path = _session_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with contextlib.suppress(OSError):
        tmp.unlink()                                  # a leftover would keep whatever mode it had
    os.close(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))   # made empty, and the owner's alone
    _owner_only(tmp)                                  # Windows: the same, before the token is in it
    with open(tmp, "w", encoding="utf-8") as out:
        json.dump(data, out)
    replace_with_retry(tmp, path)                     # Windows: the file may be briefly held open


def forget() -> None:
    """Sign this computer out as far as this computer is concerned. Retried:
    on Windows a scanner or the indexer can hold account.json for a moment
    after it was written, and a delete that failed then was ignored, so the
    computer stayed signed in after Sign out (seen on Windows 11, Nov 2026)."""
    for path in (_session_path(), _session_path().with_name(SESSION_FILE + ".tmp")):
        unlink_with_retry(path)


def _session() -> dict | None:
    """The session, token included, when it belongs to the service in use.
    A token is never shown to any other address."""
    server = server_url()
    s = _read_session()
    if not server or not s or s["server"] != server:
        return None
    return s


def sync_credentials() -> dict | None:
    """For the sync client only: {"server", "token", "scope"}, or None when
    not signed in. `scope` names the account, so the sync cursors of one
    account are never used with another. Never passed to the page or a log."""
    s = _session()
    if not s:
        return None
    return {"server": s["server"], "token": s["token"],
            "scope": f"{s.get('user_id') or ''}@{s['server']}"}


# ── talking to the service ──────────────────────────────────────────────────

def http_client(server: str, timeout: float = TIMEOUT_S):
    import httpx
    return httpx.Client(base_url=server, timeout=timeout, transport=_transport,
                        headers={"Accept": "application/json"})


def _retry_after(headers) -> float:
    try:
        seconds = float((headers or {}).get("retry-after") or 0)
    except (TypeError, ValueError):
        return 0
    return seconds if math.isfinite(seconds) else 0


def _not_sent_sentence(headers) -> str:
    """The sign-in email was not sent (503). A short wait, or none given: it
    failed, try again. A long one: the service's emails for the hour are gone."""
    seconds = _retry_after(headers)
    if seconds <= 90:
        return CODE_NOT_SENT
    if seconds >= 2400:
        return EMAILS_USED_UP.format(wait="an hour")
    return EMAILS_USED_UP.format(wait=f"{math.ceil(seconds / 60)} minutes")


def _wait_sentence(headers) -> str:
    seconds = _retry_after(headers)
    if seconds <= 90:
        return "Too many tries. Wait a minute, then try again."
    if seconds >= 3600:
        return "Too many tries. Wait an hour, then try again."
    return f"Too many tries. Wait {math.ceil(seconds / 60)} minutes, then try again."


def _wait(headers) -> str:
    """How long the service said to wait (Retry-After), in words: "a
    minute", "25 minutes", "an hour", "3 hours". "" when it did not say."""
    seconds = _retry_after(headers)
    if not 0 < seconds <= 86400:                      # nothing, nonsense, or longer than a day
        return ""
    if seconds <= 90:
        return "a minute"
    if seconds < 3300:
        return f"{math.ceil(seconds / 60)} minutes"
    return "an hour" if seconds <= 3900 else f"{math.ceil(seconds / 3600)} hours"


def _detail(body) -> str:
    """The service's own sentence, when it sent one fit to show."""
    detail = body.get("detail") if isinstance(body, dict) else None
    if isinstance(detail, str) and 0 < len(detail.strip()) <= 300:
        return detail.strip()
    return ""


def _signed_out_by_service(token: str | None = None) -> None:
    """The service no longer accepts `token`. Forget it, unless this computer
    has signed in again since that request was sent."""
    global _notice
    now = _read_session()
    if token and now and now["token"] != token:
        return
    forget()
    _notice = SIGNED_OUT


def _word(body) -> str:
    """The service's own word for a refusal: "error" (the newer contract),
    else "code" (the older one), else nothing."""
    for key in ("error", "code"):
        word = body.get(key) if isinstance(body, dict) else None
        if isinstance(word, str) and word:
            return word
    return ""


def _refusal(status: int, body, headers, *, signed: bool, what: str,
             token: str | None = None) -> AccountError:
    """An answer that is not 200, as a sentence. A signed request that is
    answered 401 means this device was removed: the token is forgotten."""
    code = _word(body)
    if status == 401:
        if what == "verify":
            return AccountError(WRONG_CODE, "wrong_code")
        if signed:
            _signed_out_by_service(token)
            return AccountError(SIGNED_OUT, "signed_out")
        return AccountError(FAILED)
    if what in ("checkout", "portal"):                # buying or managing Waffler Plus (_billing_refusal)
        return _billing_refusal(status, body, headers, token)
    if what == "team":                                # team spaces (_team_refusal)
        return _team_refusal(status, body, headers)
    if status == 402:
        if code == "month_used":
            return AccountError(PLUS_MONTH_USED, "month_used")
        if code == "model_calls_cap":
            return AccountError(MODEL_CALLS_CAP, "model_calls_cap")
        if "writing" in code:
            return AccountError(WRITING_CAP, "writing_cap")
        if isinstance(body, dict) and isinstance(body.get("error"), str) and code != "storage_cap":
            return AccountError(ALLOWANCE_USED, "over_allowance")   # a newer reason this Waffler does not know
        return AccountError(_detail(body) or OVER_ALLOWANCE, "over_allowance")
    if status == 403:
        if code == "signups_closed":
            why = body.get("reason") if isinstance(body, dict) else None
            return AccountError(SIGNUPS_CLOSED_FOR.get(str(why), SIGNUPS_CLOSED), "signups_closed")
        if code == "code_required":
            return AccountError(CODE_REQUIRED, "code_required")
        if code == "wrong_code":
            return AccountError(WRONG_CODE, "wrong_code")
        return AccountError(DISABLED, "disabled") if code == "account_disabled" else AccountError(FAILED)
    if status == 429:
        # A newer service says which limit it was. Wrong codes for this
        # address this hour; or too many codes asked for, for this address.
        if "wrong" in code or ("attempt" in code and what in ("verify", "delete")):
            return AccountError(TOO_MANY_WRONG_CODES.format(wait=_wait(headers) or "up to an hour"),
                                "too_many_wrong_codes")
        if "code" in code:
            wait = _wait(headers)
            return AccountError(TOO_MANY_CODES.format(when=f"in {wait}" if wait else "later"), "too_many_codes")
        return AccountError(_wait_sentence(headers), "too_many")
    if status == 413:
        return AccountError(TOO_LARGE, "too_large")
    if status == 400:
        return AccountError(BAD_EMAIL, "bad_email") if what == "start" \
            else AccountError(_detail(body) or FAILED, "refused")
    if status == 404 and what == "remove_device":
        return AccountError(DEVICE_GONE, "gone")
    if status == 404 and what == "delete_start":      # an older service: it has no such step
        return AccountError(FAILED, "no_such_step")
    if status == 507:
        return AccountError(SERVER_FULL, "server_full")
    if status >= 500:
        return AccountError(_not_sent_sentence(headers) if what == "start" else BUSY, "busy")
    return AccountError(FAILED)


def _request(method: str, path: str, *, body=None, signed: bool = True, what: str = "",
             token: str | None = None) -> dict:
    """One call. Returns the answer's JSON object, or raises AccountError."""
    server = server_url()
    if not server:
        raise AccountError(NOT_AVAILABLE, "unavailable")
    headers = {}
    if signed:
        if token is None:
            s = _session()
            if not s:
                raise AccountError(NOT_SIGNED_IN, "signed_out")
            token = s["token"]
        headers["Authorization"] = f"Bearer {token}"
    import httpx
    try:
        with http_client(server) as client:
            r = client.request(method, path, json=body, headers=headers)
    except httpx.HTTPError:
        raise AccountError(NO_INTERNET, "offline") from None
    try:
        answer = r.json()
    except ValueError:
        answer = None
    if r.status_code != 200:
        raise _refusal(r.status_code, answer, r.headers, signed=signed, what=what, token=token)
    if not isinstance(answer, dict):
        raise AccountError(FAILED)
    return answer


def _answers(fn):
    """Never raises: a refusal becomes {"ok": False, "error", "reason"}."""
    @functools.wraps(fn)
    def run(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except AccountError as e:
            wait = getattr(e, "wait_s", 0)            # how long the service said to wait (Plus, a 429)
            return {"ok": False, "error": e.sentence, "reason": e.reason, **({"wait_s": wait} if wait else {})}
        except Exception:  # noqa: BLE001 — whatever it was, the page gets a sentence
            return {"ok": False, "error": FAILED, "reason": "failed"}
    return run


# ── signing in and out ──────────────────────────────────────────────────────

def _digits_of(answer: dict) -> int:
    """How long the code is: the service's "digits", or 6 from a service
    that does not say (or says something that is not a sensible length)."""
    n = answer.get("digits")
    return n if isinstance(n, int) and not isinstance(n, bool) and 4 <= n <= 12 else DIGITS_OLD


def _typed_code(typed, asked_for: str) -> str:
    """The code as it is sent: digits only, and as many as the service said
    when the code was asked for. Anything else is refused here: it is not
    worth one of the few tries the service allows."""
    code = re.sub(r"[\s-]", "", typed) if isinstance(typed, str) else ""
    n = _digits.get(asked_for)
    if not re.fullmatch(r"\d{%d}" % n if n else r"\d{6,8}", code):
        raise AccountError(BAD_CODE.format(n=n) if n else BAD_CODE_ANY, "bad_code")
    return code


def status() -> dict:
    """What the page draws first. Read from this computer: nothing is contacted."""
    available = bool(server_url())
    s = _session() if available else None
    return {"ok": True, "available": available, "signed_in": bool(s),
            "email": str((s or {}).get("email") or ""),
            "device_name": str((s or {}).get("device_name") or ""),
            "device_id": str((s or {}).get("device_id") or ""),
            "notice": _notice if available and not s else "",
            **plan(), "plus_state": plus_state(), "plus_chosen": plus_chosen(),
            "plus_usage": plus_usage(), "billing": billing()}


@_answers
def start(email) -> dict:
    """Send a sign-in code to this address."""
    global _notice
    if not server_url():
        raise AccountError(NOT_AVAILABLE, "unavailable")
    email = email.strip().lower() if isinstance(email, str) else ""
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email) or len(email) > 254:
        raise AccountError(BAD_EMAIL, "bad_email")
    answer = _request("POST", "/auth/email/start", body={"email": email}, signed=False, what="start")
    _notice = ""
    expires = answer.get("expires_in")
    _digits[email] = _digits_of(answer)
    return {"ok": True, "email": email, "expires_in": expires if isinstance(expires, int) else 600,
            "digits": _digits[email]}


@_answers
def verify(email, code, device_name: str | None = None) -> dict:
    """The code from the email makes this computer a device of the account."""
    global _notice
    if not server_url():
        raise AccountError(NOT_AVAILABLE, "unavailable")
    email = email.strip().lower() if isinstance(email, str) else ""
    code = _typed_code(code, email)
    name = (device_name or default_device_name()).strip()[:80]
    before = _session()
    answer = _request("POST", "/auth/email/verify", signed=False, what="verify",
                      body={"email": email, "code": code, "device_name": name})
    token = answer.get("token")
    user = answer.get("user") if isinstance(answer.get("user"), dict) else {}
    device = answer.get("device") if isinstance(answer.get("device"), dict) else {}
    if not isinstance(token, str) or not token:
        raise AccountError(FAILED)
    _write_session({"server": server_url(), "token": token,
                    "user_id": str(user.get("id") or ""), "email": str(user.get("email") or email),
                    "device_id": str(device.get("id") or ""), "device_name": str(device.get("name") or name)})
    _notice = ""
    if before and before["token"] != token:           # signed in twice: the earlier session is not left behind
        with contextlib.suppress(Exception):
            _request("POST", "/auth/logout", token=before["token"])
    return {**status(), "new_account": _made_just_now(user, device)}


def _made_just_now(user: dict, device: dict) -> bool | None:
    """Whether this sign-in made the account, read from the service's answer.
    The service has no field for it, but a new account and its first device
    are made by the same request, so their times (kept to the second) are
    the same, or a second apart; signing in to an account that exists needs
    a new code from an email, which takes longer than that. None when the
    answer does not carry both times, so the page does not guess."""
    try:
        made = datetime.fromisoformat(str(user["created_at"]))
        here = datetime.fromisoformat(str(device["created_at"]))
        return abs((here - made).total_seconds()) <= 1
    except (KeyError, TypeError, ValueError):
        return None


def sign_out() -> dict:
    """Forget the token here, and tell the service so it stops working
    everywhere. With no internet the token is still forgotten here, and the
    answer says what is left to do."""
    global _notice
    told = True
    s = _session()
    if s:
        try:
            _request("POST", "/auth/logout", token=s["token"])
        except AccountError as e:
            told = e.reason == "signed_out"           # already signed out there
        except Exception:  # noqa: BLE001
            told = False
    forget()
    _notice = ""
    return {**status(), "told_service": told, "note": "" if told else SIGNED_OUT_OFFLINE}


@_answers
def delete_start() -> dict:
    """The first step of deleting the account: the service emails a fresh
    code to the account's address. {"ok", "code": True, "digits",
    "expires_in"}. An older service has no such step (it answers 404):
    {"ok": True, "code": False}, and the word DELETE is typed instead."""
    _digits.pop("delete", None)
    try:
        answer = _request("POST", "/account/delete/start", what="delete_start")
    except AccountError as e:
        if e.reason != "no_such_step":
            raise
        return {"ok": True, "code": False}
    _digits["delete"] = _digits_of(answer)
    expires = answer.get("expires_in")
    return {"ok": True, "code": True, "digits": _digits["delete"],
            "expires_in": expires if isinstance(expires, int) else 600}


def delete_account(confirm="", code="") -> dict:
    """Delete the account and everything the service holds for it, for every
    device signed in to it, then forget the session here. Nothing on this
    computer is removed. Only with `code`, the one the service emailed for
    this (delete_start), or, for an older service that emails none, the word
    DELETE, which the person typed. Any refusal means nothing was deleted,
    and the sentence says so."""
    global _notice
    try:
        if isinstance(code, str) and code.strip():
            body = {"code": _typed_code(code, "delete")}
        elif isinstance(confirm, str) and confirm.strip().upper() == "DELETE":
            body = None
        else:
            raise AccountError(TYPE_DELETE, "unconfirmed")
        answer = _request("DELETE", "/account", body=body, what="delete")
        if answer.get("deleted") is not True:
            raise AccountError(FAILED)
    except AccountError as e:
        if e.reason in ("unconfirmed", "bad_code", "signed_out"):
            return {"ok": False, "error": e.sentence, "reason": e.reason}
        return {"ok": False, "error": NOT_DELETED + e.sentence, "reason": e.reason}
    except Exception:  # noqa: BLE001
        return {"ok": False, "error": NOT_DELETED + FAILED, "reason": "failed"}
    forget()
    _digits.pop("delete", None)
    _notice = ACCOUNT_DELETED
    return {**status(), "deleted": True}


# ── devices ─────────────────────────────────────────────────────────────────

def _device(d: dict) -> dict:
    return {"id": str(d.get("id") or ""), "name": str(d.get("name") or "A device"),
            "created_at": d.get("created_at") or "", "last_used_at": d.get("last_used_at") or "",
            "signed_in_with": str(d.get("signed_in_with") or ""), "current": d.get("current") is True}


@_answers
def devices() -> dict:
    """The devices signed in to the account; `current` marks this one."""
    answer = _request("GET", "/account/devices")
    rows = answer.get("devices")
    if not isinstance(rows, list):
        raise AccountError(FAILED)
    return {"ok": True, "devices": [_device(d) for d in rows if isinstance(d, dict)]}


@_answers
def remove_device(device_id) -> dict:
    """Sign another device out. Answers the list as it is afterwards."""
    if not isinstance(device_id, str) or not re.fullmatch(r"[0-9a-f]{16}", device_id):
        raise AccountError(FAILED)                    # only ever an id: it becomes part of an address
    s = _session()
    if s and s.get("device_id") == device_id:
        raise AccountError(REMOVE_SELF, "self")
    _request("DELETE", f"/account/devices/{device_id}", what="remove_device")
    return devices()


# ── the Claude link ─────────────────────────────────────────────────────────

def _connector(answer: dict) -> dict:
    return {"ok": True, "exists": answer.get("exists") is True,
            "created_at": answer.get("created_at"), "last_used_at": answer.get("last_used_at")}


@_answers
def connector() -> dict:
    """Whether the account has a Claude link. Never the link itself: the
    service shows it once, when it is made."""
    return _connector(_request("GET", "/account/connector"))


def _own_link(url: str) -> bool:
    """Whether a link the service answered with is on the service's own
    address: https, the same host and the same port, and no name or password
    in it. (A service on this computer, for development, is http: then the
    link must be at exactly that address.) A service that has been taken
    over could otherwise hand out a link to anywhere, to be pasted into
    Claude as if it were the person's own."""
    try:
        got, mine = urlsplit(url), urlsplit(server_url())
        ports = got.port or 0, mine.port or 0         # a port that is not a number raises
    except ValueError:
        return False
    if not got.hostname or not mine.hostname or got.username or got.password:
        return False
    if got.scheme != mine.scheme or got.scheme not in ("https", "http"):
        return False                                  # "http" only ever matches a service on this computer
    usual = 443 if got.scheme == "https" else 80
    return got.hostname.lower() == mine.hostname.lower() and (ports[0] or usual) == (ports[1] or usual)


@_answers
def connector_create() -> dict:
    """Make the Claude link, or replace it (the old one stops working at
    once). `url` is a secret: whoever has it can read every meeting in the
    account. It is handed to the page to be copied, and kept nowhere. A link
    that is not on the service's own address is refused (_own_link); the
    refusal is logged as a word (app.py _account_call), never with the link."""
    answer = _request("POST", "/account/connector")
    url = answer.get("url")
    if isinstance(url, str) and url:
        if not _own_link(url):
            raise AccountError(BAD_LINK, "bad_link")
    else:
        path = answer.get("path")
        if not isinstance(path, str) or not re.fullmatch(r"/connect/[A-Za-z0-9_-]+/mcp", path):
            raise AccountError(FAILED)
        url = server_url() + path
    return {**_connector(answer), "exists": True, "url": url}


def connector_rotate() -> dict:
    """A new link; the one before stops working."""
    return connector_create()


@_answers
def connector_off() -> dict:
    """Take the link away: Claude can no longer read the account."""
    return _connector(_request("DELETE", "/account/connector"))


# ── Waffler Plus (the service's docs/HOSTED.md, "Waffler Plus (server side)") ─
# An account is "free" or "plus". Plus is given by the owner by hand, or bought
# on the payment provider's page when the service says it is on sale (billing_of;
# checkout and manage, further down). With Plus, a dictation can be done by the
# service (dictate): no model on this computer and no key.

def _plan_of(answer: dict) -> tuple:
    """("plus", when it ends or None) or ("free", None), from GET /account.
    A service from before Plus says nothing of a plan: free. So is anything
    this Waffler does not know."""
    until = answer.get("plus_until")
    if answer.get("plan") != "plus" or not (until is None or isinstance(until, str)):
        return "free", None
    if until is not None:
        try:
            if datetime.fromisoformat(until).tzinfo is None:
                return "free", None
        except ValueError:
            return "free", None
    return "plus", until


def _count(value) -> float | None:
    """A number the service sent that can be shown: not a bool, not negative."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value or value < 0:
        return None
    return value


def _usage_of(answer: dict) -> dict | None:
    """This month's Plus use from GET /account: {"seconds", "minutes_limit",
    "chars", "chars_limit"}, each a number or None. A limit of 0 means no
    limit, so it is None too: nothing is shown for it. None when the service
    (an older one) sent none of it. Nothing here is ever worked out by guess."""
    usage = answer.get("usage") if isinstance(answer.get("usage"), dict) else {}
    limits = answer.get("limits") if isinstance(answer.get("limits"), dict) else {}
    seconds, chars = _count(usage.get("transcribed_seconds")), _count(usage.get("model_chars_month"))
    minutes, chars_cap = _count(limits.get("monthly_minutes")), _count(limits.get("model_chars_per_month"))
    out = {"seconds": seconds if minutes else None, "minutes_limit": minutes or None,
           "chars": chars if chars_cap else None, "chars_limit": chars_cap or None}
    return out if any(v is not None for v in out.values()) else None


def _no_billing() -> dict:
    """Not selling, and nothing to manage: what an older service (one that
    sends no `billing`), a service that sends nonsense, and an account not
    asked about yet all get."""
    return {"selling": False, "plans": [], "manage": False, "renews": None, "sources": []}


def _short(value, longest: int) -> str:
    """`value` when it is a short plain string, one line with no control
    characters; else ""."""
    text = value.strip() if isinstance(value, str) else ""
    return text if 0 < len(text) <= longest and text.isprintable() else ""


def billing_of(answer) -> dict:
    """The `billing` of GET /account, as the window may use it, from an
    answer that may say anything:
      {"selling": bool,                          # Plus is on sale (the owner's switch)
       "plans": [{"id", "label"}],               # what can be bought: the service's own words, and
                                                 # "note" too when it sends one: what the plan means
       "manage": bool,                           # a subscription this account can manage
       "renews": True | False | None,            # paid Plus renews by itself | is cancelled | none
       "sources": [word],                        # where the running Plus comes from ("owner", "stripe")
       "payment_due": True}                      # only while a payment has failed, or a bill is owed
    Anything missing or not as expected is the safe answer: not selling,
    nothing to manage. A plan with an odd id or a label that is not a short
    plain string is left out, and with no plan left nothing is on sale. The
    price is only ever the service's label: nothing here writes one."""
    raw = answer.get("billing") if isinstance(answer, dict) else None
    if not isinstance(raw, dict):
        return _no_billing()
    plans, seen = [], set()
    for row in raw.get("plans") if isinstance(raw.get("plans"), list) else []:
        pid = row.get("id") if isinstance(row, dict) else None
        label = _short(row.get("label") if isinstance(row, dict) else None, BILLING_LABEL_MAX)
        if isinstance(pid, str) and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", pid) and label and pid not in seen:
            seen.add(pid)
            note = _short(row.get("note"), BILLING_NOTE_MAX)
            plans.append({"id": pid, "label": label, **({"note": note} if note else {})})
    selling = raw.get("selling") is True and bool(plans)
    sources = [w for w in raw.get("sources") if isinstance(w, str) and re.fullmatch(r"[a-z0-9_-]{1,20}", w)] \
        if isinstance(raw.get("sources"), list) else []
    return {"selling": selling, "plans": plans[:BILLING_PLANS_MAX] if selling else [],
            "manage": raw.get("manage") is True,
            "renews": raw["renews"] if isinstance(raw.get("renews"), bool) else None,
            "sources": sources[:8],
            **({"payment_due": True} if raw.get("payment_due") is True else {}),
            **_payg_of(raw.get("payg"))}


def _payg_of(raw) -> dict:
    """{"payg": {"so_far", "billed_on"}} for an account that pays as it goes: what
    this month comes to so far, in the service's own words ("£3.47"), and when the
    bill is made (or None). {} for every other account, and for anything else."""
    so_far = raw.get("so_far") if isinstance(raw, dict) else None
    if not isinstance(so_far, str) or not 0 < len(so_far.strip()) <= 16:
        return {}
    on = raw.get("billed_on")
    try:
        on = on if isinstance(on, str) and datetime.fromisoformat(on).tzinfo is not None else None
    except ValueError:
        on = None
    return {"payg": {"so_far": so_far.strip(), "billed_on": on}}


def billing() -> dict:
    """What the service last said of billing (billing_of) for the session in
    use, kept with the plan; "not selling, nothing to manage" until it has
    said. From memory: nothing is contacted."""
    known = _plan_now()
    kept = known.get("billing") if known else None
    return billing_of({"billing": kept}) if isinstance(kept, dict) else _no_billing()


def plus_usage() -> dict | None:
    """What refresh_plan last heard of this month's use, while the account
    has Plus; None otherwise. From memory: nothing is contacted."""
    known = _plan_now()
    if known and plan()["plan"] == "plus":
        return known.get("usage")
    return None


def _plan_now() -> dict | None:
    """What the service last said for the session in use, or None when it
    has not been asked (or said it for another session)."""
    s = _session()
    if not s or _plan.get("token") != s["token"] or "plan" not in _plan:
        return None
    return _plan


def plan() -> dict:
    """{"plan": "free" | "plus", "plus_until": <when> | None}, from memory:
    nothing is contacted (refresh_plan asks). Free until the service has
    said otherwise, when signed out, and from the second a Plus ends."""
    known = _plan_now()
    if known and known["plan"] == "plus":
        until = known["plus_until"]
        if until is None or datetime.fromisoformat(until) > datetime.now(timezone.utc):
            return {"plan": "plus", "plus_until": until}
    return {"plan": "free", "plus_until": None}


@_answers
def refresh_plan() -> dict:
    """Ask the service what plan the account has (GET /account) and remember
    the answer: {"ok", "plan", "plus_until"}. With no internet the plan stays
    as it was last known."""
    s = _session()
    token = s["token"] if s else None
    try:
        answer = _request("GET", "/account", token=token)
    except AccountError as e:
        if e.reason == "offline" and _plan.get("token") == token:
            _plan["reached"] = False
        raise
    name, until = _plan_of(answer)
    _plan.clear()
    _plan.update(token=token, plan=name, plus_until=until, reached=True, asked=time.monotonic(),
                 usage=_usage_of(answer) if name == "plus" else None, billing=billing_of(answer))
    return {"ok": True, **plan()}


def plan_due() -> bool:
    """Signed in, and the plan has not been asked for in the last
    PLAN_MAX_AGE_S? True at most once in that time: the caller then asks
    (refresh_plan), on a thread of its own. While a payment page the person
    was sent to is still likely to be open (PAYING_WINDOW_S after checkout or
    manage opened one), PAYING_MAX_AGE_S is enough."""
    s = _session()
    if not s:
        return False
    now = time.monotonic()
    paying = _paying.get("token") == s["token"] and now < _paying.get("until", 0.0)
    limit = PAYING_MAX_AGE_S if paying else PLAN_MAX_AGE_S
    if _plan.get("token") == s["token"] and now - _plan.get("asked", -PLAN_MAX_AGE_S) < limit:
        return False
    if _plan.get("token") != s["token"]:
        _plan.clear()
        _plan["token"] = s["token"]
    _plan["asked"] = now
    return True


def plus_state() -> str:
    """Where Plus stands for this computer, as a word: "ready"; "signed_out";
    "ended" (the account is free); "offline" (it has Plus, but the service
    could not be reached when last asked); "unknown" (not asked yet)."""
    if not _session():
        return "signed_out"
    known = _plan_now()
    if known is None:
        return "unknown"
    if plan()["plan"] != "plus":
        return "ended"
    return "ready" if known.get("reached") else "offline"


def plus_chosen(stored=None) -> bool:
    """Is Plus the way dictation runs (settings.json, PLUS_SETTING)? Only
    the page of an account that has Plus can set it (app.py save_settings)."""
    stored = _settings() if stored is None else stored
    return isinstance(stored, dict) and stored.get(PLUS_SETTING) is True


def plus_ready(stored=None) -> bool:
    """Is Plus the chosen way and there to use? Signed in, and the account
    not known to be free. Not asked yet, or the service unreachable when last
    asked: still yes, because both are tried. Read from this computer;
    nothing is contacted. Never raises."""
    try:
        return plus_chosen(stored) and plus_state() not in ("signed_out", "ended")
    except Exception:  # noqa: BLE001
        return False


def plus_sentence(reason) -> str:
    """``reason`` when it is one of this module's own sentences about
    something Plus did not take, else "". For the message shown when a
    recording is kept instead of pasted."""
    text = str(reason or "")
    return text if text in _PLUS_SENTENCES + (SIGNED_OUT, DISABLED, ALLOWANCE_USED) else ""


def _plan_is_free(token: str) -> None:
    """The service has just said this account has no Plus (402
    plus_required): the plan is free from now, also when it had not been
    read yet, until it is read again (refresh_plan)."""
    s = _session()
    if not s or s["token"] != token:
        return                                        # signed in again since that request was sent
    if _plan.get("token") != token:
        _plan.clear()
        _plan["token"] = token
    _plan.update(plan="free", plus_until=None, reached=True)


def _plan_stale(token: str | None) -> None:
    """The service has just said something that shows what this computer
    knows of the plan and of billing is out of date (Plus is not on sale any
    more, the account has it already, there is no subscription): it is asked
    again at the next chance (plan_due)."""
    s = _session()
    if token and s and s["token"] == token and _plan.get("token") == token:
        _plan.pop("asked", None)


def _dictate_refusal(status: int, body, token: str) -> AccountError:
    code = _word(body)
    if status == 401:
        _signed_out_by_service(token)
        return AccountError(SIGNED_OUT, "signed_out")
    if status == 403 and code == "account_disabled":
        return AccountError(DISABLED, "disabled")
    if status == 402:
        if code == "plus_required":                   # the plan ended since it was last read
            _plan_is_free(token)
            return AccountError(PLUS_REQUIRED, "plus_required")
        if code == "minutes_cap":
            return AccountError(PLUS_MINUTES_USED, "minutes_cap")
        if code == "month_used":
            return AccountError(PLUS_MONTH_USED, "month_used")
        return AccountError(ALLOWANCE_USED, "over_allowance")
    if status == 429:
        return AccountError(DICTATE_TOO_OFTEN, "too_many")
    if status == 413:
        return AccountError(DICTATE_TOO_LONG, "too_long") if code == "audio_too_long" \
            else AccountError(DICTATE_TOO_LARGE, "too_large")
    if status == 400:
        return AccountError(DICTATE_UNREADABLE, "refused")
    if status == 408:
        return AccountError(DICTATE_SLOW, "slow")
    if status >= 500:
        return AccountError(DICTATE_BUSY, "busy")
    return AccountError(FAILED)


@_answers
def dictate(audio: bytes, *, filename: str = "audio.wav", content_type: str = "audio/wav",
            clean: bool = True, language=None, words=(), timeout: float = SYNC_TIMEOUT_S) -> dict:
    """One dictation, done by the service (POST /api/dictate): the recording
    goes up, its text comes back, and the service keeps nothing of it.
    {"ok", "text" (to paste), "raw" (as heard), "seconds", "cleaned", "code",
    "segments"}: "segments" are what "raw" was made of (see _segments), or
    None from a service that sends none.
    `cleaned` False with a `code` means the tidying was asked for and could
    not be done: the words still came back, as heard. `clean` False asks for
    no tidying; `language` is a code such as "en" (anything else is left out
    and the service detects it); `words` is the Vocabulary, cut to what the
    service uses. A refusal is one sentence; "plus_required" and
    "signed_out" are the two reasons that mean Plus is not there to use."""
    server = server_url()
    if not server:
        raise AccountError(NOT_AVAILABLE, "unavailable")
    s = _session()
    if not s:
        raise AccountError(NOT_SIGNED_IN, "signed_out")
    token = s["token"]
    form = {"clean": "true" if clean else "false"}
    if isinstance(language, str) and re.fullmatch(r"[A-Za-z-]{1,12}", language) and language != "auto":
        form["language"] = language
    listed = [" ".join(re.split(r"[,\s]+", w)).strip()[:DICTATE_WORD_CHARS].strip()
              for w in words if isinstance(w, str)]
    listed = [w for w in listed if w][:DICTATE_WORDS]
    if listed:
        form["words"] = "\n".join(listed)
    import httpx
    try:
        with http_client(server, timeout) as client:
            r = client.post("/api/dictate", data=form, files={"file": (filename, audio, content_type)},
                            headers={"Authorization": f"Bearer {token}"})
    except httpx.HTTPError:
        raise AccountError(PLUS_OFFLINE, "offline") from None
    try:
        answer = r.json()
    except ValueError:
        answer = None
    if r.status_code != 200:
        raise _dictate_refusal(r.status_code, answer, token)
    if not isinstance(answer, dict) or not isinstance(answer.get("text"), str):
        raise AccountError(FAILED)
    raw, seconds, code = answer.get("raw"), answer.get("seconds"), answer.get("code")
    return {"ok": True, "text": answer["text"], "raw": raw if isinstance(raw, str) else answer["text"],
            "seconds": float(seconds) if isinstance(seconds, (int, float)) and not isinstance(seconds, bool) else 0.0,
            "cleaned": answer.get("cleaned") is True, "code": code if isinstance(code, str) else "",
            "segments": _segments(answer.get("segments"))}


def _segments(rows):
    """The segments a Plus answer was made of, as the app reads them:
    [{"start_s", "end_s", "text"}, with "no_speech_prob" when the service
    sent it], for the same ending filter a provider's answer goes through.
    None when the service sent none (a server from before 26 Nov 2026) or
    one cannot be read: the answer is then used as before, unchecked."""
    if not isinstance(rows, list) or not all(
            isinstance(g, dict) and _number(g.get("start_s")) and _number(g.get("end_s"))
            and isinstance(g.get("text"), str) for g in rows):
        return None
    out = []
    for g in rows:
        seg = {"start_s": float(g["start_s"]), "end_s": float(g["end_s"]), "text": g["text"]}
        if _number(g.get("no_speech_prob")):
            seg["no_speech_prob"] = float(g["no_speech_prob"])
        out.append(seg)
    return out


def _plus_refusal(status: int, body, headers, token: str, what: str) -> AccountError:
    """An answer that is not 200 from POST /api/plus/transcribe ("transcribe")
    or POST /api/plus/write ("write"), as one sentence."""
    code = _word(body)
    if status == 401:
        _signed_out_by_service(token)
        return AccountError(SIGNED_OUT, "signed_out")
    if status == 403 and code == "account_disabled":
        return AccountError(DISABLED, "disabled")
    if status == 402:
        if code == "plus_required":                   # the plan ended since it was last read
            _plan_is_free(token)
            return AccountError(PLUS_REQUIRED, "plus_required")
        sentence = {"minutes_cap": PLUS_MINUTES_USED, "model_calls_cap": MODEL_CALLS_CAP,
                    "model_chars_cap": WRITING_CAP, "month_used": PLUS_MONTH_USED}.get(code)
        return AccountError(sentence, code) if sentence else AccountError(ALLOWANCE_USED, "over_allowance")
    if status == 429:
        # "plus_burst" is the service's own hourly cap on Plus requests, not
        # a minute's rate: its own reason, so a meeting can go another way
        # meanwhile (src/meetings). The sentence is the same.
        e = AccountError(TRANSCRIBE_TOO_OFTEN if what == "transcribe" else WRITE_TOO_OFTEN,
                         "plus_burst" if code == "plus_burst" else "too_many")
        e.wait_s = _retry_after(headers)
        return e
    if what == "write":
        if status == 413:
            return AccountError(TOO_LARGE, "too_large")
        if status == 422:
            return AccountError(WRITE_REFUSED, "write_refused")
        if status == 400:
            return AccountError(FAILED, "refused")
        return AccountError(WRITE_FAILED, "write_failed") if status >= 500 else AccountError(FAILED)
    if status == 413:
        return AccountError(TRANSCRIBE_TOO_LONG, "too_long") if code == "audio_too_long" \
            else AccountError(DICTATE_TOO_LARGE, "too_large")
    if status == 400:
        return AccountError(DICTATE_UNREADABLE, "refused")
    if status == 408:
        return AccountError(DICTATE_SLOW, "slow")
    if status == 507:
        return AccountError(PLUS_FULL, "server_full")
    if status == 504 or code == "transcribe_timeout":
        return AccountError(TRANSCRIBE_TIMEOUT, "transcribe_timeout")
    if code == "transcribe_failed":
        return AccountError(TRANSCRIBE_FAILED, "transcribe_failed")
    return AccountError(TRANSCRIBE_BUSY, "busy") if status >= 500 else AccountError(FAILED)


def _plus_post(path: str, what: str, timeout: float, **sent) -> dict:
    """One signed POST to a Plus route that keeps nothing. Returns the
    answer's JSON object, or raises AccountError with one sentence."""
    server = server_url()
    if not server:
        raise AccountError(NOT_AVAILABLE, "unavailable")
    s = _session()
    if not s:
        raise AccountError(NOT_SIGNED_IN, "signed_out")
    token = s["token"]
    import httpx
    try:
        # The answer may take minutes (a part of a meeting, long notes);
        # finding the service may not.
        with http_client(server, httpx.Timeout(timeout, connect=TIMEOUT_S)) as client:
            r = client.post(path, headers={"Authorization": f"Bearer {token}"}, **sent)
    except httpx.HTTPError:
        raise AccountError(PLUS_OFFLINE, "offline") from None
    try:
        answer = r.json()
    except ValueError:
        answer = None
    if r.status_code != 200:
        raise _plus_refusal(r.status_code, answer, r.headers, token, what)
    if not isinstance(answer, dict):
        raise AccountError(FAILED)
    return answer


def _number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


@_answers
def transcribe(audio: bytes, *, filename: str = "audio.flac", content_type: str = "audio/flac",
               language=None, words=(), same_time: str = "", span_s: float = 0.0,
               timeout: float = PLUS_TRANSCRIBE_TIMEOUT_S) -> dict:
    """A recording (a meeting, or a part of one), written down by the service
    (POST /api/plus/transcribe): the audio goes up, timed segments come back
    in the same request, and the service keeps nothing of it.
    {"ok", "segments": [{"start_s", "end_s", "text", "no_speech_prob"?}], "seconds",
    "language"}:
    the times are seconds from the start of this upload. `language` and
    `words` are as for dictate. `same_time` with `span_s`: this is one side of
    a stretch of a meeting that lasted `span_s`, and the other side goes with
    the same name, so the service counts those minutes once, not twice. A
    refusal is one sentence; with "too_many" there is also "wait_s", how long
    the service said to wait."""
    form = {}
    if re.fullmatch(r"[A-Za-z0-9_-]{16,64}", same_time) and span_s > 0:
        form.update(same_time=same_time, span_s=f"{span_s:.2f}")
    if isinstance(language, str) and re.fullmatch(r"[A-Za-z-]{1,12}", language) and language != "auto":
        form["language"] = language
    listed = [" ".join(re.split(r"[,\s]+", w)).strip()[:DICTATE_WORD_CHARS].strip()
              for w in words if isinstance(w, str)]
    listed = [w for w in listed if w][:DICTATE_WORDS]
    if listed:
        form["words"] = "\n".join(listed)
    answer = _plus_post("/api/plus/transcribe", "transcribe", timeout, data=form,
                        files={"file": (filename, audio, content_type)})
    segments = _segments(answer.get("segments"))
    if segments is None:
        raise AccountError(FAILED)
    seconds = answer.get("seconds")
    return {"ok": True, "seconds": float(seconds) if _number(seconds) else 0.0,
            "language": answer["language"] if isinstance(answer.get("language"), str) else "",
            "segments": segments}


@_answers
def write(system, messages, *, max_tokens=None, effort=None, timeout: float = PLUS_WRITE_TIMEOUT_S) -> dict:
    """The app's own prompt, answered by the service's writing model (POST
    /api/plus/write): {"ok", "text"}. `messages` is [{"role": "user" |
    "assistant", "content"}], the first and last the user's; the prompts are
    the app's, and the service adds nothing to them and keeps nothing. The
    answer is the whole text (no streaming). `max_tokens` and `effort`
    ("low") are left out when not given: the service then uses its own."""
    body = {"system": system if isinstance(system, str) else "",
            "messages": [{"role": m["role"], "content": m["content"]} for m in messages]}
    if isinstance(max_tokens, int) and not isinstance(max_tokens, bool) and max_tokens >= 1:
        body["max_tokens"] = max_tokens
    if effort == "low":
        body["effort"] = "low"
    answer = _plus_post("/api/plus/write", "write", timeout, json=body)
    if not isinstance(answer.get("text"), str):
        raise AccountError(FAILED)
    return {"ok": True, "text": answer["text"]}


# ── buying and managing Waffler Plus ────────────────────────────────────────
# Both are pages of the payment provider, opened in the person's own browser:
# the service makes one (a checkout for a plan it put on sale, or the billing
# portal of an account that has a subscription) and answers with its address.
# Waffler opens that address and nothing else, and only when it is the payment
# provider's (_pay_link): it is never logged, and never handed to the window.
# Back in Waffler, the plan is read again every few seconds for a while (see
# plan_due), so Waffler Plus shows up as soon as the service has it.

def _billing_refusal(status: int, body, headers, token: str | None) -> AccountError:
    """An answer that is not 200 from POST /account/billing/checkout or
    /account/billing/portal (a 401 is handled by _refusal), as one sentence.
    The service's refusals carry a sentence to show ("detail") and a word
    for the reason ("code"): the sentence is used when both are there, so
    that a bare "Not Found" from a service without the route is not shown.
    A word that means this computer is out of date makes the plan be read
    again at the next chance."""
    code = _word(body)
    said = _detail(body) if code else ""
    if status == 403 and code == "account_disabled":
        return AccountError(DISABLED, "disabled")
    if status == 403 and code == "selling_off":
        _plan_stale(token)
        return AccountError(said or SELLING_OFF, "selling_off")
    if status == 409 and code == "already_plus":
        _plan_stale(token)
        return AccountError(said or ALREADY_PLUS, "already_plus")
    if status == 404 and code == "no_subscription":
        _plan_stale(token)
        return AccountError(said or NO_SUBSCRIPTION, "no_subscription")
    if status == 429:
        return AccountError(said or _wait_sentence(headers), "too_many")
    if status >= 500:
        return AccountError(said or BILLING_BUSY, "billing_unavailable" if code == "billing_unavailable" else "busy")
    return AccountError(said or FAILED, "refused")


def _pay_link(url) -> bool:
    """Whether a payment page the service answered with is one Waffler may
    open: https, on stripe.com or link.com or a subdomain of either (never a
    host that only ends in the same letters), on the usual port, with no
    name or password in it, and nothing in it a browser and this check could
    read differently, or that a script that opens addresses could take for
    something else (a space, a backslash, a quote, an angle bracket, a
    backtick, a control character, anything but plain ASCII). A service that
    has been taken over could otherwise send the person's browser anywhere,
    as if it were a checkout."""
    if not isinstance(url, str) or not url.isascii() or len(url) > 4096 or re.search(r'[\s\\"<>`\x00-\x1f\x7f]', url):
        return False
    try:
        got = urlsplit(url)
        port = got.port                               # a port that is not a number raises
    except ValueError:
        return False
    host = got.hostname or ""
    if got.scheme != "https" or got.username is not None or got.password is not None or port not in (None, 443):
        return False
    # The host is the domain, or ordinary names (letters, digits and hyphens, none empty) before it.
    return any(re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)*" + re.escape(domain), host)
               for domain in PAY_HOSTS)


def _open_pay_page(url, token: str | None) -> None:
    """Open the page in the person's browser, if it is a payment page
    (_pay_link), and start the short while in which the plan is read often
    (plan_due). Raises AccountError when it was not opened, and then
    nothing was."""
    if not isinstance(url, str) or not url:
        raise AccountError(FAILED)
    if not _pay_link(url):
        raise AccountError(BAD_PAY_LINK, "bad_link")
    import webbrowser
    try:
        opened = webbrowser.open(url, new=2)
    except Exception:  # noqa: BLE001
        opened = False
    if not opened:
        raise AccountError(NO_BROWSER, "no_browser")
    if token:
        _paying.clear()
        _paying.update(token=token, until=time.monotonic() + PAYING_WINDOW_S)


def _billing_post(path: str, what: str, body=None) -> dict:
    """One signed POST that answers a payment page's address, which is then
    opened. {"ok": True, "opened": True}; the address is not in the answer."""
    s = _session()
    answer = _request("POST", path, body=body, what=what, token=s["token"] if s else None)
    _open_pay_page(answer.get("url"), s["token"] if s else None)
    return {"ok": True, "opened": True}


@_answers
def checkout(plan) -> dict:
    """Buy Waffler Plus: the service makes a checkout page for `plan` (one of
    the ids the service put on sale, see billing_of) and the person's browser
    is opened on it. {"ok": True, "opened": True}, or a refusal in one
    sentence: not on sale, already Plus, asked too often, payments down. The
    page the browser shows is the payment provider's: the card is typed
    there, and Plus shows here once the service has been paid."""
    if not server_url():
        raise AccountError(NOT_AVAILABLE, "unavailable")
    if not isinstance(plan, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", plan):
        raise AccountError(FAILED, "refused")
    out = _billing_post("/account/billing/checkout", "checkout", {"plan": plan})
    s = _session()
    if s:                                             # kept on disk: Waffler may be closed while they pay
        with contextlib.suppress(OSError):
            _write_session({**s, "buying": time.time()})
    return out


def bought_here() -> bool:
    """Has the account got Plus since this computer opened the checkout page,
    within BUYING_KEPT_S? Then Plus becomes the way Waffler runs here, once
    (app.py _account_plan_soon, which then calls bought_done): someone who has
    just paid for it is not left on what they had before."""
    s = _session()
    since = s.get("buying") if s else None
    if not isinstance(since, (int, float)) or isinstance(since, bool):
        return False
    return 0 <= time.time() - since < BUYING_KEPT_S and plan()["plan"] == "plus"


def bought_done() -> None:
    """The purchase has been acted on: from here the choice is the person's."""
    s = _session()
    if s and "buying" in s:
        _write_session({k: v for k, v in s.items() if k != "buying"})


@_answers
def manage() -> dict:
    """Manage the Waffler Plus subscription (change it, update the card,
    cancel): the service makes a billing portal page and the person's browser
    is opened on it. As checkout."""
    return _billing_post("/account/billing/portal", "portal")


# ── team spaces (the service's docs/TEAMS.md) ───────────────────────────────
# A team is one shared space a few people read and add to. The service keeps
# it; these ask it what the team is, and change it, for Settings, Account
# (ui/team.js). Its meetings sync with this computer as a second round
# (src/meetings_ctl.py, src/meetings/team_space.py).

NO_TEAM = "You are not in a team any more."
TEAMS_NOT_YET = "Teams aren't available on your account's service yet."
TEAM_NAME_MAX = 80
_TEAM_ID = re.compile(r"[0-9a-f]{32}")
_USER_ID = re.compile(r"[0-9A-Za-z_-]{1,64}")


def _team_refusal(status: int, body, headers) -> AccountError:
    """A team route's refusal (a 401 is handled by _refusal). The service
    says why in a sentence (`detail`) and a word (`code`); 409 is "not in
    this state", never a 403. A 404 with no word is a service from before
    teams."""
    code = _word(body)
    said = _detail(body)
    if status == 429:
        return AccountError(_wait_sentence(headers), "too_many")
    if status == 404 and code == "no_team":
        return AccountError(said or NO_TEAM, "no_team")
    if status == 404 and not code:
        return AccountError(TEAMS_NOT_YET, "no_teams")
    if status == 403 and code == "account_disabled":
        return AccountError(DISABLED, "disabled")
    if status >= 500:
        return AccountError(BUSY, "busy")
    return AccountError(said or FAILED, code if re.fullmatch(r"[a-z_]{1,40}", code or "") else "refused")


def _plain(value, longest: int) -> str:
    """Text the service sent, as one short line ("" for anything else)."""
    text = " ".join(value.split()) if isinstance(value, str) else ""
    return text[:longest] if text.isprintable() else ""


def _team_view(answer: dict) -> dict:
    """GET /api/team's answer as the page uses it: {"ok", "team", "invites"}.
    `team` is None for someone in no team. Names and addresses are the
    service's, as text; ids are checked before they are ever sent back."""
    raw = answer.get("team") if isinstance(answer.get("team"), dict) else None
    team = None
    if raw and isinstance(raw.get("id"), str) and _TEAM_ID.fullmatch(raw["id"]):
        you = raw.get("you") if isinstance(raw.get("you"), dict) else {}
        members = []
        for m in raw.get("members") if isinstance(raw.get("members"), list) else []:
            if isinstance(m, dict) and isinstance(m.get("user_id"), str) and _USER_ID.fullmatch(m["user_id"]):
                members.append({"user_id": m["user_id"], "name": _plain(m.get("name"), 80) or "Someone",
                                "email": _plain(m.get("email"), 254),
                                "role": "owner" if m.get("role") == "owner" else "member",
                                "you": m.get("you") is True})
        invited = [{"email": _plain(i.get("email"), 254)} for i in
                   (raw.get("invited") if isinstance(raw.get("invited"), list) else [])
                   if isinstance(i, dict) and _plain(i.get("email"), 254)]
        most = raw.get("max_members")
        team = {"id": raw["id"], "name": _plain(raw.get("name"), TEAM_NAME_MAX) or "Your team",
                "role": "owner" if raw.get("role") == "owner" else "member",
                "you": {"user_id": you["user_id"] if isinstance(you.get("user_id"), str)
                        and _USER_ID.fullmatch(you["user_id"]) else "",
                        "name": _plain(you.get("name"), 80),
                        "new_recordings": "team" if you.get("new_recordings") == "team" else "me"},
                "members": members[:50], "invited": invited[:50],
                "max_members": most if isinstance(most, int) and not isinstance(most, bool) and 0 < most <= 100 else 10}
    invites = []
    for i in answer.get("invites") if isinstance(answer.get("invites"), list) else []:
        if isinstance(i, dict) and isinstance(i.get("team_id"), str) and _TEAM_ID.fullmatch(i["team_id"]):
            invites.append({"team_id": i["team_id"], "team_name": _plain(i.get("team_name"), TEAM_NAME_MAX) or "A team",
                            "invited_by": _plain(i.get("invited_by"), 80)})
    return {"ok": True, "team": team, "invites": invites[:20]}


def _team(method: str, path: str, body=None) -> dict:
    return _request(method, path, body=body, what="team")


def _team_name(name) -> str:
    name = _plain(name, TEAM_NAME_MAX + 1)
    if not name:
        raise AccountError("Give the team a name.", "bad_name")
    if len(name) > TEAM_NAME_MAX:
        raise AccountError(f"A team's name is at most {TEAM_NAME_MAX} characters.", "bad_name")
    return name


@_answers
def team_get() -> dict:
    """The person's team and the invitations waiting for them (_team_view)."""
    return _team_view(_team("GET", "/api/team"))


@_answers
def team_create(name, your_name="") -> dict:
    """Start a team, with the person as its owner."""
    body = {"name": _team_name(name)}
    if _plain(your_name, 80):
        body["your_name"] = _plain(your_name, 80)
    return _team_view(_team("POST", "/api/team", body))


@_answers
def team_rename(name) -> dict:
    """The owner gives the team a new name."""
    return _team_view(_team("PATCH", "/api/team", {"name": _team_name(name)}))


@_answers
def team_delete(confirm="") -> dict:
    """The owner deletes the team and everything in it, for everyone. Only
    with the word DELETE, which the person typed; without it the service
    says what would go (409 confirm_required), and that is the answer."""
    if not (isinstance(confirm, str) and confirm.strip().upper() == "DELETE"):
        raise AccountError(TYPE_DELETE, "unconfirmed")
    answer = _team("DELETE", "/api/team", {"confirm": "DELETE"})
    if answer.get("deleted") is not True:
        raise AccountError(FAILED)
    return {"ok": True, "team": None, "invites": [], "deleted": True}


@_answers
def team_invite(email) -> dict:
    """The owner invites someone by their address. The person sees it in
    Waffler when they sign in with that address; "emailed" is True when the
    service also emailed them to say so (one from before that says nothing)."""
    email = email.strip().lower() if isinstance(email, str) else ""
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email) or len(email) > 254:
        raise AccountError(BAD_EMAIL, "bad_email")
    answer = _team("POST", "/api/team/invites", {"email": email})
    return {**_team_view(answer), "emailed": answer.get("emailed") is True}


@_answers
def team_cancel_invite(email) -> dict:
    """The owner takes back an invitation still waiting."""
    from urllib.parse import quote
    email = email.strip().lower() if isinstance(email, str) else ""
    if not email or len(email) > 254:
        raise AccountError(BAD_EMAIL, "bad_email")
    return _team_view(_team("DELETE", "/api/team/invites?email=" + quote(email, safe="@")))


@_answers
def team_join(team_id, your_name="") -> dict:
    """Accept an invitation waiting for the signed-in address."""
    if not isinstance(team_id, str) or not _TEAM_ID.fullmatch(team_id):
        raise AccountError(FAILED, "refused")
    body = {"team_id": team_id}
    if _plain(your_name, 80):
        body["your_name"] = _plain(your_name, 80)
    return _team_view(_team("POST", "/api/team/join", body))


@_answers
def team_decline(team_id) -> dict:
    """Say no to an invitation. Answers the team as it is afterwards."""
    if not isinstance(team_id, str) or not _TEAM_ID.fullmatch(team_id):
        raise AccountError(FAILED, "refused")
    _team("POST", "/api/team/decline", {"team_id": team_id})
    return team_get()


@_answers
def team_set(new_recordings=None, name=None) -> dict:
    """The person's own part in the team: "New recordings go to" ("me" or
    "team"), kept by the service so all their devices share it, and the name
    the team knows them by."""
    body = {}
    if new_recordings is not None:
        if new_recordings not in ("me", "team"):
            raise AccountError(FAILED, "bad_value")
        body["new_recordings"] = new_recordings
    if name is not None:
        if not _plain(name, 80):
            raise AccountError("Type your name.", "bad_name")
        body["name"] = _plain(name, 80)
    if not body:
        raise AccountError(FAILED, "refused")
    return _team_view(_team("PUT", "/api/team/me", body))


@_answers
def team_remove(user_id) -> dict:
    """The owner takes someone out of the team."""
    if not isinstance(user_id, str) or not _USER_ID.fullmatch(user_id):
        raise AccountError(FAILED, "refused")
    return _team_view(_team("DELETE", f"/api/team/members/{user_id}"))


@_answers
def team_leave() -> dict:
    """Leave the team. What it holds stays with it."""
    answer = _team("POST", "/api/team/leave")
    if answer.get("left") is not True:
        raise AccountError(FAILED)
    return {"ok": True, "team": None, "invites": [], "left": True}


@_answers
def team_move(note_id, into_team: bool = True) -> dict:
    """Move one of the person's meetings into the team ("add"), or one they
    added back out ("take-back"). The service copies it under a new id and
    deletes it from where it was: {"ok", "id" (the new one), "from"}."""
    if not isinstance(note_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", note_id):
        raise AccountError(FAILED, "refused")
    answer = _team("POST", f"/api/team/meetings/{note_id}/{'add' if into_team else 'take-back'}")
    new = answer.get("id")
    if not isinstance(new, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", new) or new == note_id:
        raise AccountError(FAILED)
    return {"ok": True, "id": new, "from": note_id, "space": "team" if into_team else "own"}


# ── sync (src/meetings/sync.py does the work) ───────────────────────────────

def sync_refusal(status: int | None, detail: str = "", code: str = "", token: str | None = None) -> str:
    """Why a sync round did not go through, as one sentence. A 401 means
    this device was removed from the account: the token (the one the round
    used) is forgotten. With no status, `code` is the sync client's own
    word for why it stopped."""
    if status is None:
        return SYNC_TOO_LARGE if code == "page_too_large" else NO_INTERNET
    if status == 401:
        _signed_out_by_service(token)
        return SIGNED_OUT
    if status == 429:
        return SYNC_TOO_OFTEN
    if status == 402:
        if "writing" in (code or ""):
            return WRITING_CAP
        if code == "month_used":
            return PLUS_MONTH_USED
        return MODEL_CALLS_CAP if code == "model_calls_cap" else detail or OVER_ALLOWANCE
    if status == 403:
        return DISABLED if code == "account_disabled" else FAILED
    if status in (400, 413):
        return detail or FAILED
    if status == 507:
        return SERVER_FULL
    return BUSY if status >= 500 else FAILED
