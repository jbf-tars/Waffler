"""Settings, Account: the one row that buys Waffler Plus, or manages the
subscription, and the plan line that says when it renews or ends
(ui/account.js drawBilling, ui/logic.js accountBillingView, accountPlanLine).

The decisions are functions in ui/logic.js and run in Node. The row itself
is drawn by the real ui/account.js, run in Node against a small stand-in for
the page, a stand-in for the Python bridge, and a clock that is moved by hand:
what a click asks Python, what the row says while the browser is open, when
the window looks at the account again, and when it stops.
"""
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))

from test_ui_logic import NODE, code_only, js, needs_node, read  # noqa: E402

NOW = "Date.parse('2026-12-11T12:00:00.000+00:00')"
PLANS = "[{id: 'monthly', label: '£2.99 a month'}, {id: 'yearly', label: '£29.99 a year'}]"
BASE = "ok: true, available: true, signed_in: true, email: 'ada@example.com'"
FREE = f"{{{BASE}, plan: 'free', plus_until: null, plus_state: 'ended', plus_chosen: false}}"
SELLING = FREE[:-1] + f", billing: {{selling: true, plans: {PLANS}, manage: false, renews: null, sources: []}}}}"
OFF = FREE[:-1] + ", billing: {selling: false, plans: [], manage: false, renews: null, sources: []}}"
OLDER = f"{{{BASE}}}"
PLUS = f"{{{BASE}, plan: 'plus', plus_until: '2027-01-12T12:00:00+00:00', plus_state: 'ready', plus_chosen: false"
RENEWS = PLUS + ", billing: {selling: false, plans: [], manage: true, renews: true, sources: ['stripe']}}"
CANCELLED = PLUS + ", billing: {selling: false, plans: [], manage: true, renews: false, sources: ['stripe']}}"
OWNER = PLUS + f", billing: {{selling: true, plans: {PLANS}, manage: false, renews: null, sources: ['owner']}}}}"
OUT = f"{{ok: true, available: true, signed_in: false, billing: {{selling: true, plans: {PLANS}, manage: true}}}}"

BUY_TEXT = "No setup. Speech and AI on Waffler’s service, up to 10 hours a month. For Mac and Windows, not iPhone."
WAITING_TEXT = "Finish in your browser. Waffler Plus shows here once it’s paid."
MANAGE_TEXT = "Update your card or cancel, in your browser."


def view(acct, waiting="null"):
    return js(f"L.accountBillingView({acct}, {waiting}, {NOW})")


# ── what the row offers (logic.js) ──────────────────────────────────────────

@needs_node
def test_a_free_account_the_service_sells_to_is_offered_each_plan_in_the_services_words():
    v = view(SELLING)
    assert v == {"kind": "buy", "title": "Waffler Plus", "text": BUY_TEXT, "buttons": [
        {"id": "monthly", "label": "£2.99 a month", "aria": "Get Waffler Plus, £2.99 a month"},
        {"id": "yearly", "label": "£29.99 a year", "aria": "Get Waffler Plus, £29.99 a year"}]}
    # 20, not 14: where it works (not on the iPhone) is said before anyone pays.
    assert len(BUY_TEXT.split()) <= 20 and "—" not in BUY_TEXT and "–" not in BUY_TEXT


@needs_node
def test_the_words_on_the_buttons_are_the_services_never_the_pages():
    other = SELLING.replace("£2.99 a month", "€3 monthly").replace("£29.99 a year", "  Pay once a year  ")
    assert [b["label"] for b in view(other)["buttons"]] == ["€3 monthly", "Pay once a year"]
    one = SELLING.replace(PLANS, "[{id: 'lifetime', label: '£99, once'}]")
    assert [(b["id"], b["label"]) for b in view(one)["buttons"]] == [("lifetime", "£99, once")]
    for src in ("logic.js", "account.js"):
        code = code_only(read(src))
        assert not re.search(r"[£€]|\bUSD\b|\bGBP\b|\bEUR\b", code), f"{src} writes a price"
    assert "£" not in read("index.html")


@needs_node
@pytest.mark.parametrize("acct", [
    OFF, OLDER, "null", "undefined", "{ok: false, error: 'x'}",
    FREE,                                                                   # no billing at all
    FREE[:-1] + ", billing: null}", FREE[:-1] + ", billing: []}", FREE[:-1] + ", billing: 'on sale'}",
    FREE[:-1] + ", billing: {}}",
    FREE[:-1] + f", billing: {{selling: 'true', plans: {PLANS}}}}}",         # only exactly true sells
    FREE[:-1] + f", billing: {{selling: 1, plans: {PLANS}}}}}",
    FREE[:-1] + ", billing: {selling: true}}",
    FREE[:-1] + ", billing: {selling: true, plans: []}}",
    FREE[:-1] + ", billing: {selling: true, plans: 'monthly'}}",
    FREE[:-1] + ", billing: {selling: true, plans: [null, 3, 'x', {}, {id: 'monthly'}, {label: 'x'}]}}",
    FREE[:-1] + ", billing: {selling: true, plans: [{id: 'Monthly', label: 'x'}, {id: 'a b', label: 'x'}, "
                "{id: 'ok', label: '   '}, {id: 'ok', label: '" + "x" * 41 + "'}]}}",
    OUT,                                                                    # signed out: nothing, however it is told
    "{ok: true, available: false, signed_in: false, billing: {selling: true, plans: " + PLANS + "}}",
    OWNER,                                                                  # has Plus, nothing to manage: no button
    OWNER.replace("manage: false", "manage: 'yes'"),
])
def test_no_row_unless_the_service_is_selling_or_there_is_a_subscription(acct):
    assert view(acct) is None
    assert view(acct, "'checkout'") is None and view(acct, "'portal'") is None


@needs_node
def test_at_most_four_plans_and_never_one_twice():
    many = "[" + ", ".join(f"{{id: 'p{n}', label: 'Plan {n}'}}" for n in range(9)) + "]"
    assert [b["id"] for b in view(SELLING.replace(PLANS, many))["buttons"]] == ["p0", "p1", "p2", "p3"]
    twice = "[{id: 'monthly', label: 'One'}, {id: 'monthly', label: 'Two'}, {id: 'yearly', label: 'Three'}]"
    assert [b["label"] for b in view(SELLING.replace(PLANS, twice))["buttons"]] == ["One", "Three"]


