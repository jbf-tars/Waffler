// Pictures of "Check before a meeting" in the real window (ui/index.html).
//
//   python scripts/preflight_views.py VIEWS.json
//   node scripts/preflight_pictures.cjs VIEWS.json OUT_DIR
//
// The states come from the real check (scripts/preflight_views.py runs
// src/preflight.py with stand-in devices). This serves ui/ from 127.0.0.1
// inside this process, opens it in a headless browser with a stand-in for
// pywebview's bridge (made-up answers; nobody's settings, meetings or
// Journal are read) and saves, each in the night and the light theme:
//   1-ready-*.png        all green
//   2-mic-problem-*.png  the microphone heard nothing; the louder one offered
//   3-sound-permission-*.png  the Mac's Screen & System Audio Recording off
//   4-listening-*.png    while it listens, the level moving
//   5-settings-row-*.png Settings, General, Meetings
//   0-start-*.png        the first page
//   6-meetings-check-first-*.png  the Meetings tab's empty state, with Check first
// Waffler itself is not started, nothing is installed. Needs Node and the
// Playwright that `npx playwright` leaves in ~/.npm/_npx (as scripts/e2e does).
const fs = require("fs");
const http = require("http");
const path = require("path");

const UI = path.resolve(__dirname, "..", "ui");
const VIEWS = JSON.parse(fs.readFileSync(path.resolve(process.argv[2] || "preflight_views.json"), "utf8"));
const OUT = path.resolve(process.argv[3] || "preflight-pictures");

function findPlaywright() {
  if (process.env.PLAYWRIGHT_DIR) return require(process.env.PLAYWRIGHT_DIR);
  const npx = path.join(process.env.HOME, ".npm", "_npx");
  for (const d of fs.existsSync(npx) ? fs.readdirSync(npx) : []) {
    const p = path.join(npx, d, "node_modules", "playwright");
    if (fs.existsSync(p)) return require(p);
  }
  return require("playwright");
}

function findChrome() {
  const root = path.join(process.env.HOME, "Library", "Caches", "ms-playwright");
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
      if (!file.startsWith(UI) || !fs.existsSync(file) || fs.statSync(file).isDirectory()) { res.writeHead(404); res.end(); return; }
      res.writeHead(200, { "Content-Type": TYPES[path.extname(file)] || "application/octet-stream" });
      fs.createReadStream(file).pipe(res);
    });
    server.listen(0, "127.0.0.1", () => resolve(server));
  });
}

