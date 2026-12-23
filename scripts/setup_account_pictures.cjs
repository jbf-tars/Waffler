// Setup's first step for someone whose way is their Waffler account, in the
// real window (ui/index.html), walked by clicks and typing.
//
//   node scripts/setup_account_pictures.cjs OUT_DIR
//
// Serves ui/ from 127.0.0.1 inside this process and opens it in a headless
// browser with a stand-in for pywebview's bridge: made-up people and answers,
// no account service, no payment page, nobody's settings. Each walk is
// checked as it goes; any wrong turn is listed and the exit code is 1.
//   owner    signs in with an account that has Waffler Plus: ready, Continue
//   buyer    signs in, Plus is on sale: sees the plans, picks one, pays
//   free     signs in, nothing is on sale: back to the two cards, signed in
//   nobody   no account service: the page is as it was, no line at all
//   slow     the service never says the plan: back to the cards, not stuck
//   backout  opens the fields, types nothing, goes Back, takes the key way
// Needs Node and the Playwright that `npx playwright` leaves in ~/.npm/_npx.
const fs = require("fs");
const http = require("http");
const path = require("path");

const UI = path.resolve(__dirname, "..", "ui");
const OUT = path.resolve(process.argv[2] || "setup-account-pictures");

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

const PLANS = [{ id: "monthly", label: "£5.99 a month" }, { id: "yearly", label: "£59.99 a year" },
  { id: "payg", label: "99p an hour, billed monthly",
    note: "No monthly charge. A 30-minute meeting is about 50p. You get one bill a month for what you used, never more than £19.80. Use nothing, pay nothing." }];

