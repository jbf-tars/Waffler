// Check before a meeting: one button, about twenty seconds, and proof that
// Waffler will capture the next meeting (src/preflight.py).
//
// Opened from Settings (General, Meetings: built here, above the rows
// index.html has), from the menu bar or tray and from the offer before a
// calendar meeting (app.py _preflight_open calls window.wafflerPreflightOpen),
// and from anything else that calls wafflerPreflightOpen(origin). One bridge
// call does it all: pywebview.api.preflight(action, args), with "status",
// "start", "cancel", "fix" and "offer" (app.py Api.preflight).
//
// The sheet has three moments. Before: the phrase to say, what will happen,
// and the warning that a sound plays. While it runs: the level as the person
// speaks, then the sound, then each other line, with the waffle filling with
// syrup as it goes. After: "Ready for your meeting", or what to fix, each
// with one button where Waffler can take you there.
//
// The words and the order are worked out by the pure functions at the top,
// which tests/test_preflight_ui.py runs with Node.
(function (root, factory) {
  'use strict';
  const view = factory();
  if (typeof module === 'object' && module.exports) { module.exports = view; return; }
  root.PreflightView = view;
})(typeof window !== 'undefined' ? window : this, function () {
  'use strict';

  const MAIN = ['mic', 'sound'];
  const REST = ['disk', 'database', 'notes', 'sync', 'shortcut', 'helpers'];
  const ORDER = MAIN.concat(REST);
  // The waffle's syrup, cell by cell (top row first): the brand mark's own.
  const LOGO = [0.45, 0.3, 0.45, 0.3, 0.55, 0.42, 0.55, 0.55, 0.78, 0.93, 0.52, 0.83, 1, 1, 1, 0.8];

  function agoText(seconds) {
    const s = Math.max(0, +seconds || 0);
    if (s < 60) return 'just now';
    if (s < 3600) { const m = Math.floor(s / 60); return m === 1 ? 'a minute ago' : `${m} minutes ago`; }
    if (s < 86400) { const h = Math.floor(s / 3600); return h === 1 ? 'an hour ago' : `${h} hours ago`; }
    const d = Math.floor(s / 86400);
    return d === 1 ? 'yesterday' : `${d} days ago`;
  }

  const plural = (n, one, many) => (n === 1 ? `1 ${one}` : `${n} ${many}`);

  // "Checked 9 minutes ago: ready." for Settings and the sheet's first page.
  function lastLine(last, nowSeconds) {
    if (!last || !last.at) return '';
    const ago = agoText(nowSeconds - last.at);
    if (last.kind === 'fix') return `Checked ${ago}: ${plural(last.fails || 1, 'thing', 'things')} to fix.`;
    if (last.kind === 'notes') return `Checked ${ago}: ready, with ${plural(last.warns || 1, 'thing', 'things')} to know.`;
    if (last.kind === 'ready') return `Checked ${ago}: ready.`;
    return `Checked ${ago}.`;
  }

  // The rows of a finished check: what to fix first, then what to know, then
  // what works. Lines not checked (not signed in) are left out.
  function rowsFor(view) {
    const items = (view && view.items) || [];
    const at = (id) => ORDER.indexOf(id);
    const pick = (state) => items.filter((i) => i.state === state).sort((a, b) => at(a.id) - at(b.id));
    const skipped = items.filter((i) => i.state === 'skip' && MAIN.includes(i.id) && i.line);
    return { problems: pick('fail').concat(pick('warn'), skipped), fine: pick('ok') };
  }

  // How far along a running check is, 0 to 1: the microphone step is most
  // of the person's time, so it counts for half; the sound a quarter; the
  // rest the last quarter, line by line.
  function progressOf(view) {
    if (!view || !view.items) return 0;
    if (view.phase === 'done') return 1;
    const state = {};
    view.items.forEach((i) => { state[i.id] = i.state; });
    const finished = (id) => ['ok', 'warn', 'fail', 'skip'].includes(state[id]);
    let p = 0;
    const mic = view.mic || {};
    if (finished('mic')) p += 0.5;
    else if (mic.step === 'listening') p += 0.05 + 0.3 * Math.min(1, 1 - (mic.left_s || 0) / 4);
    else if (mic.step === 'writing') p += 0.4;
    if (finished('sound')) p += 0.25;
    else if ((view.sound || {}).step === 'playing') p += 0.12;
    p += 0.25 * REST.filter(finished).length / REST.length;
    return Math.max(0, Math.min(1, p));
  }

  // The waffle's cells for progress p: syrup rises from the bottom row up,
  // to the brand mark's own levels when it is full.
  function syrup(p) {
    const f = Math.max(0, Math.min(1, +p || 0));
    return LOGO.map((lvl, i) => {
      const row = Math.floor(i / 4);                // 0 is the top row
      const fill = Math.max(0, Math.min(1, f * 4 - (3 - row)));
      return Math.round(lvl * fill * 100) / 100;
    });
  }

  // What is happening now, in a few words, for the top of the sheet.
  function nowLine(view) {
    if (!view || view.phase !== 'running') return '';
    const mic = view.mic || {}, sound = view.sound || {};
    if (view.step === 'mic') {
      if (mic.step === 'opening') return 'Opening your microphone';
      if (mic.step === 'listening') return 'Listening';
      if (mic.step === 'writing') return mic.engine ? (mic.engine === 'this computer' ? 'Writing it down on this computer' : `Writing it down with ${mic.engine}`) : 'Writing it down';
      return 'Your microphone';
    }
    if (view.step === 'sound') return sound.step === 'playing' ? 'Playing a short sound' : 'Listening to your computer’s sound';
    return 'Checking the rest';
  }

  // The result's heading and the sheet's one live sentence for a screen reader.
  function spoken(view) {
    if (!view) return '';
    if (view.phase === 'done' && view.verdict) return view.verdict.title + '. ' + (view.verdict.line || '');
    return nowLine(view);
  }

  // How full the waffle is when a check has finished: full when nothing is
  // to fix, else as full as the share of lines that passed.
  function fullness(view) {
    const v = view && view.verdict;
    if (!v || v.kind !== 'fix') return 1;
    const items = ((view && view.items) || []).filter((i) => i.state !== 'skip');
    return items.length ? items.filter((i) => i.state === 'ok').length / items.length : 0;
  }

  return { ORDER, MAIN, REST, LOGO, agoText, lastLine, rowsFor, progressOf, syrup, nowLine, spoken, fullness };
});

