// Pictures of Loose Ends in the real window (ui/index.html), with made-up data.
//
//   node scripts/loose_ends_pictures.cjs OUT_DIR
//
// Serves ui/ from 127.0.0.1 inside this process, opens it in a headless
// browser with a stand-in for pywebview's bridge (every answer below is made
// up: no Journal, meeting or setting of anyone's is read), and saves:
//   home-dark.png, home-light.png, empty-state.png, item-actions.png,
//   item-remind.png, item-source.png, settings.png
// Nothing is installed and Waffler itself is not started. Needs Node and the
// Playwright that `npx playwright` leaves in ~/.npm/_npx (as scripts/e2e does).
const fs = require("fs");
const http = require("http");
const path = require("path");

const UI = path.resolve(__dirname, "..", "ui");
const OUT = path.resolve(process.argv[2] || "loose-ends-pictures");

function findPlaywright() {
  if (process.env.PLAYWRIGHT_DIR) return require(process.env.PLAYWRIGHT_DIR);
  const npx = path.join(process.env.HOME_REAL || process.env.HOME, ".npm", "_npx");
  for (const d of fs.existsSync(npx) ? fs.readdirSync(npx) : []) {
    const p = path.join(npx, d, "node_modules", "playwright");
    if (fs.existsSync(p)) return require(p);
  }
  return require("playwright");
}

function findChrome() {
  const root = path.join(process.env.HOME_REAL || process.env.HOME, "Library", "Caches", "ms-playwright");
  for (const d of fs.existsSync(root) ? fs.readdirSync(root).sort().reverse() : []) {
    if (!d.startsWith("chromium_headless_shell")) continue;
    for (const sub of ["chrome-headless-shell-mac-arm64", "chrome-headless-shell-mac-x64"]) {
      const p = path.join(root, d, sub, "chrome-headless-shell");
      if (fs.existsSync(p)) return p;
    }
  }
  return undefined;
}

const TYPES = { ".html": "text/html", ".js": "text/javascript", ".css": "text/css", ".woff2": "font/woff2",
  ".png": "image/png", ".svg": "image/svg+xml", ".txt": "text/plain", ".json": "application/json" };

function serve() {
  return new Promise((resolve) => {
    const server = http.createServer((req, res) => {
      const rel = decodeURIComponent((req.url || "/").split("?")[0]).replace(/^\/+/, "") || "index.html";
      const file = path.resolve(UI, rel);
      if (!file.startsWith(UI) || !fs.existsSync(file) || fs.statSync(file).isDirectory()) {
        res.writeHead(404); res.end(); return;
      }
      res.writeHead(200, { "Content-Type": TYPES[path.extname(file)] || "application/octet-stream" });
      fs.createReadStream(file).pipe(res);
    });
    server.listen(0, "127.0.0.1", () => resolve(server));
  });
}

