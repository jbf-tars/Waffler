"""Waffler Plus bought and managed: what the account service says is on sale
and whether there is a subscription to manage (src/account.py billing_of,
billing), the checkout and the billing portal that open in the person's
browser (checkout, manage), and the Api methods the window calls (app.py
account_checkout, account_manage).

A stand-in for the service answers (tests/_account_fake.py, with billing
switched on); the browser is a list of the addresses it was asked to open.
Nothing here touches the network or opens anything.
"""
import ast
import json
import sys
import threading
import webbrowser
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

import bridge_gate                                    # noqa: E402
from src import account                               # noqa: E402
from _account_fake import FakeAccountServer           # noqa: E402

SERVER = "https://notes.example.test"
EMAIL = "ada@example.com"
PLANS = [{"id": "monthly", "label": "£2.99 a month"}, {"id": "yearly", "label": "£29.99 a year"}]
SELLING = {"selling": True, "plans": PLANS, "manage": False, "renews": None, "sources": []}
NOT_SELLING = {"selling": False, "plans": [], "manage": False, "renews": None, "sources": []}


@pytest.fixture
def server(monkeypatch, _isolated_data_dir):
    fake = FakeAccountServer(contract="new")
    fake.has_billing = True
    monkeypatch.setenv(account.SERVER_ENV, SERVER)
    monkeypatch.setattr(account, "_transport", fake.transport())
    monkeypatch.setattr(account, "_notice", "")
    monkeypatch.setattr(account, "_plan", {})
    monkeypatch.setattr(account, "_paying", {})
    fake.data = _isolated_data_dir
    return fake


@pytest.fixture
def browser(monkeypatch):
    """The default browser: the addresses it was asked to open, in order."""
    opened = []
    monkeypatch.setattr(webbrowser, "open", lambda url, new=0, autoraise=True: opened.append(url) or True)
    return opened


def sign_in(fake, email=EMAIL):
    assert account.start(email)["ok"]
    out = account.verify(email, fake.mailbox[email], "Ada's Mac")
    assert out["ok"], out
    return out


def later(days=30):
    return (datetime.now(timezone.utc) + timedelta(days=days)).isoformat(timespec="seconds")


def token_on_disk(fake):
    return json.loads((fake.data / account.SESSION_FILE).read_text(encoding="utf-8"))["token"]


def answering(monkeypatch, status, body=None, headers=None, text=None):
    """The service, from now on, answers every request with this."""
    def reply(request):
        if text is not None:
            return httpx.Response(status, text=text, headers=headers)
        return httpx.Response(status, json=body, headers=headers)
    monkeypatch.setattr(account, "_transport", httpx.MockTransport(reply))


# ── what the service says: billing_of ───────────────────────────────────────

def test_a_good_answer_is_kept_as_it_was_said():
    assert account.billing_of({"billing": SELLING}) == SELLING
    said = {"selling": False, "plans": [], "manage": True, "renews": False, "sources": ["stripe", "owner"]}
    assert account.billing_of({"billing": said}) == said, "a subscriber can manage it when it is no longer on sale"
    assert account.billing_of({"billing": {**SELLING, "manage": True, "renews": True, "sources": ["stripe"]}}) == {
        **SELLING, "manage": True, "renews": True, "sources": ["stripe"]}


@pytest.mark.parametrize("answer", [
    {}, None, [], "billing", 7,
    {"billing": None}, {"billing": []}, {"billing": "yes"}, {"billing": 1}, {"billing": {}},
    {"billing": {"selling": "true", "plans": PLANS}},                   # only exactly true sells
    {"billing": {"selling": 1, "plans": PLANS}},
    {"billing": {"selling": None, "plans": PLANS}},
    {"billing": {"selling": False, "plans": PLANS}},                    # off: nothing to buy, whatever is listed
    {"billing": {"selling": True}},
    {"billing": {"selling": True, "plans": []}},
    {"billing": {"selling": True, "plans": "monthly"}},
    {"billing": {"selling": True, "plans": {"monthly": "£2.99 a month"}}},
    {"billing": {"selling": True, "plans": [None, 3, "monthly", [], {}]}},
    {"billing": {"selling": True, "plans": [{"id": "monthly"}]}},        # no label: nothing to show
    {"billing": {"selling": True, "plans": [{"label": "£2.99 a month"}]}},
])
def test_anything_else_is_not_selling_and_nothing_to_manage(answer):
    assert account.billing_of(answer) == NOT_SELLING