@needs_node
def test_a_subscription_is_managed_whether_or_not_plus_is_on_sale():
    for acct in (RENEWS, RENEWS.replace("selling: false", "selling: true"),
                 RENEWS.replace("renews: true", "renews: null")):
        assert view(acct) == {"kind": "manage", "title": "Waffler Plus", "text": MANAGE_TEXT, "buttons": [
            {"id": "manage", "label": "Manage subscription", "aria": "Manage subscription"}]}
    # A free account that still has a subscription to manage is offered that, not a second purchase.
    lapsed = FREE[:-1] + f", billing: {{selling: true, plans: {PLANS}, manage: true, renews: true}}}}"
    assert view(lapsed)["kind"] == "manage" and len(view(lapsed)["buttons"]) == 1


@needs_node
def test_a_cancelled_subscription_says_when_it_ends():
    v = view(CANCELLED)
    assert v["kind"] == "manage" and v["text"] == "Cancelled. Waffler Plus ends on 12 Jan."
    assert v["buttons"][0]["label"] == "Manage subscription"
    far = CANCELLED.replace("2027-01-12T12:00:00+00:00", "2028-03-05T12:00:00+00:00")
    assert view(far)["text"] == "Cancelled. Waffler Plus ends on 5 Mar 2028."
    for odd in ("null", "'soon'"):
        got = view(CANCELLED.replace("'2027-01-12T12:00:00+00:00'", odd))
        assert got["text"] == "Cancelled. Waffler Plus will not renew."


@needs_node
def test_while_the_browser_is_open_the_row_says_so_and_keeps_its_buttons():
    waiting = view(SELLING, "'checkout'")
    assert waiting["text"] == WAITING_TEXT and waiting["buttons"] == view(SELLING)["buttons"]
    assert view(SELLING, "'portal'")["text"] == BUY_TEXT, "the other kind of wait is not this row's"
    opened = view(RENEWS, "'portal'")
    assert opened["text"] == "Opened in your browser. Changes show here when you come back."
    assert opened["buttons"] == view(RENEWS)["buttons"]
    assert view(CANCELLED, "'portal'")["text"] == opened["text"]
    assert view(RENEWS, "'checkout'")["text"] == MANAGE_TEXT
    assert "Waffler Plus shows here once it’s paid" in WAITING_TEXT


# ── the plan line ───────────────────────────────────────────────────────────

@needs_node
def test_the_plan_line_says_when_a_plus_that_renews_renews_and_when_any_other_ends():
    def line(acct):
        return js(f"L.accountPlanLine({acct}, {NOW})")
    assert line(RENEWS) == "Waffler Plus, renews 12 Jan"
    assert line(CANCELLED) == "Waffler Plus until 12 Jan", "cancelled: it ends on that date"
    assert line(OWNER.replace("plus_until: '2027-01-12T12:00:00+00:00'", "plus_until: '2027-01-31T12:00:00+00:00'")) \
        == "Waffler Plus until 31 Jan"
    assert line(OWNER) == "Waffler Plus until 12 Jan"
    assert line(OWNER.replace("plus_until: '2027-01-12T12:00:00+00:00'", "plus_until: null")) == "Waffler Plus"
    assert line(RENEWS.replace("renews: true", "renews: null")) == "Waffler Plus until 12 Jan"
    assert line(RENEWS.replace("renews: true", "renews: 'yes'")) == "Waffler Plus until 12 Jan", "only true renews"
    assert line(RENEWS.replace("2027-01-12T12:00:00+00:00", "2028-03-05T12:00:00+00:00")) \
        == "Waffler Plus, renews 5 Mar 2028", "more than a year off says which year"
    assert line(RENEWS.replace("'2027-01-12T12:00:00+00:00'", "null")) == "Waffler Plus", "no date: none is made up"
    assert line(RENEWS.replace("'2027-01-12T12:00:00+00:00'", "'soon'")) == "Waffler Plus"
    for acct in (SELLING, OFF, OLDER, "null", OUT, RENEWS.replace("signed_in: true", "signed_in: false")):
        assert line(acct) == "", acct
    assert len(line(RENEWS).split()) <= 9


@needs_node
def test_the_usage_lines_are_as_they_were():
    u = "{seconds: 12600, minutes_limit: 600, chars: 0, chars_limit: 100000}"
    assert js(f"L.accountUsageLines({RENEWS[:-1]}, plus_usage: {u}}})") == ["3 of 10 hours used this month."]
    assert js(f"L.accountUsageLines({SELLING[:-1]}, plus_usage: {u}}})") == [], "a free account has none"


@needs_node
def test_pay_as_you_go_says_what_the_month_comes_to_and_only_for_an_account_on_it():
    u = "plus_usage: {seconds: 12600, minutes_limit: 1200, chars: null, chars_limit: null}"
    paying = RENEWS.replace("sources: ['stripe']",
                            "sources: ['stripe'], payg: {so_far: '£3.47', "
                            "billed_on: '2027-01-09T12:00:00+00:00'}")
    assert js(f"L.accountUsageLines({paying[:-1]}, {u}}}, {NOW})") == [
        "£3.47 so far this month, billed on 9 Jan.", "3 of 20 hours used this month."]
    for odd in ("payg: {so_far: 347}", "payg: {so_far: ''}", "payg: 5", "payg: null"):
        acct = RENEWS.replace("sources: ['stripe']", f"sources: ['stripe'], {odd}")
        assert js(f"L.accountUsageLines({acct[:-1]}, {u}}}, {NOW})") == ["3 of 20 hours used this month."], odd
    no_day = paying.replace("'2027-01-09T12:00:00+00:00'", "null")
    assert js(f"L.accountUsageLines({no_day[:-1]}, {u}}}, {NOW})")[0] == "£3.47 so far this month."