// ── The stand-in bridge, run in the page before its own scripts ─────────────
// `scenario` picks the Loose Ends answers; everything is relative to today.
function bridge({ scenario, theme }) {
  const pad = (n) => String(n).padStart(2, "0");
  const now = new Date();
  const iso = (d) => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
  const at = (daysAgo, h, m) => { const d = new Date(now); d.setDate(d.getDate() - daysAgo); d.setHours(h, m, 0, 0); return d; };
  const stamp = (d) => `${iso(d)}T${pad(d.getHours())}:${pad(d.getMinutes())}:00`;
  const dayIn = (n) => { const d = new Date(now); d.setDate(d.getDate() + n); return iso(d); };
  const toWeekday = (wd) => ((wd - now.getDay()) + 7) % 7 || 7;      // the next Friday etc.
  const today = iso(now);
  const fifteenth = () => iso(new Date(now.getFullYear(), now.getMonth() + (now.getDate() > 12 ? 1 : 0), 15, 12));
  try { localStorage.setItem("waffler_theme", theme); } catch (e) { /* private window */ }

  const history = [
    { id: 214, timestamp: stamp(at(0, 11, 3)), text: "", styled: "Running ten minutes late, sorry! Grab us a table by the window if you get there first.", word_count: 18, app: "Messages", category: "personal" },
    { id: 213, timestamp: stamp(at(0, 10, 12)), text: "", styled: "Morning all, the build is green again. I'll write up what broke and post it in the channel after lunch.", word_count: 20, app: "Slack", category: "work" },
    { id: 212, timestamp: stamp(at(0, 9, 41)), text: "", styled: "Hi Sam, thanks for the notes on the pricing page. I'll send you the revised deck by Friday, with the simpler layout we talked about.", word_count: 26, app: "Mail", category: "email" },
    { id: 211, timestamp: stamp(at(0, 8, 55)), text: "", styled: "Oat milk, lemons, the good coffee, and something nice for Saturday.", word_count: 11, app: "Notes", category: "personal" },
  ];
  const meeting = { id: "mtg-weekly", title: "Weekly product sync", status: "ready", duration_s: 2460,
    created_at: at(1, 14, 0).toISOString(), preview: "### Pricing\n- Simpler layout for the pricing page\n### Next steps\n- Me: share the survey results" };

  const src = {
    slack: { kind: "dictation", id: 213, app: "Slack", at: stamp(at(0, 10, 12)) },
    mail: { kind: "dictation", id: 212, app: "Mail", at: stamp(at(0, 9, 41)) },
    mailFri: { kind: "dictation", id: 188, app: "Mail", at: stamp(at(3, 16, 20)) },
    notesSat: { kind: "dictation", id: 196, app: "Notes", at: stamp(at(2, 10, 5)) },
    sync: { kind: "meeting", id: "mtg-weekly", title: "Weekly product sync", line: "said", segment: "s41", start_s: 1284, at: at(1, 14, 21).toISOString() },
    syncStep: { kind: "meeting", id: "mtg-weekly", title: "Weekly product sync", line: "next_step", at: at(1, 14, 0).toISOString() },
    offsite: { kind: "meeting", id: "mtg-offsite", title: "Offsite planning", line: "said", segment: "s7", start_s: 410, at: at(4, 11, 7).toISOString() },
  };
  const item = (id, quote, source, extra) => Object.assign({ id, quote, source, sources: [], said_at: source.at,
    due: null, due_hint: "", person: "", state: "open", looks_done: null, cut_left: false, cut_right: false,
    created_at: source.at, kind: source.line === "next_step" ? "next_step" : "said" }, extra || {});
  const items = {
    a: item("le_a", "I'll write up what broke and post it in the channel after lunch.", src.slack, { due: today, due_hint: "after lunch" }),
    b: item("le_b", "Let me check with legal and get back to you on the contract by tomorrow.", src.sync, { due: today, due_hint: "by tomorrow", person: "Priya" }),
    c: item("le_c", "I'll send you the revised deck by Friday, with the simpler layout we talked about.", src.mail,
      { due: dayIn(toWeekday(5)), due_hint: "by Friday", person: "Sam", sources: [src.sync] }),
    d: item("le_d", "I'll book the venue for the team offsite on Thursday.", src.offsite, { due: dayIn(toWeekday(4)), due_hint: "on Thursday" }),
    e: item("le_e", "I'll renew the car insurance before the 15th.", src.notesSat, { due: fifteenth(), due_hint: "before the 15th" }),
    f: item("le_f", "I'll introduce you to Dan over email.", src.mailFri,
      { person: "Dan", looks_done: { quote: "Here's Dan's email, you two should really talk.", at: stamp(at(0, 11, 20)), source: src.mail } }),
    g: item("le_g", "share the survey results with the team", src.syncStep),
  };
  const olderOnes = [item("le_h", "I'll sort out the spare keys for the cleaner.", { kind: "dictation", id: 101, app: "Messages", at: stamp(at(19, 18, 2)) }),
    item("le_i", "I'll look into the broken link on the help page.", { kind: "dictation", id: 99, app: "Slack", at: stamp(at(22, 15, 40)) })];
  const full = { ok: true, on: true, nudge: true, model_check: false, writer: true, today, since: stamp(at(30, 9, 0)),
    caught_up_at: stamp(at(10, 9, 0)), catching_up: false, nudged_today: false, snoozed: 1, recent: [],
    groups: { today: [items.a, items.b], week: [items.c, items.d], later: [items.e], nodate: [items.f, items.g] },
    older: olderOnes, open: 7 };
  const empty = { ok: true, on: true, nudge: true, model_check: false, writer: false, today, since: stamp(at(0, 8, 0)),
    caught_up_at: "", catching_up: false, nudged_today: false, snoozed: 0, recent: [],
    groups: { today: [], week: [], later: [], nodate: [] }, older: [], open: 0 };
  const view = scenario === "empty" ? empty : full;
  const draft = { ok: true, how: "model", text: "Hi Sam,\n\nQuick update on the deck: the simpler pricing layout is done and I'm tidying the last two slides. You'll have the revised version by Friday as promised.\n\nThanks for the notes, they helped a lot." };
  const source = { ok: true, kind: "meeting", id: "mtg-weekly", title: "Weekly product sync", line: "said", lines: [
    { who: "Priya", text: "Can we get the contract signed before the holidays?", start_s: 1270, it: false },
    { who: "Me", text: "Probably, it depends on the indemnity clause.", start_s: 1278, it: false },
    { who: "Me", text: "Let me check with legal and get back to you on the contract by tomorrow.", start_s: 1284, it: true },
    { who: "Priya", text: "Perfect, thank you.", start_s: 1291, it: false },
  ] };

  const answers = {
    get_onboarding_status: { needs_setup: false, just_updated: "" },
    get_theme: { theme },
    get_hotkey_config: { ok: true, keys: ["fn"], display: "Fn", cancel_key: "esc", cancel_display: "Esc" },
    get_stats: { today_words: 75, today_count: 4, entries: 214, total_count: 214, week_words: 1630, streak_days: 12, longest_streak_days: 31,
      daily_start: dayIn(-6), daily_words: [310, 0, 220, 480, 260, 285, 75] },
    get_history: history, meetings_list: [meeting], get_audio_devices: [], get_cleanup_pause: null,
    get_vocab_review: { ok: true, count: 0, items: [], more: 0 }, check_for_updates: { ok: true, update_available: false },
    get_recent_audio: { enabled: true, count: 4, keep: 10 }, get_app_version: "4.0.0", get_unsent_summary: { count: 0 }, get_history_retention: { keep_days: 0, choices: [0, 365, 90, 30] },
    meetings_state: { recording: false, note_id: null, elapsed_s: 0, sources: [], warnings: [] },
    get_settings: { theme, language: "en", history_keep_days: 0 }, account_status: { signed_in: false },
  };
  const loose = (action, args) => {
    if (action === "view") return view;
    if (action === "draft") return draft;
    if (action === "source") return source;
    if (action === "settings") return Object.assign({}, view, args || {});
    return { ok: true, view };
  };
  const api = new Proxy({}, { get: (t, name) => (...args) => Promise.resolve(
    name === "loose_ends" ? loose(args[0], args[1]) : (name in answers ? answers[name] : (/^get_|_list$/.test(name) ? {} : { ok: true }))) });
  window.pywebview = { api };
  document.addEventListener("DOMContentLoaded", () => setTimeout(() => window.dispatchEvent(new Event("pywebviewready")), 50));
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

(async () => {
  fs.mkdirSync(OUT, { recursive: true });
  const server = await serve();
  const base = `http://127.0.0.1:${server.address().port}/index.html`;
  const { chromium } = findPlaywright();
  const browser = await chromium.launch({ executablePath: findChrome() });
  const errors = [];
  async function open(scenario, theme, width = 1280, height = 860) {
    const page = await browser.newPage({ viewport: { width, height }, deviceScaleFactor: 2, colorScheme: theme === "dark" ? "dark" : "light" });
    page.on("pageerror", (e) => errors.push(`${scenario}/${theme}: ${e}`));
    await page.addInitScript(bridge, { scenario, theme });
    await page.goto(base);
    await page.waitForSelector("#looseEnds:not([hidden])", { timeout: 8000 }).catch(() => {});
    await sleep(900);
    return page;
  }
  try {
    for (const theme of ["dark", "cream"]) {
      const page = await open("full", theme);
      await page.mouse.move(5, 5);
      await page.screenshot({ path: path.join(OUT, theme === "dark" ? "home-dark.png" : "home-light.png") });
      await page.close();
    }
    {
      const page = await open("empty", "dark");
      await page.screenshot({ path: path.join(OUT, "empty-state.png") });
      await page.close();
    }
    {
      const page = await open("full", "dark", 1280, 980);
      const row = page.locator('.le-item[data-id="le_c"]');
      await row.locator('[data-le="draft"]').click();
      await sleep(500);
      await row.hover();
      await sleep(300);
      await row.scrollIntoViewIfNeeded();
      await page.screenshot({ path: path.join(OUT, "item-actions.png") });
      await row.locator('[data-le="remind"]').click();
      await sleep(400);
      await page.screenshot({ path: path.join(OUT, "item-remind.png") });
      await page.locator('.le-item[data-id="le_b"] .le-quote').click();
      await sleep(500);
      await page.locator('.le-item[data-id="le_b"]').hover();
      await page.screenshot({ path: path.join(OUT, "item-source.png") });
      await page.close();
    }
    {
      const page = await open("full", "dark");
      await page.evaluate(() => { showPage("settings"); showSettingsSection("privacy"); });
      await sleep(700);
      await page.evaluate(() => {
        const t = [...document.querySelectorAll("#secPrivacy h2.sh2")].find((h) => h.textContent.trim() === "Loose ends");
        if (t) t.scrollIntoView({ block: "start" });
        const scroller = document.getElementById("settingsScroll");
        if (scroller) scroller.scrollTop -= 90;
      });
      await sleep(400);
      await page.screenshot({ path: path.join(OUT, "settings.png") });
      await page.close();
    }
  } finally {
    await browser.close();
    server.close();
  }
  console.log(JSON.stringify({ ok: errors.length === 0, out: OUT, errors }));
})();