def test_what_a_pay_as_you_go_month_comes_to_is_kept_in_the_services_words():
    def payg(sent):
        return account.billing_of({"billing": {"selling": False, "payg": sent}}).get("payg")
    day = "2027-01-09T12:00:00+00:00"
    kept = {"so_far": "£0.50", "billed_on": day}
    assert payg({"seconds": 1800, "pence": 50, "most_pence": 1980, "so_far": " £0.50 ", "billed_on": day}) == kept
    assert payg({"so_far": "£0.00", "billed_on": "soon"}) == {"so_far": "£0.00", "billed_on": None}
    for odd in (None, 5, [], {}, {"so_far": 50}, {"so_far": " "}, {"so_far": "x" * 17}):
        assert payg(odd) is None, odd
    assert account.billing_of({"billing": account.billing_of({"billing": {"payg": kept}})})["payg"] == kept


def test_a_payment_that_failed_is_kept_only_when_the_service_says_exactly_so():
    said = {"selling": False, "plans": [], "manage": True, "renews": None, "sources": ["stripe"], "payment_due": True}
    assert account.billing_of({"billing": said}) == said
    assert account.billing_of({"billing": account.billing_of({"billing": said})}) == said
    for odd in (False, None, 1, "true", [], {}):
        assert "payment_due" not in account.billing_of({"billing": {**said, "payment_due": odd}}), odd


def test_only_the_plans_that_can_be_drawn_are_kept():
    odd = [{"id": "Monthly", "label": "upper case id"}, {"id": "a b", "label": "a space"}, {"id": "", "label": "none"},
           {"id": 5, "label": "a number"}, {"id": "../x", "label": "a path"}, {"id": "q" * 33, "label": "too long an id"},
           {"id": "empty", "label": "   "}, {"id": "long", "label": "x" * 41}, {"id": "lines", "label": "one\ntwo"},
           {"id": "tab", "label": "one\ttwo"}, {"id": "number", "label": 2.99}, {"id": "zero", "label": "​"}]
    good = [{"id": "monthly", "label": "£2.99 a month"}, {"id": "yearly", "label": "  £29.99 a year  "}]
    got = account.billing_of({"billing": {"selling": True, "plans": odd[:6] + [good[0]] + odd[6:] + [
        {"id": "monthly", "label": "a second monthly"}, good[1]]}})
    assert got["selling"] is True
    assert got["plans"] == [good[0], {"id": "yearly", "label": "£29.99 a year"}], "odd ones left out, words trimmed"
    assert account.billing_of({"billing": {"selling": True, "plans": odd}}) == NOT_SELLING, "no plan left: not selling"
    many = [{"id": f"plan{n}", "label": f"Plan {n}"} for n in range(9)]
    assert [p["id"] for p in account.billing_of({"billing": {"selling": True, "plans": many}})["plans"]] == [
        "plan0", "plan1", "plan2", "plan3"], "as many as the window draws"
    assert len("x" * account.BILLING_LABEL_MAX) == 40 and account.billing_of(
        {"billing": {"selling": True, "plans": [{"id": "ok", "label": "x" * 40}]}})["selling"] is True


def test_manage_renews_and_sources_are_read_strictly():
    def read(**said):
        return account.billing_of({"billing": {"selling": False, **said}})
    assert read(manage=True)["manage"] is True
    for odd in ("yes", "true", 1, None, [], {}):
        assert read(manage=odd)["manage"] is False, odd
    assert (read(renews=True)["renews"], read(renews=False)["renews"]) == (True, False)
    for odd in ("true", "false", 0, 1, None, [], "yes"):
        assert read(renews=odd)["renews"] is None, odd
    assert read(sources=["owner", "stripe", "apple"])["sources"] == ["owner", "stripe", "apple"]
    assert read(sources=["stripe", "Apple!", 5, "a" * 30, "", "has space", None])["sources"] == ["stripe"]
    assert read(sources="stripe")["sources"] == [] and read(sources=None)["sources"] == []
    assert len(read(sources=[f"s{n}" for n in range(20)])["sources"]) == 8


# ── kept with the plan, and passed to the window in the status ──────────────

def test_the_status_says_what_the_service_last_said_for_the_session_that_asked(server):
    sign_in(server)
    assert account.status()["billing"] == NOT_SELLING, "not asked yet: nothing is offered"
    server.selling = True
    assert account.refresh_plan()["ok"]
    assert account.status()["billing"] == SELLING and account.status()["plan"] == "free"
    before = len(server.requests)
    account.status()
    account.billing()
    assert len(server.requests) == before, "read from this computer: nothing is contacted"
    server.selling = False                                # the owner turns it off; the next read says so
    account.refresh_plan()
    assert account.status()["billing"] == NOT_SELLING
    server.selling = True
    account.refresh_plan()
    sign_in(server, "bob@example.com")                    # another account on this computer
    assert account.status()["billing"] == NOT_SELLING, "never the first account's"
    account.sign_out()
    assert account.status()["billing"] == NOT_SELLING and account.billing() == NOT_SELLING


