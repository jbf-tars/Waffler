/* Waffler UI logic: small pure functions shared by app.js and the tests.
 *
 * Nothing here touches the page or the Python bridge, so
 * tests/test_ui_logic.py can run every function in Node on any platform.
 * index.html loads this file before app.js, where it is window.WafflerLogic.
 */
(function (root, factory) {
  'use strict';
  const api = factory();
  if (typeof module === 'object' && module.exports) module.exports = api;
  else root.WafflerLogic = api;
})(typeof window !== 'undefined' ? window : this, function () {
  'use strict';

  // ── Main-window status pill ───────────────────────────────────────────
  // Python calls window.waffler_status(<status>) at each stage of a
  // dictation (app.py notify_js_status). One label per stage, the same
  // words everywhere. "Done" shows briefly, then the pill says Ready again.
  const STATUS_VIEWS = {
    idle:       { cls: 'idle',       label: 'Ready' },
    listening:  { cls: 'listening',  label: 'Recording' },
    paused:     { cls: 'paused',     label: 'Paused' },
    processing: { cls: 'processing', label: 'Cleaning up' },
    done:       { cls: 'done',       label: 'Done' },
    // How a dictation can end besides Done (the pipeline watchdog in
    // src/pipeline_watchdog.py always ends it one of these ways).
    cancelled:  { cls: 'cancelled',  label: 'Cancelled' },
    not_sent:   { cls: 'not-sent',   label: 'Not sent' },
    error:      { cls: 'error',      label: 'Something went wrong' },
  };
  const STATUS_CLASSES = Object.keys(STATUS_VIEWS).map((k) => STATUS_VIEWS[k].cls);
  const DONE_RESET_MS = 3000;
  // An end state shows for a moment, then the pill says Ready again. Bad
  // news stays a little longer, so it can be read.
  const STATUS_RESET_MS = { done: DONE_RESET_MS, cancelled: DONE_RESET_MS, 'not-sent': 6000, error: 6000 };

  // An unknown status shows as Ready rather than as its raw name.
  function statusView(status) {
    return Object.prototype.hasOwnProperty.call(STATUS_VIEWS, status)
      ? STATUS_VIEWS[status] : STATUS_VIEWS.idle;
  }

  // Milliseconds before a status class goes back to Ready, or 0 to stay.
  function statusResetMs(cls) {
    return Object.prototype.hasOwnProperty.call(STATUS_RESET_MS, cls) ? STATUS_RESET_MS[cls] : 0;
  }

  // While processing, the pill counts the seconds beside its label: "4 s",
  // then "1 min 4 s". Nothing under a second, so a quick dictation never
  // flickers a number. workingLabel is the whole line, for the tooltip.
  function workingTime(seconds) {
    const s = Math.max(0, Math.floor(Number(seconds) || 0));
    if (s < 1) return '';
    return s < 60 ? `${s} s` : `${Math.floor(s / 60)} min ${s % 60} s`;
  }

  function workingLabel(label, seconds) {
    const t = workingTime(seconds);
    return t ? `${label} · ${t}` : label;
  }

  // While recording, the pill shows how long you've been talking: "0:04".
  function recordingTime(seconds) {
    const s = Math.max(0, Math.floor(Number(seconds) || 0));
    return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
  }

  // ── Not sent recordings (Journal cards) ────────────────────────────────
  // app.py saves a recording that could not be turned into text and adds a
  // card with not_sent_reason. The card explains it in plain words; the raw
  // error never reaches the screen.
  const NOT_SENT_ID = /^recording-\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}(?:-\d{1,3})?\.wav$/;

  // The recording's id. app.py sends unsent_id ("" once the file has gone);
  // only a card that never had the field falls back to its audio_path.
  function notSentId(item) {
    if (!item || !item.failed) return '';
    const id = Object.prototype.hasOwnProperty.call(item, 'unsent_id')
      ? String(item.unsent_id || '')
      : String(item.audio_path || '').split(/[\\/]/).pop();
    return NOT_SENT_ID.test(id) ? id : '';
  }

  function _reasonOf(item) {
    if (item.not_sent_reason) return item.not_sent_reason;
    // Cards saved before 3.14.100 only have the raw error text.
    const e = String(item.error || '').toLowerCase();
    if (/403|401|access denied|unauthori[sz]ed|permission/.test(e)) return 'blocked';
    if (/429|rate.?limit/.test(e)) return 'rate_limited';
    if (/timed out|timeout|deadline/.test(e)) return 'timeout';
    if (/connection|network|resolve|no transcription backend/.test(e)) return 'offline';
    return 'error';
  }

  // `cancelKey` is what cancels a recording ("Esc" unless the person chose another key).
  function notSentView(item, cancelKey) {
    const id = notSentId(item);
    const p = (item && item.provider_name) || 'your speech service';
    const P = p.charAt(0).toUpperCase() + p.slice(1);
    const kept = "The recording is saved on this computer.";
    const reason = _reasonOf(item || {});
    const text = {
      offline: `Waffler couldn't reach ${p}, so this wasn't turned into text. ${kept}`,
      blocked: `${P} refused the connection, which usually means a VPN is on. ${kept}`,
      timeout: `${P} took too long to answer, so Waffler stopped waiting. ${kept}`,
      rate_limited: `${P} said you'd reached your limit for now. ${kept}`,
      later: `You chose to send this later. ${kept}`,
      stuck: `Waffler stopped waiting for this one. ${kept}`,
      cancelled: `You pressed ${typeof cancelKey === 'string' && cancelKey.trim() ? cancelKey.trim() : 'Esc'} while this was being turned into text, so nothing was pasted. ${kept}`,
      // The same sentence as src/user_messages.py INTERRUPTED_MESSAGE (a test keeps them equal).
      interrupted: `Waffler was closed before this one was turned into text. ${kept}`,
      // A clear voice, and no words came back (app.py _process): the service
      // sent none, or Waffler's filters took them for invented ones.
      no_words: `Waffler heard you speak but couldn't make out any words. ${kept}`,
      empty: "This recording was sent again, but no words could be heard in it.",
      error: `This wasn't turned into text. ${kept}`,
    }[reason] || `This wasn't turned into text. ${kept}`;
    if (!id) {
      return { id: '', badge: 'Not sent', text: "This wasn't turned into text, and the recording couldn't be saved.",
        next: '', canRetry: false, canReveal: false, canDelete: true };
    }
    let next = 'Click Try again to send it now.';
    if (reason === 'empty') next = '';
    else if (item.will_retry === true) next = `Waffler will send it by itself when ${p} answers.`;
    return { id, badge: 'Not sent', text, next, canRetry: reason !== 'empty', canReveal: true, canDelete: true };
  }

  // What Try again says when it did not work this time.
  function retryFailedMessage(reason) {
    return {
      offline: "Still couldn't connect. Check you're online and try again.",
      blocked: 'The connection was refused again. If a VPN is on, turn it off and try again.',
      timeout: 'No answer again. Try again in a moment.',
      rate_limited: "You're still at your limit. Try again later.",
      empty: 'It went through, but no words could be heard in this recording.',
      missing: 'The recording file is no longer there.',
      busy: 'Waffler is already sending this one.',
    }[reason] || "It didn't go through. Try again in a moment.";
  }

  // Settings, Data: how many recordings are waiting.
  function unsentSummary(s) {
    const n = (s && s.count) || 0;
    if (!n) return { label: 'Every recording has been turned into text.', canSend: false, count: 0,
                     confirm: '' };
    const p = (s && s.provider) || 'your speech service';
    return {
      label: `${n === 1 ? '1 recording is' : `${formatCount(n)} recordings are`} waiting to be sent. `
        + `Waffler sends ${n === 1 ? 'it' : 'them'} when ${p} answers.`,
      canSend: true,
      count: n,
      confirm: n === 1 ? 'Delete the recording waiting to be sent?'
        : `Delete the ${formatCount(n)} recordings waiting to be sent?`,
    };
  }

  // ── One Journal entry: delete, redo, undo ──────────────────────────────
  // How many recordings Waffler keeps (src/recent_audio.py KEEP): only that
  // many entries, the newest, can be redone; a new dictation pushes the oldest
  // one out.
  const RECENT_AUDIO_KEEP = 10;

  // What the window sends to find an entry (history_ops.find): its id when it
  // has one (entries saved with one), else its time and its words.
  function entryRef(item) {
    const id = item && Number.isInteger(item.id) && item.id > 0 ? item.id : null;
    return [id, String((item && item.timestamp) || ''), String((item && item.text) || '')];
  }

  // Where the next page starts: before the oldest entry held, by its id, so it
  // stays right when entries are added or deleted between pages; by offset
  // for an entry that is older than ids.
  function pageCursor(items) {
    const list = items || [];
    const last = list.length ? list[list.length - 1] : null;
    if (last && Number.isInteger(last.id) && last.id > 0) return { beforeId: last.id, offset: 0 };
    return { beforeId: null, offset: list.length };
  }

  // Where an entry that comes back belongs in a newest-first list: after
  // every entry that is not older than it.
  function insertIndex(items, item) {
    const list = items || [];
    const when = String((item && item.timestamp) || '');
    let i = 0;
    while (i < list.length && String(list[i].timestamp || '') >= when) i += 1;
    return i;
  }

  // The line that offers Undo in the entry's place.
  function undoLine(kind) {
    return kind === 'replaced' ? 'Entry redone.' : 'Entry deleted.';
  }

  function deleteFailedMessage(reason) {
    return {
      not_found: 'That entry has already gone.',
      busy: 'Waffler is busy. Try again in a moment.',
    }[reason] || "Couldn't delete that entry. Try again.";
  }

  function undoFailedMessage(reason) {
    return reason === 'expired'
      ? 'Too late to undo that.'
      : "Couldn't put that entry back. Try again.";
  }

  // What "Redo this dictation" says when it did not change the entry.
  function redoFailedMessage(reason) {
    return {
      offline: "Couldn't connect, so this entry is unchanged. Check you're online and try again.",
      blocked: 'The connection was refused, so this entry is unchanged. If a VPN is on, turn it off and try again.',
      timeout: 'No answer in time, so this entry is unchanged. Try again in a moment.',
      rate_limited: "You've reached your limit for now, so this entry is unchanged. Try again later.",
      empty: 'No words could be heard in this recording, so this entry is unchanged.',
      missing: "That recording isn't kept any more, so it can't be redone.",
      not_found: 'That entry has already gone.',
      busy: 'Waffler is busy with another recording. Try again in a moment.',
      not_ready: "Waffler isn't ready yet. Try again in a moment.",
    }[reason] || "That didn't go through, so this entry is unchanged. Try again in a moment.";
  }

  // ── Export history (Settings, Privacy and data) ─────────────────────────
  // src/history_export.py FORMATS, in the order the list shows them.
  const EXPORT_FORMATS = [
    { id: 'json', label: 'JSON' },
    { id: 'csv', label: 'CSV' },
    { id: 'txt', label: 'Plain text' },
  ];

  function exportFormat(id) {
    return EXPORT_FORMATS.some((f) => f.id === id) ? id : EXPORT_FORMATS[0].id;
  }

  // The toast after an export. The file is shown in its folder as well.
  function exportDone(result) {
    const where = /[\\/]Desktop[\\/]/.test(String((result && result.path) || ''))
      ? 'your Desktop' : 'your home folder';
    const n = Number(result && result.count) || 0;
    const what = n === 1 ? '1 entry' : `${formatCount(n)} entries`;
    return n ? `Saved ${what} to ${where}.` : `Saved to ${where}.`;
  }

  function exportFailed(result) {
    return (result && result.reason === 'empty')
      ? 'Your Journal is empty, so there is nothing to export.'
      : "Couldn't save the file. Try again.";
  }

  // ── History retention (Settings, Privacy and data) ─────────────────────
  // src/privacy_data.py HISTORY_CHOICES: 0 keeps everything.
  const HISTORY_KEEP = [0, 365, 90, 30];

  function historyKeepLabel(days) {
    const d = Number(days) || 0;
    if (d === 365) return 'a year';
    return d ? `${d} days` : '';
  }

  // What the panel asks before a shorter choice deletes dictations.
  function historyKeepConfirm(days, count) {
    const n = Number(count) || 0;
    return `Delete ${n === 1 ? '1 dictation' : `${formatCount(n)} dictations`} older than ${historyKeepLabel(days)}?`;
  }

  // The toast after a choice is saved.
  function historyKeepDone(days, deleted) {
    const n = Number(deleted) || 0;
    const keep = Number(days) ? `Waffler keeps your dictations for ${historyKeepLabel(days)}.` : 'Waffler keeps every dictation.';
    if (!n) return keep;
    return `${n === 1 ? '1 older dictation' : `${formatCount(n)} older dictations`} deleted. ${keep}`;
  }

  // ── Hotkeys ───────────────────────────────────────────────────────────
  // Names and order match src/hotkey_rules.py, so a hotkey reads the same
  // on every screen and on the website: Windows modifiers always come as
  // Win, Ctrl, Alt, Shift ("Win + Ctrl"); a Mac uses words ("Command").
  const WIN_MODIFIER_ORDER = ['win', 'ctrl', 'alt', 'shift'];
  const WIN_NAMES = {
    win: 'Win', ctrl: 'Ctrl', control: 'Ctrl', alt: 'Alt', option: 'Alt',
    shift: 'Shift', cmd: 'Win', command: 'Win', meta: 'Win', space: 'Space', fn: 'Fn',
  };
  const MAC_NAMES = {
    fn: 'Fn', cmd: 'Command', command: 'Command', shift: 'Shift', option: 'Option',
    alt: 'Option', ctrl: 'Control', control: 'Control', space: 'Space', win: 'Command',
  };
  const DEFAULT_KEYS = { mac: ['fn'], win: ['win', 'ctrl'] };

  function defaultHotkey(isMac) {
    return (isMac ? DEFAULT_KEYS.mac : DEFAULT_KEYS.win).slice();
  }

  function _clean(keys) {
    return (Array.isArray(keys) ? keys : [])
      .map((k) => String(k || '').trim().toLowerCase())
      .filter(Boolean);
  }

  function keyName(key, isMac) {
    const k = String(key || '').toLowerCase();
    const names = isMac ? MAC_NAMES : WIN_NAMES;
    if (names[k]) return names[k];
    if (k.length === 1 || /^f\d+$/.test(k)) return k.toUpperCase();
    return k.charAt(0).toUpperCase() + k.slice(1);
  }

  function orderKeys(keys, isMac) {
    const list = _clean(keys);
    if (isMac) return list;
    const mods = WIN_MODIFIER_ORDER.filter((m) => list.includes(m));
    return mods.concat(list.filter((k) => !WIN_MODIFIER_ORDER.includes(k)));
  }

  // "Win + Ctrl", "Command + Shift", "Fn". Empty keys mean the default.
  function hotkeyName(keys, isMac) {
    const list = orderKeys(keys, isMac);
    return (list.length ? list : defaultHotkey(isMac)).map((k) => keyName(k, isMac)).join(' + ');
  }

  // What each keycap shows: a Mac's fn key is printed "fn" with a globe,
  // the Windows key has the Windows logo; everything else is its name.
  function keycaps(keys, isMac) {
    const list = orderKeys(keys, isMac);
    return (list.length ? list : defaultHotkey(isMac)).map((k) => ({
      key: k,
      label: isMac && k === 'fn' ? 'fn' : keyName(k, isMac),
      icon: isMac && k === 'fn' ? 'globe' : (!isMac && k === 'win' ? 'windows' : null),
    }));
  }

  // The name is always "Win + Ctrl"; pressing Ctrl first is a separate tip,
  // so Windows never sees the Win key held on its own.
  function pressOrderHint(keys, isMac) {
    const list = _clean(keys);
    return !isMac && list.includes('win') && list.includes('ctrl')
      ? 'Tip: press Ctrl first, then Win.' : '';
  }

  // The hotkeys Settings and the setup wizard offer, per platform. Each one
  // must pass src/hotkey_rules.py on its platform (tests/test_ui_logic.py
  // checks): Windows used to be offered the Mac keys (Fn, Command, Option)
  // and "Ctrl + Alt + Space", all of which the backend refused. "Custom"
  // opens the dialog that records whatever keys you hold.
  const HOTKEY_PRESETS = {
    mac: [
      { keys: ['fn'], label: 'Fn', hint: 'Default · works on most MacBooks' },
      { keys: ['cmd', 'shift'], label: 'Command + Shift', hint: "If Fn doesn't work" },
      { keys: ['option', 'shift'], label: 'Option + Shift', hint: 'Another choice' },
    ],
    win: [
      { keys: ['win', 'ctrl'], label: 'Win + Ctrl', hint: 'Default · most reliable' },
      { keys: ['ctrl', 'shift'], label: 'Ctrl + Shift', hint: "If Win + Ctrl doesn't work" },
      { custom: true, label: 'Custom…', hint: 'Hold your own keys to choose them' },
    ],
  };

  function hotkeyPresets(isMac) {
    return (isMac ? HOTKEY_PRESETS.mac : HOTKEY_PRESETS.win)
      .map((p) => Object.assign({}, p, p.keys ? { keys: p.keys.slice() } : {}));
  }

  // ── Update messages ───────────────────────────────────────────────────
  // The backend (src/user_messages.py) answers with plain sentences; the
  // screen shows them as they are and never adds exception text. These
  // fallbacks are the same sentences, for when the call itself fails.
  const DOWNLOAD_PAGE = 'https://wafflerai.com/download/';
  // How long "Restart to update" waits before trying again while a
  // dictation finishes (app.py answers busy rather than lose it).
  const INSTALL_RETRY_MS = 1500;

  const UPDATE_TEXT = {
    checkFailed: "Couldn't check for updates. Try again later.",
    noInstaller: 'This update has no installer for this computer yet. Try again later, or see the release page.',
    downloadFailed: "The update didn't download. Try again, or get it from the download page.",
    installFailed: "The update couldn't be installed. Get it from the download page instead.",
  };

  // "Couldn't check for updates. Try again later." becomes a title
  // ("Couldn't check for updates") and a subtitle ("Try again later.").
  function splitMessage(msg) {
    const text = String(msg || '').trim();
    const m = text.match(/^(.+?[.!?])\s+(\S.*)$/s);
    if (!m) return { title: text.replace(/\.$/, ''), subtitle: '' };
    return { title: m[1].replace(/\.$/, ''), subtitle: m[2] };
  }

  // What the update dialog shows for a check_for_updates() answer.
  function updateCheckView(r) {
    r = r || {};
    if (r.update_available) {
      const title = `Waffler ${r.latest_version} is ready`;
      // No installer for this computer in the release: open its page rather
      // than trying to download (which used to fail as an "untrusted URL").
      if (r.no_installer || !r.download_url) {
        return {
          kind: 'no_installer', icon: 'circle-up', title,
          subtitle: r.no_installer_message || UPDATE_TEXT.noInstaller,
          primary: r.release_url
            ? { label: 'Open release page', url: r.release_url }
            : { label: 'Open download page', url: DOWNLOAD_PAGE },
          cancelLabel: 'Later',
        };
      }
      // One click does all of it: the dialog goes straight on to download the
      // update, install it and open Waffler again (see openUpdateModalFromCheck).
      // These words are what it says if that is ever held back.
      return {
        kind: 'available', icon: 'circle-up', title,
        subtitle: `You have ${r.current_version}. Waffler will download it, install it and open again.`,
        primary: { label: 'Update now', download: r.download_url },
        browserUrl: DOWNLOAD_PAGE, cancelLabel: 'Later',
      };
    }
    if (r.error) {
      const m = splitMessage(r.error);
      const on = r.current_version ? ` You have ${r.current_version}.` : '';
      return { kind: 'error', icon: 'alert', title: m.title, subtitle: (m.subtitle + on).trim() };
    }
    const latest = r.latest_version && r.latest_version !== r.current_version ? ` The newest release is ${r.latest_version}.` : '';
    return { kind: 'up_to_date', icon: 'check-circle', title: "You're up to date",
             subtitle: (r.current_version ? `You have Waffler ${r.current_version}.${latest}` : latest.trim()) };
  }

  // The update on its way: what the dialog says while it downloads, and then
  // while Waffler closes to install it. Said once a person has asked for the
  // update (a click on Check for updates, or on Update in the Journal).
  function updatingView(r, stage) {
    const v = r && r.latest_version ? ` ${r.latest_version}` : '';
    if (stage === 'installing') {
      return { icon: 'settings', title: 'Installing…', subtitle: 'Waffler is closing to install the update. It opens again by itself.' };
    }
    return { icon: 'download', title: `Updating Waffler${v ? ' to' + v : ''}…`,
             subtitle: 'Waffler installs it and opens again by itself. Keep it open until then.' };
  }

  // A failed download or install: the backend's sentence, and a way to the
  // download page.
  function updateFailureView(r, fallback) {
    const m = splitMessage((r && r.error) || fallback || UPDATE_TEXT.downloadFailed);
    return { icon: 'alert', title: m.title, subtitle: m.subtitle,
             browserUrl: (r && r.download_page) || DOWNLOAD_PAGE };
  }

  // ── Settings: providers ───────────────────────────────────────────────
  // The engine's default order (src/style_openai.py _DEFAULT_PROVIDER_ORDER);
  // tests/test_ui_logic.py keeps the two equal. The UI used to start from
  // groq, cerebras, openai while the engine ran groq, openai, cerebras.
  const DEFAULT_PROVIDER_ORDER = ['groq', 'openai', 'cerebras'];
  const PROVIDER_NAMES = { groq: 'Groq', openai: 'OpenAI', cerebras: 'Cerebras' };
  const KEY_FLAGS = { groq: 'groq_key_set', openai: 'api_key_set', cerebras: 'cerebras_key_set' };

  function providerHasKey(provider, settings) {
    return !!(settings && settings[KEY_FLAGS[provider]]);
  }

  // Same rules as src/style_openai.py _normalize_provider_order: known
  // names only, no repeats, and any missing provider added in the default
  // order, so the list always has all three.
  function normalizeProviderOrder(order) {
    const out = [];
    (Array.isArray(order) ? order : []).forEach((p) => {
      const k = String(p == null ? '' : p).trim().toLowerCase();
      if (DEFAULT_PROVIDER_ORDER.includes(k) && !out.includes(k)) out.push(k);
    });
    DEFAULT_PROVIDER_ORDER.forEach((p) => { if (!out.includes(p)) out.push(p); });
    return out;
  }

  // One row per provider for Settings → Provider Order. A provider with no
  // key is shown greyed out: Waffler skips it.
  function providerOrderRows(order, settings) {
    return normalizeProviderOrder(order).map((id, i) => ({
      id, rank: i + 1, name: PROVIDER_NAMES[id], hasKey: providerHasKey(id, settings),
    }));
  }

  // What each stage uses first. get_settings() answers with the provider
  // name ("api" is OpenAI's speech to text, "mlx" and "faster" run on the
  // computer), "none" when no key can do that stage, or "unknown" while
  // Waffler is starting; then it's worked out from the keys and the order.
  const SPEECH_IDS = ['groq', 'api', 'mlx', 'faster'];
  // "ondevice" is the writing model on this computer (src/local_llm.py): no
  // provider and no key. It has no row in the provider list.
  const ONDEVICE = 'ondevice';
  const CLEANUP_IDS = ['groq', 'cerebras', 'openai', ONDEVICE];

  // Waffler Plus doing the work (get_settings().plus_active: it is the
  // chosen way and the account has it): then no key's provider is, whatever
  // keys are saved, and no row says "In use".
  const PLUS = 'plus';
  const PLUS_NAME = 'Waffler Plus';

  function activeProviders(s) {
    s = s || {};
    if (s.plus_active === true) return { speech: PLUS, cleanup: PLUS };
    const order = normalizeProviderOrder(s.provider_order);
    let speech = SPEECH_IDS.includes(s.transcription_backend) ? s.transcription_backend : null;
    if (!speech && s.transcription_backend !== 'none') {
      const p = order.find((id) => id !== 'cerebras' && providerHasKey(id, s));
      speech = p === 'openai' ? 'api' : (p || null);
    }
    let cleanup = CLEANUP_IDS.includes(s.styling_backend) ? s.styling_backend : null;
    if (!cleanup && s.styling_backend !== 'none') {
      cleanup = order.find((id) => providerHasKey(id, s)) || null;
    }
    return { speech, cleanup };
  }

  const SPEECH_BY = { groq: 'Groq', api: 'OpenAI', mlx: 'on this Mac', faster: 'on this computer' };
  const SPEECH_MODEL = { groq: 'Whisper large v3', api: 'gpt-transcribe', mlx: 'Whisper', faster: 'Whisper' };
  const CLEANUP_MODEL = { groq: 'gpt-oss-120b', cerebras: 'gpt-oss-120b', openai: 'gpt-6-luna', ondevice: 'Gemma 4' };

  // "Speech to text: Groq · Clean-up: Groq". It used to read
  // "STT: Groq Whisper · LLM: Groq gpt-oss-120b" under "Active Backends".
  // On this computer with no key for the clean-up (the free way): the
  // clean-up is off, which is a choice, not a key that is missing. Nothing
  // on the page asks that person to add one.
  function _freeWay(s, a) {
    return !!s && s.transcription_mode === 'local' && !a.cleanup;
  }

  function backendsLine(s) {
    const a = activeProviders(s);
    if (a.speech === PLUS) return `Speech to text: ${PLUS_NAME} · Clean-up: ${PLUS_NAME}`;
    const speech = a.speech ? SPEECH_BY[a.speech] : 'no key yet';
    const cleanup = a.cleanup === ONDEVICE ? 'on this computer'
      : a.cleanup ? PROVIDER_NAMES[a.cleanup] : (_freeWay(s, a) ? 'off' : 'no key yet');
    return `Speech to text: ${speech} · Clean-up: ${cleanup}`;
  }

  // "v3.14.100 · Powered by Whisper large v3 and gpt-oss-120b": the models
  // in use. It said "Powered by Groq + Whisper + LLaMA" for everyone, and
  // clean-up hasn't used LLaMA since Groq retired it.
  function aboutLine(version, s) {
    const line = `v${version}`;
    const a = activeProviders(s);
    const speech = a.speech && SPEECH_MODEL[a.speech];
    const cleanup = a.cleanup && CLEANUP_MODEL[a.cleanup];
    return speech && cleanup ? `${line} · Powered by ${speech} and ${cleanup}` : line;
  }

  // ── Settings: Usage ───────────────────────────────────────────────────
  // The panel counts what you did, then shows what it would have cost at
  // each provider's published paid rates. It can't see anyone's bill or
  // plan, and a free Groq plan costs nothing, so the money is labelled an
  // estimate and never as spending.
  const USAGE_NOTE = "Estimated at each provider's published paid rates. Waffler can't see your bill.";

  function formatCount(n) {
    const v = Math.max(0, Math.round(Number(n) || 0));
    return String(v).replace(/\B(?=(\d{3})+(?!\d))/g, ',');
  }

  // Settings, Usage (3.15): counts first, from the Journal (get_stats), per
  // period; then the estimated money (get_usage_stats).
  const USAGE_PERIODS = [
    { id: 'today', label: 'Today', count: 'today_count', words: 'today_words' },
    { id: 'week', label: 'This week', count: 'week_count', words: 'week_words' },
    { id: 'month', label: 'This month', count: 'month_count', words: 'month_words' },
    { id: 'all', label: 'All time', count: 'total_count', words: 'total_words' },
  ];

  function usageView(usage, stats) {
    usage = usage || {};
    stats = stats || {};
    const money = (n, digits) => '$' + (Number(n) || 0).toFixed(digits);
    const plural = (n, one, many) => `${formatCount(n)} ${Math.round(Number(n) || 0) === 1 ? one : many}`;
    return {
      dictations: formatCount(usage.transcription_count),
      words: formatCount(stats.total_words),
      periods: USAGE_PERIODS.map((p) => ({
        id: p.id, label: p.label,
        count: formatCount(stats[p.count]),
        countLabel: Math.round(Number(stats[p.count]) || 0) === 1 ? 'dictation' : 'dictations',
        words: plural(stats[p.words], 'word', 'words'),
      })),
      costs: {
        today: money(usage.today_cost_usd, 2),
        week: money(usage.week_cost_usd, 2),
        month: money(usage.month_cost_usd, 2),
        total: money(usage.total_cost_usd, 2),
        perDictation: money(usage.avg_cost_per_transcription, 3),
      },
      note: USAGE_NOTE,
    };
  }

  // One bar per provider in Usage: the estimated cost of its calls, the
  // biggest in honey and the rest neutral. A provider with calls priced at
  // an unpublished rate (older Cerebras ones) is marked as an estimate.
  function usageProviderRows(byProvider) {
    const by = byProvider || {};
    const order = DEFAULT_PROVIDER_ORDER.filter((p) => by[p])
      .concat(Object.keys(by).filter((p) => !DEFAULT_PROVIDER_ORDER.includes(p)));
    const costs = order.map((p) => Number(by[p].cost_usd) || 0);
    const top = Math.max(0, ...costs);
    const sum = costs.reduce((a, b) => a + b, 0);
    return order.map((p, i) => {
      const b = by[p];
      const n = Math.round(Number(b.count) || 0);
      const estimate = (Number(b.estimated_count) || 0) > 0;
      return {
        id: p,
        name: PROVIDER_NAMES[p] || (p === 'local' ? 'On this computer' : p.charAt(0).toUpperCase() + p.slice(1)),
        calls: `${formatCount(n)} ${n === 1 ? 'call' : 'calls'}`,
        cost: `${estimate ? '~' : ''}$${costs[i].toFixed(costs[i] > 0 && costs[i] < 0.01 ? 4 : 2)}`,
        estimate,
        pct: sum > 0 ? Math.max(costs[i] > 0 ? 1 : 0, Math.round((costs[i] / sum) * 100)) : 0,
        top: top > 0 && costs[i] === top && costs.indexOf(top) === i,
      };
    });
  }

  // ── Settings, About: what Waffler uses right now ─────────────────────
  // "Whisper large v3 on Groq", "gpt-oss-120b on Groq". Nothing known yet
  // (no key, or still starting): "No key yet".
  function usesView(s) {
    const a = activeProviders(s);
    if (a.speech === PLUS) return { speech: PLUS_NAME, cleanup: PLUS_NAME };
    const speech = a.speech
      ? (a.speech === 'mlx' || a.speech === 'faster'
        ? `${SPEECH_MODEL[a.speech]}, ${SPEECH_BY[a.speech]}`
        : `${SPEECH_MODEL[a.speech]} on ${SPEECH_BY[a.speech]}`)
      : 'No key yet';
    const cleanup = a.cleanup === ONDEVICE ? `${CLEANUP_MODEL[ONDEVICE]}, on this computer`
      : a.cleanup ? `${CLEANUP_MODEL[a.cleanup]} on ${PROVIDER_NAMES[a.cleanup]}`
        : (_freeWay(s, a) ? 'no one: your words are typed as you said them' : 'No key yet');
    return { speech, cleanup };
  }

  // ── Settings, Keys and providers ──────────────────────────────────────
  // One row per provider, in the order Waffler tries them. Groq is the
  // recommended one; OpenAI and Cerebras are optional. The billing words
  // are the ones checked for setup (Groq's free plan allows about 30
  // cleaned dictations a day; OpenAI's API is prepaid).
  const PROVIDER_INFO = {
    groq: { chip: 'Recommended', chipCls: 'chip-honey', desc: 'Speech to text and clean-up. Free plan.' },
    openai: { chip: 'Optional', chipCls: '', desc: 'Speech to text and clean-up. Prepaid: you buy credit first.' },
    cerebras: { chip: 'Optional', chipCls: '', desc: 'Clean-up only. No speech to text.' },
  };
  const MASK_FLAGS = { groq: 'groq_key_masked', openai: 'api_key_masked', cerebras: 'cerebras_key_masked' };

  function keyRows(order, settings) {
    const a = activeProviders(settings);
    const inUse = new Set([a.speech === 'api' ? 'openai' : a.speech, a.cleanup].filter(Boolean));
    return providerOrderRows(order, settings).map((r) => {
      const info = PROVIDER_INFO[r.id];
      const status = !r.hasKey ? 'Not set' : (inUse.has(r.id) ? 'In use' : 'Saved');
      return Object.assign({}, r, info, {
        masked: r.hasKey ? String((settings || {})[MASK_FLAGS[r.id]] || '') : '',
        status, statusCls: status === 'In use' ? 'dot-ok' : (status === 'Saved' ? 'dot-saved' : ''),
        button: r.hasKey ? 'Replace' : 'Add key',
      });
    });
  }

  // "Your own key": one provider at a time, the others behind the picker.
  // `verdict` is what that provider said when its key was last checked in
  // this window ({ok: true}, or {ok: false, line}); `checking` while it is
  // being asked. A saved key nobody has checked since the window opened says
  // what the list says: "In use" or "Saved".
  const KEY_PLACEHOLDER = 'Paste your key';
  function keyCardPick(order, settings) {
    const rows = keyRows(order, settings);
    return (rows.find((r) => r.hasKey) || rows[0]).id;
  }
  function keyCardView(provider, order, settings, verdict, checking) {
    const rows = keyRows(order, settings);
    const row = rows.find((r) => r.id === provider) || rows[0];
    const v = { id: row.id, name: row.name, hasKey: row.hasKey, placeholder: row.masked || KEY_PLACEHOLDER,
      state: '', cls: '' };
    if (checking) return { ...v, state: 'Checking\u2026' };
    if (verdict && verdict.ok === false) return { ...v, state: String(verdict.line || ''), cls: 'bad' };
    if (!row.hasKey) return v;
    if (verdict && verdict.ok) return { ...v, state: verdict.saved ? 'Saved' : 'Working', cls: 'ok' };
    return { ...v, state: row.status, cls: row.status === 'In use' ? 'ok' : '' };
  }
  // A key as the window shows it once saved: its first 8 and last 4
  // characters, as app.py get_settings (_mask) writes it.
  function maskKey(key) {
    const k = String(key || '');
    return k.length > 12 ? `${k.slice(0, 8)}…${k.slice(-4)}` : '*'.repeat(k.length);
  }
  // The window's settings with a key it has just saved, so the card is drawn
  // as saved at once (app.js _afterKeySaved). Drawn from the settings of
  // before, it said "Paste your key" until they came back, and that read as
  // the key not saving. A copy: the settings themselves are not changed.
  function withSavedKey(settings, provider, key) {
    const out = Object.assign({}, settings || {});
    if (KEY_FLAGS[provider]) {
      out[KEY_FLAGS[provider]] = true;
      out[MASK_FLAGS[provider]] = maskKey(key);
    }
    return out;
  }
  // Save pressed with nothing in the box: say so, and that a saved key is
  // as it was ("Paste your Groq key first." read as if nothing was saved).
  function keyEmptyLine(name, hasKey) {
    return hasKey ? `The box is empty. Your saved ${name} key is unchanged.`
      : `The box is empty. Paste your ${name} key, then click Save.`;
  }
  // Why a key was not taken, in one line: the first sentence of the app's
  // own reason (src/user_messages.py). The rest is in the toast.
  function keyRefusedLine(msg, name) {
    const m = splitMessage(msg || `Couldn't check that key with ${name || 'the provider'}. Try again in a moment.`);
    return m.title ? `${m.title}.` : '';
  }

  // ── Journal cards ─────────────────────────────────────────────────────
  // The pipeline attaches item.quality only when a recording looks suspect,
  // so a clean dictation shows nothing. The chip says how sure, and the
  // reasons are plain sentences under the text (they used to hide in a
  // tooltip, in fragments like "cleanup did not run - this is the raw
  // transcript").
  const QUALITY_REASONS = {
    low_word_rate: "There are far fewer words than the recording's length suggests, so some may be missing.",
    styled_dropped_words: 'The clean-up took out more than usual. Show what you said to see every word.',
    styling_fallback: "The clean-up didn't run, so these are your words as you said them.",
    truncated_midsentence: 'Ends mid-sentence, so some of what you said may be missing.',
    unterminated_ending: 'Ends without a full stop, so the last words may be missing.',
    asr_filter_edited: "Waffler's transcript filter changed a few words.",
    retry_used: 'The first answer was too short, so Waffler asked again.',
    retry_rejected: 'This looks incomplete, and asking again gave a different answer, so check it.',
    styling_deadline: 'The clean-up ran out of time, so these are your words as you said them.',
  };

  function qualityView(item) {
    const q = item && item.quality;
    const limited = !!(item && item.as_said === 'limit');
    const out = { chip: '', level: '', reasons: [], asSaid: limited ? 'As said: limit reached' : '' };
    if (!q || !q.level || q.level === 'ok') return out;
    const flags = (q.flags || []).filter((f) => !(limited && (f === 'styling_fallback')));
    out.reasons = flags.map((f) => QUALITY_REASONS[f]).filter(Boolean);
    if (!flags.length) return out;
    out.level = q.level === 'low' ? 'low' : 'check';
    out.chip = q.level === 'low' ? 'Check this one' : 'Worth a look';
    return out;
  }

  // (What the Vocabulary did to a dictation is still kept with the entry,
  // history.json's "vocab_changes", and counted in Settings, Words. The
  // Journal card no longer says it: a correction is simply made.)
  const VOCAB_MAX_ENTRY_LEN = 60;   // transcribe_whisper.VOCAB_MAX_ENTRY_LEN

  // The words to show behind "Show what you said" on a Journal card. Since
  // 3.14.97 an entry keeps Whisper's own words in asr_text and a filtered
  // copy in text; earlier entries have only text. Comparing the clean text
  // with the filtered copy hid the button on nearly half of recent entries
  // (they matched) although what was said differed, and the button showed
  // the filtered copy, not the speaker's words.
  function originalText(item) {
    if (!item) return '';
    const asr = (item.asr_text || '').trim();
    return asr || (item.text || '').trim();
  }
  function hasOriginal(item) {
    const shown = finalText(item).trim();
    const orig = originalText(item);
    return !!orig && orig !== shown;
  }

  // Typing a word into the Vocabulary box and pressing Add. Spaces are
  // trimmed and runs of them made one (as the app saves it). The same word
  // in other capitals is a respelling of the entry, not a second entry:
  // typing "COBie" with "Cobie" listed changes it to "COBie" (before 3.15
  // that was refused as a duplicate, and the only way to change an entry
  // was to remove it and add it again). Returns {action, word, existing,
  // next}: action is 'empty', 'too_long', 'same' (already listed exactly),
  // 'respell' or 'add'.
  function vocabAdd(words, input, maxLen) {
    const list = Array.isArray(words) ? words : [];
    const word = String(input == null ? '' : input).split(/\s+/).filter(Boolean).join(' ');
    if (!word) return { action: 'empty', word: '' };
    if (maxLen && word.length > maxLen) return { action: 'too_long', word };
    const i = list.findIndex((w) => w.toLowerCase() === word.toLowerCase());
    if (i < 0) return { action: 'add', word, next: list.concat([word]) };
    if (list[i] === word) return { action: 'same', word, existing: list[i] };
    const next = list.slice();
    next[i] = word;
    return { action: 'respell', word, existing: list[i], next };
  }

  // ── Snippets (the Vocabulary page, below the words) ─────────────────
  // A snippet is a phrase you say and the text Waffler pastes for it. The
  // limits are src/snippets.py's, and the page checks them before it saves
  // (the app checks again): a test compares the two.
  const SNIPPET_MAX_TRIGGER = 60;
  const SNIPPET_MAX_EXPANSION = 4000;
  const SNIPPET_MAX_COUNT = 200;

  // A trigger as it is kept: no outer space, any run of space one space.
  function snippetTrigger(text) {
    return String(text == null ? '' : text).split(/\s+/).filter(Boolean).join(' ');
  }

  // What to say about a snippet before it is saved. ``list`` is the saved
  // snippets; ``editing`` the index being changed, or -1 when adding. Returns
  // {ok: true, trigger, expansion} or {ok: false, field, error}: ``field`` is
  // the box to put the cursor in, and the same trigger in other capitals is a
  // second snippet for the same words, so it is refused.
  function snippetCheck(list, trigger, expansion, editing) {
    const have = Array.isArray(list) ? list : [];
    const t = snippetTrigger(trigger);
    const x = String(expansion == null ? '' : expansion).trim();
    if (!t) return { ok: false, field: 'trigger', error: "Type the phrase you'll say first." };
    if (t.length > SNIPPET_MAX_TRIGGER) {
      return { ok: false, field: 'trigger', error: `Keep the phrase to ${SNIPPET_MAX_TRIGGER} characters or fewer.` };
    }
    if (!x) return { ok: false, field: 'text', error: 'Type the text to paste.' };
    if (x.length > SNIPPET_MAX_EXPANSION) {
      return { ok: false, field: 'text', error: `Keep the text to ${formatCount(SNIPPET_MAX_EXPANSION)} characters or fewer.` };
    }
    const key = t.toLowerCase();
    const same = have.find((s, i) => i !== editing && snippetTrigger(s.trigger).toLowerCase() === key);
    if (same) return { ok: false, field: 'trigger', error: `"${snippetTrigger(same.trigger)}" is already a snippet.` };
    if (editing < 0 && have.length >= SNIPPET_MAX_COUNT) {
      return { ok: false, field: 'trigger', error: `You can keep up to ${SNIPPET_MAX_COUNT} snippets.` };
    }
    return { ok: true, trigger: t, expansion: x };
  }

  // "3 snippets" beside the heading.
  function snippetSummary(n) {
    const c = Math.max(0, Number(n) || 0);
    return c === 1 ? '1 snippet' : `${formatCount(c)} snippets`;
  }

  // A count under the text box, only once it is nearly full.
  function snippetCounter(length) {
    const n = Math.max(0, Number(length) || 0);
    return n >= SNIPPET_MAX_EXPANSION * 0.9
      ? `${formatCount(n)} of ${formatCount(SNIPPET_MAX_EXPANSION)} characters` : '';
  }

  // The undo line after a change: Removed "my address".
  function snippetDone(kind, trigger) {
    const verb = { remove: 'Removed', edit: 'Changed' }[kind] || 'Saved';
    return `${verb} "${snippetTrigger(trigger)}".`;
  }

  // The Journal's day rows: "Friday" on the left, "25 September" on the
  // right (with the year when it isn't this year). Keys are "YYYY-MM-DD".
  const WEEKDAYS = ['Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday'];
  const MONTHS = ['January', 'February', 'March', 'April', 'May', 'June', 'July', 'August',
    'September', 'October', 'November', 'December'];

  function dayKey(ts) {
    const m = String(ts || '').match(/^(\d{4})-(\d{2})-(\d{2})/);
    return m ? m[0] : '';
  }

  function dayLabel(key, today) {
    const m = String(key || '').match(/^(\d{4})-(\d{2})-(\d{2})$/);
    if (!m) return { day: 'Earlier', date: '' };
    const d = new Date(+m[1], +m[2] - 1, +m[3]);
    const now = today || new Date();
    const year = d.getFullYear() === now.getFullYear() ? '' : ` ${d.getFullYear()}`;
    return { day: WEEKDAYS[d.getDay()], date: `${d.getDate()} ${MONTHS[d.getMonth()]}${year}` };
  }

  // Numbers in the stat strip: "31,920", and "110k" past 100,000 so the
  // strip keeps its width.
  function statNumber(n) {
    const v = Math.max(0, Math.round(Number(n) || 0));
    return v >= 100000 ? `${Math.round(v / 1000)}k` : formatCount(v);
  }

  // ── Journal search ────────────────────────────────────────────────────
  // Search waits for a short pause in typing: every keystroke used to
  // rebuild every card, 340 to 713 ms each at 3,300 entries.
  const SEARCH_DEBOUNCE_MS = 150;

  function debounce(fn, ms, timers) {
    // Wrapped: a browser's setTimeout throws "Illegal invocation" when it is
    // called as a method of another object.
    const t = timers || { setTimeout: (f, d) => setTimeout(f, d), clearTimeout: (id) => clearTimeout(id) };
    let id = null;
    const run = function (...args) {
      if (id !== null) t.clearTimeout(id);
      id = t.setTimeout(() => { id = null; fn(...args); }, ms);
    };
    run.cancel = () => { if (id !== null) t.clearTimeout(id); id = null; };
    return run;
  }

  // What the Journal shows. A search with no matches used to show "Your
  // journal is empty.", as if the history had gone.
  function feedView(total, query, matches) {
    const q = String(query || '').trim();
    if (!total) return { kind: 'empty' };
    if (q && !matches) {
      const shown = q.length > 40 ? q.slice(0, 40) + '…' : q;
      return { kind: 'no_match', label: `No entries match "${shown}"` };
    }
    return { kind: 'list' };
  }

  // What a screen reader hears when a search's first page arrives. Only the
  // first page (up to pageSize) is loaded, so a full page says "at least".
  function searchAnnouncement(query, count, done) {
    const q = String(query || '').trim();
    if (!q) return '';
    const n = Number(count) || 0;
    if (!n) return 'No entries match.';
    if (!done) return `At least ${formatCount(n)} entries match.`;
    return n === 1 ? '1 entry matches.' : `${formatCount(n)} entries match.`;
  }

  // Arrow keys in a radio group (the theme picker): the index to move to,
  // wrapping at the ends, or -1 when the key isn't one of them.
  // A refused save says why in one plain sentence (the app's own checks write
  // them: "Keep it to 3 words or fewer."). The window used to drop it and say
  // "Couldn't save that" every time. Anything that is not such a sentence (a
  // raw exception text, nothing at all) still gets the generic line, so a
  // Python message never reaches the screen.
  const SAVE_FAILED = "Couldn't save that. Try again.";
  function saveFailedMessage(result) {
    const e = result && typeof result.error === 'string' ? result.error.trim() : '';
    const plain = e.length > 0 && e.length <= 240 && e.indexOf('\n') < 0
      && /^[A-Z0-9"\u201c'(]/.test(e) && /[.!?]$/.test(e)
      && !/(Traceback|Exception|\w+Error:|invalid literal|has no attribute|\bNone\b|\{|\})/.test(e);
    return plain ? e : SAVE_FAILED;
  }

  // One save at a time. A double-click on a hotkey preset sent two saves, and the
  // second rebuilt the keyboard listener while the first was still doing it.
  // `run(fn)` does nothing (and says so) when a save is already under way.
  function savingGate() {
    let busy = false;
    return {
      busy() { return busy; },
      enter() { if (busy) return false; busy = true; return true; },
      leave() { busy = false; },
      async run(fn) {
        if (!this.enter()) return false;
        try { await fn(); return true; } finally { this.leave(); }
      },
    };
  }

  function radioMove(index, count, key) {
    if (!count || index < 0) return -1;
    if (key === 'ArrowRight' || key === 'ArrowDown') return (index + 1) % count;
    if (key === 'ArrowLeft' || key === 'ArrowUp') return (index - 1 + count) % count;
    if (key === 'Home') return 0;
    if (key === 'End') return count - 1;
    return -1;
  }

  // After removing the item at `index`, which of the `left` items keeps
  // focus: the next one (now at the same index), else the previous one, or
  // -1 when none are left.
  function focusAfterRemove(index, left) {
    if (!left || index < 0) return -1;
    return Math.min(index, left - 1);
  }

  // ── First-run setup (3.15) ────────────────────────────────────────────

  // What the key box says about what was typed or pasted, before asking
  // Groq. Setup only takes a Groq key; OpenAI and Cerebras are added later
  // in Settings, so their keys are named rather than called wrong.
  function keyInputView(value) {
    const v = String(value || '').trim();
    if (!v) return { kind: 'empty', message: '' };
    if (v.startsWith('gsk_')) {
      return v.length >= 20 ? { kind: 'ok', message: '' }
        : { kind: 'short', message: 'That key looks too short. Click Copy in Groq and try again.' };
    }
    if (v.startsWith('csk-')) return { kind: 'cerebras', message: "That's a Cerebras key. Setup needs a free Groq key. You can add Cerebras later in Settings." };
    if (v.startsWith('sk-')) return { kind: 'openai', message: "That's an OpenAI key. Setup needs a free Groq key. You can add OpenAI later in Settings." };
    return { kind: 'bad', message: "That doesn't look like a Groq key. Groq keys start with gsk_." };
  }

  // One row per job a new Groq key has to do (app.py validate_groq_key,
  // src/first_run.py groq_services).
  const SERVICE_CHIPS = {
    ok: { chip: 'Ready', cls: 'chip-ok', icon: 'check', tile: 'is-ok' },
    missing: { chip: 'Not listed', cls: 'chip-warn', icon: 'alert', tile: 'is-warn' },
    unchecked: { chip: 'Key saved', cls: '', icon: 'check', tile: 'is-ok' },
  };
  function serviceRows(services) {
    const list = Array.isArray(services) && services.length ? services
      : [{ name: 'Speech to text', provider: 'Groq', model: '', status: 'unchecked' },
         { name: 'Clean-up', provider: 'Groq', model: '', status: 'unchecked' }];
    return list.map((s) => {
      const v = SERVICE_CHIPS[s.status] || SERVICE_CHIPS.unchecked;
      const where = [s.provider || 'Groq', s.model].filter(Boolean).join(' · ');
      return {
        title: s.name, chip: v.chip, chipCls: v.cls, icon: v.icon, tile: v.tile,
        desc: s.status === 'missing' ? `${where}. Groq didn't list this model for your key.` : where,
      };
    });
  }

  // "You said", with the words the clean-up left out struck through, as on
  // the website: "Send it to [John, sorry,] Alex, by Wednesday at three."
  // A word-level longest common subsequence of the two texts, ignoring case
  // and punctuation. When the clean-up rewrote more than half the words,
  // striking most of the sentence would say nothing useful, so nothing is
  // struck. Returns [{text, cut}] pieces that join back to `said` exactly.
  // `maxCut` is that share (0.5 by default): a rewrite shown in the Journal
  // passes 1, because there the changes are the point.
  function saidDiff(said, wrote, maxCut) {
    const text = String(said || '');
    const tokens = text.match(/\S+\s*/g) || [];
    const lead = text.slice(0, text.length - tokens.join('').length);
    const norm = (t) => t.toLowerCase().replace(/[^\p{L}\p{N}']/gu, '');
    const a = tokens.map(norm);
    const b = (String(wrote || '').match(/\S+/g) || []).map(norm).filter(Boolean);
    const n = a.length, m = b.length;
    const L = Array.from({ length: n + 1 }, () => new Array(m + 1).fill(0));
    for (let i = n - 1; i >= 0; i--) {
      for (let j = m - 1; j >= 0; j--) {
        L[i][j] = a[i] && a[i] === b[j] ? L[i + 1][j + 1] + 1 : Math.max(L[i + 1][j], L[i][j + 1]);
      }
    }
    const cut = new Array(n).fill(false);
    let i = 0, j = 0;
    while (i < n) {
      if (!a[i]) { i++; continue; }                       // punctuation on its own stays
      if (j < m && a[i] === b[j]) { i++; j++; continue; }
      if (j < m && L[i][j + 1] > L[i + 1][j]) { j++; continue; }
      cut[i] = true; i++;
    }
    const words = a.filter(Boolean).length;
    const cutWords = cut.filter(Boolean).length;
    const share = typeof maxCut === 'number' ? maxCut : 0.5;
    if (!cutWords || cutWords > words * share) return text ? [{ text, cut: false }] : [];
    const out = lead ? [{ text: lead, cut: false }] : [];
    tokens.forEach((t, k) => {
      if (cut[k]) {
        const body = t.replace(/\s+$/, ''), space = t.slice(body.length);
        const last = out[out.length - 1];
        // Join a run of cut words, keeping the spaces between them inside.
        if (last && last.cut && last.pendingSpace !== undefined) { last.text += last.pendingSpace + body; last.pendingSpace = space; }
        else out.push({ text: body, cut: true, pendingSpace: space });
      } else {
        const last = out[out.length - 1];
        const pre = last && last.cut ? last.pendingSpace : '';
        if (last && last.cut) delete last.pendingSpace;
        if (last && !last.cut) last.text += pre + t;
        else out.push({ text: pre + t, cut: false });
      }
    });
    const last = out[out.length - 1];
    if (last && last.cut) { const s = last.pendingSpace; delete last.pendingSpace; if (s) out.push({ text: s, cut: false }); }
    return out;
  }

  // The theme at start-up. settings.json (Python) is the record: the
  // window runs in private mode, so localStorage is empty after every
  // restart and its 'cream' default must never be written over the saved
  // choice. Returns what to show now ('apply') and what to save ('save').
  // A choice only this page holds (from an older build) is saved once.
  const THEMES = ['cream', 'dark', 'auto'];
  function startupTheme(saved, local) {
    const s = THEMES.includes(saved) ? saved : null;
    const l = THEMES.includes(local) ? local : null;
    if (s) return { apply: s, save: null };
    if (l && l !== 'cream') return { apply: l, save: l };
    return { apply: null, save: null };
  }

  // The steps of setup, in order. The Mac adds its permissions screen.
  function setupSteps(isMac) {
    return isMac ? ['connect', 'permissions', 'try', 'anywhere'] : ['connect', 'try', 'anywhere'];
  }

  // ══ Setup's first step: on this computer (free, no key), or a key ═══════
  // The two cards of #obStepConnect in its "choose" state (app.js wiz*).
  // `stt` is local_stt_status(); `way` is the card that was chosen: 'local',
  // 'key', or '' while nothing is.

  // Which way a saved setup is on. "On this computer" wins: someone who chose
  // it and also has a key (for the clean-up) is still on the free way.
  function setupWay(status) {
    status = status || {};
    if (status.transcription_mode === 'local') return 'local';
    return status.has_key ? 'key' : '';
  }

  // The stepper. The first step is named for the way chosen (it was always
  // "Connect Groq").
  const SETUP_LABELS = { permissions: 'Permissions', try: 'Try it', anywhere: 'Use it anywhere' };
  const SETUP_CONNECT_LABELS = { '': 'How it runs', local: 'On this computer', key: 'Connect Groq', plus: PLUS_NAME };
  function setupStepLabel(step, way) {
    if (step === 'connect') return SETUP_CONNECT_LABELS[way] || SETUP_CONNECT_LABELS[''];
    return SETUP_LABELS[step] || '';
  }

  // "574 MB", "1.6 GB": a download's size as people say it.
  function modelSize(bytes) {
    const n = Math.round((Number(bytes) || 0) / 1e6);
    if (n <= 0) return '';
    return n >= 1000 ? `${(n / 1000).toFixed(1)} GB` : `${n} MB`;
  }

  // ══ The writing model on this computer (src/local_llm.py) ═══════════════
  // An optional second download that tidies text and writes meeting notes
  // with no key. `llm` is local_llm_status(). It is shown only where it is
  // offered: this build has the engine, and the computer is an Apple Silicon
  // Mac with 16 GB of memory or more (or it is here already).
  const WRITING_TITLE = 'Writing on this computer';
  const WRITING_ABOUT = 'Optional. Tidies text and writes notes with no key.';
  // One honest line, under "How it works": measured on an M5 with 16 GB (docs/OFFLINE-TRANSCRIPTION.md).
  const WRITING_HOW = 'The writing model is for an Apple Silicon Mac with 16 GB of memory or more: about two seconds to tidy a dictation, a minute or two for a long meeting\u2019s notes. A key is quicker, and better with long meetings.';
  const WRITING_LOW_MEMORY = 'Not offered here: it needs 16 GB of memory.';
  // Measured on a Windows PC (RTX 4070 SUPER, i7-14700F), with llama.cpp's own
  // server (src/local_llm_server.py): 0.4 to 0.8 s a dictation on the card,
  // 3.9 to 5.7 s on the processor; a meeting's notes in 2.3 s and 16 s.
  const WRITING_HOW_NVIDIA = 'On your NVIDIA graphics card: under a second to tidy a dictation, a few seconds for a meeting’s notes. The download is the model and the engine that runs it. A key is quicker, and better with long meetings.';
  const WRITING_HOW_CPU = 'On this computer’s processor: about four to six seconds to tidy a dictation, longer for a meeting’s notes. Slower than a key, but free, and nothing leaves this computer. The download is the model and the engine that runs it.';
  const WRITING_ABOUT_CPU = 'Optional. Slower here, but free and private.';

  function _llmKnown(llm) {
    return llm && llm.ok !== false && typeof llm.state === 'string' ? llm : null;
  }

  // Is the writing model offered on this computer at all?
  function writingOffered(llm) {
    const s = _llmKnown(llm);
    return !!s && s.available === true && (s.suits_machine === true || s.state === 'ready');
  }

  // The row in Settings, Keys and providers, under "On this computer".
  // `hasKey`: is any provider's key saved? Then, and only then, the person
  // is asked which of the two to use.
  function writingRowView(llm, hasKey) {
    const s = _llmKnown(llm);
    const none = { show: false, title: WRITING_TITLE, about: '', how: '', state: '', percent: 0, bar: false,
      download: '', stop: false, remove: false, choice: false, chosen: false };
    if (!s || s.available !== true) return none;
    if (!writingOffered(llm)) {
      // A Mac it is too big for is told why; anything else is not shown it.
      return s.machine_reason === 'low_memory'
        ? { ...none, show: true, about: WRITING_LOW_MEMORY } : none;
    }
    const size = modelSize(s.bytes_total);
    const percent = Math.max(0, Math.min(100, Math.round(Number(s.percent) || 0)));
    // Windows (src/local_llm.py machine_verdict): on an NVIDIA card it is as
    // quick as on a Mac; on the processor it is slower, and says so first.
    const how = s.machine_reason === 'nvidia' ? WRITING_HOW_NVIDIA
      : s.machine_reason === 'cpu' ? WRITING_HOW_CPU : WRITING_HOW;
    const about = s.machine_reason === 'cpu' ? WRITING_ABOUT_CPU : WRITING_ABOUT;
    const view = { ...none, show: true, about, how, percent };
    if (s.state === 'downloading') {
      return { ...view, bar: true, stop: true,
        state: `Downloading, ${percent}%${size ? ` of ${size}` : ''}` };
    }
    if (s.state === 'ready') {
      const chosen = s.mode === 'local';
      // Say who is tidying text right now, so nobody has to guess which way
      // they are running: this computer, or their key.
      const who = hasKey && !chosen ? '. Your key still does the writing.'
        : '. Tidying text here.';
      return { ...view, remove: true, choice: !!hasKey, chosen,
        state: `Ready, ${modelSize(s.size_on_disk || s.bytes_total)}${who}` };
    }
    // Not here yet, though this computer was chosen: the key does the writing.
    const idle = hasKey && s.mode === 'local' ? 'Not downloaded, so your key does the writing for now.' : '';
    return { ...view, download: `Download${size ? ` (${size})` : ''}`,
      state: s.error ? s.error : (s.bytes_done ? DOWNLOAD_STOPPED : idle) };
  }

  // The first row under "On this computer": the speech model's state in a
  // word or two, and the one button that fits. `s` is local_stt_status().
  const DOWNLOAD_STOPPED = 'Stopped part-way. It carries on from there.';
  function speechRowView(s) {
    const none = { off: false, state: '', percent: 0, bar: false, download: '', stop: false, remove: false };
    if (!s) return none;
    if (!s.available) return { ...none, off: true, state: 'Not available on this computer yet.' };
    const size = modelSize(s.bytes_total);
    const percent = Math.max(0, Math.min(100, Math.round(Number(s.percent) || 0)));
    if (s.state === 'downloading') {
      return { ...none, bar: true, stop: true, percent,
        state: s.waiting ? `Waiting for the internet at ${percent}%. It carries on by itself.` : `Downloading, ${percent}%${size ? ` of ${size}` : ''}` };
    }
    if (s.state === 'ready') {
      const here = modelSize(s.size_on_disk || s.bytes_total);
      return { ...none, remove: true, percent: 100, state: `Ready${here ? `, ${here}` : ''}` };
    }
    return { ...none, download: `Download${size ? ` (${size})` : ''}`,
      state: s.error ? s.error : (s.bytes_done ? DOWNLOAD_STOPPED : 'Not downloaded') };
  }

  // ══ The graphics card (src/gpu_pack.py, Windows) ═════════════════════════
  // NVIDIA's libraries, fetched on one click (about 1.25 GB, never on their
  // own), so "On this computer" runs on an NVIDIA card: a dictation went from
  // 2.4 to 4.5 s on the processor to 0.43 s. `g` is gpu_pack_status(); the
  // row exists only where it is offered (an NVIDIA card, the libraries missing).
  const GPU_TITLE = 'Use your graphics card';
  const GPU_ABOUT = 'Much faster. One download from NVIDIA.';
  const GPU_ON = 'On. Speech runs on your graphics card.';
  const GPU_FAILED = 'It didn’t download. Try again.';

  function gpuRowView(g) {
    const none = { show: false, title: GPU_TITLE, about: '', state: '', percent: 0, bar: false,
      download: '', stop: false, remove: false };
    if (!g || g.ok === false || g.offered !== true) return none;
    const size = modelSize(g.bytes_total);
    const percent = Math.max(0, Math.min(100, Math.round(Number(g.percent) || 0)));
    const view = { ...none, show: true, about: GPU_ABOUT, percent };
    if (g.state === 'downloading') {
      return { ...view, bar: true, stop: true, state: `Downloading, ${percent}%${size ? ` of ${size}` : ''}` };
    }
    if (g.state === 'ready') {
      return { ...view, about: GPU_ON, remove: true, percent: 100,
        state: `Ready, ${modelSize(g.size_on_disk || g.bytes_total)}` };
    }
    return { ...view, download: `Download${size ? ` (${size})` : ''}`,
      state: g.error ? GPU_FAILED : (g.bytes_done ? DOWNLOAD_STOPPED : '') };
  }

  // The line under "On this computer". Where speech runs on the processor it
  // says so before anyone waits: slower than a key, but free and private
  // (asked for in Nov 2026: real dictations took 2.4 to 4.5 s there). Fast
  // where it runs on the graphics: an Apple Silicon Mac, or an NVIDIA card
  // with its libraries. `s` is local_stt_status(), `g` gpu_pack_status().
  const LOCAL_LINE = 'Private. One download.';
  const LOCAL_SLOWER = 'Slower on this computer, but free and private.';
  const LOCAL_SLOWEST = 'Slow and less accurate here, but free and private.';

  function localCardLine(s, g) {
    if (!s || s.available !== true) return LOCAL_LINE;
    if (s.machine_reason === 'apple_silicon' || s.machine_reason === 'nvidia') return LOCAL_LINE;
    if (g && g.ok !== false && (g.state === 'ready' || g.state === 'not_needed')) return LOCAL_LINE;
    if (s.machine_reason === 'small_machine') return LOCAL_SLOWEST;
    if (s.machine_reason === 'cpu') return LOCAL_SLOWER;
    return LOCAL_LINE;                // not known: promise nothing either way
  }

  // The line under the two cards. It said notes need a key "either way",
  // which stops being true the moment the writing model is here.
  // With Waffler Plus the chosen way (`plus`) nothing needs a key at all.
  function howItRunsNote(llm, hasKey, plus) {
    if (plus === true) return `${PLUS_NAME} covers dictation, meetings and their notes. No key, no download.`;
    const s = _llmKnown(llm);
    const covers = 'This choice covers dictation and meetings.';
    if (s && s.available === true && s.state === 'ready' && (!hasKey || s.mode === 'local')) {
      return `${covers} Text is tidied and meeting notes are written on this computer too.`;
    }
    if (writingOffered(llm)) return `${covers} Tidying text and writing a meeting\u2019s notes need a key, or the second download.`;
    return `${covers} Writing a meeting\u2019s notes still needs a key, either way.`;
  }

  // Setup's first screen: the optional extra under the free card. One line
  // and one button; nothing waits for it, and setup carries on without it.
  function setupExtraView(llm) {
    const s = _llmKnown(llm);
    if (!writingOffered(llm)) return { show: false, line: '', button: '', stop: false };
    const size = modelSize(s.bytes_total);
    const percent = Math.max(0, Math.min(100, Math.round(Number(s.percent) || 0)));
    if (s.state === 'ready') {
      return { show: true, line: 'Added: your text is tidied and meeting notes are written on this computer too.', button: '', stop: false };
    }
    if (s.state === 'downloading') {
      return { show: true, line: `Fetching the optional extra: ${percent}%${size ? ` of ${size}` : ''}. Nothing waits for it.`, button: 'Stop', stop: true };
    }
    const what = `Optional extra${size ? ` (${size})` : ''}: tidy your text and write meeting notes on this computer too. It suits this Mac; it can also be added later in Settings.`;
    return { show: true, line: s.error ? s.error : what, button: s.bytes_done ? 'Carry on' : 'Add it', stop: false };
  }

  function _sttKnown(stt) {
    return stt && stt.ok !== false && stt.available !== false && typeof stt.state === 'string' ? stt : null;
  }

  // The card that comes first and is marked "Recommended for this computer":
  // the free one where the machine suits it (src/local_stt.py
  // machine_verdict), else the key. Nothing known promises nothing.
  function setupRecommended(stt) {
    const s = _sttKnown(stt);
    return s && s.suits_machine === true ? 'local' : 'key';
  }

  const SETUP_NO_ENGINE = "This copy of Waffler can't turn speech into text on this computer yet. Use your own key.";

  // The free card: its state, the one line under it, and its one button.
  // `done` is "the first step is complete this way": chosen, and the model is
  // here or on its way (setup carries on while it downloads).
  function setupLocalView(stt, way) {
    const s = _sttKnown(stt);
    const rec = setupRecommended(stt);
    if (!s) {
      return { rec, state: 'unavailable', percent: 0, size: '', slow: false, line: SETUP_NO_ENGINE,
        button: '', canStop: false, canChoose: false, done: false };
    }
    const size = modelSize(s.bytes_total);
    const percent = Math.max(0, Math.min(100, Math.round(Number(s.percent) || 0)));
    const chosen = way === 'local';
    let state = 'idle';
    if (s.state === 'ready') state = 'ready';
    else if (s.state === 'downloading') state = 'downloading';
    else if (s.error) state = 'failed';
    else if (Number(s.bytes_done) > 0) state = 'stopped';
    const of = size ? ` of ${size}` : '';
    const line = {
      idle: '',
      downloading: s.waiting ? `Waiting for the internet at ${percent}%. It carries on by itself.`
        : `Downloading: ${percent}%${of}. Carry on with setup while it arrives.`,
      stopped: `Stopped at ${percent}%. It carries on from where it stopped.`,
      failed: String(s.error || ''),
      ready: chosen ? 'Downloaded and ready. No key, no account.'
        : `Already downloaded${size ? ` (${size})` : ''}. Ready to use.`,
    }[state];
    const button = {
      idle: 'Download and start', downloading: '', stopped: 'Carry on downloading', failed: 'Try again',
      ready: chosen ? '' : 'Use this computer',
    }[state];
    // A machine that runs it on the processor is told before it chooses:
    // slower, but free and private. One too small for it keeps its own, plainer
    // sentence (`slow`, the page as written).
    const warn = s.suits_machine !== false && s.machine_reason === 'cpu' ? LOCAL_SLOWER : '';
    return { rec, state, percent, size, waiting: state === 'downloading' && s.waiting === true, slow: s.suits_machine === false, warn, line, button,
      canStop: state === 'downloading', canChoose: true,
      done: chosen && (state === 'ready' || state === 'downloading') };
  }

  // A signed-in account that has Waffler Plus is asked for no key and no
  // download: the first step says it is ready (app.js wizShowPlus makes the
  // words; the page as written says nothing of Plus) and Continue goes on.
  // Not for someone whose setup is already on a key or on this computer,
  // unless Plus is the way they chose. `acct` is Api.account_status().
  const SETUP_PLUS = { title: `${PLUS_NAME} is ready.`, lede: 'No key. No download.' };
  function setupPlusReady(acct, way) {
    if (!accountHasPlus(acct)) return false;
    return !way || acct.plus_chosen === true;
  }

  // Setup's first step, for someone whose way is their Waffler account: one
  // line under the two cards. Signed out, it signs them in right there; signed
  // in without Waffler Plus while the service sells it, it shows the plans.
  // null: no line (no account service, or nothing it could lead to).
  function setupAccountLine(acct) {
    if (accountSetupOffered(acct)) {
      return { text: 'Have a Waffler account, or want one?', button: 'Create account or sign in', to: 'signin' };
    }
    const v = accountBillingView(acct);
    return v && v.kind === 'buy' ? { text: 'No key and no download:', button: `See ${PLUS_NAME}`, to: 'plans' } : null;
  }

  // The screens that line leads to. None of them is a way to run Waffler yet,
  // so Continue waits, Back goes to the cards, and no key is looked for.
  const SETUP_PLANS_TITLE = PLUS_NAME;
  const SETUP_ACCOUNT_STATES = ['signin', 'signcode', 'signwait', 'plans'];

  // Signed in from there: what comes next. The plan is read a moment after
  // signing in (plus_state 'unknown' until then), so it is waited for, but
  // never for long: 'plus', 'plans' (it can be bought), 'choose' or 'wait'.
  const SETUP_PLAN_WAIT_MS = 8000;
  function setupAfterSignIn(acct, waitedMs) {
    if (accountHasPlus(acct)) return 'plus';
    if (accountView(acct) !== 'in') return 'choose';
    const line = setupAccountLine(acct);
    if (line && line.to === 'plans') return 'plans';
    return acct.plus_state === 'unknown' && !(waitedMs >= SETUP_PLAN_WAIT_MS) ? 'wait' : 'choose';
  }

  // Continue on the first step. On the two cards: the free way once it is
  // downloading or ready, or a key that already passed its check. On the key
  // screens: the key, as it always was.
  function setupConnectDone(state, way, keyOk, stt) {
    if (state === 'plus') return true;
    if (SETUP_ACCOUNT_STATES.includes(state)) return false;
    if (state !== 'choose') return !!keyOk;
    if (way === 'key') return !!keyOk;
    return setupLocalView(stt, way).done;
  }

  // Back, on the first step: from the key screens to the two cards. Not from
  // "Groq is connected" (that screen has its own link) and not from the cards.
  function setupCanGoBack(state) {
    return ['start', 'waiting', 'checking', 'error', ...SETUP_ACCOUNT_STATES].includes(state);
  }

  // The transcription_mode to save now, or '' for nothing. "On this
  // computer" is saved at once when there is no key (so a reopened setup
  // knows the choice, and nothing else could work anyway); with a working
  // key it waits for the model, so dictation never stops in between. A key
  // chosen after the free way goes back to the cloud.
  function setupModeToSave(way, stt, hasKey) {
    const s = _sttKnown(stt);
    if (!s) return '';
    let want = '';
    if (way === 'local' && (s.state === 'ready' || !hasKey)) want = 'local';
    if (way === 'key' && hasKey) want = 'cloud';
    return want && s.mode !== want ? want : '';
  }

  // Try it (and the last step) on the free way, while the model is not here:
  // one plain line, the percentage, and a button when the download is not
  // running. With a key nothing waits.
  function setupModelWait(stt, way) {
    const none = { waiting: false, percent: 100, line: '', steady: '', short: '', button: '' };
    if (way !== 'local') return none;
    const v = setupLocalView(stt, way);
    if (v.state === 'ready') return none;
    const of = v.size ? ` of ${v.size}` : '';
    const line = {
      downloading: v.waiting ? `Waiting for the internet at ${v.percent}%. You can talk as soon as the speech model is here.`
        : `The speech model is still downloading: ${v.percent}%${of}. You can talk as soon as it's here.`,
      stopped: `The speech model stopped downloading at ${v.percent}%. It carries on from where it stopped.`,
      failed: v.line,
      idle: "The speech model isn't downloaded yet.",
      unavailable: v.line,
    }[v.state];
    // `steady` is the same news without the percentage, for a status region:
    // it changes when the state does, not at every look.
    const steady = v.state === 'downloading'
      ? "The speech model is still downloading. You can talk as soon as it's here." : line;
    return { waiting: true, percent: v.percent, line, steady,
      short: v.state === 'downloading' ? `Speech model: ${v.percent}%` : 'Speech model: not downloaded yet',
      button: v.button };
  }

  // What a screen reader is told about the download: when it starts, at each
  // quarter, and how it ends. Never every tick. `prev` is {state, percent}
  // from the time before (setupLocalView's), or null the first time.
  function setupDownloadSaid(prev, stt) {
    const v = setupLocalView(stt, 'local');
    if (!prev) return '';
    if (v.state === 'downloading') {
      if (prev.state !== 'downloading') {
        return prev.percent > 0 ? `Carrying on with the download from ${prev.percent}%.`
          : `Downloading the speech model${v.size ? `, ${v.size}` : ''}.`;
      }
      const quarter = [75, 50, 25].find((q) => prev.percent < q && v.percent >= q);
      return quarter ? `${quarter}% downloaded.` : '';
    }
    if (v.state === 'ready') return prev.state === 'ready' ? '' : 'The speech model is ready.';
    if (v.state === 'failed') return prev.state === 'failed' ? '' : v.line;
    return prev.state === 'downloading' ? `Download stopped at ${v.percent}%.` : '';
  }

  // Setup reopened on the free way with the model not here. Past the first
  // step, the download was running when the app closed (a Mac "Quit &
  // Reopen" after a permission; Continue is off while it is stopped), so it
  // carries on by itself. On the first step it may have been stopped on
  // purpose: the card offers "Carry on downloading".
  function setupShouldResumeDownload(way, step, stt) {
    const s = _sttKnown(stt);
    return way === 'local' && !!s && step !== 'connect' && s.state === 'not_downloaded';
  }

  // Try it, in words that are true for the way chosen. With no key nothing
  // is tidied: the words are typed as they were said (app.py
  // _wizard_finish_practice), so the screen does not promise a tidy version,
  // and the sentence to try has no slip of the tongue to take out.
  function setupTryText(noCleanup) {
    return noCleanup ? {
      say: '“Hi Sam, can we do Thursday at two? I’ll bring the numbers.”',
      working: 'Writing it down.', chip: 'Writing', wrote: 'And the same words, typed, here.',
    } : {
      say: '“Send it to John, sorry, Alex, by Wednesday at three.”',
      working: 'Tidying it up.', chip: 'Cleaning up', wrote: 'And the tidy version here.',
    };
  }

  // ══ Settings (3.15, the Atelier design) ════════════════════════════════

  // General: a few words in the chosen spelling, under "Spelling".
  const SPELLING_SPECIMEN = {
    'en-GB': { words: ['colour', 'organise', 'travelled'], not: 'not color' },
    'en-US': { words: ['color', 'organize', 'traveled'], not: 'not colour' },
  };
  function spellingSpecimen(dialect) {
    const s = SPELLING_SPECIMEN[dialect];
    return s ? { words: s.words.slice(), not: s.not } : null;
  }

  // General, Language: the options for the picker. get_languages() sends them
  // in src/languages.py order; Auto-detect and English stay first and the rest
  // go A to Z, which is easier to find a language in. Anything that is not a
  // {code, name} pair is dropped.
  function languageOptions(list) {
    const ok = (Array.isArray(list) ? list : []).filter((l) => l && typeof l.code === 'string'
      && l.code && typeof l.name === 'string' && l.name);
    const rank = (l) => (l.code === 'auto' ? 0 : (l.code === 'en' ? 1 : 2));
    return ok.map((l) => ({ code: l.code, name: l.name })).sort((a, b) => (rank(a) - rank(b))
      || a.name.toLowerCase().localeCompare(b.name.toLowerCase()));
  }
  // The line under "Language": what Waffler does with the words.
  function languageDesc(code, name) {
    if (code === 'auto') return 'Works out the language each time.';
    return `Written in ${name || code || 'English'}, never translated.`;
  }
  // The toast after saving it.
  function languageSaved(code, name) {
    if (code === 'auto') return 'Waffler will work out the language each time.';
    return `Language set to ${name || code}.`;
  }
  // Under "Spelling": British or American applies to English only (the
  // engine puts the language rule in its place), so say so in any other.
  function spellingNote(language) {
    return !language || language === 'en' ? '' : 'Used when your language is English.';
  }

  // General, under "Paste when I let go": what happens to the clipboard once
  // the text is pasted (settings.json clipboard_after_paste, Mac only: the
  // paste on Windows cannot put it back). "restore" gives you back what you
  // had copied; "keep" leaves the dictation there. With paste off the text is
  // only copied, so there is nothing to put back and the switch is fixed.
  function clipboardAfterPasteView(autoPaste, mode, isMac) {
    if (!isMac) return { visible: false, checked: true, disabled: true, desc: '' };
    if (autoPaste === false) {
      return { visible: true, checked: true, disabled: true, desc: 'Paste is off, so your text stays on the clipboard.' };
    }
    return { visible: true, checked: mode === 'keep', disabled: false, desc: 'Off, what you had copied comes back.' };
  }
  // The toast after changing it.
  function clipboardAfterPasteSaved(mode) {
    return mode === 'keep' ? 'Waffler leaves your text on the clipboard.' : 'Waffler puts back what you had copied.';
  }

  // General, Feedback: the Sounds and Show tips switches (settings.json
  // "sounds" and "tips"). Sounds are off until asked for and tips are on
  // until turned off; anything that is not a real true or false in the
  // settings means that default, as the engine reads it.
  function feedbackView(settings) {
    const s = settings || {};
    return { sounds: s.sounds === true, tips: s.tips !== false };
  }
  // The toast after changing one of them.
  function feedbackSaved(key, on) {
    if (key === 'sounds') return on ? 'Waffler will play soft tones.' : 'Sounds are off.';
    if (key === 'tips') return on ? 'Waffler will show an occasional tip.' : 'Tips are off.';
    return '';
  }

  // ══ Transforms (beta): Settings, Transforms, and the Journal's rewrites ═══
  // The rules and limits are src/transforms.py's, and a test compares them.
  // The sentences are src/user_messages.py's, so the page and the app say the
  // same thing whichever of them notices a problem first.
  const TRANSFORM_RULES = [
    { key: 'grammar', label: 'Grammar, spelling and punctuation', on: true },
    { key: 'clarity', label: 'Make the wording clearer', on: true },
    { key: 'tone', label: 'Keep my tone', on: true },
    { key: 'sentences', label: 'Split long sentences', on: true },
    { key: 'paragraphs', label: 'Improve paragraph breaks', on: true },
    { key: 'structure', label: 'Add lists or headings', on: false },
    { key: 'concise', label: 'Make it shorter', on: false },
  ];
  const TRANSFORM_LIMITS = { custom: 5, name: 40, prompt: 800, rule: 160, rules: 5, outline: 1200 };
  const TRANSFORM_BUILT_IN = [
    { value: 'polish', label: 'Polish' },
    { value: 'prompt_engineer', label: 'Prompt Engineer' },
  ];
  const TRANSFORM_TEXT = {
    nameEmpty: 'Give the transform a name.',
    nameLong: 'Keep the name to 40 characters or fewer.',
    nameTaken: 'You already have a transform with that name.',
    promptEmpty: 'Say what the transform should do.',
    promptLong: 'Keep the instruction to 800 characters or fewer.',
    tooMany: 'You can keep up to 5 transforms of your own.',
    ruleEmpty: 'Type the rule first.',
    ruleLong: 'Keep each rule to 160 characters or fewer.',
    ruleTwice: 'You already have that rule.',
    rulesTooMany: 'You can add up to 5 rules of your own.',
    outlineLong: 'Keep the outline to 1,200 characters or fewer.',
  };

  function _oneLine(text) {
    return String(text == null ? '' : text).split(/\s+/).filter(Boolean).join(' ');
  }

  // The Transforms settings (get_settings().transforms) as the section shows
  // them: anything missing or odd is the default (off, no shortcut, Polish).
  function transformView(settings, isMac) {
    const t = settings && typeof settings.transforms === 'object' && settings.transforms ? settings.transforms : {};
    const pol = t.polish && typeof t.polish === 'object' ? t.polish : {};
    const given = pol.rules && typeof pol.rules === 'object' ? pol.rules : {};
    const custom = (Array.isArray(t.custom) ? t.custom : [])
      .filter((c) => c && typeof c.id === 'string' && typeof c.name === 'string')
      .map((c) => ({ id: c.id, name: c.name, prompt: String(c.prompt || '') }));
    const own = (Array.isArray(pol.custom_rules) ? pol.custom_rules : []).filter((r) => typeof r === 'string');
    const choices = TRANSFORM_BUILT_IN.concat(custom.map((c) => ({ value: c.id, label: c.name })));
    const wanted = typeof t.default === 'string' ? t.default : 'polish';
    const keys = Array.isArray(t.hotkey) ? t.hotkey.filter((k) => typeof k === 'string') : [];
    const skeleton = typeof (t.prompt_engineer || {}).skeleton === 'string' ? t.prompt_engineer.skeleton : '';
    const outlineDefault = typeof t.skeleton_default === 'string' ? t.skeleton_default : '';
    return {
      enabled: t.enabled === true,
      hotkey: keys,
      hotkeyShown: keys.length ? hotkeyName(keys, !!isMac) : '',
      defaultId: choices.some((c) => c.value === wanted) ? wanted : 'polish',
      choices,
      rules: TRANSFORM_RULES.map((r) => ({ key: r.key, label: r.label, on: typeof given[r.key] === 'boolean' ? given[r.key] : r.on })),
      ownRules: own,
      canAddRule: own.length < TRANSFORM_LIMITS.rules,
      outline: skeleton || outlineDefault,
      outlineDefault,
      outlineIsDefault: !skeleton || skeleton === outlineDefault,
      custom,
      canAddCustom: custom.length < TRANSFORM_LIMITS.custom,
    };
  }

  // What to say about a transform of the person's own before it is saved.
  // `list` is the saved ones, `editing` the index being changed (-1 to add).
  function transformCheck(list, name, prompt, editing) {
    const have = Array.isArray(list) ? list : [];
    const n = _oneLine(name);
    const p = String(prompt == null ? '' : prompt).replace(/\r\n?/g, '\n').trim();
    if (!n) return { ok: false, field: 'name', error: TRANSFORM_TEXT.nameEmpty };
    if (n.length > TRANSFORM_LIMITS.name) return { ok: false, field: 'name', error: TRANSFORM_TEXT.nameLong };
    const key = n.toLowerCase();
    const builtIn = TRANSFORM_BUILT_IN.some((b) => b.label.toLowerCase() === key);
    if (builtIn || have.some((c, i) => i !== editing && _oneLine(c.name).toLowerCase() === key)) {
      return { ok: false, field: 'name', error: TRANSFORM_TEXT.nameTaken };
    }
    if (!p) return { ok: false, field: 'prompt', error: TRANSFORM_TEXT.promptEmpty };
    if (p.length > TRANSFORM_LIMITS.prompt) return { ok: false, field: 'prompt', error: TRANSFORM_TEXT.promptLong };
    if (editing < 0 && have.length >= TRANSFORM_LIMITS.custom) return { ok: false, field: 'name', error: TRANSFORM_TEXT.tooMany };
    return { ok: true, name: n, prompt: p };
  }

  // The same for one of the person's own Polish rules.
  function transformRuleCheck(rules, text) {
    const have = Array.isArray(rules) ? rules : [];
    const r = _oneLine(text);
    if (!r) return { ok: false, error: TRANSFORM_TEXT.ruleEmpty };
    if (r.length > TRANSFORM_LIMITS.rule) return { ok: false, error: TRANSFORM_TEXT.ruleLong };
    if (have.some((x) => _oneLine(x).toLowerCase() === r.toLowerCase())) return { ok: false, error: TRANSFORM_TEXT.ruleTwice };
    if (have.length >= TRANSFORM_LIMITS.rules) return { ok: false, error: TRANSFORM_TEXT.rulesTooMany };
    return { ok: true, rule: r };
  }

  // The count under the outline box, and whether it can be saved.
  function transformOutlineView(typed) {
    const text = String(typed == null ? '' : typed).replace(/\r\n?/g, '\n').trim();
    const n = Array.from(text).length;
    const over = n > TRANSFORM_LIMITS.outline;
    return {
      text, chars: n, over,
      counter: over ? `${formatCount(n - TRANSFORM_LIMITS.outline)} over the limit of ${formatCount(TRANSFORM_LIMITS.outline)}`
        : `${formatCount(n)} of ${formatCount(TRANSFORM_LIMITS.outline)}`,
    };
  }

  // The line under the shortcut: nothing while one is set (the keycaps say
  // it), "Not set." otherwise. Where else a transform can be started, and
  // that the key does not reach the app, is under "How it works"
  // (transformHowShortcut).
  function transformShortcutLine(view) {
    return view && view.hotkey && view.hotkey.length ? '' : 'Not set.';
  }

  // "How it works": the shortcut's key, and the menu item for when there is
  // no shortcut. Waffler's menu is in the menu bar on a Mac and in the tray
  // on Windows (a missing isMac reads as a Mac).
  function transformHowShortcut(isMac) {
    return `The key of the shortcut does not reach the app. With no shortcut, use "Transform selected text" in the ${isMac === false ? 'tray' : 'menu bar'}.`;
  }

  // What the page says after a save.
  function transformSaved(what, value) {
    if (what === 'enabled') return value ? 'Transforms are on.' : 'Transforms are off.';
    if (what === 'hotkey') return value ? `Transform shortcut is now ${value}.` : 'Transform shortcut removed.';
    if (what === 'default') return `The shortcut now runs ${value}.`;
    if (what === 'added') return `Added "${value}".`;
    if (what === 'removed') return `Removed "${value}".`;
    if (what === 'outline') return 'Outline saved.';
    return 'Saved.';
  }

  // The hotkey dialog, for the dictation hotkey, the Transform shortcut, the
  // Command shortcut, Paste last, Copy last or the cancel key. `isMac` adds what
  // is true only on a Mac (holding modifier keys alone, the F keys needing Fn).
  function hotkeyDialogText(target, isMac) {
    const press = 'Use a letter, a number or an F key with two modifier keys, or an F key on its own.';
    if (target === 'command') {
      return { title: 'Hold your Command shortcut', sub: `Hold the keys you want, then let go. Use a letter, a number or an F key with two modifier keys${isMac ? ', or just two or more modifier keys, such as Control and Command' : ''}. You will hold these keys while you speak. Esc cancels.` };
    }
    if (target === 'transform') {
      return { title: 'Hold your Transform shortcut', sub: `Hold the keys you want, then let go. ${press} Esc cancels.` };
    }
    if (target === 'paste_last') {
      return { title: 'Hold your Paste last shortcut', sub: `Hold the keys you want, then let go. ${press} It pastes when you let go. Esc cancels.` };
    }
    if (target === 'copy_last') {
      return { title: 'Hold your Copy last shortcut', sub: `Hold the keys you want, then let go. ${press} Esc cancels.` };
    }
    if (target === 'cancel') {
      return { title: 'Press your cancel key', sub: `Press one key: Esc, or an F key. Esc is recorded here, so use Cancel below to close this window.${isMac ? ' On a Mac laptop F1 to F12 need the Fn key unless your keyboard settings use them as standard function keys.' : ''}` };
    }
    return { title: 'Hold your new keys', sub: 'Hold the combination you want, then let go. Esc cancels.' };
  }

  // ── Shortcuts: every shortcut on one page ─────────────────────────────
  // The rows, the rules and the refused combinations come from the app
  // (src/shortcut_settings.py get_shortcuts); these shape them for the page and
  // decide the key the dialog records. The rules themselves are the app's.

  // The shortcuts the hotkey dialog can record besides the dictation hotkey.
  const SHORTCUT_TARGETS = ['transform', 'command', 'paste_last', 'copy_last', 'cancel'];

  function shortcutIsTarget(id) {
    return SHORTCUT_TARGETS.indexOf(id) >= 0;
  }

  // The name the app saves for a key a keyboard event reports, or null for a
  // key a shortcut cannot use. Modifiers are named as the platform names them.
  // Letters differ by platform because the keyboards' listeners do: a Mac's
  // reports the physical key (so `code`), a Windows keyboard hook reports the
  // key by the character it types in the layout in use (so `key`, which is the
  // same key on an AZERTY or Dvorak layout where `code` is not). A key that
  // types no Latin letter (Cyrillic, Greek, a dead key) is still the same
  // virtual key as the physical position, so it falls back to `code`. With
  // `target` 'cancel', Esc is a key to record, not a way to close the dialog.
  function captureKeyId(ev, isMac, target) {
    const e = ev || {};
    const key = typeof e.key === 'string' ? e.key : '';
    const code = typeof e.code === 'string' ? e.code : '';
    const mods = isMac
      ? { Control: 'control', Alt: 'option', Shift: 'shift', Meta: 'cmd', OS: 'cmd' }
      : { Control: 'ctrl', Alt: 'alt', Shift: 'shift', Meta: 'win', OS: 'win' };
    if (Object.prototype.hasOwnProperty.call(mods, key)) return mods[key];
    if (target === 'cancel' && (key === 'Escape' || code === 'Escape')) return 'esc';
    // Space is no part of a shortcut, but it is recorded for the shortcuts that
    // are checked by the app, so that Command + Space is refused with the reason
    // (it opens Spotlight) rather than ignored. The dictation hotkey's dialog
    // never recorded it and still does not.
    if ((target === 'transform' || target === 'command' || target === 'paste_last' || target === 'copy_last')
        && (key === ' ' || code === 'Space')) return 'space';
    if (!isMac && /^[A-Za-z]$/.test(key)) return key.toLowerCase();
    let m = /^Key([A-Z])$/.exec(code);
    if (m) return m[1].toLowerCase();
    m = /^Digit([0-9])$/.exec(code);
    if (m) return m[1];
    m = /^(F(?:[1-9]|1[0-9]|2[0-4]))$/.exec(code);
    return m ? m[1].toLowerCase() : null;
  }

  // The page's rows from get_shortcuts(): anything odd is left out or empty.
  // `off` is a shortcut whose feature is switched off: it is drawn greyed with
  // where to turn it on, and cannot be changed until it is on.
  const SHORTCUT_SECTIONS = { 'Transforms': 'transforms', 'Command mode': 'command' };

  function shortcutRows(data, isMac) {
    const rows = data && Array.isArray(data.rows) ? data.rows : [];
    return rows.filter((r) => r && typeof r.id === 'string' && typeof r.label === 'string').map((r) => {
      const keys = (Array.isArray(r.keys) ? r.keys : []).filter((k) => typeof k === 'string');
      const set = keys.length > 0;
      const off = r.enabled === false;
      const label = r.label;
      const fixed = r.kind === 'fixed' || r.editable === false;
      const shown = set ? hotkeyName(keys, !!isMac) : '';
      return {
        id: r.id,
        label,
        description: typeof r.description === 'string' ? r.description : '',
        kind: r.kind === 'hold' || r.kind === 'fixed' ? r.kind : 'press',
        keys,
        set,
        shown,
        capsLabel: set ? `${label} shortcut: ${shown}` : `${label} shortcut: not set`,
        fixed,
        off,
        canChange: !fixed && !off,
        changeText: set ? 'Change…' : 'Set…',
        changeLabel: `${set ? 'Change' : 'Set'} the ${label} shortcut`,
        canClear: !fixed && !off && r.clearable === true,
        clearText: typeof r.clear_text === 'string' && r.clear_text ? r.clear_text : 'Clear',
        clearLabel: typeof r.clear_label === 'string' && r.clear_label ? r.clear_label : `Clear the ${label} shortcut`,
        conflict: typeof r.conflict === 'string' ? r.conflict : '',
        needs: off && typeof r.needs === 'string' ? r.needs : '',
        needsSection: off && Object.prototype.hasOwnProperty.call(SHORTCUT_SECTIONS, r.needs_section) ? SHORTCUT_SECTIONS[r.needs_section] : '',
      };
    });
  }

  // The "Which shortcuts can I use?" part: sentences, then the refused ones.
  function shortcutRulesView(data) {
    const rules = data && typeof data.rules === 'object' && data.rules ? data.rules : {};
    const lines = (Array.isArray(rules.lines) ? rules.lines : []).filter((l) => typeof l === 'string' && l);
    const reserved = (Array.isArray(rules.reserved) ? rules.reserved : [])
      .filter((x) => x && typeof x.line === 'string' && x.line).map((x) => x.line);
    return { lines, reserved };
  }

  // What the page says after a save. The cancel key is a key, not a shortcut.
  function shortcutSaved(label, shown, cleared, id) {
    const noun = id === 'cancel' ? 'key' : 'shortcut';
    const name = label ? `${label} ${noun}` : (noun === 'key' ? 'Key' : 'Shortcut');
    if (cleared) return `${name} cleared.`;
    return shown ? `${name} is now ${shown}.` : `${name} saved.`;
  }

  // Shortcuts, under the Hands-free row: the "Double-tap to go hands-free"
  // switch (settings.json "double_tap_handsfree", src/double_tap.py). Off until
  // switched on; anything that is not a real true is off, as the engine reads
  // it. The sentence says what the tap does and that holding is unchanged.
  const DOUBLE_TAP_TEXT = {
    label: 'Double-tap to go hands-free',
    desc: 'Tap the hotkey twice to keep recording. Once to finish.',
    // In full, under "How it works" (index.html shortcutsHowDoubleTap).
    how: 'Double-tap: tap your dictation hotkey twice, quickly, to keep recording without holding it. Tap it once to finish. Holding the hotkey works as it always did.',
    on: 'Waffler will keep recording when you double-tap.',
    off: 'Double-tap is off.',
  };
  function doubleTapView(data) {
    return { on: !!data && data.double_tap_handsfree === true, label: DOUBLE_TAP_TEXT.label, desc: DOUBLE_TAP_TEXT.desc };
  }
  function doubleTapSaved(on) {
    return on ? DOUBLE_TAP_TEXT.on : DOUBLE_TAP_TEXT.off;
  }

  // Shortcuts, under that row: "Double-tap to record a meeting" (settings.json
  // "meeting_double_tap"; app.py apply_meeting_tap). On unless switched off,
  // as the engine reads it. While it is on, two taps record a meeting and
  // not a hands-free dictation. The answer of get_shortcuts() says it; an
  // app that has not been restarted yet says it in get_settings().
  const MEETING_TAP_TEXT = {
    label: 'Double-tap to record a meeting',
    desc: 'Tap the hotkey twice to start. Twice to finish.',
    // In full, under "How it works" (index.html shortcutsHowMeetingTap).
    how: 'Double-tap to record a meeting: tap your dictation hotkey twice, quickly, to start recording a meeting, and twice again to finish. While this is on, two taps record a meeting, not a hands-free dictation.',
    on: 'Two taps of your hotkey record a meeting.',
    off: 'Two taps no longer record a meeting.',
  };
  function meetingTapView(data, settings) {
    const said = [data, settings].map((x) => (x && typeof x.meeting_double_tap === 'boolean' ? x.meeting_double_tap : null))
      .find((x) => x !== null);
    return { on: said !== false, label: MEETING_TAP_TEXT.label, desc: MEETING_TAP_TEXT.desc };
  }
  function meetingTapSaved(on) {
    return on ? MEETING_TAP_TEXT.on : MEETING_TAP_TEXT.off;
  }

  // General, The pill: "Show the pill when idle" (settings.json "idle_pill",
  // src/idle_pill.py), off until it is exactly true, and "Reset pill
  // position". Mac only for now: the rows are hidden on Windows.
  const PILL_TEXT = {
    on: 'The pill stays on screen. Rest the pointer on it for Paste last and more.',
    off: 'The pill shows only while you dictate.',
    reset: 'The pill is back in its usual place.',
  };
  function pillView(settings, isMac) {
    const s = settings || {};
    return { visible: !!isMac, on: s.idle_pill === true };
  }
  function pillSaved(on) {
    return on ? PILL_TEXT.on : PILL_TEXT.off;
  }

  // What the window calls the key that cancels a recording: "Esc" until the
  // person chooses another, from get_hotkey_config or a Shortcuts row.
  function cancelLabel(name) {
    return typeof name === 'string' && name.trim() ? name.trim() : 'Esc';
  }

  const SHORTCUT_TEXT = {
    resetAsk: 'Reset every shortcut?',
    resetBody: 'Hold to dictate goes back to its default, Cancel to Esc, and Transform, Command mode, Paste last and Copy last lose their shortcuts. Their switches stay as they are.',
    resetDone: 'Shortcuts reset.',
    resetFailed: "Couldn't reset your shortcuts. Try again.",
    loadFailed: "Couldn't read your shortcuts. Try again.",
    saveFailed: "Couldn't save the shortcut. Try again.",
    clearFailed: "Couldn't clear the shortcut. Try again.",
  };

  // What became of the words, for a rewrite's entry in the Journal. `where`
  // is " in Notes" or nothing.
  const TRANSFORM_PASTE = {
    pasted: (where) => `Replaced your selection${where}.`,
    unverified: (where) => `Replaced your selection${where}.`,
    failed: (where) => `Couldn't paste${where}. The rewrite is on your clipboard.`,
    copied: () => 'Copied to the clipboard, not pasted.',
    not_pasted: () => 'Not pasted.',
  };

  // A rewrite's Journal entry (kind "transform"): the two texts with what
  // changed marked (words taken out struck through in the first, words put in
  // marked in the second), how many changes, and where it happened.
  function transformEntryView(item) {
    const e = item && typeof item === 'object' ? item : {};
    const before = String(e.before || ''), after = String(e.after || '');
    const left = saidDiff(before, after, 1);
    const right = saidDiff(after, before, 1);
    const changes = Math.max(left.filter((p) => p.cut).length, right.filter((p) => p.cut).length);
    const words = after.split(/\s+/).filter(Boolean).length;
    const where = typeof e.app === 'string' && e.app ? ` in ${e.app}` : '';
    const say = Object.prototype.hasOwnProperty.call(TRANSFORM_PASTE, e.paste) ? TRANSFORM_PASTE[e.paste] : null;
    return {
      id: Number.isInteger(e.id) && e.id > 0 ? e.id : null,
      name: String(e.transform_name || 'Transform'),
      before, after,
      beforePieces: left, afterPieces: right,
      changes,
      changesLabel: changes ? `${formatCount(changes)} ${changes === 1 ? 'change' : 'changes'}` : 'Punctuation and layout only',
      words: `${formatCount(words)} ${words === 1 ? 'word' : 'words'}`,
      status: say ? say(where) : '',
    };
  }

  // ══ Command mode (beta): Settings, Command mode, and the Journal's commands ═
  // The engines are src/command_mode.py's, and a test compares them. The
  // sentences are src/user_messages.py's where the app says them too.
  const COMMAND_ENGINES = [
    { value: 'perplexity', label: 'Perplexity' },
    { value: 'google', label: 'Google' },
    { value: 'duckduckgo', label: 'DuckDuckGo' },
    { value: 'chatgpt', label: 'ChatGPT' },
    { value: 'claude', label: 'Claude' },
  ];
  const COMMAND_EXAMPLES = [
    { say: 'Make this shorter', does: 'Edits the text you selected.' },
    { say: 'Translate to French', does: 'Edits the text you selected, into another language.' },
    { say: "Reply saying I'll be 10 minutes late", does: 'Writes new text where your cursor is.' },
  ];

  function commandEngineLabel(id) {
    const e = COMMAND_ENGINES.find((x) => x.value === id);
    return e ? e.label : COMMAND_ENGINES[0].label;
  }

  // The Command mode settings (get_settings().command_mode) as the section
  // shows them: anything missing or odd is the default (off, no shortcut,
  // Perplexity).
  function commandView(settings, isMac) {
    const c = settings && typeof settings.command_mode === 'object' && settings.command_mode ? settings.command_mode : {};
    const keys = Array.isArray(c.hotkey) ? c.hotkey.filter((k) => typeof k === 'string') : [];
    const wanted = typeof c.web_engine === 'string' ? c.web_engine : COMMAND_ENGINES[0].value;
    const engine = COMMAND_ENGINES.some((e) => e.value === wanted) ? wanted : COMMAND_ENGINES[0].value;
    return {
      enabled: c.enabled === true,
      hotkey: keys,
      hotkeyShown: keys.length ? hotkeyName(keys, !!isMac) : '',
      engine,
      engineLabel: commandEngineLabel(engine),
      engines: COMMAND_ENGINES,
      examples: COMMAND_EXAMPLES,
    };
  }

  // The line under the shortcut: nothing while one is set (the keycaps say
  // it), "Not set." otherwise. The rest is under "How it works".
  function commandShortcutLine(view) {
    return view && view.hotkey && view.hotkey.length ? '' : 'Not set.';
  }

  // ══ Try it here (Settings, Transforms and Command mode; ui/tryit.js) ══════
  // The box starts with a short rambling sample, and Command mode's second
  // field with an instruction, so one click shows what the feature does. The
  // work is the app's (Api.try_transform, Api.try_command; src/try_it.py).
  const TRY_SAMPLE = "so um i wanted to ask if we could maybe move the meeting to thursday because "
    + "tuesday isn't going to work for me anymore sorry about that";
  const TRY_ASK = 'make this shorter';

  // Can it run (Api.try_it_status)? With no key the button is disabled and
  // one short line says what is needed; the page puts a link to Keys and
  // providers beside it.
  function tryItNeeds(status) {
    const ready = !!(status && status.ok !== false && status.ready === true);
    return { ready, line: ready ? '' : 'Add a key to try this.' };
  }

  // What the box shows for the app's answer. `text` is what goes into the
  // box (null leaves it as it is), `said` the short line beside the button,
  // `undo` whether Undo is offered, and `link` the search a question would
  // open ({ label, query }), shown as a link and opened only by a click.
  function tryItResult(kind, r) {
    const fail = (kind === 'command' ? "Couldn't run that. Try again." : "Couldn't polish that. Try again.");
    if (!r || r.ok !== true) {
      return { text: null, said: (r && typeof r.error === 'string' && r.error) || fail, error: true, undo: false, link: null };
    }
    if (kind === 'command' && r.action === 'ask') {
      const query = typeof r.query === 'string' ? r.query : '';
      const engine = typeof r.engine === 'string' && r.engine ? r.engine : 'the web';
      if (!query) return { text: null, said: fail, error: true, undo: false, link: null };
      return { text: null, said: `It would search ${engine} for`, error: false, undo: false, link: { label: query, query } };
    }
    if (r.changed !== true || typeof r.text !== 'string') {
      return { text: null, said: (typeof r.message === 'string' && r.message) || 'Nothing to change.', error: false, undo: false, link: null };
    }
    const said = kind !== 'command' ? 'Polished.' : (r.action === 'draft' ? 'Written.' : 'Done.');
    return { text: r.text, said, error: false, undo: true, link: null };
  }

  // What the page says after a save.
  function commandSaved(what, value) {
    if (what === 'enabled') return value ? 'Command mode is on.' : 'Command mode is off.';
    if (what === 'hotkey') return value ? `Command shortcut is now ${value}.` : 'Command shortcut removed.';
    if (what === 'engine') return `Questions now open in ${value}.`;
    return 'Saved.';
  }

  // What became of the words, for a command's entry in the Journal.
  const COMMAND_PASTE = {
    edit: {
      pasted: (where) => `Replaced your selection${where}.`,
      unverified: (where) => `Replaced your selection${where}.`,
      failed: (where) => `Couldn't paste${where}. The result is on your clipboard.`,
      copied: () => 'Copied to the clipboard, not pasted.',
      not_pasted: () => 'Not pasted.',
    },
    draft: {
      pasted: (where) => `Added at your cursor${where}.`,
      unverified: (where) => `Added at your cursor${where}.`,
      failed: (where) => `Couldn't paste${where}. The draft is on your clipboard.`,
      copied: () => 'Copied to the clipboard, not pasted.',
      not_pasted: () => 'Not pasted.',
    },
  };

  // A command's Journal entry (kind "command"): what was said, what it did,
  // and for an edit the two texts with what changed marked.
  function commandEntryView(item) {
    const e = item && typeof item === 'object' ? item : {};
    const action = e.action === 'edit' || e.action === 'ask' ? e.action : 'draft';
    const before = String(e.before || ''), after = String(e.after || '');
    const query = String(e.query || '');
    const engine = commandEngineLabel(e.engine);
    const where = typeof e.app === 'string' && e.app ? ` in ${e.app}` : '';
    const table = COMMAND_PASTE[action];
    const say = table && Object.prototype.hasOwnProperty.call(table, e.paste) ? table[e.paste] : null;
    let beforePieces = [], afterPieces = [], changes = 0;
    if (action === 'edit') {
      beforePieces = saidDiff(before, after, 1);
      afterPieces = saidDiff(after, before, 1);
      changes = Math.max(beforePieces.filter((p) => p.cut).length, afterPieces.filter((p) => p.cut).length);
    }
    const words = after.split(/\s+/).filter(Boolean).length;
    return {
      id: Number.isInteger(e.id) && e.id > 0 ? e.id : null,
      action,
      chip: action === 'ask' ? `Searched ${engine}` : (action === 'edit' ? 'Edited' : 'Drafted'),
      icon: action === 'ask' ? 'search' : (action === 'edit' ? 'pencil' : 'text-cursor'),
      instruction: String(e.instruction || ''),
      before, after, query, engine,
      beforePieces, afterPieces, changes,
      changesLabel: action === 'edit'
        ? (changes ? `${formatCount(changes)} ${changes === 1 ? 'change' : 'changes'}` : 'Punctuation and layout only') : '',
      words: action === 'ask' ? '' : `${formatCount(words)} ${words === 1 ? 'word' : 'words'}`,
      status: action === 'ask' ? 'Opened in your browser.' : (say ? say(where) : ''),
    };
  }

  // ── Style (Settings, Style) ──────────────────────────────────────────
  // Clean-up On or Off (settings.json "cleanup"), a style for each kind of
  // app ("style_by_category") and the email signature ("email_signature").
  // The choices and limits are the engine's (src/style_layer.py); a test
  // compares them. The examples under each choice are not made here: the app
  // runs the real rules on a sample sentence (preview_style), so the page
  // never holds a second copy of them.
  const STYLE_KINDS = ['personal', 'work', 'email', 'other'];
  const STYLE_CHOICES = {
    personal: ['auto', 'formal', 'casual', 'very_casual'],
    work: ['auto', 'formal', 'casual', 'excited'],
    email: ['auto', 'formal', 'casual', 'excited'],
    other: ['auto', 'formal', 'casual', 'excited'],
  };
  const STYLE_KIND_TEXT = {
    personal: { title: 'Personal messages', apps: 'Messages, WhatsApp, Telegram, Signal, Discord' },
    work: { title: 'Work chat', apps: 'Slack, Teams, Zoom, Notion, Linear' },
    email: { title: 'Email', apps: 'Mail, Outlook, Spark, Thunderbird, and Gmail in a browser' },
    other: { title: 'Everything else', apps: 'Notes, documents, your browser, any other app' },
  };
  const STYLE_LABELS = {
    auto: 'Automatic', formal: 'Formal', casual: 'Casual', very_casual: 'Very casual', excited: 'Excited',
  };
  const STYLE_ABOUT = {
    auto: 'Waffler writes as it does today. Nothing is changed.',
    formal: 'Capital letters and full stops, as Waffler writes them.',
    casual: 'Takes the full stop off a one-sentence message.',
    very_casual: 'Lower case, and no last full stop. Names in your words and acronyms keep their capitals.',
    excited: 'Ends short statements with an exclamation mark.',
  };
  const STYLE_NOTE = 'Applies to new dictations. Works in English and other Latin-script languages.';
  const STYLE_OFF_NOTE = "Clean-up is off, so styles aren't used until you turn it back on.";
  const SIGNATURE_MAX = 500;      // style_layer.SIGNATURE_MAX_CHARS

  function _styleOf(settings, kind) {
    const saved = settings && settings.style_by_category;
    const v = saved && typeof saved === 'object' ? saved[kind] : '';
    return STYLE_CHOICES[kind].includes(v) ? v : 'auto';
  }

  // The four rows: the kind, the apps it covers, the choices it offers and
  // the one saved.
  function styleRows(settings) {
    return STYLE_KINDS.map((kind) => ({
      kind,
      title: STYLE_KIND_TEXT[kind].title,
      apps: STYLE_KIND_TEXT[kind].apps,
      value: _styleOf(settings, kind),
      about: STYLE_ABOUT[_styleOf(settings, kind)],
      choices: STYLE_CHOICES[kind].map((v) => ({ value: v, label: STYLE_LABELS[v] })),
    }));
  }

  function styleAbout(style) {
    return STYLE_ABOUT[style] || STYLE_ABOUT.auto;
  }

  // Anything but a saved "off" is on, as the engine reads it.
  function cleanupView(settings) {
    const off = !!settings && settings.cleanup === 'off';
    return {
      on: !off,
      desc: off
        ? 'Off, Waffler pastes exactly what it heard.'
        : 'Removes ums, adds punctuation and tidies sentences.',
      note: off ? STYLE_OFF_NOTE : '',
    };
  }

  // The toasts after saving.
  function cleanupSaved(on) {
    return on ? 'Clean-up is on.' : "Clean-up is off. Waffler pastes exactly what it hears.";
  }
  function styleSaved(kind, style) {
    const t = STYLE_KIND_TEXT[kind];
    return t ? `${t.title}: ${STYLE_LABELS[style] || 'Automatic'}.` : 'Style saved.';
  }
  function signatureSaved(enabled) {
    return enabled ? 'Waffler will add your signature to new emails.' : "Waffler won't add a signature.";
  }

  // The signature box: the text as the engine will keep it (outer space off),
  // the count shown under it, and whether it can be saved.
  function signatureView(sig, typed) {
    const saved = sig && typeof sig === 'object' ? sig : {};
    const text = String(typed == null ? (saved.text || '') : typed).replace(/\r\n?/g, '\n').trim();
    const n = Array.from(text).length;
    const over = n > SIGNATURE_MAX;
    return {
      enabled: saved.enabled === true,
      text,
      chars: n,
      over,
      counter: over ? `${formatCount(n - SIGNATURE_MAX)} over the limit of ${formatCount(SIGNATURE_MAX)}`
        : `${formatCount(n)} of ${formatCount(SIGNATURE_MAX)}`,
      hint: saved.enabled === true && !text ? 'Type your signature, or no signature will be added.' : '',
    };
  }

  // General: the microphone meter, a strip of cells like the recording
  // overlay's waffle. The level (0 to 1, app.py get_mic_level) goes through
  // the overlay's own curve (level ** 0.4) so quiet speech still moves it.
  // Returns one entry per cell: 'f' lit, 'p' part lit, '' dark.
  const METER_CELLS = 16;
  function micMeter(level, cells) {
    const n = cells || METER_CELLS;
    const v = Math.pow(Math.min(1, Math.max(0, Number(level) || 0)), 0.4) * n;
    const out = [];
    for (let i = 0; i < n; i++) {
      const fill = v - i;
      out.push(fill >= 0.75 ? 'f' : (fill >= 0.25 ? 'p' : ''));
    }
    return out;
  }

  // General, Microphone (S12; src/mic_ranking.py): the microphones in the order
  // the person prefers them. The window gets get_mic_setup() and saves the
  // whole list with set_mic_ranking(list), so each edit is a pure function
  // from one list to the next, and what the page says is decided here.
  const MIC_MAX = 8;
  const MIC_BLUETOOTH_NOTE = 'A Bluetooth headset switches your music to call quality while Waffler listens through it.';
  function _micName(x) { return String((x && x.name) || '').replace(/\s+/g, ' ').trim(); }
  function micSame(a, b) {
    const k = (x) => _micName({ name: x }).toLowerCase().replace(/\s*\(\d+\)$/, '');
    return !!k(a) && k(a) === k(b);
  }
  // {name, id?}: what is kept in the list, from a row or a device.
  function micEntry(d) {
    const e = { name: _micName(d) };
    if (d && typeof d.id === 'string' && d.id) e.id = d.id;
    return e;
  }
  function micList(view) {
    return (view && Array.isArray(view.ranking) ? view.ranking : []).map(micEntry).filter((e) => e.name);
  }
  // One place up or down (delta -1 or +1); the same list if it cannot move.
  function micMove(list, index, delta) {
    const out = list.slice();
    const j = index + delta;
    if (!(index >= 0 && index < out.length && j >= 0 && j < out.length)) return out;
    [out[index], out[j]] = [out[j], out[index]];
    return out;
  }
  function micRemove(list, index) {
    return list.filter((_, i) => i !== index);
  }
  // At the end (lowest rank); not twice, and not past the most.
  function micAdd(list, device, max) {
    const out = list.slice();
    const e = micEntry(device);
    if (!e.name || out.length >= (max || MIC_MAX) || out.some((x) => micSame(x.name, e.name))) return out;
    out.push(e);
    return out;
  }
  // The rows of the list: what each one says and which buttons it has.
  function micRows(view) {
    const rows = view && Array.isArray(view.ranking) ? view.ranking : [];
    return rows.map((r, i) => {
      const name = _micName(r);
      const chips = [];
      if (r.active) chips.push({ text: 'In use', cls: 'chip-ok' });
      else if (r.present === false) chips.push({ text: 'Not plugged in', cls: '' });
      if (r.bluetooth) chips.push({ text: 'Bluetooth', cls: '' });
      return {
        name, rank: i + 1, total: rows.length, dim: r.present === false, chips,
        note: r.bluetooth ? MIC_BLUETOOTH_NOTE : '',
        canUp: i > 0, canDown: i < rows.length - 1,
        upLabel: `Move ${name} up`, downLabel: `Move ${name} down`,
        removeLabel: `Remove ${name} from the list`,
      };
    });
  }
  // The line at the top: which microphone is in use, or that Waffler follows
  // the computer's own (also the empty state of the list).
  function micStatus(view) {
    if (!view || view.ok === false) {
      return { title: 'Microphone', desc: "Couldn't list your microphones.", following: false, failed: true };
    }
    const rows = Array.isArray(view.ranking) ? view.ranking : [];
    const active = rows.find((r) => r.active);
    if (active) {
      return { title: `Using ${_micName(active)}`, desc: 'The first microphone in your list that is plugged in.', following: false };
    }
    const sys = _micName({ name: view.system });
    let desc = sys ? `Waffler uses your computer's microphone, ${sys}.` : "Waffler uses your computer's microphone.";
    if (view.system_avoided) {
      desc += ' It looks like a Bluetooth headset, so Waffler listens through another microphone and your music stays in high quality.';
    }
    // (The row below, Add a microphone, is how one is added: no sentence for it.)
    if (rows.length) desc += ' None of the microphones in your list is plugged in.';
    return { title: "Follow the system's microphone", desc, following: true };
  }
  function _micOptionLabel(d) {
    return _micName(d) + (d.default ? ' (system default)' : '') + (d.bluetooth ? ' (Bluetooth)' : '');
  }
  // The "Add a microphone" menu. The first option is the prompt; the devices
  // are what is plugged in and not in the list; virtual ones (a meeting
  // app's, a loopback) come only when "Show other devices" is open.
  function micAddOptions(view, showOther) {
    const add = view && Array.isArray(view.add) ? view.add : [];
    const other = view && Array.isArray(view.other) ? view.other : [];
    const max = (view && view.max) || MIC_MAX;
    const full = (view && Array.isArray(view.ranking) ? view.ranking.length : 0) >= max;
    const shown = showOther ? other : [];
    const placeholder = full ? `Your list is full (${max})`
      : (add.length || shown.length ? 'Add a microphone' : 'No other microphone found');
    const options = [{ value: '', label: placeholder, group: '' }];
    add.forEach((d, i) => options.push({ value: `add:${i}`, label: _micOptionLabel(d), group: '' }));
    shown.forEach((d, i) => options.push({ value: `other:${i}`, label: _micOptionLabel(d), group: 'Other devices' }));
    return {
      options, disabled: full || options.length === 1, otherCount: other.length,
      otherLabel: showOther ? 'Hide other devices' : `Show other devices (${other.length})`,
    };
  }
  // The device an option stands for ("add:2", "other:0"), or null.
  function micPick(view, value) {
    const m = /^(add|other):(\d+)$/.exec(String(value || ''));
    if (!m || !view) return null;
    const from = m[1] === 'add' ? view.add : view.other;
    return Array.isArray(from) && from[+m[2]] ? from[+m[2]] : null;
  }
  // What a change says, as a toast and for a screen reader.
  function micSaved(kind, name, rank, total) {
    if (kind === 'add') return `${name} added to your list.`;
    if (kind === 'remove') return `${name} removed.`;
    if (kind === 'move') return `${name} is now number ${rank} of ${total}.`;
    return '';
  }

  // Usage: the last 30 days' words (journal_data.py daily_words, oldest
  // first, ending today) as bars. Guide lines at a round step (1, 2 or 5
  // times a power of ten) about half the busiest day, and the top a little
  // above the busiest bar. The last 7 days are stronger; today is ink.
  function _niceFloor(x) {
    if (!(x > 0)) return 1;
    const p = Math.pow(10, Math.floor(Math.log10(x)));
    const m = x / p;
    return (m >= 5 ? 5 : (m >= 2 ? 2 : 1)) * p;
  }
  function _isoDay(iso, plus) {
    const m = String(iso || '').match(/^(\d{4})-(\d{2})-(\d{2})$/);
    if (!m) return null;
    return new Date(Date.UTC(+m[1], +m[2] - 1, +m[3] + (plus || 0)));
  }
  function _dayMonth(d) {
    return d ? `${d.getUTCDate()} ${MONTHS[d.getUTCMonth()]}` : '';
  }
  function usageChart(daily, startIso) {
    const days = Array.isArray(daily) ? daily.map((n) => Math.max(0, Math.round(Number(n) || 0))) : [];
    const max = Math.max(0, ...days);
    const step = Math.max(1, _niceFloor(max / 2));
    const grid = [];
    for (let g = step; g <= max; g += step) grid.push({ value: g, label: formatCount(g) });
    const top = max ? max * 1.08 : 1;
    const bars = days.map((n, i) => {
      const left = days.length - 1 - i;
      const d = _isoDay(startIso, i);
      return {
        words: n,
        h: n ? Math.max(2, Math.round((n / top) * 1000) / 10) : 0,
        cls: left === 0 ? 'today' : (left < 7 ? 'wk' : 'old'),
        label: `${left === 0 ? 'Today' : _dayMonth(d)}: ${formatCount(n)} ${n === 1 ? 'word' : 'words'}`,
      };
    });
    return {
      empty: max === 0,
      bars,
      grid: grid.map((g) => Object.assign(g, { pos: Math.round((g.value / top) * 1000) / 10 })),
      start: _dayMonth(_isoDay(startIso)),
    };
  }

  // Usage: the figures beside the big total.
  function usageFacts(stats) {
    stats = stats || {};
    const count = Math.round(Number(stats.total_count) || 0);
    const words = Math.round(Number(stats.total_words) || 0);
    return {
      dictations: formatCount(count),
      dictationsLabel: count === 1 ? 'dictation' : 'dictations',
      perDictation: count ? formatCount(words / count) : '0',
    };
  }

  // Keys and providers: what a dictation goes through, left to right.
  const SPEECH_NODE = { groq: 'Groq', api: 'OpenAI', mlx: 'This Mac', faster: 'This computer' };
  function flowView(s) {
    const a = activeProviders(s);
    if (a.speech === PLUS) {
      return { speech: { by: PLUS_NAME, model: '' }, cleanup: { by: PLUS_NAME, model: '' },
        out: s && s.auto_paste === false ? 'Copied' : 'Pasted' };
    }
    return {
      speech: a.speech ? { by: SPEECH_NODE[a.speech], model: SPEECH_MODEL[a.speech] } : null,
      cleanup: a.cleanup === ONDEVICE ? { by: 'This computer', model: CLEANUP_MODEL[ONDEVICE] }
        : a.cleanup ? { by: PROVIDER_NAMES[a.cleanup], model: CLEANUP_MODEL[a.cleanup] }
          : (_freeWay(s, a) ? { by: 'Off', model: 'typed as you said it' } : null),
      out: s && s.auto_paste === false ? 'Copied' : 'Pasted',
    };
  }

  // Keys and providers: each row's state. "Standby" is a saved key that
  // Waffler tries when the one before it doesn't answer.
  const PROVIDER_MARKS = { groq: 'g', openai: 'O', cerebras: 'C' };
  function providerPill(row) {
    if (!row || !row.hasKey) return { pill: 'No key', pillCls: '' };
    return row.status === 'In use' ? { pill: 'In use', pillCls: 'ok' } : { pill: 'Standby', pillCls: '' };
  }

  // Privacy and data: where your voice goes. Speech to text on a provider
  // gets the audio; speech to text on this computer sends only the words,
  // for the clean-up. No key yet: nothing goes anywhere.
  function privacyFlow(s) {
    const a = activeProviders(s);
    if (a.speech === PLUS) return { id: PLUS, name: PLUS_NAME, mark: 'W', what: 'your voice, while you hold' };
    if (a.speech === 'groq' || a.speech === 'api') {
      const id = a.speech === 'api' ? 'openai' : 'groq';
      return { id, name: PROVIDER_NAMES[id], mark: PROVIDER_MARKS[id], what: 'your voice, while you hold' };
    }
    if (a.cleanup && a.cleanup !== ONDEVICE) {      // tidied on this computer: nothing goes anywhere
      return { id: a.cleanup, name: PROVIDER_NAMES[a.cleanup], mark: PROVIDER_MARKS[a.cleanup], what: 'your words, for the clean-up' };
    }
    return null;
  }

  // Hotkey: holding the real hotkey on this page is heard by the app's own
  // listener (the status turns to Recording), which is the test.
  function hotkeyTestLine(heard, keys, isMac) {
    return heard ? `Heard ${hotkeyName(keys, isMac)}. That's working.` : 'Hold it now to test it.';
  }

  // The sentences that name a part of the computer. index.html holds the
  // Mac ones; on Windows app.js puts these in their place. Windows has a
  // tray where a Mac has a menu bar, and no Accessibility permission: there
  // the selected text is read by copying it (src/selection_copy.py).
  function platformText(isMac, plus) {
    const menu = isMac ? 'menu bar' : 'tray';
    const read = isMac ? 'with Accessibility or by copying it' : 'by copying it';
    const through = isMac ? 'through Accessibility or by copying it' : 'by copying it';
    // Where the selected text goes: the provider on the person's own key, or
    // Waffler Plus when that is the way in use (see privacyWay).
    const sentTo = plus === true ? `${PLUS_NAME}, which keeps none of it` : 'your provider on your own key';
    const chosen = plus === true ? PLUS_NAME : 'the provider you chose in Keys and providers';
    return {
      menu,
      transformsHowShortcut: transformHowShortcut(isMac),
      transformsDesc: `It is off until you turn it on. When you use a transform, the text you selected is read from the app in front, ${read}, and sent to ${chosen}. Nothing is read or sent at any other time.`,
      transformsRun: `Shortcut runs sets the transform the shortcut and the ${menu} item use.`,
      transformsOff: `Transforms is off, so the shortcut and the ${menu} item do nothing yet.`,
      privacyTransforms: `Only when you use a transform, Waffler reads the text you selected, ${read}, and sends it to ${sentTo}. The text before and after is kept in your Journal, and Delete all my data clears it with the rest.`,
      privacySelected: `Only when you use a transform: Waffler reads your selection, ${through} and putting your clipboard back, and sends it to ${sentTo}. It never reads a password field.`,
    };
  }

  // About: what is new in this version (each line is in CHANGELOG.md).
  const WHATS_NEW = {
    '3.15': [
      'A new look, matching wafflerai.com, in light and dark.',
      'Setup in three steps, four on a Mac, with a real try-it.',
      'Choose how long your history is kept, and delete it any time.',
    ],
    '3.16': [
      // Keeping your clipboard is the Mac's; Paste last is on both.
      { mac: 'Paste that keeps your clipboard, and Paste last.', win: 'Paste last, from the tray or a shortcut of your own.' },
      'A style for each kind of app, and Clean-up On or Off.',
      'Transforms and Command mode (beta): change text with a shortcut or your voice.',
      { mac: 'Check for updates in one click, from Settings or the menu bar.', win: 'Check for updates in one click, from Settings or the tray.' },
    ],
    '3.17': [
      'Dictations that came out as one long run-on now get their punctuation.',
      'Search the Journal: matches are marked, with a count.',
      'Vocabulary asks before an everyday word becomes a spelling of a name.',
      { mac: 'The first dictation after your Mac wakes no longer loses its start.', win: 'A tidier window, with the right words for Windows.' },
    ],
    '4.0': [
      'Meetings: record one from Home and get a transcript and notes with next steps.',
      'Free, with no key: speech to text on this computer.',
      'An account, optional, keeps meeting notes in step across your devices.',
      'A new look. Vocabulary moved to Settings, Words.',
    ],
  };
  function whatsNew(version, isMac) {
    const m = String(version || '').match(/^(\d+)\.(\d+)/);
    const key = m ? `${m[1]}.${m[2]}` : '';
    if (!WHATS_NEW[key]) return null;
    // A line that differs between a Mac and Windows holds both.
    const items = WHATS_NEW[key].map((line) => (typeof line === 'string' ? line : (isMac === false ? line.win : line.mac)));
    return { title: `New in ${key}`, items };
  }

  // Home, once, on the first start after an update installed from inside
  // Waffler (get_onboarding_status "just_updated"): which version it is now,
  // and the way to Settings, About, where "New in" lists what changed.
  // Nothing for anything that is not a version number.
  function justUpdatedView(version) {
    const v = String(version || '').trim();
    if (!/^\d+\.\d+(\.\d+)*$/.test(v)) return null;
    return { title: `Updated to Waffler ${v}`, desc: "See what's new in Settings, About.", action: "What's new" };
  }

  // ── Vocabulary (3.15, Atelier) ────────────────────────────────────────
  // The page lists each word with what it sounds like, how many dictations
  // it corrected and when it last did (get_vocab_book, from the corrections
  // recorded in the Journal), busiest first.
  const VOCAB_MAX_SOUNDS = 8;      // transcribe_whisper.VOCAB_MAX_SOUNDS
  const MONTHS_SHORT = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
  const DAYS_SHORT = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];

  function _localDate(ts) {
    const m = String(ts || '').match(/^(\d{4})-(\d{2})-(\d{2})(?:T(\d{2}):(\d{2}))?/);
    if (!m) return null;
    return new Date(+m[1], +m[2] - 1, +m[3], +(m[4] || 0), +(m[5] || 0));
  }
  function _daysBetween(a, b) {
    const da = new Date(a.getFullYear(), a.getMonth(), a.getDate());
    const db = new Date(b.getFullYear(), b.getMonth(), b.getDate());
    return Math.round((db - da) / 86400000);
  }

  // "Last used": today, yesterday, 3 days ago, last week, 2 weeks ago, in
  // September (with the year when it isn't this year), or not yet.
  function vocabLastUsed(ts, now) {
    const d = _localDate(ts);
    if (!d) return 'not yet';
    const today = now || new Date();
    const n = _daysBetween(d, today);
    if (n <= 0) return 'today';
    if (n === 1) return 'yesterday';
    if (n < 7) return `${n} days ago`;
    if (n < 14) return 'last week';
    if (n < 28) return `${Math.floor(n / 7)} weeks ago`;
    const year = d.getFullYear() === today.getFullYear() ? '' : ` ${d.getFullYear()}`;
    return `in ${MONTHS[d.getMonth()]}${year}`;
  }

  // Recently corrected: 21:13 today, Sun this week, 28 Sep before that.
  function vocabRecentWhen(ts, now) {
    const d = _localDate(ts);
    if (!d) return '';
    const n = _daysBetween(d, now || new Date());
    const pad = (x) => String(x).padStart(2, '0');
    if (n <= 0) return `${pad(d.getHours())}:${pad(d.getMinutes())}`;
    if (n < 7) return DAYS_SHORT[d.getDay()];
    return `${d.getDate()} ${MONTHS_SHORT[d.getMonth()]}`;
  }

  // "grok, grock" typed in the "sounds like" box: one spelling between
  // commas, spaces tidied as the app saves them, repeats dropped.
  function vocabSoundsParse(input) {
    const out = [];
    String(input == null ? '' : input).split(/[,;\n]/).forEach((s) => {
      const v = s.split(/\s+/).filter(Boolean).join(' ');
      if (v && !out.some((o) => o.toLowerCase() === v.toLowerCase())) out.push(v);
    });
    return out;
  }

  // Can ``word`` have these spellings? ``entries`` is the page's list
  // ({word, sounds_like}). The rules are the app's (clean_sounds_like), said
  // in words: the app would quietly drop these.
  function vocabSoundsCheck(entries, word, spellings, maxLen) {
    const list = Array.isArray(entries) ? entries : [];
    const w = String(word || '').toLowerCase();
    const limit = maxLen || VOCAB_MAX_ENTRY_LEN;
    if (spellings.length > VOCAB_MAX_SOUNDS) return { ok: false, error: `Up to ${VOCAB_MAX_SOUNDS} spellings for each word.` };
    for (const s of spellings) {
      const f = s.toLowerCase();
      if (s.length > limit) return { ok: false, error: `Keep each spelling to ${limit} characters or fewer.` };
      if (!/[\p{L}\p{N}]/u.test(s)) return { ok: false, error: `"${s}" has no letters in it.` };
      if (f === w) return { ok: false, error: `"${s}" is how ${word} is written already. Type what speech to text writes instead.` };
      const other = list.find((e) => e.word.toLowerCase() === f);
      if (other) return { ok: false, error: `${other.word} is in your list as a word of its own, so it can't also be how ${word} sounds.` };
      const owner = list.find((e) => e.word.toLowerCase() !== w && (e.sounds_like || []).some((x) => x.toLowerCase() === f));
      if (owner) return { ok: false, error: `"${s}" already sounds like ${owner.word}.` };
    }
    return { ok: true, error: '' };
  }

  // A "sounds like" that is one everyday word ("your" for a name) would
  // change ordinary speech, so the page asks. What it says, in two places:
  // before saving one (vocabEverydayAsk), and for one saved earlier that
  // nobody has answered (vocabEverydayNotice). ``spellings`` are the ones the
  // app called everyday (check_everyday_sounds).
  function _quoted(list) {
    const q = list.map((s) => `"${s}"`);
    return q.length > 1 ? `${q.slice(0, -1).join(', ')} and ${q[q.length - 1]}` : (q[0] || '');
  }
  function vocabEverydayAsk(word, spellings) {
    const list = (Array.isArray(spellings) ? spellings : []).filter(Boolean);
    if (!list.length) return null;
    const one = list.length === 1;
    return {
      title: `${_quoted(list)} ${one ? 'is an everyday word' : 'are everyday words'}.`,
      detail: `If you use ${one ? 'it' : 'them'}, every ${_quoted(list)} you dictate becomes ${word}, in any sentence.`,
      use: one ? 'Use it anyway' : 'Use them anyway',
      cancel: 'Cancel',
    };
  }
  function vocabEverydayNotice(item) {
    const word = String((item && item.word) || '');
    const s = String((item && item.spelling) || '');
    if (!word || !s) return null;
    return {
      title: `"${s}" for ${word} is an everyday word.`,
      detail: `Waffler leaves it alone until you choose. Keep it to change every "${s}" you dictate to ${word}, or remove it.`,
      keep: 'Keep',
      remove: 'Remove',
      keepLabel: `Keep "${s}" as a spelling of ${word}`,
      removeLabel: `Remove "${s}" from ${word}`,
    };
  }
  // The spellings typed now that were not there before (any capitals).
  function vocabSoundsFresh(before, after) {
    const had = (Array.isArray(before) ? before : []).map((x) => String(x).toLowerCase());
    return (Array.isArray(after) ? after : []).filter((x) => !had.includes(String(x).toLowerCase()));
  }

  // The table: busiest first, then A to Z; each bar against the busiest.
  // ``opts`` (S10): { sort, query } as vocabSortRows and vocabFilter take them.
  // The bars stay against the busiest word of the whole list, so searching
  // does not make a rarely used word look busy.
  function vocabRows(entries, now, opts) {
    const o = opts || {};
    const list = (Array.isArray(entries) ? entries : []).filter((e) => e && typeof e.word === 'string');
    const max = list.reduce((m, e) => Math.max(m, Number(e.count) || 0), 0);
    return vocabSortRows(vocabFilter(list, o.query), o.sort)
      .map((e) => {
        const count = Math.max(0, Number(e.count) || 0);
        return {
          word: e.word,
          sounds: Array.isArray(e.sounds_like) ? e.sounds_like.slice() : [],
          count,
          bar: max ? Math.round((count / max) * 100) : 0,
          last: vocabLastUsed(e.last, now),
          starred: e.starred === true,
        };
      });
  }

  // ── Vocabulary: search, sort, select, import (S10) ─────────────────────
  // How the list can be ordered. "Most used" is the order the page always
  // had; the others are the person's choice (remembered by the page).
  const VOCAB_SORTS = [
    { id: 'used', label: 'Most used' },
    { id: 'recent', label: 'Recently used' },
    { id: 'starred', label: 'Starred first' },
    { id: 'az', label: 'A to Z' },
  ];
  const VOCAB_SORT_DEFAULT = 'used';

  function vocabSortId(id) {
    return VOCAB_SORTS.some((s) => s.id === id) ? id : VOCAB_SORT_DEFAULT;
  }

  // A star only orders the words sent to the speech service as a prompt, and
  // Groq is sent none (get_vocab_book's "prompt_used"). While it is not used,
  // the page shows no stars, so "Starred first" is not an order to offer, and
  // one remembered from before falls back to the default.
  function vocabSortsFor(promptUsed) {
    return VOCAB_SORTS.filter((s) => promptUsed === true || s.id !== 'starred');
  }
  function vocabSortFor(id, promptUsed) {
    const sort = vocabSortId(id);
    return sort === 'starred' && promptUsed !== true ? VOCAB_SORT_DEFAULT : sort;
  }

  // "Suggest words from my edits" is on only when the app says exactly so
  // (get_learn_from_edits: {on: true}). Anything else, a failed call
  // included, is off: the switch was once ticked by an error.
  function learnSwitchOn(answer) {
    return !!(answer && answer.on === true);
  }

  // Lower case with the accents off, so "sinead" finds Sinéad.
  function foldText(text) {
    return String(text == null ? '' : text).normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLowerCase();
  }

  // Does the entry match what was typed in the search box? Every word typed
  // must be found in the word or in one of its "sounds like" spellings, in any
  // case and with or without accents.
  function vocabMatches(entry, query) {
    const terms = foldText(query).split(/\s+/).filter(Boolean);
    if (!terms.length) return true;
    if (!entry || typeof entry.word !== 'string') return false;
    const hay = [entry.word].concat(Array.isArray(entry.sounds_like) ? entry.sounds_like : []).map(foldText).join('\n');
    return terms.every((t) => hay.indexOf(t) >= 0);
  }

  function vocabFilter(entries, query) {
    const list = Array.isArray(entries) ? entries : [];
    return foldText(query).trim() ? list.filter((e) => vocabMatches(e, query)) : list.slice();
  }

  function _byWord(a, b) {
    return a.word.localeCompare(b.word, 'en', { sensitivity: 'base' });
  }

  function _byCount(a, b) {
    return (Number(b.count) || 0) - (Number(a.count) || 0);
  }

  // The list in the chosen order. Every order ends with A to Z, so it is the
  // same each time.
  function vocabSortRows(entries, sort) {
    const by = vocabSortId(sort);
    const list = (Array.isArray(entries) ? entries : []).slice();
    const star = (e) => (e.starred === true ? 0 : 1);
    const last = (e) => (typeof e.last === 'string' ? e.last : '');
    const cmp = {
      used: (a, b) => _byCount(a, b) || _byWord(a, b),
      az: (a, b) => _byWord(a, b),
      starred: (a, b) => star(a) - star(b) || _byCount(a, b) || _byWord(a, b),
      recent: (a, b) => (last(a) === last(b) ? 0 : (!last(a) ? 1 : (!last(b) ? -1 : (last(a) < last(b) ? 1 : -1))))
        || _byCount(a, b) || _byWord(a, b),
    }[by];
    return list.sort(cmp);
  }

  // What a screen reader hears after a search: nothing without one.
  function vocabSearchAnnouncement(query, shown, total) {
    if (!foldText(query).trim()) return '';
    const n = Number(shown) || 0;
    if (!n) return 'No words match.';
    if (n === 1) return '1 word matches.';
    return Number(total) > n ? `${formatCount(n)} of ${formatCount(total)} words match.` : `${formatCount(n)} words match.`;
  }

  // The words kept selected when the list on screen changes: only those still
  // shown, so a bulk remove never takes a word that is out of sight.
  function vocabKeepSelected(selected, shownWords) {
    const shown = new Set(Array.isArray(shownWords) ? shownWords : []);
    return (Array.isArray(selected) ? selected : []).filter((w) => shown.has(w));
  }

  function vocabSelectedLabel(n) {
    const c = Math.max(0, Number(n) || 0);
    return c === 1 ? '1 selected' : `${formatCount(c)} selected`;
  }

  // The undo line after a bulk change.
  function vocabBulkDone(kind, words) {
    const list = Array.isArray(words) ? words : [];
    const n = list.length;
    const what = n === 1 ? list[0] : `${formatCount(n)} words`;
    if (kind === 'remove') return `Removed ${what}.`;
    if (kind === 'star') return `Starred ${what}.`;
    if (kind === 'unstar') return `Unstarred ${what}.`;
    return `Changed ${what}.`;
  }

  // The preview of an import (preview_vocab_import): the counts in plain
  // words, in the order they matter. Empty counts are left out.
  function _plural(n, one, many) {
    const c = Math.max(0, Number(n) || 0);
    return c === 1 ? `1 ${one}` : `${formatCount(c)} ${many}`;
  }

  function vocabImportView(view) {
    const v = view || {};
    const c = v.counts || {};
    const parts = [];
    if (c.new) parts.push({ kind: 'new', text: _plural(c.new, 'new word', 'new words') });
    if (c.updated) parts.push({ kind: 'updated', text: `${_plural(c.updated, 'word', 'words')} gain${c.updated === 1 ? 's' : ''} a spelling or a star` });
    if (c.already) parts.push({ kind: 'already', text: `${formatCount(c.already)} already there` });
    if (c.skipped) parts.push({ kind: 'skipped', text: `${formatCount(c.skipped)} left out` });
    const canApply = (Number(c.new) || 0) + (Number(c.updated) || 0) > 0;
    let headline;
    if (!c.rows) headline = 'Waffler found no rows in that.';
    else if (canApply) headline = 'This is what will change. Nothing is saved until you add it.';
    else headline = 'There is nothing new in that.';
    return { headline, parts, canApply, button: vocabImportButton(c), header: !!v.header };
  }

  function vocabImportButton(counts) {
    const c = counts || {};
    const n = (Number(c.new) || 0) + (Number(c.updated) || 0);
    if (!n) return 'Add to my words';
    return Number(c.new) && !Number(c.updated) ? `Add ${_plural(c.new, 'word', 'words')}` : 'Add to my words';
  }

  function vocabImportDone(view) {
    const c = (view && view.counts) || {};
    const bits = [];
    if (c.new) bits.push(`Added ${_plural(c.new, 'word', 'words')}`);
    if (c.updated) bits.push(`${bits.length ? 'changed' : 'Changed'} ${_plural(c.updated, 'word', 'words')}`);
    return bits.length ? `${bits.join(' and ')}.` : 'Nothing new to add.';
  }

  // The same for snippets.
  function snippetImportView(view) {
    const v = view || {};
    const c = v.counts || {};
    const parts = [];
    if (c.new) parts.push({ kind: 'new', text: _plural(c.new, 'new snippet', 'new snippets') });
    if (c.already) parts.push({ kind: 'already', text: `${formatCount(c.already)} already there` });
    if (c.skipped) parts.push({ kind: 'skipped', text: `${formatCount(c.skipped)} left out` });
    const canApply = (Number(c.new) || 0) > 0;
    let headline;
    if (!c.rows) headline = 'Waffler found no rows in that.';
    else if (canApply) headline = 'This is what will change. Nothing is saved until you add it.';
    else headline = 'There is nothing new in that.';
    return { headline, parts, canApply, button: canApply ? `Add ${_plural(c.new, 'snippet', 'snippets')}` : 'Add snippets',
             header: !!v.header };
  }

  function snippetImportDone(view) {
    const n = Number(view && view.counts && view.counts.new) || 0;
    return n ? `Added ${_plural(n, 'snippet', 'snippets')}.` : 'Nothing new to add.';
  }

  // The toast after Export on the Vocabulary page or the Snippets list.
  function listExportDone(result, what) {
    const where = /[\\/]Desktop[\\/]/.test(String((result && result.path) || ''))
      ? 'your Desktop' : 'your home folder';
    const n = Number(result && result.count) || 0;
    const names = what === 'snippets'
      ? (n === 1 ? '1 snippet' : `${formatCount(n)} snippets`)
      : (n === 1 ? '1 word' : `${formatCount(n)} words`);
    return n ? `Saved ${names} to ${where}.` : `Saved to ${where}.`;
  }

  // A file read in the page, ready for the bridge: its bytes as base64, so the
  // file's own encoding (UTF-16 from Excel, say) is kept and decoded by the app.
  function bytesToBase64(bytes) {
    const view = bytes instanceof Uint8Array ? bytes : new Uint8Array(bytes || []);
    let binary = '';
    const chunk = 0x8000;
    for (let i = 0; i < view.length; i += chunk) {
      binary += String.fromCharCode.apply(null, view.subarray(i, i + chunk));
    }
    return typeof btoa === 'function' ? btoa(binary) : Buffer.from(binary, 'binary').toString('base64');
  }

  // ── The Journal: Edit text, and the words it suggests (S10) ────────────
  // The words shown, copied and pasted again for a dictation: what the person
  // made of it in the Journal, else what was pasted (src/history_meta.py
  // final_text).
  function finalText(item) {
    if (!item) return '';
    if (item.kind !== 'transform' && item.kind !== 'command' && typeof item.edited_text === 'string' && item.edited_text.trim()) {
      return item.edited_text;
    }
    return item.styled || item.text || '';
  }

  function isEdited(item) {
    return !!item && item.kind !== 'transform' && item.kind !== 'command'
      && typeof item.edited_text === 'string' && !!item.edited_text.trim();
  }

  function _listed(items) {
    const list = items.map((t) => `"${t}"`);
    if (list.length <= 1) return list.join('');
    return `${list.slice(0, -1).join(', ')} and ${list[list.length - 1]}`;
  }

  // One suggestion under an entry: the question, and what speech to text wrote.
  function suggestionView(s) {
    const word = String((s && s.word) || '');
    const heard = Array.isArray(s && s.sounds_like) ? s.sounds_like.filter((x) => typeof x === 'string' && x) : [];
    return {
      word,
      sounds: heard,
      question: `Add "${word}" to your words?`,
      detail: heard.length ? `Speech to text wrote ${_listed(heard)}.` : 'Its capitals will be kept.',
      added: `Added "${word}".`,
    };
  }

  // One question on Settings, Words, "To review" (src/vocab_review.py): a
  // word to add, with what it would do, or a doubt about a listed word. The
  // tick is ``yes``; ``no`` is Dismiss (or Remove, for a doubt).
  function vocabReviewView(item) {
    const word = String((item && item.word) || '');
    const heard = String((item && item.heard) || '');
    if (item && item.kind === 'doubt') {
      const why = {
        everyday: 'They sound alike.',
        reverted: 'You changed it back twice.',
        kept: `Every "${heard}" becomes ${word}.`,
      }[item.why] || 'They sound alike.';
      return {
        question: `"${word}" may be changing "${heard}".`,
        detail: `${why} Keep, edit, or remove.`,
        yes: 'Keep', edit: 'Edit', no: 'Remove',
        yesLabel: `Keep ${word}`, editLabel: `Edit ${word}`,
        noLabel: item.why === 'kept' ? `Stop changing "${heard}" to ${word}` : `Remove ${word}`,
      };
    }
    let detail = 'Keeps the capitals as you wrote them.';
    if (heard) {
      detail = item && item.source === 'names'
        ? `A meeting wrote "${heard}". It would write "${word}".`
        : `Heard "${heard}", writes "${word}".`;
    }
    return {
      question: `Add "${word}"?`,
      detail,
      yes: 'Add', edit: 'Edit', no: 'Dismiss',
      yesLabel: `Add ${word} to your words`, editLabel: `Edit ${word} before adding`,
      noLabel: `Don't ask about ${word} again`,
    };
  }
  function vocabReviewMore(n) {
    return Number(n) > 0 ? `${Number(n)} more` : '';
  }
  // The small count beside Words in the navigation ("" for none).
  function vocabReviewCount(n) {
    const k = Number(n) || 0;
    if (k <= 0) return '';
    return k > 99 ? '99+' : String(k);
  }
  // Whether the list is shared with the person's other devices.
  function vocabShareLine(shared) {
    return shared ? 'Shared with your other devices.' : 'Only on this computer.';
  }

  // The toast after the Vocabulary page's "Suggest words from my edits" switch.
  function learnSaved(on) {
    return on ? 'Waffler will offer words from your edits.' : "Waffler won't offer words from your edits.";
  }

  // What Edit text says when it did not save.
  function editFailedMessage(reason, error) {
    if (typeof error === 'string' && error) return error;
    return {
      not_found: "That dictation isn't in your Journal any more.",
      empty: 'Type the text first. To remove a dictation, delete it instead.',
    }[reason] || "Couldn't save your change. Try again.";
  }

  // The message after a saved edit.
  function editSavedLine(state) {
    return { edited: 'Saved. Copy and Paste last use your text now.', cleared: 'Back to the words that were pasted.' }[state] || '';
  }

  // "11 words · 181 corrections in your Journal"
  function vocabSummary(words, total) {
    const w = Math.max(0, Number(words) || 0);
    const t = Math.max(0, Number(total) || 0);
    return {
      words: `${formatCount(w)} ${w === 1 ? 'word' : 'words'}`,
      corrections: t ? `${formatCount(t)}` : '',
      correctionsLabel: t ? `${t === 1 ? 'correction' : 'corrections'} in your Journal` : '',
    };
  }

  // Text cut at [[start, end], ...] (try_vocab's marks): [{text, mark}].
  function markSegments(text, marks) {
    const s = String(text || '');
    const out = [];
    let pos = 0;
    (Array.isArray(marks) ? marks : [])
      .filter((m) => Array.isArray(m) && m[0] >= 0 && m[1] > m[0] && m[1] <= s.length)
      .sort((a, b) => a[0] - b[0])
      .forEach(([a, b]) => {
        if (a < pos) return;
        if (a > pos) out.push({ text: s.slice(pos, a), mark: false });
        out.push({ text: s.slice(a, b), mark: true });
        pos = b;
      });
    if (pos < s.length || !out.length) out.push({ text: s.slice(pos), mark: false });
    return out;
  }

  // Where a search matched, inside the pieces of a text (markSegments): each piece is
  // cut at every occurrence of the query (any case, as plain text, the way
  // journal_data.matches compares), and keeps its own mark. [{text, mark, hit}].
  function searchMarks(segments, query) {
    const segs = (Array.isArray(segments) ? segments : []).filter((sg) => sg && typeof sg.text === 'string');
    const q = String(query || '').trim().toLowerCase();
    const out = [];
    segs.forEach((sg) => {
      const mark = !!sg.mark;
      const low = sg.text.toLowerCase();
      // A letter whose lower case is longer or shorter would shift the cut.
      if (!q || low.length !== sg.text.length) { out.push({ text: sg.text, mark, hit: false }); return; }
      let pos = 0;
      for (let at = low.indexOf(q); at >= 0; at = low.indexOf(q, pos)) {
        if (at > pos) out.push({ text: sg.text.slice(pos, at), mark, hit: false });
        out.push({ text: sg.text.slice(at, at + q.length), mark, hit: true });
        pos = at + q.length;
      }
      if (pos < sg.text.length || !sg.text.length) out.push({ text: sg.text.slice(pos), mark, hit: false });
    });
    return out;
  }

  // A long Journal entry is shown short: past COLLAPSE_OVER words, its first
  // COLLAPSE_SHOW or so, cut at the end of a sentence when one falls between
  // COLLAPSE_MIN and COLLAPSE_MAX words (else after a word), then "…" and
  // "Show all N words". `head` is the start of `text` exactly (Copy, Edit and
  // Redo always use the whole text; this is only what is drawn). When a
  // search matches in the part that would be hidden, the entry opens
  // expanded so every match is marked. A plain scan of the words, so a
  // 5,000-entry feed pays almost nothing for it.
  const COLLAPSE_OVER = 100;
  const COLLAPSE_SHOW = 60;
  const COLLAPSE_MIN = 40;
  const COLLAPSE_MAX = 80;
  const SENTENCE_END = /[.!?\u2026\u3002\uff01\uff1f\u061f\u06d4][\u0022\u0027\u201d\u2019)\]]*$/;

  function collapseView(text, query) {
    const s = String(text || '');
    const re = /\S+/g;
    const ends = [];                       // where each word ends, up to COLLAPSE_MAX
    let words = 0, sentenceAt = -1, m;
    while ((m = re.exec(s))) {
      words++;
      if (words <= COLLAPSE_MAX) {
        ends.push(m.index + m[0].length);
        if (words >= COLLAPSE_MIN && SENTENCE_END.test(m[0])
            && (sentenceAt < 0 || Math.abs(words - COLLAPSE_SHOW) < Math.abs(sentenceAt - COLLAPSE_SHOW))) {
          sentenceAt = words;
        }
      }
    }
    const noun = words === 1 ? 'word' : 'words';
    const view = { collapse: false, expanded: true, words, head: s, sentence: false,
      more: `Show all ${formatCount(words)} ${noun}`, less: 'Show less' };
    if (words <= COLLAPSE_OVER) return view;
    const cutWords = sentenceAt > 0 ? sentenceAt : COLLAPSE_SHOW;
    let head = s.slice(0, ends[cutWords - 1]);
    // Cut mid-sentence: a dangling comma or dash before the "…" reads badly.
    if (sentenceAt < 0) head = head.replace(/[\s,;:\u2013\u2014-]+$/, '');
    view.collapse = true;
    view.head = head;
    view.sentence = sentenceAt > 0;
    const q = String(query || '').trim().toLowerCase();
    let hidden = false;
    if (q) {
      const low = s.toLowerCase();
      if (low.length !== s.length) hidden = low.includes(q);
      else {
        // Any match that ends past the cut is (partly) hidden.
        for (let at = low.indexOf(q); at >= 0; at = low.indexOf(q, at + 1)) {
          if (at + q.length > head.length) { hidden = true; break; }
        }
      }
    }
    view.expanded = hidden;
    view.searchHit = hidden;
    return view;
  }

  // Beside the search box: how many entries are shown for the search. Only
  // a page at a time is loaded, so until the last page it is "50+ entries".
  function searchCount(query, count, done) {
    if (!String(query || '').trim()) return '';
    const n = Number(count) || 0;
    if (!n) return '';                       // the page itself says "No entries match"
    return `${formatCount(n)}${done ? '' : '+'} ${n === 1 && done ? 'entry' : 'entries'}`;
  }

  // Cmd+F on a Mac, Ctrl+F on Windows: go to the search of the open page.
  // (Ctrl+F on a Mac moves the cursor forward, so it is left alone.)
  function isFindKey(ev, isMac) {
    if (!ev || String(ev.key || '').toLowerCase() !== 'f' || ev.shiftKey || ev.altKey) return false;
    return isMac ? !!ev.metaKey && !ev.ctrlKey : !!ev.ctrlKey && !ev.metaKey;
  }

  // Enter in a dialog runs its main button, unless focus is on something
  // with an Enter of its own: another button (Later), a link, a text box
  // of several lines or a list. `tag` is the focused element's tagName.
  function enterRunsDefault(tag) {
    return !['BUTTON', 'A', 'TEXTAREA', 'SELECT'].includes(String(tag || '').toUpperCase());
  }

  // copy_item answers true or false (an older bridge answers nothing):
  // "Copied" is only said when the text reached the clipboard.
  function copyWorked(result) {
    if (result === false) return false;
    return !(result && typeof result === 'object' && result.ok === false);
  }

  // ── Journal (3.15, Atelier) ───────────────────────────────────────────
  // A day's heading: "Today  Monday 5 October", "Friday  2 October".
  function dayHeading(key, today) {
    const d = _localDate(key);
    if (!d) return { label: 'Earlier', date: '' };
    const now = today || new Date();
    const n = _daysBetween(d, now);
    const base = dayLabel(key, now);
    if (n === 0) return { label: 'Today', date: `${base.day} ${base.date}` };
    if (n === 1) return { label: 'Yesterday', date: `${base.day} ${base.date}` };
    return { label: base.day, date: base.date };
  }

  // This week, beside the Journal: the last seven days of get_stats'
  // daily_words, ending today, with each day's initial.
  function weekBars(dailyWords, dailyStart) {
    const list = Array.isArray(dailyWords) ? dailyWords : [];
    const start = _localDate(dailyStart);
    const last = list.slice(-7);
    while (last.length < 7) last.unshift(0);
    const max = Math.max(0, ...last.map((v) => Number(v) || 0));
    return last.map((v, i) => {
      const words = Math.max(0, Number(v) || 0);
      let initial = '';
      if (start && list.length) {
        const d = new Date(start);
        d.setDate(d.getDate() + list.length - 7 + i);
        initial = WEEKDAYS[d.getDay()].charAt(0);
      }
      return { words, height: max ? Math.max(4, Math.round((words / max) * 100)) : 4, initial, today: i === 6 };
    });
  }

  // "12 days in a row", and whether it is the longest yet.
  function streakView(streak, longest) {
    const n = Math.max(0, Number(streak) || 0);
    const best = Math.max(n, Number(longest) || 0);
    if (!n) return { title: '', sub: '' };
    const title = `${formatCount(n)} ${n === 1 ? 'day' : 'days'} in a row`;
    if (n >= 2 && n >= best) return { title, sub: 'Your longest yet' };
    if (best > n) return { title, sub: `Your longest: ${formatCount(best)} days` };
    return { title, sub: '' };
  }


  // ── The numbers beside the totals: week streak, this week against
  // last, minutes saved, words a minute, busiest hour, top apps and the
  // activity map. They are readings of get_stats (src/stats_insights.py,
  // worked out on this computer from the Journal); nothing here asks for
  // more. Every sentence is plain and calm: a quieter week is a fact, not a
  // fault, and an estimate says it is one.
  const TYPING_WPM = { min: 10, max: 200, def: 40 };     // stats_insights.TYPING_WPM_*
  const TYPING_SPEED_PROBLEM = 'Typing speed needs a whole number of words a minute, from 10 to 200.';
  const SMALL_WEEK = 50;          // under this many words, a percent jumps about: say the difference in words
  const HEAT_LEVELS = 5;

  function _n(v) {
    const n = Number(v);
    return Number.isFinite(n) ? n : 0;
  }
  function _count(v) {
    return Math.max(0, Math.round(_n(v)));
  }
  function _noun(n, one, many) {
    return `${formatCount(n)} ${Math.round(_n(n)) === 1 ? one : many}`;
  }
  function _upper(text) {
    return text ? text.charAt(0).toUpperCase() + text.slice(1) : '';
  }

  // "7 h 10 min", "45 min", "under a minute". Hours only from 100 h up.
  function formatMinutes(minutes) {
    const v = _n(minutes);
    if (v <= 0) return '0 min';
    if (v < 0.5) return 'under a minute';
    const total = Math.round(v);
    if (total < 60) return `${total} min`;
    const h = Math.floor(total / 60);
    const m = total % 60;
    if (h >= 100) return `${formatCount(h)} h`;
    return m ? `${h} h ${m} min` : `${h} h`;
  }

  // "about 7 h 10 min", but "under a minute" and "0 min" stand as they are.
  function _about(minutes) {
    const text = formatMinutes(minutes);
    return text === '0 min' || text.indexOf('under') === 0 ? text : `about ${text}`;
  }

  // The hour 14 as "2 pm", 0 as "midnight", 12 as "noon".
  function clockHour(h) {
    const x = ((Math.round(_n(h)) % 24) + 24) % 24;
    if (x === 0) return 'midnight';
    if (x === 12) return 'noon';
    return x < 12 ? `${x} am` : `${x - 12} pm`;
  }
  function hourRange(h) {
    return `${clockHour(h)} to ${clockHour(_n(h) + 1)}`;
  }

  // Typing speed (Settings, Usage): the box holds text, the setting is a
  // whole number from 10 to 200. The app checks it again.
  function typingSpeedCheck(raw) {
    const text = String(raw === null || raw === undefined ? '' : raw).trim();
    if (!/^\d{1,4}$/.test(text)) return { ok: false, value: null, message: TYPING_SPEED_PROBLEM };
    const value = parseInt(text, 10);
    if (value < TYPING_WPM.min || value > TYPING_WPM.max) return { ok: false, value: null, message: TYPING_SPEED_PROBLEM };
    return { ok: true, value, message: '' };
  }
  function typingSpeedSaved(value) {
    return `Typing speed set to ${formatCount(value)} words a minute. Minutes saved is updated.`;
  }

  // This week against last. The comparison is this week so far with the same
  // days of last week (a Monday is not "down 90%" for being one day long);
  // on Sunday those are the whole week. ``phrase`` is the comparison alone
  // ("up 12% on last week"), ``line`` the sentence for Settings, ``rail`` the
  // line under the Journal's bars (empty when there is nothing to compare).
  function weekView(stats) {
    stats = stats || {};
    const thisWords = _count(stats.words_this_week);
    const lastWords = _count(stats.words_last_week);
    const base = _count(stats.words_last_week_same_days);
    const partial = stats.weekday === undefined || stats.weekday === null ? false : _n(stats.weekday) < 6;
    const ref = partial ? 'the same days last week' : 'last week';
    const pct = stats.week_change_pct;
    let phrase = '';
    if (thisWords > 0 && base > 0 && pct !== null && pct !== undefined && Number.isFinite(Number(pct))) {
      const change = Math.round(Number(pct));
      if (Math.abs(change) < 3) phrase = `about the same as ${ref}`;
      else if (base < SMALL_WEEK) {
        const diff = thisWords - base;
        phrase = diff > 0 ? `${formatCount(diff)} more than ${ref}` : `${formatCount(-diff)} fewer than ${ref}`;
      } else if (change >= 300) phrase = `well up on ${ref}`;
      else if (change > 0) phrase = `up ${formatCount(change)}% on ${ref}`;
      else phrase = `down ${formatCount(-change)}% on ${ref}`;
    }
    let line = '';
    if (phrase) line = `${_upper(phrase)}.`;
    else if (thisWords === 0 && lastWords > 0) line = `A fresh week. Last week you dictated ${_noun(lastWords, 'word', 'words')}.`;
    else if (thisWords > 0 && lastWords === 0) line = 'Once there is a week behind you, this shows how the two compare.';
    return {
      words: formatCount(thisWords),
      wordsLabel: thisWords === 1 ? 'word' : 'words',
      phrase,
      line,
      last: lastWords > 0 ? `Last week in full: ${_noun(lastWords, 'word', 'words')}.` : '',
      rail: phrase ? `This week: ${_noun(thisWords, 'word', 'words')}, ${phrase}.` : '',
    };
  }

  // Weeks in a row with a dictation. Last week anchors it until this week
  // has one, so the sentence says what keeps it going.
  function weekStreakView(stats) {
    stats = stats || {};
    const n = _count(stats.week_streak);
    if (!n) return { value: '0 weeks', sub: 'Dictate on any day this week to start one.' };
    const thisWeek = _count(stats.week_count) > 0;
    return {
      value: _noun(n, 'week', 'weeks'),
      sub: thisWeek ? 'in a row, counting this week.' : 'in a row. Dictate this week to keep it going.',
    };
  }

  // Words a minute of speech. Nothing until enough dictations have a
  // measured length (the app says how many it has used).
  function wpmView(stats) {
    stats = stats || {};
    const wpm = stats.wpm;
    if (wpm === null || wpm === undefined || !(_n(wpm) > 0)) {
      return { known: false, value: 'Not yet', sub: 'A few more dictations and your speed shows up here.' };
    }
    const value = Math.round(_n(wpm));
    const samples = _count(stats.wpm_samples);
    const typing = _count((stats.minutes_saved_basis || {}).typing_wpm) || TYPING_WPM.def;
    const ratio = Math.round((value / typing) * 10) / 10;
    let sub = `words a minute, from your last ${_noun(samples, 'dictation', 'dictations')}.`;
    if (ratio >= 1.2) sub += ` About ${String(ratio).replace(/\.0$/, '')} times as fast as typing at ${typing}.`;
    return { known: true, value: formatCount(value), sub };
  }

  // Minutes saved, and the working behind it for "How this is estimated".
  function minutesSavedView(stats) {
    stats = stats || {};
    const b = stats.minutes_saved_basis || {};
    const words = _count(b.words);
    const typing = _count(b.typing_wpm) || TYPING_WPM.def;
    const saved = _n(stats.minutes_saved);
    const timed = _count(b.timed);
    const guessed = _count(b.estimated);
    let spoken = 'the length of each recording';
    if (timed === 0 && guessed > 0) spoken = '150 words a minute, because these dictations did not note how long they took';
    else if (timed > 0 && guessed > 0) spoken = 'the length of each recording where it was kept, and 150 words a minute otherwise';
    const how = [
      `Typing ${_noun(words, 'word', 'words')} at ${typing} words a minute would take ${_about(b.typing_minutes)}.`,
      `Saying them took ${_about(b.speaking_minutes)}, counted from ${spoken}.`,
      'The difference is the time saved, and it is never below zero. It is an estimate, not a measurement: it leaves out the moment Waffler takes to answer and the time you would spend fixing typing mistakes. Set the typing speed below to match yours.',
    ];
    let sub = `an estimate, if you typed at ${typing} words a minute`;
    if (!words) sub = 'Dictate a little and an estimate of the time saved shows up here.';
    else if (saved <= 0) sub = `At ${typing} words a minute, typing these words would have taken no longer than saying them.`;
    return { value: formatMinutes(saved), sub, how, words, typing };
  }

  // The busiest hour, with the 24 hours as bars.
  function peakHourView(stats) {
    stats = stats || {};
    const counts = Array.isArray(stats.hour_counts) && stats.hour_counts.length === 24
      ? stats.hour_counts.map(_count) : new Array(24).fill(0);
    const total = counts.reduce((a, b) => a + b, 0);
    const max = Math.max(0, ...counts);
    const need = _count(stats.peak_hour_needs) || 20;
    const peak = stats.peak_hour === null || stats.peak_hour === undefined ? null : Math.round(_n(stats.peak_hour));
    const bars = counts.map((c, h) => ({
      hour: h,
      count: c,
      height: c ? Math.max(6, Math.round((c / max) * 100)) : 0,
      peak: peak === h,
      label: `${hourRange(h)}: ${_noun(c, 'dictation', 'dictations')}`,
    }));
    if (peak === null || peak < 0 || peak > 23) {
      return {
        known: false, bars, total, range: '', title: '', sub: '',
        teach: total === 0
          ? `Your busiest hour shows up here after about ${need} dictations.`
          : 'A few more dictations and your busiest hour shows up here.',
      };
    }
    return {
      known: true, bars, total, teach: '',
      range: hourRange(peak),
      title: `Your busiest hour is ${hourRange(peak)}`,
      sub: `${formatCount(counts[peak])} of ${_noun(total, 'dictation', 'dictations')}, by the clock on this computer.`,
    };
  }

  // The apps dictated into most, as ranked bars, and how many dictations
  // never said which app (older ones, or where it could not be told).
  function topAppsView(stats) {
    stats = stats || {};
    const list = (Array.isArray(stats.top_apps) ? stats.top_apps : [])
      .filter((a) => a && typeof a.name === 'string' && a.name && _count(a.count) > 0);
    const top = Math.max(0, ...list.map((a) => _count(a.count)));
    const rows = list.map((a, i) => ({
      name: a.name,
      count: _count(a.count),
      countText: formatCount(a.count),
      pct: Math.max(4, Math.round((_count(a.count) / top) * 100)),
      top: i === 0,
    }));
    const recorded = _count(stats.apps_recorded);
    const missing = _count(stats.apps_not_recorded);
    const total = _count(stats.apps_total);
    return {
      rows,
      empty: recorded === 0,
      teach: 'Waffler notes which app you dictate into, on this computer only. A few dictations and your top apps show up here.',
      more: total > rows.length ? `${_noun(total - rows.length, 'more app', 'more apps')} not shown.` : '',
      missing: missing > 0
        ? { label: 'Not recorded', countText: formatCount(missing), note: 'Earlier dictations, and ones where Waffler could not tell, did not note the app.' }
        : null,
    };
  }

  // The activity map. Five steps, 0 for a day with no words; the others
  // scale with the square root of the day's words against the busiest day,
  // so one huge day does not turn every other day pale.
  function heatLevel(words, max) {
    const w = _n(words);
    const m = _n(max);
    if (!(w > 0) || !(m > 0)) return 0;
    const r = Math.sqrt(Math.min(1, w / m));
    return r > 0.75 ? 4 : (r > 0.5 ? 3 : (r > 0.25 ? 2 : 1));
  }

  // Cells in the order the grid draws them: a column a week, Monday first.
  // Dates are counted on the calendar (UTC midnights), never in 24-hour
  // steps, so a clock change cannot move a day.
  function heatmapView(hm, todayIso) {
    const weeks = hm && Array.isArray(hm.days) ? hm.days : [];
    const max = hm ? _n(hm.max) : 0;
    const thisYear = (_isoDay(todayIso) || new Date()).getUTCFullYear();
    const cells = [];
    weeks.forEach((wk, w) => {
      for (let dow = 0; dow < 7; dow++) {
        const raw = Array.isArray(wk) ? wk[dow] : null;
        const future = raw === null || raw === undefined;
        const words = future ? 0 : _count(raw);
        const d = _isoDay(hm.start, w * 7 + dow);
        const year = d && d.getUTCFullYear() !== thisYear ? ` ${d.getUTCFullYear()}` : '';
        const name = d ? `${DAYS_SHORT[d.getUTCDay()]} ${d.getUTCDate()} ${MONTHS_SHORT[d.getUTCMonth()]}${year}` : '';
        cells.push({
          i: w * 7 + dow, week: w, dow, future, words,
          iso: d ? d.toISOString().slice(0, 10) : '',
          level: future ? -1 : heatLevel(words, max),
          label: future ? '' : `${name}: ${words ? _noun(words, 'word', 'words') : 'no words'}`,
          name,
        });
      }
    });
    const real = cells.filter((c) => !c.future);
    const today = real.length ? real[real.length - 1] : null;
    if (today && today.iso === String(todayIso || '')) today.label = `Today, ${today.label}`;
    let busiest = null;
    real.forEach((c) => { if (c.words > 0 && (!busiest || c.words >= busiest.words)) busiest = c; });
    const active = real.filter((c) => c.words > 0).length;
    const months = [];
    for (let w = 0; w < weeks.length; w++) {
      const monday = _isoDay(hm.start, w * 7);
      if (monday && (w === 0 || monday.getUTCDate() <= 7)) months.push({ col: w, label: MONTHS_SHORT[monday.getUTCMonth()] });
    }
    return {
      weeks: weeks.length,
      cells,
      last: real.length ? real[real.length - 1].i : -1,
      months: months.filter((m, k) => k === months.length - 1 || months[k + 1].col - m.col >= 3),
      active,
      busiest: busiest ? { name: busiest.name, words: busiest.words } : null,
      summary: active === 0
        ? `No dictations in the last ${weeks.length} weeks yet. Each day you dictate fills in a square here.`
        : `${_noun(active, 'day', 'days')} with a dictation in the last ${weeks.length} weeks. Busiest: ${busiest.name}, ${_noun(busiest.words, 'word', 'words')}.`,
    };
  }

  // Arrow keys on the map: left and right are a week, up and down a day
  // within the week, Home the first day and End today. Returns the cell to
  // move to (the same one when there is nowhere to go), or null for any
  // other key.
  function heatMove(i, key, last) {
    const at = Math.max(0, Math.round(_n(i)));
    const end = Math.max(0, Math.round(_n(last)));
    let to;
    switch (key) {
      case 'ArrowRight': to = at + 7; break;
      case 'ArrowLeft': to = at - 7; break;
      case 'ArrowDown': to = at % 7 === 6 ? at : at + 1; break;
      case 'ArrowUp': to = at % 7 === 0 ? at : at - 1; break;
      case 'Home': to = 0; break;
      case 'End': to = end; break;
      default: return null;
    }
    return to < 0 || to > end ? at : to;
  }

  // ── Account (Settings, Account; account.js) ──────────────────────────
  // Which face the section shows: accounts not here yet ('off'), the
  // sign-in fields ('out'), or the account ('in').
  function accountView(status) {
    if (!status || !status.ok || !status.available) return 'off';
    return status.signed_in ? 'in' : 'out';
  }

  // How long a code is: what the service said when the code was asked for
  // (Api.account_start().digits: 8), or 6 from an older service that does
  // not say. Every line, field and check below follows this number.
  const ACCOUNT_DIGITS_OLD = 6;
  function accountDigits(n) {
    return Number.isInteger(n) && n >= 4 && n <= 12 ? n : ACCOUNT_DIGITS_OLD;
  }

  // A code as typed or pasted: its digits. A whole email can be pasted
  // ("... code is: 48291357. It works for 10 minutes"), so a run of exactly
  // that many digits (a space or a hyphen may split it in the middle) is
  // taken first.
  function accountCode(text, digits) {
    const n = accountDigits(digits), half = Math.ceil(n / 2);
    const t = String(text == null ? '' : text);
    const run = new RegExp('(?:^|\\D)(\\d{' + half + '})[ -]?(\\d{' + (n - half) + '})(?!\\d)').exec(t);
    if (run) return run[1] + run[2];
    return t.replace(/\D/g, '').slice(0, n);
  }
  function accountCodeReady(code, digits) {
    return new RegExp('^\\d{' + accountDigits(digits) + '}$').test(String(code == null ? '' : code));
  }
  // The field's label, its example, and what is said when the code typed is
  // not one. `digits` unknown (no code asked for yet): no number is named.
  function accountCodeLabel(digits) {
    return digits == null ? 'Enter the code' : 'Enter the ' + accountDigits(digits) + '-digit code';
  }
  function accountCodeExample(digits) {
    return digits == null ? '' : '123456789012'.slice(0, accountDigits(digits));
  }
  function accountBadCode(digits) {
    return 'Enter the ' + accountDigits(digits) + '-digit code from the email.';
  }

  // "a minute ago". '' for no time, or one that cannot be read.
  function accountAgo(iso, now) {
    const t = Date.parse(iso);
    if (!iso || isNaN(t)) return '';
    const s = Math.max(0, ((now == null ? Date.now() : now) - t) / 1000);
    if (s < 45) return 'just now';
    if (s < 90) return 'a minute ago';
    if (s < 3570) return Math.round(s / 60) + ' minutes ago';
    if (s < 5400) return 'an hour ago';
    if (s < 86400) return Math.round(s / 3600) + ' hours ago';
    if (s < 172800) return 'yesterday';
    return Math.round(s / 86400) + ' days ago';
  }

  // ══ Waffler Plus ═════════════════════════════════════════════════════════
  // `acct` is Api.account_status(). Plus is given to an account by hand, or
  // bought when the service says it is on sale (`acct.billing`, below: the
  // service's own switch). An account that does not have it (free, signed
  // out, or on a service from before Plus) sees nothing of it anywhere,
  // unless the service is selling it: then, and only then, Settings, Account
  // has one row that offers it (accountBillingView).
  function accountHasPlus(acct) {
    return accountView(acct) === 'in' && acct.plan === 'plus';
  }

  // Settings, Account: one quiet line, or '' (no line at all). A Plus the
  // service says renews by itself says when; any other says when it ends
  // (a subscription that was cancelled, or Plus given with an end).
  const PLAN_MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
  function _planEnd(acct) {
    const end = acct && acct.plus_until ? new Date(acct.plus_until) : null;
    return end && !isNaN(end.getTime()) ? end : null;
  }
  function _planDate(end, now) {      // "31 Jan"; the year too when it is nearly a year or more away
    const far = end.getTime() - (now == null ? Date.now() : now) > 330 * 86400000;
    return `${end.getDate()} ${PLAN_MONTHS[end.getMonth()]}${far ? ' ' + end.getFullYear() : ''}`;
  }
  function accountPlanLine(acct, now) {
    if (!accountHasPlus(acct)) return '';
    const end = _planEnd(acct);
    if (!end) return 'Waffler Plus';
    const renews = !!acct.billing && acct.billing.renews === true;
    return `Waffler Plus${renews ? ', renews' : ' until'} ${_planDate(end, now)}`;
  }

  // Settings, Account, under that line: this month's use, as lines (maybe
  // none). `acct.plus_usage` is {seconds, minutes_limit, chars, chars_limit},
  // each a number or null (src/account.py). Nothing is shown that was not
  // sent: no limit, no line.
  // Pay as you go (`acct.billing.payg`: {so_far, billed_on}): what this month
  // comes to so far, in the service's own words, first of the lines; '' for any
  // other plan.
  function _paygLine(acct, now) {
    const p = acct.billing && acct.billing.payg;
    if (!p || typeof p.so_far !== 'string' || !p.so_far) return '';
    const on = p.billed_on ? new Date(p.billed_on) : null;
    return `${p.so_far} so far this month${on && !isNaN(on.getTime()) ? `, billed on ${_planDate(on, now)}` : ''}.`;
  }
  const PLUS_USED_UP = 'This month\u2019s Waffler Plus is used up.';
  function accountUsageLines(acct, now) {
    const u = accountHasPlus(acct) && acct.plus_usage;
    if (!u || typeof u !== 'object') return [];
    const num = (v) => (typeof v === 'number' && isFinite(v) && v >= 0 ? v : null);
    const secs = num(u.seconds), mins = num(u.minutes_limit), chars = num(u.chars), cap = num(u.chars_limit);
    const hasTime = secs !== null && mins !== null && mins > 0;
    const hasWriting = chars !== null && cap !== null && cap > 0;
    if ((hasTime && secs >= mins * 60) || (hasWriting && chars >= cap)) return [PLUS_USED_UP];
    const lines = [];
    const bill = _paygLine(acct, now);
    if (bill) lines.push(bill);
    if (hasTime) {
      const of = Math.max(1, Math.round(mins / 60)), hours = Math.floor(secs / 3600);
      lines.push(hours < 1 ? `Under 1 of ${of} hours used this month.` : `${hours} of ${of} hours used this month.`);
    }
    if (hasWriting && chars >= cap * 0.8) lines.push('Writing is nearly used up.');
    return lines;
  }

  // Settings, Account: does the account have Plus while dictation on this
  // computer runs another way (bought on one computer, signed in on the next)?
  // Only when the app says so outright, and there is some of this month left.
  function plusUnused(acct, now) {
    return accountHasPlus(acct) && acct.plus_chosen === false && acct.plus_state !== 'ended'
      && acct.plus_state !== 'signed_out' && !accountUsageLines(acct, now).includes(PLUS_USED_UP);
  }

  // Keys and providers: the third way (howitruns.js), or null when this
  // account has no such card. `state` is the one line under it.
  const PLUS_STATES = { offline: 'Can\u2019t reach the service', signed_out: 'Signed out', ended: 'Plan ended' };
  function plusCardView(acct) {
    if (!accountHasPlus(acct)) return null;
    return { label: 'Waffler Plus', helper: 'No key. No download.',
      state: PLUS_STATES[acct.plus_state] || 'Ready', chosen: acct.plus_chosen === true };
  }

  // Settings, Account: the one row that buys Waffler Plus, or manages the
  // subscription (account.js drawBilling). `acct.billing` is what the service
  // last said (src/account.py billing_of): {selling, plans: [{id, label}],
  // manage, renews, sources}. From an older service it is missing, and a
  // missing or odd one means "not selling, nothing to manage": no row, the
  // page as it was. What a plan costs is only ever the service's own label
  // ("£2.99 a month"): no price is written in this page.
  //   null: no row. Else {kind: 'buy' | 'manage', title, text, buttons:
  //   [{id, label, aria}]}. `waiting` is 'checkout' or 'portal' while the
  //   browser is open on the payment provider's page, and changes what the
  //   row says; the button for that stays, to open the page again.
  const BILLING_TEXT = {
    // Plus bought here does not unlock the iPhone app (Apple's guideline 3.1.3(b)), so the
    // offer says so before anyone pays. Change both when the iPhone app sells it too.
    buy: 'No setup. Speech and AI on Waffler’s service, up to 10 hours a month. For Mac and Windows, not iPhone.',
    buyEither: 'No setup. Speech and AI on Waffler’s service. For Mac and Windows, not iPhone. Two ways to pay:',
    buyWaiting: 'Finish in your browser. Waffler Plus shows here once it’s paid.',
    manage: 'Update your card or cancel, in your browser.',
    manageWaiting: 'Opened in your browser. Changes show here when you come back.',
    cancelled: 'Cancelled. Waffler Plus will not renew.',
    paymentDue: 'Your last payment didn’t go through. Update your card, in your browser.',
  };
  // With pay as you go on sale too, each way to pay says what it means over its
  // own buttons. The service's `note` for pay as you go goes first (it can give
  // an example in money); this is what is said without one, with no price in it.
  const BILLING_WAYS = {
    set: { title: 'Monthly or yearly', text: 'One price, for up to 10 hours of speech a month.' },
    payg: { title: 'Pay as you go', text: 'No monthly charge. You pay for the time you dictate or record, on one bill a month. Use nothing, pay nothing.' },
  };
  const BILLING_MANAGE = 'Manage subscription';
  const BILLING_UPDATE_CARD = 'Update card';
  // Under the buttons that buy it: what choosing one agrees to. The payment
  // page cannot carry these words, so they are said here, before it opens.
  const BILLING_TERMS = { page: 'https://wafflerai.com/terms/', before: 'By choosing a plan you agree to the ',
    link: 'terms', after: ' and ask for Waffler Plus to start straight away.' };
  const BILLING_PLANS_MAX = 4;                      // src/account.py BILLING_PLANS_MAX
  const BILLING_ID = /^[a-z0-9][a-z0-9_-]{0,31}$/;
  const BILLING_LABEL_MAX = 40;                     // src/account.py BILLING_LABEL_MAX
  const BILLING_NOTE_MAX = 200;                     // src/account.py BILLING_NOTE_MAX
  function _billingPlans(b) {
    const seen = new Set(), out = [];
    (Array.isArray(b.plans) ? b.plans : []).forEach((p) => {
      const label = p && typeof p.label === 'string' ? p.label.trim() : '';
      if (!p || typeof p.id !== 'string' || !BILLING_ID.test(p.id) || seen.has(p.id)
          || !label || label.length > BILLING_LABEL_MAX) return;
      seen.add(p.id);
      const note = typeof p.note === 'string' ? p.note.trim() : '';
      out.push({ id: p.id, label, note: note.length <= BILLING_NOTE_MAX ? note : '' });
    });
    return out.slice(0, BILLING_PLANS_MAX);
  }
  function accountBillingView(acct, waiting, now) {
    if (accountView(acct) !== 'in') return null;
    const b = acct.billing && typeof acct.billing === 'object' ? acct.billing : {};
    // A subscription can always be managed (and so cancelled), whether or not
    // Plus is on sale: that is the service's `manage`, never `selling`.
    if (b.manage === true) {
      let text = BILLING_TEXT.manage;
      if (accountHasPlus(acct) && b.renews === false) {
        const end = _planEnd(acct);
        text = end ? `Cancelled. Waffler Plus ends on ${_planDate(end, now)}.` : BILLING_TEXT.cancelled;
      }
      // A card that was declined: said before anything else, and never as "Cancelled".
      const due = b.payment_due === true, button = due ? BILLING_UPDATE_CARD : BILLING_MANAGE;
      if (due) text = BILLING_TEXT.paymentDue;
      if (waiting === 'portal') text = BILLING_TEXT.manageWaiting;
      return { kind: 'manage', title: PLUS_NAME, text,
               buttons: [{ id: 'manage', label: button, aria: button }] };
    }
    const plans = _billingPlans(b);
    if (accountHasPlus(acct) || b.selling !== true || !plans.length) return null;
    const payg = plans.find((p) => p.id === 'payg'), set = plans.filter((p) => p !== payg);
    const both = !!payg && set.length > 0;
    const view = { kind: 'buy', title: PLUS_NAME,
             text: waiting === 'checkout' ? BILLING_TEXT.buyWaiting : both ? BILLING_TEXT.buyEither : BILLING_TEXT.buy,
             buttons: plans.map((p) => ({ id: p.id, label: p.label, aria: `Get ${PLUS_NAME}, ${p.label}` })) };
    // `ways`: the buttons (by id) in the two ways to pay, each with what it means.
    if (both) view.ways = [{ ...BILLING_WAYS.set, ids: set.map((p) => p.id) },
      { title: BILLING_WAYS.payg.title, text: payg.note || BILLING_WAYS.payg.text, ids: ['payg'] }];
    return view;
  }

  // While the browser is open on a payment page the window looks again at the
  // account when it gets the focus back, and every ACCOUNT_PAY_POLL_MS for
  // ACCOUNT_PAY_WAIT_MS, if Settings, Account is open.
  const ACCOUNT_PAY_POLL_MS = 15000;
  const ACCOUNT_PAY_WAIT_MS = 10 * 60 * 1000;
  function accountPayWaiting(since, now) {
    const at = Number(since);
    if (!isFinite(at) || at <= 0) return false;
    return (now == null ? Date.now() : now) - at < ACCOUNT_PAY_WAIT_MS;
  }

  // ══ Where what you say goes: the words that say so ═══════════════════════
  // The privacy sentences name where audio and text go, and that is not the
  // same on every way Waffler runs: on this computer (nothing leaves), on
  // your own key (straight to your provider), or Waffler Plus (to the Waffler
  // service, which keeps none of it). `st` is what the page already has:
  // { acct: Api.account_status(), settings: Api.get_settings(),
  //   llm: Api.local_llm_status() }. Each job reads its own way, as the app
  // does: dictation (speech and its tidying) is Plus when Plus is chosen,
  // else on this computer when that is chosen, else the key; Transforms and
  // Command mode send their text to Plus when it is chosen, else to the key
  // (never to the model on this computer). With nothing known the wording is
  // the own-key one, which is also what index.html says before the script runs.
  const PRIVACY_VOCAB_WORDS = 200;      // src/account.py DICTATE_WORDS
  function privacyWay(st) {
    const s = st || {}, set = s.settings || {}, acct = s.acct;
    const hasKey = !!(set.groq_key_set || set.api_key_set || set.cerebras_key_set);
    const plus = accountHasPlus(acct) && acct.plus_chosen === true
      && acct.plus_state !== 'signed_out' && acct.plus_state !== 'ended';
    const llm = _llmKnown(s.llm);
    const tidyHere = !plus && !!llm && llm.available === true && llm.state === 'ready'
      && (!hasKey || set.writing_mode === 'local');
    return { plus, hasKey,
      speechHere: !plus && set.transcription_mode === 'local',
      tidyHere,
      tidyOff: set.cleanup === 'off' };
  }

  const PRIVACY_BASE = 'Everything stays on this computer, except what you say while you hold the keys, and the half-second before.';
  const PRIVACY_KEY = `${PRIVACY_BASE} That goes straight to the providers you set up, on your own key.`;
  const PRIVACY_KEPT_NONE = `${PLUS_NAME}, which keeps none of it`;
  const COMMAND_TAIL = ' A question opens your browser with only your spoken question. The recording is not kept. What you said and the text before and after are kept in your Journal, and Delete all my data clears them with the rest.';

  // job: 'dictation' (the line on how dictation travels), 'transforms',
  // 'selected', 'cursor', 'command' (the lines in Privacy and data),
  // 'transformsHow', 'commandHow' (Settings, Transforms and Command mode),
  // 'about' (About, How it works).
  function privacyText(job, st, isMac) {
    const w = privacyWay(st);
    const mac = isMac !== false;
    const p = platformText(mac, w.plus);
    switch (job) {
      case 'dictation': {
        if (w.plus) return `${PRIVACY_BASE} That goes to ${PRIVACY_KEPT_NONE}. Up to ${PRIVACY_VOCAB_WORDS} words of your Vocabulary go along as a spelling hint.`;
        if (w.speechHere && (w.tidyHere || w.tidyOff || !w.hasKey)) return 'Everything stays on this computer. Nothing you say leaves this computer.';
        if (w.speechHere) return 'Everything stays on this computer, except the text of what you say while you hold the keys. Your voice is turned into text here, and the text goes straight to the providers you set up, on your own key.';
        return PRIVACY_KEY;
      }
      case 'transforms': return p.privacyTransforms;
      case 'selected': return p.privacySelected;
      case 'transformsHow': return p.transformsDesc;
      case 'cursor':
        return `Only while you hold your Command shortcut with nothing selected: Waffler reads up to 500 characters before your cursor, to give your command some context, and sends them to ${w.plus ? PRIVACY_KEPT_NONE : 'your provider on your own key'}. It never reads a password field.`;
      case 'command': {
        const what = 'Only while you hold your Command shortcut, Waffler records what you say';
        const near = 'the text you selected (or up to 500 characters before your cursor)';
        if (w.plus) return `${what} and sends it, with ${near}, to ${PRIVACY_KEPT_NONE}.${COMMAND_TAIL}`;
        const turned = w.speechHere ? 'turns it into text on this computer' : 'turns it into text with your speech provider';
        return `${what}, ${turned}, and sends that with ${near} to your provider on your own key.${COMMAND_TAIL}`;
      }
      case 'commandHow': {
        const near = 'the text you selected (or, with nothing selected, up to 500 characters before your cursor)';
        const tail = ' Nothing is recorded, read or sent at any other time.';
        if (w.plus) return `It is off until you turn it on. When you give a command, your recording and ${near} are sent to ${PLUS_NAME}, which keeps none of it.${tail}`;
        const turned = w.speechHere ? 'turned into text on this computer' : 'turned into text by your speech provider';
        return `It is off until you turn it on. When you give a command, your recording is ${turned}, and what you said, with ${near}, is sent to the provider you chose in Keys and providers.${tail}`;
      }
      case 'about':
        if (w.plus) return `With ${PLUS_NAME}, your voice goes from this computer to the Waffler service, which passes it to its speech and writing provider and sends tidy text back. It keeps none of it.`;
        if (w.speechHere && w.tidyHere) return 'No account needed, no subscription and no Waffler server: your voice is turned into text and tidied on this computer.';
        if (w.speechHere && (w.tidyOff || !w.hasKey)) return 'No account needed, no subscription and no Waffler server: your voice is turned into text on this computer.';
        if (w.speechHere) return 'No account needed, no subscription and no Waffler server: your voice is turned into text on this computer, and the text goes to the provider you set up, on your own key, and comes back tidy.';
        return 'No account needed, no subscription and no Waffler server: your voice goes from this computer to the provider you set up, on your own key, and comes back as tidy text.';
      default: return '';
    }
  }

  // The line under "Meetings": Api.account_status().sync.
  function accountSyncLine(sync, now) {
    const s = sync || {};
    const ago = accountAgo(s.last_synced_at, now);
    if (s.syncing) return 'Syncing now.';
    if (s.error) return 'Not syncing. ' + s.error + (ago ? ' Last synced ' + ago + '.' : '');
    return ago ? 'Synced ' + ago + '.' : 'Not synced yet.';
  }

  // A device's second line: when it was last used. This computer carries a
  // "This computer" mark beside its name (account.js), and is in use now:
  // the service's own time for it is only accurate to the hour.
  function accountDeviceLine(device, now) {
    const d = device || {};
    if (d.current) return 'In use now';
    const ago = accountAgo(d.last_used_at, now);
    return ago ? 'Last used ' + ago : 'Signed in';
  }

  // Under the code field, once a code was asked for. It does not say an
  // email was sent: where the owner keeps a list of who may sign up, an
  // address that is not on it is answered the same and sent nothing.
  function accountCodeLine(email, digits) {
    const n = accountDigits(digits);
    return 'Check ' + (email || 'your email') + ' for ' + (n === 8 || n === 11 ? 'an ' : 'a ') + n
      + '-digit code. It works for 10 minutes.';
  }

  // "Send it again" can be pressed 30 seconds after a code was asked for.
  // `sentAt` is when (ms); 0 for never.
  const ACCOUNT_RESEND_S = 30;
  function accountResendView(sentAt, now) {
    const at = Number(sentAt) || 0;
    if (!at) return { ready: true, text: 'Send it again' };
    const since = Math.max(0, ((now == null ? Date.now() : now) - at) / 1000);
    const left = Math.ceil(ACCOUNT_RESEND_S - since);
    if (left <= 0) return { ready: true, text: 'Send it again' };
    return { ready: false, text: 'Send it again in ' + left + (left === 1 ? ' second' : ' seconds') };
  }

  // The one line after the code worked: which of the two happened.
  // `newAccount` is Api.account_verify().new_account: true, false, or null
  // when the service did not say.
  function accountSignedInLine(newAccount) {
    if (newAccount === true) return 'Your account is ready.';
    if (newAccount === false) return 'You’re signed in.';
    return 'You’re in.';
  }

  // The last, optional screen of first-run setup: only where an account can
  // be made and this computer is not already signed in.
  function accountSetupOffered(status) { return accountView(status) === 'out'; }

  // Home's one card offering an account: signed out, with at least one
  // meeting to keep in step, and not put away (account_offer_dismiss).
  function accountOfferView(status, meetings) {
    return accountView(status) === 'out' && !status.offer_dismissed && Number(meetings) >= 1;
  }

  // Delete my account, after "Email me a code to confirm"
  // (Api.account_delete_start): the service emailed a code ('code'), or it
  // is an older one with no such step and the word DELETE is typed instead
  // ('word'). A refusal leaves the question as it was ('ask').
  function accountDeleteStep(answer) {
    if (!answer || !answer.ok) return 'ask';
    return answer.code === true ? 'code' : 'word';
  }

  // The destructive button wakes when the code is all there, or (an older
  // service) when the word has been typed.
  function accountDeleteReady(typed, step, digits) {
    if (step === 'code') return accountCodeReady(typed, digits);
    return String(typed == null ? '' : typed).trim().toUpperCase() === 'DELETE';
  }

  // The question asked once before a device is removed ('remove'), the
  // Claude link is replaced ('new') or taken away ('off').
  function accountConfirm(kind, name) {
    if (kind === 'remove') {
      return { title: 'Remove ' + (name || 'this device') + '?',
               desc: 'It is signed out at once. Meetings already on it stay there.',
               yes: 'Remove', no: 'Keep it' };
    }
    if (kind === 'new') {
      return { title: 'Make a new link?',
               desc: 'The old link stops working at once. Paste the new one into each AI app that used it to carry on.',
               yes: 'Make a new link', no: 'Keep this link' };
    }
    if (kind === 'off') {
      return { title: 'Turn off the link?',
               desc: 'No AI app can read your meetings through it any more. You can make a new link any time.',
               yes: 'Turn off', no: 'Keep it on' };
    }
    return null;
  }

  // ── Team spaces (ui/team.js; Api.account_team) ──────────────────────────
  // What the Team part of Settings, Account shows, from the last answer about
  // the team ({ok, team, invites} or a refusal): 'hidden' when the account's
  // service has no teams yet (nothing about teams is shown at all), 'error'
  // when it could not be asked, 'none' for someone in no team, 'team' for
  // someone in one. Names come from the service and are set as text.
  function teamView(answer) {
    if (!answer) return { state: 'loading' };
    if (!answer.ok) {
      if (answer.reason === 'no_teams' || answer.reason === 'unavailable' || answer.reason === 'signed_out') return { state: 'hidden' };
      return { state: 'error', text: answer.error || 'That didn’t work. Try again.' };
    }
    const invites = Array.isArray(answer.invites) ? answer.invites : [];
    const t = answer.team;
    if (!t) return { state: 'none', invites };
    const owner = t.role === 'owner';
    const members = Array.isArray(t.members) ? t.members : [];
    const invited = Array.isArray(t.invited) ? t.invited : [];
    const room = (t.max_members || 10) - members.length - invited.length;
    return {
      state: 'team', name: t.name, owner, members, invited,
      line: teamMembersLine(members.length, invited.length),
      canInvite: owner && room > 0,
      full: owner && room <= 0,
      newRecordings: t.you && t.you.new_recordings === 'team' ? 'team' : 'me',
      alone: members.length <= 1,
    };
  }

  function teamMembersLine(people, waiting) {
    const p = people === 1 ? '1 person' : people + ' people';
    return p + (waiting ? ', ' + (waiting === 1 ? '1 invitation waiting' : waiting + ' invitations waiting') : '') + '.';
  }

  // A member's second line: their address, and what they are.
  function teamMemberLine(m) {
    const role = m.role === 'owner' ? 'Owner' : '';
    return [role, m.email].filter(Boolean).join(' · ');
  }

  // "New recordings go to": its two choices, the team by its name.
  function teamRecordingChoices(name) {
    return [{ value: 'me', label: 'Me' }, { value: 'team', label: name || 'My team' }];
  }

  // What is said once somebody is invited: whether the service emailed them.
  function teamInvited(answer) {
    return answer && answer.emailed ? 'Invited. We’ve emailed them how to join.'
      : 'Invited. Tell them to open Waffler signed in with that address.';
  }

  // What is asked once before something about the team is undone.
  function teamConfirm(kind, name, team) {
    if (kind === 'remove') {
      return { title: 'Remove ' + (name || 'them') + ' from ' + (team || 'the team') + '?',
               desc: 'They stop seeing the team’s meetings at once. Meetings they added stay with the team.',
               yes: 'Remove', no: 'Keep them' };
    }
    if (kind === 'leave') {
      return { title: 'Leave ' + (team || 'the team') + '?',
               desc: 'Its meetings leave this computer. Meetings you added stay with the team, and ones recorded on this computer stay here too.',
               yes: 'Leave', no: 'Stay' };
    }
    if (kind === 'delete') {
      return { title: 'Delete ' + (team || 'the team') + '?',
               desc: 'Its meetings are deleted for good, for everyone in it. Your own meetings are not touched. This can’t be undone.',
               yes: 'Delete the team', no: 'Keep it' };
    }
    return null;
  }

  // The Claude row: what it says and which buttons it offers. `link` is the
  // link made a moment ago, which the window holds only until it is closed;
  // the service shows a link once, so an older one can only be replaced.
  function accountClaudeView(connector, link) {
    const c = connector;
    if (!c) return { text: 'Checking.', buttons: [] };
    if (!c.ok) return { text: c.error || 'That didn’t work. Try again.', buttons: [] };
    if (!c.exists) return { text: 'Off. Create a private link and the AI app you use can read your meetings from any device.', buttons: ['create'] };
    if (link) return { text: 'Your link is ready. Copy it, then add it as a custom connector in your AI app. In Claude that is in Settings, Connectors.', buttons: ['copy', 'new', 'off'] };
    return { text: 'On. Your AI apps read your meetings through the link you made. To copy it again, make a new link; the old one stops working.', buttons: ['new', 'off'] };
  }

  // Import from Granola (granola.js): what the sheet says for where the
  // import stands (Api.granola_status). One line, one button, and at most
  // one quiet action; a count only while it runs.
  //   { title, count, percent, note, primary, quiet }
  // primary is 'import' | 'close' | '' and quiet 'cancel' | 'disconnect' | '',
  // each with the words on it in primaryText and quietText.
  const GRANOLA_OFFER = 'Bring your Granola meetings into Waffler.';
  const GRANOLA_FAILED = 'That didn’t work. Try again.';
  // Where "Import from Granola" is shown. It is planted beside "Import audio"
  // inside the Meetings frame, a build of another project's interface; if
  // that button is not there a few seconds after the frame loaded (its markup
  // changed), or the frame cannot be read, the entry is shown in the window
  // itself instead of vanishing. A later plant moves it back.
  //   s.planted: the entry is in the frame; s.reachable: the frame's page can
  //   be read; s.waitedMs: time since the frame loaded.
  // Import audio's converter on Windows (src/audio_decoder_pack.py): the one
  // sheet an import puts up when it is not here yet (ui/decoder.js; app.py
  // _decoder_show). s.stage: 'offer' (s.mb), 'downloading' and 'checking'
  // (s.done, s.total in bytes), 'failed' (s.sentence).
  function decoderView(s) {
    s = s || {};
    const mb = (b) => Math.round((Number(b) || 0) / 1e6);
    const total = Number(s.total) || 0, done = Math.min(Number(s.done) || 0, total);
    const view = { title: '', count: '', percent: 0, bar: false, note: '',
                   go: '', goText: '', quiet: '', quietText: '' };
    const cancel = { quiet: 'cancel', quietText: 'Cancel', bar: true };
    if (s.stage === 'downloading') {
      return Object.assign(view, cancel, { title: 'Downloading the audio converter.',
                                           count: mb(done) + ' of ' + mb(total) + ' MB',
                                           percent: total ? Math.floor(100 * done / total) : 0 });
    }
    if (s.stage === 'checking') {
      return Object.assign(view, cancel, { title: 'Checking the audio converter.', percent: 100,
                                           note: 'Then your file is imported.' });
    }
    if (s.stage === 'failed') {
      return Object.assign(view, { title: "The audio converter didn't arrive.", note: String(s.sentence || ''),
                                   go: 'close', goText: 'Close' });
    }
    const size = Number(s.mb) > 0 ? ', ' + Math.round(Number(s.mb)) + ' MB' : '';
    return Object.assign(view, { title: 'Import audio needs a one-time download' + size + '.',
                                 note: "It is FFmpeg's audio converter, from BtbN's builds on GitHub, kept in " +
                                       "Waffler's data folder. Your file is imported as soon as it is here.",
                                 go: 'download', goText: 'Download', quiet: 'not_now', quietText: 'Not now' });
  }

  const GRANOLA_WAIT_MS = 4000;
  function granolaEntryPlace(s) {
    s = s || {};
    if (s.planted) return 'frame';
    if (s.reachable === false) return 'window';
    return (s.waitedMs || 0) >= GRANOLA_WAIT_MS ? 'window' : 'wait';
  }

  function granolaView(status) {
    const s = status && typeof status === 'object' ? status : {};
    const n = (v) => (Number.isFinite(v) && v > 0 ? Math.floor(v) : 0);
    const done = n(s.done), total = n(s.total), failed = n(s.failed), on = s.connected === true;
    const view = { title: GRANOLA_OFFER, count: '', percent: 0, note: '', primary: 'import',
                   primaryText: on ? 'Import' : 'Connect Granola',
                   quiet: on ? 'disconnect' : '', quietText: on ? 'Disconnect Granola' : '' };
    const running = { primary: '', primaryText: '', quiet: 'cancel', quietText: 'Cancel' };
    if (s.state === 'connecting') return Object.assign(view, running, { title: 'Approve in your browser.' });
    if (s.state === 'importing') {
      return Object.assign(view, running, { title: 'Importing.', count: total ? done + ' of ' + total : '',
                                            percent: total ? Math.min(100, Math.round(100 * done / total)) : 0 });
    }
    if (s.state === 'done') {
      const title = done === 1 ? '1 meeting imported.' : done ? done + ' meetings imported.'
        : total ? 'No meetings imported.' : 'Granola has no meetings yet.';
      return Object.assign(view, { title, note: failed ? failed + ' could not be read.' : '',
                                   primary: 'close', primaryText: 'Done' });
    }
    if (s.state === 'error' || s.ok === false) {
      return Object.assign(view, { title: (typeof s.error === 'string' && s.error) || GRANOLA_FAILED,
                                   primaryText: 'Try again' });
    }
    return view;
  }

  // A file or link dropped where nothing takes it would make the window open
  // it in place of Waffler, and pywebview gives every page it loads the bridge
  // to Python. So a drop no drop zone has taken is refused, with the "not
  // here" cursor. A drop zone (Meetings' audio import) handles its drops
  // first, and they are left as it set them. `target` is a window (app.js
  // passes this one and the Meetings frame's).
  function blockStrayDrops(target) {
    target.addEventListener('dragover', (e) => {
      if (e.defaultPrevented) return;
      e.preventDefault();
      if (e.dataTransfer) e.dataTransfer.dropEffect = 'none';
    });
    target.addEventListener('drop', (e) => {
      if (!e.defaultPrevented) e.preventDefault();
    });
  }

  return {
    vocabLastUsed, vocabRecentWhen, vocabSoundsParse, vocabSoundsCheck, vocabEverydayAsk, vocabEverydayNotice,
    vocabReviewView, vocabReviewMore, vocabReviewCount, vocabShareLine, vocabSoundsFresh, vocabRows, vocabSummary,
    VOCAB_SORTS, VOCAB_SORT_DEFAULT, vocabSortId, vocabSortsFor, vocabSortFor, learnSwitchOn, foldText, vocabMatches, vocabFilter, vocabSortRows,
    vocabSearchAnnouncement, vocabKeepSelected, vocabSelectedLabel, vocabBulkDone, vocabImportView,
    vocabImportDone, snippetImportView, snippetImportDone, listExportDone, bytesToBase64,
    finalText, isEdited, suggestionView, editFailedMessage, editSavedLine, learnSaved,
    VOCAB_MAX_SOUNDS, markSegments, dayHeading, weekBars, streakView,
    keyInputView, serviceRows, saidDiff, setupSteps, startupTheme,
    SETUP_PLUS, setupPlusReady, SETUP_PLANS_TITLE, SETUP_ACCOUNT_STATES, setupAccountLine, setupAfterSignIn,
    setupWay, setupStepLabel, modelSize, setupRecommended, setupLocalView, setupConnectDone, setupCanGoBack,
    writingOffered, writingRowView, howItRunsNote, setupExtraView, WRITING_TITLE, WRITING_ABOUT, WRITING_HOW,
    setupModeToSave, setupModelWait, setupDownloadSaid, setupShouldResumeDownload, setupTryText,
    STATUS_VIEWS, STATUS_CLASSES, DONE_RESET_MS, statusView, statusResetMs, workingLabel, workingTime, recordingTime,
    notSentId, notSentView, retryFailedMessage, unsentSummary,
    RECENT_AUDIO_KEEP, entryRef, pageCursor, insertIndex, undoLine, deleteFailedMessage, undoFailedMessage,
    redoFailedMessage, EXPORT_FORMATS, exportFormat, exportDone, exportFailed,
    HISTORY_KEEP, historyKeepLabel, historyKeepConfirm, historyKeepDone,
    defaultHotkey, keyName, orderKeys, hotkeyName, keycaps, pressOrderHint, hotkeyPresets,
    DOWNLOAD_PAGE, UPDATE_TEXT, INSTALL_RETRY_MS, splitMessage, updateCheckView, updatingView, updateFailureView,
    DEFAULT_PROVIDER_ORDER, PROVIDER_NAMES, providerHasKey, normalizeProviderOrder,
    providerOrderRows, activeProviders, backendsLine, aboutLine,
    USAGE_NOTE, formatCount, usageView, usageProviderRows, usesView, keyRows,
    keyCardPick, keyCardView, keyRefusedLine, speechRowView, KEY_PLACEHOLDER,
    gpuRowView, localCardLine, GPU_TITLE, LOCAL_SLOWER,
    qualityView, dayKey, dayLabel, statNumber, originalText, hasOriginal, vocabAdd, VOCAB_MAX_ENTRY_LEN,
    SEARCH_DEBOUNCE_MS, debounce, feedView, searchAnnouncement, savingGate, SAVE_FAILED, saveFailedMessage, radioMove, focusAfterRemove,
    SNIPPET_MAX_TRIGGER, SNIPPET_MAX_EXPANSION, SNIPPET_MAX_COUNT, snippetTrigger, snippetCheck,
    snippetSummary, snippetCounter, snippetDone,
    spellingSpecimen, languageOptions, languageDesc, languageSaved, spellingNote,
    STYLE_KINDS, STYLE_CHOICES, STYLE_LABELS, STYLE_NOTE, SIGNATURE_MAX, styleRows, styleAbout, cleanupView,
    cleanupSaved, styleSaved, signatureSaved, signatureView,
    TRANSFORM_RULES, TRANSFORM_LIMITS, TRANSFORM_BUILT_IN, TRANSFORM_TEXT, transformView, transformCheck,
    transformRuleCheck, transformOutlineView, transformShortcutLine, transformSaved, hotkeyDialogText,
    transformEntryView, SHORTCUT_TARGETS, shortcutIsTarget, captureKeyId, shortcutRows, shortcutRulesView,
    shortcutSaved, SHORTCUT_TEXT, cancelLabel, DOUBLE_TAP_TEXT, doubleTapView, doubleTapSaved,
    MEETING_TAP_TEXT, meetingTapView, meetingTapSaved,
    PILL_TEXT, pillView, pillSaved,
    COMMAND_ENGINES, COMMAND_EXAMPLES, commandEngineLabel, commandView, commandShortcutLine, commandSaved,
    TRY_SAMPLE, TRY_ASK, tryItNeeds, tryItResult, transformHowShortcut,
    commandEntryView,
    clipboardAfterPasteView, clipboardAfterPasteSaved, feedbackView, feedbackSaved, METER_CELLS, micMeter,
    MIC_MAX, micSame, micEntry, micList, micMove, micRemove, micAdd, micRows, micStatus, micAddOptions, micPick, micSaved,
    usageChart, usageFacts, flowView, PROVIDER_MARKS, providerPill,
    privacyFlow, hotkeyTestLine, whatsNew, justUpdatedView,
    TYPING_WPM, TYPING_SPEED_PROBLEM, HEAT_LEVELS, formatMinutes, clockHour, hourRange, typingSpeedCheck,
    typingSpeedSaved, weekView, weekStreakView, wpmView, minutesSavedView, peakHourView, topAppsView,
    heatLevel, heatmapView, heatMove,
    COLLAPSE_OVER, COLLAPSE_SHOW, COLLAPSE_MIN, COLLAPSE_MAX, collapseView,
    searchMarks, searchCount, isFindKey, enterRunsDefault, copyWorked, platformText,
    accountHasPlus, accountPlanLine, accountUsageLines, plusUnused, plusCardView, privacyWay, privacyText,
    accountBillingView, BILLING_TERMS, accountPayWaiting, ACCOUNT_PAY_POLL_MS, ACCOUNT_PAY_WAIT_MS,
    accountView, accountDigits, accountCode, accountCodeReady, accountCodeLabel, accountCodeExample, accountBadCode, accountAgo, accountSyncLine, accountDeviceLine, accountClaudeView,
    ACCOUNT_RESEND_S, accountCodeLine, accountResendView, accountSignedInLine,
    accountSetupOffered, accountOfferView, accountDeleteStep, accountDeleteReady, accountConfirm,
    teamView, teamMembersLine, teamMemberLine, teamRecordingChoices, teamInvited, teamConfirm,
    blockStrayDrops, granolaView, granolaEntryPlace, GRANOLA_WAIT_MS,
    maskKey, withSavedKey, keyEmptyLine, decoderView,
  };
});
