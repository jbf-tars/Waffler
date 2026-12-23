// Pictures of Settings, Account when Waffler Plus is on sale (or can be managed),
// in the real window (ui/index.html), with made-up data.
//
//   node scripts/account_plus_pictures.cjs OUT_DIR [--stage before|after] [--ui DIR] [--only NAME,NAME]
//
// Serves ui/ from 127.0.0.1 inside this process, opens it in a headless
// browser with a stand-in for pywebview's bridge (every answer below is made
// up: no account, meeting or setting of anyone's is read, and nothing is sent
// anywhere: "opening the browser" is a line in a list), and saves, for each
// scenario and each theme, app-STAGE-account-SCENARIO-THEME.png in OUT_DIR
// (THEME is light or dark). `--stage before` is for a window from before
// Waffler Plus could be bought (point `--ui` at that checkout's ui/); it takes
// the four scenarios that page already drew. `--stage after` (the default)
// takes all of them, and also checks, on the real page, that what the row
// says follows the account (the answers printed at the end).
// Nothing is installed and Waffler itself is not started. Needs Node and the
// Playwright that `npx playwright` leaves in ~/.npm/_npx (as scripts/e2e does).
const fs = require("fs");
const http = require("http");
const path = require("path");

const args = process.argv.slice(2);
const flag = (name, fallback) => { const i = args.indexOf(name); return i >= 0 ? args[i + 1] : fallback; };
const UI = path.resolve(flag("--ui", path.join(__dirname, "..", "ui")));
const STAGE = flag("--stage", "after");
const ONLY = flag("--only", "").split(",").filter(Boolean);              // e.g. --only free-selling,plus-manage
const OUT = path.resolve(args.find((a, i) => !a.startsWith("--") && !args[i - 1]?.startsWith("--")) || "account-plus-pictures");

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

// ── The made-up accounts ────────────────────────────────────────────────────
// Each is what Api.account_status() answers (src/account.py status()).
const DAY = 86400000;
const PLANS = [{ id: "monthly", label: "£2.99 a month" }, { id: "yearly", label: "£29.99 a year" }];
const BOTH = [{ id: "monthly", label: "£5.99 a month" }, { id: "yearly", label: "£59.99 a year" },
  { id: "payg", label: "99p an hour, billed monthly",
    note: "No monthly charge. A 30-minute meeting is about 50p. You get one bill a month for what you used, never more than £19.80. Use nothing, pay nothing." }];
const NOT_SELLING = { selling: false, plans: [], manage: false, renews: null, sources: [] };
const SCENARIOS = {
  // A free account. On the window from before Plus was sold the billing is ignored.
  "free": { billing: NOT_SELLING },
  "selling-off": { billing: NOT_SELLING },
  "free-selling": { billing: { selling: true, plans: PLANS, manage: false, renews: null, sources: [] } },
  "free-both-ways": { billing: { selling: true, plans: BOTH, manage: false, renews: null, sources: [] } },
  "payg": { plus: { days: 18 }, hours: 20, billing: { selling: true, plans: BOTH, manage: true, renews: true, sources: ["stripe"],
    payg: { so_far: "£3.47", billed_on: new Date(Date.now() + 18 * 86400000).toISOString() } } },
  "free-checkout": { billing: { selling: true, plans: PLANS, manage: false, renews: null, sources: [] }, click: "monthly" },
  "free-error": { billing: { selling: true, plans: PLANS, manage: false, renews: null, sources: [] }, click: "yearly",
                  refuse: { error: "Payments are not available just now. Try again in a few minutes.", reason: "billing_unavailable" } },
  "plus-manage": { plus: { days: 32 }, billing: { selling: true, plans: PLANS, manage: true, renews: true, sources: ["stripe"] } },
  "plus-declined": { plus: { days: 3 }, billing: { selling: true, plans: BOTH, manage: true, renews: null, sources: ["stripe"], payment_due: true } },
  "plus-unused": { plus: { days: 32 }, unused: true, billing: { selling: true, plans: BOTH, manage: true, renews: true, sources: ["stripe"] } },
  "plus-cancelled": { plus: { days: 19 }, billing: { selling: true, plans: PLANS, manage: true, renews: false, sources: ["stripe"] } },
  "plus-owner": { plus: { days: null }, billing: { selling: true, plans: PLANS, manage: false, renews: null, sources: ["owner"] } },
  "plus-manage-opened": { plus: { days: 32 }, billing: { selling: false, plans: [], manage: true, renews: true, sources: ["stripe"] }, click: "manage" },
};
const BEFORE = ["free", "plus-manage", "plus-cancelled", "plus-owner"];
const AFTER = ["free-selling", "free-both-ways", "payg", "free-checkout", "free-error", "selling-off", "plus-manage", "plus-unused", "plus-declined", "plus-cancelled", "plus-owner", "plus-manage-opened"];