def test_a_subscriber_can_always_manage_it_but_an_owner_granted_plus_has_nothing_to_manage(server):
    sign_in(server)
    server.selling = False
    server.subscribe(EMAIL, later(33), renews=True)
    account.refresh_plan()
    assert account.status()["billing"] == {"selling": False, "plans": [], "manage": True, "renews": True,
                                           "sources": ["stripe"]}
    server.cancel_subscription(EMAIL)
    account.refresh_plan()
    assert account.status()["billing"]["manage"] is True and account.status()["billing"]["renews"] is False
    sign_in(server, "bob@example.com")
    server.give_plus("bob@example.com", later(60))        # what the owner does by hand
    account.refresh_plan()
    assert account.status()["billing"] == {"selling": False, "plans": [], "manage": False, "renews": None,
                                           "sources": ["owner"]}
    assert account.status()["plan"] == "plus"


def test_an_older_service_says_nothing_of_billing_and_nothing_else_changes(server):
    server.has_billing = False
    until = later()
    server.give_plus(EMAIL, until)
    sign_in(server)
    assert account.refresh_plan() == {"ok": True, "plan": "plus", "plus_until": until}, "the answer is as it was"
    s = account.status()
    assert s["billing"] == NOT_SELLING
    assert (s["plan"], s["plus_until"], s["plus_state"]) == ("plus", until, "ready")
    assert set(s) == {"ok", "available", "signed_in", "email", "device_name", "device_id", "notice", "plan",
                      "plus_until", "plus_state", "plus_chosen", "plus_usage", "billing"}
    server.give_plus("bob@example.com")
    sign_in(server, "bob@example.com")
    assert account.refresh_plan()["plan"] == "plus" and account.status()["billing"] == NOT_SELLING


@pytest.mark.parametrize("billing", [None, [], "on sale", {"selling": "yes"}, {"plans": [1, 2]}])
def test_a_service_that_sends_nonsense_changes_nothing(server, monkeypatch, billing):
    sign_in(server)
    monkeypatch.setattr(account, "_request", lambda *a, **k: {"plan": "free", "billing": billing})
    assert account.refresh_plan() == {"ok": True, "plan": "free", "plus_until": None}
    assert account.status()["billing"] == NOT_SELLING


# ── Get Waffler Plus: the browser is opened on the payment provider's page ──

def test_checkout_asks_for_a_page_for_the_plan_and_opens_it_and_hands_nothing_back(server, browser):
    sign_in(server)
    server.selling = True
    out = account.checkout("monthly")
    assert out == {"ok": True, "opened": True}
    assert browser == [server.checkout_url]
    asked = server.calls("POST", "/account/billing/checkout")
    assert len(asked) == 1 and json.loads(asked[0].body) == {"plan": "monthly"}
    assert asked[0].auth == f"Bearer {token_on_disk(server)}", "signed, as every account call is"
    assert server.checkout_url not in json.dumps(out) and "cs_test" not in json.dumps(out)
    assert account.checkout("yearly")["ok"] and server.checkouts == [{"plan": "monthly"}, {"plan": "yearly"}]
    assert browser == [server.checkout_url] * 2


@pytest.mark.parametrize("refusal, reason, sentence", [
    ((403, "Waffler Plus is not on sale just now.", "selling_off"), "selling_off", "Waffler Plus is not on sale just now."),
    ((409, "This account already has Waffler Plus.", "already_plus"), "already_plus", "This account already has Waffler Plus."),
    ((400, "That plan is not on offer.", "bad_plan"), "refused", "That plan is not on offer."),
    ((429, "That is too many tries. Wait a minute.", "rate_limited", {"Retry-After": "60"}), "too_many",
     "That is too many tries. Wait a minute."),
    ((503, "Payments are down. Try again in a few minutes.", "billing_unavailable", {"Retry-After": "120"}),
     "billing_unavailable", "Payments are down. Try again in a few minutes."),
])
def test_a_refusal_is_the_services_own_sentence_and_nothing_is_opened(server, browser, refusal, reason, sentence):
    sign_in(server)
    server.selling = True
    server.billing_refusals.append(refusal)
    assert account.checkout("monthly") == {"ok": False, "error": sentence, "reason": reason}
    assert browser == []
    assert account.checkout("monthly")["ok"] is True, "the next try goes through: nothing was kept against it"


