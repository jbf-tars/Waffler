// The Meetings sheet's engine settings (index.html, "Meetings" in Settings):
// record the computer's sound, the microphone, keep the audio, write notes when
// a meeting ends. They belong to the meetings engine (src/meetings/store.py),
// so they are read with GET /app and saved with PUT /settings through the same
// bridge the Meetings page uses (app.py meetings_api, src/meetings_bridge.py).
//
// Two rows and two more groups are built here, under the Meetings rows, so
// index.html is left as it is:
//  * Live words (src/meetings/live.py): on or off, and, with no speech model
//    on this computer, whether the person's own key writes them (with its cost).
//  * Let them know (src/meeting_notice.py): whether "Tell them you're
//    recording?" is offered when a call is recorded, and the words of the note.
//  * People Waffler knows (src/meetings/people_memory.py, the people API in
//    docs/dev-notes/people.md): recognising voices on or off (off until the
//    person turns it on; turning it on fetches the voice model once:
//    src/meetings/voice_download.py), and each person with Rename, Merge and
//    Forget. Kept on this computer.
(function () {
  'use strict';
  const TOGGLES = { capture_system_audio: 'mtSysAudioToggle', keep_audio: 'mtKeepAudioToggle', auto_enhance: 'mtAutoNotesToggle',
    notice_reminder: 'mtNoticeOfferToggle', recognise_voices: 'mtRecogniseToggle' };
  let noticeDefault = '';
  let noticeMax = 400;

  function bridge(method, path, body) {
    const api = window.pywebview && window.pywebview.api;
    if (!api || !api.meetings_api) return Promise.reject(new Error('not ready'));
    return api.meetings_api(method, path, body || null).then((r) => {
      if (!r || r.status >= 400) throw new Error((r && r.body && r.body.detail) || 'Something went wrong.');
      return r.body;
    });
  }

  // ── small builders (no markup strings: every part is made as an element) ──
  function el(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined) e.textContent = text;
    return e;
  }
  function switchRow(id, toggleId, title, desc) {
    const row = el('div', 'row'); row.id = id;
    const main = el('div', 'row-main');
    const t = el('div', 'row-t'); const label = el('label', '', title); label.htmlFor = toggleId; t.appendChild(label);
    const d = el('div', 'row-d', desc); d.id = toggleId + 'Desc';
    main.append(t, d);
    const tog = el('input', 'tog'); tog.type = 'checkbox'; tog.id = toggleId;
    tog.setAttribute('role', 'switch'); tog.setAttribute('aria-describedby', d.id);
    row.append(main, tog);
    return row;
  }
  function button(cls, text, onClick) {
    const b = el('button', cls, text); b.type = 'button';
    if (onClick) b.addEventListener('click', onClick);
    return b;
  }

  // ── let them know ────────────────────────────────────────────────────────
  function buildNotice(sheet) {
    const offer = switchRow('mtNoticeOfferRow', 'mtNoticeOfferToggle', 'Offer to let them know',
      'When you record a call, Waffler offers to paste a short note in its chat.');
    offer.querySelector('input').addEventListener('change', (e) => window.setMeetingSetting('notice_reminder', e.target.checked));

    const row = el('div', 'row row-sig'); row.id = 'mtNoticeRow';
    const main = el('div', 'row-main');
    const t = el('div', 'row-t'); const label = el('label', '', 'The note'); label.htmlFor = 'mtNoticeText'; t.appendChild(label);
    const d = el('div', 'row-d', 'Pasted or copied only when you click. Waffler never sends it by itself.'); d.id = 'mtNoticeDesc';
    const ta = el('textarea', 'input sig-ta mt-notice-ta'); ta.id = 'mtNoticeText'; ta.rows = 3;
    ta.setAttribute('aria-describedby', 'mtNoticeDesc mtNoticeCount'); ta.spellcheck = true;
    const foot = el('div', 'sig-foot');
    const reset = button('link-btn mt-notice-reset', "Use Waffler's words", () => { ta.value = noticeDefault; count(); save(); });
    reset.id = 'mtNoticeReset';
    const counter = el('span', 'sig-counter'); counter.id = 'mtNoticeCount';
    foot.append(reset, counter);
    main.append(t, d, ta, foot);
    row.appendChild(main);

    function count() {
      const n = ta.value.length;
      counter.textContent = n + ' / ' + noticeMax;
      counter.classList.toggle('is-over', n > noticeMax);
      reset.hidden = ta.value.trim() === noticeDefault;
    }
    let timer = 0;
    function save() {
      window.clearTimeout(timer);
      const words = ta.value.replace(/\s+/g, ' ').trim();
      bridge('PUT', '/settings', { recording_notice: !words || words === noticeDefault ? '' : words.slice(0, noticeMax) })
        .catch(() => load());
    }
    ta.addEventListener('input', () => { count(); window.clearTimeout(timer); timer = window.setTimeout(save, 700); });
    ta.addEventListener('blur', save);
    ta._count = count;
    sheet.append(offer, row);
  }

  // ── live words (src/meetings/live.py) ────────────────────────────────────
  // What is said shows on the Meetings page within a couple of seconds, a
  // draft the transcript replaces, never saved: on by default when the speech
  // model is on this computer. With no model, the person's own key can write
  // them, only when they turn it on, with what it costs said under it.
  function buildLive(after) {
    const row = switchRow('mtLiveRow', 'mtLiveToggle', 'Live words',
      "What's said shows in a couple of seconds, until the transcript replaces it. Never saved.");
    row.querySelector('input').addEventListener('change', (e) => window.setMeetingSetting('live_words', e.target.checked));
    const cloud = switchRow('mtLiveCloudRow', 'mtLiveCloudToggle', 'Live words with my key', '');
    cloud.querySelector('input').addEventListener('change', (e) => window.setMeetingSetting('live_words_cloud', e.target.checked));
    cloud.hidden = true;
    after.insertAdjacentElement('afterend', row);
    row.insertAdjacentElement('afterend', cloud);
  }

  function showLive(app) {
    const s = (app && app.settings) || {};
    const live = (app && app.live) || {};
    const on = s.live_words !== false;
    const tog = document.getElementById('mtLiveToggle');
    if (tog) tog.checked = on;
    const desc = document.getElementById('mtLiveToggleDesc');
    if (desc) {
      desc.textContent = live.local
        ? "What's said shows in a couple of seconds, until the transcript replaces it. Made here, never saved."
        : live.provider ? 'Needs the free speech model on this computer, or your key below.'
          : 'Needs the free speech model on this computer.';
    }
    const cloud = document.getElementById('mtLiveCloudRow');
    if (!cloud) return;
    cloud.hidden = !!live.local || !live.provider || !on;
    const ct = document.getElementById('mtLiveCloudToggle');
    if (ct) ct.checked = s.live_words_cloud === true;
    const cd = document.getElementById('mtLiveCloudToggleDesc');
    if (cd) cd.textContent = live.cost || '';
  }

  // ── people Waffler knows ────────────────────────────────────────────────
  let people = [];
  let open = { id: '', what: '' };          // the person whose Rename, Merge or Forget is open
  let voiceModel = false;
  let recognising = false;
  let voicePoll = 0;
  const VOICE_ABOUT = 'Waffler remembers the voices of people you name, on this computer only. You can forget any of them below.';

  // The line under the switch about the voice model: its size before it is
  // fetched, how far a fetch has got, or why it failed (voice_download.py).
  function voiceStatus(on, dl) {
    const mb = dl.size_mb || 27;
    if (dl.state === 'downloading') return 'Downloading the voice model (' + mb + ' MB)… ' + (dl.percent || 0) + '%';
    if (dl.state === 'failed' && on) return dl.error || 'The voice model couldn’t be downloaded.';
    if (!on && dl.state !== 'ready') return 'Turning this on downloads the voice model (' + mb + ' MB), once.';
    return '';
  }

  function about(p) {
    if (p.me) return p.voice ? 'Your own voice, from your microphone' : 'You';
    const bits = [];
    if (p.meetings) bits.push(p.meetings === 1 ? 'In 1 meeting' : 'In ' + p.meetings + ' meetings');
    if (p.voice && voiceModel) bits.push('voice learned');
    if (p.recognised) bits.push(p.recognised === 1 ? 'recognised once' : 'recognised ' + p.recognised + ' times');
    return bits.join(' · ') || 'Not in any meeting now';
  }

  function drawPeople() {
    const list = document.getElementById('mtPeopleList');
    if (!list) return;
    list.textContent = '';
    if (!people.length) {
      const row = el('div', 'row ppl-empty');
      row.appendChild(el('div', 'row-d', recognising
        ? "No one yet. When you name a speaker in a meeting, they're listed here."
        : 'No one. Waffler isn’t remembering anyone’s voice.'));
      list.appendChild(row);
      return;
    }
    people.forEach((p) => {
      const row = el('div', 'row ppl-row'); row.dataset.id = p.id;
      const main = el('div', 'row-main');
      main.append(el('div', 'row-t', p.me ? 'You' : p.name), el('div', 'row-d', about(p)));
      const acts = el('div', 'ppl-acts');
      if (!p.me) {
        acts.append(button('btn btn-sec btn-sm', 'Rename', () => toggle(p.id, 'rename')),
          button('btn btn-sec btn-sm', 'Merge', () => toggle(p.id, 'merge')));
      }
      acts.append(button('btn btn-quiet btn-sm ppl-forget', p.me ? 'Forget my voice' : 'Forget', () => toggle(p.id, 'forget')));
      row.append(main, acts);
      list.appendChild(row);
      if (open.id === p.id) list.appendChild(editor(p));
    });
  }

  function toggle(id, what) {
    open = open.id === id && open.what === what ? { id: '', what: '' } : { id, what };
    drawPeople();
    const field = document.querySelector('#mtPeopleList .ppl-edit input, #mtPeopleList .ppl-edit select, #mtPeopleList .ppl-edit .btn');
    if (field) field.focus();
  }

  function done(list) { people = Array.isArray(list) ? list : people; open = { id: '', what: '' }; drawPeople(); }
  function fail(e, box) {
    let msg = box.querySelector('.ppl-err');
    if (!msg) { msg = el('div', 'ppl-err'); box.appendChild(msg); }
    msg.textContent = (e && e.message) || 'That didn’t work. Try again.';
  }

  function editor(p) {
    const box = el('div', 'row ppl-edit');
    const inner = el('div', 'row-main');
    const line = el('div', 'ppl-edit-line');
    const cancel = button('btn btn-quiet btn-sm', 'Cancel', () => toggle(p.id, open.what));
    if (open.what === 'rename') {
      const input = el('input', 'input ppl-input'); input.value = p.name; input.maxLength = 60;
      input.setAttribute('aria-label', 'New name for ' + p.name);
      const save = button('btn btn-pri btn-sm', 'Save', () => {
        const name = input.value.replace(/\s+/g, ' ').trim();
        if (!name || name === p.name) { toggle(p.id, 'rename'); return; }
        bridge('PATCH', '/known-people/' + encodeURIComponent(p.id), { name }).then(done).catch((e) => fail(e, inner));
      });
      input.addEventListener('keydown', (e) => { if (e.key === 'Enter') save.click(); if (e.key === 'Escape') cancel.click(); });
      inner.appendChild(el('div', 'row-d', 'Meetings already named keep the name they have.'));
      line.append(input, save, cancel);
    } else if (open.what === 'merge') {
      const others = people.filter((x) => x.id !== p.id && !x.me);
      if (!others.length) {
        inner.appendChild(el('div', 'row-d', 'There is no one else to merge ' + p.name + ' with.'));
        line.append(cancel);
      } else {
        inner.appendChild(el('div', 'row-d', 'For when one person is listed twice. Their voice and meetings become one.'));
        const label = el('span', 'ppl-merge-label', 'Merge ' + p.name + ' into');
        const sel = el('select', 'select ppl-select'); sel.setAttribute('aria-label', 'Merge ' + p.name + ' into');
        others.forEach((x) => { const o = el('option', '', x.name); o.value = x.id; sel.appendChild(o); });
        const go = button('btn btn-pri btn-sm', 'Merge', () => {
          bridge('POST', '/known-people/' + encodeURIComponent(p.id) + '/merge', { into: sel.value }).then(done).catch((e) => fail(e, inner));
        });
        line.append(label, sel, go, cancel);
      }
    } else {
      inner.appendChild(el('div', 'row-d', p.me
        ? 'Waffler forgets your voice. It learns it again from your next meetings, if recognising voices is on.'
        : 'Waffler forgets ' + p.name + '’s voice in every meeting. Names you typed stay in your meetings.'));
      const go = button('btn btn-danger btn-sm', p.me ? 'Forget my voice' : 'Forget ' + p.name, () => {
        bridge('DELETE', '/known-people/' + encodeURIComponent(p.id)).then(done).catch((e) => fail(e, inner));
      });
      line.append(go, button('btn btn-quiet btn-sm', 'Keep', () => toggle(p.id, 'forget')));
    }
    inner.appendChild(line);
    box.appendChild(inner);
    return box;
  }

  function buildPeople(after) {
    const h = el('h2', 'sh2', 'People Waffler knows'); h.id = 'mtPeopleTitle';
    const sheet = el('div', 'sheet'); sheet.id = 'mtPeopleSheet';
    const rec = switchRow('mtRecogniseRow', 'mtRecogniseToggle', 'Recognise people by voice', VOICE_ABOUT);
    const status = el('div', 'row-d mt-voice-status'); status.id = 'mtRecogniseStatus'; status.hidden = true;
    status.setAttribute('aria-live', 'polite');
    rec.querySelector('.row-main').appendChild(status);
    rec.querySelector('input').setAttribute('aria-describedby', 'mtRecogniseToggleDesc mtRecogniseStatus');
    rec.querySelector('input').addEventListener('change', (e) => window.setMeetingSetting('recognise_voices', e.target.checked));
    const list = el('div', 'ppl-list'); list.id = 'mtPeopleList';
    sheet.append(rec, list);
    after.insertAdjacentElement('afterend', h);
    h.insertAdjacentElement('afterend', sheet);
  }

  function build() {
    const keep = document.getElementById('mtAutoNotesRow');
    if (!keep || document.getElementById('mtNoticeRow')) return;
    const sheet = keep.parentElement;
    buildLive(keep);
    buildNotice(sheet);
    buildPeople(sheet);
  }

  function show(app, mics) {
    const s = (app && app.settings) || {};
    // Recognising voices is on only when the person turned it on; the others are on unless turned off.
    Object.keys(TOGGLES).forEach((k) => {
      const el2 = document.getElementById(TOGGLES[k]);
      if (el2) el2.checked = k === 'recognise_voices' ? s[k] === true : s[k] !== false;
    });
    const sysRow = document.getElementById('mtSysAudioRow');
    if (sysRow) sysRow.hidden = app && app.system_audio_supported === false;
    const notice = (app && app.notice) || {};
    noticeDefault = notice.default || noticeDefault;
    noticeMax = notice.max || noticeMax;
    const ta = document.getElementById('mtNoticeText');
    if (ta && document.activeElement !== ta) {
      ta.value = notice.text || noticeDefault;
      ta.maxLength = noticeMax;
      if (ta._count) ta._count();
    }
    showLive(app);
    const vm = (app && app.voices) || {};
    const dl = vm.download || {};
    recognising = s.recognise_voices === true;
    voiceModel = vm.backend === 'model' || dl.state === 'ready';
    const recDesc = document.getElementById('mtRecogniseToggleDesc');
    if (recDesc) recDesc.textContent = VOICE_ABOUT;
    const st = document.getElementById('mtRecogniseStatus');
    if (st) {
      st.textContent = voiceStatus(recognising, dl);
      st.hidden = !st.textContent;
    }
    window.clearTimeout(voicePoll);                            // a fetch in progress: look again shortly
    if (dl.state === 'downloading') voicePoll = window.setTimeout(load, 1500);
    if (!open.id) drawPeople();                                // its empty line follows the switch
    const sel = document.getElementById('mtMicSelect');
    if (!sel) return;
    const want = s.mic_device === undefined || s.mic_device === null ? '' : String(s.mic_device);
    while (sel.options.length > 1) sel.remove(1);
    (mics || []).forEach((m) => {
      const o = document.createElement('option');
      o.value = String(m.id); o.textContent = m.name;
      sel.appendChild(o);
    });
    if (want && ![...sel.options].some((o) => o.value === want)) {
      const o = document.createElement('option');            // chosen before, not plugged in now
      o.value = want; o.textContent = 'A microphone not connected now';
      sel.appendChild(o);
    }
    sel.value = want;
  }

  function load() {
    build();
    Promise.all([bridge('GET', '/app'), bridge('GET', '/devices').catch(() => ({ microphones: [] }))])
      .then(([app, dev]) => show(app, dev.microphones))
      .catch(() => { /* the engine is not up yet: the switches keep their defaults */ });
    bridge('GET', '/known-people').then((list) => { people = Array.isArray(list) ? list : []; if (!open.id) drawPeople(); })
      .catch(() => { /* drawn when the engine answers */ });
  }

  window.setMeetingSetting = function (key, value) {
    if (key === 'mic_device' && value !== '' && /^\d+$/.test(String(value))) value = Number(value);
    const values = {}; values[key] = value;
    bridge('PUT', '/settings', values).then(() => { if (key === 'recognise_voices' || key === 'live_words') load(); }).catch(() => load());     // not saved: show what is kept
  };
  window.loadMeetingSettings = load;
  document.addEventListener('DOMContentLoaded', build);
  window.addEventListener('pywebviewready', load);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) load(); });
})();