@needs_node
def test_with_pay_as_you_go_on_sale_the_offer_says_both_ways():
    both = SELLING.replace("}]", "}, {id: 'payg', label: '99p an hour, billed monthly'}]")
    v = view(both)
    assert v["text"] == "No setup. Speech and AI on Waffler’s service. For Mac and Windows, not iPhone. Two ways to pay:"
    assert [(w["title"], w["ids"]) for w in v["ways"]] == [("Monthly or yearly", ["monthly", "yearly"]), ("Pay as you go", ["payg"])]
    assert "10 hours" in v["ways"][0]["text"] and "No monthly charge" in v["ways"][1]["text"]
    assert not re.search(r"[£$€\d]p?\d*p?", v["ways"][1]["text"]), "no price is written in the page"
    noted = both.replace("billed monthly'", "billed monthly', note: ' A 30-minute meeting is about 50p. '")
    assert view(noted)["ways"][1]["text"] == "A 30-minute meeting is about 50p.", "the service's own words come first"
    assert view(both.replace("billed monthly'", "billed monthly', note: 'x'.repeat(201)"))["ways"] == v["ways"]
    assert "ways" not in view(SELLING), "one way to pay: as before"
    assert v["buttons"][-1]["label"] == "99p an hour, billed monthly"
    assert view(both, "'checkout'")["text"] == WAITING_TEXT


@needs_node
def test_waiting_for_the_browser_lasts_ten_minutes_and_is_looked_at_every_fifteen_seconds():
    assert js("[L.ACCOUNT_PAY_POLL_MS, L.ACCOUNT_PAY_WAIT_MS]") == [15000, 600000]
    assert js("L.accountPayWaiting(1000, 1000 + 599999)") is True
    assert js("L.accountPayWaiting(1000, 1000 + 600000)") is False
    assert js("L.accountPayWaiting(1000, 1000)") is True
    for since in ("0", "null", "undefined", "'soon'", "NaN", "-5"):
        assert js(f"L.accountPayWaiting({since}, 5000)") is False, since


# ── the row in the page ─────────────────────────────────────────────────────

def test_the_row_is_made_in_the_page_and_taken_away_like_the_plan_line():
    page = code_only(read("account.js"))
    draw = page[page.index("function drawBilling("):]
    draw = draw[:draw.index("\n  }\n")]
    assert "L.accountBillingView(s, paying && paying.kind)" in draw
    assert "row.id = 'acctBilling'" in draw and "row.className = 'row'" in draw, "the row of every sheet"
    assert "if (!v) { if (row) row.remove();" in draw, "no row at all when there is nothing to offer"
    assert "$('acctWho').closest('.sheet').append(row)" in draw, "in the account card"
    # Its choices and buttons are made by the two functions setup's first step uses too.
    assert "planChoices(v, 'acctBillingChoices')" in draw and "billingButtonsOf(v, 'btn-sm ', into)" in draw
    draw += page[page.index("function planChoices("):page.index("function drawSetupPlans(")]
    assert "'btn ' + size" in draw and "'btn-pri'" in draw and "'btn-sec'" in draw, "the buttons every row has"
    assert "div(v.ways ? 'acct-ways' : 'tx-add')" in draw and "buttons = div('tx-add')" in draw, "the choices of a purchase: the class the sign-in fields' rows use"
    assert "button.textContent = b.label" in draw and "innerHTML" not in page, "the services words, as text"
    assert "text.setAttribute('role', 'status')" in draw
    body = page[page.index("function draw(s) {"):page.index("function drawSync()")]
    assert "drawBilling(s);" in body
    html = read("index.html")
    section = html[html.index('<section class="s-sec" id="secAccount"'):html.index("</section>", html.index('id="secAccount"'))]
    assert "acctBilling" not in section and "Plus" not in section, "the page as written has no such row"
    for style in ("style.css", "components.css"):
        assert "acctBilling" not in read(style) and "acct-billing" not in read(style), "no new look: the rows' own"


def test_a_click_asks_python_and_only_python_opens_the_browser():
    page = code_only(read("account.js"))
    assert "billingCall('account_checkout', plan)" in page and "billingCall('account_manage')" in page
    assert "return await call(name, ...args)" in page, "through the page's one way of calling the app"
    assert page.count("open_url") == 1 and "call('open_url', L.BILLING_TERMS.page)" in page, "the terms, and nothing else"
    for banned in ("window.open", "location.href", "location.assign", "<a ", "href"):
        assert banned not in page[page.index("function drawBilling("):], banned
    assert page.count("call('account_status')") == 1, "the page asks for the account in one place"
    assert "window.addEventListener('focus', () => { if (paying) refresh(); });" in page
    assert "L.ACCOUNT_PAY_POLL_MS" in page and "L.accountPayWaiting(" in page


# ── the real account.js, in Node, with a clock moved by hand ────────────────

