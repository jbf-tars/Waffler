// Accounts in the window. Settings, Account: create an account or sign in
// (the same two steps: an email, then the code sent to it: 8 digits, or 6
// from an older service; the service says which and the page follows), and then
// the account itself: when the meetings last synced, the devices signed in,
// the private link that lets Claude read the meetings, Sign out and Delete my
// account. The same sign-in fields are the optional last screen of first-run
// setup (index.html #obStepAccount; app.js wizShowStep), and Home offers an
// account once, on a card that can be put away for good. When the service is
// selling Waffler Plus, one more row in the account card buys it (or, for an
// account with a subscription, manages it) on the payment provider's own page,
// in the person's browser.
// Python: Api.account_* (app.py, src/account.py). The small decisions (what a
// line says, which buttons show) are in logic.js.
(function () {
  const $ = (id) => document.getElementById(id);
  const api = () => (window.pywebview && window.pywebview.api) || null;
  const L = window.WafflerLogic;
  const FAILED = 'That didn’t work. Try again.';

  let status = null;      // the last Api.account_status()
  let connector = null;   // the last answer about the Claude link
  let link = '';          // the link made a moment ago: held here only, gone when the window closes
  let ticker = null;
  let meetings = 0;       // how many meetings Home last counted (for its card)
  let asking = null;      // the question open in the section: {opener, close}
  let deleteStep = 'ask'; // Delete my account: 'ask', then 'code' (emailed) or 'word' (an older service)
  let deleteDigits = null;   // how long that code is
  let settingsFlow = null;
  let paying = null;      // {kind: 'checkout' | 'portal', since: ms}: the browser is open on a payment page
  let payTimer = null;    // looks at the account every ACCOUNT_PAY_POLL_MS while `paying`
  let billingButtons = []; // the buttons of the Waffler Plus row, while there is one
  let setupButtons = [];   // the same buttons on setup's first step, and which they are
  let setupKey = '';
  let billingKey = '';    // which buttons those are (kind, ids and words)
  let billingBusy = false; // a call for one of them is on its way

  const open = () => $('secAccount') && !$('secAccount').hidden;
  function say(id, text) { const el = $(id); el.textContent = text || ''; el.hidden = !text; }

  // One call to the app. Always answers an object with `ok`; never throws.
  async function call(name, ...args) {
    const a = api();
    if (!a || !a[name]) return { ok: false, error: FAILED };
    try { return (await a[name](...args)) || { ok: false, error: FAILED }; } catch (e) { return { ok: false, error: FAILED }; }
  }

  // While a button's call runs it cannot be pressed twice.
  async function busy(button, work) {
    if (button.disabled) return;
    button.disabled = true;
    try { await work(); } finally { button.disabled = false; }
  }

  // ── create an account or sign in ──────────────────────────────────────────
  // One flow, in two places: Settings (ids that begin 'acct') and setup's
  // last screen ('obAcct'). `hooks.show(step)` puts 'email' or 'code' on
  // screen; `hooks.done(answer)` is called once the code has worked;
  // `hooks.title` is what names the code field (it says how many digits).
  function signInFlow(p, hooks) {
    const el = (name) => $(p + name);
    let email = '';         // the address the code was asked for
    let digits = null;      // how long that code is, once the service has said
    let sentAt = 0;         // when, for "Send it again"
    let timer = null;
    const error = (text) => { el('Error').textContent = text || ''; el('Error').hidden = !text; };

    function drawResend() {
      const v = L.accountResendView(sentAt);
      const button = el('Resend'), had = document.activeElement === button;
      button.textContent = v.text;
      button.disabled = !v.ready;
      if (had && button.disabled) el('Code').focus();
      if (v.ready && timer) { window.clearInterval(timer); timer = null; }
    }
    function sent(r) {
      email = r.email;
      digits = L.accountDigits(r.digits);
      sentAt = Date.now();
      hooks.title.textContent = L.accountCodeLabel(digits);
      el('Code').placeholder = L.accountCodeExample(digits);
      el('CodeDesc').textContent = L.accountCodeLine(email, digits);
      if (!timer) timer = window.setInterval(drawResend, 1000);
      drawResend();
    }
    function reset() {
      email = ''; sentAt = 0; digits = null;
      if (timer) { window.clearInterval(timer); timer = null; }
      el('Code').value = '';
      error('');
      hooks.show('email');
    }
    async function send() {
      error('');
      const r = await call('account_start', el('Email').value);
      if (!r.ok) { error(r.error || FAILED); el('Email').focus(); return; }
      sent(r);
      el('Code').value = '';
      hooks.show('code');
      el('Code').focus();
    }
    async function again() {
      const button = el('Resend');
      if (button.disabled || !email) return;
      button.disabled = true;
      error('');
      const r = await call('account_start', email);
      if (r.ok) { sent(r); showToast('Sent again.', 'success', 3000); } else { error(r.error || FAILED); drawResend(); }
      el('Code').focus();
    }
    async function verify() {
      error('');
      const code = L.accountCode(el('Code').value, digits);
      el('Code').value = code;
      if (!L.accountCodeReady(code, digits)) { error(L.accountBadCode(digits)); el('Code').focus(); return; }
      const r = await call('account_verify', email || el('Email').value, code);
      if (!r.ok) { error(r.error || FAILED); el('Code').focus(); el('Code').select(); return; }
      el('Email').value = '';
      reset();
      hooks.done(r);
    }

    // Enter in a field submits its form; the button is the form's own.
    el('EmailForm').addEventListener('submit', (e) => { e.preventDefault(); busy(el('Send'), send); });
    el('CodeForm').addEventListener('submit', (e) => { e.preventDefault(); busy(el('SignIn'), verify); });
    // A pasted code (or the whole email) becomes its digits, and goes.
    el('Code').addEventListener('paste', (e) => {
      const text = (e.clipboardData || window.clipboardData).getData('text');
      e.preventDefault();
      el('Code').value = L.accountCode(text, digits);
      if (L.accountCodeReady(el('Code').value, digits)) busy(el('SignIn'), verify);
    });
    el('Code').addEventListener('input', () => { el('Code').value = L.accountCode(el('Code').value, digits); });
    el('Resend').addEventListener('click', again);
    el('Other').addEventListener('click', () => { reset(); el('Email').focus(); el('Email').select(); });
    return { reset, focus: () => el('Email').focus() };
  }

  // ── drawing ───────────────────────────────────────────────────────────────
  function draw(s) {
    if (!$('secAccount')) return;
    const was = L.accountView(status), view = L.accountView(s);
    status = s;
    $('acctOff').hidden = view !== 'off';
    $('acctOut').hidden = view !== 'out';
    $('acctIn').hidden = view !== 'in';
    if (view === 'out') {
      say('acctNotice', s.notice);
      if (was === 'in') {
        link = ''; connector = null; closeAsk(); closeDelete(); say('acctWelcome', ''); if (settingsFlow) settingsFlow.reset();
        if (window.loadTeam) window.loadTeam(false);     // team.js: nothing about a team while signed out
      }
    }
    if (view === 'in') {
      $('acctWho').textContent = s.email || 'Signed in';
      $('acctDevice').textContent = s.device_name ? 'Signed in on ' + s.device_name + '.' : 'Signed in on this computer.';
      drawSync();
    }
    drawPlan(s);
    drawPlusUse(s);
    drawBilling(s);
    if (window.wafflerPlusChanged) window.wafflerPlusChanged(s);   // Keys and providers: its third card
    if (window.wizAccountChanged) window.wizAccountChanged(s);     // setup, still on its first screen
    drawOffer();
  }

  // Waffler Plus: one quiet line beside who is signed in, for an account
  // that has it (logic.js accountPlanLine). For any other account there is
  // no such line in the page at all: it is made here, and taken away.
  function drawPlan(s) {
    const line = L.accountPlanLine(s);
    let plan = $('acctPlan');
    if (!line) { if (plan) plan.remove(); return; }
    if (!plan) {
      plan = document.createElement('div'); plan.id = 'acctPlan'; plan.className = 'row-d acct-plan';
      plan.setAttribute('role', 'status');
      $('acctWho').closest('.row').append(plan);
    }
    plan.textContent = line;
    L.accountUsageLines(s).forEach((t) => {      // this month's use, quieter lines under it
      const d = document.createElement('div'); d.className = 'acct-use'; d.textContent = t; plan.append(d);
    });
  }

  // The account has Plus and this computer runs another way (logic.js
  // plusUnused): one row under who is signed in says so, with the button that
  // changes it. Never changed without being asked: the other way (a key, the
  // model on this computer) may be on purpose.
  function drawPlusUse(s) {
    let row = $('acctPlusUse');
    if (!L.plusUnused(s)) { if (row) row.remove(); return; }
    if (row) return;
    row = document.createElement('div'); row.id = 'acctPlusUse'; row.className = 'row';
    const main = document.createElement('div'); main.className = 'row-main';
    const title = document.createElement('div'); title.className = 'row-t';
    title.textContent = 'Waffler Plus isn’t in use on this computer';
    const text = document.createElement('div'); text.className = 'row-d';
    text.textContent = 'Your account has it. Dictation and meetings here run another way.';
    const button = document.createElement('button');
    button.type = 'button'; button.className = 'btn btn-sm btn-pri'; button.textContent = 'Use it here';
    button.setAttribute('aria-label', 'Use Waffler Plus on this computer');
    button.addEventListener('click', () => usePlusHere(button));
    main.append(title, text); row.append(main, button);
    $('acctWho').closest('.row').after(row);
  }

  async function usePlusHere(button) {
    if (button.disabled) return;
    button.disabled = true;
    const r = await call('save_settings', { dictation_plus: true });
    button.disabled = false;
    if (!r.ok) { showToast(r.error || FAILED, 'error'); return; }
    showToast('Dictation and meetings use Waffler Plus now.', 'success');
    refresh();
  }

  // Waffler Plus, bought or managed: one row at the end of the account card
  // (logic.js accountBillingView), made here and taken away like the plan line
  // above. When the service is not selling Plus and the account has no
  // subscription to manage, the page has no such row at all. Its buttons carry
  // the service's own words for each plan (a price is never written in this
  // page) and ask Python (account_checkout, account_manage), which opens the
  // payment provider's page in the person's browser. The row then says so, and
  // the window looks at the account again whenever it gets the focus back and
  // every 15 seconds for ten minutes, whichever page is open: the plan
  // is read afresh in that time (src/account.py plan_due), so Plus shows up
  // here once it is paid.
  function drawBilling(s) {
    if (paying && (!L.accountPayWaiting(paying.since) || L.accountView(s) !== 'in')) stopPaying();
    if (paying && paying.kind === 'checkout' && L.accountHasPlus(s)) {      // it is paid
      stopPaying();
      // Setup says it itself, as its next screen.
      if (!(typeof _wizardVisible === 'function' && _wizardVisible())) showToast(s.plus_chosen === true ? 'You have Waffler Plus now. Dictation and meetings use it.' : 'You have Waffler Plus now.', 'success', 5000);
    }
    drawSetupPlans(s);
    const v = L.accountBillingView(s, paying && paying.kind);
    let row = $('acctBilling');
    if (!v) { if (row) row.remove(); billingButtons = []; billingKey = ''; return; }
    if (!row) {
      row = document.createElement('div'); row.id = 'acctBilling'; row.className = 'row';
      row.setAttribute('role', 'group'); row.setAttribute('aria-labelledby', 'acctBillingTitle');
      const main = document.createElement('div'); main.className = 'row-main';
      const title = document.createElement('div'); title.id = 'acctBillingTitle'; title.className = 'row-t';
      const text = document.createElement('div'); text.id = 'acctBillingText'; text.className = 'row-d';
      text.setAttribute('role', 'status');
      main.append(title, text); row.append(main);
      $('acctWho').closest('.sheet').append(row);
      billingKey = '';
    }
    $('acctBillingTitle').textContent = v.title;
    $('acctBillingText').textContent = v.text;
    const key = JSON.stringify([v.kind, v.buttons.map((b) => [b.id, b.label]), v.ways || 0]);
    if (key === billingKey) return;                  // the same buttons: left alone, so a focused one stays focused
    billingKey = key;
    billingButtons.forEach((b) => b.remove());
    ['acctBillingChoices', 'acctBillingTerms'].forEach((id) => { const old = $(id); if (old) old.remove(); });
    // The choices of a purchase sit under what it says, as the sign-in fields do (a sentence and two
    // prices need the whole width); one button to manage it sits at the end of the row, like every other.
    // Two ways to pay (v.ways) are each a title, what it means, and its own buttons.
    let into = () => row;
    if (v.kind === 'buy') {
      const made = planChoices(v, 'acctBillingChoices');
      into = made.into;
      $('acctBillingText').after(made.choices);
      made.choices.after(billingTerms('acctBillingTerms'));
    }
    billingButtons = billingButtonsOf(v, 'btn-sm ', into);
  }

  // The choices of a purchase, and the buttons of a billing view, for the two
  // places that show them: Settings, Account and setup's first step.
  function planChoices(v, id) {
    const div = (cls, words) => { const e = document.createElement('div'); e.className = cls; if (words) e.textContent = words; return e; };
    const choices = div(v.ways ? 'acct-ways' : 'tx-add'); choices.id = id;
    const lines = (v.ways || []).map((w) => {
      const way = div('acct-way'), buttons = div('tx-add');
      way.append(div('row-t', w.title), div('row-d', w.text), buttons);
      choices.append(way);
      return { ids: w.ids, buttons };
    });
    return { choices, into: (plan) => { const line = lines.find((l) => l.ids.includes(plan)); return line ? line.buttons : choices; } };
  }
  function billingButtonsOf(v, size, into) {
    return v.buttons.map((b) => {
      const button = document.createElement('button');
      button.type = 'button'; button.className = 'btn ' + size + (v.kind === 'buy' ? 'btn-pri' : 'btn-sec');
      button.textContent = b.label; button.setAttribute('aria-label', b.aria);
      button.disabled = billingBusy;
      button.addEventListener('click', () => (v.kind === 'buy' ? buy(b.id) : manageSubscription()));
      into(b.id).append(button);
      return button;
    });
  }

  // The same plans on setup's first step (index.html #obPlans; app.js
  // wizShowPlans), so nobody has to set up another way before they can buy
  // Plus. Drawn for whoever could buy it, emptied for anyone else.
  function drawSetupPlans(s) {
    const host = $('obPlans');
    if (!host) return;
    const v = L.accountBillingView(s, paying && paying.kind);
    if (!v || v.kind !== 'buy') { host.replaceChildren(); setupButtons = []; setupKey = ''; return; }
    const key = JSON.stringify([v.buttons, v.ways || 0]);
    if (key !== setupKey) {
      setupKey = key;
      const text = document.createElement('p'); text.id = 'obPlansText'; text.className = 'ob-lede';
      text.setAttribute('role', 'status');
      const made = planChoices(v, 'obPlansChoices');
      host.replaceChildren(text, made.choices, billingTerms('obPlansTerms'));
      setupButtons = billingButtonsOf(v, '', made.into);
    }
    $('obPlansText').textContent = v.text;
  }

  // The line under the prices that says what choosing one agrees to, with the terms a click away.
  function billingTerms(id) {
    const line = document.createElement('div'); line.id = id; line.className = 'row-d acct-terms';
    const part = (words) => { const e = document.createElement('span'); e.textContent = words; return e; };
    const link = document.createElement('button');
    link.type = 'button'; link.className = 'link-btn'; link.textContent = L.BILLING_TERMS.link;
    link.setAttribute('aria-label', 'Read the terms, in your browser');
    link.addEventListener('click', () => call('open_url', L.BILLING_TERMS.page));
    line.append(part(L.BILLING_TERMS.before), link, part(L.BILLING_TERMS.after));
    return line;
  }

  function startPaying(kind) {
    paying = { kind, since: Date.now() };
    if (!payTimer) payTimer = window.setInterval(payTick, L.ACCOUNT_PAY_POLL_MS);
    if (status) drawBilling(status);
  }

  function stopPaying() {
    paying = null;
    if (payTimer) { window.clearInterval(payTimer); payTimer = null; }
  }

  function payTick() {
    if (!paying || !L.accountPayWaiting(paying.since)) { stopPaying(); if (status) drawBilling(status); return; }
    refresh();                                       // wherever they are in Waffler: a payment turns Plus on
  }

  function setBillingBusy(on) {
    billingBusy = on;
    billingButtons.concat(setupButtons).forEach((b) => { b.disabled = on; });
  }

  // While a call for one of the row's buttons runs, none of them can be pressed.
  async function billingCall(name, ...args) {
    say('acctInError', '');
    setBillingBusy(true);
    try { return await call(name, ...args); } finally { setBillingBusy(false); }
  }

  // A refusal says why in the account's error line, and in a message too (the
  // line is at the foot of the page, which may be out of sight). One that shows
  // this window is out of date (Plus is paid for already, or is not on sale any
  // more, or there is no subscription) has the account looked at again.
  function billingRefused(r) {
    refused(r);
    if (r && r.reason === 'signed_out') return;
    showToast((r && r.error) || FAILED, 'error');
    if (r && ['already_plus', 'selling_off', 'no_subscription'].includes(r.reason)) refresh();
  }

  async function buy(plan) {
    if (billingBusy) return;
    const r = await billingCall('account_checkout', plan);
    if (r.ok) startPaying('checkout'); else billingRefused(r);
  }

  async function manageSubscription() {
    if (billingBusy) return;
    const r = await billingCall('account_manage');
    if (r.ok) startPaying('portal'); else billingRefused(r);
  }

  function drawSync() {
    if (!status || L.accountView(status) !== 'in') return;
    const sync = status.sync || {};
    $('acctSync').textContent = L.accountSyncLine(sync);
    $('acctSyncNow').disabled = !!sync.syncing;
  }

  // This computer carries a mark beside its name; every device says when it
  // was last used. Names come from the service: set as text, never as HTML.
  function drawDevices(devices) {
    const list = $('acctDevices');
    closeAsk();
    list.textContent = '';
    (devices || []).forEach((d) => {
      const row = document.createElement('div'); row.className = 'row'; row.setAttribute('role', 'listitem');
      const main = document.createElement('div'); main.className = 'row-main';
      const name = document.createElement('div'); name.className = 'row-t acct-dev'; name.textContent = d.name;
      if (d.current) {
        const mark = document.createElement('span'); mark.className = 'chip chip-ok'; mark.textContent = 'This computer';
        name.append(mark);
      }
      const sub = document.createElement('div'); sub.className = 'row-d'; sub.textContent = L.accountDeviceLine(d);
      main.append(name, sub); row.append(main);
      if (!d.current) {
        const remove = document.createElement('button');
        remove.type = 'button'; remove.className = 'btn btn-sec btn-sm'; remove.textContent = 'Remove';
        remove.setAttribute('aria-label', 'Remove ' + d.name);
        remove.addEventListener('click', () => askRemove(d, row, remove));
        row.append(remove);
      }
      list.append(row);
    });
  }

  function drawClaude() {
    const view = L.accountClaudeView(connector, link);
    $('acctClaudeState').textContent = view.text;
    $('acctClaudeCreate').hidden = !view.buttons.includes('create');
    $('acctClaudeCopy').hidden = !view.buttons.includes('copy');
    $('acctClaudeNew').hidden = !view.buttons.includes('new');
    $('acctClaudeOff').hidden = !view.buttons.includes('off');
  }

  // An answer that says this computer is no longer signed in: show the sign-in fields.
  function refused(r) {
    if (r && r.reason === 'signed_out') { refresh(); return; }
    say('acctInError', (r && r.error) || FAILED);
  }

  // ── loading ───────────────────────────────────────────────────────────────
  async function refresh() {
    const s = await call('account_status');
    draw(s);
    return s;
  }

  async function loadDetails() {
    say('acctInError', '');
    connector = null; drawClaude();
    const [devices, claude] = await Promise.all([call('account_devices'), call('account_connector')]);
    if (L.accountView(status) !== 'in') return;
    if (window.loadTeam) window.loadTeam(true);          // team.js: the team, if the service has teams
    if (devices.ok) drawDevices(devices.devices); else refused(devices);
    if (devices.reason === 'signed_out') return;
    connector = claude; drawClaude();
  }

  async function load() {
    say('acctWelcome', '');
    const s = await refresh();
    if (L.accountView(s) === 'in') loadDetails();
    if (!ticker) ticker = window.setInterval(() => { if (open()) drawSync(); }, 30000);   // "a minute ago" moves on
  }

  // ── a question, asked once before something is taken away ─────────────────
  // One is open at a time. No (or Esc) closes it and puts focus back on the
  // button that asked; only Yes reaches the app.
  function closeAsk(refocus) {
    const a = asking;
    asking = null;
    if (!a) return;
    a.close();
    if (refocus && a.opener && a.opener.isConnected && !a.opener.hidden) a.opener.focus();
  }

  function askRemove(d, row, opener) {
    closeAsk(); closeDelete();
    const c = L.accountConfirm('remove', d.name);
    const q = document.createElement('div'); q.className = 'row row-confirm'; q.setAttribute('role', 'listitem');
    const main = document.createElement('div'); main.className = 'row-main';
    const title = document.createElement('div'); title.className = 'row-t'; title.textContent = c.title;
    const desc = document.createElement('div'); desc.className = 'row-d'; desc.textContent = c.desc;
    main.append(title, desc);
    const no = document.createElement('button'); no.type = 'button'; no.className = 'btn btn-sec btn-sm'; no.textContent = c.no;
    const yes = document.createElement('button'); yes.type = 'button'; yes.className = 'btn btn-danger btn-sm'; yes.textContent = c.yes;
    yes.setAttribute('aria-label', 'Remove ' + d.name);
    no.addEventListener('click', () => closeAsk(true));
    yes.addEventListener('click', () => busy(yes, () => removeDevice(d)));
    q.append(main, no, yes);
    row.after(q);
    asking = { opener, close: () => q.remove() };
    no.focus();
  }

  function askClaude(kind) {
    closeAsk(); closeDelete();
    const c = L.accountConfirm(kind);
    const row = $('acctClaudeConfirm'), yes = $('acctClaudeYes');
    $('acctClaudeConfirmTitle').textContent = c.title;
    $('acctClaudeConfirmDesc').textContent = c.desc;
    $('acctClaudeNo').textContent = c.no;
    yes.textContent = c.yes;
    yes.onclick = () => busy(yes, async () => {
      closeAsk();
      if (kind === 'new') await makeLink('account_connector_rotate', 'New link made. The old one no longer works.');
      else await turnOff();
    });
    row.hidden = false;
    asking = { opener: $(kind === 'new' ? 'acctClaudeNew' : 'acctClaudeOff'), close: () => { row.hidden = true; } };
    $('acctClaudeNo').focus();
  }

  // ── signing out ───────────────────────────────────────────────────────────
  async function signOut() {
    const r = await call('account_sign_out');
    if (!r.ok) { say('acctInError', r.error || FAILED); return; }
    link = ''; connector = null;
    draw(r);
    if (r.note) showToast(r.note, 'info', 9000); else showToast('Signed out. Your meetings are still on this computer.', 'success', 5000);
    $('acctEmail').focus();
  }

  // ── signed in ─────────────────────────────────────────────────────────────
  function signedIn(r) {
    draw(r);
    say('acctWelcome', L.accountSignedInLine(r.new_account) + ' Your meetings are syncing.');
    loadDetails();
  }

  async function syncNow() {
    say('acctInError', '');
    status.sync = Object.assign({}, status.sync, { syncing: true }); drawSync();
    const r = await call('account_sync_now');
    if (r.reason === 'signed_out') { refresh(); return; }
    status.sync = r.sync || Object.assign({}, status.sync, { syncing: false, error: r.error || FAILED });
    drawSync();
    $('acctSyncNow').disabled = false;
    if (r.ok) showToast('Synced.', 'success', 2500); else showToast(r.error || FAILED, 'error');
  }

  async function removeDevice(d) {
    say('acctInError', '');
    const r = await call('account_remove_device', d.id);
    if (!r.ok) { closeAsk(true); refused(r); return; }
    drawDevices(r.devices);
    showToast('Removed ' + d.name + '. It is signed out.', 'success', 4000);
    const next = $('acctDevices').querySelector('button');
    (next || $('acctSyncNow')).focus();
  }

  async function makeLink(name, done) {
    say('acctInError', '');
    const r = await call(name);
    if (!r.ok) { refused(r); return; }
    link = r.url || '';
    connector = { ok: true, exists: true };
    drawClaude();
    showToast(done, 'success', 5000);
    $('acctClaudeCopy').focus();
  }

  async function turnOff() {
    say('acctInError', '');
    const r = await call('account_connector_off');
    if (!r.ok) { refused(r); return; }
    link = ''; connector = r;
    drawClaude();
    showToast('Turned off. No AI app can read your account through it any more.', 'success', 4000);
    $('acctClaudeCreate').focus();
  }

  async function copyLink() {
    const a = api(); if (!link) return;
    try {
      if (a && a.copy_item) { if ((await a.copy_item(link)) === false) throw new Error('not copied'); }
      else await navigator.clipboard.writeText(link);
      showToast('Copied. Paste it into your AI app and nowhere else.', 'success', 4000);
    } catch (e) { showToast('That could not be copied.', 'error'); }
  }

  // ── Delete my account ─────────────────────────────────────────────────────
  // The row says what goes and what stays, then "Email me a code to
  // confirm": the service emails a code to the account's address and the
  // destructive button wakes once it is typed. An older service emails none
  // (logic.js accountDeleteStep): the word DELETE is typed instead, and
  // Python checks it again before it asks the service.
  function drawDelete(step) {
    deleteStep = step;
    $('acctDeleteCode').value = ''; $('acctDeleteWord').value = '';
    $('acctDeleteSend').hidden = step !== 'ask';
    $('acctDeleteCodeAsk').hidden = $('acctDeleteCode').hidden = $('acctDeleteMore').hidden = step !== 'code';
    $('acctDeleteWordAsk').hidden = $('acctDeleteWord').hidden = step !== 'word';
    $('acctDeleteYes').hidden = step === 'ask';
    $('acctDeleteYes').disabled = true;
  }
  const deleteField = () => $(deleteStep === 'code' ? 'acctDeleteCode' : 'acctDeleteWord');

  function openDelete() {
    closeAsk();
    drawDelete('ask');
    $('acctDeleteConfirm').hidden = false;
    $('acctDelete').setAttribute('aria-expanded', 'true');
    $('acctDeleteSend').focus();
  }

  function closeDelete(refocus) {
    if ($('acctDeleteConfirm').hidden) return;
    $('acctDeleteConfirm').hidden = true;
    drawDelete('ask');
    $('acctDelete').setAttribute('aria-expanded', 'false');
    if (refocus) $('acctDelete').focus();
  }

  // "Email me a code to confirm", and "Send a new code".
  async function deleteSend() {
    say('acctInError', '');
    const r = await call('account_delete_start');
    if ($('acctDeleteConfirm').hidden) return;       // put away while the answer was on its way
    if (!r.ok) { refused(r); return; }
    deleteDigits = L.accountDigits(r.digits);
    $('acctDeleteCodeLabel').textContent = L.accountCodeLabel(deleteDigits);
    $('acctDeleteCode').placeholder = L.accountCodeExample(deleteDigits);
    $('acctDeleteCodeDesc').textContent = L.accountCodeLine(status && status.email, deleteDigits);
    const again = deleteStep === 'code';
    drawDelete(L.accountDeleteStep(r));
    if (again && deleteStep === 'code') showToast('Sent again.', 'success', 3000);
    deleteField().focus();
  }

  async function deleteAccount() {
    say('acctInError', '');
    if (deleteStep === 'ask') return;
    const code = deleteStep === 'code' ? L.accountCode($('acctDeleteCode').value, deleteDigits) : '';
    const word = deleteStep === 'word' ? $('acctDeleteWord').value : '';
    if (!L.accountDeleteReady(code || word, deleteStep, deleteDigits)) { deleteField().focus(); return; }
    const r = await call('account_delete', word, code);
    if (!r.ok) { refused(r); if (!$('acctDeleteConfirm').hidden) { deleteField().focus(); deleteField().select(); } return; }
    link = ''; connector = null;
    draw(r);                       // signed out; the notice says the account is gone and what is still here
    showToast('Your account is deleted.', 'success', 5000);
    $('acctEmail').focus();
  }

  // ── Home: one quiet card, for someone signed out who has a meeting ────────
  // Its close button puts it away for good (settings.json, through
  // Api.account_offer_dismiss). With no account service it is never made.
  function openAccount() {
    showPage('settings');
    showSettingsSection('account');
    if (settingsFlow) settingsFlow.focus();
  }

  function drawOffer(count) {
    if (count != null) meetings = count;
    const host = $('journalNotices');
    if (!host) return;
    const have = $('acctOffer');
    if (!L.accountOfferView(status, meetings)) { if (have) have.remove(); return; }
    if (have || typeof makeNotice !== 'function') return;
    const go = document.createElement('button');
    go.type = 'button'; go.className = 'btn btn-sec btn-sm'; go.textContent = 'Create account or sign in';
    go.addEventListener('click', openAccount);
    const card = makeNotice({ icon: 'info', title: 'Your meetings on every device',
      desc: 'A free account keeps them in step.', actions: [go], id: 'acctOffer' });
    const x = card.querySelector('.dismiss');
    x.setAttribute('aria-label', 'Don’t show this again');
    x.title = 'Don’t show this again';
    x.addEventListener('click', () => {
      if (status) status.offer_dismissed = true;
      call('account_offer_dismiss');
      showToast('Hidden for good. Accounts are in Settings, Account.', 'info', 5000);
    });
    host.append(card);
  }

  document.addEventListener('DOMContentLoaded', function () {
    if (!$('secAccount')) return;
    settingsFlow = signInFlow('acct', {
      title: $('acctCodeLabel'),
      show(step) { $('acctEmailRow').hidden = step !== 'email'; $('acctCodeRow').hidden = step !== 'code'; },
      done(r) { signedIn(r); $('acctSyncNow').focus(); },
    });
    // Setup's first step, under the two cards: the same fields again.
    if ($('obInEmailForm')) {
      signInFlow('obIn', {
        title: $('obTitleSignCode'),
        show(step) { if (typeof wizSetState === 'function') wizSetState('connect', step === 'email' ? 'signin' : 'signcode'); },
        done(r) { signedIn(r); if (typeof wizSignedInHere === 'function') wizSignedInHere(r); },
      });
    }
    // The last, optional screen of first-run setup: the same fields.
    if ($('obStepAccount')) {
      signInFlow('obAcct', {
        title: $('obTitleAccountCode'),
        show(step) { if (typeof wizSetState === 'function') wizSetState('account', step); },
        done(r) {
          signedIn(r);
          $('obTitleAccountDone').textContent = L.accountSignedInLine(r.new_account).replace(/\.$/, '');
          if (typeof wizSetState === 'function') wizSetState('account', 'done');
        },
      });
    }
    $('acctSignOut').addEventListener('click', () => busy($('acctSignOut'), signOut));
    $('acctSyncNow').addEventListener('click', () => busy($('acctSyncNow'), syncNow));
    $('acctClaudeCreate').addEventListener('click', () => busy($('acctClaudeCreate'), () => makeLink('account_connector_create', 'Link made. Copy it into your AI app.')));
    $('acctClaudeNew').addEventListener('click', () => askClaude('new'));
    $('acctClaudeOff').addEventListener('click', () => askClaude('off'));
    $('acctClaudeNo').addEventListener('click', () => closeAsk(true));
    $('acctClaudeCopy').addEventListener('click', copyLink);
    $('acctDelete').addEventListener('click', () => { if ($('acctDeleteConfirm').hidden) openDelete(); else closeDelete(true); });
    $('acctDeleteNo').addEventListener('click', () => closeDelete(true));
    $('acctDeleteSend').addEventListener('click', () => busy($('acctDeleteSend'), deleteSend));
    $('acctDeleteResend').addEventListener('click', () => busy($('acctDeleteResend'), deleteSend));
    $('acctDeleteWord').addEventListener('input', () => { $('acctDeleteYes').disabled = !L.accountDeleteReady($('acctDeleteWord').value, 'word'); });
    // A pasted code (or the whole email) becomes its digits. It is never sent by the paste: the button is pressed.
    $('acctDeleteCode').addEventListener('input', () => {
      $('acctDeleteCode').value = L.accountCode($('acctDeleteCode').value, deleteDigits);
      $('acctDeleteYes').disabled = !L.accountDeleteReady($('acctDeleteCode').value, 'code', deleteDigits);
    });
    $('acctDeleteForm').addEventListener('submit', (e) => { e.preventDefault(); busy($('acctDeleteYes'), deleteAccount); });
    // Esc closes a question without acting.
    $('secAccount').addEventListener('keydown', (e) => {
      if (e.key !== 'Escape') return;
      if (asking) { e.preventDefault(); closeAsk(true); } else if (!$('acctDeleteConfirm').hidden) { e.preventDefault(); closeDelete(true); }
    });
    // Settings' footer line and Home's card need to know before Account is opened.
    window.addEventListener('pywebviewready', refresh);
    // Back from the browser, where Waffler Plus was bought or changed: look again at once.
    window.addEventListener('focus', () => { if (paying) refresh(); });
  });

  // app.js's showSettingsSection calls this when Account opens.
  window.loadAccount = load;
  // Setup's first step, just after signing in there: look at the account now
  // (the page is redrawn from it, the plans too) and say what it is.
  window.accountLook = refresh;
  // app.js calls this when Home has counted the meetings (loadHistory).
  window.accountOffer = async function (count) {
    if (!status) { meetings = count; await refresh(); } else drawOffer(count);
  };
  // Python calls this when a sync starts or ends, or the account signed this
  // computer out (app.py _account_changed).
  window.waffler_account_changed = function () { refresh(); };
})();
