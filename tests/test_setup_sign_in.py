"""Setup's first step, for someone whose way is their Waffler account.

The two cards offered a download or a key and nothing else: a person who has
Waffler Plus already (a second computer) or came to buy it had to set up one
of those first, and find Settings, Account afterwards. Now a line under the
cards signs them in there: Plus is then ready with no key and no download,
or, while it is on sale, can be bought on the next screen. The page's
decisions are ui/logic.js, run in Node; the whole walk is
scripts/setup_account_pictures.cjs, in a real browser.
"""
import json
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from src import account  # noqa: E402
from _account_fake import FakeAccountServer  # noqa: E402
from test_plus_page import FREE, OLDER, OUT, PLUS  # noqa: E402
from test_ui_logic import code_only, js, needs_node, read  # noqa: E402

EMAIL = "ada@example.com"

OFF = "{ok: true, available: false, signed_in: false}"
PLANS = "[{id: 'monthly', label: '£5.99 a month'}, {id: 'payg', label: '99p an hour, billed monthly'}]"


def acct(state="ended", selling=False, plan="free"):
    return ("{ok: true, available: true, signed_in: true, email: 'ada@example.com', "
            f"plan: '{plan}', plus_until: null, plus_state: '{state}', plus_chosen: false, "
            f"billing: {{selling: {str(selling).lower()}, plans: {PLANS if selling else '[]'}, manage: false}}}}")


def func(name):
    app = code_only(read("app.js"))
    body = app[app.index(f"function {name}("):]
    return body[:body.index("\n}\n")]


def step():
    html = read("index.html")
    start = html.index('<section class="ob-step" id="obStepConnect"')
    return html[start:html.index("</section>", start)]


@needs_node
def test_the_line_under_the_cards():
    assert js(f"L.setupAccountLine({OUT})") == {"text": "Have a Waffler account, or want one?",
                                               "button": "Create account or sign in", "to": "signin"}
    buy = js(f"L.setupAccountLine({acct(selling=True)})")
    assert buy == {"text": "No key and no download:", "button": "See Waffler Plus", "to": "plans"}
    for other in (OFF, "null", "{ok: false}", FREE, acct(), acct(plan="plus", state="ready")):
        assert js(f"L.setupAccountLine({other})") is None, other


@needs_node
def test_where_signing_in_leads():
    go = lambda a, waited=0: js(f"L.setupAfterSignIn({a}, {waited})")  # noqa: E731
    assert go(PLUS) == "plus"
    assert go(acct(plan="plus", state="ready")) == "plus"
    assert go(acct(selling=True)) == "plans"
    assert go(acct()) == "choose", "nothing to buy: back to the cards, signed in"
    # The plan is read a moment after signing in: waited for, but never for long.
    assert go(acct(state="unknown")) == "wait"
    assert go(acct(state="unknown"), 7999) == "wait"
    assert go(acct(state="unknown"), 8000) == "choose"
    assert go(OUT) == "choose"
    assert go(OLDER) == "choose", "an app or service that says no plan state is not waited for"


@needs_node
def test_these_screens_never_let_setup_go_on_and_always_go_back():
    for state in ("signin", "signcode", "signwait", "plans"):
        for way, key in (("", "false"), ("key", "true"), ("local", "true")):
            assert js(f"L.setupConnectDone('{state}', '{way}', {key}, null)") is False, (state, way)
        assert js(f"L.setupCanGoBack('{state}')") is True, state


def test_the_fields_are_the_ones_used_everywhere_and_the_page_still_says_nothing_of_plus():
    html = step()
    for ident in ("obInEmailForm", "obInEmail", "obInSend", "obInCodeForm", "obInCode", "obInSignIn",
                  "obInCodeDesc", "obInResend", "obInOther", "obInError", "obPlans", "obTitlePlans"):
        assert html.count(f'id="{ident}"') == 1, ident
    assert re.search(r'<input type="email" id="obInEmail" class="input"[^>]*autocomplete="email"', html)
    assert re.search(r'id="obInCode"[^>]*inputmode="numeric"[^>]*autocomplete="one-time-code"', html)
    assert "Plus" not in read("index.html")
    assert "signInFlow('obIn'" in code_only(read("account.js"))
    assert 'data-onclick="wizAccountLine()"' in html


def test_no_clipboard_is_read_for_a_key_on_these_screens():
    init = func("wizInitConnect")
    assert "WL.SETUP_ACCOUNT_STATES.includes(sec.dataset.state)" in init
    assert init.index("SETUP_ACCOUNT_STATES") < init.index("startWizClipboardWatch();")


def test_a_payment_made_from_setup_turns_plus_on_there():
    changed = func("wizAccountChanged") if "function wizAccountChanged(" in read("app.js") else \
        code_only(read("app.js")).split("window.wizAccountChanged = ")[1].split("\n};")[0]
    assert "wizShowPlus()" in changed and "'plans'" in changed
    # Signed in from the first step: the last, optional account screen is not shown.
    assert "_wizAccountOffer = WL.accountSetupOffered(acct)" in changed
    page = code_only(read("account.js"))
    assert "drawSetupPlans(s);" in page[page.index("function drawBilling(s)"):], "drawn whenever the account is"
    # Looking at the account from setup redraws the plans too (they came up empty when it only asked).
    assert "window.accountLook = refresh;" in page and "window.accountLook()" in func("wizSignedInHere")


# ── the Python side: what the page waits for just after signing in ───────────

@pytest.fixture
def server(monkeypatch, _isolated_data_dir):
    fake = FakeAccountServer()
    monkeypatch.setenv(account.SERVER_ENV, "https://notes.example.test")
    monkeypatch.setattr(account, "_transport", fake.transport())
    monkeypatch.setattr(account, "_digits", {})
    monkeypatch.setattr(account, "_plan", {})
    fake.has_billing = True
    return fake


@needs_node
@pytest.mark.parametrize("plus, selling, leads", [(True, False, "plus"), (True, True, "plus"),
                                                  (False, True, "plans"), (False, False, "choose")])
def test_the_real_status_goes_from_wait_to_the_right_screen(server, plus, selling, leads):
    server.selling = selling
    assert account.start(EMAIL)["ok"]
    first = account.verify(EMAIL, server.mailbox[EMAIL])
    assert first["ok"]
    if plus:
        server.give_plus(EMAIL)
    go = lambda s: js(f"L.setupAfterSignIn({json.dumps(s)}, 0)")  # noqa: E731
    assert go(first) == "wait", "the plan has not been read yet: nothing is guessed"
    assert account.plan_due() is True, "and it is asked for at the next look"
    assert account.refresh_plan()["ok"]
    assert go(account.status()) == leads


@needs_node
def test_with_no_internet_it_stops_waiting(server):
    account.start(EMAIL)
    account.verify(EMAIL, server.mailbox[EMAIL])
    server.offline = True
    assert account.refresh_plan()["ok"] is False
    assert js(f"L.setupAfterSignIn({json.dumps(account.status())}, 8000)") == "choose"
