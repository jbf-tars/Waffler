// The team, in Settings, Account (team spaces: the account service's
// docs/TEAMS.md). One shared space a few people read and add to.
//
// With no team: "Start a team", and any invitation waiting for the signed-in
// address (Join / No thanks). With a team: its name, "New recordings go to:
// Me / <team>" (kept by the service, so every device of the person shares
// it), the people in it, Invite by email, and Leave. The owner can also
// rename it, remove people, take back an invitation, and delete the team
// when they are the only one left. When the account's service has no teams
// yet, none of this is shown at all.
//
// Python: Api.account_team(action, args) (app.py, src/account.py team_*).
// The small decisions (what a line says, what is asked first) are in
// logic.js (teamView, teamConfirm). Names and addresses are set as text.
(function () {
  const $ = (id) => document.getElementById(id);
  const api = () => (window.pywebview && window.pywebview.api) || null;
  const L = window.WafflerLogic;
  const FAILED = 'That didn’t work. Try again.';
  const NOTE = 'Everyone in the team can read, change and add to its meetings, and so can their Claude. '
    + 'Waffler doesn’t email an invitation: tell them to open Waffler signed in with that address.';

  let last = null;        // the last answer about the team
  let open = '';          // a form or question open in the section: 'start', 'rename', or 'ask:<kind>:<id>'
  let busy = false;

  async function call(action, args) {
    const a = api();
    if (!a || !a.account_team) return { ok: false, error: FAILED };
    try { return (await a.account_team(action, args || {})) || { ok: false, error: FAILED }; } catch (e) { return { ok: false, error: FAILED }; }
  }

  function say(text) { const el = $('acctTeamError'); if (!el) return; el.textContent = text || ''; el.hidden = !text; }

  // ── building blocks, in the Account page's own look ─────────────────────
  function el(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    return e;
  }
  function button(label, kind, onClick, aria) {
    const b = el('button', 'btn btn-sm ' + (kind || 'btn-sec'), label);
    b.type = 'button';
    if (aria) b.setAttribute('aria-label', aria);
    b.addEventListener('click', () => act(b, onClick));
    return b;
  }
  function row(title, desc, buttons, chips) {
    const r = el('div', 'row');
    const main = el('div', 'row-main');
    const t = el('div', 'row-t', title);
    (chips || []).forEach((c) => t.append(' ', el('span', 'chip ' + (c.cls || 'chip-ok'), c.text)));
    main.append(t);
    if (desc) main.append(el('div', 'row-d', desc));
    r.append(main, ...(buttons || []));
    return r;
  }
  // A one-line form under a title: a field and its buttons, Enter sends it.
  function formRow(title, field, send, cancel) {
    const r = el('div', 'row');
    const main = el('div', 'row-main');
    const label = el('label', 'row-t', title);
    field.id = field.id || 'acctTeamField';
    label.htmlFor = field.id;
    const form = el('form', 'tx-add');
    form.noValidate = true;
    const go = el('button', 'btn btn-pri btn-sm', send.label);
    go.type = 'submit';
    form.append(field, go);
    if (cancel) form.append(button('Cancel', 'btn-sec', cancel));
    form.addEventListener('submit', (e) => { e.preventDefault(); act(go, () => send.run(field.value)); });
    main.append(label, form);
    r.append(main);
    return r;
  }
  function input(placeholder, type, value) {
    const i = el('input', 'input');
    i.type = type || 'text'; i.placeholder = placeholder || ''; i.value = value || '';
    i.autocomplete = 'off'; i.spellcheck = false;
    return i;
  }
  function confirmRow(c, yes) {
    const r = el('div', 'row row-confirm');
    const main = el('div', 'row-main');
    main.append(el('div', 'row-t', c.title), el('div', 'row-d', c.desc));
    const no = button(c.no, 'btn-sec', () => { open = ''; draw(last); });
    r.append(main, no, button(c.yes, 'btn-danger', yes));
    return r;
  }

  // While one call runs nothing else can be pressed.
  async function act(b, work) {
    if (busy) return;
    busy = true;
    if (b) b.disabled = true;
    say('');
    try { await work(); } finally { busy = false; if (b && b.isConnected) b.disabled = false; }
  }

  // An answer that changed the team: drawn, and said in a message.
  function took(r, done) {
    if (!r.ok) {
      if (r.reason === 'signed_out' && window.waffler_account_changed) { window.waffler_account_changed(); return false; }
      say(r.error || FAILED);
      if (r.reason === 'no_team') load();
      return false;
    }
    open = '';
    draw(r);
    if (done) showToast(done, 'success', 4000);
    return true;
  }

  // ── drawing ──────────────────────────────────────────────────────────────
  function draw(r) {
    const part = $('acctTeamPart'), box = $('acctTeam');
    if (!part || !box) return;
    last = r;
    const v = L.teamView(r);
    part.hidden = v.state === 'hidden' || v.state === 'loading';
    box.textContent = '';
    $('acctTeamNote').textContent = v.state === 'team' || v.state === 'none' ? NOTE : '';
    if (v.state === 'error') { box.append(row('Team', v.text, [button('Try again', 'btn-sec', load)])); return; }
    if (v.state === 'none') return drawNone(box, v);
    if (v.state === 'team') return drawTeam(box, v);
  }

  function drawNone(box, v) {
    v.invites.forEach((i) => {
      box.append(row(i.team_name, (i.invited_by ? i.invited_by + ' invited you to their team.' : 'You are invited to this team.'), [
        button('No thanks', 'btn-sec', async () => took(await call('decline', { team_id: i.team_id }), 'Invitation declined.'),
          'Decline the invitation to ' + i.team_name),
        button('Join', 'btn-pri', async () => took(await call('join', { team_id: i.team_id }), 'You are in ' + i.team_name + ' now.'),
          'Join ' + i.team_name),
      ]));
    });
    if (open === 'start') {
      const name = input('Team name');
      box.append(formRow('Name your team', name, {
        label: 'Start', run: async (value) => took(await call('create', { name: value }), 'Team started. Invite people by their email.'),
      }, () => { open = ''; draw(last); }));
      name.focus();
      return;
    }
    box.append(row('Start a team', 'Share meetings with a few people. Everyone in it can read and add to them.',
      [button('Start a team', v.invites.length ? 'btn-sec' : 'btn-pri', () => { open = 'start'; draw(last); })]));
  }

  function drawTeam(box, v) {
    // The team itself, and (for its owner) its name to change.
    if (open === 'rename') {
      const name = input('Team name', 'text', v.name);
      box.append(formRow('Rename the team', name, {
        label: 'Save', run: async (value) => took(await call('rename', { name: value }), 'Renamed.'),
      }, () => { open = ''; draw(last); }));
      name.focus(); name.select();
    } else {
      box.append(row(v.name, v.line, v.owner ? [button('Rename', 'btn-sec', () => { open = 'rename'; draw(last); })] : []));
    }

    // New recordings go to: Me / <team>.
    const pick = el('select', 'select');
    pick.id = 'acctTeamRecordings';
    L.teamRecordingChoices(v.name).forEach((c) => { const o = el('option', '', c.label); o.value = c.value; pick.append(o); });
    pick.value = v.newRecordings;
    pick.addEventListener('change', () => act(pick, async () => {
      const chosen = pick.value;
      if (!took(await call('set', { new_recordings: chosen }),
        chosen === 'team' ? 'New recordings go to ' + v.name + '.' : 'New recordings are yours alone.')) pick.value = v.newRecordings;
    }));
    const rec = row('New recordings go to', 'Where a meeting you record from now on is kept. Your other devices follow it.', [pick]);
    rec.querySelector('.row-t').id = 'acctTeamRecordingsLabel';
    pick.setAttribute('aria-labelledby', 'acctTeamRecordingsLabel');
    box.append(rec);

    // The people in it.
    v.members.forEach((m) => {
      const ask = 'ask:remove:' + m.user_id;
      if (open === ask) {
        box.append(confirmRow(L.teamConfirm('remove', m.name, v.name),
          async () => took(await call('remove', { user_id: m.user_id }), m.name + ' is out of the team.')));
        return;
      }
      const buttons = v.owner && !m.you
        ? [button('Remove', 'btn-sec', () => { open = ask; draw(last); }, 'Remove ' + m.name)] : [];
      box.append(row(m.name, L.teamMemberLine(m), buttons, m.you ? [{ text: 'You' }] : []));
    });
    v.invited.forEach((i) => {
      box.append(row(i.email, 'Invited. They join in Waffler, signed in with this address.', v.owner
        ? [button('Cancel invite', 'btn-sec', async () => took(await call('cancel_invite', { email: i.email }), 'Invitation taken back.'),
          'Cancel the invitation to ' + i.email)] : []));
    });

    // Invite by email (the owner).
    if (v.canInvite) {
      const address = input('name@example.com', 'email');
      address.id = 'acctTeamInvite';
      address.autocomplete = 'email';
      box.append(formRow('Invite by email', address, {
        label: 'Invite', run: async (value) => took(await call('invite', { email: value }), 'Invited. Tell them to open Waffler.'),
      }));
    } else if (v.full) {
      box.append(row('Invite by email', 'The team is full: 10 people, counting invitations.'));
    }

    // Leave, or (the owner, alone in it) delete it.
    const kind = v.owner && v.alone ? 'delete' : 'leave';
    if (open === 'ask:' + kind) {
      box.append(confirmRow(L.teamConfirm(kind, '', v.name), async () => {
        const r = await call(kind, kind === 'delete' ? { confirm: 'DELETE' } : {});
        took(r, kind === 'delete' ? 'The team is deleted.' : 'You left ' + v.name + '.');
      }));
    } else if (kind === 'delete') {
      box.append(row('Delete the team', 'Only you are in it. Its meetings go for good.',
        [button('Delete the team…', 'btn-danger', () => { open = 'ask:delete'; draw(last); })]));
    } else {
      box.append(row('Leave the team', 'Meetings you added stay with the team.',
        [button('Leave', 'btn-sec', () => { open = 'ask:leave'; draw(last); })]));
    }
  }

  // ── loading ──────────────────────────────────────────────────────────────
  async function load() {
    say('');
    draw(await call('get'));
  }

  // account.js calls this when the signed-in account is drawn (with true) and
  // when it is signed out (with false: nothing about a team is shown).
  window.loadTeam = function (signedIn) {
    open = '';
    if (signedIn === false) { draw({ ok: false, reason: 'signed_out' }); return; }
    load();
  };
  // For pictures and tests: draw an answer as it is.
  window._teamDraw = draw;
})();