@pytest.mark.parametrize("status, body, headers, reason, sentence", [
    (403, {"code": "selling_off"}, None, "selling_off", account.SELLING_OFF),
    (409, {"code": "already_plus"}, None, "already_plus", account.ALREADY_PLUS),
    (403, {"code": "account_disabled", "detail": "gone"}, None, "disabled", account.DISABLED),
    (429, {"code": "x"}, {"Retry-After": "300"}, "too_many", "Too many tries. Wait 5 minutes, then try again."),
    (429, {}, None, "too_many", "Too many tries. Wait a minute, then try again."),
    (503, {"code": "billing_unavailable"}, {"Retry-After": "30"}, "billing_unavailable", account.BILLING_BUSY),
    (503, {}, None, "busy", account.BILLING_BUSY),
    (502, {"detail": "Bad Gateway"}, None, "busy", account.BILLING_BUSY),
    (404, {"detail": "Not Found"}, None, "refused", account.FAILED),        # a service without the route
    (405, {"detail": "Method Not Allowed"}, None, "refused", account.FAILED),
    (422, {"detail": [{"loc": ["body", "plan"], "msg": "field required"}]}, None, "refused", account.FAILED),
    (418, {"detail": "A sentence with a word.", "code": "teapot"}, None, "refused", "A sentence with a word."),
    (400, {"detail": "x" * 400, "code": "bad_plan"}, None, "refused", account.FAILED),   # too long to show
    (400, {"detail": "   ", "code": "bad_plan"}, None, "refused", account.FAILED),
    (400, {"detail": ["not", "a", "sentence"], "code": "bad_plan"}, None, "refused", account.FAILED),
])
def test_a_refusal_without_a_sentence_of_its_own_gets_one_here(server, browser, monkeypatch, status, body, headers,
                                                               reason, sentence):
    sign_in(server)
    answering(monkeypatch, status, body, headers)
    for call in (lambda: account.checkout("monthly"), account.manage):
        assert call() == {"ok": False, "error": sentence, "reason": reason}
    assert browser == []


@pytest.mark.parametrize("text", ["<html>gateway</html>", "", "not json"])
def test_an_answer_that_is_not_json_opens_nothing(server, browser, monkeypatch, text):
    sign_in(server)
    answering(monkeypatch, 200, text=text)
    assert account.checkout("monthly") == {"ok": False, "error": account.FAILED, "reason": "failed"}
    answering(monkeypatch, 502, text=text)
    assert account.manage() == {"ok": False, "error": account.BILLING_BUSY, "reason": "busy"}
    assert browser == []


def test_signed_out_by_the_service_is_the_same_as_for_every_signed_call(server, browser):
    sign_in(server)
    server.selling = True
    server.sessions.clear()                               # the service no longer knows this device
    out = account.checkout("monthly")
    assert out == {"ok": False, "error": account.SIGNED_OUT, "reason": "signed_out"}
    s = account.status()
    assert s["signed_in"] is False and s["notice"] == account.SIGNED_OUT and s["billing"] == NOT_SELLING
    assert account.manage()["reason"] == "signed_out" and browser == []


def test_no_internet_is_said_and_nothing_is_opened(server, browser):
    sign_in(server)
    server.selling = True
    server.offline = True
    assert account.checkout("monthly") == {"ok": False, "error": account.NO_INTERNET, "reason": "offline"}
    assert account.manage() == {"ok": False, "error": account.NO_INTERNET, "reason": "offline"}
    assert browser == []


@pytest.mark.parametrize("plan", ["", None, 5, ["monthly"], {"id": "monthly"}, "Monthly", "month ly", "../account",
                                  "a" * 33, "monthly\n", "-monthly", "mönthly", " monthly"])
def test_a_plan_that_is_not_an_id_never_reaches_the_service(server, browser, plan):
    sign_in(server)
    server.selling = True
    assert account.checkout(plan) == {"ok": False, "error": account.FAILED, "reason": "refused"}
    assert server.calls("POST", "/account/billing/checkout") == [] and browser == []


def test_a_plan_the_service_does_not_know_is_its_refusal(server, browser):
    sign_in(server)
    server.selling = True
    assert account.checkout("lifetime") == {"ok": False, "error": "Choose one of the plans on offer.",
                                            "reason": "refused"}
    assert browser == []