// ── The sheet and the Settings rows (the window only) ────────────────────────
(function () {
  'use strict';
  if (typeof document === 'undefined') return;
  const V = window.PreflightView;
  const $ = (id) => document.getElementById(id);
  const api = () => (window.pywebview && window.pywebview.api) || null;
  // Every sentence drawn here is escaped, and its apostrophes are the curly
  // ones the rest of the window uses (Python's words have straight ones).
  const esc = (s) => String(s == null ? '' : s).replace(/(\w)'(\w)/g, '$1\u2019$2')
    .replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const icon = (name) => (window.WafflerIcons ? window.WafflerIcons.icon(name) : '');
  const nowS = () => Date.now() / 1000;
  const POLL_MS = 90;
  const BARS = 34;

  let sheet = null;
  let state = null;            // the last answer from Python
  let origin = 'settings';
  let timer = 0;
  let levels = [];             // the microphone's level, newest last, for the meter
  let opener = null;           // what had the focus before the sheet opened
  let stage = '';              // what is drawn: intro, running, done
  let note = '';               // a sentence for the first page (a refusal, an error)

  function call(action, args) {
    const a = api();
    if (!a || !a.preflight) return Promise.resolve({ ok: false, error: 'Waffler isn’t ready yet. Try again in a moment.' });
    return Promise.resolve(a.preflight(action, args || {})).catch(() => ({ ok: false, error: 'That didn’t work. Try again.' }));
  }

  // ── the sheet ────────────────────────────────────────────────────────────
  function build() {
    if (sheet) return sheet;
    sheet = document.createElement('div');
    sheet.className = 'pf';
    sheet.id = 'pfSheet';
    sheet.hidden = true;
    sheet.setAttribute('role', 'dialog');
    sheet.setAttribute('aria-modal', 'true');
    sheet.setAttribute('aria-labelledby', 'pfTitle');
    sheet.innerHTML = '<div class="pf-scrim" data-pf="scrim"></div>'
      + '<section class="pf-card" id="pfCard">'
      + '<header class="pf-head"><span class="pf-mark" id="pfMark" aria-hidden="true"></span>'
      + '<div class="pf-head-t"><h2 class="pf-title" id="pfTitle" tabindex="-1">Check before a meeting</h2>'
      + '<p class="pf-sub" id="pfSub">About 20 seconds. Nothing is saved.</p></div>'
      + `<button type="button" class="pf-x" data-pf="close" aria-label="Close">${icon('x')}</button></header>`
      + '<div class="pf-body" id="pfBody"></div>'
      + '<footer class="pf-foot" id="pfFoot"></footer>'
      + '<p class="sr-only" id="pfLive" role="status" aria-live="polite"></p>'
      + '</section>';
    document.body.appendChild(sheet);
    sheet.addEventListener('click', onClick);
    sheet.addEventListener('keydown', onKey);
    return sheet;
  }

  function mark(p) {
    const el = $('pfMark');
    if (el && window.WafflerIcons) el.innerHTML = window.WafflerIcons.waffle({ levels: V.syrup(p), size: 44 });
  }

  // Markup changed only when it is different, so a poll that changes nothing
  // leaves the focus, and anything being pointed at, where it was.
  function put(el, html) {
    if (el && el._html !== html) { el.innerHTML = html; el._html = html; }
  }

  function say(text) {
    const live = $('pfLive');
    if (live && live.textContent !== text) live.textContent = text;
  }

  function open(from) {
    build();
    origin = from || 'settings';
    note = '';
    if (sheet.hidden) {
      opener = document.activeElement;
      sheet.hidden = false;
      document.body.classList.add('pf-open');
    }
    call('status').then((s) => {
      state = s && s.ok !== false ? s : null;
      levels = [];
      if (state && state.phase === 'running') { draw(); poll(); }
      else draw();
      focusFirst();
    });
  }

  function close() {
    if (!sheet || sheet.hidden) return;
    if (state && state.phase === 'running') call('cancel');
    window.clearTimeout(timer);
    timer = 0;
    sheet.hidden = true;
    document.body.classList.remove('pf-open');
    stage = '';
    if (opener && typeof opener.focus === 'function') { try { opener.focus(); } catch (e) { /* gone */ } }
    refreshRow();
  }

  function focusFirst() {
    if (!sheet) return;
    const first = ['.pf-foot .btn-pri:not([disabled])', '.pf-foot .btn-sec', '.pf-x']
      .map((sel) => sheet.querySelector(sel)).find(Boolean);
    if (first) first.focus({ preventScroll: true });
  }

  function start() {
    note = '';
    levels = [];
    const go = sheet && sheet.querySelector('[data-pf="start"]');
    if (go) go.disabled = true;
    call('start', { origin }).then((s) => {
      if (!s || s.ok === false) {
        note = (s && s.error) || 'The check couldn’t start. Try again.';
        if (s && s.phase === 'running') { state = s; draw(); poll(); return; }
        draw();
        return;
      }
      state = s;
      draw();
      poll();
    });
  }

  function poll() {
    window.clearTimeout(timer);
    timer = window.setTimeout(() => {
      if (!sheet || sheet.hidden) return;
      call('status').then((s) => {
        if (!s || s.ok === false) { timer = 0; return; }
        state = s;
        if (s.phase === 'running' && s.mic && s.mic.step === 'listening') {
          levels.push(Math.max(0, Math.min(1, +s.mic.level || 0)));
          if (levels.length > BARS) levels = levels.slice(-BARS);
        }
        draw();
        if (s.phase === 'running') poll();
        else { timer = 0; focusFirst(); refreshRow(); }
      });
    }, POLL_MS);
  }

  // ── drawing ──────────────────────────────────────────────────────────────
  function draw() {
    if (!sheet) return;
    const s = state;
    const phase = s && (s.phase === 'running' || s.phase === 'done') ? s.phase : 'idle';
    const next = phase === 'running' ? 'running' : phase === 'done' ? 'done' : 'intro';
    const card = $('pfCard');
    card.dataset.stage = next;
    card.dataset.kind = phase === 'done' && s.verdict ? s.verdict.kind : '';
    if (next === 'intro') drawIntro(s);
    else if (next === 'running') drawRunning(s);
    else drawDone(s);
    mark(next === 'intro' ? 0                              // an empty waffle: the check fills it
      : next === 'running' ? V.progressOf(s)
      : V.fullness(s));
    say(next === 'intro' ? '' : V.spoken(s));
    const changed = stage !== next;
    stage = next;
    if (changed && next !== 'intro') focusFirst();       // the new moment's own button
  }

  function drawIntro(s) {
    const busy = s && s.busy ? s.busy : '';
    const last = s && s.last ? V.lastLine(s.last, nowS()) : '';
    $('pfSub').textContent = 'About 20 seconds. Nothing is saved.';
    put($('pfBody'), '<div class="pf-intro">'
      + '<div class="pf-say"><div class="pf-say-k">When Waffler is listening, say</div>'
      + `<div class="pf-say-t">“${esc((s && s.phrase) || 'Waffler, check my microphone')}.”</div></div>`
      + '<ol class="pf-plan">'
      + `<li><span class="pf-tile">${icon('mic')}</span><div><b>Your microphone</b><span>Waffler listens for about 3 seconds, and writes down what it hears.</span></div></li>`
      + `<li><span class="pf-tile">${icon('volume')}</span><div><b>The call’s sound</b><span>A short, soft sound plays, and Waffler listens for it.</span></div></li>`
      + `<li><span class="pf-tile">${icon('check-circle')}</span><div><b>Everything else</b><span>Room on the disk, notes, sync and the shortcut, without recording.</span></div></li>`
      + '</ol>'
      + `<p class="pf-warn">${icon('volume')}<span>${esc((s && s.warning) || 'This plays a short sound. Don’t run it while you’re on a call.')}</span></p>`
      + (note || busy ? `<p class="pf-err" role="alert">${esc(note || busy)}</p>` : '')
      + (last ? `<p class="pf-last">${esc(last)}</p>` : '')
      + '</div>');
    const offer = origin === 'offer' && s && s.offer && s.offer.on
      ? '<p class="pf-offer">Offered because a meeting is coming up. <button type="button" class="link-btn" data-pf="never">Don’t offer again</button></p>' : '';
    put($('pfFoot'), offer + '<div class="pf-btns">'
      + '<button type="button" class="btn btn-quiet" data-pf="close">Not now</button>'
      + `<button type="button" class="btn btn-pri btn-lg" data-pf="start"${busy ? ' disabled' : ''}>Start the check</button></div>`);
  }

  function stateIcon(st) {
    if (st === 'ok') return `<span class="pf-st is-ok">${icon('check')}</span>`;
    if (st === 'warn') return '<span class="pf-st is-warn" aria-hidden="true">!</span>';
    if (st === 'fail') return '<span class="pf-st is-fail" aria-hidden="true">!</span>';
    if (st === 'running') return '<span class="pf-st is-running"></span>';
    if (st === 'skip') return '<span class="pf-st is-skip"></span>';
    return '<span class="pf-st is-waiting"></span>';
  }

  const WORD = { ok: 'Working', warn: 'Worth knowing', fail: 'Needs fixing', running: 'Checking', waiting: 'Waiting', skip: 'Not checked' };

  function row(item, opts) {
    const o = opts || {};
    const fix = o.fixes && item.fix ? `<button type="button" class="btn btn-sec btn-sm pf-fix" data-pf="fix" data-item="${esc(item.id)}">${esc(item.fix.label)}</button>` : '';
    const how = o.detail && item.how && item.state === 'ok' ? `<span class="pf-how">${esc(item.how)}${item.device ? ' · ' + esc(item.device) : ''}</span>` : '';
    const pending = item.state === 'waiting' || item.state === 'running';
    const line = item.line || (pending && o.small ? item.title : item.state === 'waiting' ? 'Waiting' : pending ? 'Checking' : '');
    return `<li class="pf-row is-${esc(item.state)}${o.small ? ' is-small' : ''}" data-id="${esc(item.id)}">${stateIcon(item.state)}`
      + `<div class="pf-row-m"><div class="pf-row-t">${esc(item.title)}<span class="sr-only">: ${esc(WORD[item.state] || '')}</span></div>`
      + `<div class="pf-row-d">${esc(line)}</div>${how}${fix}</div></li>`;
  }

  function meter() {
    const pad = new Array(Math.max(0, BARS - levels.length)).fill(0);
    return '<div class="pf-meter" aria-hidden="true">' + pad.concat(levels).map((l) => {
      const h = Math.round(6 + 94 * Math.pow(Math.max(0, Math.min(1, l)), 1.4));
      return `<i style="height:${h}%"></i>`;
    }).join('') + '</div>';
  }

  function drawRunning(s) {
    const mic = s.mic || {};
    const items = {};
    (s.items || []).forEach((i) => { items[i.id] = i; });
    $('pfSub').textContent = 'About 20 seconds. Nothing is saved.';
    let hero;
    if (s.step === 'mic' && mic.step === 'listening') {
      const left = Math.max(0, Math.ceil(mic.left_s || 0));
      hero = '<div class="pf-hero is-listening"><div class="pf-hero-k">Say it now</div>'
        + `<div class="pf-say-t">“${esc(s.phrase || 'Waffler, check my microphone')}.”</div>`
        + meter()
        + `<div class="pf-hero-d">${mic.device ? 'On ' + esc(mic.device) + ' · ' : ''}${left ? left + ' s' : 'Done listening'}</div></div>`;
    } else if (s.step === 'sound') {
      hero = `<div class="pf-hero is-sound"><span class="pf-wave">${icon('volume')}</span><div class="pf-hero-k">${esc(V.nowLine(s))}</div>`
        + '<div class="pf-hero-d">Waffler listens for it the way it hears a call.</div></div>';
    } else {
      hero = `<div class="pf-hero is-working"><span class="pf-spin" aria-hidden="true"></span><div class="pf-hero-k">${esc(V.nowLine(s))}</div>`
        + `<div class="pf-hero-d">${s.step === 'mic' && mic.step === 'writing' ? 'About 3 seconds of your voice, written down as a meeting would be.' : 'Disk, database, notes, sync, shortcut, and the recorder itself.'}</div></div>`;
    }
    const rest = V.REST.map((id) => items[id]).filter((i) => i && !(i.state === 'skip' && i.id === 'sync'));
    put($('pfBody'), '<div class="pf-run">' + hero
      + '<ul class="pf-list">' + V.MAIN.map((id) => items[id] ? row(items[id]) : '').join('') + '</ul>'
      + '<div class="pf-group">Everything else</div>'
      + '<ul class="pf-list pf-rest">' + rest.map((i) => row(i, { small: true })).join('') + '</ul></div>');
    put($('pfFoot'), '<div class="pf-btns"><button type="button" class="btn btn-sec" data-pf="close">Cancel</button></div>');
  }

  function drawDone(s) {
    const v = s.verdict || { kind: 'ready', title: 'Ready for your meeting', line: '' };
    const rows = V.rowsFor(s);
    const at = s.started_at ? new Date(s.started_at * 1000) : new Date();
    $('pfSub').textContent = 'Checked at ' + at.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }) + '. Nothing was saved.';
    const vmark = v.kind === 'ready' ? `<span class="pf-vmark is-ok">${icon('check')}</span>`
      : `<span class="pf-vmark is-${v.kind === 'fix' ? 'fail' : 'warn'}" aria-hidden="true">!</span>`;
    const fine = rows.fine.filter((i) => !(i.state === 'skip'));
    put($('pfBody'), `<div class="pf-done">`
      + `<div class="pf-verdict">${vmark}<div><h3 class="pf-v-t">${esc(v.title)}</h3><p class="pf-v-d">${esc(v.line || '')}</p></div></div>`
      + (rows.problems.length ? '<ul class="pf-list pf-problems">' + rows.problems.map((i) => row(i, { fixes: true })).join('') + '</ul>' : '')
      + (fine.length ? `<div class="pf-group">${rows.problems.length ? 'Everything else is working' : 'What Waffler checked'}</div>`
        + '<ul class="pf-list pf-fine">' + fine.map((i) => row(i, { small: true, detail: true })).join('') + '</ul>' : '')
      + '</div>');
    put($('pfFoot'), '<div class="pf-btns">'
      + '<button type="button" class="btn btn-sec" data-pf="again">Check again</button>'
      + '<button type="button" class="btn btn-pri btn-lg" data-pf="close">Done</button></div>');
  }

  // ── the buttons ──────────────────────────────────────────────────────────
  function onClick(e) {
    const el = e.target.closest('[data-pf]');
    if (!el || !sheet.contains(el)) return;
    const what = el.dataset.pf;
    if (what === 'close' || what === 'scrim') { close(); return; }
    if (what === 'start' || what === 'again') { start(); return; }
    if (what === 'never') {
      call('offer', { on: false }).then((r) => {
        const p = el.parentElement;
        if (p) p.textContent = r && r.ok ? 'Waffler won’t offer this again. You can turn it back on in Settings.' : (r && r.error) || '';
        refreshRow();
      });
      return;
    }
    if (what === 'fix') fix(el.dataset.item, el);
  }

  function goToSettings(section, rowId) {
    close();
    if (typeof showPage === 'function') showPage('settings');
    if (typeof showSettingsSection === 'function') showSettingsSection(section);
    if (!rowId) return;
    window.setTimeout(() => {
      const r = $(rowId);
      if (!r) return;
      r.scrollIntoView({ block: 'center' });
      const field = r.querySelector('select, input, textarea');
      if (field) field.focus({ preventScroll: true });
    }, 150);
  }

  function fix(itemId, button) {
    const item = ((state && state.items) || []).find((i) => i.id === itemId);
    const f = item && item.fix;
    if (!f) return;
    if (f.do === 'page') {
      if (f.target === 'keys') goToSettings('keys');
      else if (f.target === 'account') goToSettings('account');
      else if (f.target === 'meeting_mic') goToSettings('general', 'mtMicRow');
      return;
    }
    button.disabled = true;
    call('fix', { item: itemId }).then((r) => {
      if (r && r.ok && r.view) { state = r.view; draw(); refreshRow(); if (window.loadMeetingSettings) window.loadMeetingSettings(); return; }
      button.disabled = false;
      if (r && r.ok && r.done === 'opened') { button.textContent = 'Opened'; return; }
      if (r && !r.ok && typeof window.showToast === 'function') window.showToast(r.error || 'That didn’t work. Try again.', 'error');
    });
  }

  function onKey(e) {
    if (e.key === 'Escape') { e.preventDefault(); close(); return; }
    if (e.key !== 'Tab') return;
    const all = Array.from(sheet.querySelectorAll('button:not([disabled]), [href], input, select, textarea, [tabindex]:not([tabindex="-1"])'))
      .filter((el) => el.offsetParent !== null);
    if (!all.length) return;
    const first = all[0], last = all[all.length - 1];
    if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
    else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
  }

  // ── Settings, General, Meetings ──────────────────────────────────────────
  // Two rows, built here so index.html stays as it is: "Check before a
  // meeting" first in the Meetings sheet, and the offer's switch under
  // "Use my calendar" (hidden where there is no calendar to read).
  function buildRows() {
    if ($('pfRow')) return;
    const first = $('noticeCallsRow');
    const cal = $('useCalendarRow');
    if (!first || !first.parentElement) return;
    const r = document.createElement('div');
    r.className = 'row pf-srow';
    r.id = 'pfRow';
    r.innerHTML = '<div class="row-main"><div class="row-t">Check before a meeting</div>'
      + '<div class="row-d" id="pfRowDesc">See in about 20 seconds that Waffler hears you and the call.</div>'
      + '<div class="row-d pf-srow-last" id="pfRowLast"></div>'
      + '<div class="row-d pf-srow-cost" id="pfRowCost" hidden></div></div>'
      + '<button type="button" class="btn btn-sec btn-sm" id="pfRowGo" aria-describedby="pfRowDesc pfRowLast">Check now</button>';
    first.parentElement.insertBefore(r, first);
    r.querySelector('#pfRowGo').addEventListener('click', () => window.wafflerPreflightOpen('settings'));
    if (cal) {
      const o = document.createElement('div');
      o.className = 'row';
      o.id = 'pfOfferRow';
      o.hidden = true;
      o.innerHTML = '<div class="row-main"><div class="row-t"><label for="pfOfferToggle">Offer a check before calendar meetings</label></div>'
        + '<div class="row-d" id="pfOfferDesc">About five minutes before a meeting with others. Off unless you turn it on.</div></div>'
        + '<input type="checkbox" class="tog" role="switch" id="pfOfferToggle" aria-describedby="pfOfferDesc">';
      cal.insertAdjacentElement('afterend', o);
      o.querySelector('input').addEventListener('change', (e) => {
        call('offer', { on: !!e.target.checked }).then((res) => { if (!res || !res.ok) refreshRow(); });
      });
    }
  }

  let rowState = null;
  function refreshRow() {
    buildRows();
    if (!$('pfRow')) return Promise.resolve();
    return call('status').then((s) => {
      if (!s || s.ok === false) return;
      rowState = s;
      paintRow();
    });
  }

  function paintRow() {
    const s = rowState;
    if (!s) return;
    const last = $('pfRowLast'), cost = $('pfRowCost');
    if (last) {
      last.textContent = s.phase === 'running' ? 'A check is running.' : (s.last ? V.lastLine(s.last, nowS()) : 'Not checked yet.');
      last.dataset.kind = s.phase !== 'running' && s.last ? (s.last.kind || '') : '';
    }
    if (cost) { cost.textContent = s.cost || ''; cost.hidden = !s.cost; }
    const offerRow = $('pfOfferRow');
    if (offerRow && s.offer) {
      offerRow.hidden = !s.offer.available;
      const tog = $('pfOfferToggle');
      if (tog && document.activeElement !== tog) tog.checked = !!s.offer.on;
      const desc = $('pfOfferDesc');
      if (desc) desc.textContent = s.offer.calendar_on
        ? 'About five minutes before a meeting with others. Off unless you turn it on.'
        : 'About five minutes before a meeting with others. Needs Use my calendar, above.';
    }
  }

  window.wafflerPreflightOpen = function (from) { open(typeof from === 'string' ? from : 'settings'); };

  document.addEventListener('DOMContentLoaded', () => {
    build();
    buildRows();
    // Settings, General opened: the row says how things stand now.
    document.querySelectorAll('#navSettings, .snav-item[data-sec="general"]').forEach((el) => {
      el.addEventListener('click', () => window.setTimeout(refreshRow, 120));
    });
  });
  window.addEventListener('pywebviewready', () => window.setTimeout(refreshRow, 400));
  document.addEventListener('visibilitychange', () => { if (!document.hidden) refreshRow(); });
  // "Checked 9 minutes ago" keeps time while Settings is on screen.
  window.setInterval(() => { if (document.body.dataset.page === 'settings' && !document.hidden) paintRow(); }, 30000);
})();
