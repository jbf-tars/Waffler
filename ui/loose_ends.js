// Loose Ends on Home, and its rows in Settings, Privacy and data.
//
// Things the person said they'd do, in their own words, from their dictations
// and their own lines in meetings, found on this computer (src/loose_ends.py,
// src/loose_ends_store.py, src/loose_ends_app.py). One bridge call does it all:
// pywebview.api.loose_ends(action, args), with action "view", "answer",
// "draft", "source", "catch_up" or "settings" (app.py Api.loose_ends).
//
// Each promise shows its exact words, where they came from and when, who it
// was to, and when it is due if a time was said. Four answers: Done (the
// circle), Remind me (it goes until the day chosen), Draft it (a follow-up to
// read and copy; nothing is sent) and Not a promise (Waffler leaves lines like
// it alone from then on). Each can be undone for a few seconds.
//
// The view's words (dates, where it came from) are worked out by the pure
// functions at the top, which tests/test_loose_ends_ui.py runs with Node.
(function (root, factory) {
  'use strict';
  const view = factory();
  if (typeof module === 'object' && module.exports) { module.exports = view; return; }
  root.LooseEndsView = view;
})(typeof window !== 'undefined' ? window : this, function () {
  'use strict';

  const DAYS = ['Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday'];
  const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
  const GROUPS = [['today', 'Today'], ['week', 'This week'], ['later', 'Later'], ['nodate', 'No date']];

  // "2026-12-11" as a local day, at noon (no daylight-saving edge).
  function day(iso) {
    const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(String(iso || ''));
    return m ? new Date(+m[1], +m[2] - 1, +m[3], 12) : null;
  }
  function isoDay(d) {
    const p = (n) => String(n).padStart(2, '0');
    return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`;
  }
  function daysBetween(a, b) { return Math.round((b - a) / 86400000); }
  function short(d) { return `${DAYS[d.getDay()].slice(0, 3)} ${d.getDate()} ${MONTHS[d.getMonth()]}`; }

  // When it is due, in a word or two, and how it should look.
  function dueLabel(item, todayIso) {
    const due = day(item && item.due), today = day(todayIso);
    if (!due || !today) return null;
    const n = daysBetween(today, due);
    if (n < 0) return { text: n === -1 ? 'Due yesterday' : `Due ${short(due)}`, tone: 'late' };
    if (n === 0) return { text: 'Due today', tone: 'today' };
    if (n === 1) return { text: 'Due tomorrow', tone: 'soon' };
    if (n < 7) return { text: `Due ${DAYS[due.getDay()]}`, tone: 'soon' };
    return { text: `Due ${short(due)}`, tone: '' };
  }

  // When something was said: "9:41", "yesterday", "Tuesday", "3 Dec".
  function whenLabel(stamp, todayIso) {
    const d = new Date(stamp), today = day(todayIso);
    if (isNaN(d) || !today) return '';
    const n = daysBetween(day(isoDay(d)), today);
    if (n <= 0) return d.toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit' });   // as the Journal writes it
    if (n === 1) return 'yesterday';
    if (n < 7) return DAYS[d.getDay()];
    return `${d.getDate()} ${MONTHS[d.getMonth()]}`;
  }

  function sourceText(src, todayIso) {
    if (!src) return '';
    const when = whenLabel(src.at, todayIso);
    if (src.kind === 'meeting') {
      const name = src.title || 'a meeting';
      return (src.line === 'next_step' ? `Next step from ${name}` : name) + (when ? ` · ${when}` : '');
    }
    return (src.app || 'A dictation') + (when ? ` · ${when}` : '');
  }

  // Where a promise came from, and how many other times it was said.
  function sourceLabel(item, todayIso) {
    const main = sourceText(item && item.source, todayIso);
    const more = (item && Array.isArray(item.sources)) ? item.sources.length : 0;
    return more ? `${main} · said ${more === 1 ? 'twice' : (more + 1) + ' times'}` : main;
  }

  // The days "Remind me" offers.
  function remindChoices(todayIso) {
    const today = day(todayIso);
    if (!today) return [];
    const add = (n) => { const d = new Date(today); d.setDate(d.getDate() + n); return d; };
    const out = [{ label: 'Tomorrow', date: isoDay(add(1)) }];
    const toMonday = ((8 - today.getDay()) % 7) || 7;
    if (toMonday > 1 && toMonday < 7) out.push({ label: 'Monday', date: isoDay(add(toMonday)) });   // on a Monday, "In a week" is it
    out.push({ label: 'In a week', date: isoDay(add(7)) });
    return out;
  }

  function quoteText(item) {
    const q = String((item && item.quote) || '').trim();
    return (item && item.cut_left ? '…' : '') + q + (item && item.cut_right ? '…' : '');
  }

  function countLabel(n) { return n === 1 ? '1 open' : `${n} open`; }

  // The groups as Home draws them: the soonest first, at most `limit` rows
  // until the person asks for all of them. {groups: [[key, title, rows]],
  // hidden: how many more}.
  function shown(groups, limit, all) {
    const out = [];
    let left = all ? Infinity : limit, hidden = 0;
    GROUPS.forEach(([key, title]) => {
      const rows = (groups && groups[key]) || [];
      const take = rows.slice(0, Math.max(0, left));
      hidden += rows.length - take.length;
      left -= take.length;
      if (take.length) out.push([key, title, take]);
    });
    return { groups: out, hidden };
  }

  return { GROUPS, dueLabel, whenLabel, sourceLabel, sourceText, remindChoices, quoteText, countLabel, shown, day, isoDay };
});

// ── The card and the Settings rows (the window only) ─────────────────────────
(function () {
  'use strict';
  if (typeof document === 'undefined') return;
  const V = window.LooseEndsView;
  const $ = (id) => document.getElementById(id);
  const api = () => (window.pywebview && window.pywebview.api) || null;
  const esc = (s) => String(s == null ? '' : s).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const icon = (name) => (window.WafflerIcons ? window.WafflerIcons.icon(name) : '');
  const UNDO_MS = 7000;
  const SHORT_LIST = 4;             // rows on Home until "Show all"

  let state = null;                 // the last view from Python
  let panel = { id: '', kind: '' }; // the one open panel: "remind", "draft" or "source"
  let drafts = {};                  // id -> {text, how}
  let sources = {};                 // id -> what it came from
  let undo = null;                  // {id, words, timer}
  let showOlder = false;
  let showAll = false;

  async function call(action, args) {
    const a = api();
    if (!a || !a.loose_ends) return null;
    try { return await a.loose_ends(action, args || {}); } catch (e) { return null; }
  }

  async function refresh() {
    const v = await call('view');
    if (v && v.ok) { state = v; render(); renderSettings(); }
    return v;
  }

  function card() { return $('looseEnds'); }

  // ── drawing ────────────────────────────────────────────────────────────
  function render() {
    const box = card();
    if (!box) return;
    const searching = !!(($('searchInput') || {}).value || '').trim();
    const firstRun = $('emptyState') && !$('emptyState').hidden;
    if (!state || !state.on || searching || firstRun) { box.hidden = true; return; }
    box.hidden = false;
    const groups = state.groups || {};
    const total = Number(state.open) || 0;
    const older = Array.isArray(state.older) ? state.older : [];
    if (!total && !older.length && !(undo && undo.id)) {
      box.innerHTML = emptyHtml();
      wire(box);
      return;
    }
    let html = '<header class="le-head">'
      + '<span class="le-mark" aria-hidden="true">' + (window.WafflerIcons ? window.WafflerIcons.waffle({ size: 20 }) : '') + '</span>'
      + '<h2 class="le-title" id="leTitle">Loose ends</h2>'
      + (total ? `<span class="le-count">${esc(V.countLabel(total))}</span>` : '')
      + '</header>'
      + '<p class="le-sub">Things you said you’d do, in your own words.</p>';
    // An open panel on a row past the short list shows the whole list.
    const inShort = V.shown(groups, SHORT_LIST, false).groups.some(([, , rows]) => rows.some((r) => r.id === panel.id));
    const list = V.shown(groups, SHORT_LIST, showAll || (!!panel.id && !inShort));
    list.groups.forEach(([key, title, rows]) => {
      html += `<section class="le-group" aria-label="${esc(title)}"><h3 class="le-gt">${esc(title)}</h3><ul class="le-list">`
        + rows.map(itemHtml).join('') + '</ul></section>';
    });
    if (list.hidden) html += `<button type="button" class="le-more" data-le="all">Show all ${total}</button>`;
    else if (showAll && total > SHORT_LIST) html += '<button type="button" class="le-more" data-le="all">Show fewer</button>';
    if (older.length) {
      html += showOlder
        ? `<section class="le-group" aria-label="Older"><h3 class="le-gt">Older</h3><ul class="le-list">${older.map(itemHtml).join('')}</ul></section>`
          + '<button type="button" class="le-more" data-le="older">Hide older ones</button>'
        : `<button type="button" class="le-more" data-le="older">${older.length === 1 ? '1 older one' : older.length + ' older ones'}</button>`;
    }
    if (state.nudged_today && state.nudge) {
      html += '<p class="le-foot">You get one quiet reminder like this each morning. '
        + '<button type="button" class="le-link" data-le="nudge-off">Don’t show these</button></p>';
    }
    box.innerHTML = html;
    wire(box);
  }

  function emptyHtml() {
    const looked = !!state.caught_up_at;
    const busy = !!state.catching_up;
    return '<div class="le-empty">'
      + '<span class="le-empty-mark" aria-hidden="true">' + (window.WafflerIcons ? window.WafflerIcons.waffle({ levels: 'empty', size: 36 }) : '') + '</span>'
      + '<div class="le-empty-b"><h2 class="le-title" id="leTitle">Loose ends</h2>'
      + '<p class="le-empty-t">When you say you’ll do something, in a message or a meeting, Waffler keeps it here.</p>'
      + (looked ? '<p class="le-empty-d">Nothing open from the last two weeks either.</p>'
        : `<button type="button" class="btn btn-sec btn-sm le-look" data-le="lookback"${busy ? ' disabled' : ''}>${busy ? 'Looking back…' : 'Look back over the last 14 days'}</button>`)
      + '</div></div>';
  }

  function findItem(id) {
    if (!state) return null;
    const all = [].concat(...V.GROUPS.map(([k]) => (state.groups || {})[k] || []), state.older || []);
    return all.find((x) => x.id === id) || null;
  }

  function itemHtml(it) {
    if (undo && undo.id === it.id) return `<li class="le-item is-gone" data-id="${esc(it.id)}">${undoHtml()}</li>`;
    const due = V.dueLabel(it, state.today);
    const open = panel.id === it.id ? panel.kind : '';
    const meta = [];
    if (it.person) meta.push(`<span class="le-to">To ${esc(it.person)}</span>`);
    if (due) meta.push(`<span class="le-due${due.tone ? ' is-' + due.tone : ''}">${esc(due.text)}</span>`);
    meta.push(`<span class="le-src">${esc(V.sourceLabel(it, state.today))}</span>`);
    const label = V.quoteText(it);
    return `<li class="le-item${open ? ' is-open' : ''}" data-id="${esc(it.id)}">`
      + `<button type="button" class="le-check" data-le="done" aria-label="Done: ${esc(label)}" title="Done">${icon('check')}</button>`
      + '<div class="le-body">'
      + `<button type="button" class="le-quote" data-le="source" aria-expanded="${open === 'source'}" title="Show where you said this">“${esc(label)}”</button>`
      + `<div class="le-meta">${meta.join('<span class="le-dot" aria-hidden="true"></span>')}</div>`
      + looksDoneHtml(it)
      + (open ? `<div class="le-panel">${panelHtml(it, open)}</div>` : '')
      + '</div>'
      + '<div class="le-acts">'
      + `<button type="button" class="le-act${open === 'remind' ? ' is-on' : ''}" data-le="remind" aria-expanded="${open === 'remind'}">${icon('clock')}<span>Remind me</span></button>`
      + `<button type="button" class="le-act${open === 'draft' ? ' is-on' : ''}" data-le="draft" aria-expanded="${open === 'draft'}">${icon('pencil')}<span>Draft it</span></button>`
      + `<button type="button" class="le-act" data-le="not">${icon('x')}<span>Not a promise</span></button>`
      + '</div></li>';
  }

  function looksDoneHtml(it) {
    const ld = it.looks_done;
    if (!ld || ld.declined || !ld.quote) return '';
    const src = ld.source || {};
    const when = V.whenLabel(ld.at, state.today);
    const at = when ? (when.includes(':') ? ` at ${when}` : ` ${when}`) : '';
    const where = src.kind === 'meeting' ? ` in ${src.title || 'a meeting'}${at}` : (src.app ? ` in ${src.app}${at}` : at);
    const verb = src.kind === 'meeting' ? 'said' : 'wrote';
    return '<div class="le-kept"><span class="le-kept-t"><b>Looks done?</b> '
      + `You ${verb} “${esc(ld.quote)}”${esc(where)}.</span>`
      + '<span class="le-kept-a"><button type="button" class="btn btn-sec btn-sm" data-le="kept-yes">Yes, it’s done</button>'
      + '<button type="button" class="le-link" data-le="kept-no">Not yet</button></span></div>';
  }

  function undoHtml() {
    return `<span class="le-undo-t">${esc(undo.words)}</span><button type="button" class="le-link" data-le="undo" data-undo="${esc(undo.id)}">Undo</button>`;
  }

  function panelHtml(it, kind) {
    if (kind === 'remind') {
      const choices = V.remindChoices(state.today);
      const min = choices.length ? choices[0].date : '';
      return '<div class="le-remind" role="group" aria-label="Remind me">'
        + '<span class="le-pt">Bring it back</span>'
        + choices.map((c) => `<button type="button" class="le-chip" data-le="snooze" data-day="${esc(c.date)}">${esc(c.label)}</button>`).join('')
        + `<label class="le-pick"><span class="sr-only">Pick a day</span><input type="date" class="input le-date" min="${esc(min)}" data-le-date="1"></label>`
        + '</div>';
    }
    if (kind === 'draft') {
      const d = drafts[it.id];
      if (!d) return '<p class="le-wait">Writing a draft…</p>';
      if (d.error) return `<p class="le-err" role="alert">${esc(d.error)}</p>`;
      const note = d.how === 'model' ? 'Written by your writing model, from your own words. Nothing has been sent.'
        : 'A simple start, made on this computer. Nothing has been sent.';
      const rows = Math.min(12, Math.max(5, String(d.text || '').split('\n').length + 2));
      return '<div class="le-draft">'
        + `<label class="le-pt" for="leDraft_${esc(it.id)}">${it.person ? 'Draft for ' + esc(it.person) : 'Draft'}</label>`
        + `<textarea class="input le-ta" id="leDraft_${esc(it.id)}" rows="${rows}" spellcheck="true">${esc(d.text)}</textarea>`
        + '<div class="le-draft-f"><span class="le-draft-a">'
        + `<button type="button" class="btn btn-pri btn-sm" data-le="copy">${icon('copy')}<span>Copy</span></button>`
        + '<button type="button" class="btn btn-quiet btn-sm" data-le="close">Close</button></span>'
        + `<span class="le-note">${esc(note)}</span></div></div>`;
    }
    if (kind === 'source') {
      const s = sources[it.id];
      if (!s) return '<p class="le-wait">Finding it…</p>';
      if (!s.ok) return `<p class="le-err" role="alert">${esc(s.error || 'That couldn’t be found.')}</p>`;
      if (s.kind === 'dictation') {
        const text = String(s.text || '');
        const a = Number(s.start), b = Number(s.end);
        const body = a >= 0 && b > a
          ? esc(text.slice(Math.max(0, a - 160), a)).replace(/^/, a > 160 ? '…' : '') + `<mark>${esc(text.slice(a, b))}</mark>` + esc(text.slice(b, b + 200)) + (text.length > b + 200 ? '…' : '')
          : esc(text.slice(0, 360));
        return `<div class="le-src-peek"><span class="le-pt">${esc(V.sourceText(it.source, state.today))}</span>`
          + `<p class="le-peek-text">${body}</p>`
          + '<button type="button" class="btn btn-quiet btn-sm" data-le="journal">Show in your Journal</button></div>';
      }
      const lines = (s.lines || []).map((ln) => `<p class="le-line${ln.it ? ' is-it' : ''}"><span class="le-who">${esc(ln.who)}</span><span>${esc(ln.text)}</span></p>`).join('');
      return `<div class="le-src-peek"><span class="le-pt">${esc(V.sourceText(it.source, state.today))}</span>`
        + (lines || '<p class="le-peek-text">From the meeting’s notes.</p>')
        + '<button type="button" class="btn btn-quiet btn-sm" data-le="meeting">Open the meeting</button></div>';
    }
    return '';
  }

  // ── answers ────────────────────────────────────────────────────────────
  function wire(box) {
    box.querySelectorAll('[data-le]').forEach((el) => {
      el.addEventListener('click', (ev) => onAct(ev, el));
    });
    // A draft is shown whole: the box grows to its words.
    box.querySelectorAll('.le-ta').forEach((ta) => { ta.style.height = 'auto'; ta.style.height = (ta.scrollHeight + 2) + 'px'; });
    box.querySelectorAll('[data-le-date]').forEach((el) => {
      el.addEventListener('change', () => {
        const li = el.closest('.le-item');
        if (li && el.value) answer(li.dataset.id, 'snooze', el.value);
      });
    });
  }

  function onAct(ev, el) {
    const what = el.dataset.le;
    const li = el.closest('.le-item');
    const id = li ? li.dataset.id : '';
    if (what === 'older') { showOlder = !showOlder; render(); return; }
    if (what === 'all') { showAll = !showAll; render(); return; }
    if (what === 'lookback') { lookBack(el); return; }
    if (what === 'nudge-off') { setSetting('nudge', false); return; }
    if (what === 'undo') { doUndo(el.dataset.undo); return; }
    if (!id) return;
    if (what === 'done') { answer(id, 'done'); return; }
    if (what === 'not') { answer(id, 'not_promise'); return; }
    if (what === 'kept-yes') { answer(id, 'looks_done_yes'); return; }
    if (what === 'kept-no') { answer(id, 'looks_done_no'); return; }
    if (what === 'snooze') { answer(id, 'snooze', el.dataset.day); return; }
    if (what === 'close') { panel = { id: '', kind: '' }; render(); return; }
    if (what === 'copy') { copyDraft(id, el); return; }
    if (what === 'journal') { openJournal(id); return; }
    if (what === 'meeting') { openMeeting(id); return; }
    if (what === 'remind' || what === 'draft' || what === 'source') {
      const same = panel.id === id && panel.kind === what;
      panel = same ? { id: '', kind: '' } : { id, kind: what };
      render();
      if (!same && what === 'draft' && !drafts[id]) loadDraft(id);
      if (!same && what === 'source' && !sources[id]) loadSource(id);
      if (!same) focusPanel(id);
    }
  }

  const SAID = {
    done: 'Done.', not_promise: 'Got it. Waffler won’t flag lines like this again.',
    looks_done_yes: 'Done.', looks_done_no: '',
  };

  // Where a promise is drawn now: its group and its place in it.
  function locate(id) {
    for (const [k] of V.GROUPS) {
      const rows = (state.groups || {})[k] || [];
      const i = rows.findIndex((x) => x.id === id);
      if (i >= 0) return { k, i, item: rows[i] };
    }
    const i = (state.older || []).findIndex((x) => x.id === id);
    return i >= 0 ? { k: 'older', i, item: state.older[i] } : null;
  }

  async function answer(id, action, until) {
    const where = state ? locate(id) : null;
    const res = await call('answer', { id, action, until: until || null });
    if (!res || !res.ok) { flash((res && res.error) || 'That didn’t work. Try again.'); return; }
    if (panel.id === id) panel = { id: '', kind: '' };
    state = res.view || state;
    let words = SAID[action];
    if (action === 'snooze') {
      const d = V.day(until);
      words = d ? `Waffler will bring this back on ${d.toLocaleDateString('en-GB', { weekday: 'long', day: 'numeric', month: 'long' })}.` : 'Snoozed.';
    }
    if (words && where) {
      // The line stays where it was, as "Done. Undo", for a few seconds.
      const rows = where.k === 'older' ? (state.older = (state.older || []).slice())
        : (state.groups[where.k] = ((state.groups || {})[where.k] || []).slice());
      if (!rows.some((x) => x.id === id)) rows.splice(Math.min(where.i, rows.length), 0, where.item);
    }
    setUndo(words ? { id, words } : null);
    render();
  }

  function setUndo(u) {
    if (undo && undo.timer) clearTimeout(undo.timer);
    undo = u;
    if (u) u.timer = setTimeout(() => { undo = null; refresh(); }, UNDO_MS);
  }

  async function doUndo(id) {
    if (!id) return;
    const res = await call('answer', { id, action: 'undo' });
    setUndo(null);
    if (res && res.ok) state = res.view || state;
    render();
  }

  async function loadDraft(id) {
    const res = await call('draft', { id });
    drafts[id] = res && res.ok ? { text: res.text, how: res.how } : { error: (res && res.error) || 'A draft couldn’t be written just now.' };
    if (panel.id === id && panel.kind === 'draft') { render(); focusPanel(id); }
  }

  async function loadSource(id) {
    sources[id] = (await call('source', { id })) || { ok: false };
    if (panel.id === id && panel.kind === 'source') render();
  }

  function focusPanel(id) {
    const li = card() && card().querySelector(`.le-item[data-id="${CSS.escape(id)}"]`);
    const target = li && (li.querySelector('.le-ta') || li.querySelector('.le-panel button'));
    if (target) target.focus({ preventScroll: true });
  }

  async function copyDraft(id, btn) {
    const ta = card() && card().querySelector(`#leDraft_${CSS.escape(id)}`);
    const text = ta ? ta.value : ((drafts[id] || {}).text || '');
    if (typeof window.copyItem === 'function') { window.copyItem(text, btn); return; }
    try { await navigator.clipboard.writeText(text); btn.classList.add('is-done'); } catch (e) { /* the textarea is there to copy from */ }
  }

  function openJournal(id) {
    const it = findItem(id);
    if (!it || typeof showPage !== 'function') return;
    showPage('home');
    const cardEl = document.querySelector(`#transcriptFeed .transcript-card[data-id="${Number(it.source.id)}"]`);
    if (cardEl) {
      cardEl.scrollIntoView({ block: 'center' });
      cardEl.classList.add('new');
      setTimeout(() => cardEl.classList.remove('new'), 3000);
      return;
    }
    // Further down than the page has drawn: the Journal's own search finds it.
    const box = $('searchInput');
    const words = String(it.quote || '').split(/\s+/).slice(0, 6).join(' ');
    if (box && typeof window.onSearchInput === 'function') { box.value = words; window.onSearchInput(words); box.focus(); }
  }

  function openMeeting(id) {
    const it = findItem(id);
    if (!it || !it.source || it.source.kind !== 'meeting') return;
    if (typeof showPage === 'function') showPage('meetings');
    const f = $('mtFrame');
    const send = () => { try { if (f && f.contentWindow && f.getAttribute('src')) f.contentWindow.postMessage({ type: 'meetings-open', id: it.source.id }, '*'); } catch (e) { /* not loaded yet */ } };
    send(); setTimeout(send, 400); setTimeout(send, 1200);
  }

  function flash(words) {
    if (typeof window.showToast === 'function') window.showToast(words, 'error');
  }

  async function lookBack(btn) {
    if (btn) { btn.disabled = true; btn.textContent = 'Looking back…'; }
    const res = await call('catch_up', {});
    if (!res || !res.ok) {
      if (btn) { btn.disabled = false; btn.textContent = 'Look back over the last 14 days'; }
      flash((res && res.error) || 'That didn’t work. Try again.');
    }
  }

  // ── Settings, Privacy and data ─────────────────────────────────────────
  function renderSettings() {
    if (!state) return;
    const on = $('leOn');
    if (on) on.checked = !!state.on;
    const nudge = $('leNudge');
    if (nudge) nudge.checked = !!state.nudge;
    const check = $('leCheck');
    if (check) check.checked = !!state.model_check;
    ['leNudgeRow', 'leLookRow'].forEach((rid) => { const r = $(rid); if (r) r.hidden = !state.on; });
    const cr = $('leCheckRow');
    if (cr) cr.hidden = !state.on || !state.writer;
    const look = $('leLookBtn');
    if (look) {
      look.disabled = !!state.catching_up;
      look.textContent = state.catching_up ? 'Looking back…' : (state.caught_up_at ? 'Look again' : 'Look back');
    }
    const lookD = $('leLookDesc');
    if (lookD) lookD.textContent = state.caught_up_at ? 'Done. Waffler looked through your last 14 days of dictations and meetings.'
      : 'Once, now: your dictations and meetings from the last 14 days. Nothing in them is changed.';
  }

  async function setSetting(key, value) {
    const res = await call('settings', { [key]: !!value });
    if (res && res.ok) { state = res; render(); renderSettings(); if (state.on) refresh(); }
    else { flash((res && res.error) || 'Couldn’t change that setting. Try again.'); renderSettings(); }
  }

  window.leSetting = function (key, value) { setSetting(key, value); };
  window.leLookBack = function (btn) { lookBack(btn); };

  // ── Python calls these ─────────────────────────────────────────────────
  // Something changed: a promise was found, looked done, or went.
  window.waffler_loose_ends_changed = function (extra) {
    refresh().then(() => {
      if (extra && typeof extra.caught_up === 'number' && typeof window.showToast === 'function') {
        const n = extra.caught_up;
        window.showToast(n ? `Found ${n} from the last two weeks.` : 'Nothing open from the last two weeks.', 'success');
      }
    });
  };
  // The morning reminder's "Show": Home, at the list.
  window.waffler_loose_ends_focus = function () {
    if (typeof showPage === 'function') showPage('home');
    refresh().then(() => {
      const box = card();
      if (!box || box.hidden) return;
      box.scrollIntoView({ block: 'start', behavior: 'smooth' });
      box.classList.add('is-flash');
      setTimeout(() => box.classList.remove('is-flash'), 1600);
    });
  };

  document.addEventListener('DOMContentLoaded', () => {
    const search = $('searchInput');
    if (search) search.addEventListener('input', () => render());
    const first = $('emptyState');
    if (first && 'MutationObserver' in window) new MutationObserver(() => render()).observe(first, { attributes: true, attributeFilter: ['hidden'] });
    const navHome = $('navHome');
    if (navHome) navHome.addEventListener('click', () => refresh());
    setTimeout(refresh, 600);
  });
  window.addEventListener('pywebviewready', () => setTimeout(refresh, 300));
})();