def test_checkout_and_manage_need_a_service_and_a_session(server, browser, monkeypatch):
    for out in (account.checkout("monthly"), account.manage()):
        assert out == {"ok": False, "error": account.NOT_SIGNED_IN, "reason": "signed_out"}
    assert server.requests == [], "signed out: nothing is sent"
    monkeypatch.delenv(account.SERVER_ENV)
    for out in (account.checkout("monthly"), account.checkout("x y"), account.manage()):
        assert out == {"ok": False, "error": account.NOT_AVAILABLE, "reason": "unavailable"}
    assert browser == []


# ── Manage subscription: the billing portal ─────────────────────────────────

def test_manage_opens_the_billing_portal_for_a_subscription(server, browser):
    sign_in(server)
    server.subscribe(EMAIL, later(), renews=True)
    out = account.manage()
    assert out == {"ok": True, "opened": True}
    assert browser == [server.portal_url] and server.portals == 1
    asked = server.calls("POST", "/account/billing/portal")
    assert len(asked) == 1 and asked[0].body == b"", "no body"
    assert asked[0].auth == f"Bearer {token_on_disk(server)}"
    assert server.portal_url not in json.dumps(out)


def test_manage_with_no_subscription_says_so_and_the_plan_is_read_again(server, browser):
    sign_in(server)
    account.refresh_plan()
    assert account.plan_due() is False
    assert account.manage() == {"ok": False, "error": "This account has no subscription to manage.",
                                "reason": "no_subscription"}
    assert browser == [] and account.plan_due() is True, "the button was out of date: the account is read again"


def test_manage_refusals_for_an_outage_and_too_many(server, browser):
    sign_in(server)
    server.subscribe(EMAIL, later())
    server.billing_refusals += [(503, "Payments are down.", "billing_unavailable", {"Retry-After": "90"}),
                                (429, "Wait a minute.", "rate_limited", {"Retry-After": "60"}), None]
    assert account.manage() == {"ok": False, "error": "Payments are down.", "reason": "billing_unavailable"}
    assert account.manage() == {"ok": False, "error": "Wait a minute.", "reason": "too_many"}
    assert browser == []
    assert account.manage()["ok"] is True and browser == [server.portal_url]


# ── only a payment provider's page is ever opened ───────────────────────────

GOOD = ["https://checkout.stripe.com/c/pay/cs_live_a1B2c3#fidkdWxOYHwnPyd1blpxYHZxWjA0",
        "https://billing.stripe.com/p/session/live_YWNjdF8x", "https://stripe.com/", "https://link.com/x",
        "https://pay.link.com/x?y=1", "HTTPS://Checkout.Stripe.COM/x", "https://checkout.stripe.com:443/x"]
BAD = ["http://checkout.stripe.com/c/pay/x",                         # not encrypted
       "https://stripe.com.evil.example/",                           # a lookalike: it only starts the same
       "https://stripe.com.evil.example/checkout.stripe.com",
       "https://checkout.stripe.com.evil.example/c/pay/x",
       "https://evilstripe.com/", "https://notstripe.com/", "https://stripe.co/", "https://stripe.com.cn/",
       "https://xlink.com/", "https://link.com.evil.example/", "https://linkcom.evil.example/",
       "https://checkout.stripe.com@evil.example/",                  # the name before the @ is a login, not the host
       "https://stripe.com:pw@evil.example/", "https://user:pw@checkout.stripe.com/", "https://user@stripe.com/",
       "https://@stripe.com/",
       "https://evil.example\\@checkout.stripe.com/",                # a backslash: browsers and parsers disagree
       "https://evil.example/\\@stripe.com/", "https://evil.example#@stripe.com/",
       'https://checkout.stripe.com/x"y', 'https://checkout.stripe.com/"; do shell script "x', "https://checkout.stripe.com/<x>",
       "https://checkout.stripe.com/x`y",                           # nothing a script that opens addresses could misread
       "https://checkout.stripe.com:8443/", "https://checkout.stripe.com:80/", "https://checkout.stripe.com:abc/",
       "https://checkout.stripe.com./", "https://.stripe.com/",
       "https://example.com/", "https://account.wafflerai.com/connect/x/mcp", "https://127.0.0.1/", "https://[::1]/",
       "ftp://checkout.stripe.com/", "javascript:alert(1)", "data:text/html,x", "file:///etc/passwd",
       "//checkout.stripe.com/x", "checkout.stripe.com/x", "/c/pay/x", "https:checkout.stripe.com", "https:///x",
       " https://checkout.stripe.com/", "https://checkout.stripe.com/ x", "https://checkout.stripe.com/\n",
       "https://checkout.stripe.com/\t", "https://checkout.stripe.com/\x00", "https://checkout.stripe.com/\x7f",
       "https://checkoüt.stripe.com/", "https://checkout.stripe.com/é", "https://xn--stripe-9ua.com/",
       "https://" + "a" * 5000 + ".stripe.com/", "https://checkout.stripe.com/" + "a" * 5000]