HARNESS = r"""
const fs = require('fs'), vm = require('vm');
const LOGIC = %(logic)s, ACCOUNT = %(account)s;
const clock = { t: Date.parse('2026-12-11T12:00:00Z') };
class FakeDate extends Date { static now() { return clock.t; } }
const choice = (k) => k.tag === 'button' && k.className !== 'link-btn';   // not the link to the terms
const settle = () => new Promise((r) => setImmediate(r));
const copy = (v) => JSON.parse(JSON.stringify(v));

class El {
  constructor(tag) {
    this.tag = tag; this.kids = []; this.parent = null; this.id = ''; this.className = ''; this.own = '';
    this.hidden = false; this.disabled = false; this.value = ''; this.type = ''; this.placeholder = '';
    this.attrs = {}; this.on = {}; this.dataset = {}; this.style = {};
    const self = this;
    this.classList = {
      contains: (c) => self.className.split(' ').includes(c),
      add: (c) => { if (!self.className.split(' ').includes(c)) self.className = (self.className + ' ' + c).trim(); },
      remove: (c) => { self.className = self.className.split(' ').filter((x) => x && x !== c).join(' '); },
      toggle: (c, want) => { const has = self.className.split(' ').includes(c); (want === undefined ? !has : want) ? self.classList.add(c) : self.classList.remove(c); },
    };
  }
  get textContent() { return this.own + this.kids.map((k) => k.textContent).join(''); }
  set textContent(v) { this.kids.forEach((k) => { k.parent = null; }); this.kids = []; this.own = String(v); }
  get isConnected() { let e = this; while (e.parent) e = e.parent; return e.tag === 'body'; }
  append(...els) { els.forEach((e) => { if (e.parent) e.remove(); e.parent = this; this.kids.push(e); }); }
  prepend(...els) { els.forEach((e) => { if (e.parent) e.remove(); e.parent = this; }); this.kids.unshift(...els); }
  after(e) { if (e.parent) e.remove(); e.parent = this.parent; this.parent.kids.splice(this.parent.kids.indexOf(this) + 1, 0, e); }
  remove() { if (this.parent) this.parent.kids = this.parent.kids.filter((k) => k !== this); this.parent = null; }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; }
  addEventListener(name, fn) { (this.on[name] = this.on[name] || []).push(fn); }
  fire(name) { (this.on[name] || []).forEach((fn) => fn({ target: this, preventDefault() {}, key: '' })); }
  focus() { document.activeElement = this; }
  select() {}
  closest(sel) {
    const cls = sel.replace('.', '');
    for (let e = this; e; e = e.parent) if (e.classList.contains(cls)) return e;
    return null;
  }
  find(id) { if (this.id === id) return this; for (const k of this.kids) { const f = k.find(id); if (f) return f; } return null; }
  all() { return [this].concat(...this.kids.map((k) => k.all())); }
}

async function boot(acct) {
  const body = new El('body');
  const sheet = new El('div'); sheet.className = 'sheet';
  const row = new El('div'); row.className = 'row';
  const main = new El('div'); main.className = 'row-main';
  const who = new El('div'); who.id = 'acctWho'; who.className = 'row-t';
  const sync = new El('div'); sync.className = 'row';
  const scratch = new El('div');
  main.append(who); row.append(main); sheet.append(row, sync); body.append(sheet, scratch);
  const DYNAMIC = new Set(['acctPlan', 'acctBilling', 'acctBillingTitle', 'acctBillingText', 'acctBillingChoices', 'acctBillingTerms', 'acctPlusUse',
    'obPlans']);                    // setup's own copy of the plans: scripts/setup_account_pictures.cjs walks that one
  const doc = {
    activeElement: null,
    getElementById(id) {
      const found = body.find(id);
      if (found || DYNAMIC.has(id)) return found;
      const e = new El('div'); e.id = id; scratch.append(e); return e;
    },
    createElement: (tag) => new El(tag),
    addEventListener(name, fn) { (this.on[name] = this.on[name] || []).push(fn); }, on: {},
  };
  const timers = [], toasts = [], calls = [], winOn = {};
  let timerId = 0;
  const h = { body, calls, toasts, timers, doc, state: { acct: copy(acct), hold: null,
    checkout: () => ({ ok: true, opened: true }), manage: () => ({ ok: true, opened: true }),
    save: () => { h.state.acct.plus_chosen = true; return { ok: true }; } } };
  const api = {
    account_status: async () => { calls.push(['account_status']); return copy(h.state.acct); },
    account_devices: async () => ({ ok: true, devices: [] }),
    account_connector: async () => ({ ok: true, exists: false }),
    account_checkout: async (plan) => { calls.push(['account_checkout', plan]); if (h.state.hold) await h.state.hold; return h.state.checkout(plan); },
    open_url: async (url) => { calls.push(['open_url', url]); },
    save_settings: async (v) => { calls.push(['save_settings', v]); return h.state.save(v); },
    account_manage: async () => { calls.push(['account_manage']); if (h.state.hold) await h.state.hold; return h.state.manage(); },
  };
  const win = {
    pywebview: { api },
    addEventListener: (name, fn) => { (winOn[name] = winOn[name] || []).push(fn); },
    setInterval: (fn, every) => { timers.push({ id: ++timerId, fn, every, next: clock.t + every }); return timerId; },
    clearInterval: (id) => { const i = timers.findIndex((t) => t.id === id); if (i >= 0) timers.splice(i, 1); },
  };
  const sandbox = { window: win, document: doc, Date: FakeDate, console,
    showToast: (msg, type) => toasts.push([msg, type || '']) };
  vm.createContext(sandbox);
  vm.runInContext(fs.readFileSync(LOGIC, 'utf8'), sandbox, { filename: 'logic.js' });
  vm.runInContext(fs.readFileSync(ACCOUNT, 'utf8'), sandbox, { filename: 'account.js' });
  (doc.on.DOMContentLoaded || []).forEach((fn) => fn());
  h.win = win; h.settle = settle;
  h.fire = (name) => (winOn[name] || []).forEach((fn) => fn({}));
  h.el = (id) => doc.getElementById(id);
  h.count = (name) => calls.filter((c) => c[0] === name).length;
  h.pay = () => timers.filter((t) => t.every === 15000).length;
  h.buttons = () => { const r = body.find('acctBilling'); return r ? r.all().filter(choice) : []; };
  h.terms = () => body.find('acctBillingTerms').all().find((k) => k.tag === 'button');
  h.jump = (ms) => { clock.t += ms; };            // the page was asleep: time went by and no timer ran
  h.advance = async (ms) => {
    const end = clock.t + ms;
    for (;;) {
      const due = timers.filter((t) => t.next <= end).sort((a, b) => a.next - b.next)[0];
      if (!due) break;
      clock.t = due.next; due.next += due.every;
      due.fn();
      await settle();
    }
    clock.t = end;
  };
  h.snap = () => {
    const r = body.find('acctBilling'), plan = body.find('acctPlan'), err = body.find('acctInError');
    return {
      row: r && { title: body.find('acctBillingTitle').own, text: body.find('acctBillingText').own,
        textRole: body.find('acctBillingText').attrs.role, group: r.attrs.role, labelledby: r.attrs['aria-labelledby'],
        cls: r.className, last: r === sheet.kids[sheet.kids.length - 1],
        terms: body.find('acctBillingTerms') && body.find('acctBillingTerms').textContent,
        buttons: r.all().filter(choice).map((b) => ({ text: b.textContent, aria: b.attrs['aria-label'],
          cls: b.className, type: b.type, disabled: b.disabled, holder: b.parent.className })) },
      plan: plan ? plan.textContent : null, error: err && !err.hidden ? err.textContent : '',
      toasts: toasts.slice(), pay: h.pay(), sheetKids: sheet.kids.map((k) => k.id || k.className),
    };
  };
  h.reload = async () => { h.fire('pywebviewready'); await settle(); await settle(); };
  await h.reload();
  return h;
}
const ACCTS = %(accts)s;
"""


def node(steps, **accts):
    code = (HARNESS % {"logic": json.dumps(str(ROOT / "ui" / "logic.js")),
                       "account": json.dumps(str(ROOT / "ui" / "account.js")),
                       "accts": "{" + ", ".join(f"{k}: {v}" for k, v in accts.items()) + "}"}
            + f"\n(async () => {{ {steps}\n }})().then((v) => process.stdout.write(JSON.stringify(v === undefined ? null : v)),"
              " (e) => { process.stderr.write(String(e && e.stack || e)); process.exit(1); });")
    out = subprocess.run([NODE, "-e", code], capture_output=True, text=True, timeout=60, encoding="utf-8")
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