// ── The stand-in bridge, run in the page before its own scripts ─────────────
function bridge({ scenario, theme }) {
  try { localStorage.setItem("waffler_theme", theme); } catch (e) { /* private window */ }
  const sc = scenario;
  const now = Date.now();                              // read here, so every picture says "Synced 3 minutes ago."
  const calls = [];
  window.__calls = calls;
  const at = (days) => new Date(now + days * 86400000).toISOString().replace(/\.\d+Z$/, "+00:00");
  const state = { paid: false };
  window.__pay = () => { state.paid = true; };       // what the payment provider tells the service

  function status() {
    const plus = sc.plus || (state.paid ? { days: 31 } : null);
    const billing = state.paid ? { selling: false, plans: [], manage: true, renews: true, sources: ["stripe"] } : sc.billing;
    return { ok: true, available: true, signed_in: true, email: "ada@example.com", device_name: "Ada’s MacBook",
      device_id: "0123456789abcdef", notice: "", offer_dismissed: false,
      plan: plus ? "plus" : "free", plus_until: plus && plus.days ? at(plus.days) : null,
      plus_state: plus ? "ready" : "ended", plus_chosen: !!plus && !sc.unused,
      plus_usage: plus ? { seconds: 3.5 * 3600, minutes_limit: 60 * (sc.hours || 10), chars: 12000, chars_limit: 100000 } : null,
      billing, sync: { syncing: false, last_synced_at: new Date(now - 3 * 60000).toISOString(), error: "" } };
  }
  const devices = { ok: true, devices: [
    { id: "0123456789abcdef", name: "Ada’s MacBook", created_at: at(-40), last_used_at: at(0), signed_in_with: "email", current: true },
    { id: "fedcba9876543210", name: "Ada’s iPhone", created_at: at(-12), last_used_at: new Date(now - 5 * 3600000).toISOString(), signed_in_with: "email", current: false }] };

  const answers = {
    get_onboarding_status: { needs_setup: false, just_updated: "" },
    get_theme: { theme },
    get_hotkey_config: { ok: true, keys: ["fn"], display: "Fn", cancel_key: "esc", cancel_display: "Esc" },
    get_stats: { today_words: 0, today_count: 0, entries: 0, total_count: 0, week_words: 0, streak_days: 0, longest_streak_days: 0, daily_start: "2026-01-01", daily_words: [0, 0, 0, 0, 0, 0, 0] },
    get_history: [], meetings_list: [], get_audio_devices: [], get_cleanup_pause: null,
    get_vocab_review: { ok: true, count: 0, items: [], more: 0 }, check_for_updates: { ok: true, update_available: false },
    get_recent_audio: { enabled: true, count: 0, keep: 10 }, get_app_version: "4.0.0", get_unsent_summary: { count: 0 },
    get_history_retention: { keep_days: 0, choices: [0, 365, 90, 30] },
    meetings_state: { recording: false, note_id: null, elapsed_s: 0, sources: [], warnings: [] },
    get_settings: { theme, language: "en", history_keep_days: 0 },
    account_devices: devices, account_connector: { ok: true, exists: false },
  };
  const handlers = {
    account_status: () => status(),
    account_checkout: (plan) => { calls.push(["account_checkout", plan]); return sc.refuse ? Object.assign({ ok: false }, sc.refuse) : { ok: true, opened: true }; },
    account_manage: () => { calls.push(["account_manage"]); return sc.refuse ? Object.assign({ ok: false }, sc.refuse) : { ok: true, opened: true }; },
  };
  const api = new Proxy({}, { get: (t, name) => (...a) => Promise.resolve(
    name in handlers ? handlers[name](...a) : (name in answers ? answers[name] : (/^get_|_list$/.test(name) ? {} : { ok: true }))) });
  window.pywebview = { api };
  document.addEventListener("DOMContentLoaded", () => setTimeout(() => window.dispatchEvent(new Event("pywebviewready")), 50));
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// What the page shows in the Account card, read back from the page itself.
function readCard() {
  const box = (el) => { const r = el.getBoundingClientRect(); return { l: r.left, r: r.right, t: r.top, b: r.bottom }; };
  const sheet = document.getElementById("acctWho").closest(".sheet");
  const sb = box(sheet);
  const rows = [...sheet.querySelectorAll(".row")].map((row) => {
    const parts = [...row.querySelectorAll("button, .row-t, .row-d")];
    const cut = parts.filter((el) => { const b = box(el); return b.r > sb.r + 0.5 || b.l < sb.l - 0.5 || el.scrollWidth > el.clientWidth + 1 && getComputedStyle(el).overflow !== "visible"; });
    return { id: row.id || "", title: (row.querySelector(".row-t") || {}).textContent || "",
      text: (row.querySelector(".row-d") || {}).textContent || "",
      buttons: [...row.querySelectorAll("button")].map((b) => b.textContent + (b.disabled ? " (off)" : "")),
      cut: cut.map((el) => el.textContent.slice(0, 30)), height: Math.round(box(row).b - box(row).t) };
  });
  const err = document.getElementById("acctInError");
  return { rows, error: err.hidden ? "" : err.textContent, pageWiderThanWindow: document.documentElement.scrollWidth > window.innerWidth };
}

(async () => {
  fs.mkdirSync(OUT, { recursive: true });
  const server = await serve();
  const base = `http://127.0.0.1:${server.address().port}/index.html`;
  const { chromium } = findPlaywright();
  const browser = await chromium.launch({ executablePath: findChrome() });
  const errors = [], seen = {}, files = [];
  const SIZES = { wide: [1280, 860, ""], narrow: [900, 640, "-narrow"] };   // narrow is the smallest window Waffler allows
  async function open(name, theme, width, height) {
    const page = await browser.newPage({ viewport: { width, height }, deviceScaleFactor: 2, colorScheme: theme === "dark" ? "dark" : "light" });
    page.on("pageerror", (e) => errors.push(`${name}/${theme}: ${e}`));
    page.on("console", (m) => { if (m.type() === "error") errors.push(`${name}/${theme}: console ${m.text().slice(0, 140)}`); });
    await page.addInitScript(bridge, { scenario: SCENARIOS[name], theme: theme === "dark" ? "dark" : "cream" });
    await page.goto(base);
    await sleep(700);
    await page.evaluate(() => { showPage("settings"); showSettingsSection("account"); });
    await sleep(900);
    return page;
  }
  async function shoot(page, name, theme, suffix = "") {
    const file = path.join(OUT, `app-${STAGE}-account-${name}${suffix}-${theme === "dark" ? "dark" : "light"}.png`);
    await page.mouse.move(5, 5);
    await sleep(450);                                    // a button that was just clicked lets go of its hover shade
    await page.screenshot({ path: file });
    files.push(path.basename(file));
    seen[`${name}${suffix}/${theme}`] = await page.evaluate(readCard);
  }
  // Which scenarios are taken, and in which sizes.
  const PLAN = STAGE === "before"
    ? { "free": ["wide", "narrow"], "plus-manage": ["wide", "narrow"], "plus-cancelled": ["wide"], "plus-owner": ["wide"] }
    : { "free-selling": ["wide", "narrow"], "free-both-ways": ["wide", "narrow"], "payg": ["wide", "narrow"], "free-checkout": ["wide", "narrow"], "free-error": ["wide"], "selling-off": ["wide"],
        "plus-manage": ["wide", "narrow"], "plus-unused": ["wide", "narrow"], "plus-declined": ["wide", "narrow"], "plus-cancelled": ["wide", "narrow"], "plus-owner": ["wide"], "plus-manage-opened": ["wide"] };
  try {
    for (const [name, sizes] of Object.entries(PLAN)) {
      if (ONLY.length && !ONLY.includes(name)) continue;
      for (const theme of ["light", "dark"]) {
        for (const size of sizes) {
          const [width, height, suffix] = SIZES[size];
          const page = await open(name, theme, width, height);
          const click = SCENARIOS[name].click;
          if (click && STAGE === "after") {
            await page.locator(click === "manage" ? "#acctBilling button" : `#acctBilling button[aria-label$="${click === "monthly" ? "a month" : "a year"}"]`).first().click();
            await sleep(500);
          }
          await shoot(page, name, theme, suffix);
          await page.close();
        }
      }
    }
    if (STAGE === "after" && !ONLY.length) {
      // The flow on the real page: choose a plan, the row waits, the account is paid (the service
      // now says Plus), the window gets the focus back, and the row turns into the subscription's.
      for (const theme of ["light", "dark"]) {
        const page = await open("free-selling", theme, 1280, 860);
        const steps = {};
        await page.locator("#acctBilling button").first().click();
        await sleep(400);
        steps.waiting = await page.evaluate(readCard);
        steps.calls = await page.evaluate(() => window.__calls);
        await page.evaluate(() => window.__pay());
        await page.evaluate(() => window.dispatchEvent(new Event("focus")));
        await sleep(900);
        steps.paid = await page.evaluate(readCard);
        steps.toast = await page.evaluate(() => (document.querySelector(".toast-text") || {}).textContent || "");
        steps.plan = await page.evaluate(() => (document.getElementById("acctPlan") || {}).textContent || "");
        seen[`flow/${theme}`] = steps;
        await shoot(page, "paid", theme);
        await page.close();
      }
    }
  } finally {
    await browser.close();
    server.close();
  }
  // "Selling off" must be the page as it was: if the before picture is in the same folder, say whether the two are the same picture.
  const same = {};
  for (const theme of ["light", "dark"]) {
    const a = path.join(OUT, `app-before-account-free-${theme}.png`), b = path.join(OUT, `app-after-account-selling-off-${theme}.png`);
    if (STAGE === "after" && fs.existsSync(a) && fs.existsSync(b)) same[theme] = fs.readFileSync(a).equals(fs.readFileSync(b));
  }
  console.log(JSON.stringify({ ok: errors.length === 0, out: OUT, files, errors, sellingOffIsTheBeforePicture: same, seen }, null, 1));
})();