@pytest.mark.parametrize("url", GOOD)
def test_a_page_of_the_payment_provider_is_opened_exactly_as_given(server, browser, url):
    sign_in(server)
    server.selling = True
    server.subscribe("someone@example.com", later())      # (the portal below is for this account)
    server.subscriptions[EMAIL] = True
    server.checkout_url = server.portal_url = url
    assert account.checkout("monthly") == {"ok": True, "opened": True}
    assert account.manage() == {"ok": True, "opened": True}
    assert browser == [url, url]


@pytest.mark.parametrize("url", BAD)
def test_any_other_page_is_refused_and_nothing_is_opened(server, browser, url):
    sign_in(server)
    server.selling = True
    server.subscriptions[EMAIL] = True
    server.checkout_url = server.portal_url = url
    for out in (account.checkout("monthly"), account.manage()):
        assert out == {"ok": False, "error": account.BAD_PAY_LINK, "reason": "bad_link"}
    assert browser == []
    assert not account._paying, "no page was opened, so the plan is not read as if one had been"


@pytest.mark.parametrize("answer", [{}, {"url": ""}, {"url": None}, {"url": 5}, {"url": ["https://stripe.com/"]},
                                    {"link": "https://stripe.com/"}, {"url": {"href": "https://stripe.com/"}}])
def test_an_answer_with_no_address_opens_nothing(server, browser, monkeypatch, answer):
    sign_in(server)
    answering(monkeypatch, 200, answer)
    for out in (account.checkout("monthly"), account.manage()):
        assert out == {"ok": False, "error": account.FAILED, "reason": "failed"}
    assert browser == []


def test_a_browser_that_will_not_open_is_said_plainly(server, monkeypatch):
    sign_in(server)
    server.selling = True
    monkeypatch.setattr(webbrowser, "open", lambda *a, **k: False)
    assert account.checkout("monthly") == {"ok": False, "error": account.NO_BROWSER, "reason": "no_browser"}

    def boom(*a, **k):
        raise webbrowser.Error("could not locate runnable browser")
    monkeypatch.setattr(webbrowser, "open", boom)
    assert account.checkout("monthly") == {"ok": False, "error": account.NO_BROWSER, "reason": "no_browser"}
    assert account._paying == {}, "nothing was opened, so nothing is waited for"
    assert "browser" in account.NO_BROWSER and account.NO_BROWSER.endswith(".")


# ── back from the browser: the plan is read again, often, for a while ───────

def test_after_a_page_is_opened_the_plan_is_asked_for_every_ten_seconds_for_ten_minutes(server, browser, monkeypatch):
    sign_in(server)
    server.selling = True
    assert account.plan_due() is True
    account.refresh_plan()
    assert account.plan_due() is False, "read just now: not again for five minutes"
    assert account.checkout("monthly")["ok"]
    clock = account.time.monotonic()
    at = lambda seconds: monkeypatch.setattr(account.time, "monotonic", lambda: clock + seconds)   # noqa: E731
    at(5)
    assert account.plan_due() is False, "read five seconds ago"
    at(11)
    assert account.plan_due() is True, "ten seconds is enough while the browser is likely to be open"
    at(14)
    assert account.plan_due() is False, "one asker at a time"
    at(22)
    assert account.plan_due() is True
    at(300)
    assert account.plan_due() is True
    at(589)
    assert account.plan_due() is True, "still inside the ten minutes"
    at(595)
    assert account.plan_due() is False
    at(650)                                               # the ten minutes are over: every five minutes again
    assert account.plan_due() is False
    at(890)                                               # just past the five minutes: float clocks (Windows) can make 889 - 589 a hair under 300
    assert account.plan_due() is True
    assert account.PAYING_WINDOW_S == 600 and account.PAYING_MAX_AGE_S == 10 and account.PLAN_MAX_AGE_S == 300


def test_managing_it_starts_the_same_short_while(server, browser, monkeypatch):
    sign_in(server)
    server.subscribe(EMAIL, later())
    account.refresh_plan()
    assert account.manage()["ok"]
    clock = account.time.monotonic()
    monkeypatch.setattr(account.time, "monotonic", lambda: clock + 12)
    assert account.plan_due() is True