ALL = dict(free=SELLING, off=OFF, older=OLDER, renews=RENEWS, cancelled=CANCELLED, owner=OWNER, out=OUT)


@needs_node
def test_the_row_is_there_for_exactly_the_accounts_the_service_sells_to_or_that_have_a_subscription():
    got = node("""const out = {};
      for (const [name, acct] of Object.entries(ACCTS)) { const h = await boot(acct); out[name] = h.snap(); }
      return out;""", **ALL)
    for name in ("off", "older", "owner", "out"):
        assert got[name]["row"] is None, name
        assert [k for k in got[name]["sheetKids"] if k != "acctPlusUse"] == ["row", "row"], name
    for name, kind in (("free", "buy"), ("renews", "manage"), ("cancelled", "manage")):
        row = got[name]["row"]
        assert row and row["title"] == "Waffler Plus" and row["last"] is True, "the last row of the account card"
        assert row["group"] == "group" and row["labelledby"] == "acctBillingTitle" and row["textRole"] == "status"
        assert row["cls"] == "row" and [k for k in got[name]["sheetKids"] if k != "acctPlusUse"] == ["row", "row", "acctBilling"]
        assert all(b["type"] == "button" and b["disabled"] is False for b in row["buttons"])
        assert {b["holder"] for b in row["buttons"]} == ({"tx-add"} if kind == "buy" else {"row"}), \
            "the choices of a purchase under what it says; the one button to manage at the end of the row"
    buy = got["free"]["row"]
    assert buy["text"] == BUY_TEXT
    assert [(b["text"], b["aria"], b["cls"]) for b in buy["buttons"]] == [
        ("£2.99 a month", "Get Waffler Plus, £2.99 a month", "btn btn-sm btn-pri"),
        ("£29.99 a year", "Get Waffler Plus, £29.99 a year", "btn btn-sm btn-pri")]
    assert got["renews"]["row"]["text"] == MANAGE_TEXT
    assert [(b["text"], b["cls"]) for b in got["renews"]["row"]["buttons"]] == [("Manage subscription", "btn btn-sm btn-sec")]
    assert got["cancelled"]["row"]["text"] == "Cancelled. Waffler Plus ends on 12 Jan."
    assert got["renews"]["plan"] == "Waffler Plus, renews 12 Jan" and got["cancelled"]["plan"] == "Waffler Plus until 12 Jan"
    assert got["owner"]["plan"] == "Waffler Plus until 12 Jan" and got["free"]["plan"] is None
    assert got["off"]["plan"] is None and got["older"]["plan"] is None


@needs_node
def test_choosing_a_plan_asks_python_once_then_the_row_waits_for_the_browser():
    got = node("""
      const h = await boot(ACCTS.free);
      const first = h.buttons()[0];
      h.state.hold = new Promise((r) => { h.release = r; });          // the call is still on its way
      first.fire('click'); first.fire('click'); h.buttons()[1].fire('click');   // clicked again, and the other plan too
      await h.settle();
      const during = h.snap(); const callsDuring = h.calls.map((c) => c.join(':'));
      h.release(); await h.settle();
      const after = h.snap();
      return { during, callsDuring, after, same: h.buttons()[0] === first };""", free=SELLING)
    assert got["callsDuring"] == ["account_status", "account_checkout:monthly"], "once, with the plan's id"
    assert [b["disabled"] for b in got["during"]["row"]["buttons"]] == [True, True], "none can be pressed meanwhile"
    assert got["during"]["error"] == "" and got["during"]["pay"] == 0
    row = got["after"]["row"]
    assert row["text"] == WAITING_TEXT and [b["disabled"] for b in row["buttons"]] == [False, False]
    assert [b["text"] for b in row["buttons"]] == ["£2.99 a month", "£29.99 a year"], "to open the page again"
    assert got["after"]["pay"] == 1 and got["same"] is True, "the same buttons: a focused one stays focused"
    assert got["after"]["toasts"] == []


@needs_node
def test_the_other_plan_is_asked_for_by_its_own_id():
    got = node("""const h = await boot(ACCTS.free); h.buttons()[1].fire('click'); await h.settle();
                  return h.calls.map((c) => c.join(':'));""", free=SELLING)
    assert got == ["account_status", "account_checkout:yearly"]


@needs_node
def test_while_it_waits_the_window_looks_at_the_account_every_fifteen_seconds_for_ten_minutes():
    got = node("""
      const h = await boot(ACCTS.free);
      h.buttons()[0].fire('click'); await h.settle();
      const base = h.count('account_status');
      await h.advance(14999); const at14 = h.count('account_status') - base;
      await h.advance(1);     const at15 = h.count('account_status') - base;
      await h.advance(15000); const at30 = h.count('account_status') - base;
      await h.advance(555000 - 1); const at585 = h.count('account_status') - base; const text585 = h.snap().row.text;
      await h.advance(1);     const at585b = h.count('account_status') - base;
      await h.advance(15000); const at600 = h.count('account_status') - base; const stopped = h.snap();
      await h.advance(900000); const later = h.count('account_status') - base;
      return { at14, at15, at30, at585, text585, at585b, at600, stopped, later };""", free=SELLING)
    assert (got["at14"], got["at15"], got["at30"]) == (0, 1, 2)
    assert got["at585"] == 38 and got["at585b"] == 39 and got["text585"] == WAITING_TEXT
    assert got["at600"] == 39, "ten minutes: that look is not made"
    assert got["stopped"]["pay"] == 0 and got["stopped"]["row"]["text"] == BUY_TEXT, "back to the plain row"
    assert got["later"] == 39, "and no more looks"


@needs_node
def test_a_window_that_slept_past_the_ten_minutes_stops_waiting_when_it_wakes():
    got = node("""
      const h = await boot(ACCTS.free);
      h.buttons()[0].fire('click'); await h.settle();
      h.jump(11 * 60 * 1000);                                           // a hidden window's timers do not run
      h.fire('focus'); await h.settle(); await h.settle();
      return h.snap();""", free=SELLING)
    assert got["row"]["text"] == BUY_TEXT and got["pay"] == 0 and got["toasts"] == []