// ── The stand-in bridge, run in the page before its own scripts ─────────────
function bridge({ theme, views, scenario }) {
  try { localStorage.setItem("waffler_theme", theme); } catch (e) { /* private window */ }
  const now = Date.now() / 1000;
  const fix = (v) => { if (v && v.started_at) v.started_at = now - 25; return v; };
  // While listening: a voice saying the phrase, level by level.
  const envelope = [0.08, 0.1, 0.55, 0.78, 0.7, 0.42, 0.66, 0.84, 0.74, 0.52, 0.2, 0.62, 0.8, 0.88, 0.71, 0.58,
    0.76, 0.69, 0.47, 0.73, 0.82, 0.64, 0.4, 0.68, 0.79, 0.6, 0.35, 0.57, 0.74, 0.81, 0.66, 0.5, 0.71, 0.62];
  let frame = 0;
  const preflight = (action) => {
    if (scenario === "listening") {
      const v = JSON.parse(JSON.stringify(views.running));
      v.started_at = now - 4;
      v.mic.level = envelope[Math.min(frame, envelope.length - 1)];
      v.mic.left_s = 2;
      frame += 1;
      return v;
    }
    if (scenario === "start" || scenario === "settings" || action !== "status") return views.idle;
    return fix(JSON.parse(JSON.stringify(views[scenario])));
  };
  const app = { status: 200, body: { settings: { capture_system_audio: true, keep_audio: true, auto_enhance: true,
    notice_reminder: true, recognise_voices: true, mic_device: "" }, system_audio_supported: true,
    notice: { text: "", default: "I'm taking notes with Waffler, which records this call so I don't miss anything. Let me know if you'd rather I didn't.", max: 400 },
    voices: { backend: "none" } } };
  const page = views.meetings || {};
  const meetings = (method, p) => {
    const bare = String(p).split("?")[0];
    if (bare === "/app") return scenario === "meetings" && page["/app"] ? { status: 200, body: page["/app"] } : app;
    if (bare === "/devices") return { status: 200, body: { microphones: [{ id: 1, name: "MacBook Pro Microphone", default: true }, { id: 2, name: "Studio USB Mic" }], system_audio_supported: true } };
    if (bare in page && page[bare] !== null) return { status: 200, body: page[bare] };
    if (bare === "/known-people" || bare === "/notes" || bare === "/people" || bare === "/folders") return { status: 200, body: [] };
    return { status: 200, body: {} };
  };
  const answers = {
    get_onboarding_status: { needs_setup: false, just_updated: "" },
    get_theme: { theme },
    get_hotkey_config: { ok: true, keys: ["fn"], display: "Fn", cancel_key: "esc", cancel_display: "Esc" },
    get_stats: { today_words: 0, today_count: 0, entries: 0, total_count: 0, week_words: 0, streak_days: 0, longest_streak_days: 0, daily_start: "", daily_words: [] },
    get_history: [], meetings_list: [], get_audio_devices: [], get_cleanup_pause: null,
    get_vocab_review: { ok: true, count: 0, items: [], more: 0 }, check_for_updates: { ok: true, update_available: false },
    get_recent_audio: { enabled: true, count: 0, keep: 10 }, get_app_version: "4.0.0", get_unsent_summary: { count: 0 },
    get_history_retention: { keep_days: 0, choices: [0, 365, 90, 30] },
    meetings_state: { recording: false, note_id: null, elapsed_s: 0, sources: [], warnings: [] },
    get_settings: { theme, language: "en", history_keep_days: 0, meeting_detection: true, meeting_calendar: true,
      meeting_calendar_available: true, sounds: false, tips: true },
    account_status: { ok: true, available: true, signed_in: true, email: "sam@example.com", sync: { syncing: false, last_synced_at: "", error: "" } },
    loose_ends: { ok: true, on: false },
  };
  const api = new Proxy({}, { get: (t, name) => (...args) => Promise.resolve(
    name === "preflight" ? preflight(args[0], args[1])
      : name === "meetings_api" ? meetings(args[0], args[1])
        : (name in answers ? answers[name] : (/^get_|_list$/.test(name) ? {} : { ok: true }))) });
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
  async function page(scenario, theme, width = 1280, height = 860) {
    const p = await browser.newPage({ viewport: { width, height }, deviceScaleFactor: 2, colorScheme: theme === "dark" ? "dark" : "light" });
    p.on("pageerror", (e) => errors.push(`${scenario}/${theme}: ${e}`));
    p.on("console", (m) => { if (m.type() === "error") errors.push(`${scenario}/${theme} console: ${m.text()}`); });
    await p.addInitScript(bridge, { theme, views: VIEWS, scenario });
    await p.goto(base);
    await sleep(900);
    return p;
  }
  const shots = [["start", "0-start"], ["ready", "1-ready"], ["mic", "2-mic-problem"], ["sound", "3-sound-permission"],
    ["listening", "4-listening"]];
  try {
    for (const theme of ["dark", "cream"]) {
      const suffix = theme === "dark" ? "dark" : "light";
      for (const [scenario, name] of shots) {
        const p = await page(scenario, theme);
        await p.evaluate(() => window.wafflerPreflightOpen("settings"));
        await sleep(scenario === "listening" ? 2600 : 700);
        await p.evaluate(() => { if (document.activeElement) document.activeElement.blur(); });   // as after a click
        await p.mouse.move(5, 5);
        await p.screenshot({ path: path.join(OUT, `${name}-${suffix}.png`) });
        await p.close();
      }
      {
        const p = await page("meetings", theme);
        await p.evaluate(() => showPage("meetings"));
        await sleep(1800);
        await p.mouse.move(5, 5);
        await p.screenshot({ path: path.join(OUT, `6-meetings-check-first-${suffix}.png`) });
        await p.close();
      }
      {
        const p = await page("settings", theme);
        await p.evaluate(() => { showPage("settings"); showSettingsSection("general"); });
        await sleep(900);
        await p.evaluate(() => {
          const h = [...document.querySelectorAll("#secGeneral h2.sh2")].find((x) => x.textContent.trim() === "Meetings");
          if (h) h.scrollIntoView({ block: "start" });
          const scroller = document.getElementById("settingsScroll");
          if (scroller) scroller.scrollTop -= 24;
        });
        await sleep(400);
        await p.screenshot({ path: path.join(OUT, `5-settings-row-${suffix}.png`) });
        await p.close();
      }
    }
  } finally {
    await browser.close();
    server.close();
  }
  console.log(JSON.stringify({ ok: errors.length === 0, out: OUT, errors }));
})();