def test_the_quick_reads_belong_to_the_session_that_opened_the_page(server, browser, monkeypatch):
    sign_in(server)
    server.selling = True
    account.checkout("monthly")
    sign_in(server, "bob@example.com")
    account.refresh_plan()
    clock = account.time.monotonic()
    monkeypatch.setattr(account.time, "monotonic", lambda: clock + 12)
    assert account.plan_due() is False, "another account: back to every five minutes"
    account.sign_out()
    assert account.plan_due() is False, "signed out: nothing to ask"


def test_a_refusal_that_shows_this_computer_is_out_of_date_has_the_plan_read_again(server, browser):
    sign_in(server)
    server.selling = True
    account.refresh_plan()
    assert account.status()["billing"]["selling"] is True and account.plan_due() is False
    server.selling = False                                # switched off since: the button was out of date
    assert account.checkout("monthly")["reason"] == "selling_off"
    assert account.plan_due() is True
    account.refresh_plan()
    assert account.status()["billing"] == NOT_SELLING
    server.selling = True
    account.refresh_plan()
    server.give_plus(EMAIL, later())                      # bought on another computer a minute ago
    assert account.plan_due() is False
    assert account.checkout("yearly") == {"ok": False, "error": "This account already has Waffler Plus.",
                                          "reason": "already_plus"}
    assert account.plan_due() is True and account.status()["plan"] == "free"
    account.refresh_plan()
    assert account.status()["plan"] == "plus", "and the window then shows it"
    assert browser == []


def test_a_checkout_that_was_not_made_does_not_make_the_plan_read_more_often(server, browser, monkeypatch):
    sign_in(server)
    server.selling = True
    account.refresh_plan()
    server.billing_refusals.append((503, "Payments are down.", "billing_unavailable"))
    assert account.checkout("monthly")["ok"] is False
    clock = account.time.monotonic()
    monkeypatch.setattr(account.time, "monotonic", lambda: clock + 12)
    assert account.plan_due() is False


# ── the Api the window calls (app.py), as it is written ─────────────────────

@pytest.fixture
def api(server, browser):
    tree = ast.parse((ROOT / "app.py").read_text(encoding="utf-8"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "Api")
    names = ("account_status", "account_checkout", "account_manage")
    methods = [n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name in names]
    assert [n.name for n in methods] == list(names), "app.py Api account methods moved"
    helper_names = ("_account_mod", "_account_sync_state", "_account_call", "_account_plan_soon", "_account_changed")
    helpers = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in helper_names]
    assert {n.name for n in helpers} == set(helper_names)
    logged, redraws = [], []

    class Now:                                            # a thread that has already run
        def __init__(self, target, **kw):
            self.target = target

        def start(self):
            self.target()
    ns = {"_log_to_file": lambda msg: (logged.append(msg), print(msg)), "_meetings": None,
          "_post_js": lambda code: redraws.append(code),
          "threading": type("T", (), {"Thread": Now, "Event": threading.Event})}
    exec(compile(ast.Module(helpers + methods, []), "<app.py account>", "exec"), ns)
    Api = type("Api", (), {**{n: ns[n] for n in names}, "_load_settings_file": lambda self: {}})
    out = Api()
    out.logged, out.redraws, out.ns = logged, redraws, ns
    return out


def test_the_api_buys_and_manages_and_never_returns_or_logs_the_address_or_the_token(api, server, browser, capsys):
    sign_in(server)
    server.selling = True
    token = token_on_disk(server)
    answers = [api.account_checkout("monthly")]
    server.subscribe(EMAIL, later())
    answers += [api.account_manage(), api.account_checkout("yearly"), api.account_checkout("../x")]
    assert answers[0] == {"ok": True, "opened": True} and answers[1] == {"ok": True, "opened": True}
    assert answers[2]["reason"] == "already_plus" and answers[3]["reason"] == "refused"
    assert browser == [server.checkout_url, server.portal_url]
    printed = capsys.readouterr()
    everything = "\n".join(api.logged) + json.dumps(answers) + printed.out + printed.err
    for secret in (server.checkout_url, server.portal_url, token, "cs_test_", "fidkdWx", "test_YWNj", "natter_"):
        assert secret not in everything, secret
    assert "[account] checkout: ok" in api.logged and "[account] manage: ok" in api.logged
    assert "[account] checkout: refused (already_plus)" in api.logged
    assert "[account] checkout: refused (refused)" in api.logged