@needs_node
def test_getting_the_focus_back_looks_at_the_account_at_once_but_only_while_waiting():
    got = node("""
      const h = await boot(ACCTS.free);
      const n0 = h.count('account_status');
      h.fire('focus'); await h.settle();
      const idle = h.count('account_status') - n0;                       // not waiting: nothing to look for
      h.buttons()[0].fire('click'); await h.settle();
      const n1 = h.count('account_status');
      h.fire('focus'); await h.settle(); h.fire('focus'); await h.settle();
      const waiting = h.count('account_status') - n1;
      h.el('secAccount').hidden = true;                                  // somewhere else in Settings
      h.fire('focus'); await h.settle(); await h.advance(60000);
      const away = h.count('account_status') - n1 - waiting;
      h.el('secAccount').hidden = false;
      await h.advance(15000);
      const back = h.count('account_status') - n1 - waiting - away;
      return { idle, waiting, away, back };""", free=SELLING)
    assert got == {"idle": 0, "waiting": 2, "away": 5, "back": 1}, "on another page too: once for the focus, then every 15 seconds"


@needs_node
def test_once_it_is_paid_the_row_becomes_the_subscriptions_and_the_window_stops_waiting():
    got = node("""
      const h = await boot(ACCTS.free);
      h.buttons()[0].fire('click'); await h.settle();
      const waiting = h.snap();
      h.state.acct = copy(ACCTS.renews);                                // the service has been paid
      h.fire('focus'); await h.settle(); await h.settle();
      const paid = h.snap(); const n = h.count('account_status');
      await h.advance(120000);
      return { waiting, paid, quiet: h.count('account_status') === n };""", free=SELLING, renews=RENEWS)
    assert got["waiting"]["row"]["text"] == WAITING_TEXT
    paid = got["paid"]
    assert paid["row"]["text"] == MANAGE_TEXT and [b["text"] for b in paid["row"]["buttons"]] == ["Manage subscription"]
    assert paid["plan"] == "Waffler Plus, renews 12 Jan"
    assert paid["toasts"] == [["You have Waffler Plus now.", "success"]] and paid["pay"] == 0 and got["quiet"] is True
    assert paid["row"]["last"] is True and paid["sheetKids"] == ["row", "acctPlusUse", "row", "acctBilling"], \
        "one row for the subscription, not two (and, while this computer still runs another way, the row that says so)"


@needs_node
def test_once_it_is_paid_the_message_says_waffler_runs_on_it():
    got = node("""
      const h = await boot(ACCTS.free);
      h.buttons()[0].fire('click'); await h.settle();
      h.state.acct = Object.assign(copy(ACCTS.renews), { plus_chosen: true });
      h.fire('focus'); await h.settle(); await h.settle();
      return h.snap().toasts;""", free=SELLING, renews=RENEWS)
    assert got == [["You have Waffler Plus now. Dictation and meetings use it.", "success"]]


@needs_node
def test_a_refusal_is_shown_in_the_error_line_and_in_a_message_and_nothing_waits():
    got = node("""
      const h = await boot(ACCTS.free);
      h.state.checkout = () => ({ ok: false, error: 'Waffler Plus isn\\u2019t on sale just now.', reason: 'selling_off' });
      const n = h.count('account_status');
      h.buttons()[0].fire('click'); await h.settle(); await h.settle();
      const refused = h.snap(); const looked = h.count('account_status') - n;
      h.state.acct = copy(ACCTS.off);                                   // and the account says the same
      h.fire('pywebviewready'); await h.settle(); await h.settle();
      const gone = h.snap();
      return { refused, looked, gone };""", free=SELLING, off=OFF)
    r = got["refused"]
    assert r["error"] == "Waffler Plus isn’t on sale just now." and r["pay"] == 0
    assert r["toasts"] == [["Waffler Plus isn’t on sale just now.", "error"]]
    assert r["row"]["text"] == BUY_TEXT and [b["disabled"] for b in r["row"]["buttons"]] == [False, False]
    assert got["looked"] == 1, "the account is looked at again: the button was out of date"
    assert got["gone"]["row"] is None, "and the row goes when the service stops selling"


@needs_node
@pytest.mark.parametrize("reason, looks", [("already_plus", 1), ("selling_off", 1), ("no_subscription", 1),
                                           ("billing_unavailable", 0), ("too_many", 0), ("refused", 0),
                                           ("busy", 0), ("offline", 0), ("no_browser", 0), ("bad_link", 0)])
def test_only_a_refusal_that_shows_the_page_is_out_of_date_looks_at_the_account_again(reason, looks):
    got = node(f"""
      const h = await boot(ACCTS.free);
      h.state.checkout = () => ({{ ok: false, error: 'No.', reason: '{reason}' }});
      const n = h.count('account_status');
      h.buttons()[0].fire('click'); await h.settle(); await h.settle();
      return {{ looked: h.count('account_status') - n, error: h.snap().error, pay: h.pay() }};""", free=SELLING)
    assert got == {"looked": looks, "error": "No.", "pay": 0}


@needs_node
def test_a_refusal_with_no_sentence_says_that_it_did_not_work():
    got = node("""
      const h = await boot(ACCTS.free);
      h.state.checkout = () => ({ ok: false });
      h.buttons()[0].fire('click'); await h.settle();
      const a = h.snap();
      h.state.checkout = () => null;
      h.buttons()[1].fire('click'); await h.settle();
      return [a.error, h.snap().error, h.snap().toasts];""", free=SELLING)
    assert got[0] == got[1] == "That didn’t work. Try again." and got[2][0][1] == "error"


@needs_node
def test_signed_out_by_the_service_shows_the_sign_in_fields_and_says_nothing_else():
    got = node("""
      const h = await boot(ACCTS.free);
      h.state.checkout = () => ({ ok: false, error: 'Sign in again.', reason: 'signed_out' });
      h.state.acct = copy(ACCTS.out);
      h.buttons()[0].fire('click'); await h.settle(); await h.settle();
      return { snap: h.snap(), inHidden: h.el('acctIn').hidden, outHidden: h.el('acctOut').hidden };""",
                free=SELLING, out=OUT)
    assert got["snap"]["row"] is None and got["snap"]["toasts"] == [] and got["snap"]["error"] == ""
    assert got["inHidden"] is True and got["outHidden"] is False and got["snap"]["pay"] == 0


