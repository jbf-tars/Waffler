// The Meetings sheet's engine settings (index.html, "Meetings" in Settings):
// record the computer's sound, the microphone, keep the audio, write notes when
// a meeting ends. They belong to the meetings engine (src/meetings/store.py),
// so they are read with GET /app and saved with PUT /settings through the same
// bridge the Meetings page uses (app.py meetings_api, src/meetings_bridge.py).
(function () {
  'use strict';
  const TOGGLES = { capture_system_audio: 'mtSysAudioToggle', keep_audio: 'mtKeepAudioToggle', auto_enhance: 'mtAutoNotesToggle' };

  function bridge(method, path, body) {
    const api = window.pywebview && window.pywebview.api;
    if (!api || !api.meetings_api) return Promise.reject(new Error('not ready'));
    return api.meetings_api(method, path, body || null).then((r) => {
      if (!r || r.status >= 400) throw new Error((r && r.body && r.body.detail) || 'Something went wrong.');
      return r.body;
    });
  }

  function show(app, mics) {
    const s = (app && app.settings) || {};
    Object.keys(TOGGLES).forEach((k) => { const el = document.getElementById(TOGGLES[k]); if (el) el.checked = s[k] !== false; });
    const sysRow = document.getElementById('mtSysAudioRow');
    if (sysRow) sysRow.hidden = app && app.system_audio_supported === false;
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
    Promise.all([bridge('GET', '/app'), bridge('GET', '/devices').catch(() => ({ microphones: [] }))])
      .then(([app, dev]) => show(app, dev.microphones))
      .catch(() => { /* the engine is not up yet: the switches keep their defaults */ });
  }

  window.setMeetingSetting = function (key, value) {
    if (key === 'mic_device' && value !== '' && /^\d+$/.test(String(value))) value = Number(value);
    const values = {}; values[key] = value;
    bridge('PUT', '/settings', values).catch(() => load());     // not saved: show what is kept
  };
  window.loadMeetingSettings = load;
  window.addEventListener('pywebviewready', load);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) load(); });
})();