def test_the_api_never_raises_even_when_the_module_does(api, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("https://checkout.stripe.com/c/pay/cs_live_secret natter_token")
    monkeypatch.setattr(account, "checkout", boom)
    monkeypatch.setattr(account, "manage", boom)
    for out in (api.account_checkout("monthly"), api.account_manage()):
        assert out["ok"] is False and out["error"] == account.FAILED
    assert "cs_live_secret" not in "\n".join(api.logged) and "natter_" not in "\n".join(api.logged)


def test_a_change_in_what_is_on_sale_redraws_the_page_though_the_plan_is_the_same(api, server):
    sign_in(server)
    server.selling = True
    first = api.account_status()
    assert first["plan"] == "free" and first["billing"] == NOT_SELLING, "what this computer knew when it was asked"
    assert len(api.redraws) == 1, "asked, and now on sale: the page is told to redraw"
    assert api.account_status()["billing"] == SELLING and len(server.calls("GET", "/account")) == 1
    account._plan.pop("asked")                            # five minutes later
    server.selling = True
    api.account_status()
    assert len(server.calls("GET", "/account")) == 2 and len(api.redraws) == 1, "nothing changed: no redraw"
    account._plan.pop("asked")
    server.selling = False                                # the plan is the same; the owner switched it off
    api.account_status()
    assert len(api.redraws) == 2 and api.account_status()["billing"] == NOT_SELLING
    account._plan.pop("asked")
    server.subscribe(EMAIL, later(), renews=False)        # cancelled in the portal: the plan is the same again
    api.account_status()
    api.account_status()
    assert len(api.redraws) >= 3 and api.account_status()["billing"]["renews"] is False


def test_the_window_may_call_both_and_nothing_else_was_let_in():
    assert {"account_checkout", "account_manage"} <= bridge_gate.ALLOWED
    app_py = (ROOT / "app.py").read_text(encoding="utf-8")
    for name, call in (("account_checkout", '_account_call("checkout", plan)'), ("account_manage", '_account_call("manage")')):
        body = app_py[app_py.index(f"    def {name}("):]
        body = body[:body.index("\n    def ")]
        assert call in body and "_log_to_file" not in body and "webbrowser" not in body, name


def test_what_a_plan_means_comes_through_when_the_service_says_it_and_only_as_plain_words():
    def note(value):
        row = {"id": "payg", "label": "99p an hour, billed monthly", "note": value}
        return account.billing_of({"billing": {"selling": True, "plans": [row]}})["plans"][0].get("note")
    assert note("  A 30-minute meeting is about 50p. ") == "A 30-minute meeting is about 50p."
    assert note("x" * 200) == "x" * 200
    for odd in (None, "", "  ", 3, ["a"], {"a": 1}, "x" * 201, "two\nlines", "bell\x07"):
        assert note(odd) is None, odd


# ── what was bought here is what runs here ──────────────────────────────────

def test_a_plus_bought_from_this_computer_is_known_once_even_after_a_restart(server, browser, monkeypatch):
    sign_in(server)
    server.selling = True
    account.refresh_plan()
    assert not account.bought_here()
    assert account.checkout("monthly")["ok"]
    account.refresh_plan()
    assert not account.bought_here(), "not paid yet"
    monkeypatch.setattr(account, "_plan", {})                   # Waffler was closed while they paid
    monkeypatch.setattr(account, "_paying", {})
    server.give_plus(EMAIL)
    account.refresh_plan()
    assert account.bought_here() and account.status()["signed_in"]
    account.bought_done()
    assert not account.bought_here(), "once: what they choose afterwards stays"
    assert "buying" not in json.loads((server.data / account.SESSION_FILE).read_text(encoding="utf-8"))
    assert token_on_disk(server) and account.refresh_plan()["plan"] == "plus", "still signed in"


def test_a_plus_that_was_not_bought_here_changes_nothing(server, browser, monkeypatch):
    sign_in(server)
    server.selling = True
    server.give_plus(EMAIL)                                     # given by hand, or bought on another computer
    account.refresh_plan()
    assert not account.bought_here()
    monkeypatch.setattr(webbrowser, "open", lambda *a, **k: False)
    account.checkout("monthly")                                 # no page was opened
    assert not account.bought_here()
    s = json.loads((server.data / account.SESSION_FILE).read_text(encoding="utf-8"))
    for since in (account.time.time() - account.BUYING_KEPT_S - 1, account.time.time() + 3600, "soon", True, None):
        account._write_session({**s, "buying": since})
        assert not account.bought_here(), since
    account._write_session({**s, "buying": account.time.time()})
    assert account.bought_here()
    account.sign_out()
    assert not account.bought_here()