@needs_node
def test_signing_out_while_waiting_ends_the_wait():
    got = node("""
      const h = await boot(ACCTS.free);
      h.buttons()[0].fire('click'); await h.settle();
      const before = h.pay();
      h.state.acct = copy(ACCTS.out);
      h.fire('focus'); await h.settle(); await h.settle();
      return { before, snap: h.snap() };""", free=SELLING, out=OUT)
    assert got["before"] == 1 and got["snap"]["row"] is None and got["snap"]["pay"] == 0


@needs_node
def test_manage_subscription_asks_python_and_waits_the_same_way():
    got = node("""
      const h = await boot(ACCTS.renews);
      h.buttons()[0].fire('click'); await h.settle();
      const opened = h.snap(); const n = h.count('account_status');
      await h.advance(15000);
      const looked = h.count('account_status') - n;
      h.state.acct = copy(ACCTS.cancelled);                              // cancelled in the portal
      await h.advance(15000); await h.settle();
      return { calls: h.calls.map((c) => c.join(':')), opened, looked, after: h.snap() };""",
                renews=RENEWS, cancelled=CANCELLED)
    assert [c for c in got["calls"] if c != "account_status"] == ["account_manage"]
    assert got["opened"]["row"]["text"] == "Opened in your browser. Changes show here when you come back."
    assert [b["text"] for b in got["opened"]["row"]["buttons"]] == ["Manage subscription"] and got["opened"]["pay"] == 1
    assert got["looked"] == 1
    assert got["after"]["plan"] == "Waffler Plus until 12 Jan"
    assert got["after"]["row"]["text"] == "Opened in your browser. Changes show here when you come back."
    assert got["after"]["toasts"] == [], "no message: the subscription was not bought"


@needs_node
def test_a_manage_refusal_is_shown_and_a_missing_subscription_looks_again():
    got = node("""
      const h = await boot(ACCTS.renews);
      h.state.manage = () => ({ ok: false, error: 'This account has no subscription to manage.', reason: 'no_subscription' });
      const n = h.count('account_status');
      h.buttons()[0].fire('click'); await h.settle(); await h.settle();
      return { snap: h.snap(), looked: h.count('account_status') - n };""", renews=RENEWS)
    assert got["snap"]["error"] == "This account has no subscription to manage." and got["looked"] == 1
    assert got["snap"]["toasts"][0][1] == "error" and got["snap"]["pay"] == 0


@needs_node
def test_looking_again_leaves_the_buttons_alone_unless_what_they_say_changed():
    got = node("""
      const h = await boot(ACCTS.free);
      const a = h.buttons()[0], b = h.buttons()[1];
      await h.reload();
      const same = h.buttons()[0] === a && h.buttons()[1] === b;
      const other = copy(ACCTS.free); other.billing.plans[0].label = '£3.49 a month';
      h.state.acct = other; await h.reload();
      const after = h.buttons().map((x) => x.textContent);
      const choices = !!h.body.find('acctBillingChoices');
      h.state.acct = copy(ACCTS.renews); await h.reload();
      const manage = h.buttons().map((x) => x.textContent);
      return { same, after, choices, manage, left: !!h.body.find('acctBillingChoices'),
               rows: h.body.find('acctBilling').parent.kids.filter((k) => k.id === 'acctBilling').length };""",
                free=SELLING, renews=RENEWS)
    assert got["same"] is True and got["after"] == ["£3.49 a month", "£29.99 a year"]
    assert got["manage"] == ["Manage subscription"] and got["rows"] == 1
    assert got["choices"] is True and got["left"] is False, "the purchase's choices go when the row becomes the subscription's"


@needs_node
def test_the_services_words_are_text_never_markup():
    got = node("""
      const acct = copy(ACCTS.free); acct.billing.plans[0].label = '<b>£2.99</b> a month';
      const h = await boot(acct);
      const b = h.buttons()[0];
      return { text: b.textContent, kids: b.kids.length, aria: b.attrs['aria-label'] };""", free=SELLING)
    assert got == {"text": "<b>£2.99</b> a month", "kids": 0, "aria": "Get Waffler Plus, <b>£2.99</b> a month"}


@needs_node
def test_the_row_does_not_exist_for_a_service_that_says_nothing_and_changes_nothing_else():
    got = node("""
      const h = await boot(ACCTS.older);
      h.buttons();
      await h.advance(3600000);
      return { snap: h.snap(), calls: h.calls.map((c) => c.join(':')), timers: h.timers.map((t) => t.every) };""",
                older=OLDER)
    assert got["snap"]["row"] is None and got["snap"]["pay"] == 0 and got["timers"] == []
    assert got["calls"] == ["account_status"], "nothing is asked until the person does something"


# ── what choosing a plan agrees to ──────────────────────────────────────────

TERMS_TEXT = "By choosing a plan you agree to the terms and ask for Waffler Plus to start straight away."


@needs_node
def test_the_prices_say_what_choosing_one_agrees_to_with_the_terms_a_click_away():
    got = node("""const h = await boot(ACCTS.free);
      const first = h.snap().row.terms, link = h.terms(); link.fire('click'); await h.settle();
      const opened = h.calls.filter((c) => c[0] === 'open_url'), bought = h.count('account_checkout'), wait = h.pay();
      await h.reload(); const lines = h.body.all().filter((k) => k.id === 'acctBillingTerms').length;
      h.state.acct = copy(ACCTS.renews); await h.reload();
      return { first, aria: link.attrs['aria-label'], type: link.type, opened, bought, wait, lines, after: h.snap().row.terms };""",
               free=SELLING, renews=RENEWS)
    assert got["first"] == TERMS_TEXT
    assert got["opened"] == [["open_url", "https://wafflerai.com/terms/"]] and got["type"] == "button"
    assert "terms" in got["aria"]
    assert got["bought"] == 0 and got["wait"] == 0, "reading the terms buys nothing"
    assert got["lines"] == 1 and got["after"] is None, "one line, and gone once there is a subscription"


@needs_node
def test_an_account_that_is_not_offered_a_plan_is_told_of_no_terms():
    got = node("""const out = {};
      for (const [name, acct] of Object.entries(ACCTS)) { const h = await boot(acct); out[name] = !!h.body.find('acctBillingTerms'); }
      return out;""", **ALL)
    assert got == {"free": True, "off": False, "older": False, "renews": False, "cancelled": False, "owner": False, "out": False}