function bridge({ walk, theme, plans }) {
  try { localStorage.setItem("waffler_theme", theme); } catch (e) { /* private window */ }
  const calls = []; window.__calls = calls;
  let signed = false, asked = 0, plus = walk === "owner", chosen = false;
  window.__pay = () => { plus = true; chosen = true; };
  const status = () => {
    if (signed) asked += 1;
    const known = signed && asked > 2 && walk !== "slow";       // the plan is read a moment after signing in
    const selling = walk === "buyer" && known && !plus;
    return { ok: true, available: walk !== "nobody", signed_in: signed, email: signed ? "ada@example.com" : "",
      device_name: "Ada’s PC", device_id: "0123456789abcdef", notice: "", offer_dismissed: false,
      plan: known && plus ? "plus" : "free", plus_until: null, plus_chosen: chosen, plus_usage: null,
      plus_state: !signed ? "signed_out" : !known ? "unknown" : plus ? "ready" : "ended",
      billing: { selling, plans: selling ? plans : [], manage: known && plus, renews: null, sources: [] },
      sync: { syncing: false, last_synced_at: null, error: "" } };
  };
  const stt = { ok: true, state: "missing", percent: 0, bytes: 574041195, suits_machine: true };
  const answers = {
    get_onboarding_status: { needs_setup: true, has_key: false, has_groq_key: false, has_openai_key: false, setup_complete: false, resume_step: "", transcription_mode: "cloud", just_updated: "" },
    get_theme: { theme }, local_stt_status: stt, get_hotkey_config: { ok: true, keys: ["fn"], display: "Fn", cancel_key: "esc", cancel_display: "Esc" },
    get_history: [], meetings_list: [], get_audio_devices: [], get_cleanup_pause: null, get_app_version: "4.5.0",
    check_for_updates: { ok: true, update_available: false }, get_settings: { theme, language: "en" }, get_unsent_summary: { count: 0 },
    meetings_state: { recording: false, note_id: null, elapsed_s: 0, sources: [], warnings: [] },
    account_devices: { ok: true, devices: [] }, account_connector: { ok: true, exists: false },
  };
  const handlers = {
    account_status: status,
    account_start: (email) => ({ ok: true, email, expires_in: 600, digits: 8 }),
    account_verify: (email, code) => { calls.push(["verify", code]); if (code !== "12345678") return { ok: false, error: "That code isn’t right. Try again." }; signed = true; return { ...status(), new_account: false }; },
    account_checkout: (plan) => { calls.push(["checkout", plan]); return { ok: true, opened: true }; },
    save_settings: (s) => { calls.push(["save", JSON.stringify(s)]); if (s.dictation_plus) chosen = true; return { ok: true }; },
    get_clipboard_key: () => { calls.push(["clipboard"]); return {}; },
  };
  const api = new Proxy({}, { get: (t, name) => (...a) => Promise.resolve(
    name in handlers ? handlers[name](...a) : (name in answers ? answers[name] : (/^get_|_list$/.test(String(name)) ? {} : { ok: true }))) });
  window.pywebview = { api };
  document.addEventListener("DOMContentLoaded", () => setTimeout(() => window.dispatchEvent(new Event("pywebviewready")), 50));
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const look = () => {
  const sec = document.getElementById("obStepConnect"), seen = (el) => el.getClientRects().length > 0;
  const next = document.getElementById("wizBtnNext"), left = sec.querySelector(".ob-left");
  return { step: document.body.dataset.wizStep, state: sec.dataset.state,
    titles: [...sec.querySelectorAll(".ob-title")].filter(seen).map((e) => e.textContent.trim()),
    line: seen(document.getElementById("obHave")) ? document.getElementById("obHave").innerText.replace(/\s+/g, " ") : "",
    buttons: [...left.querySelectorAll("button")].filter(seen).map((b) => b.textContent.trim()),
    next: !next.disabled, back: seen(document.getElementById("wizBtnBack")),
    on: (document.querySelector("#obStepper .is-on .ob-slabel") || {}).textContent || "",
    focus: (document.activeElement || {}).id || "",
    scrolls: sec.scrollHeight > sec.clientHeight + 1, wide: document.documentElement.scrollWidth > innerWidth };
};

(async () => {
  fs.mkdirSync(OUT, { recursive: true });
  const server = await serve();
  const base = `http://127.0.0.1:${server.address().port}/index.html`;
  const { chromium } = findPlaywright();
  const browser = await chromium.launch({ executablePath: findChrome() });
  const wrong = [], seen = {};
  const SIZES = { wide: [1280, 860], small: [900, 640] };
  async function run(walk, theme, size, steps) {
    const [width, height] = SIZES[size], tag = `${walk}/${theme}/${size}`;
    const page = await browser.newPage({ viewport: { width, height }, deviceScaleFactor: 1.5, colorScheme: theme === "dark" ? "dark" : "light" });
    page.on("pageerror", (e) => wrong.push(`${tag}: ${e}`));
    page.on("console", (m) => { if (m.type() === "error") wrong.push(`${tag}: console ${m.text().slice(0, 140)}`); });
    await page.addInitScript(bridge, { walk, theme: theme === "dark" ? "dark" : "cream", plans: PLANS });
    await page.goto(base); await sleep(900);
    let n = 0;
    const t = { page,
      see: async (name, want) => {
        await sleep(350); const v = await page.evaluate(look); seen[`${tag}/${name}`] = v;
        for (const [k, x] of Object.entries(want)) if (JSON.stringify(v[k]) !== JSON.stringify(x)) wrong.push(`${tag}/${name}: ${k} is ${JSON.stringify(v[k])}, not ${JSON.stringify(x)}`);
        if (v.wide) wrong.push(`${tag}/${name}: wider than the window`);
        n += 1; await page.screenshot({ path: path.join(OUT, `${walk}-${n}-${name}-${size}-${theme}.png`) });
        return v; },
      signIn: async () => {
        await page.click("#obHaveBtn"); await t.see("email", { state: "signin", next: false, back: true, focus: "obInEmail" });
        await page.fill("#obInEmail", "ada@example.com"); await page.keyboard.press("Enter");
        await t.see("code", { state: "signcode", next: false, back: true, focus: "obInCode" });
        await page.fill("#obInCode", "00000000"); await page.keyboard.press("Enter"); await sleep(200);
        if (!(await page.isVisible("#obInError"))) wrong.push(`${tag}: a wrong code says nothing`);
        await page.fill("#obInCode", "12345678"); await page.keyboard.press("Enter"); } };
    await steps(t);
    const calls = await page.evaluate(() => window.__calls);
    await page.close(); return calls;
  }
  const OFFER = "Have a Waffler account, or want one? Create account or sign in";
  const jobs = [];
  for (const [theme, size] of [["light", "wide"], ["dark", "wide"], ["light", "small"], ["dark", "small"]]) {
    jobs.push(async () => {
      const calls = await run("owner", theme, size, async (t) => {
        await t.see("cards", { state: "choose", line: OFFER, next: false });
        await t.signIn(); await sleep(1600);
        await t.see("ready", { state: "plus", titles: ["Waffler Plus is ready."], next: true, on: "Waffler Plus" });
        await t.page.click("#wizBtnNext"); await sleep(300);
        const s = await t.page.evaluate(() => document.body.dataset.wizStep);
        if (s === "connect") wrong.push("owner: Continue did not go on");
      });
      if (!calls.some((c) => c[0] === "save" && c[1].includes('"dictation_plus":true'))) wrong.push("owner: Plus was not made the way");
      if (calls.some((c) => c[0] === "clipboard")) wrong.push("owner: the clipboard was read");
    });
    jobs.push(async () => {
      const calls = await run("buyer", theme, size, async (t) => {
        await t.signIn(); await sleep(1600);
        await t.see("plans", { state: "plans", titles: ["Waffler Plus"], next: false, back: true, on: "Waffler Plus", focus: "obTitlePlans",
          buttons: ["£5.99 a month", "£59.99 a year", "99p an hour, billed monthly", "terms"] });
        await t.page.click("#wizBtnBack"); await t.see("cards-again", { state: "choose", line: "No key and no download: See Waffler Plus", on: "How it runs" });
        await t.page.click("#obHaveBtn"); await t.page.click("#obPlans button[aria-label$='billed monthly']"); await sleep(300);
        await t.see("paying", { state: "plans", next: false });
        await t.page.evaluate(() => { window.__pay(); window.dispatchEvent(new Event("focus")); }); await sleep(900);
        await t.see("paid", { state: "plus", titles: ["Waffler Plus is ready."], next: true });
      });
      if (JSON.stringify(calls.filter((c) => c[0] === "checkout")) !== '[["checkout","payg"]]') wrong.push("buyer: checkout " + JSON.stringify(calls));
    });
  }
  jobs.push(() => run("free", "light", "wide", async (t) => { await t.signIn(); await sleep(1600); await t.see("cards", { state: "choose", line: "", next: false, on: "How it runs" }); }));
  jobs.push(() => run("nobody", "light", "wide", async (t) => { await t.see("cards", { state: "choose", line: "", next: false }); }));
  jobs.push(() => run("slow", "light", "wide", async (t) => { await t.signIn(); await sleep(1200); await t.see("checking", { state: "signwait", next: false, back: true }); await sleep(8200); await t.see("cards", { state: "choose", next: false }); }));
  jobs.push(() => run("backout", "light", "wide", async (t) => { await t.page.click("#obHaveBtn"); await t.page.click("#wizBtnBack"); await t.see("cards", { state: "choose", line: OFFER });
    await t.page.click("#obWayKeyBtn"); await t.see("key", { state: "start", on: "Connect Groq", next: false }); }));
  try { await Promise.all(jobs.map((j) => j().catch((e) => wrong.push(String(e).slice(0, 300))))); } finally { await browser.close(); server.close(); }
  console.log(JSON.stringify({ ok: wrong.length === 0, wrong, scrolls: Object.keys(seen).filter((k) => seen[k].scrolls), looked: Object.keys(seen).length }, null, 1));
  process.exitCode = wrong.length ? 1 : 0;
})();
