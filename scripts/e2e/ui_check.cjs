// The Meetings page, driven in a headless browser against scripts/e2e/server.py.
//
//   node ui_check.cjs BASE NOTE_ID EXPECT_JSON OUT_DIR
//
// EXPECT_JSON: [{"line": "words in a line of the notes", "said": "words of the
// transcript line it should point at", "at": seconds}]. For each: the line has
// a time, the time is the moment those words were said (to the second), the
// hover card quotes them, and pressing the time shows that transcript line.
// Prints one JSON object: {"ok": bool, "checks": [...]}. Screenshots go to OUT_DIR.
const path = require("path");
const fs = require("fs");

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

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const stampOf = (s) => { s = Math.max(0, Math.floor(s)); return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`; };

(async () => {
  const [BASE, NOTE, EXPECT, OUT] = process.argv.slice(2);
  const expect = JSON.parse(fs.readFileSync(EXPECT, "utf8"));
  const { chromium } = findPlaywright();
  const browser = await chromium.launch({ executablePath: findChrome() });
  const page = await browser.newPage({ viewport: { width: 1280, height: 860 } });
  const errors = [];
  page.on("pageerror", (e) => errors.push(String(e)));
  const checks = [];
  const check = (name, ok, detail = "") => checks.push({ name, ok: !!ok, detail });
  try {
    await page.goto(`${BASE}/`);
    await sleep(1200);
    const f = page.frames().find((fr) => fr.url().includes("/meetings-app/index.html"));
    await f.waitForSelector(".rail", { timeout: 10000 });
    const title = await page.title();
    check("window opens and lists meetings", (await f.locator(".item").count()) > 0, title);
    const body = await f.locator("body").innerText();
    check("no user-visible 'Natter'", !/natter/i.test(body));
    // Open the meeting by its title from the API.
    const note = await (await fetch(`${BASE}/bridge`, { method: "POST", body: JSON.stringify({ method: "GET", path: `/notes/${NOTE}` }) })).json();
    const t = note.body.title;
    await f.locator(".item", { hasText: t }).first().click();
    await sleep(900);
    await page.screenshot({ path: `${OUT}/notes.png` });
    for (const e of expect) {
      const li = f.locator("li", { hasText: e.line }).first();
      if (!(await li.count())) { check(`notes line "${e.line}" shown`, false); continue; }
      const cite = li.locator("button.cite").first();
      if (!(await cite.count())) { check(`"${e.line}" has a time`, false); continue; }
      const shown = (await cite.innerText()).trim();
      check(`"${e.line}" time is when it was said`, shown === stampOf(e.at), `shown ${shown}, said at ${stampOf(e.at)}`);
      await cite.hover();
      await sleep(300);
      const card = f.locator(".quote-card").first();
      const quote = (await card.count()) ? await card.innerText() : "";
      check(`"${e.line}" hover quotes the words`, quote.includes(e.said), quote.slice(0, 120));
      await cite.click();
      await sleep(900);
      const lit = f.locator(".turn.focus").first();
      const litText = (await lit.count()) ? await lit.innerText() : "";
      check(`"${e.line}" click shows the transcript line`, litText.includes(e.said), litText.slice(0, 120));
      // back to the notes
      const notesTab = f.getByRole("tab", { name: "Notes", exact: true }).first();
      if (await notesTab.count()) { await notesTab.click(); await sleep(400); }
    }
    await page.screenshot({ path: `${OUT}/after-jumps.png` });
    check("no page errors", errors.length === 0, errors.join(" | ").slice(0, 300));
  } catch (e) {
    check("ran without a fault", false, String(e).slice(0, 300));
  }
  await browser.close();
  console.log(JSON.stringify({ ok: checks.every((c) => c.ok), checks }));
})();