@needs_node
def test_each_way_to_pay_says_what_it_means_over_its_own_buttons():
    both = SELLING.replace("}]", "}, {id: 'payg', label: '99p an hour, billed monthly', note: 'About <b>50p</b> a meeting.'}]")
    got = node("""const h = await boot(ACCTS.both);
      const ways = () => h.body.all().filter((k) => k.className === 'acct-way').map((w) => w.kids.map((k) => k.textContent));
      const first = ways(), kept = h.buttons()[2]; await h.reload(); const same = h.buttons()[2] === kept;
      h.buttons()[2].fire('click'); await h.settle();
      const asked = h.calls.filter((c) => c[0] === 'account_checkout'), text = h.snap().row.text, waiting = ways();
      const other = copy(ACCTS.both); other.billing.plans[2].note = 'New words.'; h.state.acct = other; await h.reload();
      const changed = ways()[1][1]; h.state.acct = copy(ACCTS.free); await h.reload();
      return { first, same, asked, text, waiting, changed, after: ways(), terms: h.snap().row.terms };""", both=both, free=SELLING)
    assert got["first"] == [
        ["Monthly or yearly", "One price, for up to 10 hours of speech a month.", "£2.99 a month£29.99 a year"],
        ["Pay as you go", "About <b>50p</b> a meeting.", "99p an hour, billed monthly"]], "as text, never markup"
    assert got["same"] is True and got["asked"] == [["account_checkout", "payg"]]
    assert got["text"] == WAITING_TEXT and got["waiting"] == got["first"]
    assert got["changed"] == "New words." and got["after"] == [] and got["terms"] == TERMS_TEXT


# ── Plus on the account, and another way in use on this computer ────────────

CHOSEN = RENEWS.replace("plus_chosen: false", "plus_chosen: true")
ENDED = RENEWS.replace("plus_state: 'ready'", "plus_state: 'ended'")
USED_UP = RENEWS[:-1] + ", plus_usage: {seconds: 36000, minutes_limit: 600, chars: 0, chars_limit: 100}}"


@needs_node
def test_a_computer_that_does_not_use_the_plus_its_account_has_says_so():
    """Bought on one computer, signed in on the next: that one kept its own
    key or its own model, and nothing said the Plus being paid for was idle."""
    for acct in (RENEWS, CANCELLED, OWNER):
        assert js(f"L.plusUnused({acct}, {NOW})") is True, acct
    unknown = RENEWS.replace("plus_chosen: false", "plus_chosen: undefined")
    for acct in (CHOSEN, ENDED, USED_UP, SELLING, OFF, OLDER, OUT, unknown, "null"):
        assert js(f"L.plusUnused({acct}, {NOW})") is False, acct


@needs_node
def test_one_click_makes_plus_the_way_this_computer_runs():
    got = node("""const h = await boot(ACCTS.renews);
      const row = h.body.find('acctPlusUse'), before = h.snap();
      const texts = row.all().map((k) => k.own).filter(Boolean), button = row.all().find((k) => k.tag === 'button');
      const asked = h.count('save_settings');
      button.fire('click'); button.fire('click');
      await h.settle(); await h.settle(); await h.settle();
      return { texts, asked, type: button.type, kids: before.sheetKids,
        saved: h.calls.filter((c) => c[0] === 'save_settings'), toasts: h.toasts, after: h.snap() };""", **ALL)
    assert got["texts"] == ["Waffler Plus isn’t in use on this computer",
                            "Your account has it. Dictation and meetings here run another way.", "Use it here"]
    assert got["asked"] == 0, "nothing changes until it is asked for: the other way may be on purpose"
    assert got["type"] == "button" and got["kids"] == ["row", "acctPlusUse", "row", "acctBilling"], "under who is signed in"
    assert got["saved"] == [["save_settings", {"dictation_plus": True}]], "once, however often it is pressed"
    assert got["toasts"] == [["Dictation and meetings use Waffler Plus now.", "success"]]
    assert got["after"]["sheetKids"] == ["row", "row", "acctBilling"], "and the row is gone"


@needs_node
def test_a_choice_that_was_not_saved_says_why_and_can_be_pressed_again():
    got = node("""const h = await boot(ACCTS.renews);
      h.state.save = () => ({ ok: false, error: 'No room.' });
      const button = h.body.find('acctPlusUse').all().find((k) => k.tag === 'button');
      button.fire('click'); await h.settle(); await h.settle(); await h.settle();
      return { toasts: h.toasts, off: button.disabled, kids: h.snap().sheetKids };""", **ALL)
    assert got == {"toasts": [["No room.", "error"]], "off": False, "kids": ["row", "acctPlusUse", "row", "acctBilling"]}


@needs_node
def test_the_row_goes_when_the_account_signs_out():
    got = node("""const h = await boot(ACCTS.renews); h.state.acct = copy(ACCTS.out); await h.reload();
      return h.snap().sheetKids;""", **ALL)
    assert "acctPlusUse" not in got


# ── a card that was declined ────────────────────────────────────────────────

DUE_TEXT = "Your last payment didn’t go through. Update your card, in your browser."
DUE = RENEWS.replace("renews: true", "renews: null, payment_due: true")
DUE_ENDED = SELLING[:-1].replace("manage: false", "manage: true, payment_due: true") + "}"


@needs_node
def test_a_card_that_was_declined_is_said_and_never_called_cancelled():
    """The page said "Cancelled" to someone who only needed a new card."""
    for acct in (DUE, DUE_ENDED, DUE.replace("renews: null", "renews: false")):
        v = view(acct)
        assert (v["kind"], v["text"]) == ("manage", DUE_TEXT), acct
        assert v["buttons"] == [{"id": "manage", "label": "Update card", "aria": "Update card"}]
    assert view(DUE, "'portal'")["text"] == "Opened in your browser. Changes show here when you come back."
    assert view(RENEWS)["text"] == MANAGE_TEXT and view(RENEWS)["buttons"][0]["label"] == "Manage subscription"
    assert js(f"L.accountPlanLine({DUE}, {NOW})") == "Waffler Plus until 12 Jan"


@needs_node
def test_update_card_opens_the_same_page_as_manage():
    got = node("""const h = await boot(ACCTS.due); h.buttons()[0].fire('click'); await h.settle();
      return { calls: h.count('account_manage'), text: h.buttons()[0].textContent };""", due=DUE)
    assert got == {"calls": 1, "text": "Update card"}
